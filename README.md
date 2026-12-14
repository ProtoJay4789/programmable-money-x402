# programmable-money-x402

**An x402 payment gateway on Arc — an API that charges agents USDC per request, with no API keys and no signup.**
Built by **Jordan Jones**, GenTech Labs.

An agent calls your endpoint. It gets `HTTP 402 Payment Required` with a price. It pays USDC on Arc, retries,
and gets the data. Settlement is sub-second and the fee is paid in USDC, because Arc uses USDC as its native
gas token.

```
Agent ──► GET /v1/price ──► 402 + invoice (amount, recipient, reference)
  │                              │
  │                        pays USDC on Arc
  ▼                              ▼
paid data  ◄──────────  proof verified, access granted
```

## Verified status (2026-12-11)

Everything below was run against this repository, not asserted from a design doc.

| What | Result |
|---|---|
| Gateway test suite | **57 passed** on a clean clone, 0.45 s (`cd gateway && pytest tests/ -q`) |
| End-to-end paid loop | `examples/agent_demo.py` returned `payment_mode: "x402"` on `/v1/price`, `/v1/analyze`, `/v1/stream` |
| 402 challenge shape | `/v1/price` returns HTTP 402 with amount, recipient, reference, 30-minute validity |
| Agent wallet contract | deployed on Arc testnet, tx `0x3b60…6d85` — status success, block 55,009,063, gas 1,757,302, 7,880 bytes of runtime code |

## What does not work yet — read this before trusting it with money

- **Proof verification is HMAC simulation only.** The gateway signs and verifies a shared-secret proof so the
  flow can be exercised end to end. **EIP-3009 `transferWithAuthorization` is not implemented.** No real USDC
  moves in any path in this repository.
- **The SDK has no tests of its own.** `sdk/client.py` is exercised only by `examples/agent_demo.py`.
- **Arc testnet only.** Chain name is a string literal in nine places; there is no chain registry, and no
  mainnet deployment.
- **`docs/arc-mainnet-funding-quote.md`** is a design note, not code. It records the audit that produced the
  list above, including three defects found in the buyer path.

Fixing the first item is the only thing standing between this and real settlement.

## Quickstart

```bash
cd gateway
pip install -e ".[test]"
cp .env.example .env          # set RECIPIENT_ADDRESS to your Arc wallet
python3 -m pytest tests/ -q   # 57 passed
python3 -m src.gateway        # serves on :8088
```

Then, in a second terminal — the agent side, which pays and retries by itself:

```bash
python3 examples/agent_demo.py    # points at :8095 by default; edit BASE_URL to match
```

## Components

| Path | What it is |
|---|---|
| `gateway/` | FastAPI middleware: 402 challenge → proof verification → paid response, plus `X-Tab-Voucher` streaming |
| `sdk/` | `X402Client` — turns any Python agent into an x402 payer in one call |
| `dashboard/` | Single-page playground: wallets, test transactions, the live flow |
| `examples/` | `agent_demo.py` — the end-to-end loop in 40 lines |
| `docs/` | The Arc mainnet readiness note and the audit behind it |

## Endpoints

| Endpoint | Method | Payment | Purpose |
|---|---|---|---|
| `/v1/health` | GET | none | chain, chain id, configured recipient |
| `/v1/price` | GET | 402 | token price by tier |
| `/v1/analyze` | GET | 402 | wallet risk analysis |
| `/v1/stream` | GET | 402 | metered data stream (tab billing) |
| `/v1/simulate-pay` | POST | none | mint a valid simulation proof |
| `/v1/verify` | POST | none | verify a proof |
| `/openapi.json` | GET | none | machine-readable spec, for agent discovery |

Three pricing tiers: `micro` $0.001 · `standard` $0.01 · `premium` $0.05.

## Design notes

- **Two payment modes, deliberately.** One-shot x402 for single calls; tab vouchers (`X-Tab-Voucher`) for
  streams, so an agent meters a long response instead of pre-paying blind.
- **Signature verified before state is written** in the tab path — a forged registration cannot poison the
  session cache.
- **Simulation mode is a first-class feature**, not a stub: the whole protocol is exercisable without funds,
  which is why the test suite runs in half a second.

## Repo notes

Canonical home since 2026-12-07, migrated from `Gentech-Labs/programmable-money-x402` (that account is being
retired). Built for Encode Club's Programmable Money Hackathon, Agentic Economy track; maintained since.

MIT.
