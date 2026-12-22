"""What is learned about wallets survives, and adds up over scans and chains."""
from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest

from snipe_rugg.chains.models import Chain
from snipe_rugg.db.base import Base, create_engine, create_session_factory, init_models
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.outcomes import FollowUp
from snipe_rugg.radar.pools import Pool
from snipe_rugg.radar.scan import Scan, scan_chain
from snipe_rugg.radar.store import AlertRecord, NotAWallet, RadarStore
from tests.evm_launches import DAY, HOUR, SETTINGS, Launch, launch_market
from tests.evm_market import FakeMarket
from tests.evm_node import addr

INK = Chain(57073, "ink", "Ink", "ETH", ("https://ink.test",))
ABSTRACT = Chain(2741, "abstract", "Abstract", "ETH", ("https://abstract.test",))
SHARP, LUCKY, TWIN = addr(0x5A), addr(0x1C), addr(0x5B)


@pytest.fixture(params=["sqlite", "postgresql"])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[RadarStore]:
    url = "sqlite+aiosqlite:///:memory:"
    if request.param == "postgresql":
        url = os.environ.get("TEST_DATABASE_URL", "")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set")
    engine = create_engine(url)
    radar_tables = [table for name, table in Base.metadata.tables.items() if name.startswith("radar_")]
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all, tables=radar_tables)
    await init_models(engine)
    yield RadarStore(create_session_factory(engine))
    await engine.dispose()


async def _scan(market: FakeMarket, **options: object) -> Scan:
    rpc = market.rpc()
    return await scan_chain(rpc, BlockClock(rpc), SETTINGS, **options)  # type: ignore[arg-type]


def _market_with_runners(count: int, *wallets: str, minute: int = 10) -> FakeMarket:
    market = launch_market()
    for number in range(count):
        launch = Launch(market, number)
        for i, wallet in enumerate(wallets):
            bag = launch.buy(wallet, minute=minute + 3 * i)
            launch.sell(wallet, bag, minute=180 + i)
    return market


async def test_a_saved_scan_can_be_read_back(store: RadarStore) -> None:
    scan = await _scan(_market_with_runners(2, SHARP))
    await store.save_scan(INK, scan)
    runners = await store.runners()
    assert [r.symbol for r in runners] == [r.token.symbol for r in scan.hunt.runners]
    best = scan.hunt.runners[0]
    assert (runners[0].chain, runners[0].token) == ("ink", best.token.address)
    assert runners[0].multiple == pytest.approx(best.multiple)
    assert runners[0].peak_value_usd == pytest.approx(best.peak_value * 3000, rel=0.01)
    assert runners[0].born_at is not None

    [top, *_] = await store.best_wallets()
    ranked = scan.wallets[0]
    assert top.wallet == ranked.wallet == SHARP
    assert top.score == pytest.approx(ranked.score)
    assert (top.wins, top.losses, top.tokens_bought, len(top.hits)) == (2, 0, 2, 2)
    assert top.profit_usd == pytest.approx(ranked.record.profit * 3000, rel=0.01)  # type: ignore[union-attr]
    assert top.chains == ["ink"]


async def test_saving_the_same_period_twice_counts_it_once(store: RadarStore) -> None:
    scan = await _scan(_market_with_runners(2, SHARP))
    await store.save_scan(INK, scan)
    await store.save_scan(INK, scan)
    assert len(await store.runners()) == 2
    [top, *_] = await store.best_wallets()
    assert (top.wins, top.tokens_bought, len(top.hits)) == (2, 2, 2)


async def test_success_on_several_chains_adds_up(store: RadarStore) -> None:
    """The same address on every EVM chain is the same person."""
    await store.save_scan(INK, await _scan(_market_with_runners(2, SHARP, LUCKY)))
    before = {w.wallet: w.score for w in await store.best_wallets()}
    await store.save_scan(ABSTRACT, await _scan(_market_with_runners(2, SHARP)))
    [top, *_] = await store.best_wallets()
    assert top.wallet == SHARP
    assert top.chains == ["abstract", "ink"]
    assert (len(top.hits), top.wins) == (4, 4)
    assert top.score > before[SHARP]
    assert [w.wallet for w in await store.best_wallets(chain_id=ABSTRACT.chain_id) if w.wallet in (SHARP, LUCKY)] == [SHARP]


