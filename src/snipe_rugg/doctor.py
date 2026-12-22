"""Is everything in place? And if not, what should be done about it?

Discord is only asked who the token or webhook belongs to: nothing is posted.
https://docs.discord.com/developers/resources
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass

import httpx

from snipe_rugg.config import Settings
from snipe_rugg.evm.rpc import EvmRpcError
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.text import count, label
from snipe_rugg.radar.webhook import DiscordWebhook, WebhookError

_DISCORD = "https://discord.com/api/v10"
_CHAINS_TRIED = 8
_PATIENCE = 20.0


@dataclass(slots=True, frozen=True)
class Check:
    name: str
    ok: bool | None
    """None: not set up, and not needed to find runners."""
    text: str


async def examine(radar: Radar, settings: Settings) -> list[Check]:
    client = radar.network.client
    return list(
        await asyncio.gather(
            _memory(radar), _chains(radar), _webhook(client, settings), _bot(client, settings), _solana(client, settings)
        )
    )


async def _memory(radar: Radar) -> Check:
    scans, followed = await radar.store.last_scans(), await radar.store.followed()
    return Check("memory", True, f"{count(len(scans), 'chain')} scanned so far, {count(len(followed), 'wallet')} followed")


async def _chains(radar: Radar) -> Check:
    busiest = sorted(radar.registry, key=lambda chain: chain.swaps_per_hour, reverse=True)[:_CHAINS_TRIED]
    answers = await asyncio.gather(*(_is_alive(radar, chain_id) for chain_id in (chain.chain_id for chain in busiest)))
    alive = Counter(answers)[True]
    if not alive:
        return Check("chains", False, "no chain answers: check this computer's connection, its firewall, or its VPN")
    return Check(
        "chains", True, f"{alive} of the {len(busiest)} busiest chains answer, {count(len(radar.registry), 'chain')} known"
    )


async def _is_alive(radar: Radar, chain_id: int) -> bool:
    chain = radar.registry.get(chain_id)
    assert chain is not None
    try:
        async with radar.network.visit(chain) as rpc, asyncio.timeout(_PATIENCE):
            return await rpc.block_number() > 0
    except (EvmRpcError, TimeoutError):
        return False


async def _webhook(client: httpx.AsyncClient, settings: Settings) -> Check:
    name = "Discord webhook"
    if not settings.discord_webhook_url:
        return Check(name, None, "not set up: alerts are only shown in the terminal (DISCORD_WEBHOOK_URL)")
    try:
        return Check(name, True, f"alerts also go to '{label(await DiscordWebhook(client, settings.discord_webhook_url).name())}'")
    except WebhookError as exc:
        return Check(name, False, str(exc))


async def _bot(client: httpx.AsyncClient, settings: Settings) -> Check:
    name = "Discord bot"
    if not settings.discord_token:
        return Check(name, None, "not set up: only needed for the commands in Discord (DISCORD_TOKEN)")
    headers = {"Authorization": f"Bot {settings.discord_token}"}
    try:
        me = await client.get(f"{_DISCORD}/users/@me", headers=headers, timeout=_PATIENCE)
        if me.status_code == 401:
            return Check(name, False, "Discord refuses DISCORD_TOKEN: copy it again from the developer portal, page Bot")
        me.raise_for_status()
        who = label(me.json()["username"])
        number = settings.discord_alert_channel_id
        if not number:
            return Check(name, False, f"{who} is ready, but doesn't know where to write: set DISCORD_ALERT_CHANNEL_ID")
        channel = await client.get(f"{_DISCORD}/channels/{number}", headers=headers, timeout=_PATIENCE)
        if channel.status_code == 404:
            return Check(name, False, f"{who} is ready, but no channel has the number given in DISCORD_ALERT_CHANNEL_ID")
        if channel.status_code == 403:
            return Check(name, False, f"{who} can't see its channel: invite it to the server, and let it read and write there")
        channel.raise_for_status()
        return Check(name, True, f"{who} writes in #{label(channel.json().get('name') or '')}")
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        return Check(name, False, f"Discord did not answer as expected ({type(exc).__name__}): try again later")


async def _solana(client: httpx.AsyncClient, settings: Settings) -> Check:
    question = {"jsonrpc": "2.0", "id": 1, "method": "getHealth"}
    try:
        answer = await client.post(settings.solana_rpc_http, json=question, timeout=_PATIENCE)
        if answer.is_success and answer.json().get("result") == "ok":
            return Check("Solana", True, "its node answers")
        problem = f"answer {answer.status_code}"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError) as exc:
        problem = type(exc).__name__  # the address itself may hold a key
    return Check("Solana", False, f"its node doesn't answer ({problem}): only the bot's Solana commands need it (SOLANA_RPC_HTTP)")
