# Evidence — funding-quote integration tests and the TypeScript example

Everything below is captured output from this card's run (2026-12-07 19:42 UTC), with the command that
produced it. Nothing in this file is transcribed from memory; re-run the commands to
reproduce it. Provider evidence is a **read-only** `GET /router/swap` (a quote request —
nothing is signed, approved or broadcast).

## 1. The Python suite

```text
$ python -m pytest sdk/tests -q
...............................................................          [100%]
208 passed in 0.50s
```

Baseline, measured on the same checkout before this card's test file existed
(`git stash -- sdk/tests/test_funding_flow_integration.py` → run → restore):

```text
$ mv sdk/tests/test_funding_flow_integration.py /tmp/keep_test.py   # file was untracked
$ python -m pytest sdk/tests -q
194 passed in 0.43s
$ mv /tmp/keep_test.py sdk/tests/test_funding_flow_integration.py
$ python -m pytest sdk/tests -q
208 passed in 0.50s
```

So `14` tests are added by `sdk/tests/test_funding_flow_integration.py` (194 → 208), and
the parent card t_c73bd279 reported the same `194` baseline in its own handoff.

The fake gateway in that file **recomputes the HMAC** and checks the amount, recipient,
chain and nonce against the invoice, so a client that signs nothing or signs the wrong
amount is refused rather than reported as paid (three tests exist for exactly that).

## 2. Mutation probe — the tests are not vacuous

Each mutant was applied to the SDK, the suite was run, and the tree was restored with
`git checkout`:

```text
$ # five deliberate mutants, each reverted after the run
M1 never raise a shortfall                   9 failed, 4 passed in 0.30s
M2 proof names another chain                 3 failed, 10 passed in 0.27s
M4 quote id constant                         1 failed, 12 passed in 0.24s
M5 expiry never reported                     1 failed, 12 passed in 0.23s
M3 amount falls back to 1 (killed by test_buyer_flow) 11 failed, 196 passed in 0.58s

$ python -m pytest sdk/tests -q   # tree restored
207 passed in 0.45s
```

M3 is listed for honesty: the integration file alone does **not** kill it — the unit-level
`test_buyer_flow.py` does, which is where an invalid-amount challenge belongs.

## 3. The TypeScript example — type-check and runs

```text
$ npm run typecheck
exit=0 (no output above = no type errors)
```

```text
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

The two failure paths behave as documented — an expired quote stops the run, a refused
quote is reported as a shortfall:

```text
$ node dist/main.js --mock --stale-quote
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
  derived expiry: 2026-12-07T18:43:21.000Z (unix 1796669001) - quote_ts + the deadline we requested, NOT the signed deadline  [PAST]
  covers shortfall at the returned tx plan's minimum: UNKNOWN - this quote has passed its derived expiry; re-quote, then judge coverage
  plan: prepared and UNSIGNED by the provider (0xb3401Af65D38cc51cAeC2DaC2D75cbC33525023d, 8 bytes); execute it with your own wallet
  WARNING: this quote is past its DERIVED expiry. Re-quote before doing anything with it.

=== stage 3 — fund the wallet, then retry the SAME flow
  stopping: this quote is past its expiry. Re-run to fetch a fresh one.
  Nothing was paid, nothing was swapped.
exit=2
```

```text
$ node dist/main.js --mock --quote-error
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
  no quote................ Error: Peach refused the quote: no route for this size (code 5010, http 200)
  The shortfall is real and measured; there is simply no quote to show. Nothing was paid.

=== stage 3 — fund the wallet, then retry the SAME flow
  mock: no quote is available, so this run stops here. Nothing was paid, nothing was swapped.
exit=2
```


## 4. A real Peach quote, captured read-only

```
GET https://api.peach.ag/arc/router/swap
    ?from=0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1   (EURC, Arc mainnet)
    &target=0x3600000000000000000000000000000000000000 (USDC, Arc mainnet)
    &amount=25000000&executor=0xB6c0C5859Df4fA84bD17727e468e297006a05a3c
    &payer=0xB6c0C5859Df4fA84bD17727e468e297006a05a3c
    &recipient=0xB6c0C5859Df4fA84bD17727e468e297006a05a3c
    &by_amount_in=true&v=1001500&slippage_bps=50&deadline_secs=120
