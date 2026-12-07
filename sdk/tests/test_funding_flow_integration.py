"""Integration-level tests for the whole funding preflight lifecycle.

``test_buyer_flow.py`` tests each seam of the preflight in isolation. This file drives
the *lifecycle*: one client, one wallet reader, one Peach adapter, kept alive across a
funding event, so what is asserted is what a buyer actually experiences —

    402 -> measured shortfall -> ONE quote for review -> (the buyer funds the wallet)
        -> the same client retries and pays

Only the three remote ends (gateway, chain, Peach) are faked, each behind
``httpx.MockTransport``, so the real client, the real ``eth_call`` parsing, the real query
string the adapter builds and the real proof construction all run.

What each test pins down, and why it is not a duplicate of the unit-level file:

* the full lifecycle in ONE test — the second attempt is a genuinely different attempt,
  not a re-run of the first: the balance moved, so the outcome must move with it;
* after funding, the retry must not quote again (no cached or stale quote is reused);
* a second shortfall on a higher invoice must quote AGAIN, and get a NEW quote id —
  a quote is never carried across requests;
* a quote past its expiry is surfaced *as stale* (``is_expired()``, ``must_refetch()``)
  and is never silently refreshed: the SDK does not re-quote behind the caller's back;
* a quote error is reported as a shortfall with the reason, and never becomes a payment;
* an unreadable EURC read does not lose the quote (it is recorded, then the quote is
  still fetched) — "could not read EURC" must not read as "no EURC";
* nothing in the lifecycle signs, approves or broadcasts: every RPC call is one of two
  read methods and every Peach call is a single GET.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from decimal import Decimal

import httpx
import pytest

from sdk.client import (
    FundingPreflightUnavailable,
    InsufficientUSDC,
    PaymentRequired,
    X402Client,
)
from sdk.funding import PeachFundingQuoteProvider
from sdk.networks import ARC_MAINNET
from sdk.peach_funding_quote import PeachConfig, PeachFundingQuoteClient
from sdk.wallet import ERC20Reader

BASE_URL = "https://gw.example"
SELLER = "0x9999999999999999999999999999999999999999"
PAYER = "0xB6c0C5859Df4fA84bD17727e468e297006a05a3c"

ROUTER = "0xb3401Af65D38cc51cAeC2DaC2D75cbC33525023d"
PLAN_HASH = "0x" + "cd" * 32
AMOUNT_IN = 25_000_000              # 25 EURC, 6 dp
AMOUNT_OUT_GROSS = 27_060_000       # 27.06 USDC before the 1% custom fee
EXPECT_OUT = 26_789_400             # 26.7894 USDC after it
SIX_DP = 1_000_000                  # 1.0 USDC in base units

#: Only the two read methods the SDK is allowed to send. Anything else is a write.
READ_ONLY_RPC_METHODS = {"eth_chainId", "eth_call"}


# --- fixtures ----------------------------------------------------------------


def peach_payload(*, quote_id: str | None = None, amount_in: int = AMOUNT_IN,
                  expect_out: int = EXPECT_OUT, quote_ts_ms: int | None = None) -> dict:
    """A schema-valid Peach success envelope, matching the adapter's own fixtures."""
    gross = AMOUNT_OUT_GROSS
    ts = quote_ts_ms if quote_ts_ms is not None else int(time.time() * 1000)
    min_out = expect_out * (10_000 - 50) // 10_000
    return {
        "code": 200,
        "msg": "success",
        "data": {
            "request_id": "req_01HQ8Z",
            "quote_id": quote_id or ("0x" + "ab" * 32),
            "quote_ts": ts,
            "amount_in": str(amount_in),
            "amount_out": str(gross),
            "expect_amount_out": str(expect_out),
            "custom_fee_bps": 100,
            "custom_fee_amount": str(gross - expect_out),
            "integrator_fee_amount": "216480",
            "protocol_fee_amount": "54120",
            "custom_fee_receiver": "0x1111111111111111111111111111111111111111",
            "protocol_cut_bps": 2000,
            "deviation_ratio": "",
            "contracts": {"execution_router": ROUTER},
            "gas": 180_000,
            "execution_mode": "DIRECT_ALLOWANCE",
            "execution_status": "TRANSACTION_READY",
            "plan_hash": PLAN_HASH,
            "aggregator_signature": "0x" + "ef" * 65,
            "aggregator_signer": "0x1111111111111111111111111111111111111111",
            "payer": PAYER,
            "executor": PAYER,
            "recipient": PAYER,
            "tx": {
                "to": ROUTER,
                "data": "0xdeadbeef",
                "value": "0",
                "entrypoint": "executePlan",
                "amount_out_min": str(min_out),
            },
        },
    }


