"""Watches known tokens for graduation from Pump.fun to PumpSwap (spec section 60),
from two streams: the token's own (subscribed by WalletTracker for tokens a
tracked wallet launched) and, when enabled, the platform-wide launch feed.

A graduation is one transaction holding Pump.fun's Migrate instruction, which the
notification's logs already show, so the token's ordinary trades are never fetched.
"""
from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from snipe_rugg.alerts.sink import AlertSink
from snipe_rugg.core.clock import utc_now
from snipe_rugg.core.events import NormalizedChainEvent, SubscriptionKind
from snipe_rugg.db.repository import WalletRepository
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from snipe_rugg.dev.alerts import refresh_and_maybe_alert
from snipe_rugg.dev.service import DevMonitorService
from snipe_rugg.launchpad.detector import graduated_mint
from snipe_rugg.launchpad.instructions import is_pump_fun_graduation
from snipe_rugg.launchpad.models import LaunchpadStatus
from snipe_rugg.providers.base import TransactionProvider
from snipe_rugg.providers.rpc_http import fetch_transaction
from snipe_rugg.tracking.keys import LAUNCH_FIREHOSE_KEY, token_mint_from_key

logger = logging.getLogger(__name__)


class TokenTracker:
    def __init__(
        self,
        *,
        rpc: TransactionProvider,
        session_factory: async_sessionmaker[AsyncSession],
        alert_sink: AlertSink,
        dev_monitor: DevMonitorService,
        fetch_delay: float = 0.4,
    ) -> None:
        self._rpc = rpc
        self._fetch_delay = fetch_delay
        self._session_factory = session_factory
        self._alert_sink = alert_sink
        self._dev_monitor = dev_monitor
        self._decoder = TransactionDecoder()

    async def handle_normalized_event(self, event: NormalizedChainEvent) -> None:
        if event.kind is not SubscriptionKind.LOGS or not event.signature or event.err is not None:
            return
        watched = token_mint_from_key(event.subscription_key)
        if watched is None and event.subscription_key != LAUNCH_FIREHOSE_KEY:
            return
        if event.logs is not None and not is_pump_fun_graduation(event.logs):
            return

        raw_tx = await fetch_transaction(self._rpc, event.signature, delay=self._fetch_delay)
        event.latency.decoded_at = utc_now()
        if raw_tx is None:
            logger.warning("transaction_not_found", extra={"fields": {"signature": event.signature}})
            return
        decoded = self._decoder.decode(raw_tx)
        mint = graduated_mint(decoded)
        event.latency.classified_at = utc_now()
        if mint is None or (watched is not None and watched != mint):
            return

        wallet = None
        async with self._session_factory() as session:
            repo = WalletRepository(session)
            token = await repo.get_token(mint)
            if token is None or token.status == LaunchpadStatus.GRADUATED.value:
                return

            graduated_token = await repo.mark_graduated(
                mint, slot=decoded.slot, block_time=decoded.block_time, signature=decoded.signature
            )
            if graduated_token is not None:
                wallet = await repo.get_wallet(graduated_token.creator_address)
            event.latency.persisted_at = utc_now()
            await session.commit()

        if graduated_token is None:
            return

        # Graduation moves this creator's graduation_rate / avg_seconds_to_graduation
        # for real, so their profile is worth re-checking even when the alert
        # itself is suppressed below (same watch-vs-alert split as elsewhere).
        await refresh_and_maybe_alert(
            dev_monitor=self._dev_monitor,
            alert_sink=self._alert_sink,
            session_factory=self._session_factory,
            creator_address=graduated_token.creator_address,
            latency=event.latency,
        )

        if wallet is not None and not wallet.alert_launches:
            return
        if wallet is None and watched is None:
            return  # seen on the platform-wide feed only: recorded, but nobody follows this creator

        message_id = await self._alert_sink.send_graduation(token=graduated_token, wallet=wallet, latency=event.latency)
        event.latency.alerted_at = utc_now()
        async with self._session_factory() as session:
            await WalletRepository(session).record_alert(
                wallet_address=graduated_token.creator_address,
                signature=event.signature or "",
                event_type="GRADUATED",
                discord_message_id=message_id,
                total_latency_ms=event.latency.total_latency_ms,
            )
            await session.commit()
        logger.info(
            "graduation_detected",
            extra={
                "fields": {
                    "mint": mint,
                    "signature": event.signature,
                    "total_latency_ms": event.latency.total_latency_ms,
                }
            },
        )
