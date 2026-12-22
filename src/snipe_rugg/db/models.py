"""SQLAlchemy models for wallet and token tracking (spec section 70, Phase 2-3
subset). Only the tables built so far: tracked_wallets, wallet_groups,
wallet_group_members, token_trades, wallet_activity, alerts, tokens.
Everything else in spec section 70 (launches, creators, creator_clusters,
strategy_signals, paper_trades, positions, portfolio_snapshots, known_entities,
api_sources) belongs to a later phase and is added when that phase actually
needs it.
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Float, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from snipe_rugg.core.clock import utc_now
from snipe_rugg.db.base import Base
from snipe_rugg.db.types import ExactNumeric, UTCDateTime
from snipe_rugg.launchpad.models import LaunchpadStatus


class WalletStatus(str, enum.Enum):
    ACTIVE = "active"
    PAUSED = "paused"


class WalletSource(str, enum.Enum):
    """How a wallet ended up in tracked_wallets: explicitly via /wallet add, or
    auto-discovered because it created a token we saw (spec section 20-37's dev
    monitor needs a creator's *future* activity, not just the one launch tx that
    first revealed them — see tracking/wallet_tracker.py)."""

    MANUAL = "manual"
    AUTO_DEV = "auto_dev"


def _new_id() -> str:
    return uuid.uuid4().hex


class TrackedWallet(Base):
    __tablename__ = "tracked_wallets"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    address: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=WalletStatus.ACTIVE.value)
    source: Mapped[str] = mapped_column(String(16), default=WalletSource.MANUAL.value)

    alert_buys: Mapped[bool] = mapped_column(Boolean, default=True)
    alert_sells: Mapped[bool] = mapped_column(Boolean, default=True)
    alert_transfers: Mapped[bool] = mapped_column(Boolean, default=False)
    alert_launches: Mapped[bool] = mapped_column(Boolean, default=True)
    min_alert_sol: Mapped[Decimal | None] = mapped_column(ExactNumeric(20, 9), nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)

    group_memberships: Mapped[list[WalletGroupMember]] = relationship(
        back_populates="wallet", cascade="all, delete-orphan"
    )


class WalletGroup(Base):
    __tablename__ = "wallet_groups"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)

    memberships: Mapped[list[WalletGroupMember]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )


class WalletGroupMember(Base):
    __tablename__ = "wallet_group_members"
    __table_args__ = (UniqueConstraint("group_id", "wallet_id", name="uq_group_wallet"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    group_id: Mapped[str] = mapped_column(ForeignKey("wallet_groups.id"))
    wallet_id: Mapped[str] = mapped_column(ForeignKey("tracked_wallets.id"))

    group: Mapped[WalletGroup] = relationship(back_populates="memberships")
    wallet: Mapped[TrackedWallet] = relationship(back_populates="group_memberships")


class TokenTrade(Base):
    __tablename__ = "token_trades"
    __table_args__ = (UniqueConstraint("signature", "wallet_address", name="uq_trade_signature_wallet"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    wallet_address: Mapped[str] = mapped_column(String(64), index=True)
    signature: Mapped[str] = mapped_column(String(128), index=True)
    side: Mapped[str] = mapped_column(String(16))
    token_in: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_out: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_in: Mapped[Decimal | None] = mapped_column(ExactNumeric(38, 18), nullable=True)
    amount_out: Mapped[Decimal | None] = mapped_column(ExactNumeric(38, 18), nullable=True)
    program: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confidence: Mapped[str] = mapped_column(String(16))
    slot: Mapped[int] = mapped_column()
    block_time: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class WalletActivity(Base):
    __tablename__ = "wallet_activity"
    __table_args__ = (
        UniqueConstraint("signature", "wallet_address", "ordinal", name="uq_activity_signature_wallet_ordinal"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    wallet_address: Mapped[str] = mapped_column(String(64), index=True)
    signature: Mapped[str] = mapped_column(String(128), index=True)
    ordinal: Mapped[int] = mapped_column(default=0)
    """Position among this wallet's events in the transaction: one transaction
    routinely holds several events of the same type (e.g. two accounts closed)."""
    event_type: Mapped[str] = mapped_column(String(32))
    mint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount: Mapped[Decimal | None] = mapped_column(ExactNumeric(38, 18), nullable=True)
    counterparty: Mapped[str | None] = mapped_column(String(64), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    slot: Mapped[int] = mapped_column()
    block_time: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    wallet_address: Mapped[str] = mapped_column(String(64), index=True)
    signature: Mapped[str] = mapped_column(String(128), index=True)
    event_type: Mapped[str] = mapped_column(String(32))
    channel_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    discord_message_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    total_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class Token(Base):
    __tablename__ = "tokens"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    mint: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    creator_address: Mapped[str] = mapped_column(String(64), index=True)
    launchpad: Mapped[str] = mapped_column(String(32))
    pair: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=LaunchpadStatus.BONDING_CURVE.value)

    first_seen_slot: Mapped[int] = mapped_column()
    first_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    graduated_slot: Mapped[int | None] = mapped_column(nullable=True)
    graduated_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    graduated_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class DevRiskSignal(Base):
    """One detected repeated-behavior pattern for a creator address (spec
    section 20-37, 56-59, 84). Upserted per (creator_address, pattern_type) so
    re-detection updates evidence in place instead of piling up duplicate rows
    — see dev/service.py. `severity`/`evidence` always reflect the most recent
    real computation; this table never stores a fabricated or carried-over
    number."""

    __tablename__ = "dev_risk_signals"
    __table_args__ = (UniqueConstraint("creator_address", "pattern_type", name="uq_dev_signal_creator_pattern"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    creator_address: Mapped[str] = mapped_column(String(64), index=True)
    pattern_type: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16))
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    first_detected_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class PaperPositionStatus(str, enum.Enum):
    OPEN = "open"
    CLOSED = "closed"


class PaperPosition(Base):
    """A simulated position (spec section 38-39, 54-55, 88, 119-140). Entry
    and exit prices are always the real observed price of an actual on-chain
    trade (see strategy/engine.py) — never a fabricated quote. MODE=PAPER is
    the only mode that exists through this phase; nothing writes to this
    table from anywhere but the paper strategy engine."""

    __tablename__ = "paper_positions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_new_id)
    mint: Mapped[str] = mapped_column(String(64), index=True)
    creator_address: Mapped[str] = mapped_column(String(64), index=True)
    followed_wallet: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default=PaperPositionStatus.OPEN.value, index=True)

    entry_signature: Mapped[str] = mapped_column(String(128))
    entry_slot: Mapped[int] = mapped_column()
    entry_block_time: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    entry_sol_amount: Mapped[Decimal] = mapped_column(ExactNumeric(38, 18))
    entry_token_amount: Mapped[Decimal] = mapped_column(ExactNumeric(38, 18))
    entry_price_sol: Mapped[Decimal] = mapped_column(ExactNumeric(38, 18))

    exit_signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    exit_slot: Mapped[int | None] = mapped_column(nullable=True)
    exit_block_time: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    exit_price_sol: Mapped[Decimal | None] = mapped_column(ExactNumeric(38, 18), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    realized_pnl_sol: Mapped[Decimal | None] = mapped_column(ExactNumeric(38, 18), nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