def challenge(amount: str = "0.01") -> dict:
    now = int(time.time())
    return {
        "version": "x402-v1",
        "payment": {
            "chain": "arc-mainnet",
            "chain_id": 5042,
            "token": "USDC",
            "amount": amount,
            "recipient": SELLER,
            "validAfter": now,
            "validBefore": now + 1800,
            "reference": "ref-integration",
            "tier": "standard",
        },
        "instructions": "pay up",
    }


SECRET = "dev-secret-change-in-production"


class FakeGateway:
    """402 without a valid proof, 200 with one. The invoice can be re-priced mid-test.

    It VERIFIES the proof the way the gateway does — recomputing the HMAC over the five
    signed fields and checking the amount and recipient against this invoice. A fake that
    accepted any `x402 ` header would pass a client that signs nothing, signs the wrong
    amount, or names the wrong recipient, which is exactly what these tests exist to catch.
    """

    SELLER = "0x9999999999999999999999999999999999999999"

    def __init__(self, initial: dict):
        self.challenge = initial
        self.requests: list[httpx.Request] = []
        self.refusals: list[str] = []

    def _expected_signature(self, proof: dict) -> str:
        message = (
            f"{proof.get('amount')}:{proof.get('recipient')}:{proof.get('nonce')}:"
            f"{proof.get('validAfter')}:{proof.get('validBefore')}"
        )
        return hmac.new(SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()

    def _refusal(self, header: str) -> str | None:
        if not header.startswith("x402 "):
            return "no proof"
        try:
            proof = json.loads(header[len("x402 "):])
        except ValueError:
            return "the proof is not JSON"
        if not isinstance(proof, dict):
            return "the proof is not an object"
        sent = proof.get("signature")
        if not isinstance(sent, str) or not hmac.compare_digest(sent, self._expected_signature(proof)):
            return "the signature does not verify"
        payment = self.challenge["payment"]
        if proof.get("amount") != payment["amount"]:
            return f"the proof pays {proof.get('amount')!r}, the invoice asks {payment['amount']!r}"
        if proof.get("recipient") != self.SELLER:
            return f"the proof pays {proof.get('recipient')!r}, not the seller"
        if proof.get("chain") != payment.get("chain"):
            return f"the proof names chain {proof.get('chain')!r}, the invoice is on {payment.get('chain')!r}"
        if not isinstance(proof.get("nonce"), str) or not proof["nonce"]:
            return "the proof carries no nonce"
        # The authorization WINDOW matters as much as the signature: a correctly signed
        # proof that is already expired (or not valid yet) is refused by a real gateway.
        now = int(time.time())
        valid_after, valid_before = proof.get("validAfter"), proof.get("validBefore")
        if not isinstance(valid_after, int) or not isinstance(valid_before, int):
            return "the proof's validity window is not two integers"
        if valid_after > now:
            return f"the proof is not valid yet (validAfter {valid_after} > now {now})"
        if valid_before <= now:
            return f"the proof has expired (validBefore {valid_before} <= now {now})"
        return None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        refusal = self._refusal(request.headers.get("authorization", ""))
        if refusal is None:
            return httpx.Response(200, json={"paid": True})
        if request.headers.get("authorization"):
            self.refusals.append(refusal)
        return httpx.Response(402, json=self.challenge)


class FakeChain:
    """A stateful JSON-RPC endpoint: balances can be funded between attempts."""

    def __init__(self, *, usdc: int = 0, eurc: int = 0):
        self.balances = {ARC_MAINNET.usdc.lower(): usdc, ARC_MAINNET.eurc.lower(): eurc}
        self.calls: list[dict] = []
        self.fail_eurc: str | None = None

    def fund(self, token: str, base_units: int) -> None:
        address = ARC_MAINNET.usdc.lower() if token == "USDC" else ARC_MAINNET.eurc.lower()
        self.balances[address] += base_units

    def methods(self) -> list[str]:
        return [call.get("method", "") for call in self.calls]

    def calls_to(self, token: str) -> list[dict]:
        address = ARC_MAINNET.usdc.lower() if token == "USDC" else ARC_MAINNET.eurc.lower()
        return [call for call in self.calls if (call.get("params") or [{}])[0].get("to", "").lower() == address]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content or b"{}")
        self.calls.append(payload)
        method = payload.get("method")
        if method == "eth_chainId":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(ARC_MAINNET.chain_id)})
        if method == "eth_call":
            target = payload["params"][0]["to"].lower()
            if self.fail_eurc and target == ARC_MAINNET.eurc.lower():
                return httpx.Response(500, text="eurc rpc down")
            value = self.balances.get(target, 0)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + format(value, "064x")})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x0"})


