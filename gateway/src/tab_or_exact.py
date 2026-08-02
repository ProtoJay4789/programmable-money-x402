"""
Combined middleware supporting both tab streaming and one-shot x402 payments.

The `tab_or_exact` dependency checks for a tab voucher first, then
falls back to x402 proof extraction. Route handlers use this to
support both payment modes transparently.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import Request, HTTPException, Response

from .tab import TAB_VOUCHER_HEADER, SellerTab
from .tab_middleware import extract_tab_voucher
from .helpers import create_payment_challenge


class PaymentContext:
    """Payment context attached to a request after middleware processing.

    Either a tab (streaming) or a one-shot x402 proof.
    """

    def __init__(
        self,
        mode: Literal["tab", "x402", "none"],
        tab: SellerTab | None = None,
        tier: str | None = None,
    ):
        self.mode = mode
        self.tab = tab
        self.tier = tier

    @property
    def is_paid(self) -> bool:
        return self.mode in ("tab", "x402")


def _extract_x402_proof(request: Request) -> dict[str, Any] | None:
    """Extract and parse x402 proof from Authorization header."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("x402 "):
        return None

    try:
        return json.loads(auth[5:])
    except (ValueError, TypeError):
        return None


async def tab_or_exact(
    request: Request,
    tier: str = "standard",
) -> PaymentContext:
    """FastAPI dependency: accept tab voucher OR x402 proof.

    Priority:
      1. X-Tab-Voucher header → tab mode
      2. Authorization: x402 ... header → x402 mode
      3. Neither → PaymentContext(mode='none')

    Route handlers check `ctx.is_paid` to decide whether to serve
    or return a 402 challenge.
    """
    # Check tab voucher first
    tab = await extract_tab_voucher(request)
    if tab is not None:
        return PaymentContext(mode="tab", tab=tab, tier=tier)

    # Check x402 proof
    proof = _extract_x402_proof(request)
    if proof is not None:
        return PaymentContext(mode="x402", tier=tier)

    # No payment
    return PaymentContext(mode="none", tier=tier)


def payment_required_response(tier: str = "standard"):
    """Return a 402 Payment Required response with a fresh challenge."""
    challenge = create_payment_challenge(tier)
    return Response(
        content=json.dumps(challenge),
        status_code=402,
        headers={"Content-Type": "application/json"},
    )
