"""Tests for the Peach EURC -> USDC funding quote adapter.

Tests that exercise the network path drive the real client through
``httpx.MockTransport``, so request construction, the envelope rules and the
failure paths listed under each section heading run exactly as they do against
``api.peach.ag``. Configuration, request-validation and export tests need no
transport at all. No network access is required.
"""

from __future__ import annotations

import copy
import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from sdk.peach_funding_quote import (
    ARC_EURC,
    ARC_USDC,
    PeachApiError,
    PeachConfig,
    PeachConfigError,
    PeachFundingQuote,
    PeachFundingQuoteClient,
    PeachFundingQuoteRequest,
    PeachHTTPError,
    PeachMalformedResponseError,
    PeachQuoteError,
    PeachQuoteMismatchError,
    PeachQuoteTimeoutError,
    PeachRequestError,
    PeachTransportError,
    PeachUnsupportedPairError,
    quote_eurc_to_usdc,
)

EXECUTOR = "0xB6c0C5859Df4fA84bD17727e468e297006a05a3c"
OTHER = "0x1111111111111111111111111111111111111111"
ROUTER = "0xb3401Af65D38cc51cAeC2DaC2D75cbC33525023d"
# A fixed timestamp in the PAST (2026-05-28T20:26:40Z): the adapter refuses a
# quote_ts more than MAX_CLOCK_SKEW_SECONDS ahead of the local clock, and a
# constant only ever moves further into the past.
QUOTE_TS_MS = 1_780_000_000_123
QUOTE_ID = "0x" + "ab" * 32
PLAN_HASH = "0x" + "cd" * 32
SIGNATURE = "0x" + "ef" * 65

# 25 EURC in, 27.06 USDC gross, 1.00% custom fee, 0.50% slippage.
AMOUNT_IN = 25_000_000
AMOUNT_OUT_GROSS = 27_060_000
CUSTOM_FEE = 270_600            # 100 bps of the gross output
EXPECT_OUT = 26_789_400         # gross minus custom fee
AMOUNT_OUT_MIN = 26_655_453     # floor(EXPECT_OUT * 9950 / 10000)


def _payload(**overrides: object) -> dict:
    """A complete, schema-valid Success envelope. Overrides apply to ``data``."""
    data: dict = {
        "request_id": "req_01HQ8Z",
        "quote_id": QUOTE_ID,
        "quote_ts": QUOTE_TS_MS,
        "amount_in": str(AMOUNT_IN),
        "amount_out": str(AMOUNT_OUT_GROSS),
        "expect_amount_out": str(EXPECT_OUT),
        "custom_fee_bps": 100,
        "custom_fee_amount": str(CUSTOM_FEE),
        "integrator_fee_amount": "216480",
        "protocol_fee_amount": "54120",
        "custom_fee_receiver": OTHER,
        "protocol_cut_bps": 2000,
        "deviation_ratio": "",
        "contracts": {"execution_router": ROUTER},
        "gas": 180_000,
        "execution_mode": "DIRECT_ALLOWANCE",
        "execution_status": "TRANSACTION_READY",
        "plan_hash": PLAN_HASH,
        "aggregator_signature": SIGNATURE,
        "aggregator_signer": OTHER,
        "payer": EXECUTOR,
        "executor": EXECUTOR,
        "recipient": EXECUTOR,
        "tx": {
            "to": ROUTER,
            "data": "0xdeadbeef",
            "value": "0",
            "entrypoint": "executePlan",
            "amount_out_min": str(AMOUNT_OUT_MIN),
        },
    }
    data.update(overrides)
    return {"code": 200, "msg": "success", "data": data}


def _client(handler, **config_kwargs) -> PeachFundingQuoteClient:
    config = PeachConfig(**config_kwargs)
    return PeachFundingQuoteClient(config, transport=httpx.MockTransport(handler))


def _request(**kwargs) -> PeachFundingQuoteRequest:
    params = {"amount_eurc": Decimal("25"), "executor": EXECUTOR}
    params.update(kwargs)
    return PeachFundingQuoteRequest(**params)


# --- success -----------------------------------------------------------------


