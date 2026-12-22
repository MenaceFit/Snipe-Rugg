"""What people read in the terminal."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from snipe_rugg.chains.footprint import Presence
from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.radar_models import RadarRunner
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.tokens import TokenInfo
from snipe_rugg.radar import report
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.hot import Heat, Ranking
from snipe_rugg.radar.outcomes import FollowUp, Results, summarize
from snipe_rugg.radar.pools import Pool
from snipe_rugg.radar.safety import Check, Level, Safety
from snipe_rugg.radar.scan import scan_chain
from snipe_rugg.radar.score import Score
from snipe_rugg.radar.store import Followed, PastHit, WalletReport
from snipe_rugg.radar.validate import Group, Validation
from tests.evm_launches import SETTINGS, Launch, launch_market
from tests.evm_node import addr

INK = Chain(57073, "ink", "Ink", "ETH", ("https://a.test",), swaps_per_hour=17164)
MONAD = Chain(143, "monad", "Monad", "MON", ("https://b.test", "https://c.test"))
SHARP, TWIN, LUCKY = addr(0x5A), addr(0x5B), addr(0x1C)
NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)


def _token(symbol: str) -> TokenInfo:
    return TokenInfo(addr(0x70001), symbol, symbol, 18, 10**27)


def _report(wallet: str = SHARP, **more: object) -> WalletReport:
    hit = PastHit("ink", 57073, addr(7), "PUMPKIN", None, 37.2, 12.0, 120.0, 12, 480, NOW - timedelta(days=2))
    known = WalletReport(
        wallet, Score(71.4, {"repeat": 0.8, "copy": 0.5}), [hit, replace(hit, symbol="OLDER", multiple=8.0)],
        wins=10, losses=3, tokens_bought=22, profit_usd=1234.0, labels=["POSSIBLE SIDE WALLET"],
        reasons=["bought in the same second as another one"], too_busy=False, linked=[TWIN], name="sharp one", followed=True,
    )
    return replace(known, **more)  # type: ignore[arg-type]


def test_a_table_is_aligned() -> None:
    text = report.table(["token", "x"], [["A", 5], ["LONGER", 1234]], right={1})
    assert text.splitlines() == ["token      x", "A          5", "LONGER  1234"]


def test_chains_worth_a_scan() -> None:
    heats = [
        Heat(MONAD, 24_000, 1.21, 12_000_000, 900, 140, [(_token("PUMP"), 40.0), (_token("see evil.xyz"), 12.0)]),
        Heat(INK, 9_000, 0.5, None, 300, None),
    ]
    text = report.hot(Ranking(heats, silent=[INK], unreachable=[INK, MONAD]))
    lines = text.splitlines()
    assert any("monad" in line and "24,000" in line and "$12M" in line and "PUMP x40" in line for line in lines)
    [ink] = [line for line in lines if " ink " in line]
    assert ink.split()[-3:] == ["?", "?", "0"]  # neither the dollars nor the age of its tokens are known
    assert "evil.xyz" not in text
    assert "1 chain where nobody trades" in text
    assert "2 that did not answer" in text
    assert "snipe-rugg scan monad" in text


def test_withdrawn_liquidity_has_its_own_column() -> None:
    alerts = [*_follow_ups(3, 6, 3), *_follow_ups(4, 6, 0.0)[3:]]
    lines = report.outcomes(summarize(alerts)).splitlines()
    assert lines[0].split()[-1] == "withdrawn"
    assert lines[2 if lines[1].startswith("-") else 1].split()[-2:] == ["25%", "25%"]


def test_nothing_hot_is_said_plainly() -> None:
    assert "No chain" in report.hot(Ranking())


async def test_a_scan() -> None:
    market = launch_market()
    for number in range(3):
        launch = Launch(market, number)
        for wallet in (SHARP, TWIN):  # the same second each time: one person
            launch.sell(wallet, launch.buy(wallet, minute=10), minute=180)
        if number == 0:
            launch.buy(LUCKY, minute=40)
    rpc = market.rpc()
    scan = await scan_chain(rpc, BlockClock(rpc), SETTINGS)
    text = report.scan(INK, scan)
    assert "3 runners" in text
    assert "RUN0" in text
    [line] = [line for line in text.splitlines() if SHARP in line or TWIN in line]
    assert "+1 linked" in line
    assert " 3 " in line
    assert "3/0" in line
    assert "snipe-rugg follow --top" in text


async def test_a_scan_tells_where_the_liquidity_was_withdrawn() -> None:
    market = launch_market()
    for number in range(2):
        launch = Launch(market, number)
        market.withdraw(launch.pool, block=launch.born + 20_000)
        rpc = market.rpc()
        text = report.scan(INK, await scan_chain(rpc, BlockClock(rpc), SETTINGS))
        if number == 0:
            assert "No runner" in text
            assert "Left out, their liquidity was withdrawn: RUN0 x" in text
    assert "Left out, their liquidity was withdrawn: " in text
    assert "RUN1" in text


async def test_a_scan_that_found_nothing() -> None:
    market = launch_market()
    rpc = market.rpc()
    text = report.scan(INK, await scan_chain(rpc, BlockClock(rpc), SETTINGS))
    assert "No runner" in text
    assert "follow" not in text


def test_runners_found_so_far() -> None:
    row = RadarRunner(
        chain_id=57073, token=addr(7), chain="ink", symbol="PUMPKIN", name="Pumpkin", is_new=True, born_at=NOW - timedelta(days=2),
        creator=None, multiple=37.2, now_vs_peak=0.31, peak_at=NOW, peak_value_usd=3_400_000.0, volume_usd=45_600.0, buyers=210,
    )
    text = report.runners([row], now=NOW)
    for part in ("PUMPKIN", "ink", "x37", "31%", "48 h ago", "$3.4M", "210", addr(7)):
        assert part in text
    assert "snipe-rugg scan" in report.runners([], now=NOW)


def test_best_wallets_count_people_not_addresses() -> None:
    text = report.wallets([_report(), _report(TWIN, linked=[SHARP]), _report(LUCKY, linked=[], followed=False, name=None)])
    assert SHARP in text
    assert TWIN not in text
    assert LUCKY in text
    [line] = [line for line in text.splitlines() if SHARP in line]
    for part in ("71", "x37", "10/3", "22", "$1.2k", "+1 linked", "followed"):
        assert part in line


def test_a_wallets_card() -> None:
    text = report.wallet(_report(), [Presence(INK, 120, 0.5), Presence(MONAD, 3, 0.0)])
    for part in (
        SHARP, "sharp one", "71/100", "several finds 80%", "easy to copy 50%", "PUMPKIN", "x37", "number 12 to buy", "8 min after its first trade", "$120",
        "10 won / 3 lost (77%)", "POSSIBLE SIDE WALLET", "same second", TWIN, "Ink (120 transactions)", "Monad (3 transactions)",
    ):
        assert part in text


def test_a_busy_wallet_is_said_to_be_one() -> None:
    assert "trades too much" in report.wallet(_report(too_busy=True, wins=0, losses=0), [])


def test_a_token_check() -> None:
    checks = [Check("sales", Level.OK, "12 people sold it"), Check("tax", Level.DANGER, "40% is lost when selling")]
    text = report.safety(INK, Safety(_token("PUMPKIN"), checks))
    assert text.splitlines()[0].startswith("PUMPKIN on Ink: DANGER")
    assert "12 people sold it" in text
    assert "40% is lost when selling" in text
    assert "safe" not in text.lower()


def test_what_became_of_the_alerts() -> None:
    results = [
        Results(Kind.BUY, 40, {"15m": 1.02, "1h": 0.9, "24h": 0.5}, 1.3, {2: 0.25, 5: 0.05}, 0.4),
        Results(Kind.CONVERGENCE, 6, {}, 1.0, {2: 0.5, 5: 0.0}, 0.0),
    ]
    text = report.outcomes(results)
    [line] = [line for line in text.splitlines() if line.startswith("one wallet buys")]
    for part in ("40", "x1.0", "x0.90", "x0.50", "x1.3", "25%", "5%", "40%"):
        assert part in line
    assert "median" in text
    assert "too few" in text  # six alerts prove nothing
    assert "No alert" in report.outcomes([])


def test_the_chains_that_can_be_scanned() -> None:
    text = report.chains(Registry([INK, MONAD]))
    assert "2 chains" in text
    [line] = [line for line in text.splitlines() if "monad" in line]
    assert " 2 " in line  # nodes


def test_who_is_followed() -> None:
    text = report.followed([Followed(SHARP, "sharp one", "manual", NOW), Followed(LUCKY, None, "auto", NOW)])
    [by_hand] = [line for line in text.splitlines() if SHARP in line]
    assert "sharp one" in by_hand
    assert "by you" in by_hand
    assert "best found" in next(line for line in text.splitlines() if LUCKY in line)
    assert "snipe-rugg follow" in report.followed([])


def test_a_wallet_never_met_is_still_located() -> None:
    text = report.stranger([Presence(INK, 120, 0.5)])
    assert "never met" in text
    assert "Ink (120 transactions)" in text
    assert "snipe-rugg scan ink" in text
    assert "no transaction" in report.stranger([])


def _follow_ups(number: int, peak: float, last: float) -> list[tuple[Kind, FollowUp]]:
    """As many different tokens, bought once each."""
    return [
        (Kind.BUY, FollowUp(Pool("0x1", "0x1", addr(i), "0x3"), addr(i), 1.0, 0, 0, last, peak, {"1h": last}))
        for i in range(1, number + 1)
    ]


async def test_whether_following_works() -> None:
    market = launch_market()
    Launch(market, 0).buy(SHARP, minute=10)
    rpc = market.rpc()
    scan = await scan_chain(rpc, BlockClock(rpc), SETTINGS)
    cut = int(NOW.timestamp())
    result = Validation(
        scan, cut, cut + 36 * 3600,
        chosen=Group([SHARP, TWIN], _follow_ups(30, 6, 3)),
        others=Group([LUCKY], _follow_ups(40, 1.2, 0.3)),
        luck=0.02, unmeasured=3,
    )
    text = report.validation(INK, result)
    assert "2026-12-22 12:00 UTC" in text  # nothing after this moment was used to choose
    [chosen] = [line for line in text.splitlines() if line.startswith("chosen")]
    [others] = [line for line in text.splitlines() if line.startswith("others")]
    for part in ("30", "x3.0", "x6.0", "100%"):
        assert part in chosen
    for part in ("40", "x0.30", "x1.2", "0%"):
        assert part in others
    assert "find tokens that climb as high 2% of the time" in text  # not that they earn as much
    assert "The top is only theirs who sold there" in text
    assert "unlikely to be luck" in text
    assert "proves nothing" in report.validation(INK, replace(result, luck=0.4))
    assert "bought nothing" in report.validation(INK, replace(result, chosen=Group([SHARP]), luck=None))
    assert "No runner" in report.validation(INK, replace(result, chosen=Group(), others=Group(), luck=None))
    for few, warning in (
        (result.chosen.signals[:4], "unlikely to be luck, but 4 tokens are too few to conclude"),
        (result.chosen.signals[:1] * 30, "unlikely to be luck, but 1 token is too few to conclude"),  # thirty purchases of it
    ):
        assert warning in report.validation(INK, replace(result, chosen=Group([SHARP], few)))
    both_weak = report.validation(INK, replace(result, luck=0.4, chosen=Group([SHARP], result.chosen.signals[:4])))
    assert "40% of the time: it proves nothing, and 4 tokens are too few to conclude" in both_weak
    assert "4 tokens are too few" in report.validation(INK, replace(result, luck=None, chosen=Group([SHARP], result.chosen.signals[:4])))
    assert "less than 1% of the time" in report.validation(INK, replace(result, luck=1 / 301))  # never "0%": 300 draws can't tell
