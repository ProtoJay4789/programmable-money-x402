"""End-to-end tests for the funding preflight inside ``X402Client.request()``.

Every test drives the REAL client, the REAL read-only wallet reader and the REAL Peach
adapter through ``httpx.MockTransport`` — only the two remote ends (the gateway, the
chain and Peach) are faked. That way the wiring, the exception surface and the "did it
retry?" question are exercised exactly as they run in production.

The properties that matter, each asserted in its own test:

* no wallet configured -> the payment path is unchanged, no extra call is made;
* sufficient balance -> pays, no quote, no provider call;
* measured shortfall -> ONE quote, no proof sent, no retry;
* unreadable balance -> not a shortfall, recorded and the request proceeds;
* quote failure -> reported, never turned into a payment;
* a fixed EURC input that cannot cover the invoice is flagged, not hidden.
"""

from __future__ import annotations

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
from sdk.funding import (
    PeachFundingQuoteProvider,
    from_base_units,
    to_base_units,
)
from sdk.networks import ARC_MAINNET, ARC_TESTNET, ArcNetwork
from sdk.peach_funding_quote import (
    ARC_EURC,
    ARC_USDC,
    PeachConfig,
    PeachFundingQuoteClient,
)
from sdk.wallet import ERC20Reader

BASE_URL = "https://gw.example"
SELLER = "0x9999999999999999999999999999999999999999"
PAYER = "0xB6c0C5859Df4fA84bD17727e468e297006a05a3c"

# Peach fixture values, mirroring the adapter's own success payload:
# 25 EURC in, 27.06 USDC gross, 1.00% custom fee, 0.50% slippage.
QUOTE_ID = "0x" + "ab" * 32
PLAN_HASH = "0x" + "cd" * 32
ROUTER = "0xb3401Af65D38cc51cAeC2DaC2D75cbC33525023d"
AMOUNT_IN = 25_000_000
AMOUNT_OUT_GROSS = 27_060_000
CUSTOM_FEE = 270_600
EXPECT_OUT = 26_789_400
AMOUNT_OUT_MIN = 26_655_453
DEADLINE_SECONDS = 120


def peach_payload(*, amount_in: int = AMOUNT_IN, expect_out: int = EXPECT_OUT,
                  gross: int = AMOUNT_OUT_GROSS, quote_ts_ms: int | None = None) -> dict:
    """A schema-valid Peach success envelope (same shape as the adapter's fixtures)."""
    custom_fee = gross - expect_out
    ts = quote_ts_ms if quote_ts_ms is not None else int(time.time() * 1000)
    min_out = expect_out * (10_000 - 50) // 10_000
    return {
        "code": 200,
        "msg": "success",
        "data": {
            "request_id": "req_01HQ8Z",
            "quote_id": QUOTE_ID,
            "quote_ts": ts,
            "amount_in": str(amount_in),
            "amount_out": str(gross),
            "expect_amount_out": str(expect_out),
            "custom_fee_bps": 100 if custom_fee else 0,
            "custom_fee_amount": str(custom_fee),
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


def challenge(*, amount: str = "0.01", chain: str = "arc-mainnet", chain_id: int = 5042,
              token: str = "USDC", **payment_overrides) -> dict:
    payment = {
        "chain": chain,
        "chain_id": chain_id,
        "token": token,
        "amount": amount,
        "recipient": SELLER,
        "validAfter": int(time.time()),
        "validBefore": int(time.time()) + 1800,
        "reference": "ref-1",
        "tier": "standard",
    }
    payment.update(payment_overrides)
    return {"version": "x402-v1", "payment": payment, "instructions": "pay up"}


class FakeGateway:
    """Answers 402 without a proof, 200 with one; records every request."""

    def __init__(self, challenge_: dict):
        self.challenge = challenge_
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization", "").startswith("x402 "):
            return httpx.Response(200, json={"paid": True})
        return httpx.Response(402, json=self.challenge)


class FakeChain:
    """A JSON-RPC endpoint: chain id plus per-token balances; can be told how to fail."""

    def __init__(self, *, chain_id: int = 5042, usdc: int = 0, eurc: int = 0, network=ARC_MAINNET):
        self.chain_id = chain_id
        self.balances = {network.usdc.lower(): usdc, network.eurc.lower(): eurc}
        self.calls: list[dict] = []
        self.fail: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content or b"{}")
        self.calls.append(payload)
        if self.fail == "http500":
            return httpx.Response(500, text="nope")
        if payload.get("method") == "eth_chainId":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(self.chain_id)})
        if payload.get("method") == "eth_call":
            target = payload["params"][0]["to"].lower()
            value = self.balances.get(target, 0)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + format(value, "064x")})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x0"})


