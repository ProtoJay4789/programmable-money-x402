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
    return hmac.compare_digest(signature, expected)