class FakePeach:
    """The aggregator's GET /router/swap: a payload per call, or a failure shape."""

    def __init__(self, payloads: list[dict] | None = None, *, status: int = 200,
                 body: dict | None = None, raw_text: str | None = None, timeout: bool = False):
        self.payloads = payloads or [peach_payload()]
        self.status = status
        self.body = body
        self.raw_text = raw_text
        self.timeout = timeout
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        index = min(len(self.requests), len(self.payloads) - 1)
        self.requests.append(request)
        if self.timeout:
            raise httpx.ReadTimeout("timed out", request=request)
        if self.raw_text is not None:
            return httpx.Response(self.status, text=self.raw_text)
        if self.body is not None:
            return httpx.Response(self.status, json=self.body)
        return httpx.Response(self.status, json=self.payloads[index])


class Harness:
    """One client, one wallet reader, one Peach adapter — alive across attempts."""

    def __init__(self, *, usdc: int = 0, eurc: int = AMOUNT_IN,
                 payloads: list[dict] | None = None, peach_error: dict | None = None):
        self.gateway = FakeGateway(challenge())
        self.chain = FakeChain(usdc=usdc, eurc=eurc)
        self.peach = FakePeach(payloads, **(peach_error or {}))
        peach_client = PeachFundingQuoteClient(PeachConfig(), transport=httpx.MockTransport(self.peach))
        self.provider = PeachFundingQuoteProvider(Decimal("25"), client=peach_client)
        self.wallet = ERC20Reader(PAYER, ARC_MAINNET, client=httpx.Client(transport=httpx.MockTransport(self.chain)))
        self.client = X402Client(
            BASE_URL,
            SELLER,
            network=ARC_MAINNET,
            wallet=self.wallet,
            funding_quote_provider=self.provider,
            transport=httpx.MockTransport(self.gateway),
        )

    def close(self) -> None:
        self.client.close()
        self.wallet.close()

    def paid(self) -> dict:
        return self.client.get_paid("/v1/price", params={"symbol": "ETH"})


@pytest.fixture
def harness():
    built: list[Harness] = []

    def _make(**kwargs) -> Harness:
        instance = Harness(**kwargs)
        built.append(instance)
        return instance

    yield _make
    for instance in built:
        instance.close()


def test_the_gateway_fake_refuses_a_forged_signature():
    """The fake is not a rubber stamp: an unverifiable signature is refused, not paid."""
    gateway = FakeGateway(challenge())
    forged = {
        "chain": "arc-mainnet",
        "token": "USDC",
        "amount": "0.01",
        "recipient": SELLER,
        "validAfter": 0,
        "validBefore": int(time.time()) + 1800,
        "nonce": "forged-nonce",
        "signature": "0" * 64,
    }
    response = gateway(
        httpx.Request(
            "GET",
            BASE_URL + "/v1/price",
            headers={"authorization": "x402 " + json.dumps(forged)},
        )
    )
    assert response.status_code == 402
    assert gateway.refusals == ["the signature does not verify"]


