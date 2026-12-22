"""A chain's recent trading, seen through evenly spaced samples.

Reading every swap of several days would mean hundreds of thousands of logs.
A runner trades for hours, so about a minute of swaps every hour is enough to
see its price climb, and costs around a hundred calls on any chain, with no
API key and no indexer. The details of each runner are read in full afterwards
(see runners.py).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from snipe_rugg.evm.abi import SWAP_TOPICS
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.decode import Swap, parse_swaps
from snipe_rugg.evm.rpc import BlockHeader, EvmRpc, EvmRpcError

logger = logging.getLogger(__name__)

DAY = 86_400
_PROBES = (0.1, 0.4, 0.7, 0.95)


@dataclass(slots=True)
class Window:
    from_block: int
    to_block: int
    timestamp: int
    swaps: list[Swap]


@dataclass(slots=True)
class Tape:
    windows: list[Window]
    """Ascending; only the ones a node answered."""
    start: BlockHeader
    end: BlockHeader
    seconds_per_block: float
    missed: int = 0
    """Samples no node could serve, typically older than what it keeps."""

    @property
    def swap_count(self) -> int:
        return sum(len(window.swaps) for window in self.windows)

    @property
    def swaps_per_hour(self) -> float:
        sampled = sum(w.to_block - w.from_block + 1 for w in self.windows) * self.seconds_per_block
        return self.swap_count / sampled * 3600 if sampled else 0.0

    def time_of(self, block: int) -> int:
        """Interpolated: exact enough to date a trade, without a call per block."""
        blocks = max(1, self.end.number - self.start.number)
        elapsed = self.end.timestamp - self.start.timestamp
        return self.start.timestamp + round((block - self.start.number) / blocks * elapsed)


@dataclass(slots=True)
class _Recorder:
    rpc: EvmRpc
    gate: asyncio.Semaphore
    failures: list[str] = field(default_factory=list)

    async def swaps(self, from_block: int, to_block: int) -> list[Swap] | None:
        async with self.gate:
            try:
                logs = await self.rpc.get_logs(from_block=from_block, to_block=to_block, topics=[list(SWAP_TOPICS)])
            except EvmRpcError as exc:
                self.failures.append(str(exc))
                return None
        return parse_swaps(logs)


async def record_tape(
    rpc: EvmRpc,
    clock: BlockClock,
    *,
    lookback: float = 3 * DAY,
    samples: int = 96,
    window_seconds: float = 60.0,
    target_swaps: int = 600,
    until: int | None = None,
    concurrency: int = 6,
) -> Tape:
    """Sample `samples` windows over the `lookback` seconds before `until` (now by default)."""
    head = await clock.head()
    end = head if until is None else await clock.header(await clock.block_at(until))
    spacing = await clock.seconds_per_block()
    start = await clock.header(await clock.block_at(int(end.timestamp - lookback)))
    recorder = _Recorder(rpc, asyncio.Semaphore(concurrency))

    full_width = max(1, int(window_seconds / spacing))
    width = await _affordable_width(recorder, start.number, end.number, full_width, target_swaps)
    last_start = max(start.number, end.number - width + 1)
    marks = sorted({start.number + round(i * (last_start - start.number) / max(1, samples - 1)) for i in range(samples)})

    found = await asyncio.gather(*(recorder.swaps(mark, min(end.number, mark + width - 1)) for mark in marks))
    tape = Tape(windows=[], start=start, end=end, seconds_per_block=spacing)
    for mark, swaps in zip(marks, found, strict=True):
        if swaps is None:
            tape.missed += 1
        else:
            tape.windows.append(Window(mark, min(end.number, mark + width - 1), tape.time_of(mark), swaps))
    if tape.missed:
        logger.info("tape_incomplete", extra={"fields": {"missed": tape.missed, "reason": recorder.failures[0][:200]}})
    return tape


async def _affordable_width(recorder: _Recorder, start: int, end: int, full_width: int, target_swaps: int) -> int:
    """Shorten the samples of a busy chain: a few hundred swaps each are plenty,
    and huge answers are what makes public nodes slow down or refuse."""
    probe = max(1, full_width // 6)
    points = [start + int(share * (end - start)) for share in _PROBES]
    counts = await asyncio.gather(*(recorder.swaps(point, min(end, point + probe - 1)) for point in points))
    busiest = max((len(swaps) / probe for swaps in counts if swaps is not None), default=0.0)
    return full_width if busiest == 0 else max(1, min(full_width, int(target_swaps / busiest)))
