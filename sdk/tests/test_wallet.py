"""Tests for the read-only ERC-20 reader.

The reader's whole job is to make "I could not read it" impossible to mistake for zero,
so every failure mode here asserts a raise rather than a value — and the happy path
asserts the exact JSON-RPC request shape (selector, ABI padding, token address), which is
the part a fake could otherwise paper over.
"""

from __future__ import annotations

import json

import httpx
import pytest

from sdk.networks import ARC_MAINNET, ARC_TESTNET
from sdk.wallet import (
    ALLOWANCE_SELECTOR,
    BALANCE_OF_SELECTOR,
    ERC20Reader,
    UnknownTokenError,
    WalletNetworkError,
    WalletReadError,
)

OWNER = "0xB6c0C5859Df4fA84bD17727e468e297006a05a3c"
SPENDER = "0x2528f3190603b85a155d48c31946703d71f921ed"


def _uint(value: int) -> str:
    return "0x" + format(value, "064x")


class FakeRpc:
    """A JSON-RPC endpoint that records every call and can be told how to fail."""

    def __init__(self, *, chain_id: int = 5042, balances: dict[str, int] | None = None,
                 allowance: int = 0):
        self.chain_id = chain_id
        self.balances = {address.lower(): value for address, value in (balances or {}).items()}
        self.allowance_value = allowance
        self.calls: list[dict] = []
        self.fail: str | None = None
        self.result_override: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail == "transport":
            raise httpx.ConnectError("connection refused")
        payload = json.loads(request.content or b"{}")
        self.calls.append(payload)
        if self.fail == "http500":
            return httpx.Response(500, json={"error": "boom"})
        if self.fail == "nonjson":
            return httpx.Response(200, text="<html>not json</html>")
        method = payload.get("method")
        if method == "eth_chainId":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": hex(self.chain_id)})
        if method == "eth_call":
            if self.fail == "rpc_error":
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": payload.get("id"), "error": {"code": -32000, "message": "execution reverted"}}
                )
            if self.fail == "empty":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": "0x"})
            if self.fail == "nonhex":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": "not-hex"})
            params = payload["params"][0]
            target = params["to"].lower()
            data = params["data"]
            if self.result_override is not None:
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": self.result_override}
                )
            if data.startswith(BALANCE_OF_SELECTOR):
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": payload.get("id"), "result": _uint(self.balances.get(target, 0))},
                )
            if data.startswith(ALLOWANCE_SELECTOR):
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": _uint(self.allowance_value)}
                )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": "0x0"})


def reader(rpc: FakeRpc, network=ARC_MAINNET, owner: str = OWNER) -> ERC20Reader:
    return ERC20Reader(
        owner,
        network,
        client=httpx.Client(transport=httpx.MockTransport(rpc)),
    )


# --- the request the reader actually sends -----------------------------------


def test_usdc_balance_sends_balanceof_to_the_usdc_contract_with_abi_padding():
    rpc = FakeRpc(balances={ARC_MAINNET.usdc: 1_000_000})
    assert reader(rpc).usdc_balance() == 1_000_000

    balance_call = [call for call in rpc.calls if call["method"] == "eth_call"][0]
    params = balance_call["params"][0]
    assert params["to"] == ARC_MAINNET.usdc
    assert params["data"] == BALANCE_OF_SELECTOR + OWNER[2:].lower().rjust(64, "0")
    assert balance_call["params"][1] == "latest"


def test_eurc_balance_reads_the_eurc_contract():
    rpc = FakeRpc(balances={ARC_MAINNET.eurc: 42})
    assert reader(rpc).eurc_balance() == 42
    balance_call = [call for call in rpc.calls if call["method"] == "eth_call"][0]
    assert balance_call["params"][0]["to"] == ARC_MAINNET.eurc


def test_allowance_encodes_owner_and_spender():
    rpc = FakeRpc(allowance=7)
    assert reader(rpc).allowance(SPENDER) == 7
    call = [call for call in rpc.calls if call["method"] == "eth_call"][0]
    expected = ALLOWANCE_SELECTOR + OWNER[2:].lower().rjust(64, "0") + SPENDER[2:].lower().rjust(64, "0")
    assert call["params"][0]["data"] == expected
    assert call["params"][0]["to"] == ARC_MAINNET.usdc


def test_owner_override_is_encoded_instead_of_the_reader_address():
    rpc = FakeRpc(balances={ARC_MAINNET.usdc: 5})
    other = "0x1111111111111111111111111111111111111111"
    assert reader(rpc).balance("USDC", owner=other) == 5
    call = [call for call in rpc.calls if call["method"] == "eth_call"][0]
    assert call["params"][0]["data"].endswith(other[2:].lower().rjust(64, "0"))


