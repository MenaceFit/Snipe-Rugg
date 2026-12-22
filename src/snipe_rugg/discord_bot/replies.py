"""Answering within Discord's limits."""
from __future__ import annotations

import discord

MESSAGE_LIMIT = 2000  # characters, set by Discord
_COLUMNS = "```\n{}\n```"


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Break between lines, or within one that is too long on its own."""
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        if current and len(current) + 1 + len(line) > limit:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    return [*parts, current] if current else parts


def for_discord(text: str) -> str:
    """Hints are written for the terminal; commands have the same names here."""
    return text.replace("snipe-rugg ", "/radar ").replace("--top 10", "top:10")


async def reply(
    interaction: discord.Interaction, text: str, *, file: discord.File | None = None, in_columns: bool = False
) -> None:
    """`in_columns`: the text is a table; keep its columns aligned in every message."""
    frame = _COLUMNS if in_columns else "{}"
    for number, part in enumerate(split_message(text, MESSAGE_LIMIT - len(frame.format("")))):
        attachment = file if file is not None and number == 0 else discord.utils.MISSING
        if interaction.response.is_done():
            await interaction.followup.send(frame.format(part), file=attachment)
        else:
            await interaction.response.send_message(frame.format(part), file=attachment)