class FakePeach:
    """Answers the aggregator's GET /router/swap with a fixture or an error."""

    def __init__(self, payload: dict | None = None, *, status: int = 200, body: dict | None = None,
                 fail: str | None = None):
        self.payload = payload or peach_payload()
        self.status = status
        self.body = body
        self.fail = fail
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if self.body is not None:
            return httpx.Response(self.status, json=self.body)
        return httpx.Response(self.status, json=self.payload)


def make_client(gateway: FakeGateway, chain: FakeChain, *, network: ArcNetwork | None = ARC_MAINNET,
                provider=None, with_wallet: bool = True, **kwargs) -> X402Client:
    wallet = None
    if with_wallet and network is not None:
        wallet = ERC20Reader(PAYER, network, client=httpx.Client(transport=httpx.MockTransport(chain)))
    return X402Client(
        BASE_URL,
        SELLER,
        network=network,
        wallet=wallet,
        funding_quote_provider=provider,
        transport=httpx.MockTransport(gateway),
        **kwargs,
    )


def make_provider(peach: FakePeach, amount_eurc=Decimal("25")) -> PeachFundingQuoteProvider:
    client = PeachFundingQuoteClient(PeachConfig(), transport=httpx.MockTransport(peach))
    return PeachFundingQuoteProvider(amount_eurc, client=client)


def proof_header(request: httpx.Request) -> dict:
    header = request.headers.get("authorization", "")
    assert header.startswith("x402 "), header
    return json.loads(header[len("x402 "):])


# --- unchanged behaviour ------------------------------------------------------


def test_no_wallet_keeps_the_payment_path_unchanged():
    gateway = FakeGateway(challenge())
    chain = FakeChain(usdc=0)
    peach = FakePeach()
    client = make_client(gateway, chain, with_wallet=False, network=None, provider=make_provider(peach))

    assert client.get_paid("/v1/price", params={"symbol": "ETH"}) == {"paid": True}
    assert len(gateway.requests) == 2
    assert chain.calls == []           # no balance read without a wallet
    assert peach.requests == []        # and no quote
    assert client.last_funding_error is None
    assert proof_header(gateway.requests[1])["chain"] == "arc-testnet"  # historical literal


def test_sufficient_balance_pays_without_a_quote():
    gateway = FakeGateway(challenge(amount="0.01"))
    chain = FakeChain(usdc=1_000_000, eurc=25_000_000)  # 1 USDC held
    peach = FakePeach()
    client = make_client(gateway, chain, provider=make_provider(peach))

    assert client.get_paid("/v1/price") == {"paid": True}
    assert len(gateway.requests) == 2
    assert peach.requests == []
    assert client.last_funding_error is None


def test_a_mainnet_client_labels_its_proof_with_the_configured_network():
    gateway = FakeGateway(challenge(chain="arc-mainnet", chain_id=5042))
    chain = FakeChain(chain_id=5042, usdc=1_000_000)
    client = make_client(gateway, chain)

    assert client.get_paid("/v1/price") == {"paid": True}
    assert proof_header(gateway.requests[1])["chain"] == "arc-mainnet"


# --- the shortfall path -------------------------------------------------------


