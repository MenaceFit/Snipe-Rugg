"""Rate limits need a real clock, so these few tests really wait (about a second each)."""
from __future__ import annotations

from snipe_rugg.evm.rpc import EvmRpc
from tests.evm_node import FakeNode, addr


async def test_a_node_counting_every_call_of_a_batch_is_paced_by_the_call() -> None:
    node = FakeNode(calls_per_second=1000)
    addresses = [addr(i + 1) for i in range(1200)]
    node.births.update(dict.fromkeys(addresses, 1))
    rpc = EvmRpc(["https://node.test"], client=node.client(), initial_rate=600, max_rate=600)
    codes = await rpc.get_codes(addresses)
    assert len(codes) == 1200
    # Only the first round, sent before anything is known, gets refused (18 times without learning).
    assert rpc.stats.throttled <= 6
