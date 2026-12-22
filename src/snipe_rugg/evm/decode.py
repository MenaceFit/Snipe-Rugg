"""Raw EVM logs -> typed ERC-20 transfers and DEX swaps.

Amount signs are normalised to one convention: **positive = the pool received
that token**. That is Uniswap V3's native convention; V2 reports separate in/out
amounts; Uniswap V4 reports the *opposite* sign (the swapper's side). The V4
inversion was measured on live chains (PoolManager -> user transfers always
matched positive amounts), not assumed — getting it wrong would silently turn
every V4 buy into a sell.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from snipe_rugg.evm.abi import (
    SWAP_TOPICS,
    TOPIC_SWAP_PANCAKE_V3,
    TOPIC_SWAP_SOLIDLY,
    TOPIC_SWAP_V2,
    TOPIC_SWAP_V3,
    TOPIC_SWAP_V4,
    TOPIC_TRANSFER,
    address_from_word,
    to_int,
    to_uint,
    words,
)

_Q192 = 1 << 192
_SMALLEST_PRICED = 100
"""Below this many raw units, integer rounding alone moves a price by over 1%."""


@dataclass(slots=True, frozen=True)
class Transfer:
    token: str
    sender: str
    recipient: str
    amount: int
    tx_hash: str
    block: int
    log_index: int
    timestamp: int | None


@dataclass(slots=True, frozen=True)
class Swap:
    """One swap on one pool. `pool` is the pool contract, or the 32-byte pool id
    for Uniswap V4, where `emitter` is the singleton PoolManager."""

    pool: str
    emitter: str
    amount0: int
    amount1: int
    sqrt_price_x96: int | None
    tx_hash: str
    block: int
    log_index: int
    timestamp: int | None
    liquidity: int | None = None
    """In range after the swap, for the DEXes that report it (V3 and V4 kinds)."""

    @property
    def is_v4(self) -> bool:
        return self.pool != self.emitter

    @property
    def price_1_per_0(self) -> float | None:
        """Raw units of token1 per raw unit of token0 after this swap (spot price
        when the DEX reports one, else this swap's own execution price, unless the
        amounts are too small for their ratio to mean anything)."""
        if self.sqrt_price_x96:
            return self.sqrt_price_x96 * self.sqrt_price_x96 / _Q192
        if min(abs(self.amount0), abs(self.amount1)) < _SMALLEST_PRICED:
            return None
        return abs(self.amount1) / abs(self.amount0)


def _hex_int(value: Any) -> int:
    if isinstance(value, int):
        return value
    return int(value, 16) if value else 0


def _timestamp(log: dict[str, Any]) -> int | None:
    raw = log.get("blockTimestamp")
    return _hex_int(raw) if raw else None


def parse_transfer(log: dict[str, Any]) -> Transfer | None:
    topics = log.get("topics") or []
    # Four topics means an ERC-721 transfer (indexed tokenId): same topic0, not a token amount.
    if len(topics) != 3 or topics[0] != TOPIC_TRANSFER or log.get("removed"):
        return None
    data = words(log.get("data") or "0x")
    if not data:
        return None
    return Transfer(
        token=log["address"].lower(),
        sender=address_from_word(topics[1]),
        recipient=address_from_word(topics[2]),
        amount=to_uint(data[0]),
        tx_hash=log["transactionHash"],
        block=_hex_int(log.get("blockNumber")),
        log_index=_hex_int(log.get("logIndex")),
        timestamp=_timestamp(log),
    )


def parse_swap(log: dict[str, Any]) -> Swap | None:
    topics = log.get("topics") or []
    if not topics or topics[0] not in SWAP_TOPICS or log.get("removed"):
        return None
    data = words(log.get("data") or "0x")
    emitter = log["address"].lower()
    pool = emitter
    sqrt_price: int | None = None
    liquidity: int | None = None
    topic = topics[0]

    if topic in (TOPIC_SWAP_V2, TOPIC_SWAP_SOLIDLY):
        if len(data) < 4:
            return None
        in0, in1, out0, out1 = (to_uint(word) for word in data[:4])
        amount0, amount1 = in0 - out0, in1 - out1
    elif topic in (TOPIC_SWAP_V3, TOPIC_SWAP_PANCAKE_V3):
        if len(data) < 3:
            return None
        amount0, amount1, sqrt_price = to_int(data[0]), to_int(data[1]), to_uint(data[2])
        liquidity = to_uint(data[3]) if len(data) > 3 else None
    elif topic == TOPIC_SWAP_V4:
        if len(data) < 3 or len(topics) < 2:
            return None
        pool = topics[1].lower()
        amount0, amount1, sqrt_price = -to_int(data[0]), -to_int(data[1]), to_uint(data[2])
        liquidity = to_uint(data[3]) if len(data) > 3 else None
    else:  # pragma: no cover - SWAP_TOPICS and the branches above are kept in step
        return None

    if amount0 == 0 and amount1 == 0:
        return None
    return Swap(
        pool=pool,
        emitter=emitter,
        amount0=amount0,
        amount1=amount1,
        sqrt_price_x96=sqrt_price or None,
        tx_hash=log["transactionHash"],
        block=_hex_int(log.get("blockNumber")),
        log_index=_hex_int(log.get("logIndex")),
        timestamp=_timestamp(log),
        liquidity=liquidity,
    )


def parse_transfers(logs: list[dict[str, Any]]) -> list[Transfer]:
    return [t for t in (parse_transfer(log) for log in logs) if t is not None]


def parse_swaps(logs: list[dict[str, Any]]) -> list[Swap]:
    return [s for s in (parse_swap(log) for log in logs) if s is not None]
