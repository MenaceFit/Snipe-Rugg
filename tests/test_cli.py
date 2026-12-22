"""The command line, from the words typed to the words printed."""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from snipe_rugg import cli
from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import RadarStore
from tests.evm_launches import SETTINGS, Launch, launch_market
from tests.evm_node import addr
from tests.evm_web import FakeWeb

SHARP = addr(0x5A)


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Callable[..., tuple[int, str]]:
    """Types a command in an empty folder, on a market with three runners."""
    market = launch_market(chain_id=57073)
    for number in range(3):
        launch = Launch(market, number)
        launch.sell(SHARP, launch.buy(SHARP, minute=10), minute=180)
    web = FakeWeb()
    registry = Registry([web.add_chain("ink", market.node)])

    @asynccontextmanager
    async def opened(url: str, chains_file: Path) -> AsyncIterator[Radar]:
        engine = create_engine(url)
        await init_models(engine)
        yield Radar(web.network(), registry, RadarStore(create_session_factory(engine)), SETTINGS, chains_file=chains_file)
        await engine.dispose()

    monkeypatch.setattr(cli.Radar, "open", opened)
    monkeypatch.chdir(tmp_path)
    for name in ("DATABASE_URL", "DISCORD_WEBHOOK_URL", "DISCORD_TOKEN", "SOLANA_RPC_HTTP"):
        monkeypatch.delenv(name, raising=False)

    def typed(*words: str) -> tuple[int, str]:
        code = cli.main(list(words))
        shown = capsys.readouterr()
        return code, shown.out + shown.err

    return typed


Run = Callable[..., tuple[int, str]]


def test_from_nothing_to_wallets_worth_following(run: Run, tmp_path: Path) -> None:
    code, text = run("hot")
    assert code == 0
    assert "ink" in text
    code, text = run("scan", "ink")
    assert code == 0
    assert "3 runners" in text
    assert SHARP in text
    assert (tmp_path / "snipe_rugg.db").exists()
    assert "RUN1" in run("runners")[1]
    assert SHARP in run("wallets")[1]
    assert "3 runners found early" in run("wallet", SHARP)[1]


def test_following(run: Run) -> None:
    code, text = run("follow", SHARP, "sharp", "one")
    assert code == 0
    assert "sharp one" in text
    assert SHARP in run("followed")[1]
    assert "already" in run("follow", SHARP)[1]
    assert run("unfollow", SHARP)[0] == 0
    assert SHARP not in run("followed")[1]
    code, text = run("unfollow", SHARP)
    assert code == 1
    assert "not followed" in text


def test_following_the_best_ones(run: Run) -> None:
    assert run("follow", "--top", "5")[0] == 1  # nothing was scanned yet
    run("scan", "ink")
    code, text = run("follow", "--top", "5")
    assert code == 0
    assert SHARP in text
    assert SHARP in run("followed")[1]


def test_checking_a_token(run: Run) -> None:
    run("scan", "ink")
    token = next(word for word in run("runners")[1].split() if word.startswith("0x"))
    code, text = run("token", "ink", token)
    assert code == 0
    assert "on Ink:" in text


def test_judging_the_choice_on_what_followed(run: Run) -> None:
    code, text = run("validate", "ink", "--hours", "24", "--count", "3")
    assert code == 0
    assert "chosen on Ink with what was known on" in text


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (("scan", "nowhere"), "No chain called"),
        (("wallet", "0x123"), "not a wallet address"),
        (("follow", "0x" + "ab" * 32), "never paste it anywhere"),
        (("wallet", addr(0xFEED)), "never met"),
        (("watch",), "Nobody is followed"),
        (("follow",), "address"),
    ],
)
def test_mistakes_are_explained_not_dumped(run: Run, words: tuple[str, ...], expected: str) -> None:
    code, text = run(*words)
    assert code == 1
    assert expected in text
    assert "Traceback" not in text
    assert "ab" * 32 not in text


def test_the_doctor(run: Run) -> None:
    code, text = run("doctor")
    assert "memory" in text
    assert "not set up" in text
    assert code == 1  # no Solana node in this test
    assert "PROBLEM" in text


def test_the_bot_says_what_it_lacks(run: Run) -> None:
    code, text = run("bot")
    assert code == 1
    assert "DISCORD_TOKEN is missing" in text


def test_no_words_shows_where_to_start(run: Run) -> None:
    code, text = run()
    assert code == 0
    for word in ("hot", "scan", "follow", "watch", "run"):
        assert word in text


def test_the_list_of_chains(run: Run) -> None:
    assert "1 chain can be scanned" in run("chains")[1]


def test_outcomes_before_any_alert(run: Run) -> None:
    assert "No alert" in run("outcomes")[1]


def test_a_terminal_that_cannot_print_every_letter(run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Token names come in every alphabet, and Windows consoles don't."""
    with (tmp_path / "out.txt").open("w", encoding="cp1252") as narrow:
        monkeypatch.setattr("sys.stdout", narrow)
        cli.prepare_terminal()
        print("柴犬 …")
    assert (tmp_path / "out.txt").read_bytes()
