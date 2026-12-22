"""CRUD for tracked wallets/groups and event persistence — the layer Discord
commands and the wallet tracker service both go through, so neither touches a
SQLAlchemy session directly."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from snipe_rugg.core.clock import utc_now
from snipe_rugg.db.models import (
    Alert,
    DevRiskSignal,
    PaperPosition,
    PaperPositionStatus,
    Token,
    TokenTrade,
    TrackedWallet,
    WalletActivity,
    WalletGroup,
    WalletGroupMember,
    WalletSource,
    WalletStatus,
)
from snipe_rugg.decoder.models import NormalizedActivity, NormalizedTrade
from snipe_rugg.launchpad.models import LaunchEvent, LaunchpadStatus


MAX_AUTOMATIC_WALLETS = 100


class WalletAlreadyTracked(Exception):
    pass


class WalletNotFound(Exception):
    pass


class GroupAlreadyExists(Exception):
    pass


class GroupNotFound(Exception):
    pass


class WalletRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_wallet(self, address: str, *, name: str | None = None) -> TrackedWallet:
        if await self.get_wallet(address) is not None:
            raise WalletAlreadyTracked(address)
        wallet = TrackedWallet(address=address, name=name, status=WalletStatus.ACTIVE.value)
        self._session.add(wallet)
        await self._session.flush()
        return wallet

    async def get_or_create_dev_wallet(self, address: str) -> tuple[TrackedWallet, bool]:
        """Idempotent auto-tracking for a launch's creator address (spec section
        20-37): unlike add_wallet, never raises on an existing row — a dev may
        already be manually tracked, in which case their existing preferences are
        left untouched. A freshly auto-discovered dev defaults to alert_buys/
        alert_sells/alert_transfers off (their routine trading isn't something the
        user asked to be paged for) but alert_launches on, since a further launch
        from a known dev is exactly what this phase exists to catch. Returns
        (wallet, created)."""
        existing = await self.get_wallet(address)
        if existing is not None:
            return existing, False
        wallet = TrackedWallet(
            address=address,
            status=WalletStatus.ACTIVE.value,
            source=WalletSource.AUTO_DEV.value,
            alert_buys=False,
            alert_sells=False,
            alert_transfers=False,
            alert_launches=True,
        )
        self._session.add(wallet)
        await self._session.flush()
        return wallet, True

    async def get_wallet(self, address: str) -> TrackedWallet | None:
        result = await self._session.execute(select(TrackedWallet).where(TrackedWallet.address == address))
        return result.scalar_one_or_none()

    async def remove_wallet(self, address: str) -> None:
        wallet = await self.get_wallet(address)
        if wallet is None:
            raise WalletNotFound(address)
        await self._session.delete(wallet)
        await self._session.flush()

    async def list_wallets(self) -> list[TrackedWallet]:
        result = await self._session.execute(select(TrackedWallet).order_by(TrackedWallet.created_at))
        return list(result.scalars().all())

    async def list_active_wallets(self) -> list[TrackedWallet]:
        result = await self._session.execute(
            select(TrackedWallet).where(TrackedWallet.status == WalletStatus.ACTIVE.value)
        )
        return list(result.scalars().all())

    async def list_streamed_wallets(self, *, max_automatic: int = MAX_AUTOMATIC_WALLETS) -> list[TrackedWallet]:
        """Every wallet somebody chose to track, then the most recent automatically
        discovered ones: each costs a live subscription."""
        active = select(TrackedWallet).where(TrackedWallet.status == WalletStatus.ACTIVE.value)
        automatic = TrackedWallet.source == WalletSource.AUTO_DEV.value
        chosen = await self._session.execute(active.where(~automatic).order_by(TrackedWallet.created_at))
        found = await self._session.execute(
            active.where(automatic).order_by(TrackedWallet.created_at.desc()).limit(max_automatic)
        )
        return [*chosen.scalars().all(), *found.scalars().all()]

    async def count_automatic_wallets(self) -> int:
        count = await self._session.scalar(
            select(func.count()).select_from(TrackedWallet).where(
                TrackedWallet.source == WalletSource.AUTO_DEV.value, TrackedWallet.status == WalletStatus.ACTIVE.value
            )
        )
        return count or 0

    async def set_status(self, address: str, status: WalletStatus) -> TrackedWallet:
        wallet = await self.get_wallet(address)
        if wallet is None:
            raise WalletNotFound(address)
        wallet.status = status.value
        await self._session.flush()
        return wallet

    async def create_group(self, name: str) -> WalletGroup:
        if await self.get_group(name) is not None:
            raise GroupAlreadyExists(name)
        group = WalletGroup(name=name)
        self._session.add(group)
        await self._session.flush()
        return group

    async def get_group(self, name: str) -> WalletGroup | None:
        result = await self._session.execute(select(WalletGroup).where(WalletGroup.name == name))
        return result.scalar_one_or_none()

    async def add_wallet_to_group(self, group_name: str, address: str) -> WalletGroupMember:
        group = await self.get_group(group_name)
        if group is None:
            raise GroupNotFound(group_name)
        wallet = await self.get_wallet(address)
        if wallet is None:
            raise WalletNotFound(address)
        member = WalletGroupMember(group_id=group.id, wallet_id=wallet.id)
        self._session.add(member)
        await self._session.flush()
        return member

    async def list_group_wallets(self, group_name: str) -> list[TrackedWallet]:
        group = await self.get_group(group_name)
        if group is None:
            raise GroupNotFound(group_name)
        result = await self._session.execute(
            select(TrackedWallet)
            .join(WalletGroupMember, WalletGroupMember.wallet_id == TrackedWallet.id)
            .where(WalletGroupMember.group_id == group.id)
        )
        return list(result.scalars().all())

    async def record_trade(self, trade: NormalizedTrade) -> TokenTrade:
        row = TokenTrade(
            wallet_address=trade.wallet,
            signature=trade.signature,
            side=trade.side.value,
            token_in=trade.token_in,
            token_out=trade.token_out,
            amount_in=trade.amount_in,
            amount_out=trade.amount_out,
            program=trade.program,
            confidence=trade.confidence,
            slot=trade.slot,
            block_time=trade.block_time,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def record_events(
        self, events: Sequence[NormalizedTrade | NormalizedActivity]
    ) -> list[NormalizedTrade | NormalizedActivity]:
        """Store everything one wallet did in one transaction. Returns the events,
        or nothing if that transaction was already stored: gap recovery and
        provider redelivery both replay transactions, and a replay must neither
        duplicate rows nor alert again. The rows are committed together, so
        finding any of them means finding all of them."""
        if not events:
            return []
        if await self._has_transaction(events[0].signature, events[0].wallet):
            return []
        for ordinal, event in enumerate(events):
            if isinstance(event, NormalizedTrade):
                await self.record_trade(event)
            else:
                await self.record_activity(event, ordinal=ordinal)
        return list(events)

    async def _has_transaction(self, signature: str, wallet: str) -> bool:
        for table in (TokenTrade, WalletActivity):
            found = await self._session.execute(
                select(table.id).where(table.signature == signature, table.wallet_address == wallet).limit(1)
            )
            if found.first() is not None:
                return True
        return False

    async def record_activity(self, activity: NormalizedActivity, *, ordinal: int | None = None) -> WalletActivity:
        if ordinal is None:
            ordinal = await self._next_ordinal(activity.signature, activity.wallet)
        row = WalletActivity(
            ordinal=ordinal,
            wallet_address=activity.wallet,
            signature=activity.signature,
            event_type=activity.event_type.value,
            mint=activity.mint,
            amount=activity.amount,
            counterparty=activity.counterparty,
            details=activity.details,
            slot=activity.slot,
            block_time=activity.block_time,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def _next_ordinal(self, signature: str, wallet: str) -> int:
        highest = await self._session.scalar(
            select(func.max(WalletActivity.ordinal)).where(
                WalletActivity.signature == signature, WalletActivity.wallet_address == wallet
            )
        )
        return 0 if highest is None else highest + 1

    async def record_alert(
        self,
        *,
        wallet_address: str,
        signature: str,
        event_type: str,
        channel_id: str | None = None,
        discord_message_id: str | None = None,
        total_latency_ms: float | None = None,
    ) -> Alert:
        row = Alert(
            wallet_address=wallet_address,
            signature=signature,
            event_type=event_type,
            channel_id=channel_id,
            discord_message_id=discord_message_id,
            total_latency_ms=total_latency_ms,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def get_token(self, mint: str) -> Token | None:
        result = await self._session.execute(select(Token).where(Token.mint == mint))
        return result.scalar_one_or_none()

    async def record_token_launch(self, event: LaunchEvent) -> Token:
        await self.claim_token_launch(event)
        token = await self.get_token(event.mint)
        assert token is not None
        return token

    async def claim_token_launch(self, event: LaunchEvent) -> bool:
        """Record a launch. True only for the caller that recorded it first: the
        wallet stream and the launch feed can see the same one concurrently, and
        only one of them may announce it."""
        dialect = postgresql if self._session.get_bind().dialect.name == "postgresql" else sqlite
        statement = (
            dialect.insert(Token)
            .values(
                mint=event.mint,
                creator_address=event.creator,
                launchpad=event.launchpad,
                pair=event.pair,
                status=LaunchpadStatus.BONDING_CURVE.value,
                first_seen_slot=event.slot,
                first_seen_at=event.block_time,
            )
            .on_conflict_do_nothing(index_elements=["mint"])
            .returning(Token.id)
        )
        return (await self._session.execute(statement)).first() is not None

    async def has_graduated_token(self, creator_address: str) -> bool:
        found = await self._session.execute(
            select(Token.id)
            .where(Token.creator_address == creator_address, Token.status == LaunchpadStatus.GRADUATED.value)
            .limit(1)
        )
        return found.first() is not None

    async def list_tokens_awaiting_graduation(self, *, max_age: timedelta = timedelta(days=7)) -> list[Token]:
        """Recent tokens launched by a tracked wallet; most tokens never graduate,
        and one that hasn't within days practically never will."""
        result = await self._session.execute(
            select(Token)
            .join(TrackedWallet, TrackedWallet.address == Token.creator_address)
            .where(
                TrackedWallet.status == WalletStatus.ACTIVE.value,
                Token.status != LaunchpadStatus.GRADUATED.value,
                Token.created_at >= utc_now() - max_age,
            )
        )
        return list(result.scalars().all())

    async def mark_graduated(
        self, mint: str, *, slot: int, block_time: datetime | None, signature: str | None = None
    ) -> Token | None:
        token = await self.get_token(mint)
        if token is None:
            return None
        token.status = LaunchpadStatus.GRADUATED.value
        token.graduated_slot = slot
        token.graduated_at = block_time
        token.graduated_signature = signature
        await self._session.flush()
        return token

    async def list_tokens_by_creator(self, creator_address: str) -> list[Token]:
        result = await self._session.execute(
            select(Token).where(Token.creator_address == creator_address).order_by(Token.first_seen_slot)
        )
        return list(result.scalars().all())

    async def list_all_tokens(self) -> list[Token]:
        """Every launched token, for backtest/replay.py to source a
        chronological event feed from — not used on any hot path."""
        result = await self._session.execute(select(Token).order_by(Token.first_seen_slot))
        return list(result.scalars().all())

    async def list_all_trades(self) -> list[TokenTrade]:
        """Every recorded trade, for backtest/replay.py — see list_all_tokens."""
        result = await self._session.execute(select(TokenTrade).order_by(TokenTrade.slot))
        return list(result.scalars().all())

    async def list_trades_for_wallet(self, wallet_address: str) -> list[TokenTrade]:
        result = await self._session.execute(
            select(TokenTrade).where(TokenTrade.wallet_address == wallet_address).order_by(TokenTrade.slot)
        )
        return list(result.scalars().all())

    async def list_activity_for_wallet(self, wallet_address: str) -> list[WalletActivity]:
        result = await self._session.execute(
            select(WalletActivity).where(WalletActivity.wallet_address == wallet_address).order_by(WalletActivity.slot)
        )
        return list(result.scalars().all())

    async def get_dev_risk_signal(self, creator_address: str, pattern_type: str) -> DevRiskSignal | None:
        result = await self._session.execute(
            select(DevRiskSignal).where(
                DevRiskSignal.creator_address == creator_address, DevRiskSignal.pattern_type == pattern_type
            )
        )
        return result.scalar_one_or_none()

    async def list_dev_risk_signals(self, creator_address: str) -> list[DevRiskSignal]:
        result = await self._session.execute(
            select(DevRiskSignal).where(DevRiskSignal.creator_address == creator_address)
        )
        return list(result.scalars().all())

    async def upsert_dev_risk_signal(
        self, *, creator_address: str, pattern_type: str, severity: str, evidence: dict
    ) -> tuple[DevRiskSignal, bool]:
        """Insert or update the one row for (creator_address, pattern_type).
        Returns (row, escalated) where escalated is True the first time this
        pattern is seen for this creator, or when severity increases relative to
        what was previously stored — the signal WalletTracker/TokenTracker use to
        decide whether a fresh alert is warranted, so re-detecting the same
        standing MEDIUM pattern on every subsequent launch doesn't spam Discord."""
        existing = await self.get_dev_risk_signal(creator_address, pattern_type)
        severity_rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
        if existing is None:
            row = DevRiskSignal(
                creator_address=creator_address, pattern_type=pattern_type, severity=severity, evidence=evidence
            )
            self._session.add(row)
            await self._session.flush()
            return row, True
        escalated = severity_rank.get(severity, 0) > severity_rank.get(existing.severity, 0)
        existing.severity = severity
        existing.evidence = evidence
        existing.updated_at = utc_now()
        await self._session.flush()
        return existing, escalated

    async def delete_dev_risk_signal(self, creator_address: str, pattern_type: str) -> None:
        existing = await self.get_dev_risk_signal(creator_address, pattern_type)
        if existing is not None:
            await self._session.delete(existing)
            await self._session.flush()

    async def get_open_position(self, mint: str) -> PaperPosition | None:
        result = await self._session.execute(
            select(PaperPosition).where(PaperPosition.mint == mint, PaperPosition.status == PaperPositionStatus.OPEN.value)
        )
        return result.scalar_one_or_none()

    async def count_open_positions(self) -> int:
        result = await self._session.execute(
            select(PaperPosition).where(PaperPosition.status == PaperPositionStatus.OPEN.value)
        )
        return len(result.scalars().all())

    async def list_open_positions(self) -> list[PaperPosition]:
        result = await self._session.execute(
            select(PaperPosition)
            .where(PaperPosition.status == PaperPositionStatus.OPEN.value)
            .order_by(PaperPosition.created_at)
        )
        return list(result.scalars().all())

    async def list_closed_positions(self) -> list[PaperPosition]:
        result = await self._session.execute(
            select(PaperPosition)
            .where(PaperPosition.status == PaperPositionStatus.CLOSED.value)
            .order_by(PaperPosition.created_at)
        )
        return list(result.scalars().all())

    async def open_paper_position(
        self,
        *,
        mint: str,
        creator_address: str,
        followed_wallet: str,
        entry_signature: str,
        entry_slot: int,
        entry_block_time: datetime | None,
        entry_sol_amount: Decimal,
        entry_token_amount: Decimal,
        entry_price_sol: Decimal,
    ) -> PaperPosition:
        row = PaperPosition(
            mint=mint,
            creator_address=creator_address,
            followed_wallet=followed_wallet,
            status=PaperPositionStatus.OPEN.value,
            entry_signature=entry_signature,
            entry_slot=entry_slot,
            entry_block_time=entry_block_time,
            entry_sol_amount=entry_sol_amount,
            entry_token_amount=entry_token_amount,
            entry_price_sol=entry_price_sol,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def close_paper_position(
        self,
        position_id: str,
        *,
        exit_signature: str,
        exit_slot: int,
        exit_block_time: datetime | None,
        exit_price_sol: Decimal,
        exit_reason: str,
        realized_pnl_sol: Decimal,
    ) -> PaperPosition | None:
        result = await self._session.execute(select(PaperPosition).where(PaperPosition.id == position_id))
        position = result.scalar_one_or_none()
        if position is None:
            return None
        position.status = PaperPositionStatus.CLOSED.value
        position.exit_signature = exit_signature
        position.exit_slot = exit_slot
        position.exit_block_time = exit_block_time
        position.exit_price_sol = exit_price_sol
        position.exit_reason = exit_reason
        position.realized_pnl_sol = realized_pnl_sol
        await self._session.flush()
        return position
