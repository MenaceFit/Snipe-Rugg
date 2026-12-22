"""One HTTP client, and one RPC client per chain, for the whole program.

Sharing them means a scan and the live watch of the same chain respect its
nodes' limits together, and what was learned about a node is learned once.
"""
from __future__ import annotations

from types import TracebackType
from typing import Self

import httpx

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.rpc import EvmRpc

_MAX_CONNECTIONS = 100


class Network:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        timeout: float = 20.0,
        initial_rate: float = 6.0,
        max_rate: float = 20.0,
    ) -> None:
        limits = httpx.Limits(max_connections=_MAX_CONNECTIONS, max_keepalive_connections=_MAX_CONNECTIONS // 2)
        self.client = client or httpx.AsyncClient(timeout=timeout, limits=limits)
        self._initial_rate = initial_rate
        self._max_rate = max_rate
        self._open: dict[int, EvmRpc] = {}

    def rpc(self, chain: Chain) -> EvmRpc:
        if chain.chain_id not in self._open:
            self._open[chain.chain_id] = EvmRpc(
                chain.rpc_urls,
                chain_id=chain.chain_id,
                client=self.client,
                initial_rate=self._initial_rate,
                max_rate=self._max_rate,
            )
        return self._open[chain.chain_id]

    async def aclose(self) -> None:
        await self.client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        await self.aclose()
