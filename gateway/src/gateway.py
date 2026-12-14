"""
Arc x402 Gateway — First x402 payment gateway on Arc testnet.

Arc uses USDC as native gas token (18 decimals). Chain ID: 5042002.
This gateway implements the x402 protocol: 402 challenge → EIP-3009 proof → verified response.
Also supports tab streaming payments via X-Tab-Voucher header (Dexter-compatible).
"""

from __future__ import annotations

import os
import uuid
import time
import hmac
import hashlib
import json
import random
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .helpers import (
    PRICING,
    RECIPIENT_ADDRESS,
    GATEWAY_SECRET,
    ARC_CHAIN_ID,
    ARC_RPC_URL,
    create_payment_challenge,
    verify_proof,
)
from .tab import SellerTab, TAB_VOUCHER_HEADER, voucher_to_header, sign_voucher
from .tab_or_exact import PaymentContext, tab_or_exact, payment_required_response

load_dotenv()

# ── App Setup ───────────────────────────────────────────────────────────────

app = FastAPI(
    title="Arc x402 Gateway",
    description="First x402 payment gateway on Arc testnet — USDC-native gas. Supports x402 one-shot and tab streaming payments.",
    version="0.2.0",
)

# ── CORS: a wildcard origin and credentials cannot coexist (Arthur, 2026-12-13) ────────────────
# Measured defect: allow_origins=["*"] together with allow_credentials=True. The CORS spec forbids
# a wildcard origin when credentials are allowed, so browsers drop the response — the playground
# failed silently while the config read as "open to everyone" to an auditor. Both halves were wrong
# in opposite directions.
#
# Now: origins come from CORS_ORIGINS (comma-separated). Unset -> no cross-origin browser access at
# all, which is the correct default for a payments API. Credentials are allowed ONLY when an explicit
# list is configured, because that is the only combination the spec permits.
_CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]

# ── SIMULATION ENDPOINTS MINT VALID PROOFS (Arthur, 2026-12-13) ────────────────────────────────
# Measured defect: /v1/simulate-pay and /v1/simulate-tab-voucher are UNAUTHENTICATED and
# UNCONDITIONAL, and both return proofs the gateway accepts. Deployed as-is, anyone can mint access
# to every paid endpoint for free — the payment gate is decorative. This is the single most serious
# finding of the OWASP pass, worse than the replay gap because it needs no captured header at all.
#
# Default OFF. 404 rather than 403, so a probe cannot tell the route exists. Tests turn it on
# explicitly through conftest.py, which is the only place it should ever be on.
ALLOW_SIMULATION = os.getenv("ALLOW_SIMULATION", "0").strip().lower() in ("1", "true", "yes")


def _simulation_only() -> None:
    if not ALLOW_SIMULATION:
        raise HTTPException(status_code=404, detail="Not Found")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=bool(_CORS_ORIGINS),
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "X-Tab-Voucher"],
)

# ── Models ──────────────────────────────────────────────────────────────────


class PaymentChallenge(BaseModel):
    version: str = "x402-v1"
    payment: dict[str, Any]


class PaymentProof(BaseModel):
    chain: str = "arc-testnet"
    token: str = "USDC"
    amount: str
    recipient: str
    validAfter: int
    validBefore: int
    nonce: str
    signature: str  # HMAC-signed proof for simulation mode


class HealthResponse(BaseModel):
    status: str = "ok"
    chain: str = "Arc Testnet"
    chain_id: int = ARC_CHAIN_ID
    rpc_url: str = ARC_RPC_URL
    recipient: str = ""


class PriceResponse(BaseModel):
    symbol: str
    price: float
    timestamp: str
    tier: str
    payment_mode: str


# ── Helpers (thin wrappers around shared helpers) ────────────────────────────


def _create_payment_challenge(tier: str) -> dict[str, Any]:
    """Create an x402 payment challenge (thin wrapper)."""
    return create_payment_challenge(tier)


def _verify_proof(proof: PaymentProof) -> bool:
    """Verify a payment proof (thin wrapper)."""
    return verify_proof(
        amount=proof.amount,
        recipient=proof.recipient,
        nonce=proof.nonce,
        valid_after=proof.validAfter,
        valid_before=proof.validBefore,
        signature=proof.signature,
    )


