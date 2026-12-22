"""What a wallet really did over the period: every trade, priced, win or lose."""
from __future__ import annotations

import pytest

from snipe_rugg.evm.abi import ZERO_ADDRESS
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.rpc import EvmRpc
from snipe_rugg.radar.money import Money, appraise
from snipe_rugg.radar.pools import PoolBook
from snipe_rugg.radar.tape import Tape, record_tape
from snipe_rugg.radar.trades import WalletRecord, read_ledger
from tests.evm_market import USDC, WETH, FakeMarket, raw
from tests.evm_node import addr

DAY, HOUR = 86_400, 3600
ALICE, BOB = addr(0xA11CE), addr(0xB0B)


def _market(**options: object) -> FakeMarket:
    market = FakeMarket(head=2 * DAY, **options)
    usdc = market.pool(USDC, WETH)
    for block in range(DAY, 2 * DAY, 600):
        market.buy(addr(0x999), usdc, USDC, amount=3000, spend=1, block=block)
    return market


async def _survey(rpc: EvmRpc) -> tuple[PoolBook, Money, Tape]:
    tape = await record_tape(rpc, BlockClock(rpc), lookback=DAY, samples=24)
    book = PoolBook(rpc)
    await book.learn_from_swaps(swap for window in tape.windows for swap in window.swaps)
    return book, await appraise(rpc, tape, book), tape


async def _records(market: FakeMarket, *wallets: str, **options: object) -> dict[str, WalletRecord]:
    rpc = market.rpc()
    book, money, tape = await _survey(rpc)
    return (await read_ledger(rpc, book, money, tape, list(wallets), **options)).records


async def test_a_closed_position_gives_its_real_profit() -> None:
    market = _market()
    token = market.token("RUN")
    pool = market.pool(token)
    market.buy(ALICE, pool, token, amount=1000, spend=1, block=DAY + HOUR)
    market.sell(ALICE, pool, token, amount=400, receive=2, block=DAY + 2 * HOUR)
    market.sell(ALICE, pool, token, amount=600, receive=3, block=DAY + 3 * HOUR)
    [position] = (await _records(market, ALICE))[ALICE].positions
    assert position.token == token
    assert (position.cost, position.proceeds, position.open_value) == pytest.approx((1, 5, 0))
    assert position.profit == pytest.approx(4)
    assert position.won is True
    assert position.held_seconds == 2 * HOUR


async def test_losses_count_too() -> None:
    market = _market()
    record = None
    for i, (spent, got) in enumerate([(1, 3), (1, 0.2), (2, 0.5), (1, 1.01)]):
        token = market.token(f"T{i}")
        pool = market.pool(token)
        market.buy(ALICE, pool, token, amount=1000, spend=spent, block=DAY + HOUR + i)
        market.sell(ALICE, pool, token, amount=1000, receive=got, block=DAY + 2 * HOUR + i)
    record = (await _records(market, ALICE))[ALICE]
    assert (record.wins, record.losses) == (1, 3)  # breaking even is not a win: gas and fees come on top
    assert record.win_rate == pytest.approx(0.25)
    assert record.profit == pytest.approx(3 - 1 + 0.2 - 1 + 0.5 - 2 + 1.01 - 1)
    assert record.invested == pytest.approx(5)


async def test_what_is_still_held_counts_at_todays_price() -> None:
    market = _market()
    token = market.token("RUN")
    pool = market.pool(token)
    market.buy(ALICE, pool, token, amount=1000, spend=1, block=DAY + HOUR)
    market.sell(ALICE, pool, token, amount=500, receive=1, block=DAY + 2 * HOUR)
    for i in range(40):  # others keep trading at five times the entry price
        market.buy(addr(0x100 + i), pool, token, amount=200, spend=1, block=2 * DAY - 3000 + i * 60)
    [position] = (await _records(market, ALICE))[ALICE].positions
    assert position.open_value == pytest.approx(2.5, rel=0.01)
    assert position.profit == pytest.approx(1 + 2.5 - 1, rel=0.01)


async def test_holding_a_dead_token_is_a_loss() -> None:
    market = _market()
    token = market.token("DEAD")
    pool = market.pool(token)
    market.buy(ALICE, pool, token, amount=1000, spend=1, block=DAY + 1)
    market.buy(BOB, pool, token, amount=100, spend=9, block=DAY + 2)  # nobody ever traded it again
    [position] = (await _records(market, ALICE, dead_after=6 * HOUR))[ALICE].positions
    assert position.open_value == 0
    assert position.won is False