def test_shortfall_raises_a_reviewable_quote_and_does_not_retry():
    gateway = FakeGateway(challenge(amount="0.01"))
    chain = FakeChain(usdc=0, eurc=25_000_000)
    peach = FakePeach()
    client = make_client(gateway, chain, provider=make_provider(peach))

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    error = raised.value
    # no proof was sent: exactly the one challenge request
    assert len(gateway.requests) == 1
    assert isinstance(error, PaymentRequired)

    requirement = error.requirement
    assert requirement.network == "arc-mainnet"
    assert requirement.chain_id == 5042
    assert requirement.token == "USDC"
    assert requirement.required == 10_000        # 0.01 USDC in 6-dp base units
    assert requirement.available == 0
    assert requirement.shortfall == 10_000
    assert requirement.reference == "ref-1"

    quote = error.quote
    assert quote is not None
    assert quote.provider == "peach"
    assert quote.quote_id == QUOTE_ID
    assert quote.amount_in_eurc == Decimal("25")
    assert quote.expect_amount_out_usdc == Decimal("26.7894")
    assert quote.min_amount_out_usdc == Decimal("26.655453")
    assert quote.fee_amount == 270_600
    assert quote.fees["custom_fee_bps"] == 100
    assert quote.fees["total_fee_amount"] == 270_600
    assert quote.expires_at_unix == quote.quote_ts_ms // 1000 + DEADLINE_SECONDS
    assert quote.covers_shortfall is True
    assert quote.tx is not None                  # prepared, unsigned
    assert quote.to_dict()["has_prepared_tx"] is True
    assert any("quote id: " + QUOTE_ID == line for line in quote.review_lines())

    # exactly one quote, and it was a read-only GET with the fixed EURC input
    assert len(peach.requests) == 1
    sent = peach.requests[0]
    assert sent.method == "GET"
    assert sent.url.path.endswith("/router/swap")
    params = sent.url.params
    assert params["from"].lower() == ARC_EURC.lower()
    assert params["target"].lower() == ARC_USDC.lower()
    assert params["amount"] == str(AMOUNT_IN)
    assert params["by_amount_in"] == "true"
    assert params["executor"] == PAYER
    assert params["payer"] == PAYER


def test_a_fixed_input_that_cannot_cover_the_invoice_is_flagged_not_hidden():
    gateway = FakeGateway(challenge(amount="100"))
    chain = FakeChain(usdc=0, eurc=25_000_000)
    peach = FakePeach()
    client = make_client(gateway, chain, provider=make_provider(peach))

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    assert raised.value.quote is not None
    assert raised.value.quote.covers_shortfall is False
    assert any(
        "covers shortfall at the guaranteed minimum output: NO" in line
        for line in raised.value.quote.review_lines()
    )


def test_coverage_is_judged_on_the_guaranteed_minimum_not_the_expected_output():
    """expected 26.7894 covers 26.70; the signed minimum 26.655453 does not."""
    gateway = FakeGateway(challenge(amount="26.7"))
    chain = FakeChain(usdc=0, eurc=25_000_000)
    peach = FakePeach()
    client = make_client(gateway, chain, provider=make_provider(peach))

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    quote = raised.value.quote
    assert quote is not None
    assert quote.expect_amount_out_usdc > Decimal("26.7")
    assert quote.min_amount_out_usdc < Decimal("26.7")
    assert quote.covers_shortfall is False


def test_shortfall_without_a_provider_reports_no_quote():
    gateway = FakeGateway(challenge())
    chain = FakeChain(usdc=0)
    client = make_client(gateway, chain, provider=None)

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    assert raised.value.quote is None
    assert "provider" in raised.value.quote_error
    assert len(gateway.requests) == 1


def test_no_eurc_means_no_quote_and_no_provider_call():
    gateway = FakeGateway(challenge())
    chain = FakeChain(usdc=0, eurc=0)
    peach = FakePeach()
    client = make_client(gateway, chain, provider=make_provider(peach))

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    assert raised.value.quote is None
    assert "no EURC" in raised.value.quote_error
    assert peach.requests == []


def test_a_testnet_shortfall_degrades_to_a_plain_shortfall():
    gateway = FakeGateway(challenge(chain="arc-testnet", chain_id=5042002))
    chain = FakeChain(chain_id=5042002, usdc=0, eurc=25_000_000, network=ARC_TESTNET)
    peach = FakePeach()
    client = make_client(gateway, chain, network=ARC_TESTNET, provider=make_provider(peach))

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    assert raised.value.quote is None
    assert "mainnet only" in raised.value.quote_error
    assert peach.requests == []
    assert raised.value.requirement.network == "arc-testnet"


# --- graceful degradation -----------------------------------------------------


def test_an_unreadable_balance_is_not_a_shortfall_and_the_request_proceeds():
    gateway = FakeGateway(challenge())
    chain = FakeChain(usdc=0)
    chain.fail = "http500"
    peach = FakePeach()
    seen: list[Exception] = []
    client = make_client(gateway, chain, provider=make_provider(peach),
                         on_preflight_error=seen.append)

    assert client.get_paid("/v1/price") == {"paid": True}
    assert isinstance(client.last_funding_error, FundingPreflightUnavailable)
    assert seen == [client.last_funding_error]
    assert peach.requests == []
    assert len(gateway.requests) == 2  # the request continued and paid