def test_the_gateway_fake_refuses_a_correctly_signed_but_expired_proof():
    """A signature over an expired window is still worthless — and the fake says so."""
    gateway = FakeGateway(challenge())
    expired = {
        "chain": "arc-mainnet",
        "token": "USDC",
        "amount": "0.01",
        "recipient": SELLER,
        "validAfter": int(time.time()) - 3600,
        "validBefore": int(time.time()) - 1800,
        "nonce": "expired-window",
    }
    expired["signature"] = gateway._expected_signature(expired)
    response = gateway(
        httpx.Request(
            "GET",
            BASE_URL + "/v1/price",
            headers={"authorization": "x402 " + json.dumps(expired)},
        )
    )
    assert response.status_code == 402
    assert "has expired" in gateway.refusals[0]


def test_the_gateway_fake_refuses_a_validly_signed_proof_for_the_wrong_amount():
    """Signed correctly, but for the wrong amount: the invoice check must catch it."""
    gateway = FakeGateway(challenge(amount="0.01"))
    proof_body = {
        "chain": "arc-mainnet",
        "token": "USDC",
        "amount": "0.005",                      # the seller asked for 0.01
        "recipient": SELLER,
        "validAfter": 0,
        "validBefore": int(time.time()) + 1800,
        "nonce": "consistent-but-wrong",
    }
    proof_body["signature"] = gateway._expected_signature(proof_body)
    response = gateway(
        httpx.Request(
            "GET",
            BASE_URL + "/v1/price",
            headers={"authorization": "x402 " + json.dumps(proof_body)},
        )
    )
    assert response.status_code == 402
    assert "the invoice asks" in gateway.refusals[0]


def test_a_client_that_signs_a_bad_proof_is_refused_rather_than_paid(harness, monkeypatch):
    """End to end: a broken proof surfaces as PaymentRequired, never as a paid response."""
    h = harness(usdc=SIX_DP)                    # funded, so the preflight is not the reason
    monkeypatch.setattr(X402Client, "_sign_proof", lambda self, *a, **k: "0" * 64)

    with pytest.raises(PaymentRequired):
        h.paid()

    assert h.gateway.refusals == ["the signature does not verify"]
    assert len(h.gateway.requests) == 2         # the retry carried the bad proof, and failed


def proof(request: httpx.Request) -> dict:
    header = request.headers.get("authorization", "")
    assert header.startswith("x402 "), header
    return json.loads(header[len("x402 "):])


# --- stage 1: sufficient balance ---------------------------------------------


def test_sufficient_balance_pays_on_the_first_attempt_and_reads_one_balance(harness):
    """No quote, no EURC read: a funded wallet costs exactly one balance read."""
    h = harness(usdc=SIX_DP, eurc=AMOUNT_IN)

    assert h.paid() == {"paid": True}

    assert len(h.gateway.requests) == 2                     # call, 402, paid retry
    assert h.peach.requests == []                           # no quote for a funded wallet
    assert h.client.last_funding_error is None
    assert h.chain.methods() == ["eth_chainId", "eth_call"]  # chain checked once, one read
    assert h.chain.calls_to("EURC") == []                   # and EURC was never needed
    assert proof(h.gateway.requests[1])["amount"] == "0.01"
    assert proof(h.gateway.requests[1])["chain"] == "arc-mainnet"


# --- the lifecycle: shortfall -> quote -> fund -> retry ----------------------


