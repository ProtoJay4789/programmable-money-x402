"""Funding quotes for a measured USDC shortfall — a review object, never a swap.

When the buyer wallet cannot cover a 402, this module turns "you are short" into
something a human (or a calling agent) can actually review: the quote id, the fixed EURC
input, the USDC output, the fees, and the expiry — plus the router-prepared transaction
plan, unsigned, for the caller's own wallet to execute.

**What this module does not do:** it does not approve, sign, broadcast, retry or cache a
swap. There is no code path here that submits a transaction. Peach's own contract is that
the caller reviews, signs and submits; widening slippage or re-quoting behind the user
would be exactly the wrong behaviour for a money path.

The Peach adapter (``sdk.peach_funding_quote``) owns the wire format, validation and
error taxonomy. This module adds the two things the payment flow needs — a typed
:class:`FundingRequirement` and a provider-neutral :class:`FundingQuote` — so
``sdk.client`` can stay independent of any one provider.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Protocol

from sdk.peach_funding_quote import (
    ARC_MAINNET_CHAIN_ID,
    PeachConfig,
    PeachFundingQuote,
    PeachFundingQuoteClient,
    PeachFundingQuoteRequest,
)

__all__ = [
    "FundingUnavailable",
    "FundingRequirement",
    "FundingQuote",
    "FundingQuoteProvider",
    "PeachFundingQuoteProvider",
    "to_base_units",
    "from_base_units",
]

_FEE_FIELDS = (
    "custom_fee_bps",
    "custom_fee_amount",
    "integrator_fee_amount",
    "protocol_fee_amount",
    "protocol_cut_bps",
    "total_fee_amount",
)

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


# --- money units -------------------------------------------------------------


def _coerce_decimal(value: Any, field_name: str) -> Decimal:
    """A Decimal from int/str/Decimal, never from float. Raises ValueError otherwise."""
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(
            f"{field_name} must be an int, a decimal string or a Decimal (a float cannot "
            f"represent money exactly); got {value!r}"
        )
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, str):
        try:
            amount = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError(f"{field_name} is not a decimal number: {value!r}") from None
    else:
        raise ValueError(f"{field_name} must be an int, a decimal string or a Decimal, got {type(value).__name__}")
    if not amount.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return amount


def to_base_units(value: Any, decimals: int) -> int:
    """Scale a decimal amount to integer base units EXACTLY, at any magnitude.

    ``amount * 10**decimals`` runs through the ambient Decimal context (28 significant
    digits), which silently rounds a large amount before ``int()`` — and a rounded
    payment amount is a wrong payment. Reading the coefficient off ``as_tuple()`` is
    exact. Mirrors the adapter's conversion; a shared test asserts the two agree.
    """
    if isinstance(decimals, bool) or not isinstance(decimals, int) or not (0 <= decimals <= 36):
        raise ValueError(f"decimals must be an int in 0..36, got {decimals!r}")
    amount = _coerce_decimal(value, "amount")
    if amount < 0:
        raise ValueError(f"amount must not be negative, got {value!r}")
    _, digits, exponent = amount.as_tuple()
    coefficient = int("".join(str(digit) for digit in digits)) if digits else 0
    shift = int(exponent) + decimals
    if shift < 0:
        raise ValueError(f"amount {value!r} is finer than {decimals} decimal places")
    return coefficient * 10**shift


def from_base_units(units: int, decimals: int) -> Decimal:
    """Exact Decimal for integer base units. Constructed digit-by-digit, no rounding."""
    if isinstance(units, bool) or not isinstance(units, int):
        raise ValueError(f"units must be an int, got {units!r}")
    if units < 0:
        raise ValueError(f"units must not be negative, got {units!r}")
    if isinstance(decimals, bool) or not isinstance(decimals, int) or not (0 <= decimals <= 36):
        raise ValueError(f"decimals must be an int in 0..36, got {decimals!r}")
    return Decimal((0, tuple(int(character) for character in str(units)), -decimals))


# --- the contract between the payment flow and any quote provider ------------


class FundingUnavailable(Exception):
    """The provider cannot quote THIS requirement (wrong network or pair).

    Distinct from a failure: the provider is healthy, the shortfall is real, and the
    answer is "no quote is possible here". The payment flow reports the reason and stops.
    """


@dataclass(frozen=True)
class FundingRequirement:
    """What the 402 asked for and what the wallet measured — all in USDC base units."""

    network: str
    chain_id: int
    token: str
    required: int
    available: int
    shortfall: int
    reference: str
    challenge_expires_at: int

    def __post_init__(self) -> None:
        for name in ("required", "available", "shortfall"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative int, got {value!r}")
        if self.shortfall != self.required - self.available:
            raise ValueError(
                f"shortfall {self.shortfall} does not equal required - available "
                f"({self.required} - {self.available})"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "chain_id": self.chain_id,
            "token": self.token,
            "required": self.required,
            "available": self.available,
            "shortfall": self.shortfall,
            "reference": self.reference,
            "challenge_expires_at": self.challenge_expires_at,
        }


@dataclass(frozen=True)
class FundingQuote:
    """A reviewable quote. This object is a proposal; nothing has been executed."""

    provider: str
    quote_id: str
    network: str
    chain_id: int
    from_token: str
    to_token: str
    amount_in: int
    expect_amount_out: int
    min_amount_out: int
    fee_amount: int
    fees: Mapping[str, int]
    quote_ts_ms: int
    expires_at: datetime
    expires_at_unix: int
    #: True only when ``available + min_amount_out`` covers the invoice. The guaranteed
    #: minimum is used, not the expected output: a "yes" here must survive the worst case
    #: the provider itself committed to.
    covers_shortfall: bool
    input_decimals: int = 6
    output_decimals: int = 6
    tx: Any = None          # provider's prepared, UNSIGNED transaction plan
    source: Any = None      # the provider's own quote object, for anything not normalised
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def amount_in_eurc(self) -> Decimal:
        return from_base_units(self.amount_in, self.input_decimals)

    @property
    def expect_amount_out_usdc(self) -> Decimal:
        return from_base_units(self.expect_amount_out, self.output_decimals)

    @property
    def min_amount_out_usdc(self) -> Decimal:
        return from_base_units(self.min_amount_out, self.output_decimals)

    def is_expired(self, now: datetime | None = None) -> bool:
        """True once the quote's derived expiry has passed.

        Strictly a comparison against ``expires_at``. The provider's own
        ``must_refetch()`` is stricter (it refuses inside a clock-skew band), so a caller
        deciding whether to execute should prefer ``source.must_refetch()`` when the
        provider exposes it. Either way the signed deadline inside the transaction data is
        authoritative, and only the executing wallet can confirm it.
        """
        moment = now or datetime.now(tz=timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment >= self.expires_at

    def review_lines(self) -> list[str]:
        """Labelled lines for a human to read before deciding anything."""
        fee_bits = ", ".join(f"{name}={value}" for name, value in sorted(self.fees.items()) if name != "total_fee_amount")
        lines = [
            f"provider: {self.provider}",
            f"quote id: {self.quote_id}",
            f"network: {self.network} (chain {self.chain_id})",
            f"{self.from_token} in: {self.amount_in_eurc} ({self.amount_in} base units)",
            f"{self.to_token} out: {self.expect_amount_out_usdc} expected, {self.min_amount_out_usdc} minimum",
            f"fees: {from_base_units(self.fee_amount, self.output_decimals)} {self.to_token} ({fee_bits})",
            f"expires: {self.expires_at.isoformat()} (unix {self.expires_at_unix})",
            f"covers shortfall at the guaranteed minimum output: "
            f"{'yes' if self.covers_shortfall else 'NO - the fixed input is too small'}",
        ]
        if self.tx is not None:
            lines.append("plan: prepared and UNSIGNED by the provider; execute it with your own wallet")
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "quote_id": self.quote_id,
            "network": self.network,
            "chain_id": self.chain_id,
            "from_token": self.from_token,
            "to_token": self.to_token,
            "amount_in": self.amount_in,
            "amount_in_eurc": str(self.amount_in_eurc),
            "expect_amount_out": self.expect_amount_out,
            "expect_amount_out_usdc": str(self.expect_amount_out_usdc),
            "min_amount_out": self.min_amount_out,
            "min_amount_out_usdc": str(self.min_amount_out_usdc),
            "fee_amount": self.fee_amount,
            "fees": dict(self.fees),
            "quote_ts_ms": self.quote_ts_ms,
            "expires_at": self.expires_at.isoformat(),
            "expires_at_unix": self.expires_at_unix,
            "covers_shortfall": self.covers_shortfall,
            "has_prepared_tx": self.tx is not None,
        }


class FundingQuoteProvider(Protocol):
    """What ``X402Client`` needs from any funding-quote provider."""

    name: str

    def quote(self, requirement: FundingRequirement, *, payer: str) -> FundingQuote:
        """Quote this requirement for ``payer``, or raise :class:`FundingUnavailable`."""
        ...


class PeachFundingQuoteProvider:
    """Peach's EURC -> USDC aggregator, behind the provider protocol.

    ``amount_eurc`` is the **fixed EURC input** the caller chose to review — it is never
    derived from the shortfall behind their back, because deriving it would mean
    assuming an exchange rate and quietly deciding how much of their EURC to spend.
    Set it once, deliberately.
    """

    name = "peach"

    def __init__(
        self,
        amount_eurc: Decimal | int | str,
        *,
        client: PeachFundingQuoteClient | None = None,
        recipient: str | None = None,
    ) -> None:
        amount = _coerce_decimal(amount_eurc, "amount_eurc")
        if amount <= 0:
            raise ValueError(f"amount_eurc must be positive, got {amount}")
        to_base_units(amount, 6)  # refuses an amount finer than EURC's base unit
        if recipient is not None and not (isinstance(recipient, str) and _ADDRESS_RE.match(recipient)):
            raise ValueError(f"recipient must be a 0x-prefixed 40-hex address, got {recipient!r}")
        self.amount_eurc = amount
        self.client = client
        self.recipient = recipient

    def quote(self, requirement: FundingRequirement, *, payer: str) -> FundingQuote:
        if requirement.chain_id != ARC_MAINNET_CHAIN_ID:
            raise FundingUnavailable(
                f"Peach quotes Arc mainnet only (chain {ARC_MAINNET_CHAIN_ID}); this challenge is "
                f"{requirement.network} (chain {requirement.chain_id})"
            )
        request = PeachFundingQuoteRequest(
            amount_eurc=self.amount_eurc,
            executor=payer,
            payer=payer,  # direct swap: the payer is the executor
            recipient=self.recipient,
        )
        if self.client is not None:
            peach_quote = self.client.quote_eurc_to_usdc(request)
        else:
            # One-shot client: config comes from the environment (PEACH_ARC_BASE_URL,
            # PEACH_API_KEY, PEACH_TIMEOUT_SECONDS) and is closed before returning.
            with PeachFundingQuoteClient(PeachConfig.from_env()) as ephemeral:
                peach_quote = ephemeral.quote_eurc_to_usdc(request)
        return _quote_from_peach(peach_quote, requirement)

    def __repr__(self) -> str:
        return (
            f"PeachFundingQuoteProvider(amount_eurc={self.amount_eurc}, "
            f"recipient={self.recipient!r}, client={'injected' if self.client else 'from_env'})"
        )


def _quote_from_peach(peach_quote: PeachFundingQuote, requirement: FundingRequirement) -> FundingQuote:
    fees = {name: getattr(peach_quote.fees, name) for name in _FEE_FIELDS}
    return FundingQuote(
        provider="peach",
        quote_id=peach_quote.quote_id,
        network=requirement.network,
        chain_id=requirement.chain_id,
        from_token="EURC",
        to_token="USDC",
        amount_in=peach_quote.amount_in,
        expect_amount_out=peach_quote.expect_amount_out,
        min_amount_out=peach_quote.tx.amount_out_min,
        fee_amount=peach_quote.fees.total_fee_amount,
        fees=fees,
        quote_ts_ms=peach_quote.quote_ts_ms,
        expires_at=peach_quote.expires_at,
        expires_at_unix=peach_quote.expires_at_unix,
        covers_shortfall=requirement.available + peach_quote.tx.amount_out_min >= requirement.required,
        input_decimals=peach_quote.input_decimals,
        output_decimals=peach_quote.output_decimals,
        tx=peach_quote.tx,
        source=peach_quote,
        raw=peach_quote.raw,
    )
