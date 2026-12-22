from __future__ import annotations

import httpx
import pytest

from snipe_rugg.evm.history import find_births
from snipe_rugg.evm.rpc import EvmRpc, NoUsableEndpoint
from tests.evm_node import FakeNode, addr


def _rpc(node: FakeNode) -> EvmRpc:
    return EvmRpc(["https://node.test"], client=node.client(), initial_rate=100_000, max_rate=100_000)


async def test_births_are_found_exactly_and_together() -> None:
    node = FakeNode(head=3_000_000)
    deployed = {addr(i): 1_000_000 + i * 12_345 for i in range(1, 30)}
    node.births.update(deployed)
    births = await find_births(_rpc(node), dict.fromkeys(deployed, 2_900_000), after=500_000)
    assert births == deployed
    assert node.count("eth_getCode") <= 29 * 28


async def test_a_contract_older_than_the_window_has_no_known_birth() -> None:
    node = FakeNode(head=3_000_000)
    node.births[addr(1)] = 10
    assert await find_births(_rpc(node), {addr(1): 2_000_000}, after=500_000) == {addr(1): None}


async def test_nodes_without_old_state_say_so() -> None:
    node = FakeNode(state_floor=99_000)
    node.births[addr(1)] = 50
    with pytest.raises(NoUsableEndpoint):
        await find_births(_rpc(node), {addr(1): 80_000}, after=10)


async def test_nothing_to_find_costs_nothing() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    assert await find_births(EvmRpc(["https://node.test"], client=client), {}, after=1) == {}


async def test_a_contract_seen_right_after_its_birth_costs_almost_nothing() -> None:
    node = FakeNode(head=5_000_000)
    node.births[addr(7)] = 3_000_000
    rpc = EvmRpc(["https://node.test"], client=node.client(), initial_rate=100_000, max_rate=100_000)
    assert await find_births(rpc, {addr(7): 3_000_000}, after=1_000_000) == {addr(7): 3_000_000}
    assert node.count("eth_getCode") <= 2
    node.requests.clear()
    assert await find_births(rpc, {addr(7): 3_000_040}, after=1_000_000) == {addr(7): 3_000_000}
    assert node.count("eth_getCode") <= 14
