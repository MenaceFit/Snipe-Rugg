"""Following good wallets live, on every chain they use.

One task per chain reads what they do there; others keep the list of wallets and
chains up to date, look for wallets turning up on a chain for the first time, and
measure what became of the alerts. Nothing that fails on one chain, one token or
one message stops the rest.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Collection, Coroutine, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, TypeVar

from snipe_rugg.chains.footprint import find_footprint
from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.network import Network
from snipe_rugg.chains.registry import Registry
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.history import find_births
from snipe_rugg.evm.rpc import EvmRpcError
from snipe_rugg.evm.tokens import TokenInfo, describe_tokens
from snipe_rugg.radar.alerts import (
    STEPS,
    Alert,
    Dossier,
    about_arrival,
    about_climb,
    about_noise,
    about_start,
    about_trade,
    about_withdrawal,
)
from snipe_rugg.radar.desk import HOUR, Desk, Kind, Signal
from snipe_rugg.radar.early import swaps_of
from snipe_rugg.radar.hot import MAJOR_CHAINS
from snipe_rugg.radar.outcomes import FollowUp, begin, measure
from snipe_rugg.radar.safety import check_token
from snipe_rugg.radar.store import AlertRecord, RadarStore, WalletReport
from snipe_rugg.radar.text import count
from snipe_rugg.radar.watcher import ChainWatcher, WatchSettings

__all__ = ["Watch", "WatchSettings"]

logger = logging.getLogger(__name__)
T = TypeVar("T")

_GIVE_UP_MEASURING = 3 * 24 * HOUR
"""An alert whose chain hasn't answered for this long keeps the results it has."""


@dataclass(slots=True)
class _Post:
    """One chain being followed."""

    chain: Chain
    watcher: ChainWatcher
    failures: int = 0
    told: dict[str, AlertRecord] = field(default_factory=dict)
    """Token -> the latest purchase told about."""


