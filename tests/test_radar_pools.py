from __future__ import annotations

import pytest

from snipe_rugg.evm.abi import ZERO_ADDRESS
from snipe_rugg.evm.decode import parse_swaps
from snipe_rugg.evm.rpc import BlockHeader
from snipe_rugg.radar.money import Money, appraise
from snipe_rugg.radar.pools import PoolBook
from snipe_rugg.radar.tape import Tape, Window
from tests.evm_market import USDC, WETH, FakeMarket, raw
from tests.evm_node import addr

HOUR = 3600


def _tape(market: FakeMarket, *, hours: int = 10) -> Tape:
    """The market's whole history, one window per hour (one block per second)."""
    windows = []
    for hour in range(hours):
        lo, hi = hour * HOUR, (hour + 1) * HOUR - 1
        logs = [log for log in market.node.logs if lo <= int(log["blockNumber"], 16) <= hi]
        windows.append(Window(lo, hi, market.node.time_of(lo), parse_swaps(logs)))
    end = hours * HOUR
    return Tape(
        windows,
        start=BlockHeader(0, market.node.time_of(0)),
        end=BlockHeader(end, market.node.time_of(end)),
        seconds_per_block=1.0,
    )


async def _money(market: FakeMarket, *, hours: int = 10) -> tuple[Money, PoolBook, Tape]:
    tape, rpc = _tape(market, hours=hours), market.rpc()
    book = PoolBook(rpc)
    await book.learn_from_swaps([swap for window in tape.windows for swap in window.swaps])
    return await appraise(rpc, tape, book), book, tape


@pytest.mark.parametrize("kind", ["v2", "v3", "v4"])
async def test_every_kind_of_pool_is_identified(kind: str) -> None:
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    pool = market.pool(token, kind=kind)
    market.buy(addr(1), pool, token, amount=100, spend=1, block=10)
    _, book, _ = await _money(market)
    known = book.pools[pool]
    assert {known.token0, known.token1} == {token, WETH}
    assert book.of_token(token) == [known]


async def test_a_v4_pool_quoted_in_the_native_coin_is_identified() -> None:
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    pool = market.pool(token, ZERO_ADDRESS, kind="v4")
    market.sell(addr(1), pool, token, amount=100, receive=1, block=10)
    _, book, _ = await _money(market)
    assert (book.pools[pool].token0, book.pools[pool].token1) == (ZERO_ADDRESS, token)


async def test_a_v4_pool_is_retried_on_a_simpler_trade_when_the_first_is_ambiguous() -> None:
    """A big arbitrage nets its legs inside the PoolManager, so no transfer
    carries that pool's exact amounts."""
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    pool = market.pool(token, kind="v4")
    tangled = market.buy(addr(1), pool, token, amount=900, spend=9, block=10)
    receipt = market.node.receipts[tangled]
    receipt["logs"] = [log for log in receipt["logs"] if log["topics"][0].startswith("0x40e9")]
    market.buy(addr(1), pool, token, amount=100, spend=1, block=11)
    _, book, _ = await _money(market)
    assert pool in book.pools


async def test_the_middle_of_a_v4_route_is_not_mistaken_for_the_native_coin() -> None:
    """coin -> USDC -> token: USDC never moves, so the second pool looks like a
    coin/token one, and would make a dollar worth a million times too much."""
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    first, second = market.pool(USDC, ZERO_ADDRESS, kind="v4"), market.pool(token, USDC, kind="v4")
    assert market.pools[second][0] == USDC
    market.v4_route(addr(1), [ZERO_ADDRESS, USDC, token], [first, second], [1, 3000, 500], block=10)
    book = PoolBook(market.rpc())
    await book.learn_from_swaps(parse_swaps(market.node.logs))
    assert book.pools == {}  # nothing in this transaction tells

    market.buy(addr(2), first, USDC, amount=3000, spend=1, block=20)
    book = PoolBook(market.rpc())
    await book.learn_from_swaps(parse_swaps(market.node.logs))
    assert (book.pools[first].token0, book.pools[first].token1) == (ZERO_ADDRESS, USDC)
    assert (book.pools[second].token0, book.pools[second].token1) == (USDC, token)


async def test_a_route_is_understood_once_its_other_pool_is_known_whatever_the_order() -> None:
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    first, second = market.pool(USDC, ZERO_ADDRESS, kind="v4"), market.pool(token, USDC, kind="v4")
    route = market.v4_route(addr(1), [ZERO_ADDRESS, USDC, token], [first, second], [1, 3000, 500], block=10)
    direct = market.buy(addr(2), first, USDC, amount=3000, spend=1, block=20)
    for order in ([route, direct], [direct, route]):
        book = PoolBook(market.rpc())
        await book.learn_from_receipts({tx: market.node.receipts[tx] for tx in order})
        pairs = {pool.id: (pool.token0, pool.token1) for pool in book.pools.values()}
        assert pairs == {first: (ZERO_ADDRESS, USDC), second: (USDC, token)}


