"""Is everything in place? And if not, what should be done about it?"""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from snipe_rugg.chains.registry import Registry
from snipe_rugg.config import Settings
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.doctor import Check, examine
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import RadarStore
from tests.evm_launches import SETTINGS, launch_market
from tests.evm_node import addr
from tests.evm_web import FakeWeb

WEBHOOK = "https://discord.com/api/webhooks/123/s3cr3t"


class Bench:
    def __init__(self, store: RadarStore) -> None:
        self.store = store
        self.web = FakeWeb()
        self.registry = Registry([self.web.add_chain("ink", launch_market(chain_id=57073).node)])
        self.discord: dict[str, httpx.Response] = {}
        self.web.sites["discord.com"] = lambda request: self.discord.get(request.url.path, httpx.Response(404))
        self.web.sites["solana.test"] = lambda request: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "ok"})

    async def examine(self, **settings: object) -> dict[str, Check]:
        radar = Radar(self.web.network(), self.registry, self.store, SETTINGS)
        known = Settings(_env_file=None, solana_rpc_http="https://solana.test", **settings)  # type: ignore[arg-type, call-arg]
        return {check.name: check for check in await examine(radar, known)}


@pytest.fixture
async def bench(tmp_path: Path) -> AsyncIterator[Bench]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/radar.db")
    await init_models(engine)
    yield Bench(RadarStore(create_session_factory(engine)))
    await engine.dispose()


async def test_nothing_set_up_is_fine_for_the_radar(bench: Bench) -> None:
    await bench.store.follow(addr(0x5A))
    checks = await bench.examine()
    assert {name: check.ok for name, check in checks.items()} == {
        "memory": True, "chains": True, "Discord webhook": None, "Discord bot": None, "Solana": True
    }
    assert "1 wallet followed" in checks["memory"].text
    assert "1 of the 1 busiest chains" in checks["chains"].text


async def test_no_chain_answering_is_a_problem_with_this_computer(bench: Bench) -> None:
    bench.web.nodes.clear()
    check = (await bench.examine())["chains"]
    assert check.ok is False
    assert "connection" in check.text


async def test_the_webhook_is_checked_without_posting(bench: Bench) -> None:
    bench.discord["/api/webhooks/123/s3cr3t"] = httpx.Response(200, json={"name": "Radar"})
    check = (await bench.examine(discord_webhook_url=WEBHOOK))["Discord webhook"]
    assert (check.ok, "Radar" in check.text) == (True, True)


@pytest.mark.parametrize("url", [WEBHOOK, "https://example.com/hook"])
async def test_a_wrong_webhook_is_told_without_repeating_it(bench: Bench, url: str) -> None:
    check = (await bench.examine(discord_webhook_url=url))["Discord webhook"]
    assert check.ok is False
    assert url not in check.text


async def test_the_bot_and_its_channel(bench: Bench) -> None:
    bench.discord["/api/v10/users/@me"] = httpx.Response(200, json={"username": "sniper"})
    bench.discord["/api/v10/channels/42"] = httpx.Response(200, json={"name": "alerts"})
    check = (await bench.examine(discord_token="t0ken", discord_alert_channel_id=42))["Discord bot"]
    assert check.ok is True
    assert "sniper" in check.text
    assert "#alerts" in check.text


@pytest.mark.parametrize(
    ("me", "channel", "number", "expected"),
    [
        (401, 200, 42, "DISCORD_TOKEN"),
        (200, 404, 42, "DISCORD_ALERT_CHANNEL_ID"),
        (200, 403, 42, "invite"),
        (200, 200, None, "DISCORD_ALERT_CHANNEL_ID"),
    ],
)
async def test_what_keeps_the_bot_from_working(bench: Bench, me: int, channel: int, number: int | None, expected: str) -> None:
    bench.discord["/api/v10/users/@me"] = httpx.Response(me, json={"username": "sniper"})
    bench.discord["/api/v10/channels/42"] = httpx.Response(channel, json={"name": "alerts"})
    check = (await bench.examine(discord_token="t0ken", discord_alert_channel_id=number))["Discord bot"]
    assert check.ok is False
    assert expected in check.text
    assert "t0ken" not in check.text
