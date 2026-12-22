"""Best-effort reconciliation after a reconnect: replays any signatures missed for
tracked wallets via RPC HTTP, so a brief WebSocket outage doesn't silently drop
transactions (spec section 103-105).

The starting point is each wallet's most recent known signature: the newest one on
chain when tracking started, then moved forward by every live event. A wallet
without one yet only gets its starting point set, never its history replayed.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from snipe_rugg.core.clock import utc_now
from snipe_rugg.core.events import LatencyTrace, NormalizedChainEvent, SubscriptionKind
from snipe_rugg.ingestion.pipeline import IngestionPipeline
from snipe_rugg.providers.base import TransactionProvider
from snipe_rugg.tracking.keys import wallet_address_from_key, wallet_subscription_key

logger = logging.getLogger(__name__)

_CONCURRENCY = 4


class GapRecoveryService:
    def __init__(self, rpc: TransactionProvider, pipeline: IngestionPipeline, *, max_backfill: int = 1000) -> None:
        self._rpc = rpc
        self._pipeline = pipeline
        self._max_backfill = max_backfill
        self._latest: dict[str, tuple[int, str]] = {}  # wallet -> (slot, signature)

    def note_signature(self, address: str, signature: str, *, slot: int | None) -> None:
        known = self._latest.get(address)
        if known is None or (slot or 0) >= known[0]:
            self._latest[address] = (slot or 0, signature)

    async def handle_normalized_event(self, event: NormalizedChainEvent) -> None:
        address = wallet_address_from_key(event.subscription_key)
        if address is not None and event.signature is not None:
            self.note_signature(address, event.signature, slot=event.slot)

    async def set_starting_point(self, address: str) -> None:
        """For a wallet that just started being tracked."""
        if address not in self._latest:
            await self._recover_one(address)

    async def recover(self, addresses: Iterable[str]) -> None:
        gate = asyncio.Semaphore(_CONCURRENCY)

        async def guarded(address: str) -> None:
            async with gate:
                await self._recover_one(address)

        await asyncio.gather(*(guarded(address) for address in addresses))

    async def _recover_one(self, address: str) -> None:
        known = self._latest.get(address)
        until, limit = (known[1], self._max_backfill) if known else (None, 1)
        try:
            entries = await self._rpc.get_signatures_for_address(address, until=until, limit=limit)
        except Exception:
            logger.exception("gap_recovery_fetch_failed", extra={"fields": {"address": address}})
            return
        if not entries:
            return
        self.note_signature(address, entries[0]["signature"], slot=entries[0].get("slot"))
        if known is None:
            return

        # `until` not being found (its transaction was on an abandoned fork) makes
        # the node return older history too; the slot keeps that out.
        missed = [entry for entry in entries if (entry.get("slot") or 0) >= known[0]]
        for entry in reversed(missed):  # oldest first, so downstream sees real chronological order
            await self._pipeline.ingest(
                NormalizedChainEvent(
                    kind=SubscriptionKind.LOGS,
                    provider="rpc_backfill",
                    subscription_key=wallet_subscription_key(address),
                    slot=entry.get("slot"),
                    signature=entry.get("signature"),
                    err=entry.get("err"),
                    accounts=[address],
                    source="backfill",
                    latency=LatencyTrace(provider_received_at=utc_now(), chain_slot=entry.get("slot")),
                    raw=entry,
                )
            )
        logger.info("gap_recovery_replayed", extra={"fields": {"address": address, "count": len(missed)}})
