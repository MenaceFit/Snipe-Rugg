from __future__ import annotations

import pytest

from snipe_rugg.evm.abi import ZERO_ADDRESS
from snipe_rugg.evm.decode import parse_swaps
from snipe_rugg.radar.early import EarlyTrading, read_early_trading
from snipe_rugg.radar.money import Money, PriceSeries
from snipe_rugg.radar.pools import PoolBook
from tests.evm_market import ROUTER, USDC, WETH, FakeMarket, raw
from tests.evm_node import addr, tx_hash

ALICE, BOB, CAROL, DEV = addr(0xA1), addr(0xB2), addr(0xC3), addr(0xDE)


async def _read(market: FakeMarket, token: str, *, knows: list[str] | None = None, to_block: int = 1000) -> EarlyTrading:
    rpc = market.rpc()
    book = PoolBook(rpc)
    swaps = parse_swaps(market.node.logs)
    await book.learn_from_swaps([s for s in swaps if knows is None or s.pool in knows])
    money = Money(wrapped=WETH, native_symbol="ETH", stables=frozenset({USDC}), usd_per_native=3000)
    money.series[USDC] = PriceSeries([0], [10**18 / 3000 / 10**6])
    return await read_early_trading(
        rpc, book, money, token, from_block=1, to_block=to_block, time_of=market.node.time_of
    )


@pytest.mark.parametrize("kind", ["v2", "v3", "v4"])
async def test_buyers_and_what_they_paid(kind: str) -> None:
    market = FakeMarket()
    token = market.token("RUN", creator=DEV)
    pool = market.pool(token, kind=kind)
    market.buy(ALICE, pool, token, amount=1000, spend=0.5, block=10)
    market.buy(BOB, pool, token, amount=1000, spend=1, block=20)
    market.sell(ALICE, pool, token, amount=400, receive=0.6, block=30)
    early = await _read(market, token)
    assert [(b.wallet, b.block, b.cost) for b in early.buys] == [
        (ALICE, 10, pytest.approx(0.5)),
        (BOB, 20, pytest.approx(1.0)),
    ]
    assert early.buys[0].amount == raw(token, 1000)
    assert early.buys[0].price == pytest.approx(0.0005)
    assert early.buys[0].timestamp == market.node.time_of(10)
    assert early.sellers == {ALICE}


async def test_a_purchase_in_dollars_is_valued_in_the_native_coin() -> None:
    market = FakeMarket()
    token = market.token("RUN")
    market.buy(ALICE, market.pool(token, USDC), token, amount=1000, spend=600, block=10)
    early = await _read(market, token)
    assert early.buys[0].cost == pytest.approx(0.2)


async def test_one_transaction_buying_for_several_wallets_is_shared_between_them() -> None:
    market = FakeMarket()
    token = market.token("RUN")
    pool = market.pool(token)
    market.buy(DEV, pool, token, amount=1000, spend=1, block=10, split={ALICE: 0.75, BOB: 0.25})
    early = await _read(market, token)
    assert {b.wallet: (b.cost, b.shared_by) for b in early.buys} == {
        ALICE: (pytest.approx(0.75), 2),
        BOB: (pytest.approx(0.25), 2),
    }


async def test_the_wallet_taking_a_tax_on_every_purchase_is_not_a_buyer() -> None:
    market = FakeMarket()
    token = market.token("TAXED")
    pool, tax = market.pool(token), addr(0x7A)
    for i in range(12):
        market.buy(addr(0x100 + i), pool, token, amount=100, spend=0.1, block=10 + i, split={addr(0x100 + i): 0.95, tax: 0.05})
    early = await _read(market, token)
    assert tax not in {b.wallet for b in early.buys}
    assert len(early.buys) == 12
    assert early.buys[0].cost == pytest.approx(0.095)


