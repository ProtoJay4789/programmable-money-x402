"""Peach Arc Aggregator — EURC -> USDC funding quote adapter.

The buyer SDK pays x402 challenges in USDC on Arc. A buyer that holds EURC but
is short on USDC needs a *quote* before it can decide anything: how much USDC a
fixed EURC input would return, what the fees are, and how long the quote is
good for. This module fetches that quote and nothing else.

It calls the Arc Aggregator HTTP API (``GET {base_url}/router/swap``), which
returns the quote and a signed Direct-Allowance transaction in one response:

    https://docs.peach.ag/api-reference/arc-aggregator/swap

Scope, stated explicitly:

* **Quote only.** This module never approves a token, signs, or broadcasts. The
  caller decides whether to act; settlement is the existing x402 payment flow.
* **One pair.** EURC (input) -> USDC (output) on Arc Mainnet (chain ID 5042).
  Any other pair is out of scope and refused rather than guessed.
* **No secrets in code.** The optional API key comes from the caller or from
  ``PEACH_API_KEY`` in the environment; it is sent as the ``apikey`` query
  parameter and is redacted from every repr and error message.
* **Amounts are integers.** Every on-the-wire amount is a decimal integer
  string in token base units (both EURC and USDC use 6 decimals on Arc). This
  module converts once, at the edges, and never does money arithmetic in
  ``float``.

How derived figures are computed (the method travels with the number):

* ``rate``            = expect_amount_out / amount_in, both scaled to whole
                        tokens by their own decimals. This is the *net* rate,
                        after custom fees, and is what a buyer actually gets.
* ``gross_rate``      = amount_out / amount_in, before custom fees.
* ``total_fee_amount`` = amount_out - expect_amount_out, i.e. the difference
                        between the pre-fee route output and the expected
                        recipient output. The itemised
                        ``custom/integrator/protocol_fee_amount`` fields are
                        reported as the provider returned them.
* ``expires_at``      = quote_ts (Unix **milliseconds**, from the response)
                        + the ``deadline_secs`` we SENT in the request. For a
                        Direct swap that is the deadline signed into the plan;
                        it is still a derived value, because the authoritative
                        deadline lives inside ``tx.data`` and this adapter does
                        not decode calldata. The derived expiry is therefore a
                        *lower bound* on validity, not proof of it:
                        :meth:`PeachFundingQuote.must_refetch` reports True from
                        ``EXPIRY_SKEW_SECONDS`` before it, so a quote inside
                        its final guard band is never treated as usable. A
                        signed plan with a SHORTER deadline than we asked for
                        cannot be detected here — a caller that submits must
                        re-check the deadline in the returned calldata (and
                        simulate), as the aggregator docs require.

Usage::

    from decimal import Decimal
    from sdk.peach_funding_quote import PeachConfig, quote_eurc_to_usdc

    config = PeachConfig(api_key=None, timeout_seconds=8.0)
    quote = quote_eurc_to_usdc(Decimal("25"), executor="0x...", config=config)
    print(quote.expect_amount_out, "USDC base units for", quote.amount_in_eurc, "EURC")

Nothing here places an order.
"""

from __future__ import annotations

import copy
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Final, Mapping, cast

import httpx

__all__ = [
    # constants
    "ARC_MAINNET_CHAIN_ID",
    "ARC_USDC",
    "ARC_EURC",
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_SLIPPAGE_BPS",
    "DEFAULT_DEADLINE_SECONDS",
    "API_VERSION",
    # config + request
    "PeachConfig",
    "PeachFundingQuoteRequest",
    # result types
    "PeachFundingQuote",
    "PeachFees",
    "PeachTransactionPlan",
    # client + helper
    "PeachFundingQuoteClient",
    "quote_eurc_to_usdc",
    # errors
    "PeachQuoteError",
    "PeachTransportError",
    "PeachQuoteTimeoutError",
    "PeachHTTPError",
    "PeachApiError",
    "PeachUnsupportedPairError",
    "PeachMalformedResponseError",
    "PeachQuoteMismatchError",
    "PeachConfigError",
    "PeachRequestError",
]

# --- Arc Mainnet constants (docs: api-reference/arc-aggregator) ---------------

ARC_MAINNET_CHAIN_ID: Final[int] = 5042
ARC_USDC: Final[str] = "0x3600000000000000000000000000000000000000"
ARC_EURC: Final[str] = "0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1"
EURC_DECIMALS: Final[int] = 6
USDC_DECIMALS: Final[int] = 6

DEFAULT_BASE_URL: Final[str] = "https://api.peach.ag/arc"
DEFAULT_TIMEOUT_SECONDS: Final[float] = 10.0
DEFAULT_SLIPPAGE_BPS: Final[int] = 50
DEFAULT_DEADLINE_SECONDS: Final[int] = 120
API_VERSION: Final[int] = 1_001_500

#: Application code the aggregator uses for "no usable route / insufficient
#: liquidity" (docs: core-features/api-configuration-cancellation-and-errors).
CODE_NO_ROUTE: Final[int] = 5010

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BYTES32_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
# Byte-oriented hex: an EVEN number of digits, so odd-length calldata such as
# "0x0" is refused rather than treated as a valid plan.
_HEX_RE = re.compile(r"^0x(?:[0-9a-fA-F]{2})+$")
_AMOUNT_RE = re.compile(r"^[0-9]+$")

