"""What the bot posts in its channel."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import discord
import pytest

from snipe_rugg.discord_bot.alert_sink import DiscordAlertSink
from snipe_rugg.radar.alerts import Alert


class Channel(discord.abc.Messageable):
    def __init__(self, *, refuses: bool = False) -> None:
        self.sent: list[discord.Embed] = []
        self._refuses = refuses

    async def _get_channel(self) -> object:
        return self

    async def send(self, *, embed: discord.Embed) -> object:  # type: ignore[override]
        if self._refuses:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")  # type: ignore[arg-type]
        self.sent.append(embed)
        return SimpleNamespace(id=7)


def _sink(channel: object) -> DiscordAlertSink:
    return DiscordAlertSink(SimpleNamespace(get_channel=lambda _: channel), channel_id=1)  # type: ignore[arg-type]


ALERT = Alert("2 people are in COIN on Ink", "One.\nTwo.", (("Chart", "https://c.test/a"),), strong=True)


async def test_a_radar_alert_is_one_embed() -> None:
    channel = Channel()
    await _sink(channel).send_alert(ALERT)
    [embed] = channel.sent
    assert embed.title == ALERT.title
    assert embed.description == "One.\nTwo.\n[Chart](https://c.test/a)"


async def test_hints_name_the_commands_of_discord() -> None:
    channel = Channel()
    await _sink(channel).send_alert(replace(ALERT, text="To see what runs there: snipe-rugg scan ink"))
    [embed] = channel.sent
    assert embed.description.startswith("To see what runs there: /radar scan ink\n")


@pytest.mark.parametrize("channel", [None, Channel(refuses=True)])
async def test_a_channel_out_of_reach_does_not_stop_the_radar(channel: object) -> None:
    await _sink(channel).send_alert(ALERT)
