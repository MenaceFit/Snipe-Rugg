"""The window: what its page asks the program, and who may ask."""
from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from snipe_rugg.app import server
from snipe_rugg.app.control import Control
from snipe_rugg.app.server import KEY_HEADER, build
from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.radar import alerts
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.outcomes import FollowUp
from snipe_rugg.radar.pools import Pool
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import AlertRecord, RadarStore
from tests.evm_launches import SETTINGS, Launch, launch_market
from tests.evm_node import addr
from tests.evm_web import FakeWeb

SHARP, LUCKY = addr(0x5A), addr(0x1C)
WEBHOOK = "https://discord.com/api/webhooks/123/abc-DEF"


class Page:
    """What the page in the browser can do."""

    def __init__(self, client: TestClient[Any, Any], control: Control, web: FakeWeb, folder: Path) -> None:
        self.client, self.control, self.web, self.folder = client, control, web, folder

    async def get(self, path: str, status: int = 200) -> Any:
        async with self.client.get(path, headers={KEY_HEADER: self.control.key}) as response:
            assert response.status == status, await response.text()
            return await response.json()

    async def post(self, path: str, status: int = 200, **body: Any) -> Any:
        async with self.client.post(path, json=body, headers={KEY_HEADER: self.control.key}) as response:
            assert response.status == status, await response.text()
            return await response.json()

    async def job(self, kind: str, **body: Any) -> Any:
        await self.post("/api/job", kind=kind, **body)
        async with asyncio.timeout(20):
            while (state := await self.get("/api/state"))["job"]["state"] in ("waiting", "running"):
                await asyncio.sleep(0.01)
        return state["job"]


@pytest.fixture
async def page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Page]:
    monkeypatch.chdir(tmp_path)
    for name in ("DISCORD_WEBHOOK_URL", "DISCORD_TOKEN", "RADAR_FOLLOW", "RADAR_ONLY_AGREED", "SOLANA_RPC_HTTP"):
        monkeypatch.delenv(name, raising=False)
    market = launch_market(chain_id=57073)
    for number in range(3):
        launch = Launch(market, number)
        launch.sell(SHARP, launch.buy(SHARP, minute=10), minute=180)
    Launch(market, 3).buy(LUCKY, minute=10)
    web = FakeWeb()
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/radar.db")
    await init_models(engine)
    registry = Registry([web.add_chain("ink", market.node)])
    radar = Radar(web.network(), registry, RadarStore(create_session_factory(engine)), SETTINGS)
    control = Control(radar, env_file=tmp_path / ".env")
    async with TestClient(TestServer(build(control))) as client:
        yield Page(client, control, web, tmp_path)
    await control.close()
    await engine.dispose()


# -- who may ask ---------------------------------------------------------------------------


async def test_the_page_is_served_with_its_key(page: Page) -> None:
    async with page.client.get("/") as response:
        assert response.status == 200
        assert page.control.key in await response.text()
        assert "default-src 'self'" in response.headers["Content-Security-Policy"]
        assert response.headers["X-Frame-Options"] == "DENY"
    for file in ("app.js", "app.css", "archivo.woff2"):
        async with page.client.get(f"/static/{file}") as response:
            assert response.status == 200


async def test_another_web_site_cannot_command_the_program(page: Page) -> None:
    async with page.client.post("/api/radar", json={"on": True}) as response:  # no key: what a foreign page could send
        assert response.status == 403
    async with page.client.get("/api/state", headers={KEY_HEADER: "guess"}) as response:
        assert response.status == 403
    headers = {"Host": "evil.example", KEY_HEADER: page.control.key}  # a name made to point at this computer
    for path in ("/", "/api/state"):
        async with page.client.get(path, headers=headers) as response:
            assert response.status == 403
            assert page.control.key not in await response.text()


# -- searching --------------------------------------------------------------------------------