async def test_a_bag_nobody_could_absorb_is_not_a_fortune() -> None:
    """Unrealised gains are capped by what the market actually trades."""
    market = _market()
    token = market.token("THIN")
    pool = market.pool(token)
    market.buy(ALICE, pool, token, amount=1_000_000, spend=1, block=DAY + HOUR)
    for i in range(10):
        market.buy(addr(0x100 + i), pool, token, amount=10, spend=0.1, block=2 * DAY - 600 + i * 30)
    [position] = (await _records(market, ALICE))[ALICE].positions
    assert position.open_value <= 1.0  # not 10,000


async def test_tokens_that_came_from_elsewhere_are_not_judged() -> None:
    market = _market()
    token = market.token("RUN")
    pool = market.pool(token)
    market.transfer(token, BOB, ALICE, amount=1000, block=DAY + HOUR)
    market.sell(ALICE, pool, token, amount=1000, receive=7, block=DAY + 2 * HOUR)
    record = (await _records(market, ALICE))[ALICE]
    assert [p.won for p in record.positions] == [None]
    assert (record.wins, record.losses, record.win_rate) == (0, 0, None)
    assert record.profit == 0  # money made on a gift says nothing about buying well
    assert [(m.other, m.amount) for m in record.movements] == [(BOB, raw(token, 1000))]


async def test_tokens_moved_away_leave_the_result_unknown() -> None:
    market = _market()
    token = market.token("RUN")
    pool = market.pool(token)
    market.buy(ALICE, pool, token, amount=1000, spend=1, block=DAY + HOUR)
    market.transfer(token, ALICE, BOB, amount=1000, block=DAY + 2 * HOUR)
    record = (await _records(market, ALICE))[ALICE]
    assert [p.won for p in record.positions] == [None]
    assert [(m.other, m.amount) for m in record.movements] == [(BOB, -raw(token, 1000))]


async def test_a_purchase_somebody_else_made_for_the_wallet_is_not_its_own() -> None:
    """Buying worthless tokens "to" a famous wallet is a known way to bait those who copy it."""
    market = _market()
    token = market.token("BAIT")
    market.buy(ALICE, market.pool(token), token, amount=1000, spend=1, block=DAY + HOUR, sender=BOB)
    record = (await _records(market, ALICE))[ALICE]
    assert record.positions == []
    assert [m.other for m in record.movements] == [BOB]


async def test_a_wallet_that_always_buys_through_a_service_is_judged_on_it() -> None:
    """Trading bots and relayers send the transaction; the wallet still sells for itself."""
    market = _market()
    for i in range(4):
        token = market.token(f"T{i}")
        pool = market.pool(token)
        market.buy(ALICE, pool, token, amount=1000, spend=1, block=DAY + HOUR + i, sender=addr(0xB07))
        market.sell(ALICE, pool, token, amount=1000, receive=3, block=DAY + 2 * HOUR + i)
    record = (await _records(market, ALICE))[ALICE]
    assert (record.wins, record.losses, record.tokens_bought) == (4, 0, 4)
    assert record.movements == []


async def test_baits_stay_out_of_an_active_wallets_record() -> None:
    market = _market()
    for i in range(6):
        token = market.token(f"T{i}")
        pool = market.pool(token)
        own = i % 2 == 0
        market.buy(ALICE, pool, token, amount=1000, spend=1, block=DAY + HOUR + i, sender=None if own else BOB)
        if own:
            market.sell(ALICE, pool, token, amount=1000, receive=3, block=DAY + 2 * HOUR + i)
    record = (await _records(market, ALICE))[ALICE]
    assert (record.wins, record.tokens_bought) == (3, 3)
    assert len(record.movements) == 3


async def test_with_too_much_to_read_the_calmest_wallets_are_read_first() -> None:
    market = _market()
    token = market.token("RUN")
    pool = market.pool(token)
    for i in range(40):
        market.buy(BOB, pool, token, amount=10, spend=0.1, block=DAY + HOUR + i * 20)
    for i in range(20):
        market.buy(ALICE, pool, token, amount=10, spend=0.1, block=DAY + HOUR + i)
    records = await _records(market, BOB, ALICE, max_receipts=50)
    assert (records[BOB].not_read, records[ALICE].not_read) == (True, False)
    assert records[ALICE].tokens_bought == 1


async def test_paying_in_dollars_through_a_relayer_is_still_a_purchase() -> None:
    market = _market()
    token = market.token("RUN")
    pool = market.pool(token, USDC)
    market.buy(ALICE, pool, token, amount=1000, spend=3000, block=DAY + HOUR, sender=addr(0x4E1A))
    market.sell(ALICE, pool, token, amount=1000, receive=6000, block=DAY + 2 * HOUR)
    [position] = (await _records(market, ALICE))[ALICE].positions
    assert (position.cost, position.proceeds) == pytest.approx((1, 2), rel=0.01)