```

```text
HTTP 200
```


Fields from the captured body (`/tmp/evi/live_quote.json`, sha256 `799851defcffda57242249ff4a3e2b1f322ebe69e541592d36a5a6fa87bceb66`):

| Field | Value |
|---|---|
| `quote_id` | `0xb310806b20b14856987d5b45c4ad831bfb5d7405cc0f49da95294503ea8c3c15` |
| `quote_ts` | `1796672482783` (a JSON **number**, not a string) |
| `amount_in` | `25000000` (25 EURC, 6 dp) |
| `amount_out` | `27145526` |
| `expect_amount_out` | `27145526` |
| `custom_fee_bps` / `custom_fee_amount` | `0` / `0` |
| `tx.amount_out_min` | `27009798` |
| `contracts.execution_router` | `0x2528f3190603b85a155d48c31946703d71f921ed` |
| `execution_mode` / `execution_status` | `DIRECT_ALLOWANCE` / `TRANSACTION_READY` |
| `payer` = `executor` = `recipient` | `0xb6c0c5859df4fa84bd17727e468e297006a05a3c` |

## 5. The example's parser on that real payload

The captured body was fed back through the compiled `dist/peach.js` (the probe replaces only
the HTTP call, returning the captured bytes):

```text
$ node probe (real payload -> example parser)
would GET: https://api.peach.ag/arc/router/swap?from=0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1&target=0x36000000000000000000000000...
provider: peach
quote id: 0xb310806b20b14856987d5b45c4ad831bfb5d7405cc0f49da95294503ea8c3c15
network: arc-mainnet (chain 5042)
EURC in: 25.000000 (25000000 base units)
USDC out: 27.145526 expected, 27.009798 minimum
fees: 0.000000 USDC (custom 0 base units @ 0 bps)
derived expiry: 2026-12-07T19:43:22.000Z (unix 1796672602) - quote_ts + the deadline we requested, NOT the signed deadline
covers shortfall at the returned tx plan's minimum: yes at the quoted minimum (tx.amount_out_min) - neither tx.data nor the signed deadline is decoded here, so re-check both before executing
plan: prepared and UNSIGNED by the provider (0x2528f3190603b85a155d48c31946703d71f921ed, 1796 bytes); execute it with your own wallet
```


## 6. Money arithmetic parity with the Python SDK

Same seven values through `sdk/funding.py` and `examples/funding-quote-ts/src/money.ts`:

```text
$ python - (sdk/funding.py) vs $ node (example money.ts)
MATCH '1': py=1000000/1.000000  ts=1000000/1.000000
MATCH '0.000001': py=1/0.000001  ts=1/0.000001
MATCH '25': py=25000000/25.000000  ts=25000000/25.000000
MATCH '0.01': py=10000/0.010000  ts=10000/0.010000
MATCH '123456789.123456': py=123456789123456/123456789.123456  ts=123456789123456/123456789.123456
MATCH '1899912345678901234567890123456789.123456': py=1899912345678901234567890123456789123456/1899912345678901234567890123456789.123456  ts=1899912345678901234567890123456789123456/1899912345678901234567890123456789.123456
MATCH '0.1': py=100000/0.100000  ts=100000/0.100000
```


## 7. Sr gate

`scripts/sr_review.py` (kimi-k3.1-pro, **same-rail** — cross-model, not cross-provider):

| File | Rounds | Final |
|---|---|---|
| `examples/funding-quote-ts/src/peach.ts` | r1 CAUTION (4) · r2 BLOCKING (1) · r3 BLOCKING (2) → r4 | PASS |
| `examples/funding-quote-ts/src/x402.ts` | r1 BLOCKING (4) → r2 | PASS |
| `examples/funding-quote-ts/src/main.ts` | r1 CAUTION (1) · r2 BLOCKING (1) → r3 | PASS |
| `sdk/tests/test_funding_flow_integration.py` | r1 CAUTION (1: the fake gateway accepted any `x402 ` header) → fixed, re-run | see review record |
| `examples/funding-quote-ts/README.md`, `sdk/README.md` (prose) | see review record | see review record |

Findings fixed in this card, each now covered: unsigned `slippageBps` weakening the
slippage gate · a future-dated `quote_ts` accepted · coverage claimed next to an expired
quote · a failed EURC read reported as "no provider configured" · live mode silently
defaulting to the public dev secret · the proof naming the caller's network instead of the
challenge's · a 402-after-proof described as "no proof was sent".

## 8. What is NOT verified by this card

- **No live end-to-end run against a production facilitator.** The example signs the
  repo's HMAC simulation proof; a gateway expecting an EIP-3009 authorization is not
  exercised, and is not claimed to work.
- **The gateway's own verifier was not run here.** Gateway tests need `fastapi`/`web3`,
  which are absent from this host's venv (pre-existing, unchanged by this card).
- **Peach's expiry is not decoded.** The signed deadline inside `tx.data` is not read by
  either implementation; the expiry shown is derived from `quote_ts` + the requested
  deadline, and both READMEs say so.
- **Arc addresses and decimals were not re-measured by this card.** They carry the
  parent audit's verification (docs.arc.io + live `eth_chainId`/`decimals()`, 2026-12-07),
  recorded in `sdk/networks.py` and `docs/arc-mainnet-funding-quote.md`.
