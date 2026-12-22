from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Sequence
from pathlib import Path

import httpx
import orjson
import pytest

from snipe_rugg.chains.discovery import (
    CHAINLIST,
    COINGECKO,
    GECKOTERMINAL,
    LLAMA_CHAINS,
    discover_chains,
)
from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.registry import Registry, UnknownChain
from tests.evm_node import FakeNode

INK = Chain(57073, "ink", "Ink", "ETH", ("https://a.test", "https://b.test"))
ROBINHOOD = Chain(4663, "robinhood", "Robinhood Chain", "ETH", ("https://c.test",))


def test_a_chain_is_found_by_key_name_or_number() -> None:
    registry = Registry([INK, ROBINHOOD])
    for query in ("robinhood", "Robinhood Chain", "ROBINHOOD", "4663", " robinhood "):
        assert registry.find(query) is ROBINHOOD


def test_a_typo_gets_suggestions() -> None:
    with pytest.raises(UnknownChain, match="robinhood"):
        Registry([INK, ROBINHOOD]).find("robinhod")


def test_the_bundled_list_covers_many_chains_and_works_offline() -> None:
    registry = Registry.load()
    assert len(registry) > 120
    assert registry.find("ink").chain_id == 57073
    assert registry.find("robinhood").chain_id == 4663
    assert registry.find("hyperevm").native_symbol == "HYPE"
    assert all(chain.rpc_urls for chain in registry)
    assert all(url.startswith("https://") for chain in registry for url in chain.rpc_urls)
    assert len({chain.key for chain in registry}) == len(registry)


def test_the_users_own_file_adds_and_replaces_chains(tmp_path: Path) -> None:
    file = tmp_path / "chains.json"
    file.write_text(json.dumps([
        {"chain_id": 57073, "key": "ink", "name": "Ink", "native_symbol": "ETH", "rpc_urls": ["https://mine.test"]},
        {"chain_id": 424242, "key": "brandnew", "name": "Brand New", "native_symbol": "NEW", "rpc_urls": ["https://new.test"]},
    ]))
    registry = Registry.load(file)
    assert registry.find("ink").rpc_urls == ("https://mine.test",)
    assert registry.find("brandnew").chain_id == 424242


def test_a_broken_user_file_is_named_in_the_error(tmp_path: Path) -> None:
    file = tmp_path / "chains.json"
    file.write_text('[{"chain_id": 5}]')
    with pytest.raises(ValueError, match="chains.json"):
        Registry.load(file)


def test_saving_and_loading_gives_the_same_chains(tmp_path: Path) -> None:
    file = tmp_path / "deep" / "chains.json"
    Registry([INK, ROBINHOOD]).save(file)
    assert Registry.load(file).find("ink") == INK


# -- discovery: four public lists, then every endpoint is tried for real --------------


class Web:
    """The public lists and a few nodes, all served from memory."""

    def __init__(self) -> None:
        self.nodes: dict[str, FakeNode] = {}
        self.chainlist: list[dict[str, object]] = []
        self.networks: list[dict[str, object]] = []
        self.platforms: list[dict[str, object]] = []
        self.down: set[str] = set()
        self.limited: dict[str, int] = {}  # list -> answers "too many requests" that many times
        self.unlucky: dict[str, int] = {}  # node -> can't be connected to that many times

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        base = url.split("?")[0]
        if base in self.down:
            return httpx.Response(503)
        if self.limited.get(base, 0) > 0:
            self.limited[base] -= 1
            return httpx.Response(429)
        if base == GECKOTERMINAL:
            return httpx.Response(200, json={"data": self.networks if "page=1" in url else []})
        pages = {CHAINLIST: self.chainlist, COINGECKO: self.platforms, LLAMA_CHAINS: []}
        if base in pages:
            return httpx.Response(200, json=pages[base])
        if self.unlucky.get(base.rstrip("/"), 0) > 0:
            self.unlucky[base.rstrip("/")] -= 1
            raise httpx.ConnectError("no route")
        node = self.nodes.get(base.rstrip("/"))
        return node.handle(request) if node else httpx.Response(502)


