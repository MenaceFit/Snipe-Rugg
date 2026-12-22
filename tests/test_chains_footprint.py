"""One address, every chain: where has a wallet been, and where did it just arrive?"""
from __future__ import annotations

import asyncio

import httpx

from snipe_rugg.chains.footprint import find_footprint
from tests.evm_node import FakeNode, addr
from tests.evm_web import FakeWeb

ALICE, BOB = addr(0xA11CE), addr(0xB0B)


async def test_a_wallet_is_found_on_every_chain_it_used() -> None:
    web = FakeWeb()
    ink, abstract, sonic = (FakeNode(chain_id=n) for n in (1, 2, 3))
    chains = [web.add_chain("ink", ink), web.add_chain("abstract", abstract), web.add_chain("sonic", sonic, symbol="S")]
    ink.nonces[ALICE], ink.balances[ALICE] = 12, 3 * 10**18
    sonic.nonces[ALICE] = 400
    footprint = await find_footprint(web.network(), chains, [ALICE, BOB])
    assert [(p.chain.key, p.transactions, p.balance) for p in footprint.of(ALICE)] == [("sonic", 400, 0.0), ("ink", 12, 3.0)]
    assert footprint.of(BOB) == []
    assert footprint.unreachable == []


async def test_a_wallet_funded_but_not_used_yet_shows_up_too() -> None:
    """Coins just bridged to a chain are the earliest sign that someone goes there."""
    web = FakeWeb()
    node = FakeNode(chain_id=1)
    chain = web.add_chain("ink", node)
    node.balances[ALICE] = 10**18
    [presence] = (await find_footprint(web.network(), [chain], [ALICE])).of(ALICE)
    assert (presence.transactions, presence.balance) == (0, 1.0)


async def test_dust_is_not_a_presence() -> None:
    web = FakeWeb()
    node = FakeNode(chain_id=1)
    chain = web.add_chain("ink", node)
    node.balances[ALICE] = 10**12
    assert (await find_footprint(web.network(), [chain], [ALICE])).of(ALICE) == []


async def test_a_dead_chain_neither_blocks_nor_counts_as_absence() -> None:
    web = FakeWeb()
    good, dead = web.add_chain("good", FakeNode(chain_id=1)), web.add_chain("dead", FakeNode(chain_id=2))
    del web.nodes["https://dead.test"]
    web.nodes["https://good.test"].nonces[ALICE] = 5
    footprint = await asyncio.wait_for(find_footprint(web.network(), [good, dead], [ALICE], seconds_per_chain=0.3), 5)
    assert [p.chain.key for p in footprint.of(ALICE)] == ["good"]
    assert [chain.key for chain in footprint.unreachable] == ["dead"]


async def test_a_node_of_another_chain_is_not_believed() -> None:
    web = FakeWeb()
    impostor = FakeNode(chain_id=1)
    chain = web.add_chain("ink", impostor)
    impostor.chain_id = 99
    impostor.nonces[ALICE] = 7
    footprint = await asyncio.wait_for(find_footprint(web.network(), [chain], [ALICE], seconds_per_chain=0.3), 5)
    assert footprint.of(ALICE) == []
    assert [c.key for c in footprint.unreachable] == ["ink"]


async def test_many_wallets_cost_few_requests() -> None:
    web = FakeWeb()
    node = FakeNode(chain_id=1)
    chain = web.add_chain("ink", node)
    sent = []

    async def count(request: httpx.Request) -> None:
        sent.append(request)

    network = web.network()
    network.client.event_hooks["request"].append(count)
    await find_footprint(network, [chain], [addr(i + 1) for i in range(100)])
    assert len(sent) <= 14
