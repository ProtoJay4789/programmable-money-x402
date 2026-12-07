"""Agent SDK — buyer-side helpers for paying x402 APIs on Arc.

Public surface:

* :class:`sdk.client.X402Client` — the 402 -> proof -> retry payment loop.
* :mod:`sdk.peach_funding_quote` — EURC -> USDC funding quotes from Peach's
  Arc aggregator, for a buyer that holds EURC but is short on USDC.
"""

from sdk.peach_funding_quote import (  # noqa: F401  (re-exported API)
    ARC_EURC,
    ARC_USDC,
    PeachApiError,
    PeachConfig,
    PeachConfigError,
    PeachFees,
    PeachFundingQuote,
    PeachFundingQuoteClient,
    PeachFundingQuoteRequest,
    PeachHTTPError,
    PeachMalformedResponseError,
    PeachQuoteError,
    PeachQuoteMismatchError,
    PeachQuoteTimeoutError,
    PeachRequestError,
    PeachTransactionPlan,
    PeachTransportError,
    PeachUnsupportedPairError,
    quote_eurc_to_usdc,
)

__all__ = [
    "ARC_EURC",
    "ARC_USDC",
    "PeachApiError",
    "PeachConfig",
    "PeachConfigError",
    "PeachFees",
    "PeachFundingQuote",
    "PeachFundingQuoteClient",
    "PeachFundingQuoteRequest",
    "PeachHTTPError",
    "PeachMalformedResponseError",
    "PeachQuoteError",
    "PeachQuoteMismatchError",
    "PeachQuoteTimeoutError",
    "PeachRequestError",
    "PeachTransactionPlan",
    "PeachTransportError",
    "PeachUnsupportedPairError",
    "quote_eurc_to_usdc",
]