def test_success_parses_quote_rate_fees_expiry_and_raw_payload():
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_payload())

    quote = _client(handler).quote_eurc_to_usdc(_request())

    assert isinstance(quote, PeachFundingQuote)
    assert quote.amount_in == AMOUNT_IN
    assert quote.amount_in_eurc == Decimal("25")
    assert quote.expect_amount_out == EXPECT_OUT
    assert quote.expect_amount_out_usdc == Decimal("26.7894")
    assert quote.amount_out_gross == AMOUNT_OUT_GROSS
    assert quote.rate == Decimal(EXPECT_OUT) / Decimal(AMOUNT_IN)  # net rate
    assert quote.gross_rate == Decimal(AMOUNT_OUT_GROSS) / Decimal(AMOUNT_IN)
    assert quote.fees.total_fee_amount == CUSTOM_FEE
    assert quote.fees.custom_fee_bps == 100
    assert quote.fees.custom_fee_receiver == OTHER
    assert quote.amount_out_min == AMOUNT_OUT_MIN
    assert quote.tx.entrypoint == "executePlan"
    assert quote.tx.value == 0
    assert quote.execution_router == ROUTER
    assert quote.raw["expect_amount_out"] == str(EXPECT_OUT)

    # Expiry is derived from quote_ts (ms) + the deadline we sent, and the
    # liveness check errs toward EXPIRED inside the clock-skew guard band.
    expected_expiry = datetime.fromtimestamp(QUOTE_TS_MS / 1000, tz=timezone.utc) + timedelta(seconds=120)
    assert quote.expires_at == expected_expiry
    assert quote.expires_at_unix == QUOTE_TS_MS // 1000 + 120
    assert quote.must_refetch(now=expected_expiry - timedelta(seconds=16)) is False
    assert quote.must_refetch(now=expected_expiry - timedelta(seconds=14)) is True
    assert quote.must_refetch(now=expected_expiry) is True

    # Exactly one request, to the documented path, with the documented params.
    assert len(sent) == 1
    request = sent[0]
    assert request.method == "GET"
    assert request.url.scheme == "https"
    assert request.url.host == "api.peach.ag"
    assert request.url.path == "/arc/router/swap"
    params = request.url.params
    assert params["from"] == ARC_EURC
    assert params["target"] == ARC_USDC
    assert params["amount"] == str(AMOUNT_IN)
    assert params["executor"] == EXECUTOR
    assert params["payer"] == EXECUTOR
    assert params["recipient"] == EXECUTOR
    assert params["by_amount_in"] == "true"
    assert params["v"] == "1001500"
    assert params["slippage_bps"] == "50"
    assert params["deadline_secs"] == "120"
    assert "apikey" not in params
    # A real User-Agent is mandatory: a bare client UA gets blocked at the edge,
    # which would read as "the provider is down".
    assert "peach-quote" in request.headers["user-agent"]
    assert request.headers["accept"] == "application/json"
    # The stored request map must never carry the credential.
    assert "apikey" not in quote.request_params
    assert quote.request_params["amount"] == str(AMOUNT_IN)


def test_recipient_defaults_to_executor_and_slippage_override_is_sent():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=_payload())

    quote = _client(handler, slippage_bps=25).quote_eurc_to_usdc(
        _request(slippage_bps=75, deadline_seconds=45)
    )

    assert seen["slippage_bps"] == "75"
    assert seen["deadline_secs"] == "45"
    assert seen["recipient"] == EXECUTOR
    assert quote.deadline_seconds == 45


def test_api_key_is_sent_as_query_parameter_and_never_stored_or_reprd():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=_payload())

    config = PeachConfig(api_key="test-key-not-real")
    quote = PeachFundingQuoteClient(config, transport=httpx.MockTransport(handler)).quote_eurc_to_usdc(
        _request()
    )

    assert seen["apikey"] == "test-key-not-real"
    assert "apikey" not in quote.request_params
    assert "test-key-not-real" not in repr(config)
    assert "test-key-not-real" not in repr(quote)
    assert "***" in repr(config)


def test_env_api_key_is_used_when_config_has_none(monkeypatch):
    monkeypatch.setenv("PEACH_API_KEY", "env-key-not-real")
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, json=_payload())

    _client(handler).quote_eurc_to_usdc(_request())
    assert seen["apikey"] == "env-key-not-real"


