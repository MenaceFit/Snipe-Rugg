"""The Discord bot, with everything behind it: the radar on EVM chains, and on Solana
the live tracking of wallets and launches, creators' records, the graph of who
funds whom, and the paper strategy.

Only ever builds execution/paper.py's PaperExecutionProvider: nothing here can
spend money or sign anything (docs/ARCHITECTURE.md, "Safety posture").

Needs DISCORD_TOKEN and DISCORD_ALERT_CHANNEL_ID (see .env.example):

    snipe-rugg bot
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial

import discord
import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from snipe_rugg.backtest.service import BacktestService
from snipe_rugg.chains.network import Network
from snipe_rugg.chains.registry import USER_CHAINS_FILE, Registry
from snipe_rugg.config import Settings, get_settings, solana_request_rate
from snipe_rugg.core.dedup import InMemoryDeduplicator
from snipe_rugg.core.event_bus import EventBus
from snipe_rugg.core.topics import TOPIC_NEW_TRADE
from snipe_rugg.db.base import create_session_factory, open_database
from snipe_rugg.db.repository import WalletRepository
from snipe_rugg.dev.service import DevMonitorService
from snipe_rugg.discord_bot.alert_sink import DiscordAlertSink
from snipe_rugg.discord_bot.bot import build_bot
from snipe_rugg.discord_bot.services import (
    BacktestCommandService,
    DevCommandService,
    GraphCommandService,
    StrategyCommandService,
    TraderCommandService,
    WalletCommandService,
    WatchlistCommandService,
)
from snipe_rugg.discovery.dexscreener import DexScreenerClient
from snipe_rugg.discovery.trending import prices_in_sol
from snipe_rugg.graph.service import GraphService
from snipe_rugg.ingestion.gap_recovery import GapRecoveryService
from snipe_rugg.ingestion.pipeline import TOPIC_NORMALIZED_EVENT, IngestionPipeline
from snipe_rugg.launchpad.monitor import LaunchMonitor
from snipe_rugg.providers.base import StreamingProvider
from snipe_rugg.providers.errors import ProviderError
from snipe_rugg.providers.helius_ws import HeliusWebSocketProvider
from snipe_rugg.providers.manager import ProviderManager
from snipe_rugg.providers.rpc_http import SolanaRpcHttpClient
from snipe_rugg.providers.solana_ws import SolanaWebSocketProvider
from snipe_rugg.radar.answers import Answers, Refused
from snipe_rugg.radar.autopilot import Autopilot, AutopilotSettings, keep_going
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import RadarStore
from snipe_rugg.radar.watch import WatchSettings
from snipe_rugg.strategy.engine import StrategyEngine
from snipe_rugg.strategy.models import StrategyConfig
from snipe_rugg.tracking.keys import token_subscription_key, wallet_subscription_key
from snipe_rugg.tracking.token_tracker import TokenTracker
from snipe_rugg.tracking.wallet_tracker import WalletTracker
from snipe_rugg.traders.service import TraderAnalysisService

logger = logging.getLogger("snipe_rugg.bot_main")


async def run() -> None:
    settings = get_settings()
    if not settings.discord_token:
        raise Refused("DISCORD_TOKEN is missing from the .env file: the README tells how to get one.")
    if not settings.discord_alert_channel_id:
        raise Refused("DISCORD_ALERT_CHANNEL_ID is missing from the .env file: the number of the channel to write in.")

    async with open_database(settings.database_url) as engine, Network() as network:
        await _run(settings, settings.discord_alert_channel_id, create_session_factory(engine), network)


async def _run(settings: Settings, channel_id: int, session_factory: async_sessionmaker[AsyncSession], network: Network) -> None:
    providers: list[StreamingProvider] = [SolanaWebSocketProvider(settings.solana_rpc_ws)]
    if settings.helius_api_key:
        providers.append(HeliusWebSocketProvider(settings.helius_api_key))
    manager = ProviderManager(providers)

    rpc = SolanaRpcHttpClient(settings.solana_rpc_http, max_rps=solana_request_rate(settings))
    bus = EventBus()
    pipeline = IngestionPipeline(deduplicator=InMemoryDeduplicator(), event_bus=bus)
    gap_recovery = GapRecoveryService(rpc, pipeline)

    radar = Radar(network, Registry.load(USER_CHAINS_FILE), RadarStore(session_factory), chains_file=USER_CHAINS_FILE)

    dev_monitor = DevMonitorService(session_factory)
    strategy_config = StrategyConfig()
    dexscreener_client = DexScreenerClient()
    trader_analysis_service = TraderAnalysisService(
        rpc=rpc, session_factory=session_factory, quote_prices=partial(prices_in_sol, dexscreener_client)
    )
    bot = build_bot(
        wallet_service=WalletCommandService(
            session_factory=session_factory, provider=manager, on_wallet_streamed=gap_recovery.set_starting_point
        ),
        watchlist_service=WatchlistCommandService(session_factory=session_factory),
        dev_service=DevCommandService(dev_monitor=dev_monitor),
        graph_service=GraphCommandService(graph_service=GraphService(session_factory)),
        strategy_service=StrategyCommandService(session_factory=session_factory, config=strategy_config),
        backtest_service=BacktestCommandService(backtest_service=BacktestService(session_factory)),
        trader_service=TraderCommandService(dexscreener_client=dexscreener_client, analysis_service=trader_analysis_service),
        radar=Answers(radar, progress=_note),
        background=lambda: keep_going(_radar_work(radar, alert_sink, settings)),
    )
    alert_sink = DiscordAlertSink(bot, channel_id=channel_id)
    wallet_tracker = WalletTracker(
        rpc=rpc,
        provider=manager,
        session_factory=session_factory,
        alert_sink=alert_sink,
        dev_monitor=dev_monitor,
        bus=bus,
    )
    token_tracker = TokenTracker(
        rpc=rpc, session_factory=session_factory, alert_sink=alert_sink, dev_monitor=dev_monitor
    )
    launch_monitor = LaunchMonitor(
        rpc=rpc, provider=manager, session_factory=session_factory, alert_sink=alert_sink, dev_monitor=dev_monitor
    )
    strategy_engine = StrategyEngine(session_factory=session_factory, dev_monitor=dev_monitor, config=strategy_config)
    bus.subscribe(TOPIC_NORMALIZED_EVENT, gap_recovery.handle_normalized_event)
    bus.subscribe(TOPIC_NORMALIZED_EVENT, wallet_tracker.handle_normalized_event)
    bus.subscribe(TOPIC_NORMALIZED_EVENT, token_tracker.handle_normalized_event)
    bus.subscribe(TOPIC_NORMALIZED_EVENT, launch_monitor.handle_normalized_event)
    bus.subscribe(TOPIC_NEW_TRADE, strategy_engine.handle_trade)

    async def on_reconnect(_: StreamingProvider) -> None:
        async with session_factory() as session:
            active = await WalletRepository(session).list_streamed_wallets()
        if active:
            await gap_recovery.recover([w.address for w in active])

    manager.set_event_handler(pipeline.handle_raw_message)
    manager.add_reconnect_listener(on_reconnect)

    await pipeline.start()
    await manager.start()

    if settings.launch_feed:
        await launch_monitor.subscribe()

    async with session_factory() as session:
        repo = WalletRepository(session)
        wallets = await repo.list_streamed_wallets()
        tokens = await repo.list_tokens_awaiting_graduation()
    for wallet in wallets:
        await manager.subscribe_logs(mentions=[wallet.address], key=wallet_subscription_key(wallet.address))
    for token in tokens:
        await manager.subscribe_logs(mentions=[token.mint], key=token_subscription_key(token.mint))
    first_contact = asyncio.create_task(_first_contact(rpc, gap_recovery, [w.address for w in wallets]))
    logger.info(
        "resumed_tracking", extra={"fields": {"wallet_count": len(wallets), "token_count": len(tokens)}}
    )

    try:
        await bot.start(settings.discord_token)
    except discord.LoginFailure:
        raise Refused("Discord refuses DISCORD_TOKEN: copy it again from the developer portal, page Bot.") from None
    finally:
        first_contact.cancel()
        await pipeline.stop()
        await manager.stop()
        await rpc.stop()
        await dexscreener_client.aclose()


async def _first_contact(rpc: SolanaRpcHttpClient, gap_recovery: GapRecoveryService, wallets: list[str]) -> None:
    """A Solana node that doesn't answer right now must not keep the bot from starting."""
    try:
        await rpc.start()
    except (httpx.HTTPError, ProviderError) as exc:
        logger.error("solana_node_unreachable", extra={"fields": {"error": type(exc).__name__}})
    # Where to resume from if the connection drops before a wallet's first live event.
    await gap_recovery.recover(wallets)


def _radar_work(radar: Radar, sink: DiscordAlertSink, settings: Settings) -> Callable[[], Awaitable[None]]:
    watching = WatchSettings(major_chains=settings.radar_major_chains, only_strong=settings.radar_only_agreed)
    if not settings.radar_autopilot:
        return radar.watch(sink.send_alert, watching, report=_note).run
    rhythm = AutopilotSettings(settings.radar_chains, settings.radar_every_hours, follow=settings.radar_follow)
    return Autopilot(radar, sink.send_alert, rhythm, watching, report=_note).run


def _note(news: str) -> None:
    logger.info("radar", extra={"fields": {"news": news}})
