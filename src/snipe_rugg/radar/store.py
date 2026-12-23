"""The radar's memory: what every scan learned, added up by wallet.

An address is the same on every EVM chain, so a wallet's hits on several of them
count together. Rows are refreshed, never duplicated, when periods overlap, and
a purchase seen from start to finish isn't overwritten by a later partial view:
the win rate only ever counts each position once.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Table, delete, func, select, tuple_, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from snipe_rugg.chains.models import Chain
from snipe_rugg.core.addresses import is_evm_address, is_solana_address
from snipe_rugg.db.base import session_scope
from snipe_rugg.db.radar_models import (
    RadarAlert,
    RadarFollow,
    RadarHit,
    RadarLink,
    RadarPosition,
    RadarPresence,
    RadarRunner,
    RadarScan,
    RadarWallet,
)
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.outcomes import FollowUp
from snipe_rugg.radar.pools import Pool
from snipe_rugg.radar.scan import RISKY, SIDE_WALLET, Scan
from snipe_rugg.radar.score import Score, Track, grade

__all__ = ["AlertRecord", "Followed", "NotAWallet", "PastHit", "RadarStore", "WalletReport", "clean_address"]

_ROWS_AT_ONCE = 500
_WALLETS_GRADED = 500
_MANUAL, _AUTO = "manual", "auto"
_FINDS_TO_BE_FOLLOWED = 2
_MAX_LINKED = 200
"""Wallets of one person followed together, at most."""
_MAX_FOLLOWED = 1000
"""Nodes accept this many wallets in one question (26 chains tried in December 2026)."""


class NotAWallet(ValueError):
    pass


@dataclass(slots=True, frozen=True)
class PastHit:
    chain: str
    chain_id: int
    token: str
    symbol: str
    creator: str | None
    multiple: float
    copy_multiple: float
    cost_usd: float | None
    rank: int
    seconds_after_first_trade: int
    bought_at: datetime


@dataclass(slots=True)
class WalletReport:
    """Everything known about a wallet, all chains and scans together."""

    wallet: str
    grade: Score
    hits: list[PastHit]
    wins: int
    losses: int
    tokens_bought: int
    profit_usd: float | None
    labels: list[str]
    reasons: list[str]
    too_busy: bool
    linked: list[str] = field(default_factory=list)
    """Wallets probably run by the same people."""
    name: str | None = None
    followed: bool = False

    @property
    def score(self) -> float:
        return self.grade.total

    @property
    def discoveries(self) -> int:
        return _discoveries(self.hits)

    @property
    def chains(self) -> list[str]:
        return sorted({hit.chain for hit in self.hits})

    @property
    def win_rate(self) -> float | None:
        judged = self.wins + self.losses
        return self.wins / judged if judged else None


@dataclass(slots=True, frozen=True)
class Followed:
    wallet: str
    name: str | None
    source: str
    added_at: datetime
    through_service: bool = False
    """Its transactions are usually sent by somebody else (a trading bot, a relayer)."""


@dataclass(slots=True, frozen=True)
class AlertRecord:
    kind: Kind
    chain_id: int
    chain: str
    token: str
    symbol: str
    wallets: tuple[str, ...]
    people: int
    traded_at: int
    block: int
    follow_up: FollowUp | None = None
    """None when there was no pool to follow its price in."""
    safety: str | None = None
    id: int | None = None


def clean_address(text: str) -> str:
    """Lower-cased EVM address. The message never repeats what was typed: it
    could be a private key pasted by mistake."""
    text = text.strip()
    if is_evm_address(text):
        return text.lower()
    if is_solana_address(text):
        raise NotAWallet("This is a Solana address: the radar covers EVM chains, use /wallet add for Solana wallets.")
    body = text.lower().removeprefix("0x")
    if len(body) == 64 and all(c in "0123456789abcdef" for c in body) or len(text) >= 45:
        raise NotAWallet(
            "This is not a wallet address. If it is a private key, never paste it anywhere: "
            "move your funds to a new wallet now. An address looks like 0x followed by 40 characters."
        )
    raise NotAWallet("This is not a wallet address. An address looks like 0x followed by 40 characters.")


def _moment(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, UTC)


class RadarStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    # -- writing ------------------------------------------------------------------

    async def save_scan(self, chain: Chain, scan: Scan) -> None:
        hunt, now = scan.hunt, datetime.now(UTC)
        usd = hunt.money.usd
        runners = [
            {
                "chain_id": chain.chain_id,
                "token": r.token.address,
                "chain": chain.key,
                "symbol": r.token.symbol,
                "name": r.token.name,
                "is_new": r.is_new,
                "born_at": _moment(r.born_time) if r.born_time else None,
                "creator": r.creator,
                "multiple": r.multiple,
                "now_vs_peak": r.now_vs_peak,
                "peak_at": _moment(r.peak_time),
                "peak_value_usd": usd(r.peak_value),
                "volume_usd": usd(r.trading.volume),
                "buyers": len({buy.wallet for buy in r.trading.buys}),
                "scanned_at": now,
            }
            for r in hunt.runners
        ]
        hits = [
            {
                "chain_id": chain.chain_id,
                "token": hit.runner.token.address,
                "wallet": wallet,
                "bought_at": _moment(hit.timestamp),
                "cost_usd": usd(hit.cost),
                "multiple": hit.multiple,
                "copy_multiple": hit.copy_multiple,
                "rank": hit.rank,
                "seconds_after_first_trade": hit.seconds_after_first_trade,
            }
            for wallet, own in scan.hits.items()
            for hit in own
        ]
        read = [w for w in scan.wallets if w.record is not None and not w.record.not_read]
        wallets = [
            {
                "chain_id": chain.chain_id,
                "wallet": w.wallet,
                "since": _moment(w.record.since),  # type: ignore[union-attr]
                "transactions": w.record.transactions,  # type: ignore[union-attr]
                "too_busy": w.record.too_busy,  # type: ignore[union-attr]
                "through_service": w.record.through_service,  # type: ignore[union-attr]
                "labels": w.labels,
                "reasons": w.reasons,
                "scanned_at": now,
            }
            for w in read
        ]
        positions = [
            {
                "chain_id": chain.chain_id,
                "wallet": w.wallet,
                "token": p.token,
                "buys": p.buys,
                "cost_usd": usd(p.cost),
                "profit_usd": usd(p.profit),
                "won": p.won,
                "first_trade": _moment(p.first_trade),
                "last_trade": _moment(p.last_trade),
            }
            for w in read
            for p in w.record.positions  # type: ignore[union-attr]
        ]
        links = [
            {"one": one, "two": two, "reasons": cluster.reasons}
            for cluster in scan.clusters
            for one, two in ((min(pair), max(pair)) for pair in ((cluster.wallets[0], w) for w in cluster.wallets[1:]))
        ]
        async with session_scope(self._sessions) as session:
            session.add(
                RadarScan(
                    chain_id=chain.chain_id,
                    chain=chain.key,
                    period_start=_moment(hunt.tape.start.timestamp),
                    period_end=_moment(hunt.tape.end.timestamp),
                    runners=len(hunt.runners),
                    early_buyers=scan.early_buyers,
                    finished_at=now,
                )
            )
            await _upsert(session, RadarRunner, runners)
            await _upsert(session, RadarHit, hits)
            await _upsert(session, RadarWallet, wallets)
            await _upsert(session, RadarPosition, await _without_worse_views(session, chain.chain_id, positions))
            await _upsert(session, RadarLink, links)

    # -- reading ------------------------------------------------------------------

    async def last_scans(self) -> dict[int, datetime]:
        """When each chain was last scanned, by chain id."""
        async with self._sessions() as session:
            rows = await session.execute(select(RadarScan.chain_id, func.max(RadarScan.finished_at)).group_by(RadarScan.chain_id))
            return {chain_id: when for chain_id, when in rows}

    async def runners(self, *, chain_id: int | None = None, limit: int = 20) -> Sequence[RadarRunner]:
        """Biggest climb first."""
        query = select(RadarRunner).order_by(RadarRunner.multiple.desc()).limit(limit)
        if chain_id is not None:
            query = query.where(RadarRunner.chain_id == chain_id)
        async with self._sessions() as session:
            return (await session.scalars(query)).all()

    async def early_buyers(self, chain_id: int, token: str, *, limit: int = 50) -> Sequence[RadarHit]:
        """Who bought a runner early, first one first."""
        query = select(RadarHit).where(RadarHit.chain_id == chain_id, RadarHit.token == token.lower())
        async with self._sessions() as session:
            return (await session.scalars(query.order_by(RadarHit.rank).limit(limit))).all()

    async def past_hits(self) -> dict[str, int]:
        """How many runners each wallet ever bought early, everywhere."""
        async with self._sessions() as session:
            rows = await session.execute(select(RadarHit.wallet, func.count()).group_by(RadarHit.wallet))
            return {wallet: count for wallet, count in rows}

    async def best_wallets(self, *, chain_id: int | None = None, limit: int = 25) -> list[WalletReport]:
        """The wallets whose record was read, best score first."""
        read = select(RadarWallet.wallet).distinct()
        query = select(RadarHit.wallet).where(RadarHit.wallet.in_(read)).group_by(RadarHit.wallet)
        if chain_id is not None:
            here = select(RadarHit.wallet).where(RadarHit.chain_id == chain_id)
            query = query.where(RadarHit.wallet.in_(here))
        async with self._sessions() as session:
            wallets = (await session.scalars(query.order_by(func.count().desc()).limit(_WALLETS_GRADED))).all()
        reports = await self._reports(wallets)
        return sorted(reports, key=lambda r: r.score, reverse=True)[:limit]

    async def wallet(self, address: str) -> WalletReport | None:
        reports = await self._reports([clean_address(address)])
        return reports[0] if reports else None

    async def linked_wallets(self, wallets: Iterable[str]) -> dict[str, set[str]]:
        """Each wallet with all those it is linked to, itself included."""
        async with self._sessions() as session:
            neighbours: dict[str, set[str]] = defaultdict(set)
            for one, two in await session.execute(select(RadarLink.one, RadarLink.two)):
                neighbours[one].add(two)
                neighbours[two].add(one)
        return {wallet: _reach(wallet, neighbours) for wallet in wallets}

    async def _reports(self, wallets: Sequence[str]) -> list[WalletReport]:
        if not wallets:
            return []
        hits: dict[str, list[PastHit]] = defaultdict(list)
        views: dict[str, list[RadarWallet]] = defaultdict(list)
        positions: dict[str, list[RadarPosition]] = defaultdict(list)
        async with self._sessions() as session:
            together = (RadarRunner.chain_id == RadarHit.chain_id) & (RadarRunner.token == RadarHit.token)
            query = select(RadarHit, RadarRunner).join(RadarRunner, together).where(RadarHit.wallet.in_(wallets))
            for hit, runner in await session.execute(query.order_by(RadarHit.multiple.desc())):
                hits[hit.wallet].append(
                    PastHit(
                        chain=runner.chain,
                        chain_id=hit.chain_id,
                        token=hit.token,
                        symbol=runner.symbol,
                        creator=runner.creator,
                        multiple=hit.multiple,
                        copy_multiple=hit.copy_multiple,
                        cost_usd=hit.cost_usd,
                        rank=hit.rank,
                        seconds_after_first_trade=hit.seconds_after_first_trade,
                        bought_at=hit.bought_at,
                    )
                )
            for view in await session.scalars(select(RadarWallet).where(RadarWallet.wallet.in_(wallets))):
                views[view.wallet].append(view)
            for position in await session.scalars(select(RadarPosition).where(RadarPosition.wallet.in_(wallets))):
                positions[position.wallet].append(position)
            found = await session.scalars(select(RadarFollow).where(RadarFollow.wallet.in_(wallets)))
            follows = {follow.wallet: follow for follow in found}
        linked = await self.linked_wallets(wallets)
        return [
            _report(wallet, hits[wallet], views[wallet], positions[wallet], linked[wallet], follows.get(wallet))
            for wallet in wallets
            if hits[wallet] or views[wallet]
        ]

    # -- following ------------------------------------------------------------------

    async def follow(self, address: str, *, name: str | None = None, source: str = _MANUAL) -> bool:
        """False when it was followed already (its name is updated if one is given)."""
        wallet = clean_address(address)
        async with session_scope(self._sessions) as session:
            known = await session.get(RadarFollow, wallet)
            if known is None:
                session.add(RadarFollow(wallet=wallet, name=name, source=source))
                return True
            if name:
                known.name = name
            return False

    async def unfollow(self, address: str) -> bool:
        async with session_scope(self._sessions) as session:
            known = await session.get(RadarFollow, clean_address(address))
            if known is None:
                return False
            await session.execute(delete(RadarFollow).where(RadarFollow.wallet == known.wallet))
            return True

    async def follow_best(self, count: int) -> list[str]:
        """Follow the `count` best people, with the wallets linked to them. Takes the
        place of the previous automatic choice; wallets added by hand stay.

        Only people who were early twice or more: on any one runner, hundreds are."""
        chosen: list[str] = []
        covered: dict[str, None] = {}
        for report in await self.best_wallets(limit=_WALLETS_GRADED):
            if len(chosen) >= count or len(covered) >= _MAX_FOLLOWED:
                break
            if report.discoveries >= _FINDS_TO_BE_FOLLOWED and not report.too_busy and RISKY not in report.labels and report.wallet not in covered:
                chosen.append(report.wallet)
                covered.update(dict.fromkeys([report.wallet, *report.linked[:_MAX_LINKED]]))
        async with session_scope(self._sessions) as session:
            known = {row.wallet: row for row in await session.scalars(select(RadarFollow))}
            for wallet, row in known.items():
                if row.source == _AUTO and wallet not in covered:
                    await session.delete(row)
            session.add_all(RadarFollow(wallet=wallet, source=_AUTO) for wallet in covered if wallet not in known)
        return chosen

    async def followed(self) -> list[Followed]:
        async with self._sessions() as session:
            served = select(RadarWallet.wallet).where(RadarWallet.through_service.is_(True))
            through_service = set(await session.scalars(served))
            rows = await session.scalars(select(RadarFollow).order_by(RadarFollow.added_at))
            return [Followed(r.wallet, r.name, r.source, r.added_at, r.wallet in through_service) for r in rows]

    # -- alerts ---------------------------------------------------------------------

    async def save_alert(self, alert: AlertRecord) -> AlertRecord:
        row = RadarAlert(**_alert_columns(alert))
        async with session_scope(self._sessions) as session:
            session.add(row)
            await session.flush()
            return replace(alert, id=row.id)

    async def update_alert(self, alert: AlertRecord) -> None:
        async with session_scope(self._sessions) as session:
            await session.execute(update(RadarAlert).where(RadarAlert.id == alert.id).values(**_alert_columns(alert)))

    async def alerts(
        self, *, chain_id: int | None = None, since: int = 0, unfinished: bool = False, limit: int = 1000
    ) -> list[AlertRecord]:
        """Oldest first."""
        query = select(RadarAlert).where(RadarAlert.traded_at >= since)
        if chain_id is not None:
            query = query.where(RadarAlert.chain_id == chain_id)
        if unfinished:
            query = query.where(RadarAlert.finished.is_(False), RadarAlert.price.is_not(None))
        async with self._sessions() as session:
            rows = (await session.scalars(query.order_by(RadarAlert.id.desc()).limit(limit))).all()
        return [_alert_of(row) for row in reversed(rows)]

    # -- where wallets are active ------------------------------------------------------

    async def chains_of(self, wallets: Iterable[str]) -> dict[int, set[str]]:
        """Chain id -> which of these wallets were met trading there by a scan."""
        wanted = list(dict.fromkeys(wallets))
        met: dict[int, set[str]] = defaultdict(set)
        async with self._sessions() as session:
            for table in (RadarHit, RadarPosition):
                for start in range(0, len(wanted), _ROWS_AT_ONCE):
                    query = select(table.chain_id, table.wallet).distinct()
                    rows = await session.execute(query.where(table.wallet.in_(wanted[start : start + _ROWS_AT_ONCE])))
                    for chain_id, wallet in rows:
                        met[chain_id].add(wallet)
        return dict(met)

    async def presences(self) -> dict[tuple[str, int], int]:
        """(wallet, chain id) -> transactions it had sent there when last looked at."""
        async with self._sessions() as session:
            return {(row.wallet, row.chain_id): row.transactions for row in await session.scalars(select(RadarPresence))}

    async def save_presences(self, presences: Mapping[tuple[str, int], int]) -> None:
        rows = [
            {"wallet": wallet, "chain_id": chain_id, "transactions": count}
            for (wallet, chain_id), count in presences.items()
        ]
        async with session_scope(self._sessions) as session:
            await _upsert(session, RadarPresence, rows)


def _alert_columns(alert: AlertRecord) -> dict[str, Any]:
    columns: dict[str, Any] = {
        "kind": alert.kind.value,
        "chain_id": alert.chain_id,
        "chain": alert.chain,
        "token": alert.token,
        "symbol": alert.symbol,
        "wallets": list(alert.wallets),
        "people": alert.people,
        "traded_at": alert.traded_at,
        "block": alert.block,
        "safety": alert.safety,
    }
    follow_up = alert.follow_up
    if follow_up is not None:
        pool = follow_up.pool
        columns |= {
            "pool": {"id": pool.id, "emitter": pool.emitter, "token0": pool.token0, "token1": pool.token1},
            "price": follow_up.price,
            "started": follow_up.started,
            "measured_block": follow_up.measured_block,
            "last": follow_up.last,
            "peak": follow_up.peak,
            "marks": follow_up.marks,
            "finished": follow_up.finished,
        }
    return columns


def _alert_of(row: RadarAlert) -> AlertRecord:
    follow_up = None
    if row.pool is not None and row.price is not None:
        follow_up = FollowUp(
            pool=Pool(**row.pool),
            token=row.token,
            price=row.price,
            started=row.started,
            measured_block=row.measured_block,
            last=row.last,
            peak=row.peak,
            marks=dict(row.marks),
        )
    return AlertRecord(
        kind=Kind(row.kind),
        chain_id=row.chain_id,
        chain=row.chain,
        token=row.token,
        symbol=row.symbol,
        wallets=tuple(row.wallets),
        people=row.people,
        traded_at=row.traded_at,
        block=row.block,
        follow_up=follow_up,
        safety=row.safety,
        id=row.id,
    )


def _report(
    wallet: str,
    hits: list[PastHit],
    views: list[RadarWallet],
    positions: list[RadarPosition],
    linked: set[str],
    follow: RadarFollow | None,
) -> WalletReport:
    wins, losses = sum(p.won is True for p in positions), sum(p.won is False for p in positions)
    bought = sum(p.buys > 0 for p in positions)
    judged = [p for p in positions if p.won is not None]
    profits = [p.profit_usd for p in judged if p.profit_usd is not None]
    profit = sum(profits) if profits or not judged else None
    too_busy = any(view.too_busy for view in views)
    others = sorted(linked - {wallet})
    labels = list(dict.fromkeys(label for view in views for label in view.labels if label != SIDE_WALLET))
    return WalletReport(
        wallet=wallet,
        grade=grade(
            Track(
                discoveries=_discoveries(hits),
                hits=len(hits),
                copy_multiples=[hit.copy_multiple for hit in hits],
                tokens_bought=bought,
                wins=wins,
                losses=losses,
                profit_usd=profit,
                too_busy=too_busy,
            )
        ),
        hits=hits,
        wins=wins,
        losses=losses,
        tokens_bought=bought,
        profit_usd=profit,
        labels=[*labels, SIDE_WALLET] if others else labels,
        reasons=list(dict.fromkeys(reason for view in views for reason in view.reasons)),
        too_busy=too_busy,
        linked=others,
        name=follow.name if follow else None,
        followed=follow is not None,
    )


def _discoveries(hits: Iterable[PastHit]) -> int:
    """Several tokens launched by one creator count once."""
    return len({hit.creator or hit.token for hit in hits})


def _reach(start: str, neighbours: dict[str, set[str]]) -> set[str]:
    group, waiting = {start}, [start]
    while waiting:
        for other in neighbours.get(waiting.pop(), set()) - group:
            group.add(other)
            waiting.append(other)
    return group


async def _without_worse_views(
    session: AsyncSession, chain_id: int, positions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A position seen from purchase to sale beats a view that begins or ends in the middle."""
    doubtful = [(p["wallet"], p["token"]) for p in positions if p["won"] is None]
    settled: set[tuple[str, str]] = set()
    for start in range(0, len(doubtful), _ROWS_AT_ONCE):
        chunk = doubtful[start : start + _ROWS_AT_ONCE]
        rows = await session.execute(
            select(RadarPosition.wallet, RadarPosition.token).where(
                RadarPosition.chain_id == chain_id,
                RadarPosition.won.is_not(None),
                tuple_(RadarPosition.wallet, RadarPosition.token).in_(chunk),
            )
        )
        settled.update((wallet, token) for wallet, token in rows)
    return [p for p in positions if p["won"] is not None or (p["wallet"], p["token"]) not in settled]


async def _upsert(session: AsyncSession, model: Any, rows: list[dict[str, Any]]) -> None:
    """Insert, or refresh the rows whose key is already there."""
    if not rows:
        return
    table: Table = model.__table__
    keys = [column.name for column in table.primary_key]
    unique = {tuple(row[key] for key in keys): row for row in rows}  # one statement can't touch a row twice
    rows = list(unique.values())
    dialect = postgresql if session.get_bind().dialect.name == "postgresql" else sqlite
    for start in range(0, len(rows), _ROWS_AT_ONCE):
        statement = dialect.insert(table).values(rows[start : start + _ROWS_AT_ONCE])
        changes = {name: statement.excluded[name] for name in rows[0] if name not in keys}
        await session.execute(statement.on_conflict_do_update(index_elements=keys, set_=changes))