def test_config_from_env_reads_documented_variables(monkeypatch):
    monkeypatch.setenv("PEACH_ARC_BASE_URL", "https://api.example.test/arc")
    monkeypatch.setenv("PEACH_API_KEY", "env-key")
    monkeypatch.setenv("PEACH_TIMEOUT_SECONDS", "3.5")

    config = PeachConfig.from_env()

    assert config.base_url == "https://api.example.test/arc"
    assert config.resolved_api_key() == "env-key"
    assert config.timeout_seconds == 3.5


def test_raw_payload_is_a_separate_copy_of_the_parsed_data():
    payload = _payload()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    quote = _client(handler).quote_eurc_to_usdc(_request())

    assert quote.raw == payload["data"]
    # The audit copy is mutable state the caller may annotate; the parsed fields
    # must not alias it, at any depth (a shallow copy would leave tx aliased).
    quote.raw["tx"]["amount_out_min"] = "1"
    quote.raw["expect_amount_out"] = "1"
    assert quote.amount_out_min == AMOUNT_OUT_MIN
    assert quote.expect_amount_out == EXPECT_OUT


# --- malformed responses -----------------------------------------------------


def test_malformed_non_json_body_is_refused_not_defaulted():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>gateway</html>")

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "not JSON" in str(excinfo.value)


def test_malformed_envelope_without_data_is_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 200, "msg": "success"})

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "data" in str(excinfo.value)


def test_malformed_non_integer_amount_is_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(expect_amount_out="12.5"))

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "expect_amount_out" in str(excinfo.value)


@pytest.mark.parametrize(
    "overrides, field",
    [
        ({"expect_amount_out": "-1"}, "expect_amount_out"),
        ({"tx": {"to": ROUTER, "data": "0xdeadbeef", "value": "0",
                 "entrypoint": "executePlan", "amount_out_min": "0"}}, "amount_out_min"),
        ({"quote_ts": QUOTE_TS_MS // 1000}, "quote_ts"),
        ({"quote_id": "0x1234"}, "quote_id"),
        ({"execution_mode": "DELEGATED"}, "execution_mode"),
        ({"tx": {"to": ROUTER, "data": "0xdeadbeef", "value": "0x1234",
                 "entrypoint": "executePlan", "amount_out_min": str(AMOUNT_OUT_MIN)}}, "tx.value"),
        ({"tx": {"to": ROUTER, "data": "0xabc", "value": "0",
                 "entrypoint": "executePlan", "amount_out_min": str(AMOUNT_OUT_MIN)}}, "tx.data"),
        ({"tx": {"to": OTHER, "data": "0xdeadbeef", "value": "0",
                 "entrypoint": "executePlan", "amount_out_min": str(AMOUNT_OUT_MIN)}}, "tx.to"),
        ({"execution_status": "PENDING"}, "execution_status"),
        ({"plan_hash": "0x1234"}, "plan_hash"),
        ({"aggregator_signature": ""}, "aggregator_signature"),
        ({"protocol_cut_bps": 10_001}, "protocol_cut_bps"),
        ({"tx": {"to": ROUTER, "data": "0xdeadbeef", "value": "0",
                 "entrypoint": "transfer", "amount_out_min": str(AMOUNT_OUT_MIN)}}, "entrypoint"),
        ({"tx": {"to": ROUTER, "data": "0xdeadbeef", "value": "0",
                 "entrypoint": "executePlan", "amount_out_min": str(EXPECT_OUT + 1)}}, "amount_out_min"),
    ],
)
def test_each_malformed_shape_is_refused(overrides, field):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(**overrides))

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert field in str(excinfo.value)


def test_plan_minimum_below_the_requested_slippage_is_refused():
    # A positive minimum that is nonetheless laxer than the slippage we asked
    # for: the plan would permit a worse fill than the caller requested.
    payload = _payload(
        tx={
            "to": ROUTER,
            "data": "0xdeadbeef",
            "value": "0",
            "entrypoint": "executePlan",
            "amount_out_min": "1000000",
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "slippage" in str(excinfo.value)


@pytest.mark.parametrize(
    "overrides, field",
    [
        ({"custom_fee_bps": -1}, "custom_fee_bps"),
        ({"custom_fee_bps": 10_001}, "custom_fee_bps"),
        ({"protocol_cut_bps": -1}, "protocol_cut_bps"),
        ({"custom_fee_bps": 0}, "custom_fee_amount"),
        ({"custom_fee_amount": "0"}, "custom_fee_amount"),
        ({"amount_out": "1000"}, "expect_amount_out"),
    ],
)
def test_contradictory_or_out_of_range_economics_are_refused(overrides, field):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(**overrides))

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert field in str(excinfo.value)


def test_future_dated_quote_timestamp_is_refused():
    future_ms = int(time.time() * 1000) + 3_600_000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(quote_ts=future_ms))

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "future" in str(excinfo.value)


def test_json_array_body_is_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps([1, 2, 3]).encode())

    with pytest.raises(PeachMalformedResponseError):
        _client(handler).quote_eurc_to_usdc(_request())


