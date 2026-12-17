# TypeScript example — a funding quote on a measured USDC shortfall

A small, runnable buyer: it calls a paid endpoint, gets a **402**, discovers it is **short
on USDC**, is shown a **Peach EURC → USDC funding quote**, is funded, and **retries** —
over the same client, with a fresh challenge and a fresh proof.

It runs with **no credentials and no network** (`npm run demo`), or live against a real
gateway, RPC and aggregator (`npm run demo:live`).

```
npm install
npm run demo            # mock gateway + chain + aggregator, no keys, no network
npm run demo:stale      # the same flow, quoted an hour ago  -> stops, flags the expiry
npm run demo -- --quote-error   # the aggregator refuses     -> shortfall with a reason
npm run demo:live       # real gateway / RPC / Peach (env vars below)
```

Exit codes: `0` paid · `2` still short after the funding step (nothing paid) · `1` error.

**Live mode signs the same simulation proof the repo's gateway verifies** (HMAC with the
shared secret). It is meant for a gateway running that verifier — the local dev gateway, or
a deployment using the same secret. It does **not** implement EIP-3009 / a production
facilitator: against a gateway that expects a real signed authorization, the retry will be
refused with a 402 and the run exits non-zero. Nothing here pretends otherwise.

## What this example does and does not do

**Does:** read the 402 challenge, read the payer's USDC balance with `eth_call`, read the
EURC balance, fetch exactly one quote for a **fixed EURC input you chose**, print it for
review, and — after the wallet is funded by someone else — re-read the balance and pay.

**Does not:** approve, sign or broadcast a swap. There is no code path here that submits a
transaction. The quote's transaction plan is displayed **unsigned**; executing it is your
own wallet's job, after you have read it. It also does not decode `tx.data`, so the minimum
output and the deadline it shows are the provider's *stated* values from the envelope —
re-check both on chain before you execute anything. A quote is never cached, never re-used across
requests, and never re-fetched behind your back — an expired quote is flagged and the run
stops.

This is an **example**, not a published package: it mirrors the Python SDK's preflight
(`sdk/client.py`, `sdk/funding.py`, `sdk/wallet.py`) in TypeScript so the flow can be read
in one sitting. The Python modules remain the reference implementation.

## Environment variables (live mode)

| Variable | Default | Meaning |
|---|---|---|
| `X402_GATEWAY_URL` | `http://localhost:8088` | Gateway base URL |
| `X402_PATH` | `/v1/price` | Paid endpoint to call |
| `X402_RECIPIENT` | *required* | Seller address the proof pays |
| `X402_GATEWAY_SECRET` | *required* | HMAC secret for the simulation proof (use `dev-secret-change-in-production` only for the local dev gateway) |
| `ARC_NETWORK` | *required* | `arc-mainnet` or `arc-testnet` |
| `ARC_RPC_URL` | the registry entry's RPC | JSON-RPC endpoint used to read balances |
| `PAYER_ADDRESS` | *required* | The wallet whose balances are read (read-only; no key) |
| `EURC_AMOUNT` | `25` | The **fixed EURC input** to quote — decimal string, e.g. `25` or `2.5` |
| `PEACH_ARC_BASE_URL` | `https://api.peach.ag/arc` | Aggregator base URL |
| `PEACH_API_KEY` | unset | Sent as `apikey`; never printed, never stored on the quote |
| `PEACH_TIMEOUT_SECONDS` | `8` | Quote request timeout |

`--wait SECONDS` (live only): after printing the quote, poll the USDC balance for that
long instead of reading it once.

There is no fallback from live to mock. A live run with a missing variable fails and says
which one — a mock that looks live is worse than an error.

## Arc mainnet caveats

- **Peach quotes Arc mainnet only.** On `arc-testnet` the run reports a shortfall with the
  reason and no quote (`Peach quotes Arc mainnet only`). It does not silently quote anyway.
- **Two USDC decimals.** On Arc the **native** USDC gas token uses **18** decimals while
  the **USDC ERC-20** interface uses **6**. Every amount here is ERC-20 base units (6 dp).
- **Gas is not modelled.** The quote covers the ERC-20 side of the swap; the QUOTE is not a
  cost estimate for the whole journey to a paid request.
- **The expiry is derived, not authoritative.** `expiresAtUnix` is `quote_ts + deadline_secs`
  — the deadline **we asked for**. The deadline actually signed into the plan lives inside
  `tx.data`, which this example does not decode (`signedDeadlineDecoded` is always `false`),
  so the derived number can be **later** than the signed one. `refetchBeforeUse()` fires 30 s
  early as a heuristic, not a guarantee, and nothing here claims a quote is on-chain valid:
  re-check the signed deadline before executing anything.
- **Addresses were verified out of band** (docs.arc.io plus live `eth_chainId` / `decimals()`
  on 2026-12-07) and are checked at runtime only by the reader's chain-id check.
- **A quote is not a receipt.** Nothing has moved until the executing wallet's transaction
  lands; this example never claims otherwise.
