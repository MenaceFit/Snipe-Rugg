"""Alerts in a Discord channel without running a bot: channel settings >
Integrations > Webhooks gives a URL, and posting to it is all it takes.

Whoever has that URL can write in the channel, so it is treated as a password:
no message or error of this module ever contains it.
https://docs.discord.com/developers/resources/webhook#execute-webhook
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable

import httpx

from snipe_rugg.radar.alerts import Alert

_WEBHOOK = re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+/?")
_MAX_TITLE, _MAX_DESCRIPTION = 256, 4096
_PAUSES = (0.0, 2.0, 10.0, 30.0)
_LONGEST_PAUSE = 60.0
_STRONG, _PLAIN = 0xE8590C, 0x2F9E44
_GONE = (401, 403, 404)
_NO_LONGER_EXISTS = "Discord says this webhook no longer exists: create a new one in the channel's settings."


class WebhookError(Exception):
    pass


def embed_of(alert: Alert) -> dict[str, object]:
    """In Discord's own format, which has its limits."""
    links = " · ".join(f"[{name}]({url})" for name, url in alert.links)
    room = _MAX_DESCRIPTION - len(links) - 1
    return {
        "title": alert.title[:_MAX_TITLE],
        "description": f"{alert.text[:room]}\n{links}" if links else alert.text[:room],
        "color": _STRONG if alert.strong else _PLAIN,
    }


class DiscordWebhook:
    def __init__(
        self, client: httpx.AsyncClient, url: str, *, pause: Callable[[float], Awaitable[None]] = asyncio.sleep
    ) -> None:
        if not _WEBHOOK.fullmatch(url.strip()):
            raise WebhookError("This is not a Discord webhook address (https://discord.com/api/webhooks/...).")
        self._client = client
        self._url = url.strip()
        self._pause = pause

    async def name(self) -> str:
        """What the webhook is called in Discord; asking posts nothing."""
        try:
            response = await self._client.get(self._url, timeout=15)
            if response.status_code in _GONE:
                raise WebhookError(_NO_LONGER_EXISTS)
            response.raise_for_status()
            return str(response.json()["name"])
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise WebhookError(f"Discord did not answer as expected ({type(exc).__name__}): try again later.") from None

    async def send(self, alert: Alert) -> None:
        # Token names are chosen by strangers: they must not be able to mention anybody.
        await self._post({"embeds": [embed_of(alert)], "allowed_mentions": {"parse": []}})

    async def _post(self, body: dict[str, object]) -> None:
        problem = ""
        asked = 0.0
        for pause in _PAUSES:
            if asked or pause:
                await self._pause(asked or pause)
            asked = 0.0
            try:
                response = await self._client.post(self._url, params={"wait": "true"}, json=body, timeout=15)
            except httpx.HTTPError as exc:
                problem = type(exc).__name__
                continue
            if response.is_success:
                return
            if response.status_code in _GONE:
                raise WebhookError(_NO_LONGER_EXISTS)
            problem = f"Discord answered {response.status_code}"
            if response.status_code == 429:
                asked = min(_LONGEST_PAUSE, _seconds_asked(response))
            elif response.status_code < 500:
                break
        raise WebhookError(f"The message could not be sent to Discord: {problem}")


def _seconds_asked(response: httpx.Response) -> float:
    try:
        return max(0.1, float(response.json()["retry_after"]))
    except (KeyError, TypeError, ValueError):
        return 5.0