def _entry(chain_id: int, name: str, *urls: str, **more: object) -> dict[str, object]:
    return {
        "chainId": chain_id, "name": name, "shortName": name.lower().split()[0], "nativeCurrency": {"symbol": "ETH"},
        "rpc": [{"url": u} for u in urls], "explorers": [{"url": "https://scan.test"}], "isTestnet": False, **more,
    }


async def _discover(web: Web, known: Sequence[Chain] = ()) -> dict[int, Chain]:
    now = 1_700_100_000
    for node in web.nodes.values():
        node.head = 100_000  # one second per block: `now` is its latest block
    return {chain.chain_id: chain for chain in await discover_chains(web.client(), known=known, now=now)}


async def test_chains_are_kept_when_one_free_node_can_serve_them() -> None:
    web = Web()
    web.chainlist = [_entry(4663, "Robinhood Chain", "https://good.test", "https://dead.test"), _entry(1, "Lonely", "https://dead.test")]
    web.networks = [{"id": "robinhood", "attributes": {"name": "Robinhood", "coingecko_asset_platform_id": "rh"}}]
    web.platforms = [{"id": "rh", "chain_identifier": 4663}]
    web.nodes = {"https://good.test": FakeNode(chain_id=4663)}
    chains = await _discover(web)
    assert set(chains) == {4663}
    chain = chains[4663]
    assert (chain.key, chain.name, chain.native_symbol) == ("robinhood", "Robinhood Chain", "ETH")
    assert (chain.geckoterminal, chain.explorer) == ("robinhood", "https://scan.test")
    assert chain.rpc_urls == ("https://good.test",)


async def test_unusable_nodes_are_dropped() -> None:
    web = Web()
    urls = ["https://wrongchain.test", "https://noopenlogs.test", "https://stuck.test", "https://good.test"]
    web.chainlist = [_entry(7, "Seven", *urls)]
    web.nodes = {
        "https://wrongchain.test": FakeNode(chain_id=8),
        "https://noopenlogs.test": FakeNode(chain_id=7, needs_address=True),
        "https://stuck.test": FakeNode(chain_id=7),
        "https://good.test": FakeNode(chain_id=7),
    }
    web.nodes["https://stuck.test"].time_of = lambda block: 1_600_000_000  # type: ignore[method-assign]
    assert (await _discover(web))[7].rpc_urls == ("https://good.test",)


async def test_urls_with_someones_key_testnets_and_plain_http_are_never_used() -> None:
    web = Web()
    key = "1659dfb40aa24bbb8153a677b98064d7"
    urls = [f"https://node.test/v1/{key}", "https://node.test/${API_KEY}", "http://plain.test", "wss://ws.test"]
    web.chainlist = [_entry(7, "Seven", *urls), _entry(9, "Nine Testnet", "https://good.test", isTestnet=True)]
    web.nodes = {u: FakeNode(chain_id=7) for u in urls} | {"https://good.test": FakeNode(chain_id=9)}
    assert await _discover(web) == {}


async def test_nodes_that_remember_old_state_and_answer_wide_ranges_come_first() -> None:
    web = Web()
    web.chainlist = [_entry(7, "Seven", "https://narrow.test", "https://forgetful.test", "https://best.test")]
    web.nodes = {
        "https://narrow.test": FakeNode(chain_id=7, max_span=100),
        "https://forgetful.test": FakeNode(chain_id=7, state_floor=99_000),
        "https://best.test": FakeNode(chain_id=7),
    }
    assert (await _discover(web))[7].rpc_urls == ("https://best.test", "https://forgetful.test", "https://narrow.test")


