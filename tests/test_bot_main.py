"""The bot as it is really put together, except for Discord and the networks."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import discord
import pytest
from discord import app_commands

from snipe_rugg import bot_main
from snipe_rugg.config import Settings
from snipe_rugg.discord_bot.bot import SnipeRuggBot
from snipe_rugg.radar.answers import Refused


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    monkeypatch.chdir(tmp_path)  # its files go in the current folder
    nowhere = "127.0.0.1:9"
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        discord_token="token",
        discord_alert_channel_id=1,
        solana_rpc_http=f"http://{nowhere}",
        solana_rpc_ws=f"ws://{nowhere}",
    )
    monkeypatch.setattr(bot_main, "get_settings", lambda: settings)
    return settings


async def test_it_starts_and_stops(settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    started: list[SnipeRuggBot] = []

    async def start(self: SnipeRuggBot, token: str) -> None:
        assert token == "token"
        monkeypatch.setattr(self, "wait_until_ready", AsyncMock(side_effect=RuntimeError("never ready in this test")))
        monkeypatch.setattr(self.tree, "sync", AsyncMock())
        await self.setup_hook()
        started.append(self)
        await self.close()

    monkeypatch.setattr(SnipeRuggBot, "start", start)
    await bot_main.run()
    [bot] = started
    groups = {command.name for command in bot.tree.get_commands() if isinstance(command, app_commands.Group)}
    assert groups == {"wallet", "watchlist", "dev", "strategy", "backtest", "token", "radar"}
    assert (tmp_path / "snipe_rugg.db").exists()


@pytest.mark.parametrize(("missing", "value"), [("discord_token", ""), ("discord_alert_channel_id", None)])
async def test_what_is_missing_is_named(settings: Settings, monkeypatch: pytest.MonkeyPatch, missing: str, value: object) -> None:
    monkeypatch.setattr(settings, missing, value)
    with pytest.raises(Refused, match=missing.upper()):
        await bot_main.run()


async def test_a_wrong_token_is_explained(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SnipeRuggBot, "start", AsyncMock(side_effect=discord.LoginFailure("Improper token has been passed.")))
    with pytest.raises(Refused, match="DISCORD_TOKEN"):
        await bot_main.run()
