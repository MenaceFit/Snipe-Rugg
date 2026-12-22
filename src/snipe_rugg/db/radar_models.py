"""Tables of the runner radar: what each scan found, who is followed, what was
alerted. Everything is keyed by chain id and address, so scanning a period again
refreshes its rows instead of adding to them."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from snipe_rugg.core.clock import utc_now
from snipe_rugg.db.base import Base
from snipe_rugg.db.types import UTCDateTime

_ADDRESS = String(42)


class RadarScan(Base):
    __tablename__ = "radar_scans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chain_id: Mapped[int] = mapped_column(BigInteger, index=True)
    chain: Mapped[str] = mapped_column(String(64))
    period_start: Mapped[datetime] = mapped_column(UTCDateTime())
    period_end: Mapped[datetime] = mapped_column(UTCDateTime())
    runners: Mapped[int] = mapped_column(Integer)
    early_buyers: Mapped[int] = mapped_column(Integer)
    finished_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class RadarRunner(Base):
    __tablename__ = "radar_runners"

    chain_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    token: Mapped[str] = mapped_column(_ADDRESS, primary_key=True)
    chain: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(128))
    is_new: Mapped[bool] = mapped_column(Boolean)
    born_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    creator: Mapped[str | None] = mapped_column(_ADDRESS, nullable=True, index=True)
    multiple: Mapped[float] = mapped_column(Float)
    now_vs_peak: Mapped[float] = mapped_column(Float)
    peak_at: Mapped[datetime] = mapped_column(UTCDateTime())
    peak_value_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    """Traded while it was still early."""
    buyers: Mapped[int] = mapped_column(Integer)
    scanned_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class RadarHit(Base):
    """A wallet that bought a runner early."""

    __tablename__ = "radar_hits"
    __table_args__ = (Index("ix_radar_hits_wallet", "wallet"),)

    chain_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    token: Mapped[str] = mapped_column(_ADDRESS, primary_key=True)
    wallet: Mapped[str] = mapped_column(_ADDRESS, primary_key=True)
    bought_at: Mapped[datetime] = mapped_column(UTCDateTime())
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    multiple: Mapped[float] = mapped_column(Float)
    copy_multiple: Mapped[float] = mapped_column(Float)
    rank: Mapped[int] = mapped_column(Integer)
    seconds_after_first_trade: Mapped[int] = mapped_column(Integer)


class RadarWallet(Base):
    """What reading a wallet's whole record on one chain gave."""

    __tablename__ = "radar_wallets"

    chain_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    wallet: Mapped[str] = mapped_column(_ADDRESS, primary_key=True, index=True)
    since: Mapped[datetime] = mapped_column(UTCDateTime())
    transactions: Mapped[int] = mapped_column(Integer)
    too_busy: Mapped[bool] = mapped_column(Boolean)
    through_service: Mapped[bool] = mapped_column(Boolean)
    labels: Mapped[list[Any]] = mapped_column(JSON)
    reasons: Mapped[list[Any]] = mapped_column(JSON)
    scanned_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class RadarPosition(Base):
    """Everything a wallet did with one token, as last fully seen."""

    __tablename__ = "radar_positions"

    chain_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    wallet: Mapped[str] = mapped_column(_ADDRESS, primary_key=True, index=True)
    token: Mapped[str] = mapped_column(_ADDRESS, primary_key=True)
    buys: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    profit_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    won: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    """None: part of it happened out of sight."""
    first_trade: Mapped[datetime] = mapped_column(UTCDateTime())
    last_trade: Mapped[datetime] = mapped_column(UTCDateTime())


class RadarLink(Base):
    """Two wallets probably run by the same people."""

    __tablename__ = "radar_links"

    one: Mapped[str] = mapped_column(_ADDRESS, primary_key=True)
    two: Mapped[str] = mapped_column(_ADDRESS, primary_key=True, index=True)
    reasons: Mapped[list[Any]] = mapped_column(JSON)


class RadarFollow(Base):
    __tablename__ = "radar_follows"

    wallet: Mapped[str] = mapped_column(_ADDRESS, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(16))
    added_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class RadarAlert(Base):
    """An alert that was sent, and what the price did afterwards."""

    __tablename__ = "radar_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16))
    chain_id: Mapped[int] = mapped_column(BigInteger, index=True)
    chain: Mapped[str] = mapped_column(String(64))
    token: Mapped[str] = mapped_column(_ADDRESS)
    symbol: Mapped[str] = mapped_column(String(64))
    wallets: Mapped[list[Any]] = mapped_column(JSON)
    people: Mapped[int] = mapped_column(Integer)
    traded_at: Mapped[int] = mapped_column(BigInteger, index=True)
    block: Mapped[int] = mapped_column(BigInteger)
    safety: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pool: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    started: Mapped[int] = mapped_column(BigInteger, default=0)
    measured_block: Mapped[int] = mapped_column(BigInteger, default=0)
    last: Mapped[float] = mapped_column(Float, default=1.0)
    peak: Mapped[float] = mapped_column(Float, default=1.0)
    marks: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    finished: Mapped[bool] = mapped_column(Boolean, default=False)


class RadarPresence(Base):
    """How many transactions a followed wallet had sent on a chain when last looked at."""

    __tablename__ = "radar_presences"

    wallet: Mapped[str] = mapped_column(_ADDRESS, primary_key=True)
    chain_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    transactions: Mapped[int] = mapped_column(BigInteger)
