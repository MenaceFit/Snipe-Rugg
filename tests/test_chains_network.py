"""Real sockets here: what is tested is how connections are opened, shared and closed."""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import orjson
import pytest

from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.network import Network


@dataclass
class Site:
    """Three nodes: /quick, /slow that says which chain it serves and nothing more, /mute."""

    url: str = ""
    connected: int = 0
    asked: Counter[str] = field(default_factory=Counter)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connected += 1
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                path = head.split(b" ")[1].decode()
                length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length"))
                question = orjson.loads(await reader.readexactly(length))
                self.asked[question["method"]] += 1
                if path == "/mute" or (path == "/slow" and question["method"] != "eth_chainId"):
                    await asyncio.sleep(3600)
                answer = orjson.dumps({"jsonrpc": "2.0", "id": question["id"], "result": "0x6" if path == "/slow" else "0x7"})
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(answer) + answer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.connected -= 1
            writer.close()

    def chain(self, chain_id: int, *paths: str) -> Chain:
        return Chain(chain_id, f"chain{chain_id}", f"Chain {chain_id}", "ETH", tuple(self.url + path for path in paths))


@pytest.fixture
async def site() -> AsyncIterator[Site]:
    site = Site()
    server = await asyncio.start_server(site.handle, "127.0.0.1", 0)
    site.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    yield site
    server.close()


def _network() -> Network:
    return Network(initial_rate=100_000, max_rate=100_000)


async def test_a_chain_that_hangs_does_not_hold_the_others_up(site: Site) -> None:
    async with _network() as network:
        slow = network.rpc(site.chain(6, "/slow"))
        hanging = [asyncio.create_task(slow.block_number()) for _ in range(150)]
        await asyncio.sleep(0.5)
        try:
            assert await asyncio.wait_for(network.rpc(site.chain(7, "/quick")).block_number(), 3) == 7
        finally:
            for task in hanging:
                task.cancel()
            await asyncio.gather(*hanging, return_exceptions=True)


async def test_a_node_that_hangs_does_not_hold_its_chain_up(site: Site) -> None:
    async with _network() as network:
        assert await asyncio.wait_for(network.rpc(site.chain(7, "/mute", "/quick")).block_number(), 3) == 7


async def test_connections_are_closed_when_the_last_visitor_leaves(site: Site) -> None:
    chain = site.chain(7, "/quick")
    async with _network() as network:
        async with network.visit(chain) as rpc:
            async with network.visit(chain) as same:
                assert same is rpc
                await asyncio.gather(*(same.block_number() for _ in range(5)))
            await asyncio.sleep(0.05)
            assert site.connected > 0
        await asyncio.sleep(0.05)
        assert site.connected == 0
        async with network.visit(chain) as rpc:
            assert await rpc.block_number() == 7
        assert site.asked["eth_chainId"] == 1  # what was learned about its nodes is kept