- **One quote per shortfall.** No re-quote loop, no slippage widening, no retry on error.

## Files

| File | What it is |
|---|---|
| `src/main.ts` | The four stages: call → shortfall + quote → fund → retry |
| `src/x402.ts` | Challenge parsing, the simulation HMAC proof, the 402 retry loop |
| `src/balance.ts` | Read-only ERC-20 `balanceOf` over JSON-RPC; refuses instead of returning 0 |
| `src/peach.ts` | The aggregator request, payload validation, expiry, review lines |
| `src/money.ts` | Exact decimal → base-unit arithmetic (no floats near money) |
| `src/networks.ts` | The Arc registry (mainnet + testnet), same values as `sdk/networks.py` |
| `src/mock.ts`, `src/peach-fixture.ts` | The fake gateway, chain and aggregator used by `--mock` |

## Evidence this example works

**Captured output, commands and a real provider payload: [`EVIDENCE.md`](EVIDENCE.md).**
It holds the verbatim `tsc` and demo transcripts, the full four-stage mock run, the
stale-quote stop, the `code 5010` refusal, the live quote capture (with its sha256), the
parser's output on those real bytes, and the seven-value arithmetic parity table against
`sdk/funding.py`. Re-run the commands in it to reproduce each one.

Inlined here so this file stands on its own — the mock run, verbatim:

```
$ npm run demo
x402 buyer demo — funding quote before payment
  mode              : mock (no keys, no network)
  network           : arc-mainnet (chain 5042)
  gateway           : https://gw.mock/v1/price
  payer             : 0x000000000000000000000000000000000000002a
  fixed EURC input  : 25.000000 EURC

=== stage 1 — GET the paid endpoint (expect 402, then a measured check)
  402 asks for............ 0.010000 USDC on arc-mainnet
  wallet holds............ 0.000000 USDC
  preflight............... SHORT by 0.010000 USDC — no proof will be sent
  wallet holds............ 25.000000 EURC

=== stage 2 — funding quote for review (read-only; nothing is signed, approved or sent)
  provider: peach
  quote id: 0xabababababababababababababababababababababababababababababababab
  network: arc-mainnet (chain 5042)
  EURC in: 25.000000 (25000000 base units)
  USDC out: 26.789400 expected, 26.655453 minimum
  fees: 0.270600 USDC (custom 270600 base units @ 100 bps)
  derived expiry: 2026-12-07T19:43:21.000Z (unix 1796672601) - quote_ts + the deadline we requested, NOT the signed deadline
  covers shortfall at the returned tx plan's minimum: yes at the quoted minimum (tx.amount_out_min) - neither tx.data nor the signed deadline is decoded here, so re-check both before executing
  plan: prepared and UNSIGNED by the provider (0xb3401Af65D38cc51cAeC2DaC2D75cbC33525023d, 8 bytes); execute it with your own wallet
  Note: the derived expiry is an estimate. The deadline signed into tx.data is the
  authoritative one and this example does not decode it — verify it before executing.

=== stage 3 — fund the wallet, then retry the SAME flow
  mock: simulating an EXTERNAL funding event of 0.010000 USDC (the buyer's own wallet does this; the SDK never does)

=== stage 4 — retry (fresh challenge, fresh proof, fresh balance read)
  wallet holds............ 0.010000 USDC
  preflight............... sufficient — paying

=== paid
  response................ {"paid":true,"symbol":"ETH","price_usd":"3412.55"}
  quote used.............. none — a funded wallet needs no funding quote
exit=0
```

`npm run typecheck` (`tsc --noEmit`, strict) prints nothing and exits 0. The example's
decimal→base-unit functions against `sdk/funding.py` on the same seven values:

```
$ python - (sdk/funding.py) vs $ node (example money.ts)
MATCH '1': py=1000000/1.000000  ts=1000000/1.000000
MATCH '0.000001': py=1/0.000001  ts=1/0.000001
MATCH '25': py=25000000/25.000000  ts=25000000/25.000000
MATCH '0.01': py=10000/0.010000  ts=10000/0.010000
MATCH '123456789.123456': py=123456789123456/123456789.123456  ts=123456789123456/123456789.123456
MATCH '1899912345678901234567890123456789.123456': py=1899912345678901234567890123456789123456/1899912345678901234567890123456789.123456  ts=1899912345678901234567890123456789123456/1899912345678901234567890123456789.123456
MATCH '0.1': py=100000/0.100000  ts=100000/0.100000
```

What that evidence does **not** cover, stated so the section is not read as more than it is:

- no end-to-end run against a live gateway with a production facilitator (EIP-3009); this
  example signs the repo's HMAC simulation proof;
- no measurement of the Arc addresses or decimals here — they carry the parent audit's
  verification, recorded in `sdk/networks.py` and `docs/arc-mainnet-funding-quote.md`;
- no execution of the prepared transaction, by design: this example never submits one.
