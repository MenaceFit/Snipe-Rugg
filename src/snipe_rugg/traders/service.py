"""Orchestrates the top-trader / insider feature end to end: backfill this
token's recent trades, compute per-wallet stats, resolve the token's
creator, and correlate top traders' SOL funding sources against each other
and against the creator. One TokenAnalysisReport per mint is everything the
Discord command layer (traders/service.py's callers) needs to render.

Bounded, not "all time": every RPC lookup here goes through
traders/backfill.py's already-bounded functions, and creator resolution
(when this bot never tracked the token's own launch) is itself capped —
see _find_creator_via_rpc. WINDOW_NOTE is carried on every report so nothing
downstream can present this as a genuine all-time history by omission.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from snipe_rugg.db.repository import WalletRepository
from snipe_rugg.decoder.models import NormalizedTrade
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from snipe_rugg.launchpad.detector import detect_launch
from snipe_rugg.providers.base import TransactionProvider
from snipe_rugg.traders.backfill import (
    backfill_mint_trades,
    backfill_wallet_funders,
    fetch_transactions,
    is_hub,
)
from snipe_rugg.traders.insiders import InsiderSignal, build_funding_graph, detect_insider_signals
from snipe_rugg.traders.stats import TraderStats, compute_trader_stats

logger = logging.getLogger(__name__)

QuotePrices = Callable[[set[str]], Awaitable[dict[str, Decimal]]]
"""Current price in SOL of each quote token it knows."""

DEFAULT_TOP_N = 10
CREATOR_LOOKUP_PAGE_SIZE = 1000
MAX_CREATOR_LOOKUP_PAGES = 10
CREATION_CANDIDATES = 5  # a mint is created in its very first transactions

WINDOW_NOTE = (
    "Based on the most recent observed transactions per wallet/token within this "
    "lookup's bounds — not a complete all-time history."
)


class TokenAnalysisReport(BaseModel):
    mint: str
    creator: str | None
    creator_source: str  # "tracked" | "detected" | "unknown"
    trades_analyzed: int
    wallets_analyzed: int
    top_traders: list[TraderStats]
    insider_signals: list[InsiderSignal]
    window_note: str = WINDOW_NOTE


class TraderAnalysisService:
    def __init__(
        self,
        *,
        rpc: TransactionProvider,
        session_factory: async_sessionmaker[AsyncSession],
        top_n: int = DEFAULT_TOP_N,
        quote_prices: QuotePrices | None = None,
    ) -> None:
        self._rpc = rpc
        self._session_factory = session_factory
        self._top_n = top_n
        self._quote_prices = quote_prices

    async def analyze_mint(self, mint: str) -> TokenAnalysisReport:
        trades, (creator, creator_source) = await asyncio.gather(
            backfill_mint_trades(self._rpc, mint), self._resolve_creator(mint)
        )
        stats = compute_trader_stats(trades, mint, quote_prices_sol=await self._prices_for(trades, mint))
        stats.sort(key=lambda s: s.realized_pnl_sol, reverse=True)
        top = stats[: self._top_n]

        wallets = [trader.wallet for trader in top]
        related = [*wallets, *([creator] if creator is not None and creator not in wallets else [])]
        funders = await asyncio.gather(*(backfill_wallet_funders(self._rpc, wallet) for wallet in related))
        wallet_funders = await self._without_hubs(dict(zip(related, funders)))

        deliveries: dict[str, set[str]] = defaultdict(set)
        for trade in trades:
            if trade.delivered_to is not None:
                deliveries[trade.wallet].add(trade.delivered_to)
        signals = detect_insider_signals(
            build_funding_graph(wallet_funders), top_traders=wallets, creator=creator, deliveries=deliveries
        )

        return TokenAnalysisReport(
            mint=mint,
            creator=creator,
            creator_source=creator_source,
            trades_analyzed=len(trades),
            wallets_analyzed=len(stats),
            top_traders=top,
            insider_signals=signals,
        )

    async def _prices_for(self, trades: list[NormalizedTrade], mint: str) -> dict[str, Decimal]:
        quotes = {token for t in trades for token in (t.token_in, t.token_out) if token and token not in ("SOL", mint)}
        if not quotes or self._quote_prices is None:
            return {}
        try:
            return await self._quote_prices(quotes)
        except Exception:
            logger.warning("quote_prices_unavailable", exc_info=True)
            return {}

    async def _without_hubs(
        self,
        wallet_funders: dict[str, set[str]],
        *,
        is_hub: Callable[[TransactionProvider, str], Awaitable[bool]] = is_hub,
    ) -> dict[str, set[str]]:
        """Drop exchanges and services. Only a funder shared by several of these
        wallets can produce a signal, so only those need checking."""
        shared = [f for f, count in Counter(f for fs in wallet_funders.values() for f in fs).items() if count > 1]
        verdicts = await asyncio.gather(*(is_hub(self._rpc, funder) for funder in shared))
        hubs = {funder for funder, hub in zip(shared, verdicts) if hub}
        return {wallet: funders - hubs for wallet, funders in wallet_funders.items()}

    async def _resolve_creator(self, mint: str) -> tuple[str | None, str]:
        async with self._session_factory() as session:
            token = await WalletRepository(session).get_token(mint)
        if token is not None:
            return token.creator_address, "tracked"

        creator = await self._find_creator_via_rpc(mint)
        return creator, "detected" if creator is not None else "unknown"

    async def _find_creator_via_rpc(self, mint: str) -> str | None:
        """Best-effort fallback for a mint this bot never tracked through its own
        launch detector: page back to the start of the mint account's history (one
        call per 1000 transactions), then read only its first few transactions.
        Past MAX_CREATOR_LOOKUP_PAGES pages the creator is reported as unknown.
        """
        oldest: list[dict[str, Any]] = []
        for _ in range(MAX_CREATOR_LOOKUP_PAGES):
            before = oldest[-1]["signature"] if oldest else None
            page = await self._rpc.get_signatures_for_address(mint, before=before, limit=CREATOR_LOOKUP_PAGE_SIZE)
            oldest = [*oldest, *page][-CREATION_CANDIDATES:]
            if len(page) < CREATOR_LOOKUP_PAGE_SIZE:
                break
        else:
            return None

        decoder = TransactionDecoder()
        for raw in await fetch_transactions(self._rpc, oldest[::-1]):
            launch = detect_launch(decoder.decode(raw))
            if launch is not None and launch.mint == mint:
                return launch.creator
        return None
