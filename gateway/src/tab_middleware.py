"""
FastAPI middleware dependency for tab voucher extraction.

Provides a reusable FastAPI dependency that extracts and verifies
tab vouchers from incoming requests, attaching a SellerTab to the
request state for route handlers to use.
"""

from __future__ import annotations

from fastapi import Request, HTTPException

from .tab import (
    TAB_VOUCHER_HEADER,
    SellerTab,
    SessionCache,
    SessionCacheEntry,
    decode_voucher_header,
    parse_registration,
    verify_voucher_signature,
    enforce_scope,
)
from .helpers import GATEWAY_SECRET, RECIPIENT_ADDRESS

# Global session cache (per-process)
_session_cache = SessionCache()


async def extract_tab_voucher(request: Request) -> SellerTab | None:
    """FastAPI dependency: extract and verify a tab voucher from the request.

    Returns a SellerTab if a valid voucher is present, or None if no
    X-Tab-Voucher header is set (caller should return 402 challenge).

    Raises HTTPException(402) with a fresh challenge if the voucher is
    invalid, expired, or violates scope.

    Security: signature is verified BEFORE caching registration to
    prevent registration poisoning attacks.
    """
    header_value = request.headers.get(TAB_VOUCHER_HEADER)
    if not header_value:
        return None

    try:
        voucher = decode_voucher_header(header_value)
    except Exception as e:
        raise HTTPException(status_code=402, detail=f"Invalid voucher: {e}")

    channel_id = voucher.payload.channel_id

    # Step 1: Verify signature FIRST (before any state mutation)
    # This prevents registration poisoning — an attacker with no valid
    # signature cannot inject a forged registration into the cache.
    try:
        verify_voucher_signature(voucher, GATEWAY_SECRET)
    except Exception as e:
        raise HTTPException(status_code=402, detail=f"Invalid voucher signature: {e}")

    # Step 2: Look up or build session entry (signature already verified)
    entry = _session_cache.get(channel_id)
    if not entry:
        # First voucher for this channel — parse registration
        registration = parse_registration(voucher.session_registration)
        entry = SessionCacheEntry(
            registration=registration,
            last_cumulative="0",
        )
        _session_cache.set(channel_id, entry)

    # Step 3: Enforce scope (cap, expiry, counterparty, monotonicity)
    try:
        enforce_scope(
            voucher=voucher,
            registration=entry.registration,
            expected_counterparty=RECIPIENT_ADDRESS,
            previous_cumulative=entry.last_cumulative,
        )
    except Exception as e:
        raise HTTPException(status_code=402, detail=f"Scope violation: {e}")

    # Step 4: Update cache with new cumulative
    _session_cache.update(channel_id, voucher.payload.cumulative_amount)

    return SellerTab(
        channel_id=channel_id,
        cumulative=voucher.payload.cumulative_amount,
        delivered_cumulative=entry.last_cumulative,
        session_public_key=voucher.session_public_key,
    )
