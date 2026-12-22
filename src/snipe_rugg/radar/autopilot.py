"""The whole radar in one command: find the chains that move, scan them, follow the
best wallets, and start again a few hours later, while the watch goes on.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.rpc import EvmRpcError
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.hot import MAJOR_CHAINS, Heat
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.watch import WatchSettings

logger = logging.getLogger(__name__)

_WHERE_WALLETS_ARE = 3
"""Chains scanned because followed wallets use them, hot or not."""


@dataclass(slots=True, frozen=True)
class AutopilotSettings:
    chains_per_round: int = 8
    every_hours: float = 8.0
    rescan_hours: float = 20.0
    """A chain scanned more recently than this has little new to tell."""
    follow: int = 15
    """How many people to follow, with the wallets linked to them."""


class Autopilot:
    def __init__(
        self,
        radar: Radar,
        deliver: Callable[[Alert], Awaitable[None]],
        settings: AutopilotSettings | None = None,
        watch_settings: WatchSettings | None = None,
        *,
        report: Callable[[str], None] = lambda news: None,
    ) -> None:
        self._radar = radar
        self._deliver = deliver
        self._settings = settings or AutopilotSettings()
        self._watch_settings = watch_settings
        self._report = report

    async def run(self) -> None:
        """Until cancelled."""
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._radar.watch(self._deliver, self._watch_settings, report=self._report).run())
            tasks.create_task(self._go_round())

    async def _go_round(self) -> None:
        while True:
            try:
                await self.round()
            except Exception:
                logger.exception("autopilot_round_failed")
                self._report("this round failed, see the log; another one comes later")
            self._report(f"watching; next search in {self._settings.every_hours:g} h")
            await asyncio.sleep(self._settings.every_hours * 3600)

    async def round(self) -> list[Chain]:
        """Returns the chains that were scanned."""
        self._report("looking for the chains that move")
        ranking = await self._radar.hot(report=self._report)
        scanned = []
        for chain in await self._worth_a_scan(ranking.heats):
            try:
                scan = await self._radar.scan(chain, report=lambda step, name=chain.name: self._report(f"{name}: {step}"))  # type: ignore[misc]
            except EvmRpcError as exc:
                self._report(f"{chain.name}: its nodes did not follow ({str(exc)[:150]})")
            except Exception as exc:
                logger.exception("autopilot_scan_failed", extra={"fields": {"chain": chain.key}})
                self._report(f"{chain.key}: the scan failed ({type(exc).__name__}), see the log")
            else:
                scanned.append(chain)
                self._report(f"{chain.name}: {len(scan.hunt.runners)} runners, {scan.early_buyers} early buyers")
        chosen = await self._radar.store.follow_best(self._settings.follow)
        self._report(f"following the {len(chosen)} best people found so far" if chosen else "nobody worth following yet")
        return scanned

    async def _worth_a_scan(self, heats: list[Heat]) -> list[Chain]:
        """The hottest ones, and those the followed wallets use, unless just scanned."""
        recently = datetime.now(UTC) - timedelta(hours=self._settings.rescan_hours)
        done = {chain_id for chain_id, when in (await self._radar.store.last_scans()).items() if when > recently}
        moving = [heat.chain for heat in heats if (heat.movers or heat.new_tokens) and heat.chain.chain_id not in done]
        hottest = moving[: self._settings.chains_per_round]

        followed = {f.wallet for f in await self._radar.store.followed()}
        present: Counter[int] = Counter()
        for (wallet, chain_id), transactions in (await self._radar.store.presences()).items():
            present[chain_id] += bool(transactions) and wallet in followed
        used = [
            heat.chain
            for heat in sorted(heats, key=lambda heat: present[heat.chain.chain_id], reverse=True)
            if present[heat.chain.chain_id]
            and heat.chain.chain_id not in done | MAJOR_CHAINS
            and heat.chain not in hottest
        ]
        return hottest + used[:_WHERE_WALLETS_ARE]
