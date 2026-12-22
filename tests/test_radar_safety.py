"""Can the people who bought this token get their money back?"""
from __future__ import annotations

import pytest

from snipe_rugg.evm.abi import DEAD_ADDRESS, ZERO_ADDRESS, encode_address
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.tokens import describe_tokens
from snipe_rugg.radar.money import appraise
from snipe_rugg.radar.pools import PoolBook
from snipe_rugg.radar.safety import IMPLEMENTATION_SLOT, Level, Safety, check_token
from snipe_rugg.radar.tape import record_tape
from tests.evm_launches import DAY, HOUR, LAUNCH, launch_market
from tests.evm_market import WETH, FakeMarket, climb, run_up
from tests.evm_node import addr

BLACKLIST, SET_TAXES, MINT = "63f9f92be4", "63c647b20e", "6340c10f19"
OWNER = addr(0x0123)
LAST = 3 * DAY


class Coin:
    """A token launched four hours ago and traded ever since."""

    def __init__(self, *, kind: str = "v3", sells: bool = True, tax: tuple[float, float] = (0.0, 0.0)) -> None:
        self.market = launch_market()
        self.born = LAST - 4 * HOUR
        self.token = self.market.token("COIN", born=self.born)
        self.pool = self.market.pool(self.token, kind=kind)
        self.market.taxes[self.token] = tax
        self.market.liquidity[self.pool] = 10**27
        self.market.holdings[WETH, self.pool] = 20
        self.market.node.codes[self.token] = "0x6080"
        prices = climb(LAUNCH, 10 * LAUNCH, 100)
        self.buyers = run_up(self.market, self.pool, self.token, start=self.born + 30, prices=prices, sells=sells)

    async def check(self) -> Safety:
        return await _check(self.market, self.token)


async def _check(market: FakeMarket, token: str) -> Safety:
    rpc = market.rpc()
    clock, book = BlockClock(rpc), PoolBook(rpc)
    tape = await record_tape(rpc, clock, lookback=DAY, samples=24)
    await book.learn_from_swaps(swap for window in tape.windows for swap in window.swaps)
    money = await appraise(rpc, tape, book)
    return await check_token(rpc, clock, book, money, (await describe_tokens(rpc, [token]))[token])


def _of(safety: Safety, name: str) -> tuple[Level, str]:
    found = {check.name: (check.level, check.detail) for check in safety.checks}
    return found[name]


async def test_the_liquidity_is_gone() -> None:
    """Seen live on Ink: "selling $210 lowers its price by 10%", for a pool emptied half an hour before."""
    coin = Coin(kind="v4")
    coin.market.withdraw(coin.pool, block=LAST - HOUR)
    safety = await coin.check()
    level, detail = _of(safety, "liquidity")
    assert level is Level.DANGER
    assert "withdrawn" in detail
    assert "nobody can sell" in detail


async def test_an_address_without_any_code() -> None:
    market = launch_market()
    safety = await _check(market, addr(0xDEAD5))
    assert _of(safety, "code")[0] is Level.UNKNOWN
    assert _of(safety, "owner")[0] is Level.UNKNOWN


async def test_a_token_people_do_sell() -> None:
    safety = await Coin().check()
    level, detail = _of(safety, "sales")
    assert level is Level.OK
    assert "33 wallets" in detail
    assert safety.level is not Level.DANGER


async def test_nothing_is_ever_called_safe() -> None:
    """Checks find known tricks. New ones appear every week."""
    coin = Coin()
    safety = await coin.check()
    text = safety.summary.lower()
    assert "guarantee" in text
    assert "is safe" not in text


async def test_a_token_that_can_only_be_bought() -> None:
    coin = Coin(sells=False)
    coin.market.blocked[coin.token] = {coin.pool}
    safety = await coin.check()
    level, detail = _of(safety, "sales")
    assert level is Level.DANGER
    assert "sell" in detail
    assert safety.level is Level.DANGER
    assert detail in safety.summary


async def test_a_trap_that_closed_after_the_first_sales() -> None:
    """The classic: a few sales to reassure everybody, then the door shuts."""
    coin = Coin()
    coin.market.blocked[coin.token] = {coin.pool}
    level, detail = _of(await coin.check(), "sales")
    assert level is Level.DANGER
    assert "no longer" in detail


async def test_nobody_sold_yet_but_nothing_prevents_it() -> None:
    level, detail = _of(await Coin(sells=False).check(), "sales")
    assert level is Level.WARNING
    assert "nobody" in detail.lower()


async def test_only_crumbs_can_be_sold() -> None:
    coin = Coin(sells=False)
    held = min(coin.market.holdings[coin.token, buyer] for buyer in coin.buyers)
    coin.market.largest_transfer[coin.token] = held / 5
    level, detail = _of(await coin.check(), "sales")
    assert level is Level.WARNING
    assert "small" in detail


@pytest.mark.parametrize(
    ("tax", "level"), [((0.0, 0.0), Level.OK), ((0.05, 0.08), Level.WARNING), ((0.05, 0.40), Level.DANGER)]
)
async def test_the_tax_is_the_one_people_really_paid(tax: tuple[float, float], level: Level) -> None:
    found, detail = _of(await Coin(tax=tax).check(), "tax")
    assert found is level
    if level is not Level.OK:
        assert f"{tax[0]:.0%} on purchases" in detail
        assert f"{tax[1]:.0%} on sales" in detail


async def test_an_owner_who_can_still_change_the_rules() -> None:
    coin = Coin()
    coin.market.node.codes[coin.token] = "0x6080" + BLACKLIST + "14" + SET_TAXES + "14"
    coin.market.owners[coin.token] = OWNER
    level, detail = _of(await coin.check(), "owner")
    assert level is Level.WARNING
    assert "block wallets" in detail
    assert "change the tax" in detail
    assert "create" not in detail


