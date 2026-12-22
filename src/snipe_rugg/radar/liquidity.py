"""Has the money left the pool?

The last price of a token says nothing once its liquidity was withdrawn: nobody
can sell at any price. That leaves no trade behind, only liquidity events. A
token that is traded elsewhere since then (launchpads move the liquidity to
another pool when a token graduates) lives on.
"""
from __future__ import annotations

import math
from typing import Any

from snipe_rugg.evm.abi import (
    TOPIC_BURN_V2,
    TOPIC_BURN_V3,
    TOPIC_LIQUIDITY_V4,
    TOPIC_MINT_V2,
    TOPIC_MINT_V3,
    TOPIC_SYNC_SOLIDLY,
    TOPIC_SYNC_V2,
    to_int,
    to_uint,
    words,
)
from snipe_rugg.evm.decode import Swap, parse_swaps, parse_transfers
from snipe_rugg.evm.rpc import EvmRpc
from snipe_rugg.radar.early import transfers_of
from snipe_rugg.radar.pools import Pool

_NOTHING_LEFT = 0.1
"""Share of the liquidity of the last trade."""
_TRANSACTIONS_READ = 25


async def when_withdrawn(rpc: EvmRpc, token: str, pool: Pool, last: Swap, until: int) -> int | None:
    """The block in which the liquidity left after `last`, the pool's last trade
    before `until`. None: it is still there, or the token is traded elsewhere."""
    if last.sqrt_price_x96 is None:
        topics: list[Any] = [[TOPIC_MINT_V2, TOPIC_BURN_V2, TOPIC_SYNC_V2, TOPIC_SYNC_SOLIDLY]]
    elif pool.is_v4:
        topics = [TOPIC_LIQUIDITY_V4, pool.id]
    else:
        topics = [[TOPIC_MINT_V3, TOPIC_BURN_V3]]
    logs = await rpc.get_logs(from_block=last.block, to_block=until, address=pool.emitter, topics=topics)
    # Liquidity brought in for one trade and taken back in the same transaction cancels out.
    since = [log for log in logs if _place(log) > (last.block, last.log_index) or log["transactionHash"] == last.tx_hash]
    since.sort(key=_place)
    gone = _when_shared_left(since) if last.sqrt_price_x96 is None else _when_ranges_left(since, last)
    if gone is None or await _traded_elsewhere(rpc, token, pool, gone, until):
        return None
    return gone


def _place(log: dict[str, Any]) -> tuple[int, int]:
    return int(log["blockNumber"], 16), int(log["logIndex"], 16)


def _when_shared_left(logs: list[dict[str, Any]]) -> int | None:
    """V2: each event follows a Sync with what the pool holds once it is done."""
    left, holds, gone = 1.0, 0, None
    for log in logs:
        data, topic = [to_uint(word) for word in words(log["data"])], log["topics"][0]
        if topic in (TOPIC_SYNC_V2, TOPIC_SYNC_SOLIDLY):
            holds = data[0]
            continue
        before = holds + data[0] if topic == TOPIC_BURN_V2 else holds - data[0]
        if before > 0:
            left *= holds / before
        gone = _still_gone(gone, left, log)
    return gone


def _when_ranges_left(logs: list[dict[str, Any]], last: Swap) -> int | None:
    """V3 and V4: liquidity covers a range of prices, and only counts around the current one."""
    if not last.liquidity or not last.sqrt_price_x96:
        return None
    tick = 2 * math.log(last.sqrt_price_x96 / 2**96, 1.0001)
    left, gone = float(last.liquidity), None
    for log in logs:
        topics, data = log["topics"], words(log["data"])
        if topics[0] == TOPIC_LIQUIDITY_V4:
            low, high, change = (to_int(word) for word in data[:3])
        else:
            low, high = to_int(topics[2]), to_int(topics[3])
            change = -to_uint(data[0]) if topics[0] == TOPIC_BURN_V3 else to_uint(data[1])
        if low <= tick <= high:
            left += change
        gone = _still_gone(gone, left / last.liquidity, log)
    return gone


def _still_gone(gone: int | None, left: float, log: dict[str, Any]) -> int | None:
    if left > _NOTHING_LEFT:
        return None
    return gone if gone is not None else _place(log)[0]


async def _traded_elsewhere(rpc: EvmRpc, token: str, pool: Pool, since: int, until: int) -> bool:
    transfers = await transfers_of(rpc, token, since, until)
    latest = list(dict.fromkeys(t.tx_hash for t in reversed(transfers)))[:_TRANSACTIONS_READ]
    for receipt in (await rpc.get_receipts(latest)).values():
        logs = receipt.get("logs") or []
        moved = {t.amount for t in parse_transfers(logs) if t.token == token}
        if any(s.pool != pool.id and moved & {abs(s.amount0), abs(s.amount1)} for s in parse_swaps(logs)):
            return True
    return False
