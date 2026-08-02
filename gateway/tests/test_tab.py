"""Tests for tab voucher module — verification, scope enforcement, signing."""

from __future__ import annotations

import json
import time
import base64

import pytest

from src.tab import (
    SignedVoucher,
    VoucherPayload,
    ParsedRegistration,
    SessionCache,
    SessionCacheEntry,
    SellerTab,
    decode_voucher_header,
    parse_registration,
    verify_voucher_signature,
    enforce_scope,
    sign_voucher,
    voucher_to_header,
    InvalidVoucherError,
    ScopeViolationError,
    TAB_VOUCHER_HEADER,
)

GATEWAY_SECRET = "test-secret-for-testing"


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def valid_voucher() -> SignedVoucher:
    """Create a valid signed voucher for testing."""
    return sign_voucher(
        channel_id="test-channel-001",
        cumulative_amount="1000",
        sequence_number=1,
        gateway_secret=GATEWAY_SECRET,
    )


@pytest.fixture
def valid_registration() -> ParsedRegistration:
    """Create a valid session registration for testing."""
    return ParsedRegistration(
        max_amount=1000000,  # 1 USDC in atomic
        expires_at=int(time.time()) + 3600,  # 1 hour from now
        allowed_counterparty="0xTestRecipient",
        session_pubkey="aabbccddee" * 4,  # 40 hex chars = 20 bytes
        nonce=42,
    )


# ── Voucher Signing ────────────────────────────────────────────────────────


def test_sign_voucher_creates_valid_signature():
    """Signing a voucher should produce a valid HMAC signature."""
    voucher = sign_voucher(
        channel_id="test-chan",
        cumulative_amount="500",
        sequence_number=1,
        gateway_secret=GATEWAY_SECRET,
    )
    assert voucher.payload.channel_id == "test-chan"
    assert voucher.payload.cumulative_amount == "500"
    assert voucher.payload.sequence_number == 1
    assert len(voucher.session_signature) == 64  # SHA256 hex digest
    assert voucher.session_signature == voucher.session_signature.lower()


def test_sign_voucher_different_secrets_produce_different_signatures():
    """Different gateway secrets should produce different signatures."""
    v1 = sign_voucher("chan", "100", 1, "secret-a")
    v2 = sign_voucher("chan", "100", 1, "secret-b")
    assert v1.session_signature != v2.session_signature


# ── Voucher Header Encoding ─────────────────────────────────────────────────


def test_voucher_to_header_roundtrip():
    """voucher_to_header should produce a valid base64 header that decodes back."""
    original = sign_voucher("chan-1", "2000", 2, GATEWAY_SECRET)
    header = voucher_to_header(original)
    assert isinstance(header, str)
    assert len(header) > 0

    # Decode and verify
    decoded = base64.b64decode(header)
    parsed = json.loads(decoded)
    assert parsed["payload"]["channelId"] == "chan-1"
    assert parsed["payload"]["cumulativeAmount"] == "2000"
    assert parsed["payload"]["sequenceNumber"] == 2


# ── Voucher Decoding ────────────────────────────────────────────────────────


def test_decode_voucher_header_valid(valid_voucher):
    """Valid base64 header should decode to a SignedVoucher."""
    header = voucher_to_header(valid_voucher)
    decoded = decode_voucher_header(header)
    assert decoded.payload.channel_id == valid_voucher.payload.channel_id
    assert decoded.payload.cumulative_amount == valid_voucher.payload.cumulative_amount
    assert decoded.payload.sequence_number == valid_voucher.payload.sequence_number
    assert decoded.session_signature == valid_voucher.session_signature


def test_decode_voucher_header_none():
    """None header should raise InvalidVoucherError."""
    with pytest.raises(InvalidVoucherError, match="missing"):
        decode_voucher_header(None)


def test_decode_voucher_header_empty():
    """Empty header should raise InvalidVoucherError."""
    with pytest.raises(InvalidVoucherError, match="missing"):
        decode_voucher_header("")


def test_decode_voucher_header_invalid_base64():
    """Invalid base64 should raise InvalidVoucherError."""
    with pytest.raises(InvalidVoucherError, match="malformed"):
        decode_voucher_header("not-valid-base64!!!")


def test_decode_voucher_header_missing_fields():
    """Header missing required fields should raise InvalidVoucherError."""
    bad_json = base64.b64encode(json.dumps({"foo": "bar"}).encode()).decode()
    with pytest.raises(InvalidVoucherError, match="missing required"):
        decode_voucher_header(bad_json)


# ── Signature Verification ──────────────────────────────────────────────────


def test_verify_voucher_signature_valid(valid_voucher):
    """Valid voucher should pass signature verification."""
    # Should not raise
    verify_voucher_signature(valid_voucher, GATEWAY_SECRET)


