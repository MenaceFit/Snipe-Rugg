"""Which trades of followed wallets are worth waking somebody up for?"""
from __future__ import annotations

import pytest

from snipe_rugg.radar.desk import Desk, Kind, Signal
from snipe_rugg.radar.trades import Trade
from tests.evm_node import addr

ANN, BOB, CID, TWIN = addr(0xA), addr(0xB), addr(0xC), addr(0xD)
COIN, OTHER = addr(0x70001), addr(0x70002)
NOON = 1_700_000_000
HOUR = 3600


def buy(wallet: str, token: str = COIN, *, at: int = NOON, amount: int = 1000, coins: float | None = 0.1) -> Trade:
    return Trade(wallet, token, True, amount, coins, at, "0x1", block=at)


def sell(
    wallet: str, token: str = COIN, *, at: int = NOON + HOUR, amount: int = 1000, coins: float | None = 0.1
) -> Trade:
    return Trade(wallet, token, False, amount, coins, at, "0x2", block=at)


def _kinds(desk: Desk, *trades: Trade) -> list[Kind | None]:
    signals: list[Signal | None] = [desk.see(trade) for trade in trades]
    return [signal.kind if signal else None for signal in signals]


def test_a_first_purchase_is_worth_knowing_and_the_next_ones_are_not() -> None:
    assert _kinds(Desk(), buy(ANN), buy(ANN, at=NOON + 60), buy(ANN, OTHER)) == [Kind.BUY, None, Kind.BUY]


def test_several_people_on_one_token() -> None:
    desk = Desk()
    desk.see(buy(ANN))
    signal = desk.see(buy(BOB, at=NOON + HOUR))
    assert signal is not None
    assert (signal.kind, signal.people, signal.wallets) == (Kind.CONVERGENCE, 2, (BOB, ANN))
    third = desk.see(buy(CID, at=NOON + 2 * HOUR))
    assert third is not None
    assert (third.kind, third.people) == (Kind.CONVERGENCE, 3)


def test_linked_wallets_are_one_person() -> None:
    """Somebody buying from two wallets agrees with nobody but themselves."""
    desk = Desk()
    desk.groups = {ANN: ANN, TWIN: ANN}
    assert _kinds(desk, buy(ANN), buy(TWIN, at=NOON + 60)) == [Kind.BUY, None]


def test_purchases_far_apart_are_not_a_convergence() -> None:
    desk = Desk(window=6 * HOUR)
    assert _kinds(desk, buy(ANN), buy(BOB, at=NOON + 7 * HOUR)) == [Kind.BUY, Kind.BUY]


def test_leaving_is_told_once() -> None:
    desk = Desk()
    desk.see(buy(ANN, amount=1000))
    assert _kinds(desk, sell(ANN, amount=300), sell(ANN, amount=300), sell(ANN, amount=300)) == [None, Kind.EXIT, None]


def test_who_is_still_in_when_somebody_leaves() -> None:
    desk = Desk()
    desk.see(buy(ANN))
    desk.see(buy(BOB))
    signal = desk.see(sell(ANN))
    assert signal is not None
    assert (signal.kind, signal.wallets, signal.people) == (Kind.EXIT, (ANN,), 1)  # one person remains


def test_a_sale_of_something_never_seen_bought_says_nothing() -> None:
    assert _kinds(Desk(), sell(ANN)) == [None]


def test_coming_back_after_leaving_is_a_new_purchase() -> None:
    desk = Desk()
    assert _kinds(desk, buy(ANN), sell(ANN), buy(ANN, at=NOON + 2 * HOUR)) == [Kind.BUY, Kind.EXIT, Kind.BUY]


def test_somebody_who_left_no_longer_counts() -> None:
    desk = Desk()
    assert _kinds(desk, buy(ANN), sell(ANN), buy(BOB, at=NOON + 2 * HOUR)) == [Kind.BUY, Kind.EXIT, Kind.BUY]


def test_leaving_tells_what_it_brought() -> None:
    desk = Desk()
    desk.see(buy(ANN, amount=1000, coins=0.1))
    desk.see(buy(ANN, amount=1000, coins=0.3))
    signal = desk.see(sell(ANN, amount=1000, coins=0.6))  # bought at 0.0002 a piece, sold at 0.0006
    assert signal is not None
    assert signal.multiple == pytest.approx(3)


@pytest.mark.parametrize(("paid", "received"), [(None, 0.6), (0.4, None)])
def test_what_it_brought_is_unknown_when_a_price_is_missing(paid: float | None, received: float | None) -> None:
    desk = Desk()
    desk.see(buy(ANN, coins=paid))
    signal = desk.see(sell(ANN, coins=received))
    assert signal is not None
    assert signal.multiple is None


def test_after_a_restart_nothing_is_told_twice() -> None:
    """The last hours are read again at the start: what they hold was already told."""
    desk = Desk()
    desk.restore(COIN, [ANN], NOON, block=NOON)
    assert _kinds(desk, buy(ANN)) == [None]
    signal = desk.see(buy(BOB, at=NOON + 60))
    assert signal is not None
    assert signal.kind is Kind.CONVERGENCE
    exit_ = desk.see(sell(ANN))
    assert exit_ is not None
    assert (exit_.kind, exit_.multiple) == (Kind.EXIT, pytest.approx(1))


def test_after_a_restart_an_exit_already_told_stays_told() -> None:
    desk = Desk()
    desk.restore(COIN, [ANN], NOON, block=NOON)
    desk.restore(COIN, [ANN], NOON + HOUR, block=NOON + HOUR, left=True)
    assert _kinds(desk, buy(ANN), sell(ANN), sell(ANN, at=NOON + HOUR + 1)) == [None, None, None]
    assert _kinds(desk, buy(ANN, at=NOON + 2 * HOUR)) == [Kind.BUY]


def test_who_holds_what() -> None:
    desk = Desk()
    for trade in (buy(ANN), buy(BOB, at=NOON + 60), buy(CID, OTHER, at=NOON + 90), sell(CID, OTHER)):
        desk.see(trade)
    assert desk.holders == {COIN: [ANN, BOB]}


def test_old_tokens_are_forgotten() -> None:
    """A program running for weeks can't remember every token ever bought."""
    desk = Desk(window=6 * HOUR)
    desk.see(buy(ANN))
    desk.forget_before(NOON + 47 * HOUR - 48 * HOUR)
    assert _kinds(desk, buy(ANN, at=NOON + 1)) == [None]
    desk.forget_before(NOON + 60)
    assert _kinds(desk, buy(ANN, at=NOON + 50 * HOUR)) == [Kind.BUY]