#: u128 ceiling from the API schema: amount is "at most
#: 340282366920938463463374607431768211455 (u128)" in base units.
MAX_U128: Final[int] = 2**128 - 1

#: Largest provider ``quote_ts`` we accept ahead of our own clock. A quote
#: dated further into the future than this would stay "live" for an implausible
#: length of time.
MAX_CLOCK_SKEW_SECONDS: Final[int] = 15

#: Guard band for expiry checks: a quote whose remaining validity is inside
#: this window is treated as due for a re-fetch. It is pinned to
#: ``MAX_CLOCK_SKEW_SECONDS`` by design — a future-dated ``quote_ts`` can
#: overstate the true deadline by at most the skew we tolerate, so a guard any
#: smaller would let ``must_refetch`` return False for an already-dead quote.
EXPIRY_SKEW_SECONDS: Final[int] = MAX_CLOCK_SKEW_SECONDS

_USER_AGENT: Final[str] = (
    "programmable-money-x402-peach-quote/1.0 "
    "(+https://github.com/ProtoJay4789/programmable-money-x402)"
)

#: Keys that must never reach a log line, an error string or an exception repr.
_REDACTED_PARAM_KEYS: Final[frozenset[str]] = frozenset({"apikey"})


# --- Errors ------------------------------------------------------------------


