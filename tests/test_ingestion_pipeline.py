from __future__ import annotations

import asyncio

from snipe_rugg.core.clock import utc_now
from snipe_rugg.core.dedup import InMemoryDeduplicator
from snipe_rugg.core.event_bus import EventBus
from snipe_rugg.core.events import LatencyTrace, NormalizedChainEvent, SubscriptionKind
from snipe_rugg.ingestion.pipeline import TOPIC_NORMALIZED_EVENT, IngestionPipeline
from tests.helpers import raw_message_from_fixture, wait_until


async def _make_pipeline():
    bus = EventBus()
    pipeline = IngestionPipeline(deduplicator=InMemoryDeduplicator(), event_bus=bus)
    received = []

    async def on_normalized(event):
        received.append(event)

    bus.subscribe(TOPIC_NORMALIZED_EVENT, on_normalized)
    await pipeline.start()
    return pipeline, received


async def test_raw_message_is_normalized_and_published():
    pipeline, received = await _make_pipeline()
    try:
        msg = raw_message_from_fixture("logs_notification.json")
        await pipeline.handle_raw_message(msg)
        await wait_until(lambda: len(received) == 1)
        assert received[0].signature == msg.payload["value"]["signature"]
        assert received[0].latency.ingested_at is not None
        assert pipeline.stats()["ingested_total"] == 1
    finally:
        await pipeline.stop()


async def test_duplicate_signature_is_dropped():
    pipeline, received = await _make_pipeline()
    try:
        msg = raw_message_from_fixture("logs_notification.json")
        await pipeline.handle_raw_message(msg)
        await pipeline.handle_raw_message(msg)  # same signature
        await wait_until(lambda: len(received) == 1)
        assert pipeline.stats()["ingested_total"] == 1
        assert pipeline.stats()["deduped_total"] == 1
    finally:
        await pipeline.stop()


async def test_events_without_signature_are_not_deduped():
    pipeline, received = await _make_pipeline()
    try:
        msg = raw_message_from_fixture("slot_notification.json")
        await pipeline.handle_raw_message(msg)
        await pipeline.handle_raw_message(msg)
        await wait_until(lambda: len(received) == 2)
        assert pipeline.stats()["deduped_total"] == 0
    finally:
        await pipeline.stop()


async def test_unnormalizable_message_is_dropped_without_raising():
    pipeline, received = await _make_pipeline()
    try:
        msg = raw_message_from_fixture("logs_notification.json").model_copy(update={"method": "unknownNotification"})
        await pipeline.handle_raw_message(msg)  # must not raise
        assert pipeline.stats()["ingested_total"] == 0
        assert received == []
    finally:
        await pipeline.stop()


def _event(signature: str, key: str) -> NormalizedChainEvent:
    return NormalizedChainEvent(
        kind=SubscriptionKind.LOGS,
        provider="solana_ws",
        subscription_key=key,
        signature=signature,
        latency=LatencyTrace(provider_received_at=utc_now()),
        raw={},
    )


async def test_one_transaction_reaches_every_subscription_that_matched_it():
    """A tracked wallet's Pump.fun trade also matches the Pump.fun launch feed.
    Whichever notification came second used to be dropped as a duplicate, so the
    wallet's own alert was lost whenever the feed happened to be faster."""
    pipeline, received = await _make_pipeline()
    try:
        await pipeline.ingest(_event("sig", "launch-firehose:pumpfun"))
        await pipeline.ingest(_event("sig", "wallet:W"))
        await pipeline.ingest(_event("sig", "wallet:W"))
        await wait_until(lambda: len(received) == 2)
        assert {e.subscription_key for e in received} == {"launch-firehose:pumpfun", "wallet:W"}
        assert pipeline.stats()["deduped_total"] == 1
    finally:
        await pipeline.stop()


async def test_a_slow_event_does_not_hold_up_other_wallets_but_keeps_its_own_order():
    bus = EventBus()
    pipeline = IngestionPipeline(deduplicator=InMemoryDeduplicator(), event_bus=bus)
    release, done = asyncio.Event(), []

    async def handler(event):
        if event.signature == "slow-1":
            await release.wait()
        done.append(event.signature)

    bus.subscribe(TOPIC_NORMALIZED_EVENT, handler)
    await pipeline.start()
    try:
        await pipeline.ingest(_event("slow-1", "wallet:Slow"))
        await pipeline.ingest(_event("slow-2", "wallet:Slow"))
        for i in range(20):
            await pipeline.ingest(_event(f"fast-{i}", f"wallet:Fast{i}"))
        await wait_until(lambda: len(done) == 20)
        assert not any(s.startswith("slow") for s in done)
        release.set()
        await wait_until(lambda: len(done) == 22)
        assert done[-2:] == ["slow-1", "slow-2"]
    finally:
        await pipeline.stop()


async def test_events_beyond_the_queue_limit_are_dropped_and_counted():
    bus = EventBus()
    pipeline = IngestionPipeline(deduplicator=InMemoryDeduplicator(), event_bus=bus, queue_maxsize=2)
    for i in range(5):
        await pipeline.ingest(_event(f"sig-{i}", "wallet:W"))
    assert pipeline.stats()["dropped_total"] == 3
    assert pipeline.stats()["queue_size"] == 2