async def test_a_pool_nobody_told_us_about_is_found_through_a_receipt() -> None:
    market = FakeMarket()
    token = market.token("RUN")
    first, later = market.pool(token, kind="v4"), market.pool(token)
    for i in range(5):
        market.buy(addr(0x100 + i), first, token, amount=1000, spend=0.1, block=10 + i)
    market.buy(ALICE, later, token, amount=1000, spend=1, block=500)
    early = await _read(market, token, knows=[later])
    assert len(early.buys) == 6
    assert early.buys[0].cost == pytest.approx(0.1)


async def test_purchases_on_a_bonding_curve_are_priced_by_what_the_transaction_paid() -> None:
    """Launchpads sell the first tokens from their own contract, which emits no
    known swap event; the coins sent with the transaction are the price."""
    market = FakeMarket()
    curve = addr(0xCCC)
    market.node.births[curve] = 1
    token = market.token("CURVE")
    for i in range(4):
        tx = market.transfer(token, curve, addr(0x100 + i), amount=10_000, block=10 + i, tx=tx_hash(0xAAA0 + i))
        market.node.seal_receipt(tx, sender=addr(0x100 + i), to=curve, value=raw(WETH, 0.02))
    early = await _read(market, token)
    assert [b.cost for b in early.buys] == [pytest.approx(0.02)] * 4
    assert all(b.on_curve for b in early.buys)


async def test_purchases_on_a_curve_paid_in_dollars() -> None:
    market = FakeMarket()
    curve = addr(0xCCC)
    market.node.births[curve] = 1
    token = market.token("CURVE")
    for i in range(4):
        buyer, tx = addr(0x100 + i), tx_hash(0xAAA0 + i)
        market.transfer(USDC, buyer, curve, amount=30, block=10 + i, tx=tx)
        market.transfer(token, curve, buyer, amount=10_000, block=10 + i, tx=tx)
        market.node.seal_receipt(tx, sender=buyer, to=curve)
    early = await _read(market, token)
    assert [b.cost for b in early.buys] == [pytest.approx(0.01)] * 4


async def test_free_tokens_are_not_purchases_but_are_remembered() -> None:
    market = FakeMarket()
    token = market.token("RUN", creator=DEV)
    for i in range(5):
        market.transfer(token, DEV, addr(0x100 + i), amount=5000, block=10 + i)
    market.buy(ALICE, market.pool(token), token, amount=1000, spend=1, block=20)
    early = await _read(market, token)
    assert [b.wallet for b in early.buys] == [ALICE]
    assert {g.wallet for g in early.gifts if g.sender == DEV} == {addr(0x100 + i) for i in range(5)}


async def test_contracts_moving_the_tokens_are_not_buyers() -> None:
    market = FakeMarket()
    token = market.token("RUN")
    pool = market.pool(token)
    tx = market.buy(ALICE, pool, token, amount=1000, spend=1, block=20, split={ROUTER: 1.0})
    market.transfer(token, ROUTER, ALICE, amount=1000, block=20, tx=tx)
    market.transfer(token, ZERO_ADDRESS, pool, amount=10**6, block=21)
    early = await _read(market, token)
    assert [b.wallet for b in early.buys] == [ALICE]


async def test_reading_stops_at_a_reasonable_number_of_events_keeping_the_first() -> None:
    market = FakeMarket(max_span=100)
    token = market.token("HOT")
    pool = market.pool(token)
    for block in range(1, 900):
        market.buy(addr(0x1000 + block), pool, token, amount=10, spend=0.01, block=block)
    rpc = market.rpc()
    book = PoolBook(rpc)
    await book.learn_from_swaps(parse_swaps(market.node.logs))
    money = Money(wrapped=WETH, native_symbol="ETH")
    early = await read_early_trading(
        rpc, book, money, token, from_block=1, to_block=1000, time_of=market.node.time_of, max_transfers=300
    )
    assert 300 <= len(early.buys) <= 420
    assert early.buys[0].block == 1
    assert early.to_block < 1000