class PeachQuoteError(Exception):
    """Base class for every failure that comes from the network or the provider.

    Attributes:
        message: human-readable explanation, safe to log (no credentials).
        code: provider application code (``code`` in the JSON envelope), or
            ``None`` when the failure had no envelope (transport, timeout).
        http_status: HTTP status, or ``None`` when no response arrived.
        details: small, non-secret diagnostic mapping (e.g. the field name that
            failed validation, or a truncated response body).
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.http_status = http_status
        self.details = dict(details or {})

    def __str__(self) -> str:  # keep every detail on one honest line
        parts = [self.message]
        if self.code is not None:
            parts.append(f"code={self.code}")
        if self.http_status is not None:
            parts.append(f"http={self.http_status}")
        return " | ".join(parts)


class PeachTransportError(PeachQuoteError):
    """No usable HTTP response arrived (DNS, connect, TLS or protocol failure).

    A non-2xx response whose body is not a JSON envelope is a
    :class:`PeachHTTPError`; a non-2xx response that *is* an envelope is a
    :class:`PeachApiError`. Neither is a transport failure.
    """


class PeachQuoteTimeoutError(PeachTransportError):
    """The request exceeded the configured timeout.

    ``timeout_seconds`` records the limit that was exceeded, so a caller can
    distinguish a 2 s timeout from a 10 s one.
    """

    def __init__(self, message: str, *, timeout_seconds: float, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, details=details)
        self.timeout_seconds = timeout_seconds


class PeachHTTPError(PeachQuoteError):
    """A non-2xx response whose body was not a usable JSON envelope."""


class PeachApiError(PeachQuoteError):
    """The provider answered with an application ``code`` other than 200."""


class PeachUnsupportedPairError(PeachApiError):
    """No route exists for EURC -> USDC (provider code 5010).

    This is the provider telling us the pair is not tradable at this size or on
    this network right now. It is a refusal, never a zero quote.
    """

    def __init__(self, message: str, *, code: int = CODE_NO_ROUTE, http_status: int | None = None,
                 details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message, code=code, http_status=http_status, details=details)
        self.source = "provider"


class PeachMalformedResponseError(PeachQuoteError):
    """The response was structurally unusable (non-JSON, wrong shape, bad field).

    A malformed response is a refusal: this adapter never fills a missing field
    with a default, because a fabricated ``0`` is indistinguishable from a real
    zero quote downstream.
    """


class PeachQuoteMismatchError(PeachQuoteError):
    """The provider quoted a different order than the one requested.

    Raised when the echoed ``amount_in``, ``payer``, ``executor`` or
    ``recipient`` differ from the request, so a caller can never sign terms it
    did not ask for.
    """


class PeachConfigError(ValueError):
    """Invalid adapter configuration. A programmer error, not a provider failure."""


class PeachRequestError(ValueError):
    """Invalid quote request. A programmer error, not a provider failure."""


# --- Config and request ------------------------------------------------------


@dataclass(frozen=True)
class PeachConfig:
    """Immutable client configuration.

    ``api_key`` is optional; when omitted the client falls back to the
    ``PEACH_API_KEY`` environment variable. It is never hardcoded and never
    included in ``repr()``.

    ``expected_execution_router`` pins the Execution Router the integration
    trusts: when set, a quote built against any other router is refused. It is
    unset by default because the aggregator docs list more than one Mainnet
    router address, so this adapter does not guess which one your deployment
    uses.
    """

    base_url: str = DEFAULT_BASE_URL
    api_key: str | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS
    deadline_seconds: int = DEFAULT_DEADLINE_SECONDS
    chain_id: int = ARC_MAINNET_CHAIN_ID
    input_decimals: int = EURC_DECIMALS
    output_decimals: int = USDC_DECIMALS
    expected_execution_router: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str) or not self.base_url.startswith(("https://", "http://")):
            raise PeachConfigError(f"base_url must be an http(s) URL, got {self.base_url!r}")
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(self.timeout_seconds, bool):
            raise PeachConfigError("timeout_seconds must be a number")
        if not (0 < float(self.timeout_seconds) <= 2_147_483.647):
            raise PeachConfigError("timeout_seconds must be > 0 and at most 2147483647 ms")
        if isinstance(self.slippage_bps, bool) or not isinstance(self.slippage_bps, int) or not (0 <= self.slippage_bps <= 9999):
            raise PeachConfigError("slippage_bps must be an int in 0..9999")
        if isinstance(self.deadline_seconds, bool) or not isinstance(self.deadline_seconds, int) or self.deadline_seconds < 1:
            raise PeachConfigError("deadline_seconds must be a positive int")
        if self.chain_id != ARC_MAINNET_CHAIN_ID:
            raise PeachConfigError(
                f"this adapter is Arc Mainnet only (chain ID {ARC_MAINNET_CHAIN_ID}); got {self.chain_id}"
            )
        if self.api_key is not None and not isinstance(self.api_key, str):
            raise PeachConfigError("api_key must be a string or None")
        if self.expected_execution_router is not None and not _ADDRESS_RE.match(self.expected_execution_router):
            raise PeachConfigError(
                "expected_execution_router must be a 0x-prefixed 40-hex address or None"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "PeachConfig":
        """Build a config from environment variables.

        ``PEACH_ARC_BASE_URL``, ``PEACH_API_KEY``, ``PEACH_TIMEOUT_SECONDS``.
        Absent variables fall back to the documented defaults. The process
        environment is read in exactly two places: here, and in
        :meth:`resolved_api_key` (the fallback for a config constructed by
        hand with a different ``env`` mapping).
        """
        source = os.environ if env is None else env
        timeout_raw = source.get("PEACH_TIMEOUT_SECONDS")
        try:
            timeout = float(timeout_raw) if timeout_raw not in (None, "") else DEFAULT_TIMEOUT_SECONDS
        except ValueError as exc:
            raise PeachConfigError(f"PEACH_TIMEOUT_SECONDS is not a number: {timeout_raw!r}") from exc
        return cls(
            base_url=source.get("PEACH_ARC_BASE_URL") or DEFAULT_BASE_URL,
            api_key=source.get("PEACH_API_KEY") or None,
            timeout_seconds=timeout,
        )

    def resolved_api_key(self) -> str | None:
        """The key to send: explicit config first, then the environment."""
        return self.api_key or os.environ.get("PEACH_API_KEY") or None

    def __repr__(self) -> str:  # never print the credential
        return (
            f"PeachConfig(base_url={self.base_url!r}, api_key={'***' if self.resolved_api_key() else None}, "
            f"timeout_seconds={self.timeout_seconds!r}, slippage_bps={self.slippage_bps!r}, "
            f"deadline_seconds={self.deadline_seconds!r}, chain_id={self.chain_id!r})"
        )


@dataclass(frozen=True)
class PeachFundingQuoteRequest:
    """A fixed-input EURC -> USDC order to be quoted.

    ``amount_eurc`` accepts ``int`` (whole EURC), ``Decimal`` or a decimal
    string. ``float`` is rejected: binary floating point cannot represent a
    decimal amount exactly, and this is money. Base-unit integers are NOT
    accepted here — ``amount_base_units`` is derived, so ``25`` always means
    25 EURC and never 0.000025 EURC.
    """

    amount_eurc: Decimal | int | str
    executor: str
    payer: str | None = None
    recipient: str | None = None
    slippage_bps: int | None = None
    deadline_seconds: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount_eurc", _coerce_amount(self.amount_eurc))
        if _to_base_units(cast(Decimal, self.amount_eurc), EURC_DECIMALS) > MAX_U128:
            raise PeachRequestError(
                f"amount_eurc exceeds the API's u128 base-unit limit ({MAX_U128})"
            )
        if not isinstance(self.executor, str) or not _ADDRESS_RE.match(self.executor):
            raise PeachRequestError(f"executor must be a 0x-prefixed 40-hex address, got {self.executor!r}")
        for name in ("payer", "recipient"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not _ADDRESS_RE.match(value)):
                raise PeachRequestError(f"{name} must be a 0x-prefixed 40-hex address, got {value!r}")
        # Direct swaps require payer == executor; refuse rather than silently rewrite.
        if self.payer is not None and self.payer.lower() != self.executor.lower():
            raise PeachRequestError(
                "payer must equal executor for a Direct swap; use the delegated prepare/build flow "
                "when the payer and executor differ"
            )
        if self.slippage_bps is not None and (
            isinstance(self.slippage_bps, bool)
            or not isinstance(self.slippage_bps, int)
            or not (0 <= self.slippage_bps <= 9999)
        ):
            raise PeachRequestError("slippage_bps must be an int in 0..9999")
        if self.deadline_seconds is not None and (
            isinstance(self.deadline_seconds, bool)
            or not isinstance(self.deadline_seconds, int)
            or self.deadline_seconds < 1
        ):
            raise PeachRequestError("deadline_seconds must be a positive int")

    @property
    def amount_base_units(self) -> int:
        """EURC amount in 6-decimal base units, exact (no Decimal context rounding)."""
        return _to_base_units(cast(Decimal, self.amount_eurc), EURC_DECIMALS)


def _to_base_units(amount: Decimal, decimals: int) -> int:
    """Scale a Decimal token amount to integer base units WITHOUT context rounding.

    ``amount * 10**decimals`` runs through the ambient Decimal context (28
    significant digits by default), so a large amount is silently rounded
    before ``int()`` — and a quote for the rounded amount would echo ``amount_in``
    back and pass an equality check against itself. Reading the coefficient off
    ``as_tuple()`` is exact at any magnitude.
    """
    sign, digits, exponent = amount.as_tuple()
    coefficient = int("".join(str(digit) for digit in digits)) if digits else 0
    shift = int(exponent) + decimals
    if shift < 0:  # cannot happen after _coerce_amount; kept explicit
        raise PeachRequestError("amount is finer than the token's base unit")
    units = coefficient * 10**shift
    return -units if sign else units


def _from_base_units(units: int, decimals: int) -> Decimal:
    """Exact inverse of :func:`_to_base_units` — no ambient context rounding."""
    sign = "-" if units < 0 else ""
    magnitude = abs(units)
    if decimals == 0:
        return Decimal(f"{sign}{magnitude}")
    return Decimal(f"{sign}{magnitude // 10**decimals}.{magnitude % 10**decimals:0{decimals}d}")


def _coerce_amount(value: Decimal | int | str) -> Decimal:
    """Validate an EURC amount: positive, at most 6 decimal places, never a float."""
    if isinstance(value, bool) or isinstance(value, float):
        raise PeachRequestError("amount_eurc must be int, Decimal or str; float is not accepted for money")
    try:
        amount = Decimal(value) if not isinstance(value, Decimal) else value
    except (InvalidOperation, ValueError) as exc:
        raise PeachRequestError(f"amount_eurc is not a decimal number: {value!r}") from exc
    if not amount.is_finite():
        raise PeachRequestError(f"amount_eurc must be finite, got {value!r}")
    if amount <= 0:
        raise PeachRequestError(f"amount_eurc must be positive, got {value!r}")
    exponent = amount.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -EURC_DECIMALS:
        raise PeachRequestError(
            f"amount_eurc has more than {EURC_DECIMALS} decimal places: {value!r} "
            "(EURC base units are 1e-6)"
        )
    return amount


# --- Result types ------------------------------------------------------------


@dataclass(frozen=True)
class PeachFees:
    """Fee breakdown exactly as reported, plus one derived total.

    ``total_fee_amount`` is ``amount_out - expect_amount_out`` in USDC base
    units. The itemised fields are provider values; this module does not
    reconstruct them, because a fee split is the provider's accounting, not ours.
    """

    custom_fee_bps: int
    custom_fee_amount: int
    integrator_fee_amount: int
    protocol_fee_amount: int
    protocol_cut_bps: int
    custom_fee_receiver: str
    total_fee_amount: int


@dataclass(frozen=True)
class PeachTransactionPlan:
    """The Direct-Allowance transaction the quote is bound to, as reported.

    ``amount_out_min`` is the plan's minimum net output **as returned in the
    response**; the same value is encoded inside ``tx.data``, which this module
    does not decode, so a caller that submits must confirm it against the
    decoded plan (and simulate, as the aggregator docs require). This adapter
    checks the reported value against ``expect_amount_out`` and against the
    slippage it requested, which is the strongest check available without
    decoding calldata.
    """

    to: str
    data: str
    value: int
    entrypoint: str
    amount_out_min: int


@dataclass(frozen=True)
class PeachFundingQuote:
    """A parsed, validated EURC -> USDC funding quote.

    Every field is derived from the provider's ``data`` object; ``raw`` keeps
    the complete payload for audit. ``request_params`` records the query we
    sent, with the API key removed.
    """

    request_id: str
    quote_id: str
    quote_ts_ms: int
    amount_in: int
    amount_out_gross: int
    expect_amount_out: int
    fees: PeachFees
    tx: PeachTransactionPlan
    payer: str
    executor: str
    recipient: str
    execution_mode: str
    execution_status: str
    plan_hash: str
    aggregator_signer: str
    execution_router: str
    deadline_seconds: int
    input_decimals: int
    output_decimals: int
    raw: dict[str, Any]
    request_params: Mapping[str, str] = field(default_factory=dict)

    # -- convenience, all integer/Decimal (never float) -----------------------

    @property
    def amount_in_eurc(self) -> Decimal:
        return _from_base_units(self.amount_in, self.input_decimals)

    @property
    def expect_amount_out_usdc(self) -> Decimal:
        return _from_base_units(self.expect_amount_out, self.output_decimals)

    @property
    def gross_amount_out_usdc(self) -> Decimal:
        return _from_base_units(self.amount_out_gross, self.output_decimals)

    @property
    def rate(self) -> Decimal:
        """USDC per EURC after fees (net rate actually received).

        A ratio is not always representable in decimal, so this is computed
        with 50 significant digits rather than the ambient context's 28. It is
        informational; the base-unit integers above are the authoritative
        amounts.
        """
        with localcontext() as ctx:
            ctx.prec = 50
            return self.expect_amount_out_usdc / self.amount_in_eurc

    @property
    def gross_rate(self) -> Decimal:
        """USDC per EURC before custom fees (50 significant digits, see ``rate``)."""
        with localcontext() as ctx:
            ctx.prec = 50
            return self.gross_amount_out_usdc / self.amount_in_eurc

    @property
    def amount_out_min(self) -> int:
        return self.tx.amount_out_min

    @property
    def expires_at(self) -> datetime:
        """Derived quote expiry: ``quote_ts`` (ms) + the deadline we requested.

        For a Direct swap (``/router/swap``) the deadline we send is the one
        signed into the plan, so this is the server's own intent. It is still a
        *derived* value: the authoritative deadline lives inside ``tx.data``,
        which this adapter does not decode. Treat it as an estimate, and use
        :meth:`must_refetch`, which errs toward REFETCH.
        """
        seconds = self.quote_ts_ms / 1000.0
        return datetime.fromtimestamp(seconds, tz=timezone.utc) + timedelta(seconds=self.deadline_seconds)

    @property
    def expires_at_unix(self) -> int:
        return int(self.quote_ts_ms // 1000) + self.deadline_seconds

    def must_refetch(self, now: datetime | None = None) -> bool:
        """True when the quote MUST be re-fetched; never a proof that it is valid.

        The comparison is conservative: it reports True from
        ``EXPIRY_SKEW_SECONDS`` BEFORE the derived expiry, so a quote whose
        remaining validity is inside clock-skew range is never reported usable.

        ``False`` means only "not past the derived expiry, with margin". It is
        NOT a guarantee that the signed plan is still valid on-chain: the
        authoritative deadline is the one encoded in ``tx.data``, which this
        adapter does not decode. A caller that submits must re-check that
        deadline and simulate first, as the aggregator docs require. The method
        is named for the decision it supports — re-fetch — not for a liveness
        verdict it cannot establish.
        """
        moment = now or datetime.now(tz=timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment >= self.expires_at - timedelta(seconds=EXPIRY_SKEW_SECONDS)


# --- Response parsing --------------------------------------------------------


def _redact(text: str, secret: str | None) -> str:
    """Remove a credential from text that may be logged or attached to an error."""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _scrub_error(exc: PeachQuoteError, secret: str | None) -> None:
    """Remove the credential from an error's message and details, in place.

    A provider can reflect request data back in a malformed field, so every
    error that leaves this module is passed through here before it is raised —
    the redaction promise has to hold for the malformed path, not just for the
    body excerpt the client quotes itself.
    """
    if not secret:
        return
    exc.message = _redact(exc.message, secret)
    exc.args = (exc.message,)
    exc.details = {
        key: (_redact(value, secret) if isinstance(value, str) else value)
        for key, value in exc.details.items()
    }


def _field_error(field_path: str, problem: str, value: Any = None) -> PeachMalformedResponseError:
    details: dict[str, Any] = {"field": field_path, "problem": problem}
    if value is not None:
        details["value"] = repr(value)[:120]
    return PeachMalformedResponseError(
        f"malformed Peach response: {field_path} {problem}", details=details
    )


def _mapping(obj: Mapping[str, Any], key: str, path: str) -> Mapping[str, Any]:
    value = obj.get(key)
    if not isinstance(value, Mapping):
        raise _field_error(f"{path}.{key}", "is missing or not an object", value)
    return value


def _string(obj: Mapping[str, Any], key: str, path: str, *, allow_empty: bool = False) -> str:
    value = obj.get(key)
    if not isinstance(value, str):
        raise _field_error(f"{path}.{key}", "is missing or not a string", value)
    if not value and not allow_empty:
        raise _field_error(f"{path}.{key}", "is empty", value)
    return value


def _integer(obj: Mapping[str, Any], key: str, path: str) -> int:
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _field_error(f"{path}.{key}", "is missing or not an integer", value)
    return value


def _amount(obj: Mapping[str, Any], key: str, path: str) -> int:
    """A base-unit amount: a decimal integer string matching ^[0-9]+$."""
    value = obj.get(key)
    if not isinstance(value, str) or not _AMOUNT_RE.match(value):
        raise _field_error(f"{path}.{key}", "is not a base-unit integer string", value)
    return int(value)


def _address(obj: Mapping[str, Any], key: str, path: str) -> str:
    value = _string(obj, key, path)
    if not _ADDRESS_RE.match(value):
        raise _field_error(f"{path}.{key}", "is not a 0x-prefixed 40-hex address", value)
    return value


def _parse_quote(data: Mapping[str, Any], *, request: PeachFundingQuoteRequest,
                 deadline_seconds: int, slippage_bps: int,
                 request_params: Mapping[str, str],
                 expected_router: str | None = None) -> PeachFundingQuote:
    """Validate the provider payload and build a quote. Never fills a default."""
    path = "data"

    request_id = _string(data, "request_id", path)
    quote_id = _string(data, "quote_id", path)
    if not _BYTES32_RE.match(quote_id):
        raise _field_error(f"{path}.quote_id", "is not a 32-byte hex string", quote_id)

    quote_ts_ms = _integer(data, "quote_ts", path)
    if quote_ts_ms <= 0:
        raise _field_error(f"{path}.quote_ts", "is not positive", quote_ts_ms)
    # A 10-digit value is Unix SECONDS; treating it as ms would put the quote
    # ~50,000 years in the past or, worse, a mixed unit downstream.
    if quote_ts_ms < 100_000_000_000:
        raise _field_error(
            f"{path}.quote_ts",
            "does not look like Unix milliseconds (got a seconds-scale value)",
            quote_ts_ms,
        )
    # A timestamp far in the future would make a quote look live indefinitely.
    if quote_ts_ms > (time.time() + MAX_CLOCK_SKEW_SECONDS) * 1000:
        raise _field_error(
            f"{path}.quote_ts",
            f"is more than {MAX_CLOCK_SKEW_SECONDS}s in the future",
            quote_ts_ms,
        )

    amount_in = _amount(data, "amount_in", path)
    amount_out_gross = _amount(data, "amount_out", path)
    expect_amount_out = _amount(data, "expect_amount_out", path)

    if amount_in != request.amount_base_units:
        raise PeachQuoteMismatchError(
            f"provider quoted amount_in={amount_in}, request was {request.amount_base_units}",
            details={"field": "data.amount_in", "requested": request.amount_base_units, "quoted": amount_in},
        )
    if amount_out_gross < expect_amount_out:
        raise _field_error(f"{path}.expect_amount_out", "exceeds the pre-fee amount_out", expect_amount_out)

    custom_fee_receiver = _string(data, "custom_fee_receiver", path, allow_empty=True)
    if custom_fee_receiver and not _ADDRESS_RE.match(custom_fee_receiver):
        raise _field_error(f"{path}.custom_fee_receiver", "is not a valid address", custom_fee_receiver)

    custom_fee_bps = _integer(data, "custom_fee_bps", path)
    if not 0 <= custom_fee_bps <= 10_000:
        raise _field_error(f"{path}.custom_fee_bps", "is outside 0..10000", custom_fee_bps)
    custom_fee_amount = _amount(data, "custom_fee_amount", path)
    if custom_fee_bps == 0 and custom_fee_amount != 0:
        raise _field_error(
            f"{path}.custom_fee_amount", "is non-zero while custom_fee_bps is 0", custom_fee_amount
        )
    if custom_fee_bps > 0 and custom_fee_amount == 0:
        raise _field_error(
            f"{path}.custom_fee_amount", "is zero while custom_fee_bps is positive", custom_fee_amount
        )
    protocol_cut_bps = _integer(data, "protocol_cut_bps", path)
    if not 0 <= protocol_cut_bps <= 10_000:
        raise _field_error(f"{path}.protocol_cut_bps", "is outside 0..10000", protocol_cut_bps)

    fees = PeachFees(
        custom_fee_bps=custom_fee_bps,
        custom_fee_amount=custom_fee_amount,
        integrator_fee_amount=_amount(data, "integrator_fee_amount", path),
        protocol_fee_amount=_amount(data, "protocol_fee_amount", path),
        protocol_cut_bps=protocol_cut_bps,
        custom_fee_receiver=custom_fee_receiver,
        total_fee_amount=amount_out_gross - expect_amount_out,
    )

    contracts = _mapping(data, "contracts", path)
    execution_router = _address(contracts, "execution_router", f"{path}.contracts")
    if expected_router is not None and execution_router.lower() != expected_router.lower():
        raise PeachQuoteMismatchError(
            "provider returned an execution router that is not the pinned one",
            details={"expected_router": expected_router, "returned_router": execution_router},
        )

    tx_obj = _mapping(data, "tx", path)
    tx_to = _address(tx_obj, "to", f"{path}.tx")
    tx_data = _string(tx_obj, "data", f"{path}.tx")
    if not _HEX_RE.match(tx_data):
        raise _field_error(f"{path}.tx.data", "is not 0x-prefixed, byte-aligned hex", tx_data[:40])
    tx_value_raw = _string(tx_obj, "value", f"{path}.tx")
    if tx_value_raw not in ("0", "0x0"):
        # The schema enumerates 0: Arc swaps are ERC-20 only. A non-zero value
        # on a token swap is a red flag, not a rounding detail.
        raise _field_error(f"{path}.tx.value", "is not zero for an ERC-20 swap", tx_value_raw)
    entrypoint = _string(tx_obj, "entrypoint", f"{path}.tx")
    if entrypoint != "executePlan":
        raise _field_error(f"{path}.tx.entrypoint", "is not executePlan", entrypoint)
    amount_out_min = _amount(tx_obj, "amount_out_min", f"{path}.tx")
    if amount_out_min <= 0:
        raise _field_error(
            f"{path}.tx.amount_out_min",
            "is zero; a quote with no minimum output is not acceptable",
            amount_out_min,
        )
    if amount_out_min > expect_amount_out:
        raise _field_error(f"{path}.tx.amount_out_min", "exceeds expect_amount_out", amount_out_min)
    # The minimum must be at least what the aggregator's own documented formula
    # produces: floor(expect_amount_out * (10000 - slippage_bps) / 10000). The
    # provider floors too, so requiring a ceiling here would refuse every
    # legitimate quote; a minimum BELOW that floor is the defect worth refusing.
    protected_min = expect_amount_out * (10_000 - slippage_bps) // 10_000
    if amount_out_min < protected_min:
        raise _field_error(
            f"{path}.tx.amount_out_min",
            f"is below the {slippage_bps} bps slippage-protected minimum",
            f"{amount_out_min} < {protected_min}",
        )
    if tx_to.lower() != execution_router.lower():
        raise _field_error(
            f"{path}.tx.to",
            "does not match contracts.execution_router",
            f"{tx_to} != {execution_router}",
        )

    execution_mode = _string(data, "execution_mode", path)
    execution_status = _string(data, "execution_status", path)
    if execution_status != "TRANSACTION_READY":
        raise _field_error(
            f"{path}.execution_status",
            f"is not TRANSACTION_READY ({execution_status})",
            execution_status,
        )
    if execution_mode != "DIRECT_ALLOWANCE":
        raise _field_error(
            f"{path}.execution_mode",
            f"is not DIRECT_ALLOWANCE ({execution_mode})",
            execution_mode,
        )

    plan_hash = _string(data, "plan_hash", path)
    if not _BYTES32_RE.match(plan_hash):
        raise _field_error(f"{path}.plan_hash", "is not a 32-byte hex string", plan_hash)
    aggregator_signature = _string(data, "aggregator_signature", path)
    if not _HEX_RE.match(aggregator_signature):
        raise _field_error(f"{path}.aggregator_signature", "is not 0x-prefixed, byte-aligned hex")
    aggregator_signer = _address(data, "aggregator_signer", path)

    payer = _address(data, "payer", path)
    executor = _address(data, "executor", path)
    recipient = _address(data, "recipient", path)
    if payer.lower() != executor.lower():
        raise PeachQuoteMismatchError(
            "Direct swap returned with payer != executor, which cannot be executed as prepared",
            details={"payer": payer, "executor": executor},
        )
    if executor.lower() != request.executor.lower():
        raise PeachQuoteMismatchError(
            "provider quoted a different executor than requested",
            details={"requested": request.executor, "quoted": executor},
        )
    requested_recipient = (request.recipient or request.executor).lower()
    if recipient.lower() != requested_recipient:
        raise PeachQuoteMismatchError(
            "provider quoted a different recipient than requested",
            details={"requested": requested_recipient, "quoted": recipient.lower()},
        )

    return PeachFundingQuote(
        request_id=request_id,
        quote_id=quote_id,
        quote_ts_ms=quote_ts_ms,
        amount_in=amount_in,
        amount_out_gross=amount_out_gross,
        expect_amount_out=expect_amount_out,
        fees=fees,
        tx=PeachTransactionPlan(
            to=tx_to,
            data=tx_data,
            value=int(tx_value_raw, 16) if tx_value_raw == "0x0" else int(tx_value_raw),
            entrypoint=entrypoint,
            amount_out_min=amount_out_min,
        ),
        payer=payer,
        executor=executor,
        recipient=recipient,
        execution_mode=execution_mode,
        execution_status=execution_status,
        plan_hash=plan_hash,
        aggregator_signer=aggregator_signer,
        execution_router=execution_router,
        deadline_seconds=deadline_seconds,
        input_decimals=EURC_DECIMALS,
        output_decimals=USDC_DECIMALS,
        raw=copy.deepcopy(dict(data)),
        request_params=dict(request_params),
    )


# --- Client ------------------------------------------------------------------


class PeachFundingQuoteClient:
    """Fetch EURC -> USDC funding quotes from the Peach Arc aggregator.

    The HTTP client is injectable (``client`` or ``transport``) so tests can
    exercise real request construction and the full failure surface without
    network access.
    """

    def __init__(
        self,
        config: PeachConfig | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.config = config or PeachConfig.from_env()
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            self._client = httpx.Client(
                timeout=httpx.Timeout(float(self.config.timeout_seconds)),
                transport=transport,
                follow_redirects=False,  # a signed-quote endpoint must not redirect
                headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
            )

    # -- public API -----------------------------------------------------------

    def quote_eurc_to_usdc(self, request: PeachFundingQuoteRequest) -> PeachFundingQuote:
        """Fetch and validate one EURC -> USDC quote."""
        slippage_bps = self.config.slippage_bps if request.slippage_bps is None else request.slippage_bps
        deadline_seconds = (
            self.config.deadline_seconds if request.deadline_seconds is None else request.deadline_seconds
        )

        params: dict[str, str] = {
            "from": ARC_EURC,
            "target": ARC_USDC,
            "amount": str(request.amount_base_units),
            "executor": request.executor,
            "payer": request.payer or request.executor,
            "recipient": request.recipient or request.executor,
            "by_amount_in": "true",
            "v": str(API_VERSION),
            "slippage_bps": str(slippage_bps),
            "deadline_secs": str(deadline_seconds),
        }
        api_key = self.config.resolved_api_key()
        if api_key:
            params["apikey"] = api_key

        try:
            body = self._get_envelope(params)
            data = body.get("data")
            if not isinstance(data, Mapping):
                raise _field_error("data", "is missing or not an object", data)

            quote = _parse_quote(
                data,
                request=request,
                deadline_seconds=deadline_seconds,
                slippage_bps=slippage_bps,
                request_params={k: v for k, v in params.items() if k not in _REDACTED_PARAM_KEYS},
                expected_router=self.config.expected_execution_router,
            )
        except PeachQuoteError as exc:
            # A provider can reflect request data back in a field we quote in a
            # message or details; scrub every error before it leaves the module.
            _scrub_error(exc, api_key)
            raise
        # The parsed quote carries no credential; the request map above already
        # dropped the api key before it could be stored anywhere durable.
        return quote

    def close(self) -> None:
        """Close the HTTP client, but only if this instance created it."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "PeachFundingQuoteClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- internals ------------------------------------------------------------

    def _get_envelope(self, params: Mapping[str, str]) -> Mapping[str, Any]:
        """GET /router/swap and return the validated JSON envelope.

        Credential hygiene matters here: the API key travels in the query
        string, so any exception that keeps a reference to the request or the
        response body can leak it into a traceback or a log line. Transport
        failures are therefore re-raised OUTSIDE the ``except`` block (no
        chained httpx exception, no request URL in ``__context__``), and any
        body text we quote is passed through ``_redact`` first.
        """
        url = self.config.base_url.rstrip("/") + "/router/swap"
        secret = self.config.resolved_api_key()

        response: httpx.Response | None = None
        transport_failure: PeachQuoteError | None = None
        try:
            response = self._client.get(
                url,
                params=dict(params),
                headers={"Cache-Control": "no-store"},
            )
        except httpx.TimeoutException:
            transport_failure = PeachQuoteTimeoutError(
                f"Peach quote request timed out after {self.config.timeout_seconds}s",
                timeout_seconds=float(self.config.timeout_seconds),
                details={"url": url},
            )
        except httpx.HTTPError as exc:
            # Connection refused, DNS, TLS, protocol errors: no envelope existed.
            transport_failure = PeachTransportError(
                f"Peach quote request failed: {type(exc).__name__}",
                details={"url": url, "error": type(exc).__name__},
            )

        if transport_failure is not None:
            raise transport_failure
        if response is None:  # pragma: no cover - httpx never returns None
            raise PeachTransportError("Peach quote request produced no response", details={"url": url})

        status = response.status_code
        body: Any = None
        parse_failure: PeachQuoteError | None = None
        try:
            body = response.json()
        except ValueError:
            excerpt = _redact(response.text[:200], secret)
            if not 200 <= status < 300:
                parse_failure = PeachHTTPError(
                    f"Peach quote request failed with HTTP {status} and a non-JSON body",
                    http_status=status,
                    details={"body_excerpt": excerpt},
                )
            else:
                parse_failure = PeachMalformedResponseError(
                    f"Peach quote response was HTTP {status} but the body is not JSON",
                    http_status=status,
                    details={"body_excerpt": excerpt},
                )

        if parse_failure is not None:
            raise parse_failure
        if body is None:
            raise PeachMalformedResponseError(
                "Peach quote response body is JSON null",
                http_status=status,
            )

        if not isinstance(body, Mapping):
            raise PeachMalformedResponseError(
                "Peach quote response is not a JSON object",
                http_status=status,
                details={"type": type(body).__name__},
            )

        code = body.get("code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise PeachMalformedResponseError(
                "Peach quote response has no integer 'code'",
                http_status=status,
                details={"code": repr(code)[:40]},
            )
        msg_value = body.get("msg")
        msg = msg_value if isinstance(msg_value, str) else ""

        if code != 200:
            self._raise_api_error(code, msg, status, body)

        if not 200 <= status < 300:
            raise PeachMalformedResponseError(
                f"Peach quote response is HTTP {status} but the envelope says code=200",
                http_status=status,
                code=code,
            )
        return body

    def _raise_api_error(self, code: int, msg: str, status: int, body: Mapping[str, Any]) -> None:
        safe_msg = _redact(msg, self.config.resolved_api_key())
        message = f"Peach aggregator refused the quote: {safe_msg or 'no message'}"
        details = {"provider_code": code}
        if code == CODE_NO_ROUTE:
            raise PeachUnsupportedPairError(
                message + " (no usable route for EURC->USDC at this size)",
                code=code,
                http_status=status,
                details=details,
            )
        raise PeachApiError(message, code=code, http_status=status, details=details)


def quote_eurc_to_usdc(
    amount_eurc: Decimal | int | str,
    executor: str,
    config: PeachConfig | None = None,
    *,
    payer: str | None = None,
    recipient: str | None = None,
    slippage_bps: int | None = None,
    deadline_seconds: int | None = None,
    transport: httpx.BaseTransport | None = None,
) -> PeachFundingQuote:
    """One-shot convenience wrapper: quote ``amount_eurc`` for ``executor``.

    Builds a client, fetches, and closes it. Use ``PeachFundingQuoteClient``
    directly when several quotes share one HTTP connection.
    """
    request = PeachFundingQuoteRequest(
        amount_eurc=amount_eurc,
        executor=executor,
        payer=payer,
        recipient=recipient,
        slippage_bps=slippage_bps,
        deadline_seconds=deadline_seconds,
    )
    with PeachFundingQuoteClient(config, transport=transport) as client:
        return client.quote_eurc_to_usdc(request)
