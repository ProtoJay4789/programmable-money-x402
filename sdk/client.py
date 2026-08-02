"""
x402 Agent SDK — one call for any agent to pay x402 APIs.

The agent-side counterpart to the Arc x402 Gateway. An agent discovers a
paid endpoint, hits it, gets a 402 challenge, settles in USDC on Arc, and
retries with the proof — all in a few lines.

Usage:
    from sdk.client import X402Client

    client = X402Client(base_url="http://localhost:8088", recipient=RECIPIENT)
    data = client.get_paid("/v1/price", params={"symbol": "ETH", "tier": "standard"})

Simulation mode: the gateway's /v1/simulate-pay generates a valid HMAC proof
so the full flow works without real USDC.
"""

from __future__ import annotations

import json
import time
import hmac
import hashlib
import uuid
from typing import Any

import httpx


class PaymentRequired(Exception):
    """Raised when the server returns 402 with a payment challenge."""

    def __init__(self, challenge: dict[str, Any]):
        super().__init__("402 Payment Required")
        self.challenge = challenge


class X402Client:
    """Minimal x402 client — handles 402 challenge → proof → retry."""

    def __init__(
        self,
        base_url: str,
        recipient: str,
        gateway_secret: str = "dev-secret-change-in-production",
        timeout: float = 15.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.recipient = recipient
        self.gateway_secret = gateway_secret
        self.timeout = timeout
        self._client = httpx.Client(timeout=timeout)

    def _sign_proof(self, amount: str, valid_after: int, valid_before: int, nonce: str) -> str:
        """Sign a payment proof (simulation mode — same HMAC as the gateway).

        In production this is replaced by EIP-3009 transferWithAuthorization
        signed with the agent's Arc wallet key.
        """
        return hmac.new(
            self.gateway_secret.encode(),
            f"{amount}:{self.recipient}:{nonce}:{valid_after}:{valid_before}".encode(),
            hashlib.sha256,
        ).hexdigest()

    def _solve_challenge(self, challenge: dict[str, Any]) -> str:
        """Build an Authorization header that satisfies the 402 challenge."""
        payment = challenge.get("payment", {})
        amount = str(payment.get("amount", "0.001"))
        now = int(time.time())
        valid_after = now
        valid_before = now + 1800
        nonce = str(uuid.uuid4())

        signature = self._sign_proof(amount, valid_after, valid_before, nonce)
        proof = {
            "chain": "arc-testnet",
            "token": "USDC",
            "amount": amount,
            "recipient": self.recipient,
            "validAfter": valid_after,
            "validBefore": valid_before,
            "nonce": nonce,
            "signature": signature,
        }
        return "x402 " + json.dumps(proof)

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Make a request, auto-paying any 402 challenge."""
        url = self.base_url + path
        resp = self._client.request(method, url, **kwargs)

        if resp.status_code == 402:
            challenge = resp.json()
            auth_header = self._solve_challenge(challenge)
            resp = self._client.request(
                method, url, headers={"Authorization": auth_header}, **kwargs
            )

        if resp.status_code == 402:
            raise PaymentRequired(resp.json())
        resp.raise_for_status()
        return resp.json()

    def get_paid(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def health(self) -> dict[str, Any]:
        return self._client.get(self.base_url + "/v1/health").json()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "X402Client":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
