# Agent SDK

The buyer side: a minimal Python client that lets an agent pay x402 APIs. It runs the
protocol loop — call, get the 402 challenge, sign the payment proof, retry with an
`Authorization: x402 <proof>` header, return the paid data.

Scope, stated plainly: the proof this client signs is the **HMAC simulation proof** the
gateway in `gateway/` verifies. On-chain EIP-3009 `transferWithAuthorization` (a production
facilitator) is **not implemented here** — `_sign_proof()` is the single place that would be
replaced, and nothing in this SDK settles on chain today.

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
3. Client signs a proof (the HMAC simulation proof — see the scope note above)
4. Retries with the proof in the `Authorization` header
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

- **Quote only.** The module returns the quote plus the Direct-Allowance `tx` plan for
  inspection. No code path in `sdk/peach_funding_quote.py`, `sdk/funding.py` or
  `sdk/client.py` approves, signs or broadcasts: there is no `eth_sendTransaction` /
  `sendRawTransaction` call and no key anywhere in the tree
  (`grep -nE 'approve|send_raw|broadcast|eth_sendTransaction|private_key' sdk/*.py`).
- **Configuration** is `PeachConfig` (base URL, optional API key, timeout,
  slippage, deadline, optional `expected_execution_router` pin) or
  `PeachConfig.from_env()` reading `PEACH_ARC_BASE_URL`, `PEACH_API_KEY`,
  `PEACH_TIMEOUT_SECONDS`. No key is written into the source; it is read from config or
  the environment (`PeachConfig.resolved_api_key()`), and it is removed from the request
  params recorded on a quote and from the messages of errors the adapter raises
  (covered in `sdk/tests/test_peach_funding_quote.py`).
- **Failure is explicit**: `PeachQuoteTimeoutError`, `PeachHTTPError`,
  `PeachApiError`, `PeachUnsupportedPairError` (provider code 5010),
  `PeachMalformedResponseError`, `PeachQuoteMismatchError`. A malformed or
  partial response is refused rather than filled in with a zero.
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

- `InsufficientUSDC` subclasses `PaymentRequired`, so an `except PaymentRequired` handler
  still catches it (asserted in `sdk/tests/test_buyer_flow.py`); the new fields ride along.
- One quote per shortfall; nothing is cached, re-quoted, approved, signed or broadcast
  (asserted on the provider's request count in both buyer-flow test files).
- A quote is never re-used across requests: each shortfall asks again, and an expired quote
  is reported with its expiry (`expires_at`, `is_expired()`) and is **not** silently
  refreshed — deciding to re-quote is the caller's call, not a side effect.
- `quote.covers_shortfall` is `False` when the fixed EURC input cannot cover the invoice —
  the quote is still returned and flagged rather than hidden.
- Peach quotes Arc mainnet only (`sdk/funding.py` refuses any other chain id with
  `FundingUnavailable`; the aggregator's documented Arc endpoint is
  https://docs.peach.ag/documentation/arc/aggregator/overview); a testnet shortfall
  degrades to `quote=None` with the reason attached.
- Gas is not modelled: on Arc the native USDC gas token uses 18 decimals while the ERC-20
  interface uses 6 (docs.arc.io, and recorded in the `sdk/networks.py` docstring), and the
  quote covers only the ERC-20 side.

## Environment variables

The preflight itself takes no secrets: a wallet address and an injected provider. Peach's
adapter reads its own configuration from the environment (`PeachConfig.from_env()`):

| Variable | Default | Meaning |
|---|---|---|
| `PEACH_ARC_BASE_URL` | `https://api.peach.ag/arc` | Aggregator base URL |
| `PEACH_API_KEY` | unset | Sent as `apikey`, scrubbed from every error and never stored on a quote |
| `PEACH_TIMEOUT_SECONDS` | `8` | Quote request timeout |

Live mode of the TypeScript example documents the rest (`X402_GATEWAY_URL`, `X402_PATH`,
`X402_RECIPIENT`, `X402_GATEWAY_SECRET`, `ARC_NETWORK`, `ARC_RPC_URL`, `PAYER_ADDRESS`,
`EURC_AMOUNT`) in `examples/funding-quote-ts/README.md`.

## Tests and the runnable example

Run: `python -m pytest sdk/tests -q` → **207 passed, 0 failed** (measured on this branch,
2026-12-07; `194` before the funding-quote tests were added). Gateway tests need
`fastapi`/`web3` and were not run here.

- `sdk/tests/test_funding_flow_integration.py` — the whole lifecycle on one client:
  402 → measured shortfall → one quote → fund → retry → paid, plus quote expiry, a quote
  error degrading to a shortfall, a second shortfall getting a *new* quote, and a final
  assertion that every RPC call in the flow is a read.
- `examples/funding-quote-ts/` — the same flow in TypeScript, runnable with no credentials
  (`npm run demo`) or live from env vars. It displays the quote and stops; it never swaps.

## See Also

- `examples/agent_demo.py` — end-to-end demo against a locally running gateway (not
  exercised in the run above)
- `sdk/tests/test_peach_funding_quote.py` — mocked-adapter tests: success,
  malformed response, timeout and unsupported pair
- `sdk/tests/test_buyer_flow.py` — the preflight against a faked gateway, chain and Peach:
  sufficient balance, shortfall with a quote, unreadable balance, quote failure, retry headers
- `sdk/tests/test_funding_flow_integration.py` — the lifecycle on one client: shortfall →
  quote → fund → retry → paid, quote expiry, quote errors, and no write path anywhere
- `sdk/tests/test_wallet.py` — the read-only reader: request shape, chain check, and every
  failure mode that must raise instead of returning zero
- `examples/funding-quote-ts/` — the same flow as a runnable TypeScript example
  (`npm run demo`, no credentials needed)
- `docs/arc-mainnet-funding-quote.md` — the measured audit and design note behind this flow
