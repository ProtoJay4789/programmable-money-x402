"""Read-only ERC-20 balance and allowance reads on Arc — no key, no signing, no state.

The buyer SDK had no way to know whether its wallet could fund a 402. This module is the
smallest honest instrument for that question: JSON-RPC ``eth_call`` against the ERC-20
``balanceOf`` / ``allowance`` selectors, over the ``httpx`` dependency the SDK already
uses. It cannot approve, transfer or sign anything, and it deliberately has no code path
that writes.

Two refusals are deliberate, because both failure modes look like a healthy wallet:

* an RPC that fails, returns a JSON-RPC error, or returns something that is not a hex
  quantity raises :class:`WalletReadError` — it never returns ``0``. "I could not read
  your balance" and "your balance is zero" lead to opposite decisions.
* a token it has no address for raises :class:`UnknownTokenError` — the same reason.

The chain id is checked once, lazily, before the first read: a balance read from the
wrong chain is a number that looks correct and is not.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from sdk.networks import ArcNetwork, get_network

__all__ = [
    "BALANCE_OF_SELECTOR",
    "ALLOWANCE_SELECTOR",
    "WalletReadError",
    "WalletNetworkError",
    "UnknownTokenError",
    "ERC20Reader",
]

BALANCE_OF_SELECTOR = "0x70a08231"  # balanceOf(address)
ALLOWANCE_SELECTOR = "0xdd62ed3e"   # allowance(address,address)

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_UINT256_MAX = (1 << 256) - 1
_TOKEN_NAMES = ("USDC", "EURC")


class WalletReadError(Exception):
    """A balance or allowance could not be read. Never to be reported as zero."""


class WalletNetworkError(WalletReadError):
    """The RPC answered a different chain id than the configured network."""


class UnknownTokenError(WalletReadError):
    """The reader has no address for this token, so it refuses rather than guessing."""


def _is_address(value: Any) -> bool:
    return isinstance(value, str) and bool(_ADDRESS_RE.match(value))


def _padded(value: str, field_name: str) -> str:
    """The 32-byte hex word for an address argument (ABI encoding, left-padded)."""
    if not _is_address(value):
        raise ValueError(f"{field_name} must be a 0x-prefixed 40-hex address, got {value!r}")
    return value[2:].lower().rjust(64, "0")


class ERC20Reader:
    """Read USDC/EURC balances and allowances for ONE owner address on one Arc network.

    ``client`` (an ``httpx.Client``) and ``rpc_url`` are injectable so tests exercise the
    real request/response parsing with no network access.
    """

    def __init__(
        self,
        address: str,
        network: str | int | ArcNetwork = "arc-mainnet",
        *,
        rpc_url: str | None = None,
        timeout: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        if not _is_address(address):
            raise ValueError(f"address must be a 0x-prefixed 40-hex address, got {address!r}")
        self.address = address
        self.network = get_network(network)
        self.rpc_url = rpc_url or self.network.rpc_url
        if not isinstance(self.rpc_url, str) or not self.rpc_url.startswith(("https://", "http://")):
            raise ValueError(f"rpc_url must be an http(s) URL, got {self.rpc_url!r}")
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)
        self._chain_checked = False

    # -- public reads ---------------------------------------------------------

    def usdc_balance(self, owner: str | None = None) -> int:
        """USDC balance in base units (6 dp)."""
        return self.balance("USDC", owner=owner)

    def eurc_balance(self, owner: str | None = None) -> int:
        """EURC balance in base units (6 dp)."""
        return self.balance("EURC", owner=owner)

    def balance(self, token: str = "USDC", *, owner: str | None = None) -> int:
        """Raw ERC-20 ``balanceOf`` for a token name ("USDC"/"EURC") or a 0x address."""
        holder = self._owner(owner)
        address = self._token_address(token)
        data = BALANCE_OF_SELECTOR + _padded(holder, "owner")
        return self._call_uint(address, data)

    def allowance(self, spender: str, token: str = "USDC", *, owner: str | None = None) -> int:
        """Raw ERC-20 ``allowance`` for (owner, spender) in base units."""
        holder = self._owner(owner)
        if not _is_address(spender):
            raise ValueError(f"spender must be a 0x-prefixed 40-hex address, got {spender!r}")
        address = self._token_address(token)
        data = ALLOWANCE_SELECTOR + _padded(holder, "owner") + _padded(spender, "spender")
        return self._call_uint(address, data)

    def decimals(self, token: str = "USDC") -> int:
        """Base-unit decimals for a token the registry knows. Unknown address -> refuse."""
        name = self._token_name(token)
        if name is None:
            raise UnknownTokenError(
                f"no known decimals for {token!r} on {self.network.name}; "
                f"pass one of {', '.join(_TOKEN_NAMES)}"
            )
        return self.network.usdc_decimals if name == "USDC" else self.network.eurc_decimals

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "ERC20Reader":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- internals ------------------------------------------------------------

    def _owner(self, owner: str | None) -> str:
        if owner is None:
            return self.address
        if not _is_address(owner):
            raise ValueError(f"owner must be a 0x-prefixed 40-hex address, got {owner!r}")
        return owner

    def _token_name(self, token: str) -> str | None:
        if isinstance(token, str) and token.upper() in _TOKEN_NAMES:
            return token.upper()
        return None

    def _token_address(self, token: str) -> str:
        name = self._token_name(token)
        if name is not None:
            return self.network.usdc if name == "USDC" else self.network.eurc
        if _is_address(token):
            return token
        raise UnknownTokenError(
            f"no address for token {token!r} on {self.network.name}; "
            f"pass one of {', '.join(_TOKEN_NAMES)} or an explicit 0x address"
        )

    def _ensure_chain(self) -> None:
        if self._chain_checked:
            return
        raw = self._rpc("eth_chainId", [])
        if not isinstance(raw, str) or not raw.startswith("0x") or len(raw) <= 2:
            raise WalletReadError(f"eth_chainId returned {raw!r}, expected a hex quantity")
        try:
            actual = int(raw, 16)
        except ValueError:
            raise WalletReadError(f"eth_chainId returned {raw!r}, which is not hex") from None
        if actual != self.network.chain_id:
            raise WalletNetworkError(
                f"RPC answered chain id {actual}, but the reader is configured for "
                f"{self.network.name} (chain {self.network.chain_id})"
            )
        self._chain_checked = True

    def _call_uint(self, to: str, data: str) -> int:
        self._ensure_chain()
        raw = self._rpc("eth_call", [{"to": to, "data": data}, "latest"])
        if not isinstance(raw, str) or not raw.startswith("0x"):
            raise WalletReadError(f"eth_call returned {raw!r}, expected a hex string")
        digits = raw[2:]
        if not digits:
            # Some nodes answer "0x" when a call returns nothing (wrong address, or a
            # contract that is not ERC-20). That is unknown, not zero.
            raise WalletReadError("eth_call returned an empty result; cannot read the balance")
        if len(digits) > 64:
            raise WalletReadError(f"eth_call returned {len(digits)} hex digits, more than uint256")
        try:
            value = int(digits, 16)
        except ValueError:
            raise WalletReadError(f"eth_call returned {raw!r}, which is not hex") from None
        if not 0 <= value <= _UINT256_MAX:  # defensive; unreachable after the length check
            raise WalletReadError(f"eth_call returned an out-of-range uint256: {raw!r}")
        return value

    def _rpc(self, method: str, params: list[Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            response = self._client.post(self.rpc_url, json=payload)
        except httpx.HTTPError as exc:
            # Deliberately no URL and no chained exception: an RPC URL can carry a key in
            # its path, and a traceback should not carry one.
            raise WalletReadError(f"RPC transport failed for {method}: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise WalletReadError(f"RPC answered HTTP {response.status_code} for {method}")
        try:
            body = response.json()
        except ValueError:
            raise WalletReadError(f"RPC answered non-JSON for {method}") from None
        if not isinstance(body, dict):
            raise WalletReadError(f"RPC answered {type(body).__name__} for {method}, expected an object")
        error = body.get("error")
        if error:
            if isinstance(error, dict):
                raise WalletReadError(
                    f"RPC error for {method}: code {error.get('code')}: {error.get('message')}"
                )
            raise WalletReadError(f"RPC error for {method}: {error!r}")
        if "result" not in body:
            raise WalletReadError(f"RPC response for {method} carried no result")
        return body["result"]
