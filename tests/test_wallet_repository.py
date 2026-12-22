from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from snipe_rugg.core.clock import utc_now
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.db.models import WalletSource, WalletStatus
from snipe_rugg.db.repository import (
    GroupAlreadyExists,
    GroupNotFound,
    WalletAlreadyTracked,
    WalletNotFound,
    WalletRepository,
)
from snipe_rugg.decoder.classifier import classify
from snipe_rugg.decoder.models import EventType, NormalizedActivity, NormalizedTrade
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from snipe_rugg.launchpad.models import LaunchEvent, LaunchpadStatus
from tests.helpers import load_mainnet


@pytest.fixture
async def session():
    engine = create_engine("sqlite+aiosqlite://")
    await init_models(engine)
    factory = create_session_factory(engine)
    async with factory() as s:
        yield s
    await engine.dispose()


async def test_add_and_get_wallet(session):
    repo = WalletRepository(session)
    wallet = await repo.add_wallet("Wallet111", name="DEV_ORANGE")
    assert wallet.status == WalletStatus.ACTIVE.value

    fetched = await repo.get_wallet("Wallet111")
    assert fetched is not None
    assert fetched.name == "DEV_ORANGE"


async def test_add_duplicate_wallet_raises(session):
    repo = WalletRepository(session)
    await repo.add_wallet("Wallet111")
    with pytest.raises(WalletAlreadyTracked):
        await repo.add_wallet("Wallet111")


async def test_remove_unknown_wallet_raises(session):
    repo = WalletRepository(session)
    with pytest.raises(WalletNotFound):
        await repo.remove_wallet("Ghost111")


async def test_pause_and_resume_wallet(session):
    repo = WalletRepository(session)
    await repo.add_wallet("Wallet111")

    await repo.set_status("Wallet111", WalletStatus.PAUSED)
    assert await repo.list_active_wallets() == []

    await repo.set_status("Wallet111", WalletStatus.ACTIVE)
    active = await repo.list_active_wallets()
    assert [w.address for w in active] == ["Wallet111"]


async def test_list_wallets_returns_all(session):
    repo = WalletRepository(session)
    await repo.add_wallet("Wallet111")
    await repo.add_wallet("Wallet222")
    await repo.set_status("Wallet222", WalletStatus.PAUSED)

    all_wallets = await repo.list_wallets()
    assert {w.address for w in all_wallets} == {"Wallet111", "Wallet222"}


async def test_group_wallet_membership(session):
    repo = WalletRepository(session)
    await repo.add_wallet("Wallet111", name="DEV_ORANGE")
    await repo.add_wallet("Wallet222", name="DEV_BLUE")
    await repo.create_group("RUGGERS")
    await repo.add_wallet_to_group("RUGGERS", "Wallet111")

    members = await repo.list_group_wallets("RUGGERS")
    assert [w.address for w in members] == ["Wallet111"]


async def test_duplicate_group_raises(session):
    repo = WalletRepository(session)
    await repo.create_group("RUGGERS")
    with pytest.raises(GroupAlreadyExists):
        await repo.create_group("RUGGERS")


async def test_add_wallet_to_unknown_group_raises(session):
    repo = WalletRepository(session)
    await repo.add_wallet("Wallet111")
    with pytest.raises(GroupNotFound):
        await repo.add_wallet_to_group("NOPE", "Wallet111")


async def test_record_trade_persists_fields(session):
    repo = WalletRepository(session)
    trade = NormalizedTrade(
        wallet="Wallet111",
        token_in="SOL",
        token_out="TokenMintXXXX",
        amount_in=Decimal("1.5"),
        amount_out=Decimal(42),
        side=EventType.BUY,
        program="PumpSwap",
        slot=123,
        block_time=None,
        signature="sig-abc",
        confidence="high",
    )
    row = await repo.record_trade(trade)
    assert row.side == "BUY"
    assert row.amount_in == Decimal("1.5")


