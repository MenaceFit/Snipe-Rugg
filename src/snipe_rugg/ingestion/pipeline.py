"""Event Ingestion Layer + Event Queue (spec section 5): raw provider notifications
become NormalizedChainEvent, deduplicated, queued, then fanned out on the event bus
for independent consumers (wallet tracker, token tracker, launch monitor, ...).

Events are handled concurrently across subscriptions but strictly in order within
one: a wallet's BUY is always processed before its SELL, and one wallet waiting on
a slow RPC call doesn't delay everybody else's alerts.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque

from snipe_rugg.core.clock import utc_now
from snipe_rugg.core.dedup import Deduplicator
from snipe_rugg.core.event_bus import EventBus
from snipe_rugg.core.events import NormalizedChainEvent, RawStreamMessage
from snipe_rugg.core.normalize import normalize

logger = logging.getLogger(__name__)

TOPIC_NORMALIZED_EVENT = "chain.normalized_event"
DEFAULT_WORKERS = 8


class IngestionPipeline:
    def __init__(
        self,
        *,
        deduplicator: Deduplicator,
        event_bus: EventBus,
        queue_maxsize: int = 10_000,
        workers: int = DEFAULT_WORKERS,
    ) -> None:
        self._dedup = deduplicator
        self._bus = event_bus
        self._maxsize = queue_maxsize
        self._worker_count = workers
        self._waiting: dict[str, deque[NormalizedChainEvent]] = {}  # subscription -> its events, oldest first
        self._ready: asyncio.Queue[str] = asyncio.Queue()  # subscriptions with events and no worker on them
        self._size = 0
        self._workers: list[asyncio.Task[None]] = []
        self._dropped_count = 0
        self._deduped_count = 0
        self._ingested_count = 0

    async def start(self) -> None:
        if not self._workers:
            self._workers = [
                asyncio.create_task(self._work(), name=f"ingestion-{n}") for n in range(self._worker_count)
            ]

    async def stop(self) -> None:
        for worker in self._workers:
            worker.cancel()
        for worker in self._workers:
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        self._workers = []

    async def handle_raw_message(self, message: RawStreamMessage) -> None:
        try:
            event = normalize(message)
        except Exception:
            logger.exception(
                "normalize_failed", extra={"fields": {"provider": message.provider, "method": message.method}}
            )
            return
        await self.ingest(event)

    async def ingest(self, event: NormalizedChainEvent) -> None:
        # One transaction can match several subscriptions, each with its own
        # consumer, so only the same transaction *on the same subscription* is a
        # duplicate (redelivery, or two providers racing each other).
        if event.signature is not None and await self._dedup.seen(f"{event.subscription_key}|{event.signature}"):
            self._deduped_count += 1
            return
        if self._size >= self._maxsize:
            self._dropped_count += 1
            logger.warning("ingestion_queue_full", extra={"fields": {"dropped_total": self._dropped_count}})
            return
        event.latency.ingested_at = utc_now()
        self._size += 1
        self._ingested_count += 1
        lane = self._waiting.get(event.subscription_key)
        if lane is not None:
            lane.append(event)
        else:
            self._waiting[event.subscription_key] = deque([event])
            self._ready.put_nowait(event.subscription_key)

    async def _work(self) -> None:
        while True:
            key = await self._ready.get()
            lane = self._waiting[key]
            event = lane.popleft()
            self._size -= 1
            try:
                await self._bus.publish(TOPIC_NORMALIZED_EVENT, event)
            finally:
                if lane:
                    self._ready.put_nowait(key)  # back of the line: busy subscriptions take turns
                else:
                    del self._waiting[key]

    def stats(self) -> dict[str, int]:
        return {
            "queue_size": self._size,
            "ingested_total": self._ingested_count,
            "deduped_total": self._deduped_count,
            "dropped_total": self._dropped_count,
        }
