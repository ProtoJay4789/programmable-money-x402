"""Tests for Arc x402 Gateway — x402 proofs and tab vouchers."""

from __future__ import annotations

import json
import hmac
import hashlib
import time
import uuid
import base64

import pytest
from httpx import ASGITransport, AsyncClient

from src.gateway import app, PRICING, RECIPIENT_ADDRESS, GATEWAY_SECRET
from src.tab import sign_voucher, voucher_to_header


@pytest.fixture
async def client():
    """Create an async test client."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def _generate_proof(amount: str = "0.01", recipient: str = "0xTestAddress12345678901234567890123456789012"):
    """Generate a valid HMAC proof for testing."""
    now = int(time.time())
    nonce = str(uuid.uuid4())
    signature = hmac.new(
        GATEWAY_SECRET.encode(),
        f"{amount}:{recipient}:{nonce}:{now}:{now + 1800}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return {
        "chain": "arc-testnet",
        "token": "USDC",
        "amount": amount,
        "recipient": recipient,
        "validAfter": now,
        "validBefore": now + 1800,
        "nonce": nonce,
        "signature": signature,
    }


def _generate_tab_voucher_header(
    channel_id: str | None = None,
    cumulative_amount: str = "1000",
    sequence_number: int = 1,
) -> str:
    """Generate a valid X-Tab-Voucher header for testing."""
    if channel_id is None:
        channel_id = f"test-channel-{uuid.uuid4().hex[:12]}"
    voucher = sign_voucher(
        channel_id=channel_id,
        cumulative_amount=cumulative_amount,
        sequence_number=sequence_number,
        gateway_secret=GATEWAY_SECRET,
        allowed_counterparty=RECIPIENT_ADDRESS or "0xTestRecipient",
    )
    return voucher_to_header(voucher)


# ── Health Check ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_check(client):
    """Health endpoint should return 200 with chain info."""
    resp = await client.get("/v1/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["chain"] == "Arc Testnet"
    assert data["chain_id"] == 5042002


# ── 402 Challenge (no payment) ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_price_endpoint_returns_402(client):
    """Price endpoint without payment should return 402."""
    resp = await client.get("/v1/price?symbol=ETH")
    assert resp.status_code == 402
    data = resp.json()
    assert data["version"] == "x402-v1"
    assert "payment" in data
    assert data["payment"]["chain"] == "arc-testnet"
    assert data["payment"]["token"] == "USDC"
    assert data["payment"]["amount"] == "0.01"  # standard tier
    assert "reference" in data["payment"]


@pytest.mark.asyncio
async def test_price_endpoint_micro_tier(client):
    """Micro tier should return $0.001 challenge."""
    resp = await client.get("/v1/price?symbol=ETH&tier=micro")
    assert resp.status_code == 402
    data = resp.json()
    assert data["payment"]["amount"] == "0.001"


@pytest.mark.asyncio
async def test_price_endpoint_premium_tier(client):
    """Premium tier should return $0.05 challenge."""
    resp = await client.get("/v1/price?symbol=ETH&tier=premium")
    assert resp.status_code == 402
    data = resp.json()
    assert data["payment"]["amount"] == "0.05"


@pytest.mark.asyncio
async def test_price_endpoint_invalid_tier(client):
    """Invalid tier should return 400."""
    resp = await client.get("/v1/price?symbol=ETH&tier=invalid")
    assert resp.status_code == 400
    data = resp.json()
    assert "detail" in data


# ── x402 Payment (Authorization header) ────────────────────────────────────


@pytest.mark.asyncio
async def test_price_endpoint_with_x402_proof(client):
    """Price endpoint with valid x402 proof should return data."""
    proof = _generate_proof()
    auth_header = "x402 " + json.dumps(proof)
    resp = await client.get(
        "/v1/price?symbol=ETH",
        headers={"Authorization": auth_header},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["symbol"] == "ETH"
    assert data["payment_mode"] == "x402"
    assert "price" in data
    assert data["price"] > 0


# ── Tab Voucher Payment (X-Tab-Voucher header) ─────────────────────────────


@pytest.mark.asyncio
async def test_price_endpoint_with_tab_voucher(client):
    """Price endpoint with valid tab voucher should return data."""
    tab_header = _generate_tab_voucher_header()
    resp = await client.get(
        "/v1/price?symbol=ETH",
        headers={"X-Tab-Voucher": tab_header},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["symbol"] == "ETH"
    assert data["payment_mode"] == "tab"
    assert "price" in data
    assert data["price"] > 0


@pytest.mark.asyncio
async def test_price_endpoint_invalid_tab_voucher(client):
    """Price endpoint with invalid tab voucher should return 402."""
    resp = await client.get(
        "/v1/price?symbol=ETH",
        headers={"X-Tab-Voucher": "invalid-base64!!!"},
    )
    assert resp.status_code == 402


# ── Analyze Endpoint ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_analyze_endpoint_returns_402(client):
    """Analyze endpoint without payment should return 402."""
    resp = await client.get("/v1/analyze?address=0x1234567890123456789012345678901234567890")
    assert resp.status_code == 402
    data = resp.json()
    assert data["version"] == "x402-v1"


@pytest.mark.asyncio
async def test_analyze_endpoint_with_x402(client):
    """Analyze endpoint with valid x402 proof should return data."""
    proof = _generate_proof()
    auth_header = "x402 " + json.dumps(proof)
    resp = await client.get(
        "/v1/analyze?address=0x1234567890123456789012345678901234567890",
        headers={"Authorization": auth_header},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["address"] == "0x1234567890123456789012345678901234567890"
    assert data["payment_mode"] == "x402"
    assert "risk_score" in data


@pytest.mark.asyncio
async def test_analyze_endpoint_with_tab(client):
    """Analyze endpoint with valid tab voucher should return data."""
    tab_header = _generate_tab_voucher_header()
    resp = await client.get(
        "/v1/analyze?address=0x1234567890123456789012345678901234567890",
        headers={"X-Tab-Voucher": tab_header},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["payment_mode"] == "tab"
    assert "risk_score" in data


@pytest.mark.asyncio
async def test_analyze_endpoint_invalid_address(client):
    """Invalid address should return 400."""
    resp = await client.get("/v1/analyze?address=invalid")
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_analyze_endpoint_missing_address(client):
    """Missing address should return 400."""
    resp = await client.get("/v1/analyze")
    assert resp.status_code == 400


# ── Stream Endpoint ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stream_endpoint_returns_402(client):
    """Stream endpoint without payment should return 402."""
    resp = await client.get("/v1/stream?topic=market")
    assert resp.status_code == 402


@pytest.mark.asyncio
async def test_stream_endpoint_with_tab(client):
    """Stream endpoint with valid tab voucher should return data."""
    tab_header = _generate_tab_voucher_header()
    resp = await client.get(
        "/v1/stream?topic=market",
        headers={"X-Tab-Voucher": tab_header},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "streaming"
    assert data["payment_mode"] == "tab"
    assert len(data["data_points"]) == 5


@pytest.mark.asyncio
async def test_stream_endpoint_with_x402(client):
    """Stream endpoint with valid x402 proof should return data."""
    proof = _generate_proof()
    auth_header = "x402 " + json.dumps(proof)
    resp = await client.get(
        "/v1/stream?topic=market",
        headers={"Authorization": auth_header},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "streaming"
    assert data["payment_mode"] == "x402"


# ── Payment Simulation ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_simulate_payment(client):
    """Simulate payment should generate a valid proof."""
    resp = await client.post(
        "/v1/simulate-pay",
        json={
            "chain": "arc-testnet",
            "token": "USDC",
            "amount": "0.01",
            "recipient": "0xTestAddress12345678901234567890123456789012",
            "validAfter": 0,
            "validBefore": 0,
            "nonce": "",
            "signature": "",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "proof_generated"
    assert "proof" in data
    assert data["proof"]["amount"] == "0.01"
    assert data["proof"]["signature"] != ""


# ── Tab Voucher Simulation ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_simulate_tab_voucher(client):
    """Simulate tab voucher should generate a valid voucher."""
    resp = await client.post(
        "/v1/simulate-tab-voucher?channel_id=test-chan&cumulative_amount=500&sequence_number=1",
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "voucher_generated"
    assert "voucher" in data
    assert data["voucher"]["payload"]["channelId"] == "test-chan"
    assert data["voucher"]["payload"]["cumulativeAmount"] == "500"
    assert "header" in data


# ── Payment Verification ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_verify_valid_proof(client):
    """Valid proof should verify successfully."""
    proof = _generate_proof()
    resp = await client.post("/v1/verify", json=proof)
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["amount"] == "0.01"


@pytest.mark.asyncio
async def test_verify_expired_proof(client):
    """Expired proof should fail verification."""
    proof = _generate_proof()
    proof["validAfter"] = int(time.time()) - 7200  # 2 hours ago
    proof["validBefore"] = int(time.time()) - 3600  # 1 hour ago
    # Re-sign with new timestamps
    signature = hmac.new(
        GATEWAY_SECRET.encode(),
        f"{proof['amount']}:{proof['recipient']}:{proof['nonce']}:{proof['validAfter']}:{proof['validBefore']}".encode(),
        hashlib.sha256,
    ).hexdigest()
    proof["signature"] = signature

    resp = await client.post("/v1/verify", json=proof)
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False


@pytest.mark.asyncio
async def test_verify_tampered_proof(client):
    """Tampered proof should fail verification."""
    proof = _generate_proof()
    proof["amount"] = "100.0"  # Tampered amount
    # Don't re-sign — signature won't match

    resp = await client.post("/v1/verify", json=proof)
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False


# ── OpenAPI ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_openapi_spec(client):
    """OpenAPI spec should be available for agent discovery."""
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    data = resp.json()
    assert data["info"]["title"] == "Arc x402 Gateway"
    assert "paths" in data
    assert "/v1/health" in data["paths"]
    assert "/v1/price" in data["paths"]
    assert "/v1/analyze" in data["paths"]
    assert "/v1/stream" in data["paths"]
    assert "/v1/simulate-pay" in data["paths"]
    assert "/v1/simulate-tab-voucher" in data["paths"]
    assert "/v1/verify" in data["paths"]


# ── Pricing Configuration ───────────────────────────────────────────────────


def test_pricing_tiers():
    """All pricing tiers should have valid amounts."""
    for tier, config in PRICING.items():
        amount = float(config["amount"])
        assert amount > 0, f"Tier {tier} has non-positive amount"
        assert amount <= 1.0, f"Tier {tier} amount too high"
        assert config["description"], f"Tier {tier} missing description"


def test_pricing_tier_count():
    """Should have exactly 3 pricing tiers."""
    assert len(PRICING) == 3
    assert "micro" in PRICING
    assert "standard" in PRICING
    assert "premium" in PRICING
