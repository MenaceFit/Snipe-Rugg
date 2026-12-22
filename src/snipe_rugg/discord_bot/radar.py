"""/radar: runners and wallets of every EVM chain, from Discord."""
from __future__ import annotations

from collections.abc import Awaitable

import discord
from discord import app_commands

from snipe_rugg.discord_bot.replies import reply
from snipe_rugg.radar.answers import REFUSALS, Answers, explain


class RadarGroup(app_commands.Group):
    def __init__(self, answers: Answers) -> None:
        super().__init__(name="radar", description="Runners and the wallets that find them, on any EVM chain")
        self.answers = answers

    async def _tell(self, interaction: discord.Interaction, answer: Awaitable[str]) -> None:
        await interaction.response.defer()
        try:
            text = await answer
        except REFUSALS as exc:
            await reply(interaction, _for_discord(explain(exc)))
        else:
            await reply(interaction, _for_discord(text), in_columns=True)

    @app_commands.command(name="hot", description="Which small chains are moving right now (about a minute)")
    async def hot(self, interaction: discord.Interaction) -> None:
        await self._tell(interaction, self.answers.hot())

    @app_commands.command(name="scan", description="A chain's runners of the last days and who bought them early (a few minutes)")
    @app_commands.describe(chain="Name, number, or address of one of its nodes")
    async def scan(self, interaction: discord.Interaction, chain: str) -> None:
        await self._tell(interaction, self.answers.scan(chain))

    @app_commands.command(name="runners", description="The runners found so far")
    @app_commands.describe(chain="Only on this chain")
    async def runners(self, interaction: discord.Interaction, chain: str | None = None) -> None:
        await self._tell(interaction, self.answers.runners(chain))

    @app_commands.command(name="wallets", description="The best early buyers found so far")
    @app_commands.describe(chain="Only on this chain")
    async def wallets(self, interaction: discord.Interaction, chain: str | None = None) -> None:
        await self._tell(interaction, self.answers.wallets(chain))

    @app_commands.command(name="wallet", description="Everything known about a wallet, and the chains it uses")
    @app_commands.describe(address="Wallet address (0x...)")
    async def wallet(self, interaction: discord.Interaction, address: str) -> None:
        await self._tell(interaction, self.answers.wallet(address))

    @app_commands.command(name="follow", description="Follow a wallet live, or the best ones found so far")
    @app_commands.describe(address="Wallet address (0x...)", name="What to call it", top="Follow this many of the best ones instead")
    async def follow(
        self, interaction: discord.Interaction, address: str | None = None, name: str | None = None, top: int | None = None
    ) -> None:
        await self._tell(interaction, self.answers.follow(address, name, top=top))

    @app_commands.command(name="unfollow", description="Stop following a wallet")
    @app_commands.describe(address="Wallet address (0x...)")
    async def unfollow(self, interaction: discord.Interaction, address: str) -> None:
        await self._tell(interaction, self.answers.unfollow(address))

    @app_commands.command(name="followed", description="The wallets being followed")
    async def followed(self, interaction: discord.Interaction) -> None:
        await self._tell(interaction, self.answers.followed())

    @app_commands.command(name="token", description="Check a token for traps before buying it")
    @app_commands.describe(chain="Name or number", address="Token address (0x...)")
    async def token(self, interaction: discord.Interaction, chain: str, address: str) -> None:
        await self._tell(interaction, self.answers.token(chain, address))

    @app_commands.command(name="outcomes", description="What became of the tokens alerted so far")
    async def outcomes(self, interaction: discord.Interaction) -> None:
        await self._tell(interaction, self.answers.outcomes())


def _for_discord(text: str) -> str:
    """Hints are written for the terminal; commands have the same names here."""
    return text.replace("snipe-rugg ", "/radar ").replace("--top 10", "top:10")