async def test_a_busy_node_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asking thousands of nodes at once gets many "too many requests": not a refusal."""
    monkeypatch.setattr("snipe_rugg.chains.discovery._PATIENCE", (0.0, 0.01, 0.01))
    web = Web()
    web.chainlist = [_entry(7, "Seven", "https://busy.test"), _entry(8, "Eight", "https://hopeless.test")]
    web.nodes = {"https://busy.test": FakeNode(chain_id=7), "https://hopeless.test": FakeNode(chain_id=8)}
    web.nodes["https://busy.test"].throttle_next = 2
    web.nodes["https://hopeless.test"].throttle_next = 1000
    assert set(await _discover(web)) == {7}


async def test_a_gateway_that_refuses_everybody_is_quickly_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Some companies serve a thousand chains behind one limit: waiting for each would take hours."""
    monkeypatch.setattr("snipe_rugg.chains.discovery._PATIENCE", (0.0, 0.01, 0.01))
    web = Web()
    web.chainlist = [_entry(n, f"Chain {n}", f"https://{n}.gateway.test", f"https://node{n}.own{n}.test") for n in range(1, 60)]
    for n in range(1, 60):
        web.nodes[f"https://{n}.gateway.test"] = FakeNode(chain_id=n)
        web.nodes[f"https://{n}.gateway.test"].throttle_next = 1000
        web.nodes[f"https://node{n}.own{n}.test"] = FakeNode(chain_id=n)
    assert len(await _discover(web)) == 59
    asked = sum(1000 - node.throttle_next for url, node in web.nodes.items() if "gateway" in url)
    assert asked <= 3 * 12


