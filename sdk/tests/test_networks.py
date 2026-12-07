"""Tests for the Arc network registry.

The registry is the one place that decides which chain id, RPC and token address a read
or a proof refers to, so the tests pin the published values and the refusal direction
(unknown -> raise, never a silent fallback to testnet).
"""

from __future__ import annotations

import pytest

from sdk import networks
from sdk.networks import (
    ARC_MAINNET,
    ARC_TESTNET,
    ArcNetwork,
    UnknownNetworkError,
    get_network,
)


def test_mainnet_values_match_the_published_ones():
    assert ARC_MAINNET.chain_id == 5042
    assert ARC_MAINNET.rpc_url == "https://rpc.mainnet.arc.io"
    assert ARC_MAINNET.usdc == "0x3600000000000000000000000000000000000000"
    assert ARC_MAINNET.eurc == "0xbEf5f6d51CB62b58e6A8f77868681825C6fe21c1"
    assert ARC_MAINNET.explorer == "https://explorer.arc.io"
    assert ARC_MAINNET.usdc_decimals == 6
    assert ARC_MAINNET.eurc_decimals == 6
    assert ARC_MAINNET.mainnet is True


def test_testnet_values_match_the_published_ones():
    assert ARC_TESTNET.chain_id == 5042002
    assert ARC_TESTNET.rpc_url == "https://rpc.testnet.arc.io"
    assert ARC_TESTNET.usdc == "0x3600000000000000000000000000000000000000"
    assert ARC_TESTNET.eurc == "0x89B50855Aa3bE2F677cD6303Cec089B5F319D72a"
    assert ARC_TESTNET.mainnet is False


def test_the_rpc_host_that_did_not_resolve_is_not_the_registry_default():
    hosts = {network.rpc_url for network in networks.NETWORKS.values()}
    assert "https://rpc.testnet.arc.network" not in hosts


@pytest.mark.parametrize(
    "key",
    ["arc-mainnet", "ARC-MAINNET", "  arc-mainnet  ", 5042, "5042"],
)
def test_get_network_resolves_by_name_and_chain_id(key):
    assert get_network(key) is ARC_MAINNET


def test_get_network_passes_an_arcnetwork_through():
    assert get_network(ARC_TESTNET) is ARC_TESTNET


def test_a_caller_supplied_network_cannot_redefine_a_registry_entry():
    tampered = ArcNetwork(
        name="arc-mainnet",
        chain_id=5042,
        rpc_url=ARC_MAINNET.rpc_url,
        usdc=ARC_MAINNET.usdc,
        eurc="0x" + "22" * 20,          # wrong EURC
        explorer=ARC_MAINNET.explorer,
    )
    with pytest.raises(UnknownNetworkError) as raised:
        get_network(tampered)
    assert "eurc" in str(raised.value)


def test_a_caller_supplied_network_that_matches_the_registry_resolves_to_the_registry_instance():
    copy_of_mainnet = ArcNetwork(
        name="arc-mainnet",
        chain_id=5042,
        rpc_url=ARC_MAINNET.rpc_url,
        usdc=ARC_MAINNET.usdc,
        eurc=ARC_MAINNET.eurc,
        explorer=ARC_MAINNET.explorer,
    )
    assert get_network(copy_of_mainnet) is ARC_MAINNET


def test_a_network_the_registry_does_not_know_is_refused():
    custom = ArcNetwork(
        name="arc-devnet",
        chain_id=777,
        rpc_url="https://rpc.devnet.example",
        usdc="0x" + "33" * 20,
        eurc="0x" + "44" * 20,
    )
    with pytest.raises(UnknownNetworkError) as raised:
        get_network(custom)
    assert "supported" in str(raised.value)


@pytest.mark.parametrize("key", ["arc-devnet", 1, "1", "", None, True, object()])
def test_unknown_networks_raise_and_never_fall_back(key):
    with pytest.raises(UnknownNetworkError):
        get_network(key)


def test_unknown_network_message_names_the_known_ones():
    with pytest.raises(UnknownNetworkError) as raised:
        get_network("arc-devnet")
    assert "arc-testnet" in str(raised.value)
    assert "arc-mainnet" in str(raised.value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "", "chain_id": 1, "rpc_url": "https://x", "usdc": "0x" + "11" * 20, "eurc": "0x" + "22" * 20},
        {"name": "n", "chain_id": 0, "rpc_url": "https://x", "usdc": "0x" + "11" * 20, "eurc": "0x" + "22" * 20},
        {"name": "n", "chain_id": True, "rpc_url": "https://x", "usdc": "0x" + "11" * 20, "eurc": "0x" + "22" * 20},
        {"name": "n", "chain_id": 1, "rpc_url": "ftp://x", "usdc": "0x" + "11" * 20, "eurc": "0x" + "22" * 20},
        {"name": "n", "chain_id": 1, "rpc_url": "https://x", "usdc": "0x11", "eurc": "0x" + "22" * 20},
        {"name": "n", "chain_id": 1, "rpc_url": "https://x", "usdc": "0x" + "11" * 20, "eurc": "nope"},
    ],
)
def test_a_malformed_network_is_refused_at_construction(kwargs):
    with pytest.raises(ValueError):
        ArcNetwork(**kwargs)


def test_registry_agrees_with_the_peach_adapter_constants():
    """Two modules hold Arc mainnet values; they must not drift apart."""
    from sdk.peach_funding_quote import ARC_EURC, ARC_MAINNET_CHAIN_ID, ARC_USDC

    assert ARC_MAINNET.chain_id == ARC_MAINNET_CHAIN_ID
    assert ARC_MAINNET.usdc == ARC_USDC
    assert ARC_MAINNET.eurc == ARC_EURC


def test_chain_id_registry_covers_every_named_network():
    assert set(networks.NETWORKS_BY_CHAIN_ID) == {network.chain_id for network in networks.NETWORKS.values()}


def test_the_registries_are_read_only():
    with pytest.raises(TypeError):
        networks.NETWORKS["arc-mainnet"] = ARC_TESTNET  # type: ignore[index]
    with pytest.raises(TypeError):
        networks.NETWORKS_BY_CHAIN_ID[5042] = ARC_TESTNET  # type: ignore[index]
    assert get_network("arc-mainnet") is ARC_MAINNET


def test_repr_never_prints_an_rpc_key_or_path():
    keyed = ArcNetwork(
        name="arc-private",
        chain_id=5042,
        rpc_url="https://user:s3cret@rpc.example/KEY123?apikey=abc",
        usdc="0x" + "11" * 20,
        eurc="0x" + "22" * 20,
    )
    text = repr(keyed)
    assert "s3cret" not in text
    assert "KEY123" not in text
    assert "abc" not in text
    assert "rpc.example" in text