async def test_swapping_one_token_for_another_closes_one_position_and_opens_the_next() -> None:
    market = _market()
    first, second = market.token("ONE"), market.token("TWO")
    pool_one, pool_two = market.pool(first), market.pool(second)
    market.buy(ALICE, pool_one, first, amount=1000, spend=1, block=DAY + HOUR)
    tx = market.sell(ALICE, pool_one, first, amount=1000, receive=4, block=DAY + 2 * HOUR)
    market.buy(ALICE, pool_two, second, amount=500, spend=4, block=DAY + 2 * HOUR, tx=tx)
    positions = {p.token: p for p in (await _records(market, ALICE))[ALICE].positions}
    assert positions[first].proceeds == pytest.approx(4)
    assert positions[second].cost == pytest.approx(4)


async def test_purchases_on_a_launch_curve_cost_what_was_sent() -> None:
    market = _market()
    token, curve = market.token("CURVED"), addr(0xCC)
    tx = market.transfer(token, curve, ALICE, amount=1000, block=DAY + HOUR)
    market.node.seal_receipt(tx, sender=ALICE, to=curve, value=raw(WETH, 0.5))
    pool = market.pool(token)
    market.sell(ALICE, pool, token, amount=1000, receive=2, block=DAY + 5 * HOUR)
    [position] = (await _records(market, ALICE))[ALICE].positions
    assert (position.cost, position.proceeds) == pytest.approx((0.5, 2))


async def test_a_sale_back_to_the_curve_has_no_visible_price() -> None:
    market = _market()
    token, curve = market.token("CURVED"), addr(0xCC)
    tx = market.transfer(token, curve, ALICE, amount=1000, block=DAY + HOUR)
    market.node.seal_receipt(tx, sender=ALICE, to=curve, value=raw(WETH, 0.5))
    tx = market.transfer(token, ALICE, curve, amount=1000, block=DAY + 2 * HOUR)
    market.node.seal_receipt(tx, sender=ALICE, to=curve)
    [position] = (await _records(market, ALICE))[ALICE].positions
    assert position.won is None  # neither a win nor a loss: the coins it got left no event


async def test_a_wallet_trading_all_day_is_only_counted() -> None:
    market = _market()
    token = market.token("CHURN")
    pool = market.pool(token)
    for i in range(300):
        market.buy(ALICE, pool, token, amount=10, spend=0.1, block=DAY + HOUR + i * 20)
    market.buy(BOB, pool, token, amount=10, spend=0.1, block=DAY + HOUR)
    records = await _records(market, ALICE, BOB, max_transactions=100)
    assert (records[ALICE].transactions, records[ALICE].too_busy, records[ALICE].positions) == (300, True, [])
    assert (records[BOB].transactions, records[BOB].too_busy) == (1, False)


async def test_an_expensive_period_is_read_from_its_end_and_says_so() -> None:
    market = _market(max_span=500)
    token = market.token("RUN")
    pool = market.pool(token)
    market.buy(ALICE, pool, token, amount=10, spend=1, block=DAY + 10)
    market.buy(ALICE, pool, token, amount=10, spend=1, block=2 * DAY - 10)
    record = (await _records(market, ALICE, max_calls=100))[ALICE]
    assert record.since == pytest.approx(market.node.time_of(2 * DAY - 50 * 500), abs=600)
    assert record.transactions == 1


async def test_nodes_refusing_long_wallet_lists_get_shorter_ones() -> None:
    market = _market(max_topics=32)
    token = market.token("RUN")
    pool = market.pool(token)
    wallets = [addr(0x1000 + i) for i in range(70)]
    for i, wallet in enumerate(wallets):
        market.buy(wallet, pool, token, amount=10, spend=1, block=DAY + HOUR + i)
    records = await _records(market, *wallets)
    assert [records[w].transactions for w in wallets] == [1] * 70


async def test_dealing_in_coins_and_dollars_is_not_a_position() -> None:
    market = _market()
    usdc = next(iter(market.pools))
    market.buy(ALICE, usdc, USDC, amount=3000, spend=1, block=DAY + HOUR)
    record = (await _records(market, ALICE))[ALICE]
    assert record.positions == []
    assert record.transactions == 0


async def test_native_coin_pools_are_priced_like_the_others() -> None:
    market = _market()
    token = market.token("RUN")
    pool = market.pool(token, ZERO_ADDRESS, kind="v4")
    market.buy(ALICE, pool, token, amount=1000, spend=1, block=DAY + HOUR)
    market.sell(ALICE, pool, token, amount=1000, receive=2, block=DAY + 2 * HOUR)
    [position] = (await _records(market, ALICE))[ALICE].positions
    assert position.profit == pytest.approx(1)
