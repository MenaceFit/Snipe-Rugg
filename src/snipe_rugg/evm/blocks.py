"""Translating between wall-clock time and block numbers.

Block times differ wildly between chains (0.1 s to 12 s) and drift within one,
so a block is found by interpolation between blocks already seen, not by
assuming a constant block time.
"""
from __future__ import annotations

import bisect

from snipe_rugg.evm.rpc import BlockHeader, EvmRpc, EvmRpcError

_MAX_STEPS = 24


class BlockClock:
    def __init__(self, rpc: EvmRpc) -> None:
        self._rpc = rpc
        self._numbers: list[int] = []
        self._times: dict[int, int] = {}

    def _remember(self, header: BlockHeader) -> None:
        if header.number not in self._times:
            bisect.insort(self._numbers, header.number)
        self._times[header.number] = header.timestamp

    async def head(self) -> BlockHeader:
        header = await self._rpc.get_block_header("latest")
        if header is None:
            raise EvmRpcError("the node returned no latest block")
        self._remember(header)
        return header

    async def header(self, number: int) -> BlockHeader:
        if number in self._times:
            return BlockHeader(number, self._times[number])
        header = await self._rpc.get_block_header(number)
        if header is None:
            raise EvmRpcError(f"the node has no block {number} (pruned history?)")
        self._remember(header)
        return header

    async def seconds_per_block(self, *, sample: int = 1000) -> float:
        head = await self.head()
        earlier = await self.header(max(1, head.number - sample))
        blocks = max(1, head.number - earlier.number)
        return max(0.01, (head.timestamp - earlier.timestamp) / blocks)

    async def block_at(self, timestamp: int, *, tolerance: int = 2) -> int:
        """The last block at or before `timestamp`, give or take `tolerance` seconds.
        Clamped to the chain's first block and current head."""
        head = await self.head()
        if timestamp >= head.timestamp:
            return head.number
        high = head
        low = self._closest_before(timestamp)
        if low is None:
            low = await self._reach_before(timestamp, high)
            if low.timestamp > timestamp:
                return low.number  # older than the chain itself

        for step in range(_MAX_STEPS):
            if high.number - low.number <= 1 or timestamp - low.timestamp <= tolerance:
                break
            elapsed = max(1, high.timestamp - low.timestamp)
            if step % 3 == 2:  # interpolation stalls when block times jump; bisect now and then
                guess = (low.number + high.number) // 2
            else:
                guess = low.number + int((timestamp - low.timestamp) / elapsed * (high.number - low.number))
            guess = min(max(guess, low.number + 1), high.number - 1)
            middle = await self.header(guess)
            if middle.timestamp <= timestamp:
                low = middle
            else:
                high = middle
        return low.number

    def _closest_before(self, timestamp: int) -> BlockHeader | None:
        for number in reversed(self._numbers):
            if self._times[number] <= timestamp:
                return BlockHeader(number, self._times[number])
        return None

    async def _reach_before(self, timestamp: int, head: BlockHeader) -> BlockHeader:
        """Step back from the head, doubling the stride, until a block old enough."""
        spacing = await self.seconds_per_block()
        stride = max(1000, int((head.timestamp - timestamp) / spacing * 1.1))
        number = head.number
        while True:
            number = max(1, number - stride)
            header = await self.header(number)
            if header.timestamp <= timestamp or number == 1:
                return header
            stride *= 2
