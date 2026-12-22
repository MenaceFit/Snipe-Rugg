"""From a chain nobody described to a ranked list of wallets worth following."""
from __future__ import annotations

from dataclasses import replace

import pytest

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.radar.scan import RISKY, RankedWallet, Scan, scan_chain
from snipe_rugg.radar.score import wilson_low
from snipe_rugg.radar.settings import RadarSettings
from tests.evm_launches import DAY, HOUR, SETTINGS, Launch, launch_market
from tests.evm_market import WETH, FakeMarket
from tests.evm_node import addr

SHARP, LUCKY, MACHINE = addr(0x5A), addr(0x1C), addr(0xB07)
_market = launch_market


async def _scan(market: FakeMarket, settings: RadarSettings = SETTINGS) -> Scan:
    rpc = market.rpc()
    return await scan_chain(rpc, BlockClock(rpc), settings)


def _of(scan: Scan, wallet: str) -> RankedWallet:
    return next(w for w in scan.wallets if w.wallet == wallet)


async def test_the_wallet_that_keeps_finding_runners_comes_first() -> None:
    market = _market()
    for number in range(3):
        launch = Launch(market, number)
        bag = launch.buy(SHARP, minute=10 + number)
        launch.sell(SHARP, bag, minute=180)
        if number == 0:
            launch.buy(LUCKY, minute=20)
    scan = await _scan(market)
    assert len(scan.hunt.runners) == 3
    best = scan.wallets[0]
    assert best.wallet == SHARP
    assert len(best.hits) == 3
    assert best.record is not None
    assert (best.record.wins, best.record.losses) == (3, 0)
    assert best.record.profit > 10
    assert best.score > _of(scan, LUCKY).score + 15
    assert 0 <= best.score <= 100


async def test_wallets_often_early_where_the_liquidity_is_withdrawn() -> None:
    """Seen live on Robinhood: a swarm of wallets early on each token of the same operator."""
    market = _market()
    for number in range(5):
        launch = Launch(market, number)
        launch.buy(SHARP, minute=10)
        if number in (0, 1, 2):
            launch.buy(LUCKY, minute=12)
        if number in (0, 1):
            market.withdraw(launch.pool, block=launch.born + 20_000)
    scan = await _scan(market)
    assert len(scan.hunt.runners) == 3
    assert {len(_of(scan, w).hits) for w in (SHARP, LUCKY)} == {3, 1}  # only what could be sold counts
    lucky, sharp = _of(scan, LUCKY), _of(scan, SHARP)
    assert RISKY in lucky.labels
    assert any("RUN0" in reason and "withdrawn" in reason for reason in lucky.reasons)
    assert RISKY not in sharp.labels  # right more often than trapped


async def test_each_hit_tells_what_copying_it_would_have_given() -> None:
    market = _market()
    launch = Launch(market, 0)
    launch.buy(SHARP, minute=0)
    [hit] = _of(await _scan(market), SHARP).hits
    assert hit.multiple == pytest.approx(40, rel=0.1)
    assert hit.copy_multiple < hit.multiple  # someone copying it pays the next price
    assert hit.copy_multiple == pytest.approx(40, rel=0.15)
    assert hit.rank == 2


async def test_buying_everything_is_not_a_talent() -> None:
    market = _market()
    for number in range(3):
        launch = Launch(market, number)
        for wallet in (SHARP, MACHINE):
            launch.sell(wallet, launch.buy(wallet, minute=10), minute=150)
    for i in range(40):  # the machine also buys forty duds
        dud = market.token(f"DUD{i}", born=DAY + HOUR + i * 600)
        pool = market.pool(dud)
        market.buy(MACHINE, pool, dud, amount=1000, spend=0.5, block=DAY + HOUR + i * 600 + 60)
        market.sell(MACHINE, pool, dud, amount=1000, receive=0.1, block=DAY + HOUR + i * 600 + 300)
    scan = await _scan(market)
    sharp, machine = _of(scan, SHARP), _of(scan, MACHINE)
    assert len(machine.hits) == len(sharp.hits) == 3
    assert machine.record is not None
    assert machine.record.tokens_bought == 43
    assert sharp.score > machine.score + 15


async def test_contracts_are_left_out() -> None:
    market = _market()
    vault, delegated = addr(0xCAFE), addr(0x7702)
    market.node.births[vault] = 1
    market.node.births[delegated] = 1
    market.node.codes[delegated] = "0xef0100" + "11" * 20  # a person's wallet with delegated code (EIP-7702)
    for number in range(2):
        launch = Launch(market, number)
        launch.buy(vault, minute=5)
        launch.buy(delegated, minute=6)
    scan = await _scan(market)
    ranked = {w.wallet for w in scan.wallets}
    assert vault not in ranked
    assert delegated in ranked
    assert scan.contracts_skipped == 1


