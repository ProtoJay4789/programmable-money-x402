"""Agent SDK — buyer-side helpers for paying x402 APIs on Arc.

Public surface:

* :class:`sdk.client.X402Client` — the 402 -> proof -> retry payment loop, with an
  opt-in funding preflight that raises :class:`sdk.client.InsufficientUSDC` carrying a
  reviewable :class:`sdk.funding.FundingQuote` when the wallet is short on USDC.
* :mod:`sdk.wallet` — read-only ERC-20 balance and allowance reads (no key, no signing).
* :mod:`sdk.networks` — the Arc network registry (testnet 5042002, mainnet 5042).
* :mod:`sdk.peach_funding_quote` — EURC -> USDC funding quotes from Peach's Arc
  aggregator, for a buyer that holds EURC but is short on USDC.
"""

from sdk.client import (  # noqa: F401  (re-exported API)
    FundingPreflightUnavailable,
    InsufficientUSDC,
    PaymentRequired,
    X402Client,
)
from sdk.funding import (  # noqa: F401  (re-exported API)
    FundingQuote,
    FundingQuoteProvider,
    FundingRequirement,
    FundingUnavailable,
    PeachFundingQuoteProvider,
)
from sdk.networks import (  # noqa: F401  (re-exported API)
    ARC_MAINNET,
    ARC_TESTNET,
    ArcNetwork,
    UnknownNetworkError,
    get_network,
)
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
from sdk.wallet import (  # noqa: F401  (re-exported API)
    ERC20Reader,
    UnknownTokenError,
    WalletNetworkError,
    WalletReadError,
)

__all__ = [
    "ARC_EURC",
    "ARC_USDC",
    "ARC_MAINNET",
    "ARC_TESTNET",
    "ArcNetwork",
    "ERC20Reader",
    "FundingPreflightUnavailable",
    "FundingQuote",
    "FundingQuoteProvider",
    "FundingRequirement",
    "FundingUnavailable",
    "InsufficientUSDC",
    "PaymentRequired",
    "PeachApiError",
    "PeachConfig",
    "PeachConfigError",
    "PeachFees",
    "PeachFundingQuote",
    "PeachFundingQuoteClient",
    "PeachFundingQuoteProvider",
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
    "UnknownNetworkError",
    "UnknownTokenError",
    "WalletNetworkError",
    "WalletReadError",
    "X402Client",
    "get_network",
    "quote_eurc_to_usdc",
]
