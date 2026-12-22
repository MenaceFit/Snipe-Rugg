"""Which chains are worth a scan right now?

A light version of a scan runs on many chains at once, each on its own nodes:
a few dozen calls tell how much is traded there, whether that is growing, and
how many tokens took off. It is an estimate made from samples; `scan` reads the
promising tokens in full and throws the fake ones out.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.network import Network
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.rpc import EvmRpcError
from snipe_rugg.evm.tokens import TokenInfo
from snipe_rugg.radar.runners import Candidate, Hunt, survey
from snipe_rugg.radar.settings import RadarSettings
from snipe_rugg.radar.tape import Tape

logger = logging.getLogger(__name__)

QUICK_LOOK = RadarSettings(lookback_days=2, samples=24)
MAJOR_CHAINS = frozenset({1, 10, 56, 137, 8453, 42161, 43114})
"""Ethereum, Optimism, BSC, Polygon, Base, Arbitrum, Avalanche: everybody already watches those."""


@dataclass(slots=True)
class Heat:
    chain: Chain
    swaps_per_hour: float
    momentum: float
    """Trading in the second half of the period against the first half."""
    usd_per_day: float | None
    """Traded on tokens other than the chain's coins and dollars. None: no dollar price there."""
    tokens: int
    new_tokens: int | None
    """None: no node there remembers far enough to tell."""
    movers: list[tuple[TokenInfo, float]] = field(default_factory=list)
    """Tokens that seem to have taken off, with their estimated climb, biggest first."""


@dataclass(slots=True)
class Ranking:
    heats: list[Heat] = field(default_factory=list)
    silent: list[Chain] = field(default_factory=list)
    """Reachable, but nobody trades there."""
    unreachable: list[Chain] = field(default_factory=list)


async def rank_chains(
    network: Network,
    chains: Sequence[Chain],
    settings: RadarSettings = QUICK_LOOK,
    *,
    seconds_per_chain: float = 60.0,
    concurrency: int = 24,
    report: Callable[[str], None] = lambda step: None,
) -> Ranking:
    ranking = Ranking()
    gate = asyncio.Semaphore(concurrency)
    done = 0

    async def look_at(chain: Chain) -> None:
        nonlocal done
        async with gate:
            try:
                async with network.visit(chain) as rpc, asyncio.timeout(seconds_per_chain):
                    hunt, candidates = await survey(rpc, BlockClock(rpc), settings, native_symbol=chain.native_symbol)
            except (EvmRpcError, TimeoutError) as exc:
                logger.info("chain_unreadable", extra={"fields": {"chain": chain.key, "error": repr(exc)[:200]}})
                ranking.unreachable.append(chain)
            else:
                if not hunt.tape.windows:
                    ranking.unreachable.append(chain)
                elif hunt.tape.swap_count:
                    ranking.heats.append(_measure(chain, hunt, candidates, settings))
                else:
                    ranking.silent.append(chain)
            done += 1
            if done % 20 == 0:
                report(f"{done}/{len(chains)} chains looked at")

    await asyncio.gather(*(look_at(chain) for chain in chains))
    ranking.heats.sort(key=lambda h: (len(h.movers), h.new_tokens or 0, h.swaps_per_hour), reverse=True)
    return ranking


def _measure(chain: Chain, hunt: Hunt, candidates: Sequence[Candidate], settings: RadarSettings) -> Heat:
    tape, money = hunt.tape, hunt.money

    def volume(token: str) -> float | None:
        """Dollars traded over the period, extrapolated from the samples."""
        return money.usd(money.support(token))

    movers = []
    for candidate in candidates:
        traded = volume(candidate.info.address)
        if candidate.promise >= settings.min_multiple and (traded is None or traded >= settings.min_volume_usd):
            movers.append((candidate.info, candidate.promise))
    volumes = [volume(token) for token in money.series if not money.is_money(token)]
    known = [v for v in volumes if v is not None]
    return Heat(
        chain=chain,
        swaps_per_hour=tape.swaps_per_hour,
        momentum=_momentum(tape),
        usd_per_day=sum(known) / settings.lookback_days if known or money.usd_per_native else None,
        tokens=hunt.tokens_seen,
        new_tokens=hunt.new_tokens if hunt.births_known else None,
        movers=sorted(movers, key=lambda mover: mover[1], reverse=True),
    )


def _momentum(tape: Tape) -> float:
    middle = (tape.start.timestamp + tape.end.timestamp) / 2

    def rate(late: bool) -> float:
        half = [w for w in tape.windows if (w.timestamp >= middle) == late]
        hours = sum(w.to_block - w.from_block + 1 for w in half) * tape.seconds_per_block / 3600
        return (sum(len(w.swaps) for w in half) + 1) / (hours + 1e-9)

    return rate(True) / rate(False)