async def test_an_owner_who_gave_up_control() -> None:
    coin = Coin()
    coin.market.node.codes[coin.token] = "0x6080" + BLACKLIST + "14"
    for nobody in (ZERO_ADDRESS, DEAD_ADDRESS):
        coin.market.owners[coin.token] = nobody
        level, detail = _of(await coin.check(), "owner")
        assert level is Level.OK
        assert "gave up" in detail


async def test_powers_without_a_known_owner_are_still_powers() -> None:
    coin = Coin()
    coin.market.node.codes[coin.token] = "0x6080" + MINT + "14"
    level, detail = _of(await coin.check(), "owner")
    assert level is Level.WARNING
    assert "create more tokens" in detail


async def test_a_clone_is_judged_on_the_code_it_runs() -> None:
    """Launchpads deploy a 45-byte copy that forwards everything to one shared contract."""
    coin, shared = Coin(), addr(0xFACADE)
    coin.market.node.codes[coin.token] = f"0x363d3d373d3d3d363d73{shared[2:]}5af43d82803e903d91602b57fd5bf3"
    coin.market.node.codes[shared] = "0x6080" + BLACKLIST + "14"
    coin.market.node.births[shared] = 1
    coin.market.owners[coin.token] = OWNER
    level, detail = _of(await coin.check(), "owner")
    assert level is Level.WARNING
    assert "block wallets" in detail


async def test_code_that_can_be_replaced() -> None:
    coin = Coin()
    coin.market.node.storage[coin.token, IMPLEMENTATION_SLOT] = "0x" + encode_address(addr(0xBEEF))
    level, detail = _of(await coin.check(), "code")
    assert level is Level.WARNING
    assert "replaced" in detail


async def test_supply_in_a_few_hands() -> None:
    coin = Coin()
    for i in range(5):
        coin.market.transfer(coin.token, coin.token, addr(0xAA00 + i), amount=150_000_000, block=coin.born + 10)
    level, detail = _of(await coin.check(), "holders")
    assert level is Level.DANGER
    assert "hold 83%" in detail  # 75%, and the five largest of the other buyers


async def test_what_pools_and_burn_addresses_hold_belongs_to_nobody() -> None:
    coin = Coin()
    coin.market.transfer(coin.token, coin.token, DEAD_ADDRESS, amount=500_000_000, block=coin.born + 10)
    coin.market.transfer(coin.token, coin.token, coin.pool, amount=400_000_000, block=coin.born + 10)
    level, _ = _of(await coin.check(), "holders")
    assert level is Level.OK


async def test_a_market_too_small_to_get_out_of() -> None:
    coin = Coin()
    deep_level, deep = _of(await coin.check(), "liquidity")
    assert deep_level is Level.OK
    assert "$" in deep
    small = Coin()
    small.market.liquidity[small.pool] = 10**21
    for i in range(6):  # the latest trades tell the current liquidity
        small.market.buy(addr(0x77 + i), small.pool, small.token, amount=0.01 / LAUNCH, spend=0.1, block=LAST - 60 + i)
    level, _ = _of(await small.check(), "liquidity")
    assert level is Level.DANGER


async def test_next_to_no_liquidity_is_not_told_as_zero_dollars() -> None:
    """Seen live: "selling $0 lowers its price by 10%"."""
    dust = Coin()
    dust.market.liquidity[dust.pool] = 10**18
    for i in range(6):
        dust.market.buy(addr(0x77 + i), dust.pool, dust.token, amount=0.01 / LAUNCH, spend=0.1, block=LAST - 60 + i)
    level, detail = _of(await dust.check(), "liquidity")
    assert level is Level.DANGER
    assert "$0" not in detail
    assert "less than $1" in detail


async def test_liquidity_of_an_old_style_pool_burnt_or_not() -> None:
    burnt, kept = Coin(kind="v2"), Coin(kind="v2")
    burnt.market.shares[burnt.pool] = {DEAD_ADDRESS: 99, OWNER: 1}
    kept.market.shares[kept.pool] = {DEAD_ADDRESS: 1, OWNER: 99}
    assert _of(await burnt.check(), "withdrawal")[0] is Level.OK
    level, detail = _of(await kept.check(), "withdrawal")
    assert level is Level.WARNING
    assert "withdraw" in detail


async def test_what_could_not_be_checked_is_said() -> None:
    coin = Coin()
    refuse = coin.market.node.call_handler
    coin.market.node.call_handler = lambda request: (
        None if request["data"].startswith(("0xa9059cbb", "0x70a08231")) else refuse(request)
    )
    safety = await coin.check()
    assert _of(safety, "holders")[0] is Level.UNKNOWN
    assert _of(safety, "sales")[0] is Level.OK  # real sales were seen: no need to simulate one


async def test_a_token_without_any_market() -> None:
    market = launch_market()
    token = market.token("GHOST", born=LAST - HOUR)
    safety = await _check(market, token)
    assert _of(safety, "sales")[0] is Level.UNKNOWN
    assert _of(safety, "liquidity")[0] is Level.UNKNOWN


async def test_a_quiet_token_is_read_further_back() -> None:
    """Its last trades were yesterday."""
    market = launch_market()
    token = market.token("QUIET", born=LAST - 30 * HOUR)
    pool = market.pool(token)
    run_up(market, pool, token, start=LAST - 30 * HOUR + 60, prices=climb(LAUNCH, 5 * LAUNCH, 60))
    assert _of(await _check(market, token), "sales")[0] is Level.OK