def test_verify_voucher_signature_wrong_secret(valid_voucher):
    """Wrong secret should raise InvalidVoucherError."""
    with pytest.raises(InvalidVoucherError, match="HMAC"):
        verify_voucher_signature(valid_voucher, "wrong-secret")


def test_verify_voucher_signature_tampered_amount(valid_voucher):
    """Tampered amount should fail verification."""
    valid_voucher.payload.cumulative_amount = "9999"
    with pytest.raises(InvalidVoucherError, match="HMAC"):
        verify_voucher_signature(valid_voucher, GATEWAY_SECRET)


def test_verify_voucher_signature_tampered_channel(valid_voucher):
    """Tampered channel ID should fail verification."""
    valid_voucher.payload.channel_id = "different-channel"
    with pytest.raises(InvalidVoucherError, match="HMAC"):
        verify_voucher_signature(valid_voucher, GATEWAY_SECRET)


def test_verify_voucher_signature_tampered_sequence(valid_voucher):
    """Tampered sequence number should fail verification."""
    valid_voucher.payload.sequence_number = 99
    with pytest.raises(InvalidVoucherError, match="HMAC"):
        verify_voucher_signature(valid_voucher, GATEWAY_SECRET)


# ── Registration Parsing ────────────────────────────────────────────────────


def test_parse_registration_valid():
    """Valid registration JSON should parse correctly."""
    reg_data = {
        "maxAmount": 1000000,
        "expiresAt": int(time.time()) + 3600,
        "allowedCounterparty": "0xSeller",
        "sessionPubkey": "aabb" * 16,
        "nonce": 42,
    }
    reg_hex = json.dumps(reg_data).encode("utf-8").hex()
    parsed = parse_registration(reg_hex)
    assert parsed.max_amount == 1000000
    assert parsed.allowed_counterparty == "0xSeller"
    assert parsed.nonce == 42


def test_parse_registration_expired():
    """Expired registration should raise InvalidVoucherError."""
    reg_data = {
        "maxAmount": 1000000,
        "expiresAt": int(time.time()) - 3600,  # 1 hour ago
        "allowedCounterparty": "0xSeller",
        "sessionPubkey": "aabb" * 16,
        "nonce": 42,
    }
    reg_hex = json.dumps(reg_data).encode("utf-8").hex()
    with pytest.raises(InvalidVoucherError, match="expired"):
        parse_registration(reg_hex)


def test_parse_registration_zero_cap():
    """Zero maxAmount should raise InvalidVoucherError."""
    reg_data = {
        "maxAmount": 0,
        "expiresAt": int(time.time()) + 3600,
        "allowedCounterparty": "0xSeller",
        "sessionPubkey": "aabb" * 16,
        "nonce": 42,
    }
    reg_hex = json.dumps(reg_data).encode("utf-8").hex()
    with pytest.raises(InvalidVoucherError, match="maxAmount"):
        parse_registration(reg_hex)


def test_parse_registration_invalid_hex():
    """Invalid hex should raise InvalidVoucherError."""
    with pytest.raises(InvalidVoucherError, match="cannot parse"):
        parse_registration("not-hex!!")


# ── Scope Enforcement ───────────────────────────────────────────────────────


def test_enforce_scope_valid(valid_voucher, valid_registration):
    """Valid voucher and registration should pass scope enforcement."""
    enforce_scope(
        voucher=valid_voucher,
        registration=valid_registration,
        expected_counterparty="0xTestRecipient",
    )


def test_enforce_scope_exceeds_cap(valid_voucher, valid_registration):
    """Voucher exceeding cap should raise ScopeViolationError."""
    valid_voucher.payload.cumulative_amount = "9999999999"
    with pytest.raises(ScopeViolationError, match="cumulative_exceeds_cap"):
        enforce_scope(
            voucher=valid_voucher,
            registration=valid_registration,
            expected_counterparty="0xTestRecipient",
        )


def test_enforce_scope_expired(valid_voucher):
    """Expired session should raise ScopeViolationError."""
    expired_reg = ParsedRegistration(
        max_amount=1000000,
        expires_at=int(time.time()) - 10,  # 10 seconds ago
        allowed_counterparty="0xTestRecipient",
        session_pubkey="aabb" * 16,
        nonce=42,
    )
    with pytest.raises(ScopeViolationError, match="session_expired"):
        enforce_scope(
            voucher=valid_voucher,
            registration=expired_reg,
            expected_counterparty="0xTestRecipient",
        )


def test_enforce_scope_wrong_counterparty(valid_voucher, valid_registration):
    """Wrong counterparty should raise ScopeViolationError."""
    with pytest.raises(ScopeViolationError, match="wrong_counterparty"):
        enforce_scope(
            voucher=valid_voucher,
            registration=valid_registration,
            expected_counterparty="0xWrongSeller",
        )