def test_shortfall_quote_fund_retry_on_one_client(harness):
    """The acceptance path, end to end, with the balance moving between attempts."""
    h = harness(usdc=0, eurc=AMOUNT_IN)

    # Stage 1 — 402, a measured shortfall, one reviewable quote. No proof is sent.
    with pytest.raises(InsufficientUSDC) as caught:
        h.paid()
    shortfall = caught.value
    assert shortfall.requirement.required == 10_000         # 0.01 USDC
    assert shortfall.requirement.available == 0
    assert shortfall.requirement.shortfall == 10_000
    assert shortfall.quote is not None, shortfall.quote_error
    assert shortfall.quote.quote_id == "0x" + "ab" * 32
    assert shortfall.quote.covers_shortfall is True
    assert shortfall.quote_error is None
    assert len(h.gateway.requests) == 1                     # nothing was paid
    assert len(h.peach.requests) == 1                       # exactly ONE quote

    review = "\n".join(shortfall.quote.review_lines())
    assert shortfall.quote.quote_id in review and "expires:" in review

    # Stage 2 — the buyer funds the wallet (with their own tooling, outside the SDK).
    h.chain.fund("USDC", SIX_DP)

    # Stage 3 — the SAME client retries: the preflight re-reads, then pays.
    assert h.paid() == {"paid": True}

    assert len(h.gateway.requests) == 3                     # attempt, 402, paid retry
    assert len(h.peach.requests) == 1                       # no second quote once funded
    sent = proof(h.gateway.requests[2])
    assert sent["amount"] == "0.01"
    assert sent["recipient"] == SELLER
    assert sent["chain"] == "arc-mainnet"
    assert h.client.last_funding_error is None


