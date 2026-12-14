"""
Tab voucher models and verification for the Arc x402 Gateway.

Adapted from @dexterai/x402/tab/seller — the OTS-backed streaming payment
protocol. This module implements the seller-side verification in Python:

  1. Voucher decoding (base64-JSON → SignedVoucher)
  2. HMAC-based signature verification (simulation mode)
  3. Scope enforcement (cap, expiry, counterparty, monotonicity)
  4. Session cache (one-time on-chain registration check)

In production, the HMAC would be replaced with ed25519 session-key
verification matching the Dexter protocol. For now, simulation mode
uses the same GATEWAY_SECRET for both x402 proofs and tab vouchers.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Any


# ── Models ──────────────────────────────────────────────────────────────────


@dataclass
class VoucherPayload:
    """The canonical payload signed by the buyer's session key."""

    channel_id: str
    cumulative_amount: str  # atomic units (6 decimals)
    sequence_number: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "channelId": self.channel_id,
            "cumulativeAmount": self.cumulative_amount,
            "sequenceNumber": self.sequence_number,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> VoucherPayload:
        return cls(
            channel_id=d["channelId"],
            cumulative_amount=str(d["cumulativeAmount"]),
            sequence_number=int(d["sequenceNumber"]),
        )


@dataclass
class SignedVoucher:
    """A voucher signed by the buyer's session key."""

    payload: VoucherPayload
    session_public_key: str  # hex-encoded 32 bytes
    session_registration: str  # hex-encoded 188 bytes
    session_signature: str  # hex-encoded 64 bytes (HMAC in sim mode)

    def to_dict(self) -> dict[str, Any]:
        return {
            "payload": self.payload.to_dict(),
            "sessionPublicKey": self.session_public_key,
            "sessionRegistration": self.session_registration,
            "sessionSignature": self.session_signature,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SignedVoucher:
        return cls(
            payload=VoucherPayload.from_dict(d["payload"]),
            session_public_key=d["sessionPublicKey"],
            session_registration=d["sessionRegistration"],
            session_signature=d["sessionSignature"],
        )


@dataclass
class ParsedRegistration:
    """Parsed 188-byte session registration (simplified for simulation mode)."""

    max_amount: int  # atomic units
    expires_at: int  # unix seconds
    allowed_counterparty: str  # seller address
    session_pubkey: str  # hex-encoded 32 bytes
    nonce: int


# ── Errors ────────────────────────────────────────────────────────────────────


class TabError(Exception):
    """Base error for tab operations."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"Tab error: {reason}{' (' + detail + ')' if detail else ''}")


class InvalidVoucherError(TabError):
    """Voucher signature or structure is invalid."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason, detail)


class ScopeViolationError(TabError):
    """Voucher violates session scope (cap, expiry, counterparty, monotonicity)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason, detail)


# ── Constants ─────────────────────────────────────────────────────────────────

TAB_VOUCHER_HEADER = "x-tab-voucher"
"""Header the buyer sends with each paid request. base64-encoded JSON of SignedVoucher."""

# ── Voucher decoding ─────────────────────────────────────────────────────────


def decode_voucher_header(header_value: str | None) -> SignedVoucher:
    """Decode and parse a SignedVoucher from the X-Tab-Voucher header."""
    if not header_value:
        raise InvalidVoucherError("signature_invalid", "missing X-Tab-Voucher header")

    try:
        json_bytes = base64.b64decode(header_value)
        parsed = json.loads(json_bytes)
    except (ValueError, base64.binascii.Error) as e:
        raise InvalidVoucherError("signature_invalid", f"malformed base64/JSON: {e}") from e

    if not isinstance(parsed, dict) or "payload" not in parsed or "sessionPublicKey" not in parsed:
        raise InvalidVoucherError("signature_invalid", "missing required fields")

    return SignedVoucher.from_dict(parsed)


# ── Registration parsing (simplified) ──────────────────────────────────────


def parse_registration(registration_hex: str) -> ParsedRegistration:
    """Parse a session registration from hex-encoded bytes.

    In simulation mode, the registration is a simplified JSON blob
    rather than the full 188-byte binary format.
    """
    try:
        # Try hex first
        raw = bytes.fromhex(registration_hex)
        decoded = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        try:
            # Try base64
            raw = base64.b64decode(registration_hex)
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, json.JSONDecodeError):
            try:
                # Try plain JSON string
                decoded = json.loads(registration_hex)
            except (ValueError, json.JSONDecodeError) as e:
                raise InvalidVoucherError("registration_invalid", f"cannot parse registration: {e}") from e

    if not isinstance(decoded, dict):
        raise InvalidVoucherError("registration_invalid", "registration must be a JSON object")

    max_amount = int(decoded.get("maxAmount", 0))
    if max_amount <= 0:
        raise InvalidVoucherError("registration_invalid", "maxAmount must be > 0")

    expires_at = int(decoded.get("expiresAt", 0))
    now_sec = int(time.time())
    if expires_at <= now_sec:
        raise InvalidVoucherError("registration_invalid", f"expired: expiresAt={expires_at} <= now={now_sec}")

    return ParsedRegistration(
        max_amount=max_amount,
        expires_at=expires_at,
        allowed_counterparty=str(decoded.get("allowedCounterparty", "")),
        session_pubkey=str(decoded.get("sessionPubkey", "")),
        nonce=int(decoded.get("nonce", 0)),
    )


# ── Signature verification (simulation mode) ────────────────────────────────


def verify_voucher_signature(
    voucher: SignedVoucher,
    gateway_secret: str,
) -> None:
    """Verify the HMAC signature on a voucher.

    In simulation mode, the signature is HMAC-SHA256 over the canonical
    message: channel_id | cumulative_amount | sequence_number.
    """
    message = f"{voucher.payload.channel_id}:{voucher.payload.cumulative_amount}:{voucher.payload.sequence_number}"

    expected = hmac.new(
        gateway_secret.encode(),
        message.encode(),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(voucher.session_signature, expected):
        raise InvalidVoucherError("signature_invalid", "HMAC verification rejected")


# ── Scope enforcement ──────────────────────────────────────────────────────


def enforce_scope(
    voucher: SignedVoucher,
    registration: ParsedRegistration,
    expected_counterparty: str,
    previous_cumulative: str | None = None,
) -> None:
    """Enforce session scope: cap, expiry, counterparty, monotonicity."""
    cumulative = int(voucher.payload.cumulative_amount)

    # Cap check
    if cumulative > registration.max_amount:
        raise ScopeViolationError(
            "cumulative_exceeds_cap",
            f"{cumulative} > {registration.max_amount}",
        )

    # Expiry check
    now_sec = int(time.time())
    if now_sec >= registration.expires_at:
        raise ScopeViolationError(
            "session_expired",
            f"now={now_sec} >= expiresAt={registration.expires_at}",
        )

    # Counterparty check (skip if expected is empty — simulation mode)
    if registration.allowed_counterparty and expected_counterparty:
        if registration.allowed_counterparty != expected_counterparty:
            raise ScopeViolationError(
                "wrong_counterparty",
                f"{registration.allowed_counterparty} != {expected_counterparty}",
            )

    # Monotonicity check
    if previous_cumulative is not None:
        prev = int(previous_cumulative)
        if cumulative <= prev:
            raise ScopeViolationError(
                "non_monotonic",
                f"cumulative={cumulative} not > previous={prev}",
            )


# ── Session cache ────────────────────────────────────────────────────────────


@dataclass
class SessionCacheEntry:
    """Cached session info for a channel."""

    registration: ParsedRegistration
    last_cumulative: str  # last accepted voucher's cumulative amount


class SessionCache:
    """Per-process cache of (channel_id → session info).

    Survives across many chunks of the same tab; cleared on process restart.
    """

    def __init__(self) -> None:
        self._map: dict[str, SessionCacheEntry] = {}

    def get(self, channel_id: str) -> SessionCacheEntry | None:
        return self._map.get(channel_id)

    def set(self, channel_id: str, entry: SessionCacheEntry) -> None:
        self._map[channel_id] = entry

    def update(self, channel_id: str, cumulative: str) -> None:
        entry = self._map.get(channel_id)
        if entry:
            entry.last_cumulative = cumulative

    def delete(self, channel_id: str) -> None:
        self._map.pop(channel_id, None)


# ── SellerTab handle ────────────────────────────────────────────────────────


@dataclass
class SellerTab:
    """Tab handle injected into request context by the middleware.

    The route handler reads this to drive a metered stream.
    """

    channel_id: str
    cumulative: str  # human amount already accepted via vouchers
    delivered_cumulative: str  # human amount delivered so far
    session_public_key: str | None = None


# ── Voucher signing (for simulation / testing) ──────────────────────────────


def sign_voucher(
    channel_id: str,
    cumulative_amount: str,
    sequence_number: int,
    gateway_secret: str,
    session_public_key: str = "aabbccdd" * 4,
    session_registration: str | None = None,
    allowed_counterparty: str = "0xTestRecipient",
) -> SignedVoucher:
    """Sign a voucher with HMAC for simulation/testing.

    If session_registration is None, generates a valid JSON registration
    hex-encoded for simulation mode.
    """
    if session_registration is None:
        import json as _json
        reg = _json.dumps({
            "maxAmount": 1000000,
            "expiresAt": int(time.time()) + 3600,
            "allowedCounterparty": allowed_counterparty,
            "sessionPubkey": session_public_key,
            "nonce": 42,
        })
        session_registration = reg.encode("utf-8").hex()

    message = f"{channel_id}:{cumulative_amount}:{sequence_number}"
    signature = hmac.new(
        gateway_secret.encode(),
        message.encode(),
        hashlib.sha256,
    ).hexdigest()

    return SignedVoucher(
        payload=VoucherPayload(
            channel_id=channel_id,
            cumulative_amount=cumulative_amount,
            sequence_number=sequence_number,
        ),
        session_public_key=session_public_key,
        session_registration=session_registration,
        session_signature=signature,
    )


def voucher_to_header(voucher: SignedVoucher) -> str:
    """Serialize a SignedVoucher to the X-Tab-Voucher header value."""
    return base64.b64encode(
        json.dumps(voucher.to_dict()).encode("utf-8")
    ).decode("ascii")
