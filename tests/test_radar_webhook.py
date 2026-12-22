"""Alerts on Discord without running a bot: a webhook is a URL to post to."""
from __future__ import annotations

import json

import httpx
import pytest

from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.webhook import DiscordWebhook, WebhookError

URL = "https://discord.com/api/webhooks/123456789/s3cr3t-token_x"
ALERT = Alert("2 people are in COIN on Ink", "One.\nTwo.", (("Chart", "https://c.test/a"), ("Token", "https://t.test/b")), True)


class Discord:
    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.pauses: list[float] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else httpx.Response(200, json={"id": "1"})
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _pause(self, seconds: float) -> None:
        self.pauses.append(seconds)

    def webhook(self, url: str = URL) -> DiscordWebhook:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        return DiscordWebhook(client, url, pause=self._pause)


async def test_an_alert_becomes_one_message() -> None:
    discord = Discord()
    await discord.webhook().send(ALERT)
    [request] = discord.requests
    assert request.url.params["wait"] == "true"
    body = json.loads(request.content)
    [embed] = body["embeds"]
    assert embed["title"] == ALERT.title
    assert embed["description"] == "One.\nTwo.\n[Chart](https://c.test/a) · [Token](https://t.test/b)"
    assert body["allowed_mentions"] == {"parse": []}


async def test_long_texts_are_cut_to_what_discord_accepts() -> None:
    discord = Discord()
    await discord.webhook().send(Alert("t" * 400, "\n".join("line" * 20 for _ in range(200)), ALERT.links))
    [embed] = json.loads(discord.requests[0].content)["embeds"]
    assert len(embed["title"]) <= 256
    assert len(embed["description"]) <= 4096
    assert embed["description"].endswith("[Token](https://t.test/b)")


async def test_it_waits_as_long_as_discord_asks() -> None:
    discord = Discord(httpx.Response(429, json={"retry_after": 1.5, "global": False}))
    await discord.webhook().send(ALERT)
    assert discord.pauses == [1.5]
    assert len(discord.requests) == 2


async def test_a_short_failure_is_tried_again() -> None:
    discord = Discord(httpx.Response(502), httpx.ConnectError("down"))
    await discord.webhook().send(ALERT)
    assert len(discord.requests) == 3


@pytest.mark.parametrize("answer", [httpx.Response(404, json={"message": "Unknown Webhook"}), httpx.Response(401)])
async def test_a_deleted_webhook_is_said_without_its_secret(answer: httpx.Response) -> None:
    discord = Discord(answer)
    with pytest.raises(WebhookError, match="no longer exists") as caught:
        await discord.webhook().send(ALERT)
    assert "s3cr3t" not in str(caught.value)
    assert len(discord.requests) == 1


async def test_giving_up_does_not_reveal_the_secret() -> None:
    discord = Discord(*[httpx.ConnectError(f"cannot reach {URL}")] * 10)
    with pytest.raises(WebhookError) as caught:
        await discord.webhook().send(ALERT)
    assert "s3cr3t" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    "url", ["", "https://evil.test/api/webhooks/1/x", "http://discord.com/api/webhooks/1/x", "https://discord.com/channels/1/2"]
)
def test_anything_else_than_a_discord_webhook_is_refused(url: str) -> None:
    with pytest.raises(WebhookError, match="webhook"):
        Discord().webhook(url)


@pytest.mark.parametrize("host", ["discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"])
def test_all_of_discords_addresses_are_accepted(host: str) -> None:
    Discord().webhook(f"https://{host}/api/webhooks/1/abc")
