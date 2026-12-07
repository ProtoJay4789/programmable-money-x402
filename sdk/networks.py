"""Arc network registry — one place that knows what a chain is and where its tokens live.

The buyer SDK used to carry ``"arc-testnet"`` as a string literal and nothing else: no
chain registry, no mainnet entry, no token addresses. This module is the single source of
truth for the networks it defines, and a caller-supplied ``ArcNetwork`` is reconciled
against it, so a balance read and a payment proof cannot be built from two different
definitions of the same chain.

Reference values are Circle's published ones (docs.arc.io: *Connect to Arc* and
*Contract addresses*, fetched 2026-12-07) and were checked against the live RPCs
(``eth_chainId`` and ``eth_call decimals()``). The host ``rpc.testnet.arc.network`` that
older code in this repository defaults to did **not** resolve from our host when that was
measured, while the documented ``rpc.testnet.arc.io`` answered — so that is the address
recorded here.

The unit trap is recorded because it costs money if forgotten: on Arc the **native USDC
gas token uses 18 decimals**, while the **USDC ERC-20 interface uses 6**. Every amount in
this SDK is in ERC-20 base units (6 dp).
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

__all__ = [
    "USDC_DECIMALS",
    "EURC_DECIMALS",
    "UnknownNetworkError",
    "ArcNetwork",
    "ARC_TESTNET",
    "ARC_MAINNET",
    "NETWORKS",
    "NETWORKS_BY_CHAIN_ID",
    "get_network",
]

USDC_DECIMALS = 6
EURC_DECIMALS = 6

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _host_of(url: str) -> str:
    """scheme://host[:port] only — never the path or query, which can carry a key."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    except ValueError:
        return "<unparseable>"


class UnknownNetworkError(ValueError):
    """The requested network is not in the registry.

    A refusal, never a silent fallback to testnet: reading a balance on the wrong
    chain produces a number that looks right and is not.
    """


