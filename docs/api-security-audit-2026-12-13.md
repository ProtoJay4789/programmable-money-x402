# API security audit — OWASP API Security Top 10 (2023) against this gateway

**Date:** 2026-12-13 · **Auditor:** Arthur (GenTech EDU) · **Method:** read the source, ran the suite
(63 tests), probed the running gateway. No external scanner, no penetration test, no testnet funds moved.

**Headline:** three defects found, all fixed in this tree, one of them critical — **the payment gate was
decorative in a deployed configuration** (§API6). Replay protection and CORS are also fixed.

## The finding that matters most

`/v1/simulate-pay` and `/v1/simulate-tab-voucher` were **unauthenticated and unconditional**, and both
return proofs the gateway accepts. Deployed as-is, anyone can mint free access to every paid endpoint.
This is worse than a replay gap because it needs no captured header at all.

**Fix:** `ALLOW_SIMULATION` defaults **off**; both routes answer `404` (not `403`, so a probe cannot tell
the route exists). Tests enable it explicitly in `tests/conftest.py`. Verified: with the flag unset,
`/v1/simulate-pay` → `404`.

## Results by category

| # | Category | Verdict | Evidence |
|---|---|---|---|
| API1 | Broken object level authorization | **N/A** | No per-object resources and no accounts. Access is the payment proof, not user identity. |
| API2 | Broken authentication | **PARTIAL** | Proofs are HMAC with a **shared gateway secret** — one secret for every caller, so any leaked proof is forgeable by anyone holding it. Production needs EIP-3009 per-signer verification (not implemented). |
| API3 | Broken object property authorization | **PASS (narrow)** | Responses are fixed shapes; no user-supplied field selection. |
| API4 | Unrestricted resource consumption | **GAP — not fixed** | **No rate limiting, no body-size cap, no request timeout.** A single client can saturate it. |
| API5 | Broken function level authorization | **PASS** | No admin routes. Every paid route uses the same dependency. |
| API6 | Unrestricted access to sensitive business flows | **FIXED (critical)** | Simulation endpoints minted valid proofs for free — see above. |
| API7 | Server-side request forgery | **PASS** | No user-supplied URL is fetched; the RPC endpoint is a config constant. |
| API8 | Security misconfiguration | **FIXED** | CORS paired `allow_origins=["*"]` with `allow_credentials=True` — invalid per spec, and browsers dropped the response. Now an explicit `CORS_ORIGINS` list, credentials only when set, methods and headers narrowed. |
| API9 | Improper inventory management | **PASS, by design** | `/openapi.json` is intentional: agents discover prices from it. It must never advertise simulation routes in production — the 404 gate covers this. |
| API10 | Unsafe consumption of third-party APIs | **UNVERIFIED** | The Arc RPC URL is trusted as configured; no read timeout was measured on it. |
| — | Replay (not in the Top 10) | **FIXED** | `verify_proof()` checked the signature and the time window only, so one proof bought unlimited requests for its whole 30-minute life. Now a seen-nonce store, checked **after** the signature so a forger cannot burn a nonce, recorded only on success. |

## What the tests prove now (63 passing, 6 new)
1. The same proof is rejected the second time.
2. Two distinct proofs are both accepted.
3. A forged signature does not consume the nonce it cannot sign for.
4. An expired nonce is forgotten.
5. CORS is never constructed with wildcard origin plus credentials.
6. With `ALLOW_SIMULATION` off, both simulation routes answer `404`.

## Remaining gaps, in priority order
1. **Rate limiting and body caps (API4).** Nothing throttles a client. I measured the absence; I did not
   build the fix. This is the next real piece of work.
2. **The nonce store is in-process.** One worker is protected; **two workers are not** — a proof can
   replay across processes. Needs Redis or a shared store, or a single pinned worker.
3. **EIP-3009 is not implemented.** Proof verification is shared-secret simulation. Until it exists this
   gateway cannot move real value, which is stated in the README.
4. **No read timeout on the RPC** (API10), unmeasured rather than assumed safe.

## Limits of this audit
- **No penetration test was run.** These are code-reading findings plus unit-level proof of the fixes.
- **The critical finding is a configuration condition**, not an exploit I executed against a live host:
  it holds whenever the simulation flag is off, which is now the default, and it held by default before.
- **Only the gateway was audited.** `sdk/client.py` and `dashboard/` were not reviewed here.
- **One control run was blocked by approval and not repeated:** proving the new tests fail on pre-patch
  code. The import-time failure was observed once; the tidier behavioural control was not completed, so
  it is not claimed.

Source: the OWASP API Security Top 10 (2023) categories, applied by hand. This document is evidence of
what was checked and what was not — not a certification.
