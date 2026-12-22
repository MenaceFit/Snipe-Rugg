"""Rate limits need a real clock, so these few tests really wait (about a second each)."""
from __future__ import annotations

from snipe_rugg.evm.rpc import EvmRpc
from tests.evm_node import FakeNode, addr


async def test_a_node_counting_every_call_of_a_batch_is_paced_by_the_call() -> None:
    node = FakeNode(calls_per_second=500)
    addresses = [addr(i + 1) for i in range(300)]
    node.births.update(dict.fromkeys(addresses, 1))
    rpc = EvmRpc(["https://node.test"], client=node.client(), initial_rate=300, max_rate=300)
    codes = await rpc.get_codes(addresses)
    assert len(codes) == 300
    assert rpc.stats.throttled <= 3
