"""The radar from Discord: same answers as the terminal, in Discord's own terms."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.discord_bot.radar import RadarGroup
from snipe_rugg.radar.answers import Answers
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import RadarStore
from tests.evm_launches import SETTINGS, Launch, launch_market
from tests.evm_node import addr
from tests.evm_web import FakeWeb
from tests.test_discord_bot import FakeInteraction

SHARP = addr(0x5A)


@pytest.fixture
async def group(tmp_path: Path) -> AsyncIterator[RadarGroup]:
    market = launch_market(chain_id=57073)
    for number in range(3):
        launch = Launch(market, number)
        launch.sell(SHARP, launch.buy(SHARP, minute=10), minute=180)
    web = FakeWeb()
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/radar.db")
    await init_models(engine)
    store = RadarStore(create_session_factory(engine))
    yield RadarGroup(Answers(Radar(web.network(), Registry([web.add_chain("ink", market.node)]), store, SETTINGS)))
    await engine.dispose()


async def _ask(group: RadarGroup, name: str, *values: object) -> str:
    interaction = FakeInteraction()
    command = next(c for c in group.commands if c.name == name)
    await command.callback(group, interaction, *values)  # type: ignore[call-arg, arg-type]
    assert interaction.messages
    return "\n".join(interaction.messages)


def test_the_commands(group: RadarGroup) -> None:
    assert {c.name for c in group.commands} == {
        "hot", "scan", "runners", "wallets", "wallet", "follow", "unfollow", "followed", "token", "outcomes"
    }


async def test_from_a_scan_to_a_followed_wallet(group: RadarGroup) -> None:
    text = await _ask(group, "scan", "ink")
    assert "3 runners on Ink" in text
    assert SHARP in text
    assert "/radar follow top:10" in text  # not the terminal's words
    assert "snipe-rugg" not in text
    assert SHARP in await _ask(group, "follow", None, None, 5)
    assert SHARP in await _ask(group, "followed")
    assert "3 runners found early" in await _ask(group, "wallet", SHARP)
    assert "No longer" in await _ask(group, "unfollow", SHARP)


async def test_long_tables_stay_aligned_in_every_message(group: RadarGroup) -> None:
    interaction = FakeInteraction()
    await _command(group, "scan").callback(group, interaction, "ink")  # type: ignore[call-arg, arg-type]
    assert interaction.deferred  # it takes minutes, Discord waits three seconds
    assert interaction.messages
    for message in interaction.messages:
        assert message.startswith("```\n")
        assert message.endswith("\n```")
        assert message.count("```") == 2


def _command(group: RadarGroup, name: str):  # type: ignore[no-untyped-def]
    return next(c for c in group.commands if c.name == name)


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (("scan", "nowhere"), "No chain called"),
        (("wallet", "0x123"), "not a wallet address"),
        (("follow", "0x" + "ab" * 32, None, None), "never paste it anywhere"),
        (("follow", None, None, None), "address"),
    ],
)
async def test_mistakes_are_explained(group: RadarGroup, words: tuple[object, ...], expected: str) -> None:
    text = await _ask(group, *words)  # type: ignore[arg-type]
    assert expected in text
    assert "ab" * 32 not in text


async def test_searches_take_turns(group: RadarGroup) -> None:
    """Free nodes serve one search well, and several badly."""
    radar = group.answers.radar
    async with radar.search:  # the autopilot's, say
        waiting = asyncio.create_task(_ask(group, "scan", "ink"))
        while not group.answers.is_somebody_waiting:
            await asyncio.sleep(0)
        assert "ask again in a few minutes" in await _ask(group, "hot")
        assert not waiting.done()
    assert "3 runners" in await waiting
    assert "chain" in await _ask(group, "hot")