def test_a_quote_failure_is_reported_and_never_becomes_a_payment():
    gateway = FakeGateway(challenge())
    chain = FakeChain(usdc=0, eurc=25_000_000)
    peach = FakePeach(body={"code": 5010, "msg": "no route for pair"})
    client = make_client(gateway, chain, provider=make_provider(peach))

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    assert raised.value.quote is None
    assert "funding quote failed" in raised.value.quote_error
    assert len(gateway.requests) == 1   # no proof sent


def test_a_quote_timeout_degrades_to_a_shortfall_without_a_quote():
    gateway = FakeGateway(challenge())
    chain = FakeChain(usdc=0, eurc=25_000_000)
    peach = FakePeach(fail="timeout")
    client = make_client(gateway, chain, provider=make_provider(peach))

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    assert raised.value.quote is None
    assert "Timeout" in raised.value.quote_error


@pytest.mark.parametrize(
    "bad_challenge",
    [
        challenge(chain="arc-devnet", chain_id=999),
        challenge(token="EURC"),
    ],
    ids=["unknown-chain", "non-usdc-token"],
)
def test_an_unreadable_challenge_degrades_and_the_request_proceeds(bad_challenge):
    gateway = FakeGateway(bad_challenge)
    chain = FakeChain(usdc=0)
    client = make_client(gateway, chain)

    assert client.get_paid("/v1/price") == {"paid": True}
    assert isinstance(client.last_funding_error, FundingPreflightUnavailable)
    assert chain.calls == []


@pytest.mark.parametrize("amount", ["-1", "0", "abc", "NaN", "Infinity", 0, -5, 1.5, True])
def test_an_amount_that_cannot_be_paid_is_not_signed(amount):
    gateway = FakeGateway(
        {"version": "x402-v1", "payment": {"chain": "arc-mainnet", "chain_id": 5042, "token": "USDC", "amount": amount}}
    )
    chain = FakeChain(usdc=0)
    client = make_client(gateway, chain)

    with pytest.raises(PaymentRequired):
        client.get_paid("/v1/price")
    assert len(gateway.requests) == 1  # nothing was signed or sent


def test_a_challenge_on_another_chain_than_the_client_is_not_measured():
    gateway = FakeGateway(challenge(chain="arc-mainnet", chain_id=5042))
    chain = FakeChain(chain_id=5042002, usdc=0)
    client = make_client(gateway, chain, network=ARC_TESTNET)

    assert client.get_paid("/v1/price") == {"paid": True}
    assert isinstance(client.last_funding_error, FundingPreflightUnavailable)
    assert "arc-mainnet" in str(client.last_funding_error)


def test_a_challenge_on_another_chain_than_the_wallet_is_not_measured():
    """No client network configured: the challenge picks the chain, the wallet reads another."""
    gateway = FakeGateway(challenge(chain="arc-testnet", chain_id=5042002))
    chain = FakeChain(chain_id=5042, usdc=0)
    wallet = ERC20Reader(PAYER, ARC_MAINNET, client=httpx.Client(transport=httpx.MockTransport(chain)))
    client = X402Client(BASE_URL, SELLER, wallet=wallet, transport=httpx.MockTransport(gateway))

    assert client.get_paid("/v1/price") == {"paid": True}
    assert isinstance(client.last_funding_error, FundingPreflightUnavailable)
    assert "refusing to compare balances across chains" in str(client.last_funding_error)
    assert chain.calls == []


def test_a_challenge_with_no_amount_is_refused_rather_than_signed_with_a_default():
    gateway = FakeGateway(
        {"version": "x402-v1", "payment": {"chain": "arc-mainnet", "chain_id": 5042, "token": "USDC"}}
    )
    client = X402Client(BASE_URL, SELLER, transport=httpx.MockTransport(gateway))

    with pytest.raises(PaymentRequired):
        client.get_paid("/v1/price")
    assert len(gateway.requests) == 1


def test_a_challenge_without_a_payment_object_records_a_preflight_error():
    gateway = FakeGateway({"version": "x402-v1"})
    chain = FakeChain(usdc=0)
    client = make_client(gateway, chain)

    with pytest.raises(PaymentRequired):
        client.get_paid("/v1/price")
    assert isinstance(client.last_funding_error, FundingPreflightUnavailable)
    assert chain.calls == []


# --- amounts and units --------------------------------------------------------


def test_a_matching_decimals_field_is_accepted_and_the_chain_units_are_used():
    gateway = FakeGateway(challenge(amount="0.5", decimals=6))
    chain = FakeChain(usdc=0, eurc=25_000_000)
    client = make_client(gateway, chain)

    with pytest.raises(InsufficientUSDC) as raised:
        client.get_paid("/v1/price")

    assert raised.value.requirement.required == 500_000


