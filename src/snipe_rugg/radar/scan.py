"""One chain, from raw logs to the wallets worth following."""
from __future__ import annotations

import logging
import math
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.rpc import EvmRpc, EvmRpcError
from snipe_rugg.radar.clusters import (
    Cluster,
    find_clusters,
    insider_reasons,
    is_person,
    look_alikes,
)
from snipe_rugg.radar.runners import Hunt, hunt_runners
from snipe_rugg.radar.score import Hit, Score, collect_hits, score_wallet
from snipe_rugg.radar.settings import RadarSettings
from snipe_rugg.radar.text import count
from snipe_rugg.radar.trades import Ledger, WalletRecord, read_ledger

logger = logging.getLogger(__name__)

BOT, INSIDER, SIDE_WALLET, SNIPER = "BOT-LIKE", "POSSIBLE INSIDER", "POSSIBLE SIDE WALLET", "SNIPER"
RISKY = "HIGH-RISK REPEATED PATTERN"
_SNIPER_SECONDS = 5
_TRAPS_REPEATED = 2
_READ_PER_TEAM = 3


@dataclass(slots=True)
class RankedWallet:
    wallet: str
    hits: list[Hit]
    record: WalletRecord | None
    grade: Score
    labels: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    cluster: int | None = None
    """Index in Scan.clusters."""

    @property
    def score(self) -> float:
        return self.grade.total


@dataclass(slots=True)
class Scan:
    hunt: Hunt
    wallets: list[RankedWallet] = field(default_factory=list)
    clusters: list[Cluster] = field(default_factory=list)
    hits: dict[str, list[Hit]] = field(default_factory=dict)
    """Every early buyer of a runner, including those whose record wasn't read."""
    contracts_skipped: int = 0
    records_problem: str | None = None
    """Why the wallets' full records could not be read, if so."""
    requests: int = 0
    seconds: float = 0.0

    @property
    def early_buyers(self) -> int:
        return len(self.hits)


async def scan_chain(
    rpc: EvmRpc,
    clock: BlockClock,
    settings: RadarSettings | None = None,
    *,
    until: int | None = None,
    native_symbol: str | None = None,
    past_hits: Mapping[str, int] | None = None,
    report: Callable[[str], None] = lambda step: None,
) -> Scan:
    """`past_hits`: how many runners each wallet already found, here or on other
    chains. One early purchase proves little; coming from a wallet that has done
    it before, it is worth reading that wallet's record."""
    settings = settings or RadarSettings()
    started, requests = time.monotonic(), rpc.stats.requests
    hunt = await hunt_runners(rpc, clock, settings, until=until, native_symbol=native_symbol, report=report)
    scan = Scan(hunt)
    hits = scan.hits = collect_hits(hunt, settings)
    if hits:
        report(f"{len(hunt.runners)} runners, {len(hits)} early buyers; reading the best ones' full records")
        teams = look_alikes({wallet: {hit.runner.token.address for hit in own} for wallet, own in hits.items()})
        wallets = await people_among(rpc, scan, _by_promise(hits, past_hits or {}, teams), settings.max_wallets)
        ledger = await _ledger(rpc, scan, wallets)
        report("looking for links between them")
        scan.clusters = await find_clusters(rpc, hunt, wallets, ledger.transfers, teams)
        scan.wallets = _rank(scan, hits, wallets, ledger)
    scan.requests = rpc.stats.requests - requests
    scan.seconds = time.monotonic() - started
    return scan


def _by_promise(
    hits: dict[str, list[Hit]], past_hits: Mapping[str, int], teams: Sequence[Sequence[str]]
) -> list[str]:
    """Most runners first; then whoever left the most room to those behind. A few
    wallets of a team tell enough about it, and leave their place to other people."""
    def promise(wallet: str) -> tuple[int, float]:
        own = hits[wallet]
        return len(own) + past_hits.get(wallet, 0), sum(math.log2(max(1.0, h.copy_multiple)) for h in own)

    ranked = sorted(hits, key=promise, reverse=True)
    team_of = {wallet: number for number, team in enumerate(teams) for wallet in team}
    seen: Counter[int] = Counter()
    kept = []
    for wallet in ranked:
        team = team_of.get(wallet)
        if team is not None:
            seen[team] += 1
            if seen[team] > _READ_PER_TEAM:
                continue
        kept.append(wallet)
    return kept


async def people_among(rpc: EvmRpc, scan: Scan, wallets: Sequence[str], wanted: int) -> list[str]:
    """Contracts that end up with tokens are vaults, bots or lockers: nobody to follow."""
    people: list[str] = []
    for start in range(0, len(wallets), wanted):
        chunk = list(wallets[start : start + wanted])
        codes = await rpc.get_codes(chunk)
        found = [w for w in chunk if is_person(codes.get(w, "0x"))]
        scan.contracts_skipped += len(chunk) - len(found)
        people += found
        if len(people) >= wanted:
            break
    return people[:wanted]


async def _ledger(rpc: EvmRpc, scan: Scan, wallets: Sequence[str]) -> Ledger:
    try:
        worthless = {runner.token.address for runner in scan.hunt.withdrawn}
        return await read_ledger(rpc, scan.hunt.book, scan.hunt.money, scan.hunt.tape, wallets, worthless=worthless)
    except EvmRpcError as exc:
        logger.warning("records_unreadable", extra={"fields": {"error": str(exc)[:200]}})
        scan.records_problem = str(exc)
        return Ledger()


def _rank(scan: Scan, hits: dict[str, list[Hit]], wallets: Sequence[str], ledger: Ledger) -> list[RankedWallet]:
    cluster_of = {wallet: i for i, cluster in enumerate(scan.clusters) for wallet in cluster.wallets}
    trapped = _early_where_liquidity_left(scan.hunt)
    ranked = []
    for wallet in wallets:
        own, record = hits[wallet], ledger.records.get(wallet)
        entry = RankedWallet(wallet, own, record, score_wallet(own, record, scan.hunt.money), cluster=cluster_of.get(wallet))
        entry.reasons = insider_reasons(wallet, scan.hunt.runners, [h.runner for h in own])
        if entry.reasons:
            entry.labels.append(INSIDER)
        if entry.cluster is not None:
            entry.labels.append(SIDE_WALLET)
            entry.reasons += scan.clusters[entry.cluster].reasons
        if traps := trapped.get(wallet):
            entry.reasons.append(f"early on {count(len(traps), 'token')} whose liquidity was then withdrawn: {', '.join(traps[:5])}")
            if len(traps) >= max(_TRAPS_REPEATED, len(own)):
                entry.labels.append(RISKY)
        if record is not None and record.too_busy:
            entry.labels.append(BOT)
        if statistics.median(h.seconds_after_first_trade for h in own) <= _SNIPER_SECONDS:
            entry.labels.append(SNIPER)
        ranked.append(entry)
    return sorted(ranked, key=lambda w: w.score, reverse=True)


def _early_where_liquidity_left(hunt: Hunt) -> dict[str, list[str]]:
    """The tokens' symbols, by wallet: once is bad luck, more looks like the operator's own wallets."""
    trapped: dict[str, list[str]] = defaultdict(list)
    for runner in hunt.withdrawn:
        for wallet in dict.fromkeys(buy.wallet for buy in runner.early_buys):
            trapped[wallet].append(runner.token.symbol)
    return trapped
