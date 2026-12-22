"""One RPC client per chain for the whole program, and one HTTP client for the rest.

Sharing them means a scan and the live watch of the same chain respect its
nodes' limits together, and what was learned about a node is learned once. Each
chain has its own connections, so that one whose nodes hang can't use up those
of the others.
"""
from __future__ import annotations

import ssl
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import cached_property
from types import TracebackType
from typing import Self

import httpx

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.rpc import EvmRpc

_CONNECTIONS = httpx.Limits(max_connections=100, max_keepalive_connections=100, keepalive_expiry=30)
"""Per chain. Above max_keepalive_connections in all, httpcore closes every idle one,
which costs a new handshake per request; and a watch comes back every few seconds."""

_Nodes = tuple[int, tuple[str, ...]]


class Network:
    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        timeout: float = 20.0,
        initial_rate: float = 6.0,
        max_rate: float = 20.0,
    ) -> None:
        self._transport = transport
        self._timeout = timeout
        self._initial_rate = initial_rate
        self._max_rate = max_rate
        self._chains: dict[_Nodes, EvmRpc] = {}
        self._visitors: Counter[_Nodes] = Counter()
        self.client = self._connect(httpx.Limits(max_connections=100, max_keepalive_connections=20))
        """For everything that isn't a chain's node."""

    @cached_property
    def _certificates(self) -> ssl.SSLContext:
        return httpx.create_ssl_context()  # slow to load: once is enough for hundreds of clients

    def _connect(self, limits: httpx.Limits = _CONNECTIONS) -> httpx.AsyncClient:
        if self._transport is not None:
            return httpx.AsyncClient(transport=self._transport)
        return httpx.AsyncClient(timeout=self._timeout, limits=limits, verify=self._certificates)

    def rpc(self, chain: Chain) -> EvmRpc:
        """Its connections stay open until the end: see `visit`."""
        nodes = (chain.chain_id, chain.rpc_urls)
        if nodes not in self._chains:
            self._chains[nodes] = EvmRpc(
                chain.rpc_urls,
                chain_id=chain.chain_id,
                connect=self._connect,
                initial_rate=self._initial_rate,
                max_rate=self._max_rate,
            )
        return self._chains[nodes]

    @asynccontextmanager
    async def visit(self, chain: Chain) -> AsyncIterator[EvmRpc]:
        """The same, with its connections closed once its last visitor has left:
        hundreds of chains are looked at in turn, and systems limit open sockets."""
        nodes = (chain.chain_id, chain.rpc_urls)
        rpc = self.rpc(chain)
        self._visitors[nodes] += 1
        try:
            yield rpc
        finally:
            self._visitors[nodes] -= 1
            if not self._visitors[nodes]:
                await rpc.aclose()

    async def aclose(self) -> None:
        for rpc in self._chains.values():
            await rpc.aclose()
        await self.client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        await self.aclose()