def test_a_large_uint256_balance_is_parsed_exactly():
    huge = 2**255 + 12345
    rpc = FakeRpc(balances={ARC_MAINNET.usdc: huge})
    assert reader(rpc).usdc_balance() == huge


# --- chain identity ----------------------------------------------------------


def test_chain_id_is_checked_once_and_cached_across_reads():
    rpc = FakeRpc(balances={ARC_MAINNET.usdc: 1})
    erc20 = reader(rpc)
    erc20.usdc_balance()
    erc20.usdc_balance()
    assert [call["method"] for call in rpc.calls].count("eth_chainId") == 1


def test_a_wrong_chain_id_refuses_before_reading_a_balance():
    rpc = FakeRpc(chain_id=5042002, balances={ARC_MAINNET.usdc: 1})
    with pytest.raises(WalletNetworkError) as raised:
        reader(rpc).usdc_balance()
    message = str(raised.value)
    assert "5042002" in message and "5042" in message
    assert [call["method"] for call in rpc.calls] == ["eth_chainId"]


def test_testnet_reader_accepts_the_testnet_chain():
    rpc = FakeRpc(chain_id=5042002, balances={ARC_TESTNET.eurc: 9})
    assert reader(rpc, network=ARC_TESTNET).eurc_balance() == 9


# --- failure modes: every one raises, none returns a value -------------------


@pytest.mark.parametrize("fail", ["http500", "nonjson", "rpc_error", "empty", "nonhex", "transport"])
def test_every_broken_read_raises_instead_of_returning_zero(fail):
    rpc = FakeRpc(balances={ARC_MAINNET.usdc: 1_000_000})
    rpc.fail = fail
    with pytest.raises(WalletReadError):
        reader(rpc).usdc_balance()


def test_a_transport_failure_message_does_not_carry_the_rpc_url():
    rpc = FakeRpc()
    rpc.fail = "transport"
    with pytest.raises(WalletReadError) as raised:
        reader(rpc).usdc_balance()
    assert ARC_MAINNET.rpc_url not in str(raised.value)


def test_an_rpc_error_keeps_the_code_and_message():
    rpc = FakeRpc()
    rpc.fail = "rpc_error"
    with pytest.raises(WalletReadError) as raised:
        reader(rpc).usdc_balance()
    assert "-32000" in str(raised.value)
    assert "execution reverted" in str(raised.value)


def test_an_empty_result_is_unknown_not_zero():
    rpc = FakeRpc()
    rpc.fail = "empty"
    with pytest.raises(WalletReadError) as raised:
        reader(rpc).usdc_balance()
    assert "empty" in str(raised.value)


@pytest.mark.parametrize(
    "result",
    ["0x1_0", "0x+1", "0x 1", "0X10", " 0x10", "0x", "0xzz", ""],
)
def test_a_non_hex_quantity_is_refused_even_when_int_would_accept_it(result):
    rpc = FakeRpc()
    rpc.result_override = result
    with pytest.raises(WalletReadError):
        reader(rpc).usdc_balance()


# --- token and address refusals ----------------------------------------------


@pytest.mark.parametrize("token", ["DAI", "USDCX", "", 7, None])
def test_an_unknown_token_is_refused_without_touching_the_network(token):
    rpc = FakeRpc()
    with pytest.raises(UnknownTokenError):
        reader(rpc).balance(token)
    assert rpc.calls == []


def test_an_explicit_token_address_is_accepted():
    address = "0x1111111111111111111111111111111111111111"
    rpc = FakeRpc(balances={address: 3})
    assert reader(rpc).balance(address) == 3


def test_decimals_is_known_for_named_tokens_and_refused_for_an_address():
    erc20 = reader(FakeRpc())
    assert erc20.decimals("USDC") == 6
    assert erc20.decimals("eurc") == 6
    with pytest.raises(UnknownTokenError):
        erc20.decimals("0x1111111111111111111111111111111111111111")


@pytest.mark.parametrize("bad", ["0x123", "not-an-address", "", None, 5])
def test_a_malformed_owner_is_refused_at_construction(bad):
    with pytest.raises(ValueError):
        ERC20Reader(bad, ARC_MAINNET)


def test_a_malformed_spender_is_refused_before_any_call():
    rpc = FakeRpc()
    with pytest.raises(ValueError):
        reader(rpc).allowance("nope")
    assert rpc.calls == []
