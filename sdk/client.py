"""
x402 Agent SDK — one call for any agent to pay x402 APIs.

The agent-side counterpart to the Arc x402 Gateway. An agent discovers a
paid endpoint, hits it, gets a 402 challenge, settles in USDC on Arc, and
retries with the proof — all in a few lines.

Usage:
    from sdk.client import X402Client

    client = X402Client(base_url="http://localhost:8088", recipient=RECIPIENT)
    data = client.get_paid("/v1/price", params={"symbol": "ETH", "tier": "standard"})

Simulation mode: the gateway's /v1/simulate-pay generates a valid HMAC proof
so the full flow works without real USDC.

Funding preflight (opt-in): pass a read-only wallet (``sdk.wallet.ERC20Reader``)
and, optionally, a funding-quote provider (``sdk.funding.PeachFundingQuoteProvider``).
When the 402 asks for more USDC than the wallet actually holds, the client fetches ONE
quote for a fixed EURC input and raises :class:`InsufficientUSDC` carrying it. It never
swaps, signs or retries on its own. When it cannot read a balance at all it records a
:class:`FundingPreflightUnavailable` (visible on ``last_funding_error`` and through the
optional callback) and then behaves exactly as it did before this feature existed — the
proof is sent. "I could not look" is reported as its own state, never as a shortfall and
never as a sufficient balance.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping

import httpx

from sdk.funding import FundingQuote, FundingRequirement, to_base_units
from sdk.networks import NETWORKS, NETWORKS_BY_CHAIN_ID, ArcNetwork, get_network

log = logging.getLogger(__name__)

__all__ = [
    "PaymentRequired",
    "InsufficientUSDC",
    "FundingPreflightUnavailable",
    "X402Client",
]


class PaymentRequired(Exception):
    """Raised when the server returns 402 with a payment challenge."""

    def __init__(self, challenge: dict[str, Any]):
        super().__init__("402 Payment Required")
        self.challenge = challenge


class FundingPreflightUnavailable(Exception):
    """The balance could not be read, so no shortfall was measured.

    This is deliberately NOT a shortfall: "I could not look" and "you do not have the
    money" lead to opposite decisions. The client records the instance on
    ``client.last_funding_error`` and, when a callback is configured, hands it to
    ``on_preflight_error``. The request then proceeds exactly as it did before this
    feature existed — the seller is still the authority on whether a proof is valid.
    """


class InsufficientUSDC(PaymentRequired):
    """A measured USDC shortfall. The payment was NOT attempted.

    Subclasses :class:`PaymentRequired`, so every existing
    ``except PaymentRequired`` still catches it — the new information rides along:

    * ``requirement`` — what was needed, what was found, in base units.
    * ``quote`` — a reviewable :class:`sdk.funding.FundingQuote`, or ``None``.
    * ``quote_error`` — why there is no quote, when there is none.

    Nothing has been executed. To proceed, fund the wallet (using the quote's prepared
    plan with your own wallet, after reviewing it) and call the request again: the
    preflight re-reads the balance every time.
    """

    def __init__(
        self,
        challenge: dict[str, Any],
        requirement: FundingRequirement,
        quote: FundingQuote | None = None,
        quote_error: str | None = None,
    ) -> None:
        super().__init__(challenge)
        self.requirement = requirement
        self.quote = quote
        self.quote_error = quote_error

    def __str__(self) -> str:
        requirement = self.requirement
        parts = [
            f"insufficient USDC on {requirement.network}: need {_format_units(requirement.required)}, "
            f"have {_format_units(requirement.available)}, short {_format_units(requirement.shortfall)}"
        ]
        if self.quote is None:
            parts.append(f"no funding quote ({self.quote_error or 'no provider configured'})")
        else:
            parts.append(
                f"funding quote {self.quote.quote_id}: {self.quote.amount_in_eurc} EURC -> "
                f"{self.quote.expect_amount_out_usdc} USDC (min {self.quote.min_amount_out_usdc}), "
                f"expires {self.quote.expires_at.isoformat()}, "
                f"covers shortfall: {'yes' if self.quote.covers_shortfall else 'no'}"
            )
        return "402 Payment Required - " + "; ".join(parts)


def _format_units(units: int, decimals: int = 6) -> str:
    sign = "-" if units < 0 else ""
    units = abs(int(units))
    whole, fraction = divmod(units, 10**decimals)
    return f"{sign}{whole}.{fraction:0{decimals}d}"


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _positive_amount(value: Any) -> str | None:
    """The challenge amount as a decimal string, or None when it is not a usable amount.

    ``float`` is refused: it cannot represent a decimal amount exactly, and this string is
    what gets signed into the proof.
    """
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        return None
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, str):
        try:
            amount = Decimal(value.strip())
        except InvalidOperation:
            return None
    else:
        return None
    if not amount.is_finite() or amount <= 0:
        return None
    return str(amount)


class X402Client:
    """Minimal x402 client — handles 402 challenge → proof → retry.

    Three optional, keyword-only pieces make the funding preflight work. All default to
    ``None``, and with all three unset nothing about the payment path changes: no RPC
    call, no quote call, no extra exception type.
    """

    def __init__(
        self,
        base_url: str,
        recipient: str,
        gateway_secret: str = "dev-secret-change-in-production",
        timeout: float = 15.0,
        *,
        network: str | int | ArcNetwork | None = None,
        wallet: Any | None = None,
        funding_quote_provider: Any | None = None,
        on_preflight_error: Callable[[Exception], None] | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.recipient = recipient
        self.gateway_secret = gateway_secret
        self.timeout = timeout
        self.network: ArcNetwork | None = get_network(network) if network is not None else None
        if wallet is not None:
            wallet_network = getattr(wallet, "network", None)
            if self.network is not None and wallet_network is not None:
                wallet_name = getattr(wallet_network, "name", None)
                if wallet_name != self.network.name:
                    raise ValueError(
                        f"wallet reads {wallet_name!r} but the client is configured for "
                        f"{self.network.name!r}; one of the two is wrong"
                    )
        self.wallet = wallet
        self.funding_quote_provider = funding_quote_provider
        self.on_preflight_error = on_preflight_error
        #: The last FundingPreflightUnavailable from a preflight, or None.
        self.last_funding_error: Exception | None = None
        self._client = httpx.Client(timeout=timeout, transport=transport)

    @property
    def payer(self) -> str | None:
        """The address the preflight reads balances for, when a wallet is configured."""
        return getattr(self.wallet, "address", None)

    # -- proof ----------------------------------------------------------------

    def _sign_proof(self, amount: str, valid_after: int, valid_before: int, nonce: str) -> str:
        """Sign a payment proof (simulation mode — same HMAC as the gateway).

        In production this is replaced by EIP-3009 transferWithAuthorization
        signed with the agent's Arc wallet key.
        """
        return hmac.new(
            self.gateway_secret.encode(),
            f"{amount}:{self.recipient}:{nonce}:{valid_after}:{valid_before}".encode(),
            hashlib.sha256,
        ).hexdigest()

    def _solve_challenge(self, challenge: dict[str, Any]) -> str:
        """Build an Authorization header that satisfies the 402 challenge.

        A challenge whose ``payment.amount`` is missing, non-numeric, non-finite or not
        positive is refused rather than signed: a proof carrying an amount the seller
        never asked for is a wrong payment, even when it is only a simulation proof.
        """
        payment = challenge.get("payment", {})
        amount = _positive_amount(payment.get("amount"))
        if amount is None:
            raise PaymentRequired(challenge)
        now = int(time.time())
        valid_after = now
        valid_before = now + 1800
        nonce = str(uuid.uuid4())

        signature = self._sign_proof(amount, valid_after, valid_before, nonce)
        proof = {
            # Without a configured network this stays the historical literal, so the
            # bytes an existing caller sends are unchanged. With a network configured
            # the proof names the chain it was funded on.
            "chain": self.network.name if self.network is not None else "arc-testnet",
            "token": "USDC",
            "amount": amount,
            "recipient": self.recipient,
            "validAfter": valid_after,
            "validBefore": valid_before,
            "nonce": nonce,
            "signature": signature,
        }
        return "x402 " + json.dumps(proof)

    # -- request --------------------------------------------------------------

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Make a request, auto-paying any 402 challenge."""
        url = self.base_url + path
        resp = self._client.request(method, url, **kwargs)

        if resp.status_code == 402:
            challenge = resp.json()
            self._preflight_funds(challenge)
            auth_header = self._solve_challenge(challenge)
            retry_kwargs = dict(kwargs)
            # Merge rather than pass `headers=` twice: the old code raised TypeError on
            # any retry that carried its own headers.
            headers = dict(retry_kwargs.pop("headers", None) or {})
            headers["Authorization"] = auth_header
            resp = self._client.request(method, url, headers=headers, **retry_kwargs)

        if resp.status_code == 402:
            raise PaymentRequired(resp.json())
        resp.raise_for_status()
        return resp.json()

    def get_paid(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def health(self) -> dict[str, Any]:
        return self._client.get(self.base_url + "/v1/health").json()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "X402Client":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- funding preflight ----------------------------------------------------

    def _preflight_funds(self, challenge: dict[str, Any]) -> None:
        """Raise InsufficientUSDC when the wallet cannot cover the challenge.

        No wallet configured -> return immediately (the pre-feature behaviour, byte for
        byte). Unreadable balance -> record, then return: an unreadable balance is not a
        shortfall, and the request proceeds as it did before.
        """
        if self.wallet is None:
            return
        self.last_funding_error = None

        try:
            network, required, payment = self._resolve_requirement(challenge)
        except FundingPreflightUnavailable as exc:
            self._note_preflight_error(exc)
            return

        try:
            available = int(self.wallet.usdc_balance())
        except Exception as exc:  # noqa: BLE001 - unreadable balance must not become a shortfall
            self._note_preflight_error(
                FundingPreflightUnavailable(
                    f"could not read the USDC balance on {network.name}: {_describe(exc)}"
                )
            )
            return
        if available < 0:
            self._note_preflight_error(
                FundingPreflightUnavailable(f"wallet returned a negative USDC balance ({available})")
            )
            return
        if available >= required:
            return

        requirement = FundingRequirement(
            network=network.name,
            chain_id=network.chain_id,
            token="USDC",
            required=required,
            available=available,
            shortfall=required - available,
            reference=str(payment.get("reference") or ""),
            challenge_expires_at=_as_int(payment.get("validBefore")) or 0,
        )

        quote, quote_error = self._request_funding_quote(requirement)
        raise InsufficientUSDC(
            challenge=challenge,
            requirement=requirement,
            quote=quote,
            quote_error=quote_error if quote is None else None,
        )

    def _request_funding_quote(
        self, requirement: FundingRequirement
    ) -> tuple[FundingQuote | None, str | None]:
        """Fetch at most ONE quote. Returns (quote, None) or (None, reason)."""
        if self.wallet is None:
            return None, "no wallet configured"
        if self.funding_quote_provider is None:
            return None, "no funding quote provider configured"
        try:
            eurc = int(self.wallet.eurc_balance())
        except Exception as exc:  # noqa: BLE001 - a failed EURC read must not block a read-only quote
            eurc = None
            self._note_preflight_error(
                FundingPreflightUnavailable(
                    f"could not read the EURC balance on {requirement.network}: {_describe(exc)}"
                )
            )
        if eurc == 0:
            return None, "wallet holds no EURC to fund from"
        payer = self.payer
        if payer is None:
            return None, "the configured wallet exposes no payer address"
        try:
            quote = self.funding_quote_provider.quote(requirement, payer=payer)
        except Exception as exc:  # noqa: BLE001 - a quote failure must never become a payment
            return None, f"funding quote failed: {_describe(exc)}"
        if quote is None:
            return None, "the funding quote provider returned no quote"
        return quote, None

    def _resolve_requirement(
        self, challenge: dict[str, Any]
    ) -> tuple[ArcNetwork, int, Mapping[str, Any]]:
        """Read the challenge into (network, required base units, payment object)."""
        payment = challenge.get("payment")
        if not isinstance(payment, Mapping):
            raise FundingPreflightUnavailable("the 402 challenge carries no payment object")

        token = payment.get("token", "USDC")
        if not isinstance(token, str) or token.upper() != "USDC":
            raise FundingPreflightUnavailable(
                f"the challenge asks for {token!r}; this preflight only measures USDC"
            )

        declared = self._declared_network(payment)
        network = self.network
        if network is None:
            if declared is None:
                raise FundingPreflightUnavailable(
                    "cannot resolve the paying network: the challenge names no network this "
                    "SDK knows and the client has none configured"
                )
            network = declared
        elif declared is not None and declared.name != network.name:
            raise FundingPreflightUnavailable(
                f"the challenge is for {declared.name} but the client is configured for "
                f"{network.name}; refusing to measure a balance on another chain"
            )
        # The wallet reads one chain; the challenge is about another. Comparing those two
        # numbers would produce a confident answer about the wrong balance, so refuse.
        wallet_network = getattr(self.wallet, "network", None)
        wallet_network_name = getattr(wallet_network, "name", None)
        if wallet_network_name is not None and wallet_network_name != network.name:
            raise FundingPreflightUnavailable(
                f"the challenge is for {network.name} but the wallet reads {wallet_network_name}; "
                f"refusing to compare balances across chains"
            )

        raw_amount = payment.get("amount")
        if raw_amount is None:
            raise FundingPreflightUnavailable("the 402 challenge carries no amount")
        # The chain's own USDC decimals are the unit of the balance we read. A challenge
        # that declares different ones cannot be compared to it: refuse rather than pick
        # one of two numbers that might silently mean different things.
        declared_decimals = payment.get("decimals")
        if declared_decimals is not None:
            if isinstance(declared_decimals, bool) or not isinstance(declared_decimals, int):
                raise FundingPreflightUnavailable(
                    f"the challenge's decimals field is not an int: {declared_decimals!r}"
                )
            if declared_decimals != network.usdc_decimals:
                raise FundingPreflightUnavailable(
                    f"the challenge declares {declared_decimals} decimals but USDC on "
                    f"{network.name} has {network.usdc_decimals}; refusing to compare units"
                )
        try:
            required = to_base_units(raw_amount, network.usdc_decimals)
        except ValueError as exc:
            raise FundingPreflightUnavailable(f"cannot read the challenge amount: {exc}") from None
        if required <= 0:
            raise FundingPreflightUnavailable(f"the challenge amount is not positive: {raw_amount!r}")
        return network, required, payment

    def _declared_network(self, payment: Mapping[str, Any]) -> ArcNetwork | None:
        """The network the challenge itself names, if it names one unambiguously."""
        by_chain_id: ArcNetwork | None = None
        chain_id = _as_int(payment.get("chain_id"))
        if chain_id is not None:
            by_chain_id = NETWORKS_BY_CHAIN_ID.get(chain_id)
            if by_chain_id is None:
                raise FundingPreflightUnavailable(
                    f"the challenge names chain id {chain_id}, which this SDK does not know"
                )

        by_name: ArcNetwork | None = None
        declared_name = payment.get("chain")
        if isinstance(declared_name, str) and declared_name.strip():
            by_name = NETWORKS.get(declared_name.strip().lower())
            if by_name is None:
                raise FundingPreflightUnavailable(
                    f"the challenge names network {declared_name!r}, which this SDK does not know"
                )

        if by_chain_id is not None and by_name is not None and by_chain_id.name != by_name.name:
            raise FundingPreflightUnavailable(
                f"the challenge names two different chains: {by_name.name} and "
                f"{by_chain_id.name} (chain {chain_id})"
            )
        return by_chain_id or by_name

    def _note_preflight_error(self, exc: Exception) -> None:
        self.last_funding_error = exc
        log.warning("x402 funding preflight unavailable: %s", exc)
        if self.on_preflight_error is not None:
            try:
                self.on_preflight_error(exc)
            except Exception:  # noqa: BLE001 - a caller's logger must not break the payment loop
                log.exception("on_preflight_error callback raised")


def _describe(exc: BaseException) -> str:
    """A short, credential-free description of an exception for a human-facing message."""
    message = str(exc).strip()
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__
