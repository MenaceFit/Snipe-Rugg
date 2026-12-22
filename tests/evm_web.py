"""Several fake nodes, each behind its own URL, sharing one HTTP client."""
from __future__ import annotations

import httpx

from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.network import Network
from tests.evm_node import FakeNode


class FakeWeb:
    def __init__(self, nodes: dict[str, FakeNode] | None = None) -> None:
        self.nodes = nodes or {}

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def network(self) -> Network:
        return Network(self.client(), initial_rate=100_000, max_rate=100_000)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        node = self.nodes.get(str(request.url).split("?")[0].rstrip("/"))
        return node.handle(request) if node else httpx.Response(502)

    def add_chain(self, key: str, node: FakeNode, *, symbol: str = "ETH", name: str | None = None) -> Chain:
        url = f"https://{key}.test"
        self.nodes[url] = node
        return Chain(node.chain_id, key, name or key.title(), symbol, (url,))