async def test_record_activity_persists_details(session):
    repo = WalletRepository(session)
    activity = NormalizedActivity(
        wallet="Wallet111",
        event_type=EventType.TRANSFER,
        mint="SOL",
        amount=Decimal("-0.2"),
        counterparty="Wallet222",
        slot=124,
        block_time=None,
        signature="sig-def",
        details={"note": "test"},
    )
    row = await repo.record_activity(activity)
    assert row.event_type == "TRANSFER"
    assert row.details == {"note": "test"}


def _launch_event(mint="MintXXXX", creator="DevWallet111") -> LaunchEvent:
    return LaunchEvent(
        mint=mint, creator=creator, launchpad="Pump.fun", pair="SOL", slot=1, block_time=None, signature="sig-launch"
    )


async def test_record_token_launch_defaults_to_bonding_curve(session):
    repo = WalletRepository(session)
    token = await repo.record_token_launch(_launch_event())

    assert token.status == LaunchpadStatus.BONDING_CURVE.value
    assert token.creator_address == "DevWallet111"
    assert token.launchpad == "Pump.fun"

    fetched = await repo.get_token("MintXXXX")
    assert fetched is not None
    assert fetched.mint == "MintXXXX"


async def test_record_token_launch_is_idempotent_for_the_same_mint(session):
    repo = WalletRepository(session)
    first = await repo.record_token_launch(_launch_event())
    second = await repo.record_token_launch(_launch_event())
    assert first.id == second.id


async def test_mark_graduated_updates_status_and_timestamps(session):
    repo = WalletRepository(session)
    await repo.record_token_launch(_launch_event())

    graduated_at = datetime(2026, 1, 1, tzinfo=UTC)
    token = await repo.mark_graduated("MintXXXX", slot=999, block_time=graduated_at)

    assert token is not None
    assert token.status == LaunchpadStatus.GRADUATED.value
    assert token.graduated_slot == 999
    assert token.graduated_at == graduated_at


async def test_mark_graduated_unknown_mint_returns_none(session):
    repo = WalletRepository(session)
    assert await repo.mark_graduated("GhostMint", slot=1, block_time=None) is None


async def test_get_or_create_dev_wallet_creates_with_auto_dev_defaults(session):
    repo = WalletRepository(session)
    wallet, created = await repo.get_or_create_dev_wallet("DevWallet111")

    assert created is True
    assert wallet.source == WalletSource.AUTO_DEV.value
    assert wallet.alert_launches is True
    assert wallet.alert_buys is False
    assert wallet.alert_sells is False


async def test_get_or_create_dev_wallet_is_idempotent_and_preserves_manual(session):
    repo = WalletRepository(session)
    manual = await repo.add_wallet("DevWallet111", name="Manually Tracked")

    wallet, created = await repo.get_or_create_dev_wallet("DevWallet111")

    assert created is False
    assert wallet.id == manual.id
    assert wallet.source == WalletSource.MANUAL.value


async def test_list_tokens_by_creator_orders_by_launch(session):
    repo = WalletRepository(session)
    await repo.record_token_launch(_launch_event(mint="MintA", creator="DevWallet111"))
    await repo.record_token_launch(_launch_event(mint="MintB", creator="DevWallet111"))
    await repo.record_token_launch(_launch_event(mint="MintC", creator="SomeoneElse"))

    tokens = await repo.list_tokens_by_creator("DevWallet111")
    assert [t.mint for t in tokens] == ["MintA", "MintB"]


async def test_list_trades_for_wallet_returns_only_that_wallet(session):
    repo = WalletRepository(session)
    await repo.record_trade(
        NormalizedTrade(
            wallet="DevWallet111",
            token_in="MintA",
            token_out="SOL",
            amount_in=Decimal(100),
            amount_out=Decimal("0.5"),
            side=EventType.SELL,
            program="PumpSwap",
            slot=10,
            block_time=None,
            signature="sig-sell",
            confidence="high",
        )
    )
    await repo.record_trade(
        NormalizedTrade(
            wallet="SomeoneElse",
            token_in="MintB",
            token_out="SOL",
            amount_in=Decimal(1),
            amount_out=Decimal(1),
            side=EventType.SELL,
            program="PumpSwap",
            slot=11,
            block_time=None,
            signature="sig-other",
            confidence="high",
        )
    )

    trades = await repo.list_trades_for_wallet("DevWallet111")
    assert [t.signature for t in trades] == ["sig-sell"]