def test_enforce_scope_non_monotonic(valid_voucher, valid_registration):
    """Non-monotonic cumulative should raise ScopeViolationError."""
    with pytest.raises(ScopeViolationError, match="non_monotonic"):
        enforce_scope(
            voucher=valid_voucher,
            registration=valid_registration,
            expected_counterparty="0xTestRecipient",
            previous_cumulative="2000",  # voucher has 1000, previous is 2000
        )


def test_enforce_scope_monotonic_ok(valid_voucher, valid_registration):
    """Monotonic cumulative should pass."""
    enforce_scope(
        voucher=valid_voucher,
        registration=valid_registration,
        expected_counterparty="0xTestRecipient",
        previous_cumulative="500",  # voucher has 1000 > 500
    )


# ── Session Cache ───────────────────────────────────────────────────────────


def test_session_cache_get_set():
    """Session cache should store and retrieve entries."""
    cache = SessionCache()
    entry = SessionCacheEntry(
        registration=ParsedRegistration(
            max_amount=1000, expires_at=9999999999,
            allowed_counterparty="0xS", session_pubkey="aa", nonce=1,
        ),
        last_cumulative="0",
    )
    cache.set("chan-1", entry)
    assert cache.get("chan-1") is entry
    assert cache.get("nonexistent") is None


def test_session_cache_update():
    """Session cache update should modify existing entry."""
    cache = SessionCache()
    entry = SessionCacheEntry(
        registration=ParsedRegistration(
            max_amount=1000, expires_at=9999999999,
            allowed_counterparty="0xS", session_pubkey="aa", nonce=1,
        ),
        last_cumulative="0",
    )
    cache.set("chan-1", entry)
    cache.update("chan-1", "500")
    assert cache.get("chan-1").last_cumulative == "500"


def test_session_cache_delete():
    """Session cache delete should remove entry."""
    cache = SessionCache()
    entry = SessionCacheEntry(
        registration=ParsedRegistration(
            max_amount=1000, expires_at=9999999999,
            allowed_counterparty="0xS", session_pubkey="aa", nonce=1,
        ),
        last_cumulative="0",
    )
    cache.set("chan-1", entry)
    cache.delete("chan-1")
    assert cache.get("chan-1") is None


# ── SellerTab ────────────────────────────────────────────────────────────────


def test_seller_tab_creation():
    """SellerTab should store channel info correctly."""
    tab = SellerTab(
        channel_id="chan-1",
        cumulative="1000",
        delivered_cumulative="500",
        session_public_key="aabbccdd",
    )
    assert tab.channel_id == "chan-1"
    assert tab.cumulative == "1000"
    assert tab.delivered_cumulative == "500"
    assert tab.session_public_key == "aabbccdd"


def test_seller_tab_no_session_key():
    """SellerTab should work without session public key."""
    tab = SellerTab(
        channel_id="chan-1",
        cumulative="0",
        delivered_cumulative="0",
    )
    assert tab.session_public_key is None


# ── VoucherPayload ──────────────────────────────────────────────────────────


def test_voucher_payload_to_dict():
    """VoucherPayload to_dict should produce correct dict."""
    payload = VoucherPayload(
        channel_id="chan-1",
        cumulative_amount="1000",
        sequence_number=1,
    )
    d = payload.to_dict()
    assert d["channelId"] == "chan-1"
    assert d["cumulativeAmount"] == "1000"
    assert d["sequenceNumber"] == 1


def test_voucher_payload_from_dict():
    """VoucherPayload from_dict should reconstruct correctly."""
    d = {"channelId": "chan-1", "cumulativeAmount": "2000", "sequenceNumber": 3}
    payload = VoucherPayload.from_dict(d)
    assert payload.channel_id == "chan-1"
    assert payload.cumulative_amount == "2000"
    assert payload.sequence_number == 3


# ── SignedVoucher ──────────────────────────────────────────────────────────


def test_signed_voucher_to_dict(valid_voucher):
    """SignedVoucher to_dict should include all fields."""
    d = valid_voucher.to_dict()
    assert "payload" in d
    assert "sessionPublicKey" in d
    assert "sessionRegistration" in d
    assert "sessionSignature" in d
    assert d["payload"]["channelId"] == valid_voucher.payload.channel_id


def test_signed_voucher_from_dict(valid_voucher):
    """SignedVoucher from_dict should reconstruct correctly."""
    d = valid_voucher.to_dict()
    restored = SignedVoucher.from_dict(d)
    assert restored.payload.channel_id == valid_voucher.payload.channel_id
    assert restored.session_signature == valid_voucher.session_signature
    assert restored.session_public_key == valid_voucher.session_public_key


# ── TAB_VOUCHER_HEADER constant ─────────────────────────────────────────────


def test_tab_voucher_header_constant():
    """TAB_VOUCHER_HEADER should be the correct header name."""
    assert TAB_VOUCHER_HEADER == "x-tab-voucher"