async def test_a_partial_later_view_does_not_erase_a_complete_one(store: RadarStore) -> None:
    """A second scan can begin after the purchase: the sale alone proves nothing."""
    market = launch_market()
    launch = Launch(market, 0)
    bag = launch.buy(SHARP, minute=10)
    launch.sell(SHARP, bag, minute=180)
    await store.save_scan(INK, await _scan(market))
    [entry] = [w for w in await store.best_wallets() if w.wallet == SHARP]
    assert (entry.wins, entry.losses) == (1, 0)

    scan = await _scan(market)
    [ranked] = [w for w in scan.wallets if w.wallet == SHARP]
    [position] = ranked.record.positions  # type: ignore[union-attr]
    position.certain, position.cost, position.bought = False, 0.0, 0
    await store.save_scan(INK, scan)
    [entry] = [w for w in await store.best_wallets() if w.wallet == SHARP]
    assert (entry.wins, entry.losses) == (1, 0)


async def test_hits_of_the_past_tell_whose_record_to_read(store: RadarStore) -> None:
    """Dozens of wallets hit one runner. One of them already did it elsewhere."""
    await store.save_scan(ABSTRACT, await _scan(_market_with_runners(2, SHARP)))
    past = await store.past_hits()
    assert past[SHARP] == 2

    market = launch_market()
    launch = Launch(market, 0)
    launch.buy(SHARP, minute=60)  # not the best entry of this runner, by far
    settings = SETTINGS.__class__(**{**{f: getattr(SETTINGS, f) for f in SETTINGS.__slots__}, "max_wallets": 5})
    rpc = market.rpc()
    without = await scan_chain(rpc, BlockClock(rpc), settings)
    knowing = await scan_chain(rpc, BlockClock(rpc), settings, past_hits=past)
    assert SHARP not in {w.wallet for w in without.wallets}
    assert SHARP in {w.wallet for w in knowing.wallets}


async def test_linked_wallets_are_remembered_across_chains(store: RadarStore) -> None:
    market = launch_market()
    for number in range(2):
        launch = Launch(market, number)
        for wallet in (SHARP, TWIN):
            launch.buy(wallet, minute=30 + number)
    await store.save_scan(INK, await _scan(market))
    await store.save_scan(ABSTRACT, await _scan(_market_with_runners(1, SHARP)))
    group = await store.linked_wallets([SHARP, LUCKY])
    assert group[SHARP] == {SHARP, TWIN}
    assert group[LUCKY] == {LUCKY}
    [report] = [w for w in await store.best_wallets() if w.wallet == SHARP]
    assert report.linked == [TWIN]
    assert any("same second" in reason for reason in report.reasons)
    assert "POSSIBLE SIDE WALLET" in report.labels


async def test_a_wallet_nobody_scanned_has_no_report(store: RadarStore) -> None:
    assert await store.wallet(SHARP) is None
    await store.save_scan(INK, await _scan(_market_with_runners(1, SHARP)))
    report = await store.wallet(SHARP.upper().replace("0X", "0x"))
    assert report is not None
    assert [hit.symbol for hit in report.hits] == ["RUN0"]
    assert report.hits[0].multiple > 10
    assert report.hits[0].bought_at.timestamp() == pytest.approx(1_700_000_000 + DAY + 2 * HOUR + 632, abs=5)


# -- following --------------------------------------------------------------------------


async def test_wallets_are_followed_once_whatever_the_spelling(store: RadarStore) -> None:
    assert await store.follow(SHARP, name="sharp") is True
    assert await store.follow(SHARP.upper().replace("0X", "0x")) is False
    [followed] = await store.followed()
    assert (followed.wallet, followed.name) == (SHARP, "sharp")
    assert await store.unfollow(SHARP) is True
    assert await store.unfollow(SHARP) is False
    assert await store.followed() == []


