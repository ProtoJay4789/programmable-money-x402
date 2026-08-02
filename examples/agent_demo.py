"""
End-to-end demo: an agent pays an x402 API on Arc.

This drives the full flow: agent → 402 challenge → USDC settlement (simulated)
→ paid response. Run against a live gateway:

    cd gateway && python3 -m src.gateway          # terminal 1
    python3 examples/agent_demo.py                # terminal 2

In simulation mode no real USDC moves — the gateway signs the proof with the
shared dev secret. Swap in a real facilitator (Q402, Coinbase CDP) for mainnet.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdk.client import X402Client  # noqa: E402

BASE_URL = "http://localhost:8095"
RECIPIENT = "0x0000000000000000000000000000000000000001"  # matches .env


def main() -> None:
    with X402Client(base_url=BASE_URL, recipient=RECIPIENT) as client:
        print("🏥 Health:", client.health())

        # First call without payment → 402 → client auto-solves → paid response
        price = client.get_paid("/v1/price", params={"symbol": "ETH", "tier": "standard"})
        print("💰 Price:", price)

        analysis = client.get_paid(
            "/v1/analyze",
            params={"address": "0x1234567890abcdef1234567890abcdef12345678", "tier": "micro"},
        )
        print("🔍 Analysis:", analysis)

        stream = client.get_paid("/v1/stream", params={"topic": "market", "tier": "standard"})
        print("📡 Stream:", stream)


if __name__ == "__main__":
    main()