async def test_from_nothing_to_wallets_worth_following(page: Page) -> None:
    state = await page.get("/api/state")
    assert (state["running"], state["job"], state["counts"]) == (False, None, {"chains": 0, "followed": 0})
    ranking = (await page.job("hot"))["result"]
    assert [heat["chain"] for heat in ranking["heats"]] == ["ink"]
    job = await page.job("scan", chain="ink")
    assert job["state"] == "done"
    assert job["result"]["runners"] == 4
    assert any("échantillon" in step["text"] for step in job["steps"])
    runners = await page.get("/api/runners")
    assert {r["symbol"] for r in runners} == {"RUN0", "RUN1", "RUN2", "RUN3"}
    assert runners[0]["links"]
    [best, *_] = await page.get("/api/wallets")
    assert best["wallet"] == SHARP
    assert (best["runners"], best["wins"], best["losses"]) == (3, 3, 0)
    buyers = await page.get(f"/api/runner?chain=ink&token={runners[0]['token']}")
    assert {b["wallet"] for b in buyers} & {SHARP, LUCKY}
    known = await page.get(f"/api/wallet/{SHARP}")
    assert len(known["hits"]) == 3
    assert (await page.get(f"/api/wallet/{SHARP}/places")) is not None
    assert (await page.post("/api/follow", top=5))["wallets"] == [SHARP]
    assert (await page.get("/api/state"))["counts"] == {"chains": 1, "followed": 1}


async def test_a_blind_test(page: Page) -> None:
    job = await page.job("validate", chain="ink", hours=36, count=5)
    assert job["state"] == "done"
    assert "chosen" in job["result"]


async def test_one_search_at_a_time_and_it_can_be_stopped(page: Page) -> None:
    async with page.control.radar.search:  # the radar's own search is under way
        await page.post("/api/job", kind="hot")
        await asyncio.sleep(0.05)
        assert (await page.get("/api/state"))["job"]["state"] == "waiting"
        refused = await page.post("/api/job", 400, kind="hot")
        assert "déjà" in refused["error"]
        await page.post("/api/job/cancel")
        assert (await page.get("/api/state"))["job"]["state"] == "cancelled"
    assert (await page.job("hot"))["state"] == "done"


async def test_a_mistake_is_explained_in_french(page: Page) -> None:
    assert "Aucune chaîne" in (await page.post("/api/job", 400, kind="scan", chain="nowhere"))["error"]
    assert "adresse de wallet" in (await page.post("/api/follow", 400, address="0x12"))["error"]
    assert "clé privée" in (await page.post("/api/follow", 400, address="ab" * 32))["error"]
    assert "chaîne" in (await page.post("/api/token", 400, chain="ink", address=addr(0x99)))["error"]
    await page.post("/api/job", 400, kind="nonsense")


async def test_a_node_that_fails_ends_the_search_with_a_reason(page: Page) -> None:
    page.web.nodes.clear()
    job = await page.job("scan", chain="ink")
    assert job["state"] == "failed"
    assert job["error"]


async def test_following_by_hand(page: Page) -> None:
    await page.post("/api/follow", address=LUCKY, name="chanceux")
    [followed] = await page.get("/api/followed")
    assert (followed["wallet"], followed["name"], followed["manual"]) == (LUCKY, "chanceux", True)
    await page.post("/api/unfollow", address=LUCKY)
    assert await page.get("/api/followed") == []


async def test_a_token_is_checked(page: Page) -> None:
    await page.job("scan", chain="ink")
    token = (await page.get("/api/runners"))[0]["token"]
    verdict = await page.post("/api/token", chain="ink", address=token)
    assert verdict["level"] in ("ok", "unknown", "warning", "danger")
    assert verdict["checks"]


# -- the radar itself ----------------------------------------------------------------------------


async def _until(check: Callable[[], Awaitable[object]]) -> None:
    async with asyncio.timeout(20):
        while not await check():
            await asyncio.sleep(0.02)


async def test_the_radar_starts_stops_and_tells_what_it_does(page: Page) -> None:
    assert (await page.post("/api/radar", on=True))["running"]
    await page.post("/api/radar", on=True)  # twice is once

    async def found() -> bool:
        return any(item["facts"].get("topic") == "round" for item in (await page.get("/api/state?after=0"))["feed"])

    await _until(found)
    state = await page.get("/api/state")
    assert state["running"] and state["news"]
    assert state["counts"]["followed"] == 1
    last = state["feed"][-1]["id"]
    assert (await page.get(f"/api/state?after={last}"))["feed"] == []
    assert not (await page.post("/api/radar", on=False))["running"]


async def test_alerts_also_go_to_discord(page: Page) -> None:
    posted: list[bytes] = []

    def discord(request: httpx.Request) -> httpx.Response:
        posted.append(request.content)
        return httpx.Response(200, json={"name": "alertes"})

    page.web.sites["discord.com"] = discord
    await page.post("/api/settings", webhook=WEBHOOK)
    await page.control.deliver(Alert("COIN on Ink", "text"))
    assert any(b"COIN on Ink" in body for body in posted)
    posted.clear()
    assert (await page.post("/api/webhook/test"))["name"] == "alertes"
    assert len(posted) == 2  # its name, then a message
    page.web.sites["discord.com"] = lambda request: httpx.Response(404)
    await page.control.deliver(Alert("again", "text"))  # shown all the same
    state = await page.get("/api/state?after=0")
    assert [item["title"] for item in state["feed"]] == ["COIN on Ink", "again"]
    assert "n'existe plus" in state["news"][-1]["text"]