def _extract_proof(request: Request) -> PaymentProof | None:
    """Extract and parse payment proof from Authorization header."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("x402 "):
        return None

    try:
        data = json.loads(auth[5:])
        return PaymentProof(**data)
    except (ValueError, KeyError, TypeError):
        return None


# ── Routes ──────────────────────────────────────────────────────────────────


@app.get("/v1/health", response_model=HealthResponse)
async def health():
    """Health check — no payment required."""
    return HealthResponse(
        recipient=RECIPIENT_ADDRESS[:8] + "..." if RECIPIENT_ADDRESS else "not configured"
    )


@app.get("/v1/price")
async def get_price(
    payment: PaymentContext = Depends(tab_or_exact),
    symbol: str = "ETH",
    tier: str = "standard",
):
    """Get a token price — x402 or tab-gated endpoint.

    First call without payment returns 402 challenge.
    Second call with valid proof or tab voucher returns the price data.
    """
    # Validate tier
    if tier not in PRICING:
        raise HTTPException(status_code=400, detail=f"Invalid tier: {tier}. Options: {list(PRICING.keys())}")

    if not payment.is_paid:
        return payment_required_response(tier)

    # Paid — return simulated price data
    base_price = {"ETH": 3500.0, "BTC": 65000.0, "SOL": 145.0, "ARC": 1.0}
    price = base_price.get(symbol, 100.0) * (1 + random.uniform(-0.02, 0.02))
    return {
        "symbol": symbol,
        "price": round(price, 2),
        "tier": tier,
        "payment_mode": payment.mode,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


@app.get("/v1/analyze")
async def analyze(
    payment: PaymentContext = Depends(tab_or_exact),
    address: str = "",
    tier: str = "standard",
):
    """Analyze a wallet address — x402 or tab-gated endpoint."""
    if not address or not address.startswith("0x") or len(address) != 42:
        raise HTTPException(status_code=400, detail="Invalid address format")

    if tier not in PRICING:
        raise HTTPException(status_code=400, detail=f"Invalid tier: {tier}")

    if not payment.is_paid:
        return payment_required_response(tier)

    # Paid — return simulated analysis
    return {
        "address": address,
        "tier": tier,
        "payment_mode": payment.mode,
        "risk_score": random.randint(1, 100),
        "total_value": round(random.uniform(100, 100000), 2),
        "transaction_count": random.randint(10, 5000),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


@app.get("/v1/stream")
async def stream_data(
    payment: PaymentContext = Depends(tab_or_exact),
    topic: str = "market",
    tier: str = "standard",
):
    """Stream data — tab-gated endpoint for SSE-style streaming.

    Accepts tab vouchers for per-chunk billing. Returns a batch of
    simulated data points. In production this would be an SSE stream.
    """
    if tier not in PRICING:
        raise HTTPException(status_code=400, detail=f"Invalid tier: {tier}")

    if not payment.is_paid:
        return payment_required_response(tier)

    # Return simulated streaming data
    data_points = []
    for i in range(5):
        data_points.append({
            "sequence": i + 1,
            "topic": topic,
            "value": round(random.uniform(0, 100), 4),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })

    return {
        "status": "streaming",
        "payment_mode": payment.mode,
        "tab_channel": payment.tab.channel_id if payment.tab else None,
        "data_points": data_points,
    }


@app.post("/v1/simulate-pay")
async def simulate_payment(proof: PaymentProof):
    """Simulate a payment for testing — generates a valid HMAC proof.

    GATED 2026-12-13: 404 unless ALLOW_SIMULATION is set. This endpoint mints working proofs.

    In production, this would be handled by a facilitator (Q402, Coinbase CDP).
    """
    _simulation_only()
    # Generate a valid proof for the given params
    now = int(time.time())
    if proof.validAfter == 0:
        proof.validAfter = now
    if proof.validBefore == 0:
        proof.validBefore = now + 1800
    if not proof.nonce:
        proof.nonce = str(uuid.uuid4())

    signature = hmac.new(
        GATEWAY_SECRET.encode(),
        f"{proof.amount}:{proof.recipient}:{proof.nonce}:{proof.validAfter}:{proof.validBefore}".encode(),
        hashlib.sha256,
    ).hexdigest()

    auth_header = json.dumps({
        "chain": "arc-testnet", "token": "USDC",
        "amount": proof.amount, "recipient": proof.recipient,
        "validAfter": proof.validAfter, "validBefore": proof.validBefore,
        "nonce": proof.nonce, "signature": signature,
    })

    return {
        "status": "proof_generated",
        "proof": {
            "chain": "arc-testnet",
            "token": "USDC",
            "amount": proof.amount,
            "recipient": proof.recipient,
            "validAfter": proof.validAfter,
            "validBefore": proof.validBefore,
            "nonce": proof.nonce,
            "signature": signature,
        },
        "authorization_header": "x402 " + auth_header,
    }


@app.post("/v1/simulate-tab-voucher")
async def simulate_tab_voucher(
    channel_id: str = "test-channel-001",
    cumulative_amount: str = "1000",
    sequence_number: int = 1,
):
    """Generate a valid tab voucher for testing."""
    _simulation_only()
    voucher = sign_voucher(
        channel_id=channel_id,
        cumulative_amount=cumulative_amount,
        sequence_number=sequence_number,
        gateway_secret=GATEWAY_SECRET,
    )
    header_value = voucher_to_header(voucher)
    return {
        "status": "voucher_generated",
        "voucher": voucher.to_dict(),
        "header": TAB_VOUCHER_HEADER + ": " + header_value,
    }


@app.post("/v1/verify")
async def verify_payment(proof: PaymentProof):
    """Verify a payment proof."""
    is_valid = _verify_proof(proof)
    return {
        "valid": is_valid,
        "chain": "arc-testnet",
        "chain_id": ARC_CHAIN_ID,
        "amount": proof.amount,
        "recipient": proof.recipient,
    }


@app.get("/openapi.json")
async def openapi():
    """Return OpenAPI spec for agent discovery."""
    return app.openapi()


# ── Main ─────────────────────────────────────────────────────────────────────


def main():
    """Run the gateway server."""
    import uvicorn

    port = int(os.getenv("PORT", "8088"))
    host = os.getenv("HOST", "0.0.0.0")

    if not RECIPIENT_ADDRESS:
        print("⚠️  RECIPIENT_ADDRESS not set. Payment challenges will have empty recipient.")
        print("   Set RECIPIENT_ADDRESS in .env or environment.")

    print(f"🚀 Arc x402 Gateway starting on {host}:{port}")
    print(f"   Chain: Arc Testnet (ID: {ARC_CHAIN_ID})")
    print(f"   RPC:   {ARC_RPC_URL}")
    tier_str = ", ".join(f'{k} (${v["amount"]} USDC)' for k, v in PRICING.items())
    print(f"   Tiers: {tier_str}")
    print(f"   Tab streaming: ✅ (X-Tab-Voucher header)")
    print()

    uvicorn.run(
        "src.gateway:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