async def test_waiting_for_one_gateway_has_a_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """One that answers now and then never looks hopeless, and has a thousand chains to wait for."""
    waited: list[float] = []

    async def instant(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr("snipe_rugg.chains.discovery.asyncio.sleep", instant)
    web = Web()
    web.chainlist = [_entry(n, f"Chain {n}", f"https://{n}.gateway.test") for n in range(1, 200)]
    for n in range(1, 200):
        web.nodes[f"https://{n}.gateway.test"] = FakeNode(chain_id=n)
        web.nodes[f"https://{n}.gateway.test"].throttle_next = 1
    found = await _discover(web)
    assert 10 < len(found) < 199
    assert sum(waited) <= 2 * (60 + 4 * 6)  # there are two passes


async def test_a_slow_gateway_serving_everybody_does_not_hold_everything_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("snipe_rugg.chains.discovery._PROVIDER_SECONDS", 0.2)
    web = Web()
    web.chainlist = [_entry(n, f"Chain {n}", f"https://{n}.gateway.test", f"https://node{n}.own{n}.test") for n in range(1, 200)]
    for n in range(1, 200):
        web.nodes[f"https://{n}.gateway.test"] = FakeNode(chain_id=n)
        web.nodes[f"https://node{n}.own{n}.test"] = FakeNode(chain_id=n)

    async def slowly(request: httpx.Request) -> httpx.Response:
        if "gateway" in request.url.host:
            await asyncio.sleep(0.03)
        return web._handle(request)

    started = time.monotonic()
    found = await discover_chains(httpx.AsyncClient(transport=httpx.MockTransport(slowly)), now=1_700_100_000)
    assert time.monotonic() - started < 3  # 7 seconds if every one of its nodes were tried
    assert len(found) == 199


async def test_chains_known_for_their_trading_are_tried_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patience is limited, so it goes to the chains that have something to show."""

    async def instant(seconds: float) -> None:
        return None

    monkeypatch.setattr("snipe_rugg.chains.discovery.asyncio.sleep", instant)
    web = Web()
    web.chainlist = [_entry(n, f"Chain {n}", f"https://{n}.gateway.test") for n in range(1, 200)]
    for n in range(1, 200):
        web.nodes[f"https://{n}.gateway.test"] = FakeNode(chain_id=n)
        web.nodes[f"https://{n}.gateway.test"].throttle_next = 1
    web.networks = [{"id": "busy", "attributes": {"name": "Busy", "coingecko_asset_platform_id": "busy"}}]
    web.platforms = [{"id": "busy", "chain_identifier": 199}]
    assert 199 in await _discover(web)


async def test_what_was_lost_in_the_rush_gets_a_second_look(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forty questions at a time, some good nodes give up; asked calmly later, they answer."""
    monkeypatch.setattr("snipe_rugg.chains.discovery._PATIENCE", (0.0, 0.01, 0.01))
    web = Web()
    web.chainlist = [_entry(7, "Seven", "https://overwhelmed.test")]
    web.nodes = {"https://overwhelmed.test": FakeNode(chain_id=7)}
    web.nodes["https://overwhelmed.test"].throttle_next = 3
    assert set(await _discover(web)) == {7}


async def test_chains_known_for_their_trading_are_asked_gently() -> None:
    """Asked forty at a time, free providers refuse everybody; fourteen at a time, nearly all answer."""
    web = Web()
    web.chainlist = [_entry(n, f"Chain {n}", f"https://node.site{n}.test") for n in range(1, 101)]
    web.nodes = {f"https://node.site{n}.test": FakeNode(chain_id=n) for n in range(1, 101)}
    known = [Chain(n, f"chain{n}", f"Chain {n}", "ETH", (f"https://node.site{n}.test",)) for n in range(1, 51)]
    asking = {True: 0, False: 0}
    most = {True: 0, False: 0}

    async def slow(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if not host.startswith("node."):
            return web._handle(request)
        is_known = int(host.removeprefix("node.site").removesuffix(".test")) <= 50
        asking[is_known] += 1
        most[is_known] = max(most[is_known], asking[is_known])
        await asyncio.sleep(0.001)
        asking[is_known] -= 1
        return web._handle(request)

    for node in web.nodes.values():
        node.head = 100_000
    client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    assert len(await discover_chains(client, known=known, now=1_700_100_000)) == 100
    assert most[True] <= 14
    assert most[False] > 14


async def test_the_second_look_does_not_last_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two thousand nodes can be waiting for it, nearly all of them for good reasons."""
    monkeypatch.setattr("snipe_rugg.chains.discovery._PATIENCE", (0.0, 0.0, 0.0))
    monkeypatch.setattr("snipe_rugg.chains.discovery._SECOND_LOOK_SECONDS", 0.0)
    web = Web()
    web.chainlist = [_entry(n, f"Chain {n}", f"https://node.busy{n}.test") for n in range(1, 30)]
    web.chainlist.append(_entry(99, "Fine", "https://good.test"))
    web.nodes = {f"https://node.busy{n}.test": FakeNode(chain_id=n) for n in range(1, 30)}
    for node in web.nodes.values():
        node.throttle_next = 1000
    web.nodes["https://good.test"] = FakeNode(chain_id=99)
    assert set(await _discover(web)) == {99}
    assert sum(1000 - node.throttle_next for node in web.nodes.values() if node.throttle_next) == 3 * 29


async def test_a_chain_where_people_trade_deserves_several_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("snipe_rugg.chains.discovery._PATIENCE", (0.0, 0.01, 0.01))
    web = Web()
    urls = ["https://good.test", "https://busy.test", "https://unlucky.test"]
    web.chainlist = [_entry(7, "Seven", *urls), _entry(8, "Eight", "https://fine.test", "https://quiet.test")]
    web.networks = [{"id": "seven", "attributes": {"name": "Seven", "coingecko_asset_platform_id": "seven"}}]
    web.platforms = [{"id": "seven", "chain_identifier": 7}]
    web.nodes = {url: FakeNode(chain_id=7) for url in urls[:2]}
    web.nodes |= {url: FakeNode(chain_id=8) for url in ("https://fine.test", "https://quiet.test")}
    web.nodes["https://busy.test"].throttle_next = web.nodes["https://quiet.test"].throttle_next = 3
    web.unlucky = {"https://unlucky.test": 1}
    web.nodes["https://unlucky.test"] = FakeNode(chain_id=7)
    found = await _discover(web)
    assert set(found[7].rpc_urls) == set(urls)
    assert found[8].rpc_urls == ("https://fine.test",)  # one is enough where nobody trades


async def test_a_refresh_starts_from_what_was_known(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lists come and go: what worked last time is tried first, and names don't change."""
    monkeypatch.setattr("snipe_rugg.chains.discovery._LIST_PATIENCE", (0.0,))
    web = Web()
    web.down = {GECKOTERMINAL, COINGECKO}
    web.chainlist = [_entry(7, "Seven", "https://listed.test")]
    web.nodes = {"https://listed.test": FakeNode(chain_id=7), "https://mine.test": FakeNode(chain_id=7)}
    web.nodes["https://unlisted.test"] = FakeNode(chain_id=9)
    known = [
        Chain(7, "lucky", "Seven", "SVN", ("https://mine.test",), geckoterminal="lucky-seven"),
        Chain(9, "nine", "Nine", "NIN", ("https://unlisted.test",), explorer="https://nine.test"),
    ]
    found = await _discover(web, known)
    assert set(found[7].rpc_urls) == {"https://listed.test", "https://mine.test"}
    assert (found[7].key, found[7].geckoterminal) == ("lucky", "lucky-seven")
    assert (found[9].key, found[9].native_symbol, found[9].explorer) == ("nine", "NIN", "https://nine.test")


async def test_a_node_too_busy_today_is_not_a_dead_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refresh must never leave a chain with fewer spare nodes than before for no good reason."""
    monkeypatch.setattr("snipe_rugg.chains.discovery._PATIENCE", (0.0, 0.0, 0.0))
    web = Web()
    web.chainlist = [_entry(7, "Seven", "https://good.test", "https://never-worked.test")]
    web.nodes = {
        "https://good.test": FakeNode(chain_id=7),
        "https://never-worked.test": FakeNode(chain_id=7),
        "https://busy.test": FakeNode(chain_id=7),
        "https://moved.test": FakeNode(chain_id=8),
    }
    web.nodes["https://busy.test"].throttle_next = web.nodes["https://never-worked.test"].throttle_next = 1000
    old = ("https://moved.test", "https://busy.test", "https://good.test", "https://resting.test")
    found = await _discover(web, [Chain(7, "seven", "Seven", "ETH", old)])
    assert found[7].rpc_urls == ("https://good.test", "https://busy.test", "https://resting.test")


async def test_a_known_chain_out_of_reach_today_is_not_forgotten() -> None:
    web = Web()
    web.chainlist = [_entry(7, "Seven", "https://good.test"), _entry(8, "Eight", "https://dead.test")]
    web.nodes = {"https://good.test": FakeNode(chain_id=7)}
    eight = Chain(8, "eight", "Eight", "ETH", ("https://resting.test",), swaps_per_hour=1200)
    assert (await _discover(web, [eight]))[8] == eight


async def test_a_list_limiting_its_visitors_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """GeckoTerminal answers a few calls a minute, and its list has several pages."""
    monkeypatch.setattr("snipe_rugg.chains.discovery._LIST_PATIENCE", (0.0, 0.01, 0.01))
    web = Web()
    web.chainlist = [_entry(7, "Seven", "https://good.test")]
    web.networks = [{"id": "lucky-seven", "attributes": {"name": "Seven", "coingecko_asset_platform_id": "seven"}}]
    web.platforms = [{"id": "seven", "chain_identifier": 7}]
    web.nodes = {"https://good.test": FakeNode(chain_id=7)}
    web.limited = {GECKOTERMINAL: 2, COINGECKO: 1}
    assert (await _discover(web))[7].geckoterminal == "lucky-seven"


async def test_one_list_being_down_does_not_stop_the_others() -> None:
    web = Web()
    web.down = {COINGECKO, GECKOTERMINAL}
    web.chainlist = [_entry(7, "Seven", "https://good.test")]
    web.nodes = {"https://good.test": FakeNode(chain_id=7)}
    assert (await _discover(web))[7].key == "seven"


async def test_two_chains_never_share_a_key() -> None:
    web = Web()
    web.chainlist = [_entry(7, "Seven", "https://a.test"), _entry(77, "Seven", "https://b.test")]
    web.nodes = {"https://a.test": FakeNode(chain_id=7), "https://b.test": FakeNode(chain_id=77)}
    assert {c.key for c in (await _discover(web)).values()} == {"seven", "seven-77"}


def test_the_snapshot_is_plain_json() -> None:
    file = Path(__file__).parent.parent / "src/snipe_rugg/chains/data/chains.json"
    assert isinstance(orjson.loads(file.read_bytes()), list)