@pytest.mark.parametrize(
    "text",
    ["0x" + "ab" * 32, "ab" * 32, "5Kb8kLf9zgWQnogidDA76MzPL6TsZZY36hWXMssSzNydYXYB9KF"],
    ids=["hex key", "bare hex key", "wif key"],
)
async def test_what_looks_like_a_private_key_is_refused_and_never_repeated(store: RadarStore, text: str) -> None:
    with pytest.raises(NotAWallet) as refusal:
        await store.follow(text)
    assert text not in str(refusal.value)
    assert "key" in str(refusal.value).lower()
    assert await store.followed() == []


async def test_a_solana_address_is_sent_to_the_right_command(store: RadarStore) -> None:
    with pytest.raises(NotAWallet, match="Solana"):
        await store.follow("So11111111111111111111111111111111111111112")


async def test_wallets_trading_through_a_service_are_known_as_such(store: RadarStore) -> None:
    """Their purchases are sent by somebody else: for anybody else that would be a bait."""
    market = launch_market()
    for number in range(4):
        launch = Launch(market, number)
        bag = launch.buy(LUCKY, minute=10, sender=addr(0x7E1E))
        launch.sell(LUCKY, bag, minute=180)
        launch.buy(SHARP, minute=12)
    await store.save_scan(INK, await _scan(market))
    await store.follow(LUCKY)
    await store.follow(SHARP)
    assert {f.wallet: f.through_service for f in await store.followed()} == {LUCKY: True, SHARP: False}


async def test_the_best_wallets_can_be_followed_in_one_go(store: RadarStore) -> None:
    market = launch_market()
    for number in range(3):
        launch = Launch(market, number)
        launch.buy(SHARP, minute=10)
        launch.buy(TWIN, minute=10)  # same second: the same person
        if number == 0:
            launch.buy(LUCKY, minute=40)
    await store.save_scan(INK, await _scan(market))
    await store.follow(addr(0xFEED), name="mine")
    assert (await store.follow_best(1))[0] in (SHARP, TWIN)
    followed = {f.wallet: f.source for f in await store.followed()}
    assert followed == {addr(0xFEED): "manual", SHARP: "auto", TWIN: "auto"}  # linked wallets come together


async def test_following_the_best_again_replaces_only_what_was_automatic(store: RadarStore) -> None:
    market = launch_market()
    for number in range(2):
        launch = Launch(market, number)
        launch.buy(SHARP, minute=10 + number)
    await store.save_scan(INK, await _scan(market))
    await store.follow(LUCKY, source="auto")
    await store.follow(addr(0xFEED))
    await store.follow_best(1)
    assert {f.wallet for f in await store.followed()} == {SHARP, addr(0xFEED)}


async def test_one_find_is_not_enough_to_be_followed(store: RadarStore) -> None:
    """Hundreds of people are early on any one runner; few of them twice."""
    await store.save_scan(INK, await _scan(_market_with_runners(1, LUCKY)))
    assert [w.wallet for w in await store.best_wallets(limit=1)]
    assert await store.follow_best(5) == []
    elsewhere = launch_market()
    launch = Launch(elsewhere, 1)  # by somebody else
    for minute, wallet in ((10, LUCKY), (13, SHARP)):
        launch.buy(wallet, minute=minute)
    await store.save_scan(ABSTRACT, await _scan(elsewhere))
    assert await store.follow_best(5) == [LUCKY]


async def test_a_whole_team_is_followed_as_one_person(store: RadarStore) -> None:
    """Which of its wallets will buy the next token first can't be known."""
    market = launch_market()
    team = [addr(0x5000 + i) for i in range(14)]
    for number in range(8):
        launch = Launch(market, number)
        for i, wallet in enumerate(team if number < 4 else []):
            launch.buy(wallet, minute=5 + 5 * i, spend=0.02)
    await store.save_scan(INK, await _scan(market))
    assert len(await store.follow_best(5)) == 1
    assert {f.wallet for f in await store.followed()} == set(team)


