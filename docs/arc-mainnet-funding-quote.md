# Arc mainnet readiness and the insufficient-USDC funding-quote hook

**Status:** design note — audit only. **No code is touched by this note.** Its only artifact is this markdown
file: `git log --oneline -- docs/` lists its revisions and `git show --stat` on each names this one path
(footprint recorded in Appendix D). Written 2026-12-07 against `main` @ `2152d2b`.
**Scope:** the buyer path in `sdk/client.py`, the 402 challenge shape it consumes from `gateway/src/`,
and the seam where a Peach EURC→USDC quote would attach. Responds to
[issue #1](https://github.com/ProtoJay4789/programmable-money-x402/issues/1).

---

## 0. TL;DR

1. **The buyer loop returns gated data end to end against our own gateway, and the gateway suite is green.**
   Run receipt: gateway on `127.0.0.1:8095`, `examples/agent_demo.py` received three JSON responses whose
   `payment_mode` is `"x402"` — the gateway's paid branch (2026-12-07T18:22Z, Appendix B). The 402 status codes
   and the proof bodies themselves were not captured; what is proved is that the gateway accepted the client's
   authorization three times. No funds move in that exchange (§3). `pytest tests/ -q` → **57 passed** in 0.45 s.
   The **SDK still has no tests of its own**, and the probe in Appendix A found three defects in this path (§1).
2. **Only Arc testnet exists in this repo, expressed as an environment default plus a string literal — with no
   registry behind either.** `"arc-testnet"` is hardcoded at **9 sites** (`grep -rn '"arc-testnet"' --include=*.py`): **1** in `sdk/client.py` (`:77`), **1** in
   `gateway/src/helpers.py` (`:47`), **4** in `gateway/src/gateway.py` (`:64,249,258,298`) and **3** in
   `gateway/tests/test_gateway.py` (`:37,90,277`) — 1+1+4+3 = 9. Chain ID and RPC come from two
   env defaults; nothing maps a chain ID to a name, RPC or token set. A `git ls-files`-wide grep for `5042`
   (excluding `5042002`) and for `0x3600…`/`0xbEf5…` returns **no text file outside this document**. A byte-level
   grep also matches `arc-presentation.pdf`; that PDF was **not text-extracted**, so what that byte sequence is
   inside it is unverified — it is not a text hit and I do not claim to know what it is. Mainnet is a
   **configuration absence**, not a flag that is off. The default testnet RPC in the repo (`rpc.testnet.arc.network`) **did not resolve from this
   host** on 2026-12-07, while the documented host `rpc.testnet.arc.io` answered (§2).
3. **The SDK does not check USDC balance or allowance — it cannot.** It holds no wallet, key or RPC client;
   the "payment" is an HMAC over a shared secret (`sdk/client.py:54–64`) and the gateway verifies the same HMAC
   (`gateway/src/helpers.py:65–91`). No funds move, so nothing can be short. This decides how the funding
   quote must be built (§3, §6-P1).
4. **Cleanest hook:** one call in `request()` between parsing the 402 and building the authorization
   (`sdk/client.py:93–95`), with the quoting capability **injected** at construction (`sdk/client.py:41–52`),
   so the SDK keeps zero hard dependency on Peach, plus a typed `InsufficientUSDC` carrying the shortfall (§5).
5. **Measure the economics before trusting the framing.** Our tiers are **$0.001 / $0.01 / $0.05**
   (`gateway/src/helpers.py:24–37`). We have **not** measured Peach's fee on an Arc mainnet EURC→USDC swap
   (the docs pages read publish no fee schedule; §8 Q3). If that fee is comparable to a 5-cent invoice, the
   quote is only honest as a **"top up your float"** prompt, never as per-invoice funding (§7-R1).

---

## 1. The buyer path, exactly as it is

| # | Step | Code |
|---|---|---|
| 1 | Construct client: base URL, recipient, shared gateway secret, timeout | `sdk/client.py:41–52` |
| 2 | `request()` sends the call with no payment header | `sdk/client.py:88–91` |
| 3 | On `402`, parse the body as the challenge | `sdk/client.py:93–94` |
| 4 | `_solve_challenge()` reads **only** `challenge["payment"]["amount"]` (default `"0.001"` if absent) | `sdk/client.py:66–69` |
| 5 | Builds a proof with `chain="arc-testnet"`, `token="USDC"`, `recipient=self.recipient`, a fresh 30-min window and a UUID nonce | `sdk/client.py:70–86` |
| 6 | Signs it with HMAC-SHA256 over `amount:recipient:nonce:validAfter:validBefore` | `sdk/client.py:54–64` |
| 7 | Retries the same request with `Authorization: x402 <json>` | `sdk/client.py:96–98` |
| 8 | A second `402` raises `PaymentRequired`; anything else is returned as JSON | `sdk/client.py:100–103` |

Challenge shape the gateway produces: `{version, payment{chain, chain_id, token, amount, recipient,
validAfter, validBefore, reference, tier, description}, instructions}` (`gateway/src/helpers.py:40–62`).

**Three defects in this path, each reproduced by the probe in Appendix A:**

- **The challenge is not authoritative.** Given a challenge declaring `chain: "arc-mainnet", chain_id: 5042,
  recipient: 0xSELLER_FROM_CHALLENGE, validBefore: 1900000000`, `_solve_challenge()` emits
  `chain: "arc-testnet"`, **no** `chain_id`, and `recipient: 0xOURS` (the client's own constructor argument).
  The client signs its own constants, not the seller's terms. (`sdk/client.py:77–80`.)
- **A caller-supplied header breaks the retry.** `client.request("GET", p, headers={...})` reaches
  `self._client.request(method, url, headers={...}, **kwargs)` and raises
  `TypeError: got multiple values for keyword argument 'headers'`. Any funding-quote path that wants to pass a
  trace id or idempotency key hits this first.
- **The window in the proof is invented, not honoured.** For that same challenge the probe records
  `challenge validBefore: 1900000000 | proof validBefore: 1796669536 | equal: False`: the client sets
  `validBefore = now + 1800` (`sdk/client.py:71–72`) and never reads the challenge's own `validBefore`, so a
  seller that tightens the window is signed past it.

`sdk/` has **no tests**; the 57-test suite is entirely gateway-side (`gateway/tests/`).

---

## 2. Supported networks — what exists, and what Arc actually publishes

**One network: Arc testnet, expressed as an environment default and a string literal.**

- `ARC_RPC_URL` default `https://rpc.testnet.arc.network`; `ARC_CHAIN_ID` default `5042002`
  (`gateway/src/helpers.py:18–19`, `gateway/.env.example:5,8`, `gateway/README.md:51–52`).
- `"arc-testnet"` hardcoded at **9 sites** (`grep -rn '"arc-testnet"' --include=*.py`):
  `sdk/client.py:77` (**1**) · `gateway/src/helpers.py:47` (**1**) · `gateway/src/gateway.py:64,249,258,298`
  (**4**) · `gateway/tests/test_gateway.py:37,90,277` (**3**) — 1+1+4+3 = 9.
- Health and verify responses hardcode the same pair, so a config change does not change what the API reports
  (`gateway/src/gateway.py:76–77,298–299`); the startup banner prints "Arc Testnet" unconditionally
  (`gateway/src/gateway.py:326`).
- Tests assert testnet constants directly: three assertions across **two** tests
  (`gateway/tests/test_gateway.py:75–76` in `test_health_check`, `:90` in `test_price_endpoint_returns_402`), so
  switching chains fails those two tests even when the code is right.
- `README.md:52` advertises "Network: Arc testnet (chain ID 5042002)"; the deployed `ArcAgentWallet`
  at `0x79ec…5287` (`README.md:48–59`) is a testnet deployment.

**The default RPC in the repo did not resolve from this host.** Measured once, 2026-12-07: `getent hosts
rpc.testnet.arc.network` returns nothing and a JSON-RPC `eth_chainId` POST to it returns an empty body, while
the documented host answers in the same batch. This is a measurement from this box at one time — not a claim
about Arc's DNS globally, and not a claim that the host never worked.

| Host | `eth_chainId` | Decoded |
|---|---|---|
| `https://rpc.testnet.arc.network` (repo default) | *(no result; `getent hosts` returned nothing at 2026-12-07)* | — |
| `https://rpc.testnet.arc.io` (docs) | `0x4cef52` | 5042002 |
| `https://rpc.mainnet.arc.io` (docs) | `0x13b2` | 5042 |

So `gateway/.env.example:5` and `gateway/src/helpers.py:18` point at a hostname that does not resolve from
this box. Fixing it touches three files that carry the same host (`gateway/src/helpers.py:18`,
`gateway/.env.example:5`, `gateway/README.md:51`), but until it is fixed, "the testnet works" has been true only
because nothing in
the suite talks to an RPC.

### Arc mainnet reference values — primary sources, verified

Source: [Connect to Arc](https://docs.arc.io/arc/references/connect-to-arc) and
[Contract addresses](https://docs.arc.io/arc/references/contract-addresses) (Circle's own docs, fetched
2026-12-07), cross-checked live against the RPCs above.

| Item | Value | Check |
|---|---|---|
| Chain ID | `5042` (`0x13b2`); testnet `5042002` (`0x4cef52`) | `eth_chainId` on both RPCs (table above) |
| RPC | `https://rpc.mainnet.arc.io` (WS `wss://…`) | answered `eth_chainId` |
| Explorer | `https://explorer.arc.io` | docs |
| USDC (ERC-20 interface) | `0x3600000000000000000000000000000000000000`, **6 decimals** | `eth_call decimals()` → `0x…06` |
| EURC | `0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1`, **6 decimals** | `eth_call decimals()` → `0x…06` |
| EURC (testnet) | `0x89B50855Aa3bE2F677cD6303Cec089B5F319D72a` | docs |
| USDC testnet | same address as mainnet | docs |

Circle's own wording on the unit trap: *"the **native USDC gas token** uses 18 decimals of precision, while
the **USDC ERC-20 interface** uses 6 decimals. Avoid mixing these values directly… rely solely on the standard
ERC-20 interface for reading balances and sending transfers."* (docs.arc.io, Contract addresses, fetched
2026-12-07). The same page notes there is no separate wrapper contract: the ERC-20 USDC address above moves the
same native balance.

---

## 3. Where USDC balance and allowance are checked — nowhere

In the buyer SDK, and in every source tree that could plausibly hold a client (`sdk/`, `examples/`, `agent/`,
`gateway/src/`), there is **no wallet, no signer, no RPC read and no ERC-20 call**. The repo has **24 tracked
files, 10 of them Python** (`git ls-files`), and the grep below covered every one of them — so the *file*
coverage is exhaustive. It is a keyword search, so it cannot prove the absence of a mechanism named with
different words; the structural evidence is the client itself, 118 lines with no HTTP client beyond `httpx`, no
key handling and no contract call:

- Every one of the 24 tracked files, matched case-insensitively for `balance|allowance|eth_call|private_key|
  signer|wallet`: the only hits are prose ("recipient wallet" in `README.md`, `dashboard/README.md:24`,
  `gateway/README.md:34`, `gateway/.env.example:11`), a service name (`gentech-avax-metadata.json:149`
  "Smart Wallet Deploy"), and **two comments** describing the EIP-3009 flow that does not exist
  (`sdk/client.py:57–58`, `sdk/README.md:22`). No code performs a balance read, an allowance read or an
  `eth_call`. The string `web3` occurs in exactly one tracked file — `gateway/pyproject.toml:11`, the dependency
  line — so there is no `import web3` **and** no `from web3 import …` anywhere.
- `gateway/src/`: zero matches for `eth_call`, `balanceOf`, `jsonrpc`. Verification is
  `hmac.compare_digest` (`gateway/src/helpers.py:84–91`).
- `gateway/pyproject.toml:11` declares **`web3>=6.0.0`**, and `web3` appears in no other tracked file — a
  declared dependency with no reader. The docs promise on-chain verification; the code does HMAC.
- `_sign_proof()` says so itself: *"In production this is replaced by EIP-3009 transferWithAuthorization
  signed with the agent's Arc wallet key"* (`sdk/client.py:55–58`).

**Consequence for this feature:** an "insufficient USDC" state does not exist yet in this SDK, because the
SDK holds nothing to be short of. The honest minimal version is a **read-only** balance adapter (no key, no
signing) plus a typed error — labelled as a pre-flight check against a simulated payment, not as a gate on
real settlement.

---

## 4. Arc mainnet support gaps

| # | Gap | Where | Blocks |
|---|---|---|---|
| G1 | No chain registry (id ↔ name ↔ RPC ↔ explorer ↔ tokens) | would be `sdk/networks.py` (absent) | choosing mainnet at all |
| G2 | `"arc-testnet"` literal in 9 places, including the proof the buyer signs | `sdk/client.py:77` + §2 list | any second network |
| G3 | No USDC/EURC token address or decimals anywhere in `sdk/`, `gateway/src/` or the challenge payload | grep for `0x3600`/`0xbEf5` → only this doc; `gateway/src/helpers.py:40–62` | base-unit math, balance reads, quoting |
| G4 | No wallet/key/signer | `sdk/client.py:41–52` | real payment; balance *ownership* |
| G5 | No RPC client (`web3` declared, unused) | `gateway/pyproject.toml:11` | balance/allowance reads |
| G6 | Proof ignores the challenge (chain, chain_id, recipient, window, version) | `sdk/client.py:66–86` | paying the right party on the right chain |
| G7 | Challenge carries no token address/decimals | `gateway/src/helpers.py:40–62` | converting `"0.05"` to base units unambiguously |
| G8 | Health/verify hardcode testnet | `gateway/src/gateway.py:76–77,298–299,326` | truthful reporting after a chain switch |
| G9 | Tests pin testnet constants | `gateway/tests/test_gateway.py:75–76,90` | a clean mainnet run |
| G10 | No SDK test harness at all | `sdk/` | proving the shortfall path |
| G11 | Retry cannot accept caller headers | `sdk/client.py:96–98` | passing a trace id / idempotency key on retry |
| G12 | Default testnet RPC host did not resolve from this host (2026-12-07) | `gateway/src/helpers.py:18`, `gateway/.env.example:5` | any real RPC call from the default config |

---

## 5. The hook

### Candidates considered

| Option | Verdict |
|---|---|
| **A. Inside `_solve_challenge()`** | **No.** The signing step would need balances and a third-party API, so the one method that decides what the buyer authorises would also depend on a quote service — harder to test and impossible to reason about in isolation. |
| **B. In `request()`, after the 402 is parsed and before the proof is built** (`sdk/client.py:93–95`) | **Yes.** Single place where the challenge, the wallet and the seller's terms are all in hand; sits before any authorization exists; a no-op whenever no wallet is configured. |
| **C. Server-side — the gateway returns a quote inside the 402** | **No.** The seller would need the buyer's balances plus a Peach dependency, and the ask is buyer-side: *"The SDK could show that quote for review, then use the same payment flow once the wallet has enough USDC."* — issue #1 **body** (migrated from the original thread; the migration header names the original author as `@RandyPen`), quoted verbatim. |

### Insertion points (exact)

1. **New `sdk/networks.py`** — `ArcNetwork(name, chain_id, rpc_url, explorer, usdc, eurc, decimals)` plus a
   registry keyed by name and by chain id, holding `arc-testnet` (5042002, `rpc.testnet.arc.io`) and
   `arc-mainnet` (5042, `rpc.mainnet.arc.io`) from §2. Every literal in G2's list reads from here.
2. **`sdk/client.py:41–52` `__init__`** — add keyword-only `network: str | ArcNetwork | None = None`,
   `wallet: BalanceReader | None = None`, `funding_quote_provider: FundingQuoteProvider | None = None`.
   All three default to `None`; today's call site (`examples/agent_demo.py:28`) keeps working unchanged.
3. **New `sdk/wallet.py`** — a **read-only** `ERC20Reader` over JSON-RPC `eth_call` using the existing `httpx`
   dependency (no new package, no key): `usdc_balance(owner) -> int`, `eurc_balance(owner) -> int`,
   `allowance(owner, spender) -> int`, all in **base units (6 dp)**, and it **refuses** a token it has no
   address for rather than returning `0`.
4. **`sdk/client.py:93–95` `request()`** —
   ```python
   if resp.status_code == 402:
       challenge = resp.json()
       self._preflight_funds(challenge)   # ← the hook; no-op when no wallet/provider
       auth_header = self._solve_challenge(challenge)
   ```
   `_preflight_funds()` (new, ~25 lines) converts `payment.amount` to base units with
   `challenge.payment.get("decimals", network.usdc_decimals)`, compares to the balance, and on shortfall calls
   the injected provider once. It **never** signs, swaps or retries. With **no wallet configured** it returns
   immediately — no RPC call, no provider call — leaving the client's behaviour on that path unchanged. With a
   wallet but **no provider**
   a shortfall raises `InsufficientUSDC(quote=None)` instead of sending a proof the wallet cannot fund.
5. **`sdk/client.py:30–35`** — keep `PaymentRequired`; add `InsufficientUSDC(PaymentRequired)` carrying
   `requirement: FundingRequirement` and `quote: FundingQuote | None`. Subclassing keeps every existing
   `except PaymentRequired` working.
6. **New `sdk/funding/peach.py`** — the only file that knows Peach exists. `GET {base}/router/swap` with
   `from=EURC`, `target=USDC`, a positive base-unit `amount`, `executor`/`payer` (`payer = executor` for direct
   execution), `by_amount_in=true`, explicit `slippage_bps` and `deadline_secs`; returns the quote **and** the
   unsigned `tx` with `tx.amount_out_min`. It does not approve, sign, submit or cache (Peach: *"Do not cache
   swap responses"*, 300 req/min, base `https://api.peach.ag/arc`, mainnet only). On a testnet network the
   provider returns `None` and we degrade to the plain shortfall error.
7. **`gateway/src/helpers.py:40–62`** — add `token_address` and `decimals` to `payment{}` so the client has one
   source of truth for units (closes G7). Additive fields; no behaviour change.
8. **Tests** — new `sdk/tests/test_buyer_flow.py` (fake RPC + fake provider: sufficient balance → unchanged
   behaviour; shortfall + provider → `InsufficientUSDC` with a quote and **zero** retries; shortfall + no
   provider → `InsufficientUSDC` with `quote=None`; testnet + provider → `quote=None`; RPC failure →
   `FundingPreflightUnavailable`, request proceeds).
   Parametrise the three testnet assertions at `gateway/tests/test_gateway.py:75–76,90`.

### Object shapes (the contract the next card implements)

```python
@dataclass(frozen=True)
class FundingRequirement:
    network: str            # "arc-mainnet"
    chain_id: int           # 5042
    token: str              # "USDC"
    required: int           # base units, 6 dp
    available: int          # base units
    shortfall: int          # base units
    reference: str          # challenge.payment.reference
    challenge_expires_at: int

@dataclass(frozen=True)
class FundingQuote:
    provider: str           # "peach"
    from_token: str         # "EURC"
    to_token: str           # "USDC"
    amount_in: int          # base units, caller-chosen
    expect_amount_out: int  # net of fees (Peach: expect_amount_out)
    min_amount_out: int     # signed minimum (Peach: tx.amount_out_min)
    quote_ts_ms: int
    expires_at: int         # seconds
    tx: dict | None         # router-prepared, unbroadcast; submitted by the CALLER's wallet
                            # ("signed transaction" in Peach's docs = router-validated calldata,
                            #  not a payer signature — see Appendix C)
    raw: dict               # retained response, never re-requested
```

---

## 6. Minimal change plan (no auto-swap, no signing)

**P1 — this repo's next card.** New: `sdk/networks.py`, `sdk/wallet.py` (read-only), `_preflight_funds()` in
`request()`, `InsufficientUSDC`, `sdk/funding/peach.py` with an injectable transport, `token_address`/`decimals`
in the challenge, `sdk/tests/test_buyer_flow.py`, parametrised gateway tests, and the RPC-host correction (G12).
The new hooks are **opt-in** (three `None` defaults), so the demo path is unchanged; but the card also fixes
**G11** (rejecting the duplicate-`headers` retry) and **G12** (changing the default RPC host), which *are*
deliberate behaviour changes and must be listed as such in the card. "The demo still works" is what P1's
verification step shows by re-running `examples/agent_demo.py` against a local gateway — it is not a claim about
untouched code paths beyond that run.

**P2 — mainnet configuration:** `ARC_NETWORK=arc-mainnet` selects 5042 / `rpc.mainnet.arc.io`; health and
verify report the configured network instead of the literal; tests read the registry. Still HMAC — mainnet here
means *addressing* mainnet, and the docs must say that in the same sentence.

**P3 — out of scope, and honestly blocked:** real settlement needs a signer, EIP-3009
`transferWithAuthorization` typed data, a nonce store and a facilitator. That is a different card, and it is the
precondition for calling any of this "payments".

**Explicitly not in scope anywhere:** approving EURC, broadcasting a swap, retrying a swap, or caching a quote.
Peach's own contract is that the caller reviews, signs and submits — the SDK must not widen slippage or
re-quote behind the user.

---

## 7. Risks

- **R1 — The framing may be economically wrong at our price points (highest, unmeasured).** Tiers are
  $0.001/$0.01/$0.05. We have **not** measured what a EURC→USDC swap costs on Arc mainnet (Peach publishes no
  fee schedule on the pages read; §8 Q3). If the fee is comparable to the invoice, a per-invoice bridge is
  absurd and the feature must be framed as *"your wallet needs USDC to keep buying"*, sized to a float the
  caller chooses, with `min_amount_out` shown next to the shortfall. **Measure first, then write the copy.**
- **R2 — Two expiries, one screen.** The 402 window is 30 min (`gateway/src/helpers.py:53`); a Peach plan
  expires on its own `deadline_secs`/`quote_id`. Never bind a quote to a payment authorization: the funding
  quote survives, but the **payment proof must be rebuilt against a fresh 402** after funding. A stale quote is
  shown as expired and requires a new one (Peach: a replacement result needs fresh confirmation).
- **R3 — Units.** `"0.05"` is a decimal string; the USDC ERC-20 interface is 6 dp while the native balance is
  18 dp — a **10¹² (trillion-fold)** factor, not 10⁶. Measured: `eth_call decimals()` on both mainnet
  `0x3600…0000` and `0xbEf5…21c1` returned the raw word
  `0x0000000000000000000000000000000000000000000000000000000000000006`, and `10**(18-6) == 1_000_000_000_000`.
  Convert in exactly one function, in integers, and test 0.001 / 0.05 / 1.0 explicitly.
- **R4 — Chain confusion.** Today the client signs `arc-testnet` regardless of the challenge (§1), and because
  nothing settles, that cannot lose money *yet*. Once a real signer exists it is the failure mode that matters:
  a buyer authorised for one chain paying a seller on another. The check costs one comparison, so build the hard
  refusal now — a mismatched `chain_id` must raise, not warn.
- **R5 — The pre-flight can lie.** A read-only balance read is a snapshot: the wallet can change between the
  check and the retry, so "sufficient" is stale by construction. Treat it as UX, not authorisation; the
  seller's verification remains the only gate.
- **R6 — Degradation must be visible, and must not invent a shortfall.** A balance that cannot be read is not a
  shortfall. So the contract keeps three outcomes apart: *sufficient* → proceed as today; *measured shortfall* →
  `InsufficientUSDC` with `quote` or `quote=None` and a reason; *balance unknown* (no RPC, timeout, non-200) →
  a distinct `FundingPreflightUnavailable(reason)` (or the pre-flight is skipped with the reason logged), and the
  request proceeds exactly as it does today. Peach being unavailable or rate-limited degrades a *quote* to
  `quote=None` with a reason — never to a silent success, and never to a fabricated shortfall.
- **R7 — Latent retry bug.** The duplicate-`headers` `TypeError` (`sdk/client.py:96–98`) will bite the first
  time the funding path adds a header. Fix it in the same card
  (`{**(kwargs.pop("headers", {})), "Authorization": …}`).
- **R8 — Compliance text.** We would display a third party's FX quote and minimum. Copy must keep the documented
  terms (fixed input, `tx.amount_out_min` as the signed minimum, Peach does not sign or broadcast) and must not
  imply we hold or move funds or guarantee a fill.
- **R9 — Repo claims drift.** `sdk/README.md:22` and `gateway/README.md:5,15` describe EIP-3009 verification;
  the code is HMAC. Adding mainnet wording without fixing this makes the README the false claim.
- **R10 — Test debt.** 57 gateway tests, 0 SDK tests, three assertions pinned to testnet. Without new tests the
  shortfall path ships unproven.

---

## 8. Open questions a Peach integration must answer

**Questions 1–2 are the ones our reply on issue #1 put to Peach.** At audit time (2026-12-07, before this note was
published) the thread held exactly one comment and it was ours: `GET /repos/…/issues/1/comments` returned one
item whose author login is `ProtoJay4789`, beginning "*migrated from the original thread*". Publishing this note
added a second comment — the same account, linking this document — so the count is now two and **still contains
no Peach answer.** **Questions 3–4 are ours and have not been asked.**

1. **How long a prepared plan stays valid** — how `deadline_secs` interacts with our 30-min 402 window, and
   whether an expired `quote_id` can be rebuilt without a new payer signature.
2. **One approval or two** — can a quote and the subsequent x402 payment be presented as one acceptance without
   widening `tx.amount_out_min` behind the user? Our default answer is no; we would show the minimum and
   require confirmation again if the quote is refreshed.
3. **Fees at our size** — minimum swap size and typical EURC→USDC fees on Arc mainnet. This decides R1.
4. **Python** — is `arc-aggregator` reachable without the TypeScript SDK, i.e. is `GET /router/swap` the
   supported direct-HTTP path (our preference: no new dependency)?

---

## Appendix A — the probe behind §1 (script and recorded output)

Run as `venv/bin/python /tmp/probe_sdk2.py` with `sys.path` pointing at the repo root, 2026-12-07, Python 3.13:

```python
c = X402Client(base_url="http://x", recipient="0xOURS")
ch = {"payment": {"chain": "arc-mainnet", "chain_id": 5042, "token": "USDC",
                  "amount": "0.05", "recipient": "0xSELLER_FROM_CHALLENGE",
                  "validBefore": 1900000000}}
proof = json.loads(c._solve_challenge(ch)[5:])
print("chain emitted    :", proof["chain"], "| chain_id emitted:", proof.get("chain_id"))
print("recipient emitted:", proof["recipient"])
print("amount emitted   :", proof["amount"])
print("challenge validBefore:", ch["payment"]["validBefore"],
      "| proof validBefore:", proof["validBefore"],
      "| equal:", proof["validBefore"] == ch["payment"]["validBefore"])

class FakeResp:                      # returns the same 402 both times
    status_code = 402
    def json(self): return ch
    def raise_for_status(self): pass
class FakeClient:
    def request(self, method, url, **kw): return FakeResp()
c._client = FakeClient()
try:
    c.request("GET", "/v1/price", headers={"X-Trace": "1"})
except TypeError as e:
    print("TypeError        :", e)
```

Recorded output (verbatim):

```
chain emitted    : arc-testnet | chain_id emitted: None
recipient emitted: 0xOURS
amount emitted   : 0.05
challenge validBefore: 1900000000 | proof validBefore: 1796669536 | equal: False
TypeError        : __main__.FakeClient.request() got multiple values for keyword argument 'headers'
```

The `TypeError` is a **Python call-site error, not an httpx one** — a duplicate keyword is rejected before any
callee body runs. Verified in the same venv:

```
httpx version: 0.29.0
httpx.Client.request signature: (self, method, url, *, content=…, data=…, files=…, json=…, params=…,
                                  headers…, cookies=…, auth=…, follow_redirects=…, timeout=…, extensions=…)
def f(headers=None, **rest): return "called"
f(headers={"A": "1"}, **{"headers": {"B": "2"}})
→ call-site TypeError: __main__.f() got multiple values for keyword argument 'headers'
```

`httpx.Client.request` 0.29 takes an explicit `headers` keyword and no `**kwargs`, so a second `headers=`
arriving through `**kwargs` can never be merged — it fails at the call expression either way.

## Appendix B — the end-to-end run behind §0.1

```
$ uvicorn src.gateway:app --host 127.0.0.1 --port 8095        # RECIPIENT_ADDRESS=0x…0001
$ python examples/agent_demo.py
🏥 Health: {'status': 'ok', 'chain': 'Arc Testnet', 'chain_id': 5042002,
            'rpc_url': 'https://rpc.testnet.arc.network', 'recipient': '0x000000...'}
💰 Price: {'symbol': 'ETH', 'price': 3543.06, 'tier': 'standard', 'payment_mode': 'x402', …}
🔍 Analysis: {'address': '0x1234…5678', 'tier': 'micro', 'payment_mode': 'x402', 'risk_score': 14, …}
📡 Stream: {'status': 'streaming', 'payment_mode': 'x402', … 5 data_points …}
```

Note the health body's own `rpc_url`: the live server advertises `rpc.testnet.arc.network`, the hostname that
did not resolve (§2). The banner is configuration honesty, not a working RPC.

What this run does **not** show: the 402 status codes or the proof itself (both are internal to the client and
the ASGI app), and any on-chain payment — there is none. It shows that the gateway accepted the client's
authorization and took the paid branch three times.

## Appendix C — the Peach statements this note relies on

Read from `docs.peach.ag/api-reference/arc-aggregator` and `docs.peach.ag/documentation/arc/aggregator/overview`
on 2026-12-07. Quoted (each is a direct sentence from those pages) so a reader does not have to take §5 on trust:

- Base and network: *"Base URL: `https://api.peach.ag/arc` — **Arc Mainnet, chain ID 5042**"*; the aggregator
  skill is described as covering *"Arc Mainnet only (5042)"*.
- Endpoint shape: *"Call `GET /router/swap` once to obtain both the quote and its signed transaction."*;
  delegated path is *"`/router/swap/prepare`"* → *"`POST only `quote_id` and `payer_signature` to
  `/router/swap/build`"*.
- **"Signed transaction" means router-validated calldata, not a payer signature.** The same page says the caller
  must *"simulate and submit the same returned `tx.to`, `tx.data` and `tx.value` from `executor`"* and that
  *"the HTTP API does not sign for the user's wallet or broadcast a transaction"*. So the `tx` in
  `FundingQuote` is prepared-and-validated, still unsigned by us and unbroadcast — and the payer signature in
  the delegated path is the **payer's**, produced by the wallet, never by Peach or by our SDK.
- Roles and request parameters: *"Supply `from`, `target`, a positive base-unit `amount` and the actual
  `executor`. Use `by_amount_in=true`, and set `slippage_bps` and `deadline_secs` explicitly."*; *"`payer` and
  `recipient` default to `executor`"*; *"Direct execution requires `payer = executor`"*; amounts are *"decimal
  integer strings in token base units"*.
- Outputs: *"`expect_amount_out` is net output after custom fees, and `tx.amount_out_min` is the signed minimum
  after fees and slippage."*
- No signing, no broadcasting: *"the HTTP API does not sign for the user's wallet or broadcast a transaction"*.
- Errors and caching: *"business errors can arrive with HTTP 200 and no usable `data`"*; *"Do not cache swap
  responses."*
- Rate limit: *"The limit is 300 requests per minute"*.
- Expiry: *"An expired result or changed order requires a new swap request and renewed user confirmation."*;
  delegated: *"Expired plans require a new preparation and signature."*

## Appendix D — what changed, and the issue text this note relies on

**Change footprint.** This note has its own history and nothing else does:

```
$ git log --oneline -- docs/
9ccee60 docs: audit the x402 buyer flow and Arc mainnet readiness (#1)
…        (later revisions of this same file)
$ git show --stat 9ccee60
 docs/arc-mainnet-funding-quote.md | 497 +++++++++++++++++++++++++++++++++
 1 file changed, 497 insertions(+)
$ git log --name-only -- docs/ | grep -c '\.py$'
0
```

The last command is the check a reader can re-run: every commit touching `docs/` names **zero** Python files.
Before the file existed, `git status --short` at `2152d2b` showed one entry — the untracked directory it lives in
(`?? docs/`), which git collapses, so that line says the directory was untracked, not what it contained.

**Issue #1** (`GET /repos/ProtoJay4789/programmable-money-x402/issues/1`, 2026-12-07): title *"Show a funding
quote when an x402 buyer is short on USDC"*, `state: open`, `comments: 1`. The body's first line reads:

> **Migrated from [Gentech-Labs/programmable-money-x402#1](…) on 2026-12-07** — the Gentech-Labs account is
> being retired; this repo is now canonical. Original author: @RandyPen, opened 2026-11-25.

and the paragraph quoted in §5 is the asker's: *"Hi Jordan, Randy from Peach here. … The SDK could show that
quote for review, then use the same payment flow once the wallet has enough USDC."*

At audit time the thread held `comments: 1` — that single comment is authored by `ProtoJay4789` and opens
*"**(2026-12-07), migrated from the original thread:**"*; its substantive paragraphs include *"Two things I
would want to understand before we build against it: **how long a prepared plan stays valid** across the gap
between issuing a 402 and the buyer's wallet coming back funded; and whether **quote + payment can be presented
as one approval** without widening slippage behind the user's back."* — the source of questions 1–2 in §8.

Publishing this note added a second comment. Re-read of the thread after the post (same endpoint, same day):

```
comments: 2
last speaker: ProtoJay4789 | created: 2026-12-07T18:33:21Z
links to note: True
```

That comment is id `7492143571`; both comments are ours, so the count moved after the audit and **no Peach reply
exists either way**.

---

## 9. Provenance

| Claim | Instrument |
|---|---|
| Buyer loop shape and every line reference | read of `sdk/client.py` @ `2152d2b` |
| The loop actually returns gated data (3 responses, `payment_mode: x402`) | live uvicorn on `127.0.0.1:8095` + `python examples/agent_demo.py`, transcript in Appendix B (2026-12-07T18:22Z); 402s and proofs not captured |
| Challenge shape, tiers, 30-min window | read of `gateway/src/helpers.py` @ `2152d2b` |
| `"arc-testnet"` in 9 places | `grep -rn '"arc-testnet"' --include=*.py` (output in §2) |
| No mainnet chain ID or token address in the tree | `git ls-files -z \| xargs -0 grep -n "5042"` (excluding `5042002`) → no text file, plus **one byte-match in `arc-presentation.pdf`** (binary, not text-extracted); `grep -il "0x3600\|0xbEf5"` → only this document |
| No balance/allowance/wallet/RPC read; `web3` declared and unused | `git ls-files -z \| xargs -0 grep -niE "balance\|allowance\|eth_call\|private_key\|signer\|wallet"` over **all 24 tracked files** (19 hits: prose, a service name, two comments) and `grep -n "web3"` → only `gateway/pyproject.toml:11`; `gateway/src/` also searched for `balanceOf\|jsonrpc` → none |
| Challenge ignored on signing; window ignored; duplicate-`headers` `TypeError` | probe in Appendix A (script and verbatim output recorded) |
| 57 gateway tests pass | `python -m pytest tests/ -q` in `gateway/` (57 passed, 0.45 s, 2026-12-07) |
| 0 SDK tests | `ls sdk/` → `README.md`, `client.py` only |
| Issue #1's comment history | `GET /repos/ProtoJay4789/programmable-money-x402/issues/1` → `comments: 1` at audit time; after publishing this note, `/comments` → 2 items, last speaker `ProtoJay4789`, id `7492143571` |
| Arc mainnet chain 5042, RPC, explorer; USDC 6 dp; EURC 6 dp | `docs.arc.io/arc/references/connect-to-arc` + `/contract-addresses` (fetched 2026-12-07); `eth_chainId` → `0x13b2` / `0x4cef52`; `eth_call decimals()` → `0x…06` on `0x3600…` and `0xbEf5…` |
| Repo default testnet RPC did not resolve from this host | `getent hosts rpc.testnet.arc.network` → no output; JSON-RPC POST → empty body; `rpc.testnet.arc.io` answered `0x4cef52` in the same batch (2026-12-07, one host, one attempt) |
| Peach endpoints, no-cache, 300 rpm, mainnet-only, `expect_amount_out` / `tx.amount_out_min` | `docs.peach.ag/api-reference/arc-aggregator` and `docs.peach.ag/documentation/arc/aggregator/overview` |
| 10¹² unit factor | `10**(18-6)` = `1000000000000`; docs.arc.io "Stablecoin native model" wording quoted in §2 |
