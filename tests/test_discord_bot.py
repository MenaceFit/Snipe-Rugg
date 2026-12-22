"""Structural tests for the discord.py command wiring: verifies the command
groups expose the right subcommands without needing a live Discord connection
(app_commands.Group/Command objects are pure local data structures until
.sync() actually talks to Discord's API, which nothing here does)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from snipe_rugg.discord_bot.bot import (
    BacktestGroup,
    DevGroup,
    StrategyGroup,
    TokenGroup,
    WalletGroup,
    WatchlistGroup,
    build_bot,
    reply,
    report_command_error,
)
from snipe_rugg.discord_bot.services import (
    BacktestCommandService,
    DevCommandService,
    GraphCommandService,
    StrategyCommandService,
    TraderCommandService,
    WalletCommandService,
    WatchlistCommandService,
)
from snipe_rugg.strategy.models import StrategyConfig


def test_wallet_group_exposes_expected_subcommands():
    group = WalletGroup(
        WalletCommandService(session_factory=None, provider=None),  # type: ignore[arg-type]
        GraphCommandService(graph_service=None),  # type: ignore[arg-type]
    )
    names = {c.name for c in group.commands}
    assert names == {"add", "remove", "list", "info", "pause", "resume", "graph"}


def test_watchlist_group_exposes_expected_subcommands():
    group = WatchlistGroup(WatchlistCommandService(session_factory=None))  # type: ignore[arg-type]
    names = {c.name for c in group.commands}
    assert names == {"add", "add-wallet", "list"}


def test_dev_group_exposes_expected_subcommands():
    group = DevGroup(DevCommandService(dev_monitor=None))  # type: ignore[arg-type]
    names = {c.name for c in group.commands}
    assert names == {"profile"}


def test_strategy_group_exposes_expected_subcommands():
    group = StrategyGroup(StrategyCommandService(session_factory=None, config=StrategyConfig()))  # type: ignore[arg-type]
    names = {c.name for c in group.commands}
    assert names == {"status", "positions", "pnl"}


def test_backtest_group_exposes_expected_subcommands():
    group = BacktestGroup(BacktestCommandService(backtest_service=None))  # type: ignore[arg-type]
    names = {c.name for c in group.commands}
    assert names == {"run"}


def test_token_group_exposes_expected_subcommands():
    group = TokenGroup(
        TraderCommandService(dexscreener_client=None, analysis_service=None)  # type: ignore[arg-type]
    )
    names = {c.name for c in group.commands}
    assert names == {"trending", "traders"}


def test_the_bot_mentions_nobody():
    """Token names are chosen by strangers: one called @everyone must not wake a server up."""
    nothing = dict.fromkeys(
        ("wallet_service", "watchlist_service", "dev_service", "graph_service", "strategy_service", "backtest_service", "trader_service")
    )
    mentions = build_bot(**nothing).allowed_mentions  # type: ignore[arg-type]
    assert mentions is not None
    assert not (mentions.everyone or mentions.users or mentions.roles)


async def test_background_work_waits_for_the_channels_to_be_known(monkeypatch):
    """Before that, an alert would have nowhere to go."""
    nothing = dict.fromkeys(
        ("wallet_service", "watchlist_service", "dev_service", "graph_service", "strategy_service", "backtest_service", "trader_service")
    )
    steps: list[str] = []

    async def work() -> None:
        steps.append("work")

    bot = build_bot(**nothing, background=work)  # type: ignore[arg-type]
    ready = asyncio.Event()
    monkeypatch.setattr(bot, "wait_until_ready", ready.wait)
    monkeypatch.setattr(bot.tree, "sync", AsyncMock())
    await bot.setup_hook()
    await asyncio.sleep(0.01)
    assert steps == []
    ready.set()
    await asyncio.sleep(0.01)
    assert steps == ["work"]
    await bot.close()


class FakeInteraction:
    """Records what a user would see, enforcing Discord's own limits."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.files: list[object] = []
        self.deferred = False
        self.command = None
        self.response = SimpleNamespace(
            send_message=self._first, defer=self._defer, is_done=lambda: self.deferred or bool(self.messages)
        )
        self.followup = SimpleNamespace(send=self._send)

    async def _defer(self, **_):
        self.deferred = True

    async def _first(self, content, **kwargs):
        assert not self.deferred, "already acknowledged"
        await self._send(content, **kwargs)

    async def _send(self, content, *, file=discord.utils.MISSING, **_):
        assert len(content) <= 2000, "Discord refuses longer messages"
        self.messages.append(content)
        if file is not discord.utils.MISSING:
            self.files.append(file)


async def test_long_replies_are_split_between_lines():
    """`/token traders` easily exceeds 2000 characters, which Discord rejects."""
    lines = [f"{n}. `{'x' * 44}` bought at 0.1 SOL and sold at 0.5 SOL" for n in range(100)]
    interaction = FakeInteraction()
    await reply(interaction, "\n".join(lines))
    assert len(interaction.messages) > 1
    assert "\n".join(interaction.messages).split("\n") == lines


async def test_a_single_overlong_line_is_still_delivered():
    interaction = FakeInteraction()
    await reply(interaction, "y" * 4500)
    assert "".join(interaction.messages) == "y" * 4500


async def test_slow_commands_acknowledge_first():
    """Discord drops an interaction left unanswered for 3 seconds."""

    class SlowGraph:
        async def graph(self, address):
            assert interaction.deferred
            return "graph", b"png"

    interaction = FakeInteraction()
    group = WalletGroup(None, SlowGraph())  # type: ignore[arg-type]
    await group.graph.callback(group, interaction, "Wallet")
    assert interaction.messages == ["graph"]
    assert len(interaction.files) == 1


async def test_a_failing_command_tells_the_user_instead_of_hanging():
    interaction = FakeInteraction()
    interaction.deferred = True
    await report_command_error(interaction, RuntimeError("database is locked"))
    assert "went wrong" in interaction.messages[0]
    assert "database is locked" not in interaction.messages[0]


async def test_the_backtest_command_answers():
    class Backtest:
        async def run(self, **overrides):
            return f"ran with {overrides['position_size_sol']}"

    interaction = FakeInteraction()
    group = BacktestGroup(Backtest())  # type: ignore[arg-type]
    await group.run.callback(group, interaction, 0.5)
    assert interaction.messages == ["ran with 0.5"]