async def test_a_price_carries_no_further_than_the_trading_behind_it() -> None:
    """One dust trade can give a worthless token any price. A pool paying with
    that token must not pass for the richest market of the chain."""
    market = FakeMarket(head=10 * HOUR)
    scam, token = market.token("SCAM"), market.token("RUN")
    real, poisoned = market.pool(token), market.pool(token, scam)
    market.buy(addr(1), market.pool(scam), scam, amount=1e-6, spend=1e-3, block=5)  # 1000 coins apiece
    for i in range(3):  # with many pools, it gets its price before the others
        market.buy(addr(1), market.pool(market.token(f"T{i}"), scam), scam, amount=1, spend=1, block=6)
    for hour in range(10):
        market.buy(addr(1), real, token, amount=1000, spend=1, block=hour * HOUR + 10)
        market.buy(addr(1), poisoned, token, amount=1000, spend=5000, block=hour * HOUR + 11)
    money, _, _ = await _money(market)
    at = market.node.time_of(5 * HOUR)
    assert money.value(token, raw(token, 1000), at) == pytest.approx(1, rel=0.01)
    assert money.paid(scam, raw(scam, 5000), at) is None
    assert money.paid(token, raw(token, 2000), at) == pytest.approx(2, rel=0.01)
    assert money.paid(WETH, raw(WETH, 10**6), at) == pytest.approx(10**6)


async def test_prices_are_expressed_in_the_native_coin_through_any_path() -> None:
    market = FakeMarket(head=10 * HOUR)
    platform, meme, stable_meme = market.token("PLAT"), market.token("MEME"), market.token("SMEME")
    usdc_pool = market.pool(USDC, WETH)
    platform_pool = market.pool(platform, WETH)
    others = [market.pool(market.token(f"T{i}"), platform) for i in range(3)]
    meme_pool, stable_pool = market.pool(meme, platform), market.pool(stable_meme, USDC)
    for block in (10, 20, 30):
        market.buy(addr(1), usdc_pool, USDC, amount=3000, spend=1, block=block)  # 1 coin = 3000 $
        market.buy(addr(1), platform_pool, platform, amount=1000, spend=2, block=block)
        market.buy(addr(1), meme_pool, meme, amount=500, spend=100, block=block)
        market.buy(addr(1), stable_pool, stable_meme, amount=100, spend=30, block=block)
        for pool in others:
            token = next(t for t in market.pools[pool][:2] if t != platform)
            market.buy(addr(1), pool, token, amount=1, spend=1, block=block)
    money, _, _ = await _money(market)
    at = market.node.time_of(20)
    assert money.native_symbol == "ETH"
    assert money.value(WETH, raw(WETH, 2), at) == pytest.approx(2)
    assert money.value(USDC, raw(USDC, 1500), at) == pytest.approx(0.5, rel=1e-6)
    assert money.value(platform, raw(platform, 1000), at) == pytest.approx(2, rel=1e-6)
    assert money.value(meme, raw(meme, 500), at) == pytest.approx(0.2, rel=1e-6)
    assert money.value(stable_meme, raw(stable_meme, 100), at) == pytest.approx(0.01, rel=1e-6)
    assert money.usd(2) == pytest.approx(6000, rel=1e-6)
    assert money.value(addr(0xABC), 10, at) is None


async def test_the_price_used_is_the_one_of_the_moment() -> None:
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    pool = market.pool(token)
    market.buy(addr(1), pool, token, amount=1000, spend=1, block=100)
    market.buy(addr(1), pool, token, amount=100, spend=1, block=5 * HOUR + 100)
    money, _, _ = await _money(market)
    assert money.value(token, raw(token, 1000), market.node.time_of(0)) == pytest.approx(1)
    assert money.value(token, raw(token, 1000), market.node.time_of(6 * HOUR)) == pytest.approx(10)


async def test_pools_seen_once_or_twice_are_not_worth_a_receipt_each() -> None:
    market = FakeMarket()
    busy = market.token("BUSY")
    busy_pool = market.pool(busy, kind="v4")
    for block in range(10, 16):
        market.buy(addr(1), busy_pool, busy, amount=1000, spend=1, block=block)
    for i in range(50):
        token = market.token(f"DUST{i}")
        market.buy(addr(1), market.pool(token, kind="v4"), token, amount=1000, spend=1, block=100 + i)
    book = PoolBook(market.rpc())
    await book.learn_from_swaps(parse_swaps(market.node.logs), min_swaps=3)
    assert [pool.id for pool in book.of_token(busy)] == [busy_pool]
    assert market.node.count("eth_getTransactionReceipt") <= 3


