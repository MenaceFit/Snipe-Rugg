"""Network-wide Pump.fun launch monitoring (spec section 16-18, priority 1),
independent of whether the creator wallet was ever explicitly tracked.

WalletTracker only sees launches made *by a wallet you already track*; the point
here is discovering creators nobody added yet. logsSubscribe's `mentions` filter
takes exactly one address, but that address can be a *program*: one subscription
to Pump.fun itself carries every launch on the platform.

It also carries every trade on the platform: over 200 notifications per second,
of which roughly 1 in 200 is a launch. Everything else is discarded from the
notification's own logs, before any RPC call. The stream still costs a constant
flow of data, so it is off unless LAUNCH_FEED=true.

Launches are recorded for all creators (that history is what makes a dev profile
possible) but announced only when the creator is worth it: a wallet you track,
or someone whose earlier token made it to graduation.
"""
from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from snipe_rugg.alerts.sink import AlertSink
from snipe_rugg.core.clock import utc_now
from snipe_rugg.core.events import NormalizedChainEvent, SubscriptionKind
from snipe_rugg.db.models import TrackedWallet, WalletSource, WalletStatus
from snipe_rugg.db.repository import MAX_AUTOMATIC_WALLETS, WalletRepository
from snipe_rugg.decoder.constants import PUMP_FUN_PROGRAM
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from snipe_rugg.dev.alerts import refresh_and_maybe_alert
from snipe_rugg.dev.service import DevMonitorService
from snipe_rugg.launchpad.detector import detect_launch
from snipe_rugg.launchpad.instructions import is_pump_fun_launch
from snipe_rugg.launchpad.models import LaunchEvent
from snipe_rugg.providers.base import StreamingProvider, TransactionProvider
from snipe_rugg.providers.rpc_http import fetch_transaction
from snipe_rugg.tracking.keys import LAUNCH_FIREHOSE_KEY, wallet_subscription_key

logger = logging.getLogger(__name__)


class LaunchMonitor:
    def __init__(
        self,
        *,
        rpc: TransactionProvider,
        provider: StreamingProvider,
        session_factory: async_sessionmaker[AsyncSession],
        alert_sink: AlertSink,
        dev_monitor: DevMonitorService,
        fetch_delay: float = 0.4,
    ) -> None:
        self._rpc = rpc
        self._provider = provider
        self._session_factory = session_factory
        self._alert_sink = alert_sink
        self._dev_monitor = dev_monitor
        self._fetch_delay = fetch_delay
        self._decoder = TransactionDecoder()

    async def subscribe(self) -> None:
        await self._provider.subscribe_logs(mentions=[PUMP_FUN_PROGRAM], key=LAUNCH_FIREHOSE_KEY)

    async def handle_normalized_event(self, event: NormalizedChainEvent) -> None:
        if (
            event.kind is not SubscriptionKind.LOGS
            or event.subscription_key != LAUNCH_FIREHOSE_KEY
            or not event.signature
            or event.err is not None
            or (event.logs is not None and not is_pump_fun_launch(event.logs))
        ):
            return

        raw_tx = await fetch_transaction(self._rpc, event.signature, delay=self._fetch_delay)
        event.latency.decoded_at = utc_now()
        if raw_tx is None:
            logger.warning("transaction_not_found", extra={"fields": {"signature": event.signature}})
            return
        launch = detect_launch(self._decoder.decode(raw_tx))
        event.latency.classified_at = utc_now()
        if launch is None:
            return

        async with self._session_factory() as session:
            repo = WalletRepository(session)
            is_new = await repo.claim_token_launch(launch)
            wallet, newly_followed = await self._creator_worth_following(repo, launch.creator) if is_new else (None, False)
            event.latency.persisted_at = utc_now()
            await session.commit()

        if wallet is None:
            return
        if newly_followed:
            await self._provider.subscribe_logs(
                mentions=[launch.creator], key=wallet_subscription_key(launch.creator)
            )
        if wallet.alert_launches:
            await self._announce(wallet, launch, event)
        await refresh_and_maybe_alert(
            dev_monitor=self._dev_monitor,
            alert_sink=self._alert_sink,
            session_factory=self._session_factory,
            creator_address=launch.creator,
            latency=event.latency,
        )

    @staticmethod
    async def _creator_worth_following(repo: WalletRepository, creator: str) -> tuple[TrackedWallet | None, bool]:
        wallet = await repo.get_wallet(creator)
        if wallet is not None:
            followed = wallet.status == WalletStatus.ACTIVE.value and (
                wallet.source != WalletSource.AUTO_DEV.value or await repo.has_graduated_token(creator)
            )
            return (wallet if followed else None), False
        if not await repo.has_graduated_token(creator) or await repo.count_automatic_wallets() >= MAX_AUTOMATIC_WALLETS:
            return None, False
        return await repo.get_or_create_dev_wallet(creator)

    async def _announce(self, wallet: TrackedWallet, launch: LaunchEvent, event: NormalizedChainEvent) -> None:
        message_id = await self._alert_sink.send_launch(wallet=wallet, launch=launch, latency=event.latency)
        event.latency.alerted_at = utc_now()
        async with self._session_factory() as session:
            await WalletRepository(session).record_alert(
                wallet_address=launch.creator,
                signature=event.signature or "",
                event_type="TOKEN_CREATE",
                discord_message_id=message_id,
                total_latency_ms=event.latency.total_latency_ms,
            )
            await session.commit()
        logger.info(
            "launch_announced",
            extra={
                "fields": {
                    "creator": launch.creator,
                    "mint": launch.mint,
                    "signature": event.signature,
                    "total_latency_ms": event.latency.total_latency_ms,
                }
            },
        )
