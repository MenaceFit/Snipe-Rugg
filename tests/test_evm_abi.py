"""Every topic/selector constant must equal keccak-256 of its signature."""
from __future__ import annotations

import pytest
from Crypto.Hash import keccak

from snipe_rugg.evm import abi


def _keccak(text: str) -> str:
    digest = keccak.new(digest_bits=256)
    digest.update(text.encode())
    return "0x" + digest.hexdigest()


@pytest.mark.parametrize(
    ("constant", "signature"),
    [
        (abi.TOPIC_TRANSFER, "Transfer(address,address,uint256)"),
        (abi.TOPIC_LIQUIDITY_V4, "ModifyLiquidity(bytes32,address,int24,int24,int256,bytes32)"),
        (abi.TOPIC_MINT_V3, "Mint(address,address,int24,int24,uint128,uint256,uint256)"),
        (abi.TOPIC_BURN_V3, "Burn(address,int24,int24,uint128,uint256,uint256)"),
        (abi.TOPIC_MINT_V2, "Mint(address,uint256,uint256)"),
        (abi.TOPIC_BURN_V2, "Burn(address,uint256,uint256,address)"),
        (abi.TOPIC_SYNC_V2, "Sync(uint112,uint112)"),
        (abi.TOPIC_SYNC_SOLIDLY, "Sync(uint256,uint256)"),
        (abi.TOPIC_SWAP_V2, "Swap(address,uint256,uint256,uint256,uint256,address)"),
        (abi.TOPIC_SWAP_SOLIDLY, "Swap(address,address,uint256,uint256,uint256,uint256)"),
        (abi.TOPIC_SWAP_V3, "Swap(address,address,int256,int256,uint160,uint128,int24)"),
        (abi.TOPIC_SWAP_PANCAKE_V3, "Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)"),
        (abi.TOPIC_SWAP_V4, "Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)"),
    ],
)
def test_event_topics_match_their_signature(constant: str, signature: str) -> None:
    assert constant == _keccak(signature)


@pytest.mark.parametrize(
    ("constant", "signature"),
    [
        (abi.SEL_TOKEN0, "token0()"),
        (abi.SEL_TOKEN1, "token1()"),
        (abi.SEL_SYMBOL, "symbol()"),
        (abi.SEL_NAME, "name()"),
        (abi.SEL_DECIMALS, "decimals()"),
        (abi.SEL_TOTAL_SUPPLY, "totalSupply()"),
        (abi.SEL_OWNER, "owner()"),
        (abi.SEL_GET_OWNER, "getOwner()"),
        (abi.SEL_BALANCE_OF, "balanceOf(address)"),
        (abi.SEL_TRANSFER, "transfer(address,uint256)"),
        (abi.SEL_AGGREGATE3, "aggregate3((address,bool,bytes)[])"),
    ],
)
def test_selectors_match_their_signature(constant: str, signature: str) -> None:
    assert constant == _keccak(signature)[:10]


def test_signed_words_use_twos_complement() -> None:
    assert abi.to_int("f" * 64) == -1
    assert abi.to_int(abi.encode_uint(5)) == 5


def test_address_topic_round_trip() -> None:
    address = "0xAbCdEf0000000000000000000000000000001234"
    topic = abi.topic_from_address(address)
    assert len(topic) == 66
    assert abi.address_from_word(topic) == address.lower()


def test_decode_string_handles_dynamic_bytes32_and_garbage() -> None:
    dynamic = "0x" + abi.encode_uint(32) + abi.encode_uint(4) + b"PEPE".hex().ljust(64, "0")
    assert abi.decode_string(dynamic) == "PEPE"
    assert abi.decode_string("0x" + b"MKR".hex().ljust(64, "0")) == "MKR"
    assert abi.decode_string("0x") is None
    assert abi.decode_string(None) is None


def test_aggregate3_round_trip_keeps_order_and_marks_failures() -> None:
    calldata = abi.encode_aggregate3([("0x" + "11" * 20, abi.SEL_SYMBOL), ("0x" + "22" * 20, abi.SEL_DECIMALS)])
    assert calldata.startswith(abi.SEL_AGGREGATE3)
    assert ("11" * 20) in calldata and ("22" * 20) in calldata

    # Hand-built return value: [(true, 32 bytes of 18), (false, empty)]
    first = abi.encode_uint(1) + abi.encode_uint(64) + abi.encode_uint(32) + abi.encode_uint(18)
    second = abi.encode_uint(0) + abi.encode_uint(64) + abi.encode_uint(0)
    offsets = abi.encode_uint(64) + abi.encode_uint(64 + len(first) // 2)
    returned = "0x" + abi.encode_uint(32) + abi.encode_uint(2) + offsets + first + second
    assert abi.decode_aggregate3(returned, 2) == ["0x" + abi.encode_uint(18), None]


def test_owner_powers_match_their_signature() -> None:
    for functions in abi.OWNER_POWERS.values():
        for signature, selector in functions:
            assert selector == _keccak(signature)[2:10], signature


@pytest.mark.parametrize(
    ("slot", "name"),
    [(abi.IMPLEMENTATION_SLOT, "eip1967.proxy.implementation"), (abi.BEACON_SLOT, "eip1967.proxy.beacon")],
)
def test_proxy_slots(slot: str, name: str) -> None:
    assert int(slot, 16) == int(_keccak(name), 16) - 1