async def test_a_slow_node_only_gets_asked_about_the_most_traded_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("snipe_rugg.radar.pools._V4_SECONDS", 0.0)
    market = FakeMarket()
    pools = {}
    for i in range(150):
        token = market.token(f"T{i}")
        pools[i] = market.pool(token, kind="v4")
        for n in range(1 + i):
            market.buy(addr(1), pools[i], token, amount=1000, spend=1, block=100 + n)
    book = PoolBook(market.rpc())
    await book.learn_from_swaps(parse_swaps(market.node.logs))
    assert set(book.pools) == {pools[i] for i in range(50, 150)}


async def test_a_marginal_pool_with_an_absurd_price_is_ignored() -> None:
    """Anyone can open a pool at any price; what matters is where the money trades."""
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    real, absurd = market.pool(token), market.pool(token, kind="v4")
    for hour in range(0, 10, 2):
        market.buy(addr(1), real, token, amount=1000, spend=1, block=hour * HOUR + 5)
    for hour in range(1, 10, 2):
        market.buy(addr(1), absurd, token, amount=1e-6, spend=1e-6, block=hour * HOUR + 5)
        market.buy(addr(1), absurd, token, amount=1e-6, spend=1e-6, block=hour * HOUR + 6)
    money, _, _ = await _money(market)
    assert money.series[token].swing == pytest.approx(1)


async def test_dust_trades_do_not_make_the_price() -> None:
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    pool = market.pool(token, kind="v2")
    market.buy(addr(1), pool, token, amount=1000, spend=1, block=5)
    for block in (6, 7, 8):
        market.buy(addr(1), pool, token, amount=2e-18, spend=1e-18, block=block)  # rounds to nonsense
    money, _, _ = await _money(market)
    assert money.value(token, raw(token, 1000), market.node.time_of(5)) == pytest.approx(1)


async def test_the_wrapped_coin_is_recognised_by_what_it_holds_not_by_its_name() -> None:
    """On an unknown chain nobody tells us which token wraps the native coin:
    it is the one whose contract holds as many native coins as it issued."""
    market = FakeMarket(head=10 * HOUR)
    market.symbols[WETH] = "WXYZ"
    impostor = market.token("WETH")
    for i in range(4):
        market.buy(addr(1), market.pool(market.token(f"A{i}"), impostor), impostor, amount=1, spend=1, block=10)
    token = market.token("RUN")
    market.buy(addr(1), market.pool(token), token, amount=1000, spend=1, block=100)
    money, _, _ = await _money(market)
    assert money.wrapped == WETH
    assert money.native_symbol == "XYZ"


async def test_a_coin_merely_named_like_a_dollar_does_not_set_the_dollar_price() -> None:
    market = FakeMarket(head=10 * HOUR)
    joke, second_dollar = market.token("USDUC"), market.token("USDT0")
    usdc_pool, usdt_pool, joke_pool = (market.pool(t, WETH) for t in (USDC, second_dollar, joke))
    for block in range(10, 40):
        market.buy(addr(1), usdc_pool, USDC, amount=3000, spend=1, block=block)
        market.buy(addr(1), usdt_pool, second_dollar, amount=3010, spend=1, block=block)
        for _ in range(2 if block < 38 else 1):
            market.buy(addr(1), joke_pool, joke, amount=90_000, spend=1, block=block)
    money, _, _ = await _money(market)
    assert money.usd(1) == pytest.approx(3005, rel=0.01)
    assert money.stables == {USDC, second_dollar}
    assert not money.is_money(joke)


async def test_a_token_named_like_a_dollar_that_takes_off_is_not_one() -> None:
    """Even when it is the busiest: a real dollar barely moves against the coin."""
    market = FakeMarket(head=10 * HOUR)
    usdc_pool, meme = market.pool(USDC, WETH), market.token("HONEY")
    meme_pool = market.pool(meme)
    market.buy(addr(1), usdc_pool, USDC, amount=3000, spend=1, block=10)
    for hour in range(9):
        for i in range(5):
            market.buy(addr(1), meme_pool, meme, amount=1000 / 2**hour, spend=1, block=hour * HOUR + 20 + i)
    money, _, _ = await _money(market)
    assert money.usd(1) == pytest.approx(3000, rel=0.01)
    assert not money.is_money(meme)


async def test_a_chain_without_any_known_stable_has_no_dollar_price() -> None:
    market = FakeMarket(head=10 * HOUR)
    token = market.token("RUN")
    market.buy(addr(1), market.pool(token), token, amount=1000, spend=1, block=100)
    money, _, _ = await _money(market)
    assert money.usd(1) is None