def test_http_200_with_code_200_but_status_500_is_contradictory():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"code": 200, "msg": "ok", "data": _payload()["data"]})

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert excinfo.value.http_status == 500


# --- timeouts and transport --------------------------------------------------


def test_timeout_raises_a_timeout_error_naming_the_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    with pytest.raises(PeachQuoteTimeoutError) as excinfo:
        _client(handler, timeout_seconds=2.5).quote_eurc_to_usdc(_request())

    assert excinfo.value.timeout_seconds == 2.5
    assert "2.5s" in str(excinfo.value)
    # Timeout is a transport failure, and every failure is a PeachQuoteError.
    assert isinstance(excinfo.value, PeachTransportError)
    assert isinstance(excinfo.value, PeachQuoteError)


def test_connect_error_is_a_transport_error_not_a_quote():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns", request=request)

    with pytest.raises(PeachTransportError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert not isinstance(excinfo.value, PeachQuoteTimeoutError)


def test_http_503_without_json_is_an_http_error_with_the_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream unavailable")

    with pytest.raises(PeachHTTPError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert excinfo.value.http_status == 503
    assert "503" in str(excinfo.value)


def test_http_503_with_application_code_5030_is_an_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"code": 5030, "msg": "service unavailable"})

    with pytest.raises(PeachApiError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert excinfo.value.code == 5030
    assert excinfo.value.http_status == 503


# --- credential hygiene ------------------------------------------------------


SECRET = "test-key-must-never-leak"


def test_api_key_is_redacted_from_a_non_json_error_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text=f"Bad Request: apikey={SECRET} rejected")

    with pytest.raises(PeachHTTPError) as excinfo:
        _client(handler, api_key=SECRET).quote_eurc_to_usdc(_request())

    assert SECRET not in str(excinfo.value)
    assert SECRET not in json.dumps(excinfo.value.details)
    assert "***" in excinfo.value.details["body_excerpt"]


def test_api_key_is_redacted_from_a_provider_error_message():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 4000, "msg": f"invalid apikey {SECRET}"})

    with pytest.raises(PeachApiError) as excinfo:
        _client(handler, api_key=SECRET).quote_eurc_to_usdc(_request())
    assert SECRET not in str(excinfo.value)


def test_transport_error_does_not_chain_the_httpx_exception_holding_the_url():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns", request=request)

    with pytest.raises(PeachTransportError) as excinfo:
        _client(handler, api_key=SECRET).quote_eurc_to_usdc(_request())

    # A chained httpx exception keeps the request URL (with apikey), so the
    # raised error must carry neither a cause nor an implicit context.
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None
    assert SECRET not in str(excinfo.value)


def test_api_key_is_redacted_from_a_field_echoed_back_in_a_malformed_response():
    # A provider that reflects the credential into a field the adapter quotes in
    # an error detail must not leak it into a log line.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(custom_fee_receiver=SECRET))

    with pytest.raises(PeachMalformedResponseError) as excinfo:
        _client(handler, api_key=SECRET).quote_eurc_to_usdc(_request())

    assert SECRET not in str(excinfo.value)
    assert SECRET not in json.dumps(excinfo.value.details)
    assert "***" in json.dumps(excinfo.value.details)


def test_expiry_guard_band_covers_the_accepted_clock_skew():
    from sdk.peach_funding_quote import EXPIRY_SKEW_SECONDS, MAX_CLOCK_SKEW_SECONDS

    # A future-dated quote_ts can overstate the deadline by at most
    # MAX_CLOCK_SKEW_SECONDS, so the guard band must be at least that large.
    assert EXPIRY_SKEW_SECONDS >= MAX_CLOCK_SKEW_SECONDS


def test_timeout_does_not_chain_the_httpx_exception():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(PeachQuoteTimeoutError) as excinfo:
        _client(handler, api_key=SECRET).quote_eurc_to_usdc(_request())
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