class Watch:
    def __init__(
        self,
        network: Network,
        registry: Registry,
        store: RadarStore,
        deliver: Callable[[Alert], Awaitable[None]],
        settings: WatchSettings | None = None,
        *,
        now: Callable[[], float] = time.time,
        report: Callable[[str], None] = lambda news: None,
    ) -> None:
        self._network = network
        self._registry = registry
        self._store = store
        self._deliver = deliver
        self._settings = settings or WatchSettings()
        self._now = now
        self._report = report
        self._wallets: dict[str, bool] = {}
        self._names: dict[str, str] = {}
        self._groups: dict[str, str] = {}
        self._seen: dict[tuple[str, int], int] = {}
        self._posts: dict[int, _Post] = {}
        self._watching: dict[int, asyncio.Task[None]] = {}
        self._new_tokens: dict[str, deque[int]] = defaultdict(deque)
        self._muted: set[str] = set()
        self.ready: set[int] = set()
        """Ids of the chains being followed right now."""
        self.looks = 0
        """How many times every chain was asked which of the wallets are there."""

    @property
    def in_trouble(self) -> list[Chain]:
        return [post.chain for post in self._posts.values() if post.failures]

    async def run(self) -> None:
        """Until cancelled."""
        settings = self._settings
        async with asyncio.TaskGroup() as self._tasks:
            self._seen = await self._store.presences()
            await self._refresh()
            for seconds, job in (
                (settings.followed_every, self._refresh),
                (settings.arrivals_every, self._look_around),
                (settings.outcomes_every, self._measure_outcomes),
            ):
                self._tasks.create_task(self._repeat(seconds, job))

    async def _repeat(self, seconds: float, job: Callable[[], Awaitable[None]]) -> None:
        while True:
            try:
                await job()
            except Exception:
                logger.exception("watch_job_failed", extra={"fields": {"job": getattr(job, "__name__", "?")}})
            await asyncio.sleep(seconds)

    # -- whom to follow, and where ---------------------------------------------------

    async def _refresh(self) -> None:
        followed = await self._store.followed()
        self._wallets = {f.wallet: f.through_service for f in followed}
        self._names = {f.wallet: f.name for f in followed if f.name}
        linked = await self._store.linked_wallets(self._wallets)
        self._groups = {wallet: min(others) for wallet, others in linked.items()}
        for post in self._posts.values():
            post.watcher.desk.groups = self._groups
        await self._choose_chains()

    async def _choose_chains(self) -> None:
        met = await self._store.chains_of(self._wallets)
        present: dict[int, set[str]] = defaultdict(set)
        for (wallet, chain_id), transactions in self._seen.items():
            if transactions and wallet in self._wallets:
                present[chain_id].add(wallet)

        def interest(chain: Chain) -> tuple[int, int, float]:
            return len(met.get(chain.chain_id, ())), len(present[chain.chain_id]), chain.swaps_per_hour

        places = [c for c in self._registry if c.chain_id in met or (present[c.chain_id] and self._is_worth_a_watch(c))]
        wanted = {chain.chain_id: chain for chain in sorted(places, key=interest, reverse=True)[: self._settings.max_chains]}
        for chain_id in [i for i in self._posts if i not in wanted]:
            self._watching.pop(chain_id).cancel()
            del self._posts[chain_id]
            self.ready.discard(chain_id)
        for chain_id, chain in wanted.items():
            if chain_id not in self._posts:
                desk = Desk(window=self._settings.convergence_hours * HOUR, groups=self._groups)
                post = _Post(chain, ChainWatcher(chain, self._network.rpc(chain), desk, self._settings))
                self._posts[chain_id] = post
                self._watching[chain_id] = self._tasks.create_task(self._follow(post))

    def _is_worth_a_watch(self, chain: Chain) -> bool:
        return self._settings.major_chains or chain.chain_id not in MAJOR_CHAINS

    async def _look_around(self) -> None:
        """Which chains do the wallets use? One used for the first time is news."""
        if not self._wallets:
            return
        chains = [chain for chain in self._registry if self._is_worth_a_watch(chain)]
        footprint = await find_footprint(self._network, chains, list(self._wallets))
        silent = {chain.chain_id for chain in footprint.unreachable}
        latest = {(w, c.chain_id): 0 for w in self._wallets for c in chains if c.chain_id not in silent}
        latest |= {(w, p.chain.chain_id): p.transactions for w in self._wallets for p in footprint.of(w)}
        changes = {key: sent for key, sent in latest.items() if sent > self._seen.get(key, -1)}
        arrivals: dict[int, dict[str, int]] = defaultdict(dict)
        for (wallet, chain_id), sent in changes.items():
            if self._seen.get((wallet, chain_id)) == 0:
                arrivals[chain_id][wallet] = sent
        self._seen |= changes
        await self._store.save_presences(changes)
        await self._choose_chains()
        self.looks += 1
        for chain_id, transactions in arrivals.items():
            chain = self._registry.get(chain_id)
            if chain is not None:
                reports = await self._reports(list(transactions))
                await self._send(about_arrival(chain, transactions, reports=reports, names=self._names))

    # -- one chain ----------------------------------------------------------------------

    async def _follow(self, post: _Post) -> None:
        settings, chain = self._settings, post.chain
        next_prices = 0.0
        async with self._network.visit(chain):
            while True:
                try:
                    if chain.chain_id not in self.ready:
                        await self._recall(post)
                        signals = await post.watcher.start(self._wallets)
                        self.ready.add(chain.chain_id)
                        self._report(f"{chain.name}: following {count(len(self._wallets), 'wallet')}")
                        next_prices = time.monotonic() + settings.prices_every
                        signals = await self._sum_up_the_past(post, signals)
                    else:
                        signals = await post.watcher.poll(self._wallets)
                    for signal in signals:
                        self._tasks.create_task(self._tell(post, signal))
                    if post.failures:
                        self._report(f"{chain.name}: answering again")
                    post.failures = 0
                    if time.monotonic() > next_prices:
                        next_prices = time.monotonic() + settings.prices_every
                        self._tasks.create_task(self._refresh_prices(post))
                except (EvmRpcError, TimeoutError) as exc:
                    if not post.failures:
                        self._report(f"{chain.name}: no answer from its nodes, trying again regularly")
                    logger.info("chain_silent", extra={"fields": {"chain": chain.key, "error": str(exc)[:200]}})
                    post.failures += 1
                except Exception:
                    logger.exception("chain_watch_failed", extra={"fields": {"chain": chain.key}})
                    post.failures += 1
                await asyncio.sleep(min(settings.poll_seconds * 2 ** min(post.failures, 10), settings.longest_pause))

    async def _refresh_prices(self, post: _Post) -> None:
        post.watcher.desk.forget_before(int(self._now() - self._settings.remember_hours * HOUR))
        await self._attempt("prices", post.watcher.refresh_prices(), seconds=120)

    async def _recall(self, post: _Post) -> None:
        """What was told about before a restart isn't told again."""
        since = int(self._now() - self._settings.remember_hours * HOUR)
        for record in await self._store.alerts(chain_id=post.chain.chain_id, since=since):
            left = record.kind is Kind.EXIT
            post.watcher.desk.restore(record.token, record.wallets, record.traded_at, block=record.block, left=left)
            if not left:
                post.told[record.token] = record

    async def _sum_up_the_past(self, post: _Post, signals: Sequence[Signal]) -> list[Signal]:
        """One message for what happened before the watch began; returns what is
        recent enough to be told on its own."""
        now, settings = self._now(), self._settings
        recent = [s for s in signals if now - s.trade.timestamp <= settings.fresh_seconds]
        first: dict[str, int] = {}
        for signal in signals:
            if signal.kind is not Kind.EXIT and signal not in recent:
                first.setdefault(signal.token, signal.trade.timestamp)
        holders = post.watcher.desk.holders
        enough = 2 if settings.only_strong else 1
        tokens = [token for token in first if len(holders.get(token, ())) >= enough]
        described = await describe_tokens(post.watcher.rpc, tokens) if tokens else {}
        held = [(described[token], holders[token], first[token]) for token in tokens]
        summary = about_start(post.chain, held, now=now, hours=settings.catch_up_hours)
        if summary:
            await self._send(summary)
        return recent

    # -- one trade ------------------------------------------------------------------------

    async def _tell(self, post: _Post, signal: Signal) -> None:
        try:
            described = await self._attempt("token", describe_tokens(post.watcher.rpc, [signal.token]))
            info = (described or {}).get(signal.token) or _unknown(signal.token)
            price = await self._attempt("price", self._price(post, signal))
            before = post.told.get(signal.token)
            record = AlertRecord(
                kind=signal.kind,
                chain_id=post.chain.chain_id,
                chain=post.chain.key,
                token=signal.token,
                symbol=info.symbol,
                wallets=signal.wallets,
                people=signal.people,
                traded_at=signal.trade.timestamp,
                block=signal.trade.block,
            )
            if signal.kind is Kind.EXIT:
                dossier = Dossier(post.chain, info, post.watcher.money, self._now(), names=self._names)
                await self._store.save_alert(record)
                alert = about_trade(signal, replace(dossier, since_alert=_change(before, price)))
                strong = before is not None and before.people > 1
            else:
                dossier = await self._investigate(post, signal, info)
                record = replace(record, follow_up=price, safety=dossier.safety.level.value if dossier.safety else None)
                post.told[signal.token] = await self._store.save_alert(record)
                alert = about_trade(signal, dossier)
                strong = alert.strong
                if signal.kind is Kind.BUY and await self._is_too_noisy(signal):
                    return
            if strong or not self._settings.only_strong:
                await self._send(alert)
        except Exception:
            fields = {"chain": post.chain.key, "tx": signal.trade.tx_hash}
            logger.exception("trade_not_told", extra={"fields": fields})

    async def _investigate(self, post: _Post, signal: Signal, info: TokenInfo) -> Dossier:
        watcher = post.watcher
        checked = check_token(watcher.rpc, watcher.clock, watcher.book, watcher.money, info)
        safety, age, reports = await asyncio.gather(
            self._attempt("safety", checked), self._attempt("age", self._age(post, signal)), self._reports(signal.wallets)
        )
        return Dossier(post.chain, info, watcher.money, self._now(), age, safety, reports, self._names)

    async def _age(self, post: _Post, signal: Signal) -> float | None:
        born = (await find_births(post.watcher.rpc, {signal.token: signal.trade.block}, after=0))[signal.token]
        return self._now() - (await post.watcher.clock.header(born)).timestamp if born else None

    async def _price(self, post: _Post, signal: Signal) -> FollowUp | None:
        """The token's price now, in the pool it trades most in since this trade."""
        rpc, token = post.watcher.rpc, signal.token
        pools = {pool.id: pool for pool in post.watcher.book.of_token(token)}
        head = await rpc.get_block_header("latest")
        if not pools or head is None:
            return None
        swaps = await swaps_of(rpc, pools.values(), signal.trade.block, max(head.number, signal.trade.block))
        return begin(token, pools, swaps, started=head.timestamp, block=head.number)

    async def _is_too_noisy(self, signal: Signal) -> bool:
        """Somebody buying everything tells nothing: say so once, then only tell
        about their purchases when others agree."""
        wallet, moment = signal.trade.wallet, signal.trade.timestamp
        recent = self._new_tokens[wallet]
        recent.append(moment)
        while recent and recent[0] < moment - HOUR:
            recent.popleft()
        if len(recent) <= self._settings.max_buys_per_hour:
            self._muted.discard(wallet)
            return False
        if wallet not in self._muted:
            self._muted.add(wallet)
            await self._send(about_noise(wallet, len(recent), names=self._names))
        return True

    # -- afterwards ------------------------------------------------------------------------

    async def _measure_outcomes(self) -> None:
        by_chain: dict[int, list[AlertRecord]] = defaultdict(list)
        first: dict[tuple[int, str], AlertRecord] = {}
        for record in await self._store.alerts(since=int(self._now() - _GIVE_UP_MEASURING)):
            if record.follow_up is None:
                continue
            first.setdefault((record.chain_id, record.token), record)
            if not record.follow_up.finished:
                by_chain[record.chain_id].append(record)
        reference = {record.id for record in first.values()}
        await asyncio.gather(*(self._measure_chain(chain_id, records, reference) for chain_id, records in by_chain.items()))

    async def _measure_chain(self, chain_id: int, records: Sequence[AlertRecord], reference: Collection[int | None]) -> None:
        """`reference`: the first alert of each token, whose price later ones are compared with."""
        chain = self._registry.get(chain_id)
        if chain is None:
            return
        async with self._network.visit(chain) as rpc:
            clock = BlockClock(rpc)
            for record in records:
                if record.follow_up is not None:
                    measured = await self._attempt("outcome", measure(rpc, clock, record.follow_up), seconds=60)
                    if measured is None:
                        return  # the chain isn't answering: later
                    await self._store.update_alert(replace(record, follow_up=measured))
                    if record.id in reference:
                        await self._tell_the_sequel(chain, record, record.follow_up, measured)

    async def _tell_the_sequel(self, chain: Chain, record: AlertRecord, before: FollowUp, after: FollowUp) -> None:
        post = self._posts.get(chain.chain_id)
        latest = post.told.get(record.token, record) if post else record
        if self._settings.only_strong and max(record.people, latest.people) < 2:
            return
        if after.withdrawn:
            if not before.withdrawn:
                await self._send(about_withdrawal(chain, record))
            return
        passed = [step for step in STEPS if before.peak < step <= after.peak]
        if passed:
            holding = len(post.watcher.desk.holders.get(record.token, ())) if post else 0
            await self._send(about_climb(chain, record, passed[-1], now=after.last, holding=holding))

    # -- helpers ------------------------------------------------------------------------------

    async def _reports(self, wallets: Sequence[str]) -> dict[str, WalletReport]:
        found = [await self._store.wallet(wallet) for wallet in wallets]
        return {report.wallet: report for report in found if report}

    async def _attempt(self, what: str, work: Coroutine[Any, Any, T], *, seconds: float | None = None) -> T | None:
        """An alert is worth sending even when part of what it could say is missing."""
        try:
            async with asyncio.timeout(self._settings.check_seconds if seconds is None else seconds):
                return await work
        except (EvmRpcError, TimeoutError) as exc:
            logger.info("lookup_failed", extra={"fields": {"what": what, "error": str(exc)[:200]}})
        except Exception:
            logger.exception("lookup_failed", extra={"fields": {"what": what}})
        return None

    async def _send(self, alert: Alert) -> None:
        try:
            await self._deliver(alert)
        except Exception:
            logger.exception("alert_not_delivered", extra={"fields": {"title": alert.title}})


def _unknown(token: str) -> TokenInfo:
    return TokenInfo(token, token[:10], token[:10], 18, 0)


def _change(before: AlertRecord | None, now: FollowUp | None) -> float | None:
    then = before.follow_up if before else None
    if then is None or now is None or then.pool != now.pool or not then.price:
        return None
    return now.price / then.price
