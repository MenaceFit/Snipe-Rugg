"""Everything the radar can do, for the command line and the Discord bot alike."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Self

import httpx

from snipe_rugg.chains.discovery import discover_chains
from snipe_rugg.chains.footprint import Footprint, find_footprint
from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.network import Network
from snipe_rugg.chains.registry import Registry, UnknownChain
from snipe_rugg.db.base import create_session_factory, open_database
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.rpc import EvmRpc, EvmRpcError
from snipe_rugg.evm.tokens import describe_tokens
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.desk import Desk
from snipe_rugg.radar.hot import MAJOR_CHAINS, Ranking, rank_chains
from snipe_rugg.radar.safety import Safety, check_token
from snipe_rugg.radar.scan import Scan, scan_chain
from snipe_rugg.radar.settings import RadarSettings
from snipe_rugg.radar.store import RadarStore, clean_address
from snipe_rugg.radar.validate import Validation, validate
from snipe_rugg.radar.watch import Watch, WatchSettings
from snipe_rugg.radar.watcher import ChainWatcher

__all__ = ["NotANode", "Radar"]


class NotANode(ValueError):
    pass


def _quiet(_step: str) -> None:
    return None


class Radar:
    def __init__(
        self,
        network: Network,
        registry: Registry,
        store: RadarStore,
        settings: RadarSettings | None = None,
        *,
        chains_file: Path | None = None,
    ) -> None:
        self.network = network
        self.registry = registry
        self.store = store
        self.settings = settings or RadarSettings()
        self.search = asyncio.Lock()
        """To be held while looking at whole chains: free nodes serve one search well, and several badly."""
        self._chains_file = chains_file

    @classmethod
    @asynccontextmanager
    async def open(cls, database_url: str, chains_file: Path) -> AsyncIterator[Self]:
        """Ready to use, with its database created if need be."""
        registry = Registry.load(chains_file)
        async with open_database(database_url) as engine, Network() as network:
            yield cls(network, registry, RadarStore(create_session_factory(engine)), chains_file=chains_file)

    # -- chains -------------------------------------------------------------------

    async def chain(self, query: str) -> Chain:
        """By name or number; or, for a chain no list knows yet, by the address of
        one of its nodes, which is then remembered."""
        text = query.strip()
        if text.startswith(("https://", "http://")):
            return await self._introduce(text.rstrip("/"))
        try:
            return self.registry.find(text)
        except UnknownChain as exc:
            raise UnknownChain(f"{exc} A chain missing from the list can be given by the address of one of its nodes (https://...).") from None

    async def _introduce(self, url: str) -> Chain:
        host = httpx.URL(url).host  # the rest may hold a key: it is never repeated
        rpc = EvmRpc([url], client=self.network.client, max_attempts=2)
        try:
            chain_id = int(await rpc.call("eth_chainId", []), 16)
        except (EvmRpcError, TypeError, ValueError):
            raise NotANode(f"{host} did not answer as the node of an EVM chain does.") from None
        known = self.registry.get(chain_id)
        if known:
            chain = replace(known, rpc_urls=tuple(dict.fromkeys([url, *known.rpc_urls])))
        else:
            chain = Chain(chain_id, f"chain-{chain_id}", f"Chain {chain_id}", "", (url,))
        self._remember([chain])
        return chain

    def _remember(self, chains: list[Chain]) -> None:
        for chain in chains:
            self.registry.add(chain)
        if self._chains_file is not None:
            mine = Registry.read(self._chains_file) if self._chains_file.exists() else Registry([])
            for chain in chains:
                mine.add(chain)
            mine.save(self._chains_file)

    async def refresh_chains(self, *, report: Callable[[str], None] = _quiet) -> list[Chain]:
        """Try every public node of every chain again. Takes about ten minutes."""
        chains = await discover_chains(self.network.client, known=self.registry, report=report)
        self._remember(chains)
        return chains

    # -- looking for runners ----------------------------------------------------------

    async def hot(self, *, majors: bool = False, report: Callable[[str], None] = _quiet) -> Ranking:
        chains = [chain for chain in self.registry if majors or chain.chain_id not in MAJOR_CHAINS]
        return await rank_chains(self.network, chains, report=report)

    async def scan(self, chain: Chain, *, report: Callable[[str], None] = _quiet) -> Scan:
        async with self.network.visit(chain) as rpc:
            scan = await scan_chain(
                rpc,
                BlockClock(rpc),
                self.settings,
                native_symbol=chain.native_symbol,
                past_hits=await self.store.past_hits(),
                report=report,
            )
        await self.store.save_scan(chain, scan)
        return scan

    async def validate(
        self, chain: Chain, *, hours: float = 36, count: int = 20, report: Callable[[str], None] = _quiet
    ) -> Validation:
        """Nothing is saved: what is scanned here is already old."""
        async with self.network.visit(chain) as rpc:
            return await validate(
                rpc, BlockClock(rpc), self.settings, hours=hours, count=count, native_symbol=chain.native_symbol, report=report
            )

    # -- wallets and tokens ---------------------------------------------------------------

    async def whereabouts(self, wallet: str) -> Footprint:
        return await find_footprint(self.network, self.registry, [clean_address(wallet)])

    async def check(self, chain: Chain, token: str) -> Safety:
        address = clean_address(token)
        async with self.network.visit(chain) as rpc:
            if len((await rpc.get_codes([address])).get(address, "")) == 2:
                raise ValueError(f"There is no token at this address on {chain.name}: is it on another chain?")
            market = ChainWatcher(chain, rpc, Desk())
            await market.refresh_prices()
            info = (await describe_tokens(rpc, [address]))[address]
            return await check_token(rpc, market.clock, market.book, market.money, info)

    def watch(
        self,
        deliver: Callable[[Alert], Awaitable[None]],
        settings: WatchSettings | None = None,
        *,
        report: Callable[[str], None] = _quiet,
    ) -> Watch:
        return Watch(self.network, self.registry, self.store, deliver, settings, report=report)