async def test_free_tokens_from_the_creator_look_like_an_insider() -> None:
    market = _market()
    creator, friend = addr(0xDE), addr(0xF1)
    launch = Launch(market, 0, creator=creator)
    market.transfer(launch.token, creator, friend, amount=1e6, block=launch.born + 31)
    launch.buy(friend, minute=3)
    launch.buy(SHARP, minute=3)
    scan = await _scan(market)
    assert "POSSIBLE INSIDER" in _of(scan, friend).labels
    assert any("creator" in reason for reason in _of(scan, friend).reasons)
    assert "POSSIBLE INSIDER" not in _of(scan, SHARP).labels


async def test_early_on_several_tokens_of_one_creator_is_suspicious() -> None:
    market = _market()
    creator, friend = addr(0xDE), addr(0xF1)
    for number in range(2):
        launch = Launch(market, number, creator=creator)
        launch.buy(friend, minute=3)
    assert "POSSIBLE INSIDER" in _of(await _scan(market), friend).labels


async def test_wallets_served_by_one_transaction_belong_together() -> None:
    market = _market()
    one, two = addr(0x71), addr(0x72)
    launch = Launch(market, 0)
    launch.buy(one, minute=4, split={one: 0.5, two: 0.5})
    scan = await _scan(market)
    assert "POSSIBLE SIDE WALLET" in _of(scan, one).labels
    [cluster] = scan.clusters
    assert set(cluster.wallets) == {one, two}
    assert any("same transaction" in reason for reason in cluster.reasons)


async def test_wallets_buying_the_same_second_twice_belong_together() -> None:
    market = _market()
    one, two = addr(0x71), addr(0x72)
    for number in range(2):
        launch = Launch(market, number)
        launch.buy(one, minute=30 + number)
        launch.buy(two, minute=30 + number)
        launch.buy(SHARP, minute=40 + number)
    scan = await _scan(market)
    [cluster] = scan.clusters
    assert set(cluster.wallets) == {one, two}


async def test_a_whole_team_is_described_in_one_line_per_clue() -> None:
    market = _market()
    team = [addr(0x71 + i) for i in range(4)]
    for number in range(4):
        launch = Launch(market, number)
        for i, wallet in enumerate(team):
            if i != number:  # each of them sat one out
                launch.buy(wallet, minute=30 + number)
    [cluster] = (await _scan(market)).clusters
    assert set(cluster.wallets) == set(team)
    [reason] = cluster.reasons
    assert "same second" in reason
    assert all(f"RUN{n}" in reason for n in range(4))


async def test_a_swarm_is_one_entry_and_leaves_room_for_others() -> None:
    """Seen live: 89 throwaway wallets buying the same four tokens for $15 each, one a minute."""
    market = _market()
    swarm = [addr(0x5000 + i) for i in range(9)]
    for number in range(8):
        launch = Launch(market, number)
        if number < 4:
            for i, wallet in enumerate(swarm):
                launch.buy(wallet, minute=5 + 7 * i, spend=0.02)
        if number > 5:
            launch.buy(SHARP, minute=20)
    scan = await _scan(market, replace(SETTINGS, max_wallets=6))
    [cluster] = scan.clusters
    assert set(cluster.wallets) == set(swarm)
    [reason] = cluster.reasons
    assert "9 wallets early on the same tokens" in reason
    assert "RUN0" in reason
    assert SHARP in {entry.wallet for entry in scan.wallets}
    assert len({entry.wallet for entry in scan.wallets} & set(swarm)) == 3


async def test_wallets_exchanging_money_belong_together() -> None:
    market = _market()
    one, two = addr(0x71), addr(0x72)
    launch = Launch(market, 0)
    launch.buy(one, minute=4)
    launch.buy(two, minute=50)
    market.transfer(WETH, one, two, amount=1, block=launch.born + HOUR)
    scan = await _scan(market)
    [cluster] = scan.clusters
    assert set(cluster.wallets) == {one, two}


async def test_money_from_the_same_private_wallet_links_but_an_exchange_does_not() -> None:
    market = _market()
    one, two, three, four = (addr(0x71 + i) for i in range(4))
    private, exchange = addr(0x9A), addr(0xCE)
    market.node.nonces.update({private: 12, exchange: 250_000})
    launch = Launch(market, 0)
    for minute, wallet in enumerate((one, two, three, four)):
        launch.buy(wallet, minute=4 + 9 * minute)
    for wallet in (one, two):
        market.transfer(WETH, private, wallet, amount=1, block=launch.born - HOUR)
    for wallet in (three, four):
        market.transfer(WETH, exchange, wallet, amount=1, block=launch.born - HOUR)
    scan = await _scan(market)
    [cluster] = scan.clusters
    assert set(cluster.wallets) == {one, two}


async def test_a_quiet_chain_gives_an_empty_but_honest_scan() -> None:
    scan = await _scan(_market())
    assert (scan.hunt.runners, scan.wallets, scan.clusters) == ([], [], [])
    assert scan.hunt.tape.swap_count > 0


def test_few_trades_prove_little() -> None:
    assert wilson_low(1, 1) < wilson_low(5, 5) < wilson_low(50, 50) < 1
    assert wilson_low(0, 10) == 0
    assert wilson_low(0, 0) == 0
    assert wilson_low(8, 10) > wilson_low(5, 10)
