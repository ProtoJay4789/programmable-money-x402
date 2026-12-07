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

## See Also

- `examples/agent_demo.py` — end-to-end demo against a live gateway
- `sdk/tests/test_peach_funding_quote.py` — mocked-adapter tests: success,
  malformed response, timeout and unsupported pair