@dataclass(frozen=True)
class ArcNetwork:
    """One Arc network: chain identity, RPC, and the ERC-20 addresses we may read."""

    name: str
    chain_id: int
    rpc_url: str
    usdc: str
    eurc: str
    explorer: str | None = None
    usdc_decimals: int = USDC_DECIMALS
    eurc_decimals: int = EURC_DECIMALS
    mainnet: bool = False
    label: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("network name must be a non-empty string")
        if isinstance(self.chain_id, bool) or not isinstance(self.chain_id, int) or self.chain_id < 1:
            raise ValueError(f"chain_id must be a positive int, got {self.chain_id!r}")
        if not isinstance(self.rpc_url, str) or not self.rpc_url.startswith(("https://", "http://")):
            raise ValueError(f"rpc_url must be an http(s) URL, got {self.rpc_url!r}")
        for field_name in ("usdc", "eurc"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not _ADDRESS_RE.match(value):
                raise ValueError(f"{field_name} must be a 0x-prefixed 40-hex address, got {value!r}")
        for field_name in ("usdc_decimals", "eurc_decimals"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 36):
                raise ValueError(f"{field_name} must be an int in 0..36, got {value!r}")
        if self.explorer is not None and not str(self.explorer).startswith(("https://", "http://")):
            raise ValueError(f"explorer must be an http(s) URL or None, got {self.explorer!r}")

    def __repr__(self) -> str:  # host only: an RPC URL can carry a key in its path or query
        return f"ArcNetwork(name={self.name!r}, chain_id={self.chain_id!r}, rpc_host={_host_of(self.rpc_url)!r})"


ARC_TESTNET = ArcNetwork(
    name="arc-testnet",
    chain_id=5042002,
    rpc_url="https://rpc.testnet.arc.io",
    # Circle's docs list the testnet USDC as the same address as mainnet; EURC differs.
    usdc="0x3600000000000000000000000000000000000000",
    eurc="0x89B50855Aa3bE2F677cD6303Cec089B5F319D72a",
    # No explorer URL is recorded for testnet here: it was not verified when the mainnet
    # values were. An unverified URL is worse than an absent one.
    explorer=None,
    mainnet=False,
    label="Arc Testnet",
)

ARC_MAINNET = ArcNetwork(
    name="arc-mainnet",
    chain_id=5042,
    rpc_url="https://rpc.mainnet.arc.io",
    usdc="0x3600000000000000000000000000000000000000",
    eurc="0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1",
    explorer="https://explorer.arc.io",
    mainnet=True,
    label="Arc Mainnet",
)

#: Read-only: a caller must not be able to substitute an entry and then have
#: reconciliation "validate" the substitute against itself.
NETWORKS: Mapping[str, ArcNetwork] = MappingProxyType(
    {network.name: network for network in (ARC_TESTNET, ARC_MAINNET)}
)
NETWORKS_BY_CHAIN_ID: Mapping[int, ArcNetwork] = MappingProxyType(
    {network.chain_id: network for network in NETWORKS.values()}
)


def get_network(network: Any) -> ArcNetwork:
    """Resolve a network by registry name, chain id, or pass an ``ArcNetwork`` through.

    An ``ArcNetwork`` supplied by a caller is reconciled against the registry first: if
    its name or chain id names a registry entry, every field that decides WHICH CHAIN is
    read and IN WHAT UNITS (chain id, RPC URL, token addresses, decimals) must agree with
    that entry, and the REGISTRY instance is returned — a caller cannot quietly redefine
    arc-mainnet's token addresses or decimals and then have a proof and a balance read
    disagree. Purely descriptive fields (explorer, label, mainnet flag) may differ and are
    not used for any decision. A network the registry does not know is REFUSED: the SDK
    supports exactly the networks whose values were verified, and "some chain a caller
    described" is not one of them.

    Raises :class:`UnknownNetworkError` for anything else — never guesses. A string of
    digits is treated as a chain id.
    """
    if isinstance(network, ArcNetwork):
        return _reconcile(network)
    if network is None:
        raise UnknownNetworkError("no network given; expected a registry name or chain id")
    if isinstance(network, bool):
        raise UnknownNetworkError(f"unknown Arc network {network!r}")
    if isinstance(network, int):
        found = NETWORKS_BY_CHAIN_ID.get(network)
        if found is None:
            raise UnknownNetworkError(
                f"unknown Arc network chain id {network}; known: "
                + ", ".join(f"{net.name} ({cid})" for cid, net in sorted(NETWORKS_BY_CHAIN_ID.items()))
            )
        return found
    if isinstance(network, str):
        key = network.strip()
        if key.isdigit():
            return get_network(int(key))
        found = NETWORKS.get(key.lower())
        if found is not None:
            return found
        raise UnknownNetworkError(
            f"unknown Arc network {network!r}; known: " + ", ".join(sorted(NETWORKS))
        )
    raise UnknownNetworkError(f"unknown Arc network {network!r}")


_RECONCILED_FIELDS = ("chain_id", "usdc", "eurc", "usdc_decimals", "eurc_decimals", "rpc_url")


def _reconcile(candidate: ArcNetwork) -> ArcNetwork:
    known = NETWORKS.get(candidate.name.lower()) or NETWORKS_BY_CHAIN_ID.get(candidate.chain_id)
    if known is None:
        raise UnknownNetworkError(
            f"network {candidate.name!r} (chain {candidate.chain_id}) is not in the registry; "
            f"supported: " + ", ".join(sorted(NETWORKS))
        )
    conflicts = [field for field in _RECONCILED_FIELDS if getattr(candidate, field) != getattr(known, field)]
    if conflicts:
        raise UnknownNetworkError(
            f"network {candidate.name!r} contradicts the registry entry {known.name!r} in: "
            + ", ".join(conflicts)
        )
    return known
