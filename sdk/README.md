# Agent SDK

The buyer side: a minimal Python client that turns any agent into an x402
payer. It handles the full protocol loop automatically — call, get the 402
challenge, sign the payment proof, retry with `Authorization: x402 <proof>`,
return the paid data.

## Usage

```python
from sdk.client import X402Client

with X402Client(base_url="http://localhost:8088", recipient="0x...") as client:
    price = client.get_paid("/v1/price", params={"symbol": "ETH", "tier": "standard"})
    print(price)
```

## What It Does

1. Calls the endpoint (no payment header)
2. Server returns `402 Payment Required` with a challenge
3. Client signs a proof (HMAC in simulation mode; EIP-3009 in production)
4. Retries with `Authorization: x402 <proof>`
5. Returns the paid response

## Funding quotes — buy USDC with EURC on Arc

A buyer that holds EURC but is short on USDC can fetch a quote from Peach's Arc
aggregator before it decides anything:

```python
from decimal import Decimal
from sdk.peach_funding_quote import PeachConfig, quote_eurc_to_usdc

quote = quote_eurc_to_usdc(Decimal("25"), executor="0x...", config=PeachConfig(timeout_seconds=8))
print(quote.expect_amount_out_usdc, "USDC for", quote.amount_in_eurc, "EURC",
      "at", quote.rate, "after", quote.fees.total_fee_amount, "base units of fees",
      "expires", quote.expires_at.isoformat())
```

- **Quote only.** The module returns the quote plus the signed Direct-Allowance
  `tx` plan for inspection. It never approves, signs or broadcasts; settlement
  stays in the x402 payment flow.
- **Configuration** is `PeachConfig` (base URL, optional API key, timeout,
  slippage, deadline, optional `expected_execution_router` pin) or
  `PeachConfig.from_env()` reading `PEACH_ARC_BASE_URL`, `PEACH_API_KEY`,
  `PEACH_TIMEOUT_SECONDS`. No credentials in code.
- **Failure is explicit**: `PeachQuoteTimeoutError`, `PeachHTTPError`,
  `PeachApiError`, `PeachUnsupportedPairError` (provider code 5010),
  `PeachMalformedResponseError`, `PeachQuoteMismatchError`. A malformed or
  partial response is refused — never filled in with a zero.
- Amounts in are `int` (whole EURC), `Decimal` or decimal strings; `float` is
  rejected because it cannot represent money exactly.

## Wiring the quote into the payment flow (opt-in preflight)

The client can read the payer's own balances before it signs anything, and surface a
funding quote instead of sending a proof the wallet cannot fund. Both pieces are optional
and default to `None`: with neither configured, the payment path is unchanged — no RPC
call, no quote, no new exception.

```python
from sdk.client import InsufficientUSDC, X402Client
from sdk.funding import PeachFundingQuoteProvider
from sdk.networks import ARC_MAINNET
from sdk.wallet import ERC20Reader

wallet = ERC20Reader("0xYourWalletAddress", network=ARC_MAINNET)   # read-only, no key
provider = PeachFundingQuoteProvider(amount_eurc="25")             # the FIXED EURC input you chose

with X402Client(
    base_url="https://gateway.example",
    recipient="0xSellerAddress",
    network=ARC_MAINNET,
    wallet=wallet,
    funding_quote_provider=provider,
) as client:
    try:
        data = client.get_paid("/v1/price", params={"symbol": "ETH"})
    except InsufficientUSDC as exc:
        print(exc)                              # need / have / short, in USDC
        if exc.quote is not None:
            print("\n".join(exc.quote.review_lines()))   # quote id, EURC in, USDC out, fees, expiry
        # Nothing has been swapped or signed. Review the quote, fund the wallet with your
        # own tooling, then call get_paid() again — the preflight re-reads the balance.
```

What the preflight does, in order:

1. Reads the challenge's network, token and amount; converts the amount to USDC base units
   exactly (a `float` amount is refused, never rounded).
2. Reads `USDC` balance for the wallet address (chain id checked once per reader).
3. **Enough?** pay exactly as before.
4. **Short?** reads the `EURC` balance and asks the provider for ONE quote. It raises
   `InsufficientUSDC` carrying `requirement` (network, chain id, required, available,
   shortfall, reference, challenge expiry) and `quote` (or `quote_error`).
5. **Balance unreadable?** that is not a shortfall: the client records a
   `FundingPreflightUnavailable` on `client.last_funding_error`, optionally calls
   `on_preflight_error(exc)`, and the request proceeds as it did before.

Limits worth knowing, stated rather than implied:

- `InsufficientUSDC` subclasses `PaymentRequired`, so existing handlers keep working.
- One quote per shortfall; nothing is cached, re-quoted, approved, signed or broadcast.
- `quote.covers_shortfall` is `False` when the fixed EURC input cannot cover the invoice —
  the quote is still returned and flagged rather than hidden.
- Peach quotes Arc mainnet only; a testnet shortfall degrades to `quote=None` with the
  reason attached.
- Gas is not modelled: on Arc the native USDC gas token uses 18 decimals while the ERC-20
  interface uses 6, and the quote covers only the ERC-20 side.

## See Also

- `examples/agent_demo.py` — end-to-end demo against a live gateway
- `sdk/tests/test_peach_funding_quote.py` — mocked-adapter tests: success,
  malformed response, timeout and unsupported pair
- `sdk/tests/test_buyer_flow.py` — the preflight against a faked gateway, chain and Peach:
  sufficient balance, shortfall with a quote, unreadable balance, quote failure, retry headers
- `sdk/tests/test_wallet.py` — the read-only reader: request shape, chain check, and every
  failure mode that must raise instead of returning zero
- `docs/arc-mainnet-funding-quote.md` — the measured audit and design note behind this flow
