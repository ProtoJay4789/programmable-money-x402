"""
Shared helpers for the Arc x402 Gateway — no FastAPI dependencies.

Extracted to break the circular import between gateway.py and tab_or_exact.py.
"""

from __future__ import annotations

import os
import uuid
import time
import hmac
import hashlib
from typing import Any

from dotenv import load_dotenv

# Load .env BEFORE the config block reads os.getenv. Previously load_dotenv()
# was called in gateway.py *after* these constants were imported, so a .env
# created by following the README had no effect.
load_dotenv()

# ── Configuration (read from env) ──────────────────────────────────────────

ARC_RPC_URL = os.getenv("ARC_RPC_URL", "https://rpc.testnet.arc.network")
ARC_CHAIN_ID = int(os.getenv("ARC_CHAIN_ID", "5042002"))
RECIPIENT_ADDRESS = os.getenv("RECIPIENT_ADDRESS", "")
GATEWAY_SECRET = os.getenv("GATEWAY_SECRET", "dev-secret-change-in-production")

# Pricing tiers
PRICING: dict[str, dict[str, Any]] = {
    "micro": {
        "amount": "0.001",
        "description": "Token price check, basic analytics",
    },
    "standard": {
        "amount": "0.01",
        "description": "LP position analysis, market data",
    },
    "premium": {
        "amount": "0.05",
        "description": "Portfolio optimization, risk scoring",
    },
}


def create_payment_challenge(tier: str) -> dict[str, Any]:
    """Create an x402 payment challenge for the given pricing tier."""
    pricing = PRICING.get(tier, PRICING["standard"])
    now = int(time.time())
    return {
        "version": "x402-v1",
        "payment": {
            "chain": "arc-testnet",
            "chain_id": ARC_CHAIN_ID,
            "token": "USDC",
            "amount": pricing["amount"],
            "recipient": RECIPIENT_ADDRESS,
            "validAfter": now,
            "validBefore": now + 1800,  # 30 min window
            "reference": str(uuid.uuid4()),
            "tier": tier,
            "description": pricing["description"],
        },
        "instructions": (
            f"Send {pricing['amount']} USDC on Arc testnet (chain {ARC_CHAIN_ID}) "
            f"to {RECIPIENT_ADDRESS}. Valid for ~30 min."
        ),
    }


# ── REPLAY PROTECTION (Arthur, 2026-12-13) ────────────────────────────────────────────────────
# Measured defect: verify_proof() checked the HMAC and the time window and nothing else, so ONE
# proof stayed valid for its entire 30-minute window, unlimited times. A captured Authorization
# header bought the same endpoint all afternoon — for a per-request gateway that is the revenue
# model leaking, not an edge case. Grep for a nonce store before this patch: zero hits.
#
# Shape: remember every accepted nonce until its own `valid_before` passes, then forget it. The
# expiry is per-proof, so no separate TTL knob can drift from the window it is meant to cover.
_SEEN_NONCES: dict[str, int] = {}


def _purge_expired(now: int) -> None:
    """Drop nonces whose window has closed.

    Runs on EVERY check, not past a size threshold. My first version skipped below 512 entries —
    which made "an expired nonce is forgotten" false in exactly the low-traffic case the unit test
    probes, i.e. the guard was true only where it was never exercised. The cost is safe: only VALID
    proofs are ever inserted (the signature is checked first), so the dict is bounded by real paid
    traffic inside one 30-minute window, and an attacker cannot grow it.
    """
    for n, exp in list(_SEEN_NONCES.items()):
        if exp <= now:
            del _SEEN_NONCES[n]


def nonce_already_used(nonce: str, now: int | None = None) -> bool:
    """True when this nonce was already accepted. Also purges expired entries on the way."""
    now = int(time.time()) if now is None else now
    _purge_expired(now)
    return nonce in _SEEN_NONCES


def remember_nonce(nonce: str, valid_before: int) -> None:
    """Record an accepted nonce until its proof window closes."""
    _SEEN_NONCES[nonce] = int(valid_before)


def verify_proof(
    amount: str,
    recipient: str,
    nonce: str,
    valid_after: int,
    valid_before: int,
    signature: str,
) -> bool:
    """Verify a payment proof.

    In simulation mode, we use HMAC-signed proofs.
    In production, this would verify EIP-3009 signatures against the USDC contract.
    """
    # Time window check
    now = int(time.time())
    if now < valid_after or now > valid_before:
        return False

    # Simulation mode: verify HMAC signature
    expected = hmac.new(
        GATEWAY_SECRET.encode(),
        f"{amount}:{recipient}:{nonce}:{valid_after}:{valid_before}".encode(),
        hashlib.sha256,
    ).hexdigest()

    # Constant-time comparison
    if not hmac.compare_digest(signature, expected):
        return False

    # Replay gate: a valid signature is not a fresh one. Checked AFTER the signature so an
    # attacker cannot burn a nonce they cannot sign for, and recorded only on success.
    if nonce_already_used(nonce, now):
        return False
    remember_nonce(nonce, valid_before)
    return True