async def test_what_became_of_an_announced_token(page: Page) -> None:
    """One line per token, against its first alert, with everybody who joined since."""
    pool = Pool(addr(0x90), addr(0x90), addr(7), addr(0xE7))
    for kind, people, price in ((Kind.BUY, 1, 1.0), (Kind.CONVERGENCE, 3, 2.0)):
        follow_up = FollowUp(pool, addr(7), price, started=1, measured_block=1, last=3 / price, peak=4 / price)
        await page.control.radar.store.save_alert(
            AlertRecord(kind, 57073, "ink", addr(7), "COIN", (SHARP,), people, traded_at=1_700_000_000, block=5, follow_up=follow_up)
        )
    told = await page.get("/api/outcomes")
    [token] = told["tokens"]
    assert (token["symbol"], token["people"], token["last"], token["peak"]) == ("COIN", 3, 3.0, 4.0)
    assert {r["kind"] for r in told["results"]} == {"buy", "convergence"}


# -- settings --------------------------------------------------------------------------------------


async def test_settings_are_kept_in_the_env_file(page: Page) -> None:
    (page.folder / ".env").write_text("# mine\nLOG_LEVEL=DEBUG\nRADAR_FOLLOW=15\nDISCORD_TOKEN=secret\n", encoding="utf-8")
    before = await page.get("/api/settings")
    assert (before["follow"], before["webhook_set"], before["only_agreed"]) == (15, False, False)
    after = await page.post("/api/settings", follow=30, only_agreed=True, webhook=WEBHOOK)
    assert (after["follow"], after["webhook_set"], after["only_agreed"]) == (30, True, True)
    assert "abc-DEF" not in str(after)  # a webhook's address is a password
    kept = (page.folder / ".env").read_text(encoding="utf-8")
    assert kept.startswith("# mine\nLOG_LEVEL=DEBUG\nRADAR_FOLLOW=30\nDISCORD_TOKEN=secret\n")
    assert f"DISCORD_WEBHOOK_URL={WEBHOOK}" in kept
    await page.post("/api/settings", webhook="")
    assert not (await page.get("/api/settings"))["webhook_set"]


@pytest.mark.parametrize("wrong", [
    {"follow": 0}, {"follow": 10_000}, {"every_hours": 0.1}, {"chains": 0}, {"follow": "many"},
    {"webhook": "https://example.com/x"}, {"webhook": WEBHOOK + "\nDATABASE_URL=evil"}, {"unknown": 1},
])
async def test_settings_that_make_no_sense_change_nothing(page: Page, wrong: dict[str, Any]) -> None:
    assert (await page.post("/api/settings", 400, **wrong))["error"]
    assert not (page.folder / ".env").exists()


async def test_the_diagnosis(page: Page) -> None:
    checks = await page.get("/api/doctor")
    assert {check["name"] for check in checks} >= {"Mémoire", "Chaînes"}


async def test_quitting(page: Page) -> None:
    await page.post("/api/quit")
    assert page.control.quitting.is_set()


# -- the page itself ----------------------------------------------------------------


STATIC = Path(server.__file__).parent / "static"


def test_the_page_words_every_kind_of_alert() -> None:
    told = set(re.findall(r'"topic": "(\w+)"', Path(alerts.__file__).read_text(encoding="utf-8"))) | {kind.value for kind in Kind}
    worded = set(re.findall(r'case "(\w+)":', (STATIC / "words.js").read_text(encoding="utf-8")))
    assert told and told <= worded


async def test_the_page_only_asks_for_what_exists(page: Page) -> None:
    asked = set(re.findall(r'["`](/api/[a-z/]+)', (STATIC / "app.js").read_text(encoding="utf-8")))
    routes = " ".join(str(r.resource.canonical) for r in server.build(page.control).router.routes() if r.resource)
    assert len(asked) > 12 and [path for path in asked if path.rstrip("/") not in routes] == []


def test_the_page_never_reads_text_as_html() -> None:
    """Token names are chosen by strangers."""
    for script in STATIC.glob("*.js"):
        text = script.read_text(encoding="utf-8")
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(", text), script.name