def test_json_null_body_is_malformed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"null")

    with pytest.raises(PeachMalformedResponseError):
        _client(handler).quote_eurc_to_usdc(_request())


# --- unsupported pair / provider refusals ------------------------------------


def test_unsupported_pair_from_provider_code_5010_is_its_own_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 5010, "msg": "no route"})

    with pytest.raises(PeachUnsupportedPairError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())

    caught = excinfo.value
    assert caught.code == 5010
    assert caught.source == "provider"
    assert isinstance(caught, PeachApiError)
    assert "EURC->USDC" in str(caught)


def test_other_business_errors_are_api_errors_not_unsupported_pair():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 4000, "msg": "invalid request"})

    with pytest.raises(PeachApiError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert not isinstance(excinfo.value, PeachUnsupportedPairError)
    assert excinfo.value.code == 4000


def test_token_risk_code_4040_is_not_swallowed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 4040, "msg": "honeypot"})

    with pytest.raises(PeachApiError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert excinfo.value.code == 4040


# --- order mismatch ----------------------------------------------------------


def test_quoted_amount_in_must_match_the_requested_amount():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(amount_in="1000000"))

    with pytest.raises(PeachQuoteMismatchError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "amount_in" in str(excinfo.value)


def test_quoted_executor_must_match_the_requested_executor():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(executor=OTHER, payer=OTHER, recipient=OTHER))

    with pytest.raises(PeachQuoteMismatchError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "executor" in str(excinfo.value)


def test_payer_must_equal_executor_in_a_direct_swap_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(payer=OTHER))

    with pytest.raises(PeachQuoteMismatchError):
        _client(handler).quote_eurc_to_usdc(_request())


def test_quoted_recipient_must_match_the_requested_recipient():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload(recipient=OTHER))

    with pytest.raises(PeachQuoteMismatchError) as excinfo:
        _client(handler).quote_eurc_to_usdc(_request())
    assert "recipient" in str(excinfo.value)


EVIL_ROUTER = "0x2222222222222222222222222222222222222222"


def _payload_with_router(router: str) -> dict:
    return _payload(
        contracts={"execution_router": router},
        tx={
            "to": router,
            "data": "0xdeadbeef",
            "value": "0",
            "entrypoint": "executePlan",
            "amount_out_min": str(AMOUNT_OUT_MIN),
        },
    )


def test_a_self_consistent_unknown_router_is_refused_only_when_pinned():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload_with_router(EVIL_ROUTER))

    # Internal consistency alone cannot detect a different-but-consistent
    # router, so the adapter says so by allowing an explicit pin.
    quote = _client(handler).quote_eurc_to_usdc(_request())
    assert quote.execution_router == EVIL_ROUTER

    with pytest.raises(PeachQuoteMismatchError) as excinfo:
        _client(handler, expected_execution_router=ROUTER).quote_eurc_to_usdc(_request())
    assert "pinned" in str(excinfo.value)

    # A pin that matches the returned router is accepted.
    quoted = _client(handler, expected_execution_router=EVIL_ROUTER).quote_eurc_to_usdc(_request())
    assert quoted.execution_router == EVIL_ROUTER


# --- request validation ------------------------------------------------------


@pytest.mark.parametrize(
    "amount",
    [Decimal("0"), Decimal("-1"), "abc", float(25.0), Decimal("1.0000001"), Decimal("NaN")],
)
def test_invalid_amounts_are_rejected_before_any_request(amount):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        calls.append(request)
        return httpx.Response(200, json=_payload())

    with pytest.raises(PeachRequestError):
        _client(handler).quote_eurc_to_usdc(_request(amount_eurc=amount))
    assert calls == []


def test_amount_accepts_int_decimal_and_string_forms():
    assert _request(amount_eurc=25).amount_base_units == AMOUNT_IN
    assert _request(amount_eurc=Decimal("25.000001")).amount_base_units == 25_000_001
    assert _request(amount_eurc="0.5").amount_base_units == 500_000


def test_large_amount_converts_exactly_without_decimal_context_rounding():
    # A 29-significant-digit amount: `Decimal * 10**6` under the default
    # 28-digit context rounds the coefficient, so this asserts the exact digit
    # string that a context-driven conversion cannot produce.
    amount = Decimal("12345678901234567890123.456789")
    request = _request(amount_eurc=amount)
    assert request.amount_base_units == 12345678901234567890123456789


