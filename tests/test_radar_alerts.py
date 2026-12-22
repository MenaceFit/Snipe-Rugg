"""What an alert says: who, what, how much, how good they are, and what is wrong with the token."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.tokens import TokenInfo
from snipe_rugg.radar.alerts import Alert, Dossier, about_arrival, about_start, about_trade
from snipe_rugg.radar.desk import Kind, Signal
from snipe_rugg.radar.money import Money
from snipe_rugg.radar.safety import Check, Level, Safety
from snipe_rugg.radar.score import Score
from snipe_rugg.radar.store import PastHit, WalletReport
from snipe_rugg.radar.trades import Trade
from tests.evm_node import addr

ANN, BOB = addr(0xA1), addr(0xB1)
COIN = addr(0x70001)
NOON = 1_700_000_000
INK = Chain(57073, "ink", "Ink", "ETH", ("https://a.test",), explorer="https://scan.test", geckoterminal="ink")
PUMPKIN = TokenInfo(COIN, "PUMPKIN", "Pumpkin", 18, 10**27)
MONEY = Money(None, "ETH", 3000.0)
TRADE = Trade(ANN, COIN, True, 500_000 * 10**18, 0.5, NOON, "0xabc", block=10)
FINE = Safety(PUMPKIN, [Check("sales", Level.OK, "12 people sold it")])


def _hit(multiple: float, symbol: str = "OLD") -> PastHit:
    return PastHit("robinhood", 4663, addr(7), symbol, None, multiple, multiple / 2, 100.0, 3, 60, datetime(2026, 12, 1, tzinfo=UTC))


def _report(wallet: str = ANN, **more: object) -> WalletReport:
    report = WalletReport(
        wallet, Score(71.4, {}), [_hit(37), _hit(8, "OLDER")], wins=5, losses=2, tokens_bought=9, profit_usd=1200.0,
        labels=[], reasons=[], too_busy=False,
    )
    return replace(report, **more)  # type: ignore[arg-type]


def _dossier(**more: object) -> Dossier:
    dossier = Dossier(INK, PUMPKIN, MONEY, now=NOON + 12, age=3700, safety=FINE, reports={ANN: _report()}, names={ANN: "sharp one"})
    return replace(dossier, **more)  # type: ignore[arg-type]


def test_a_purchase() -> None:
    alert = about_trade(Signal(Kind.BUY, TRADE, (ANN,)), _dossier())
    assert alert.title == "sharp one bought PUMPKIN on Ink"
    assert "$1.5k at $0.00300, 12 s ago" in alert.text  # 1500 dollars for half a million
    assert "2 runners found early (best x37), 5 won / 2 lost, score 71/100" in alert.text
    assert "Token created 1.0 h ago" in alert.text
    assert "No known trap found, which is not a guarantee" in alert.text
    assert COIN in alert.text
    assert dict(alert.links)["Chart"] == INK.token_url(COIN)
    assert dict(alert.links)["Transaction"] == "https://scan.test/tx/0xabc"
    assert not alert.strong


def test_a_wallet_without_a_name_nor_a_record() -> None:
    alert = about_trade(Signal(Kind.BUY, TRADE, (ANN,)), _dossier(names={}, reports={}))
    assert alert.title.startswith("0x0000…00a1 bought")
    assert "no record yet" in alert.text


@pytest.mark.parametrize(("level", "start"), [(Level.DANGER, "DANGER: nobody"), (Level.WARNING, "Caution: nobody")])
def test_what_is_wrong_is_said_before_anything_else(level: Level, start: str) -> None:
    trap = Safety(PUMPKIN, [Check("sales", level, "nobody can sell it"), Check("code", Level.OK, "fixed")])
    assert about_trade(Signal(Kind.BUY, TRADE, (ANN,)), _dossier(safety=trap)).text.startswith(start)


def test_what_could_not_be_checked_is_said() -> None:
    alert = about_trade(Signal(Kind.BUY, TRADE, (ANN,)), _dossier(safety=None, age=None))
    assert "Not checked" in alert.text
    assert "created" not in alert.text


def test_a_chain_without_dollars_counts_in_its_own_coin() -> None:
    alert = about_trade(Signal(Kind.BUY, TRADE, (ANN,)), _dossier(money=Money(None, "MON")))
    assert "0.5 MON" in alert.text
    assert "$" not in alert.text


def test_people_agreeing() -> None:
    signal = Signal(Kind.CONVERGENCE, replace(TRADE, wallet=BOB), (BOB, ANN), people=2)
    alert = about_trade(signal, _dossier(reports={ANN: _report(), BOB: _report(BOB, wins=0, losses=0)}))
    assert alert.title == "2 people are in PUMPKIN on Ink"
    assert alert.strong
    assert alert.text.index("0x0000…00b1") < alert.text.index("sharp one")
    assert alert.text.count("runners found early") == 2


def test_leaving() -> None:
    sale = replace(TRADE, is_buy=False)
    alert = about_trade(Signal(Kind.EXIT, sale, (ANN,), people=1, multiple=3.04), _dossier(since_alert=2.4))
    assert alert.title == "sharp one is leaving PUMPKIN on Ink"
    assert "sold at x3.0 its purchase price" in alert.text
    assert "x2.4 since the alert" in alert.text
    assert "1 other person you follow is still in" in alert.text
    unknown = about_trade(Signal(Kind.EXIT, sale, (ANN,), people=0), _dossier())
    assert "purchase price" not in unknown.text
    assert "Nobody else you follow is in" in unknown.text


def test_a_token_name_cannot_carry_a_link() -> None:
    evil = replace(PUMPKIN, symbol="claim at evil.xyz")
    alert = about_trade(Signal(Kind.BUY, TRADE, (ANN,)), _dossier(info=evil))
    assert "evil.xyz" not in alert.title + alert.text


def test_first_steps_on_a_new_chain() -> None:
    alone = about_arrival(INK, {ANN: 3}, reports={ANN: _report()}, names={ANN: "sharp one"})
    assert alone.title == "sharp one started using Ink"
    assert "3 transactions so far" in alone.text
    assert "scan ink" in alone.text
    assert not alone.strong
    together = about_arrival(INK, {ANN: 3, BOB: 1}, reports={}, names={})
    assert together.title == "2 wallets you follow started using Ink"
    assert together.strong


def test_what_happened_before_the_start() -> None:
    other = replace(PUMPKIN, address=addr(0x70002), symbol="SECOND")
    alert = about_start(INK, [(other, [ANN], NOON - 600), (PUMPKIN, [ANN, BOB], NOON - 7200)], now=NOON, hours=6)
    assert alert is not None
    assert alert.title == "Ink, last 6 h: 2 tokens bought and still held"
    assert alert.text.index("PUMPKIN") < alert.text.index("SECOND")
    assert "PUMPKIN: 2 people, first one 2.0 h ago" in alert.text
    assert about_start(INK, [], now=NOON, hours=6) is None


def test_an_alert_reads_well_in_a_terminal() -> None:
    plain = Alert("Title", "One.\nTwo.", (("Chart", "https://c.test"),)).plain()
    assert plain == "Title\n  One.\n  Two.\n  Chart: https://c.test"