def test_a_challenge_whose_decimals_disagree_with_the_chain_is_not_measured():
    """6 is the chain's number; a challenge claiming 8 must not be compared to it."""
    gateway = FakeGateway(challenge(amount="0.5", decimals=8))
    chain = FakeChain(usdc=0, eurc=25_000_000)
    client = make_client(gateway, chain)

    assert client.get_paid("/v1/price") == {"paid": True}
    assert isinstance(client.last_funding_error, FundingPreflightUnavailable)
    assert "decimals" in str(client.last_funding_error)
    assert chain.calls == []


def test_a_challenge_naming_the_other_chain_by_name_only_is_refused():
    """No chain_id at all: the name alone must still be compared to the configured network."""
    gateway = FakeGateway(
        {"version": "x402-v1", "payment": {"chain": "arc-testnet", "token": "USDC", "amount": "0.01"}}
    )
    chain = FakeChain(chain_id=5042, usdc=0)
    client = make_client(gateway, chain)

    assert client.get_paid("/v1/price") == {"paid": True}
    assert isinstance(client.last_funding_error, FundingPreflightUnavailable)
    assert "arc-testnet" in str(client.last_funding_error)
    assert chain.calls == []


def test_to_base_units_is_exact_beyond_the_default_decimal_context():
    assert to_base_units("0.01", 6) == 10_000
    assert to_base_units(Decimal("1E+2"), 6) == 100_000_000
    assert to_base_units(0, 6) == 0
    huge = Decimal("123456789012345678901234.567890")
    assert to_base_units(huge, 6) == 123456789012345678901234567890


@pytest.mark.parametrize(
    "value,decimals",
    [(1.5, 6), (True, 6), ("0.0000001", 6), (Decimal("NaN"), 6), (Decimal("-1"), 6), ("abc", 6), ([], 6)],
)
def test_to_base_units_refuses_what_it_cannot_represent(value, decimals):
    with pytest.raises(ValueError):
        to_base_units(value, decimals)


def test_from_base_units_round_trips():
    assert from_base_units(26_789_400, 6) == Decimal("26.7894")
    assert from_base_units(0, 6) == Decimal("0")
    for value in ("0.000001", "1", "123456.789012"):
        assert from_base_units(to_base_units(value, 6), 6) == Decimal(value)


def test_the_sdk_conversion_agrees_with_the_peach_adapter_conversion():
    from sdk.peach_funding_quote import _from_base_units, _to_base_units

    for value in (Decimal("0"), Decimal("0.000001"), Decimal("25"), Decimal("123456.789012"),
                  Decimal("123456789012345678901234.567890")):
        assert to_base_units(value, 6) == _to_base_units(value, 6)
        assert from_base_units(to_base_units(value, 6), 6) == _from_base_units(_to_base_units(value, 6), 6)


# --- the retry path -----------------------------------------------------------


def test_a_retry_preserves_the_callers_own_headers():
    gateway = FakeGateway(challenge())
    chain = FakeChain(usdc=1_000_000)
    client = make_client(gateway, chain)

    assert client.request("GET", "/v1/price", headers={"X-Trace": "abc"}) == {"paid": True}
    retry = gateway.requests[1]
    assert retry.headers["x-trace"] == "abc"
    assert retry.headers["authorization"].startswith("x402 ")


def test_a_failing_retry_still_raises_payment_required():
    class Always402:
        def __call__(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(402, json={"payment": {"amount": "0.01"}})

    client = X402Client(BASE_URL, SELLER, transport=httpx.MockTransport(Always402()))
    with pytest.raises(PaymentRequired):
        client.get_paid("/v1/price")


# --- construction -------------------------------------------------------------


def test_a_wallet_on_another_network_than_the_client_is_refused():
    wallet = ERC20Reader(PAYER, ARC_TESTNET, client=httpx.Client(transport=httpx.MockTransport(FakeChain())))
    with pytest.raises(ValueError):
        X402Client(BASE_URL, SELLER, network=ARC_MAINNET, wallet=wallet)


@pytest.mark.parametrize("amount", [0, -1, 1.5, "0.0000001", True])
def test_a_provider_without_a_positive_fixed_input_is_refused(amount):
    with pytest.raises(ValueError):
        PeachFundingQuoteProvider(amount)