async def test_upsert_dev_risk_signal_first_insert_is_escalated(session):
    repo = WalletRepository(session)
    row, escalated = await repo.upsert_dev_risk_signal(
        creator_address="DevWallet111", pattern_type="SERIAL_LAUNCHER", severity="MEDIUM", evidence={"total": 5}
    )
    assert escalated is True
    assert row.severity == "MEDIUM"


async def test_upsert_dev_risk_signal_reconfirmation_is_not_escalated(session):
    repo = WalletRepository(session)
    await repo.upsert_dev_risk_signal(
        creator_address="DevWallet111", pattern_type="SERIAL_LAUNCHER", severity="MEDIUM", evidence={"total": 5}
    )
    _, escalated = await repo.upsert_dev_risk_signal(
        creator_address="DevWallet111", pattern_type="SERIAL_LAUNCHER", severity="MEDIUM", evidence={"total": 6}
    )
    assert escalated is False


async def test_upsert_dev_risk_signal_severity_increase_is_escalated(session):
    repo = WalletRepository(session)
    await repo.upsert_dev_risk_signal(
        creator_address="DevWallet111", pattern_type="SERIAL_LAUNCHER", severity="MEDIUM", evidence={}
    )
    _, escalated = await repo.upsert_dev_risk_signal(
        creator_address="DevWallet111", pattern_type="SERIAL_LAUNCHER", severity="HIGH", evidence={}
    )
    assert escalated is True

    signals = await repo.list_dev_risk_signals("DevWallet111")
    assert [s.severity for s in signals] == ["HIGH"]


async def test_delete_dev_risk_signal_removes_stale_pattern(session):
    repo = WalletRepository(session)
    await repo.upsert_dev_risk_signal(
        creator_address="DevWallet111", pattern_type="SERIAL_LAUNCHER", severity="MEDIUM", evidence={}
    )
    await repo.delete_dev_risk_signal("DevWallet111", "SERIAL_LAUNCHER")
    assert await repo.get_dev_risk_signal("DevWallet111", "SERIAL_LAUNCHER") is None


async def test_recording_the_same_transaction_twice_stores_it_once(session):
    """Gap recovery and redelivery both replay transactions."""
    repo = WalletRepository(session)
    tx = TransactionDecoder().decode(load_mainnet("sell_for_zec"))
    events = classify(tx, tx.signer)
    assert await repo.record_events(events) == events
    assert await repo.record_events(events) == []
    assert len(await repo.list_trades_for_wallet(tx.signer)) == 1


async def test_only_one_of_two_detectors_gets_to_announce_a_launch(session):
    """The wallet stream and the launch feed can both see the same launch."""
    repo = WalletRepository(session)
    assert await repo.claim_token_launch(_launch_event()) is True
    assert await repo.claim_token_launch(_launch_event()) is False


async def test_streamed_wallets_put_manual_ones_first_and_cap_the_automatic_ones(session):
    repo = WalletRepository(session)
    for n in range(5):
        await repo.get_or_create_dev_wallet(f"Auto{n}")
    await repo.add_wallet("Manual")
    paused = await repo.add_wallet("Paused")
    paused.status = WalletStatus.PAUSED.value
    streamed = [w.address for w in await repo.list_streamed_wallets(max_automatic=2)]
    assert streamed[0] == "Manual"
    assert len(streamed) == 3 and "Paused" not in streamed


async def test_only_recent_tokens_of_tracked_creators_are_watched_for_graduation(session):
    repo = WalletRepository(session)
    await repo.add_wallet("Tracked")
    for mint, creator in (("New", "Tracked"), ("Old", "Tracked"), ("Done", "Tracked"), ("Other", "Unknown")):
        await repo.record_token_launch(_launch_event(mint=mint, creator=creator))
    (await repo.get_token("Old")).created_at = utc_now() - timedelta(days=30)
    await repo.mark_graduated("Done", slot=1, block_time=None)
    await session.flush()
    assert [t.mint for t in await repo.list_tokens_awaiting_graduation()] == ["New"]
