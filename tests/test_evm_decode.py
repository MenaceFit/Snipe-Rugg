from __future__ import annotations

from snipe_rugg.evm.abi import (
    TOPIC_SWAP_SOLIDLY,
    TOPIC_SWAP_V2,
    TOPIC_SWAP_V3,
    TOPIC_SWAP_V4,
    TOPIC_TRANSFER,
    encode_uint,
    topic_from_address,
)
from snipe_rugg.evm.decode import parse_swap, parse_transfer
from tests.evm_node import FakeNode, addr, signed_word, tx_hash

Q96 = 1 << 96


def _log(topics: list[str], data: str) -> dict:
    return FakeNode().add_log(address=addr(0xA), topics=topics, data=data, block=5, tx=tx_hash(1))


def test_transfer() -> None:
    log = _log([TOPIC_TRANSFER, topic_from_address(addr(1)), topic_from_address(addr(2))], "0x" + encode_uint(500))
    transfer = parse_transfer(log)
    assert transfer is not None
    assert (transfer.sender, transfer.recipient, transfer.amount, transfer.block) == (addr(1), addr(2), 500, 5)
    assert transfer.timestamp is not None


def test_nft_transfer_is_not_a_token_amount() -> None:
    topics = [TOPIC_TRANSFER, topic_from_address(addr(1)), topic_from_address(addr(2)), "0x" + encode_uint(7)]
    assert parse_transfer(_log(topics, "0x")) is None


def test_removed_logs_are_ignored() -> None:
    log = _log([TOPIC_TRANSFER, topic_from_address(addr(1)), topic_from_address(addr(2))], "0x" + encode_uint(500))
    assert parse_transfer({**log, "removed": True}) is None


def test_v2_and_solidly_swaps_are_signed_from_the_pool_side() -> None:
    data = "0x" + encode_uint(1000) + encode_uint(0) + encode_uint(0) + encode_uint(250)
    for topic in (TOPIC_SWAP_V2, TOPIC_SWAP_SOLIDLY):
        swap = parse_swap(_log([topic, topic_from_address(addr(1)), topic_from_address(addr(2))], data))
        assert swap is not None
        assert (swap.amount0, swap.amount1) == (1000, -250)
        assert swap.price_1_per_0 == 0.25


def test_v3_and_v4_swaps_agree_despite_opposite_conventions() -> None:
    """The same trade (user sells 1000 token0 for 250 token1): V3 reports the
    pool's side, V4 the swapper's. Both must decode to the same signs."""
    v3 = parse_swap(_log([TOPIC_SWAP_V3, encode_uint(0), encode_uint(0)], "0x" + signed_word(1000) + signed_word(-250) + encode_uint(Q96) + encode_uint(1) + encode_uint(0)))
    pool_id = "0x" + "ab" * 32
    v4 = parse_swap(_log([TOPIC_SWAP_V4, pool_id, encode_uint(0)], "0x" + signed_word(-1000) + signed_word(250) + encode_uint(Q96) + encode_uint(1) + encode_uint(0) + encode_uint(0)))
    assert v3 is not None and v4 is not None
    assert (v3.amount0, v3.amount1) == (v4.amount0, v4.amount1) == (1000, -250)
    assert v3.price_1_per_0 == v4.price_1_per_0 == 1.0
    assert v4.pool == pool_id and v4.is_v4
    assert v3.pool == addr(0xA) and not v3.is_v4


def test_malformed_swaps_are_skipped() -> None:
    assert parse_swap(_log([TOPIC_SWAP_V3, encode_uint(0), encode_uint(0)], "0x")) is None
    assert parse_swap(_log([TOPIC_TRANSFER], "0x")) is None
    assert parse_swap(_log([], "0x")) is None
