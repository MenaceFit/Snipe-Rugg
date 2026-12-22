"""What the command line and the Discord bot share: chains, scans, wallets, checks."""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from snipe_rugg.chains.registry import Registry, UnknownChain
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.radar.safety import Level
from snipe_rugg.radar.service import NotANode, Radar
from snipe_rugg.radar.store import RadarStore
from tests.evm_launches import DAY, HOUR, SETTINGS, Launch, launch_market
from tests.evm_node import addr
from tests.evm_web import FakeWeb

SHARP, LUCKY = addr(0x5A), addr(0x1C)


class Bench:
    def __init__(self, folder: Path, store: RadarStore) -> None:
        self.file = folder / "chains.json"
        self.store = store
        self.web = FakeWeb()
        self.ink = launch_market(chain_id=57073)
        self.registry = Registry([self.web.add_chain("ink", self.ink.node)])

    def radar(self) -> Radar:
        """A program freshly started: only what is on disk is known."""
        registry = Registry([*self.registry, *(Registry.read(self.file) if self.file.exists() else ())])
        return Radar(self.web.network(), registry, self.store, SETTINGS, chains_file=self.file)


@pytest.fixture
async def bench(tmp_path: Path) -> AsyncIterator[Bench]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/radar.db")
    await init_models(engine)
    yield Bench(tmp_path, RadarStore(create_session_factory(engine)))
    await engine.dispose()


async def test_a_chain_is_known_by_name_or_number(bench: Bench) -> None:
    radar = bench.radar()
    assert (await radar.chain("ink")).chain_id == (await radar.chain("57073")).chain_id == 57073
    with pytest.raises(UnknownChain, match="address of one of its nodes"):
        await radar.chain("brandnew")


async def test_a_chain_nobody_lists_is_reached_through_one_of_its_nodes(bench: Bench) -> None:
    """The whole point: a chain so new that no list knows it."""
    bench.web.add_chain("brandnew", launch_market(chain_id=424242).node)
    chain = await bench.radar().chain("https://brandnew.test/")
    assert (chain.chain_id, chain.rpc_urls) == (424242, ("https://brandnew.test",))
    again = await bench.radar().chain("424242")  # after a restart, it is still known
    assert again == chain
    assert await bench.radar().chain(chain.key) == chain


async def test_ones_own_node_for_a_known_chain_is_used_first(bench: Bench) -> None:
    bench.web.add_chain("mine", bench.ink.node)
    chain = await bench.radar().chain("https://mine.test")
    assert (chain.key, chain.rpc_urls) == ("ink", ("https://mine.test", "https://ink.test"))
    assert (await bench.radar().chain("ink")).rpc_urls[0] == "https://mine.test"


async def test_an_address_that_is_not_a_node(bench: Bench) -> None:
    with pytest.raises(NotANode, match="did not answer"):
        await bench.radar().chain("https://nothing.test/?key=SECRET")
    assert not bench.file.exists()


async def test_the_key_in_a_nodes_address_is_not_repeated(bench: Bench) -> None:
    with pytest.raises(NotANode) as caught:
        await bench.radar().chain("https://nothing.test/v1/SECRET?key=SECRET")
    assert "SECRET" not in str(caught.value)


async def test_a_scan_is_remembered(bench: Bench) -> None:
    for number in range(3):
        launch = Launch(bench.ink, number)
        launch.sell(SHARP, launch.buy(SHARP, minute=10), minute=180)
        launch.buy(LUCKY, minute=20) if number == 0 else None
    radar = bench.radar()
    scan = await radar.scan(await radar.chain("ink"))
    assert len(scan.hunt.runners) == 3
    assert (await bench.store.best_wallets())[0].wallet == SHARP
    assert len(await bench.store.runners()) == 3


async def test_past_finds_decide_whose_record_is_read(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = Launch(bench.ink, 0)
    launch.buy(SHARP, minute=10)
    seen = []

    async def past_hits() -> dict[str, int]:
        return {SHARP: 4}

    async def scan_chain(*_args: object, **options: object) -> object:
        seen.append(options["past_hits"])
        raise RuntimeError("enough")

    monkeypatch.setattr(bench.store, "past_hits", past_hits)
    monkeypatch.setattr("snipe_rugg.radar.service.scan_chain", scan_chain)
    radar = bench.radar()
    with pytest.raises(RuntimeError, match="enough"):
        await radar.scan(await radar.chain("ink"))
    assert seen == [{SHARP: 4}]


async def test_where_a_wallet_is_active(bench: Bench) -> None:
    abstract = launch_market(chain_id=2741)
    bench.registry = Registry([*bench.registry, bench.web.add_chain("abstract", abstract.node)])
    abstract.node.nonces[SHARP] = 7
    presences = await bench.radar().whereabouts(SHARP)
    assert [(p.chain.key, p.transactions) for p in presences.of(SHARP)] == [("abstract", 7)]


async def test_a_token_is_checked_on_demand(bench: Bench) -> None:
    market = bench.ink
    token = market.token("TRAP", born=3 * DAY - 2 * HOUR)
    pool = market.pool(token)
    for i in range(30):
        market.buy(addr(0x7000 + i), pool, token, amount=1000, spend=0.1, block=3 * DAY - HOUR + i)
    market.blocked[token] = {pool}  # nobody can sell
    radar = bench.radar()
    safety = await radar.check(await radar.chain("ink"), token.upper().replace("0X", "0x"))
    assert safety.token.symbol == "TRAP"
    assert safety.level is Level.DANGER


async def test_a_token_looked_for_on_the_wrong_chain(bench: Bench) -> None:
    """Nothing there is not "no known trap found"."""
    radar = bench.radar()
    with pytest.raises(ValueError, match="no token at this address"):
        await radar.check(await radar.chain("ink"), addr(0xDEAD5))


async def test_major_chains_are_left_out_unless_asked_for(bench: Bench) -> None:
    base = launch_market(chain_id=8453)
    bench.registry = Registry([*bench.registry, bench.web.add_chain("base", base.node)])
    ranking = await bench.radar().hot()
    assert {heat.chain.key for heat in ranking.heats} == {"ink"}
    ranking = await bench.radar().hot(majors=True)
    assert {heat.chain.key for heat in ranking.heats} == {"ink", "base"}