async def test_whoever_is_often_early_on_traps_is_not_followed(store: RadarStore) -> None:
    market = launch_market()
    for number in range(4):
        launch = Launch(market, number)
        launch.buy(LUCKY, minute=10)
        if number < 2:
            market.withdraw(launch.pool, block=launch.born + 20_000)
    await store.save_scan(INK, await _scan(market))
    assert await store.follow_best(5) == []


async def test_several_tokens_of_one_creator_are_one_find(store: RadarStore) -> None:
    """Being told early by somebody who launches tokens isn't finding them."""
    market = launch_market()
    for number in range(3):
        Launch(market, number, creator=addr(0xC0)).buy(SHARP, minute=10)
    await store.save_scan(INK, await _scan(market))
    assert await store.follow_best(5) == []


# -- alerts --------------------------------------------------------------------------------


def _alert(token: int, wallet: str = SHARP, *, started: int = 1_700_000_000, kind: Kind = Kind.BUY) -> AlertRecord:
    pool = Pool(addr(0x90), addr(0x90), addr(token), addr(0xE7))
    return AlertRecord(
        kind=kind, chain_id=INK.chain_id, chain="ink", token=addr(token), symbol="COIN", wallets=(wallet,), people=1,
        traded_at=started, block=90, follow_up=FollowUp(pool, addr(token), 2e-9, started, 100),
    )


async def test_alerts_are_remembered_with_what_became_of_them(store: RadarStore) -> None:
    saved = await store.save_alert(_alert(1))
    await store.save_alert(_alert(2, kind=Kind.CONVERGENCE))
    follow_up = saved.follow_up
    assert follow_up is not None
    await store.update_alert(replace(saved, follow_up=replace(follow_up, last=3.0, peak=4.0, marks={"15m": 2.0}, measured_block=200)))
    [first, second] = await store.alerts()
    assert (first.token, first.wallets, first.block, first.follow_up) == (
        addr(1), (SHARP,), 90, FollowUp(follow_up.pool, addr(1), 2e-9, 1_700_000_000, 200, 3.0, 4.0, {"15m": 2.0})
    )
    assert second.kind is Kind.CONVERGENCE


async def test_only_unfinished_alerts_are_followed_up(store: RadarStore) -> None:
    done = await store.save_alert(_alert(1))
    await store.save_alert(_alert(2))
    assert done.follow_up is not None
    await store.update_alert(replace(done, follow_up=replace(done.follow_up, marks={"24h": 1.0})))
    assert [a.token for a in await store.alerts(unfinished=True)] == [addr(2)]


async def test_alerts_of_a_chain_since_a_moment(store: RadarStore) -> None:
    await store.save_alert(_alert(1, started=1000))
    await store.save_alert(_alert(2, started=5000))
    assert [a.token for a in await store.alerts(chain_id=INK.chain_id, since=2000)] == [addr(2)]
    assert await store.alerts(chain_id=1) == []


async def test_the_chains_wallets_were_met_on(store: RadarStore) -> None:
    for chain in (INK, ABSTRACT):
        market = launch_market(chain_id=chain.chain_id)
        launch = Launch(market, 0)
        launch.buy(SHARP, minute=10)
        if chain is INK:
            launch.buy(LUCKY, minute=30)
        await store.save_scan(chain, await _scan(market))
    assert await store.chains_of([SHARP, LUCKY]) == {INK.chain_id: {SHARP, LUCKY}, ABSTRACT.chain_id: {SHARP}}
    assert await store.chains_of([addr(0xFEED)]) == {}


async def test_where_wallets_were_seen_is_remembered(store: RadarStore) -> None:
    assert await store.presences() == {}
    await store.save_presences({(SHARP, 1): 5, (SHARP, 57073): 0})
    await store.save_presences({(SHARP, 57073): 3})
    assert await store.presences() == {(SHARP, 1): 5, (SHARP, 57073): 3}