def test_amount_above_the_u128_limit_is_refused():
    ceiling = 2**128 - 1
    too_high = ceiling + 1

    def eurc_str(base_units: int) -> str:
        return f"{base_units // 10**6}.{base_units % 10**6:06d}"

    for amount in (eurc_str(too_high), Decimal(2**128)):
        with pytest.raises(PeachRequestError) as excinfo:
            _request(amount_eurc=amount)
        assert "u128" in str(excinfo.value)

    # The exact ceiling in base units is still accepted.
    assert _request(amount_eurc=eurc_str(ceiling)).amount_base_units == ceiling


def test_whole_token_amounts_render_exactly_at_u128_scale():
    units = 2**128 - 1
    amount_str = f"{units // 10**6}.{units % 10**6:06d}"
    payload = _payload(
        amount_in=str(units),
        amount_out=str(units),
        expect_amount_out=str(units),
        custom_fee_bps=0,
        custom_fee_amount="0",
        integrator_fee_amount="0",
        protocol_fee_amount="0",
        protocol_cut_bps=0,
        custom_fee_receiver="",
        tx={
            "to": ROUTER,
            "data": "0xdeadbeef",
            "value": "0",
            "entrypoint": "executePlan",
            "amount_out_min": str(units),
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    quote = _client(handler).quote_eurc_to_usdc(_request(amount_eurc=amount_str))

    # Division under the ambient 28-digit context would round these; the
    # properties must return the exact value.
    assert quote.amount_in_eurc == Decimal(amount_str)
    assert quote.expect_amount_out_usdc == Decimal(amount_str)
    assert quote.rate == 1


def test_invalid_request_overrides_are_refused():
    for kwargs in (
        {"slippage_bps": -1},
        {"slippage_bps": 10_000},
        {"slippage_bps": True},
        {"deadline_seconds": 0},
        {"deadline_seconds": -5},
        {"deadline_seconds": True},
    ):
        with pytest.raises(PeachRequestError):
            _request(**kwargs)


def test_payer_differing_from_executor_is_refused_locally():
    with pytest.raises(PeachRequestError) as excinfo:
        _request(payer=OTHER)
    assert "payer must equal executor" in str(excinfo.value)


def test_bad_executor_address_is_refused():
    with pytest.raises(PeachRequestError):
        _request(executor="0xnot-an-address")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_url": "api.peach.ag/arc"},
        {"timeout_seconds": 0},
        {"slippage_bps": 10_000},
        {"deadline_seconds": 0},
        {"chain_id": 5042002},
        {"expected_execution_router": "0xnot-an-address"},
        {"timeout_seconds": -1},
        {"slippage_bps": -1},
        {"deadline_seconds": -5},
    ],
)
def test_invalid_config_is_refused(kwargs):
    with pytest.raises(PeachConfigError):
        PeachConfig(**kwargs)


# --- lifecycle ---------------------------------------------------------------


def test_an_injected_client_is_not_closed_by_the_adapter():
    injected = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=_payload())))
    adapter = PeachFundingQuoteClient(PeachConfig(), client=injected)

    adapter.quote_eurc_to_usdc(_request())
    adapter.close()

    assert not injected.is_closed
    injected.close()


def test_context_manager_closes_an_owned_client():
    adapter = PeachFundingQuoteClient(
        PeachConfig(), transport=httpx.MockTransport(lambda request: httpx.Response(200, json=_payload()))
    )
    with adapter as client:
        client.quote_eurc_to_usdc(_request())
    assert adapter._client.is_closed  # noqa: SLF001 - proves the socket is released


def test_module_level_helper_quotes_and_closes():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_payload())

    quote = quote_eurc_to_usdc(
        "25", EXECUTOR, PeachConfig(), transport=httpx.MockTransport(handler)
    )
    assert quote.expect_amount_out == EXPECT_OUT


def test_exported_types_are_importable_from_the_sdk_package():
    import sdk

    for name in (
        "PeachConfig",
        "PeachFundingQuote",
        "PeachFundingQuoteClient",
        "PeachFundingQuoteRequest",
        "PeachUnsupportedPairError",
        "quote_eurc_to_usdc",
    ):
        assert hasattr(sdk, name), name