def test_a_second_shortfall_quotes_again_and_never_reuses_the_earlier_quote(harness):
    """A quote belongs to one request. A new shortfall fetches a new quote, never the old."""
    h = harness(usdc=0, eurc=AMOUNT_IN,
                payloads=[peach_payload(quote_id="0x" + "ab" * 32),
                          peach_payload(quote_id="0x" + "ac" * 32)])

    with pytest.raises(InsufficientUSDC) as first:
        h.paid()
    # Partial funding against a re-priced invoice: still short, and by more than before.
    h.chain.fund("USDC", SIX_DP // 2)
    h.gateway.challenge = challenge(amount="2.00")

    with pytest.raises(InsufficientUSDC) as second:
        h.paid()

    assert first.value.quote is not None and second.value.quote is not None
    assert first.value.quote.quote_id == "0x" + "ab" * 32
    assert second.value.quote.quote_id == "0x" + "ac" * 32
    assert second.value.quote.quote_id != first.value.quote.quote_id
    assert second.value.requirement.required == 2_000_000
    assert second.value.requirement.available == SIX_DP // 2
    assert second.value.requirement.shortfall == 2_000_000 - SIX_DP // 2
    assert len(h.peach.requests) == 2
    assert len(h.gateway.requests) == 2                     # still no payment attempted


# --- quote expiry ------------------------------------------------------------


def test_an_expired_quote_is_surfaced_as_stale_and_is_not_silently_refreshed(harness):
    """An old quote is reported, marked expired, and NOT re-quoted behind the caller."""
    stale_ts = int(time.time() * 1000) - 3_600_000            # quoted an hour ago
    h = harness(usdc=0, payloads=[peach_payload(quote_ts_ms=stale_ts)])

    with pytest.raises(InsufficientUSDC) as caught:
        h.paid()

    quote = caught.value.quote
    assert quote is not None, caught.value.quote_error
    assert quote.quote_ts_ms == stale_ts
    assert quote.is_expired() is True
    assert quote.expires_at_unix < int(time.time())
    # The provider's own stricter guard agrees, and errs toward re-fetch.
    assert quote.source.must_refetch() is True
    # Reported, not repaired: one quote was fetched and the caller decides what to do.
    assert len(h.peach.requests) == 1
    assert len(h.gateway.requests) == 1
    # The expiry is visible in the review text, so a human sees why to re-quote.
    assert "expires:" in "\n".join(quote.review_lines())


# --- quote errors ------------------------------------------------------------


@pytest.mark.parametrize(
    "peach_error, expected",
    [
        # An envelope that refuses the pair (provider code 5010): a healthy provider
        # saying "no route for this size", not a failure.
        ({"status": 200, "body": {"code": 5010, "msg": "no route"}}, "PeachUnsupportedPairError"),
        # A 5xx with a non-JSON body: no envelope existed.
        ({"status": 502, "raw_text": "<html>bad gateway</html>"}, "PeachHTTPError"),
        # A transport timeout: the quote never arrived.
        ({"status": 200, "timeout": True}, "PeachQuoteTimeoutError"),
    ],
)
def test_a_provider_failure_becomes_a_shortfall_with_the_reason_attached(harness, peach_error, expected):
    """Peach failing is a shortfall with no quote — never a payment, never a crash."""
    h = harness(usdc=0, peach_error=peach_error)

    with pytest.raises(InsufficientUSDC) as caught:
        h.paid()

    assert caught.value.quote is None
    assert caught.value.quote_error is not None
    assert expected in caught.value.quote_error, caught.value.quote_error
    assert "no funding quote" in str(caught.value)
    assert len(h.peach.requests) == 1
    assert len(h.gateway.requests) == 1                     # nothing was paid or retried


def test_an_unreadable_eurc_balance_is_recorded_and_the_quote_is_still_fetched(harness):
    """'Could not read EURC' is not 'no EURC': record it, quote anyway."""
    recorded: list[Exception] = []
    h = harness(usdc=0)
    h.client.on_preflight_error = recorded.append
    h.chain.fail_eurc = "http500"

    with pytest.raises(InsufficientUSDC) as caught:
        h.paid()

    assert isinstance(h.client.last_funding_error, FundingPreflightUnavailable)
    assert recorded and recorded[0] is h.client.last_funding_error
    assert "EURC" in str(h.client.last_funding_error)
    assert caught.value.quote is not None, caught.value.quote_error
    assert len(h.peach.requests) == 1
    assert len(h.gateway.requests) == 1


# --- nothing executes --------------------------------------------------------


def test_the_lifecycle_never_signs_approves_or_broadcasts(harness):
    """Read-only throughout: two RPC read methods, one Peach GET, and no write path."""
    h = harness(usdc=0, payloads=[peach_payload(quote_id="0x" + "ab" * 32),
                                  peach_payload(quote_id="0x" + "ac" * 32)])

    with pytest.raises(InsufficientUSDC):
        h.paid()                                            # shortfall + quote
    h.chain.fund("USDC", SIX_DP // 2)
    h.gateway.challenge = challenge(amount="2.00")
    with pytest.raises(InsufficientUSDC):
        h.paid()                                            # still short, second quote
    h.chain.fund("USDC", 2 * SIX_DP)
    assert h.paid() == {"paid": True}                       # funded, then paid

    assert set(h.chain.methods()) <= READ_ONLY_RPC_METHODS, h.chain.methods()
    assert [request.method for request in h.peach.requests] == ["GET", "GET"]
    assert all("/router/swap" in str(request.url) for request in h.peach.requests)
    # The quote's transaction plan is returned UNSIGNED for the caller's own wallet:
    # nothing in this flow ever posts a transaction anywhere.
    assert all(
        request.method == "GET" for request in h.gateway.requests
    ), [request.method for request in h.gateway.requests]


def test_the_quote_carries_the_unsigned_plan_and_the_fixed_input(harness):
    """The review object is complete enough to act on outside the SDK — and unsigned."""
    h = harness(usdc=0, eurc=AMOUNT_IN)

    with pytest.raises(InsufficientUSDC) as caught:
        h.paid()

    quote = caught.value.quote
    assert quote is not None, caught.value.quote_error
    assert quote.amount_in_eurc == Decimal("25")            # the caller's fixed input
    assert quote.expect_amount_out_usdc == Decimal("26.7894")
    assert quote.min_amount_out_usdc <= quote.expect_amount_out_usdc
    assert quote.tx is not None and quote.tx.entrypoint == "executePlan"
    assert quote.tx.data.startswith("0x")                   # a plan, not a receipt
    # The query the adapter actually sent, with no API key in it.
    params = dict(h.peach.requests[0].url.params)
    assert params["by_amount_in"] == "true"
    assert params["amount"] == str(AMOUNT_IN)
    assert params["payer"] == PAYER and params["executor"] == PAYER
    assert "apikey" not in params
