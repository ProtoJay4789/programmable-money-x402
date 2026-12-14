"""Replay protection and CORS shape — the two defects found on 2026-12-13.

Each test is written to FAIL on the pre-patch code, so it is a guard rather than a description.
"""
from __future__ import annotations

import time
import uuid

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from src.gateway import app, GATEWAY_SECRET
from src.helpers import verify_proof, _SEEN_NONCES


def _proof(nonce=None, amount="0.01", valid_before=None):
    import hashlib, hmac
    now = int(time.time())
    nonce = nonce or str(uuid.uuid4())
    vb = valid_before if valid_before is not None else now + 60
    sig = hmac.new(GATEWAY_SECRET.encode(),
                   f"{amount}:RECIPIENT:{nonce}:{now}:{vb}".encode(), hashlib.sha256).hexdigest()
    return dict(amount=amount, recipient="RECIPIENT", nonce=nonce,
                valid_after=now, valid_before=vb, signature=sig)


def test_same_proof_rejected_second_time():
    p = _proof()
    assert verify_proof(**p) is True, "a fresh proof must be accepted"
    assert verify_proof(**p) is False, "the SAME proof must not buy a second request"


def test_two_distinct_proofs_both_accepted():
    assert verify_proof(**_proof()) is True
    assert verify_proof(**_proof()) is True


def test_bad_signature_does_not_burn_the_nonce():
    good = _proof()
    bad = {**good, "signature": "0" * 64}
    assert verify_proof(**bad) is False
    assert verify_proof(**good) is True, "a forged attempt must not consume a nonce it cannot sign for"


def test_expired_nonce_is_purged():
    p = _proof()
    assert verify_proof(**p) is True
    _SEEN_NONCES[p["nonce"]] = int(time.time()) - 1
    from src.helpers import nonce_already_used
    assert nonce_already_used(p["nonce"]) is False, "an expired nonce should be forgotten"


@pytest.mark.asyncio
async def test_cors_never_combines_wildcard_with_credentials():
    """The middleware must not be constructed with ['*'] + credentials — browsers reject that."""
    cors = [m for m in app.user_middleware if "CORSMiddleware" in str(m)]
    assert cors, "CORS middleware missing"
    opts = cors[0].kwargs
    assert not (opts.get("allow_origins") == ["*"] and opts.get("allow_credentials")), \
        "wildcard origin + credentials is invalid per the CORS spec"


@pytest.mark.asyncio
async def test_simulate_endpoints_are_gated_when_disabled(monkeypatch):
    """Deployed with ALLOW_SIMULATION unset, the proof-minting endpoints must not answer at all."""
    import src.gateway as G
    monkeypatch.setattr(G, "ALLOW_SIMULATION", False)
    async with AsyncClient(transport=ASGITransport(app=G.app), base_url="http://t") as c:
        r = await c.post("/v1/simulate-pay", json={"chain": "arc-testnet", "token": "USDC",
                                                    "amount": "0.01", "recipient": "x",
                                                    "validAfter": 0, "validBefore": 0,
                                                    "nonce": "", "signature": ""})
        assert r.status_code == 404, f"simulate-pay answered {r.status_code} with simulation off"
        # it is a POST route: a GET is refused by the router (405) before the handler, which is
        # why the gate must be probed with the real method
        r2 = await c.post("/v1/simulate-tab-voucher?channel_id=t&cumulative_amount=500&sequence_number=1")
        assert r2.status_code == 404, f"simulate-tab-voucher answered {r2.status_code} with simulation off"
