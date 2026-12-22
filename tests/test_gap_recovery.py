from __future__ import annotations

from snipe_rugg.core.clock import utc_now
from snipe_rugg.core.dedup import InMemoryDeduplicator
from snipe_rugg.core.event_bus import EventBus
from snipe_rugg.core.events import LatencyTrace, NormalizedChainEvent, SubscriptionKind
from snipe_rugg.ingestion.gap_recovery import GapRecoveryService
from snipe_rugg.ingestion.pipeline import TOPIC_NORMALIZED_EVENT, IngestionPipeline
from tests.helpers import wait_until


class FakeRpc:
    def __init__(self, signatures_by_address):
        self._signatures_by_address = signatures_by_address
        self.calls = []

    async def get_signatures_for_address(self, address, *, before=None, until=None, limit=1000):
        self.calls.append({"address": address, "until": until, "limit": limit})
        return self._signatures_by_address.get(address, [])

    async def get_transaction(self, signature, **kwargs):
        raise NotImplementedError

    async def get_slot(self, **kwargs):
        raise NotImplementedError


async def _make_pipeline():
    bus = EventBus()
    pipeline = IngestionPipeline(deduplicator=InMemoryDeduplicator(), event_bus=bus)
    received = []

    async def on_normalized(event):
        received.append(event)

    bus.subscribe(TOPIC_NORMALIZED_EVENT, on_normalized)
    await pipeline.start()
    return pipeline, received


def _entries(*slots: int) -> list[dict]:
    """getSignaturesForAddress returns newest first."""
    return [{"signature": f"sig-{slot}", "slot": slot, "err": None} for slot in sorted(slots, reverse=True)]


async def _recovery(rpc):
    pipeline, received = await _make_pipeline()
    return GapRecoveryService(rpc, pipeline), pipeline, received


async def test_a_wallet_seen_for_the_first_time_replays_nothing():
    """Without a known starting point, "everything missed" would be the wallet's
    whole history: up to 1000 stale alerts at once."""
    rpc = FakeRpc({"Wallet111": _entries(101, 102, 103)})
    recovery, pipeline, received = await _recovery(rpc)
    try:
        await recovery.recover(["Wallet111"])
        assert rpc.calls == [{"address": "Wallet111", "until": None, "limit": 1}]
        rpc._signatures_by_address["Wallet111"] = _entries(104)
        await recovery.recover(["Wallet111"])
        await wait_until(lambda: len(received) == 1)
        assert rpc.calls[1]["until"] == "sig-103"
    finally:
        await pipeline.stop()


async def test_missed_transactions_are_replayed_oldest_first_to_the_wallets_own_handler():
    rpc = FakeRpc({"Wallet111": _entries(102, 103)})
    recovery, pipeline, received = await _recovery(rpc)
    try:
        recovery.note_signature("Wallet111", "sig-101", slot=101)
        await recovery.recover(["Wallet111"])
        await wait_until(lambda: len(received) == 2)
        assert [e.signature for e in received] == ["sig-102", "sig-103"]
        assert {e.subscription_key for e in received} == {"wallet:Wallet111"}  # what WalletTracker listens to
        assert all(e.source == "backfill" for e in received)
    finally:
        await pipeline.stop()


async def test_live_events_move_the_starting_point_forward():
    rpc = FakeRpc({})
    recovery, pipeline, _ = await _recovery(rpc)
    try:
        for slot in (105, 107, 106):  # notifications can arrive slightly out of order
            await recovery.handle_normalized_event(
                NormalizedChainEvent(
                    kind=SubscriptionKind.LOGS, provider="ws", subscription_key="wallet:Wallet111", slot=slot,
                    signature=f"sig-{slot}", latency=LatencyTrace(provider_received_at=utc_now()), raw={},
                )
            )
        await recovery.recover(["Wallet111"])
        assert rpc.calls[0]["until"] == "sig-107"
    finally:
        await pipeline.stop()


async def test_older_history_is_ignored_when_the_starting_point_vanished():
    """If the noted signature was on an abandoned fork, `until` never matches and
    the node returns the wallet's older history as well."""
    rpc = FakeRpc({"Wallet111": _entries(50, 60, 102)})
    recovery, pipeline, received = await _recovery(rpc)
    try:
        recovery.note_signature("Wallet111", "sig-dropped", slot=101)
        await recovery.recover(["Wallet111"])
        await wait_until(lambda: len(received) == 1)
        assert received[0].signature == "sig-102"
    finally:
        await pipeline.stop()


async def test_one_failing_wallet_does_not_stop_the_others():
    class PartlyFailing(FakeRpc):
        async def get_signatures_for_address(self, address, **kwargs):
            if address == "Broken":
                raise RuntimeError("rpc down")
            return await super().get_signatures_for_address(address, **kwargs)

    recovery, pipeline, received = await _recovery(PartlyFailing({"Wallet111": _entries(102)}))
    try:
        for wallet in ("Broken", "Wallet111"):
            recovery.note_signature(wallet, "sig-101", slot=101)
        await recovery.recover(["Broken", "Wallet111"])
        await wait_until(lambda: len(received) == 1)
    finally:
        await pipeline.stop()
