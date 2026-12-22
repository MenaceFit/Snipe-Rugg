from __future__ import annotations

import itertools

import pytest

from snipe_rugg.evm.abi import SEL_SYMBOL, TOPIC_TRANSFER
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.rpc import (
    ErrorKind,
    EvmRpc,
    EvmRpcError,
    NoUsableEndpoint,
    _NodeError,
    classify_error,
    stated_limit,
)
from tests.evm_node import FakeNode, addr, tx_hash


def _rpc(*nodes: FakeNode, chain_id: int = 4663) -> EvmRpc:
    """One EvmRpc over several fake nodes, one URL each; no rate limiting in tests."""
    import httpx

    by_host = {f"node{i}.test": node for i, node in enumerate(nodes)}
    transport = httpx.MockTransport(lambda request: by_host[request.url.host].handle(request))
    return EvmRpc(
        [f"https://{host}" for host in by_host],
        chain_id=chain_id,
        client=httpx.AsyncClient(transport=transport),
        initial_rate=100_000,
        max_rate=100_000,
    )


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("snipe_rugg.evm.rpc.asyncio.sleep", instant)


# Messages copied from live public endpoints, December 2026.
@pytest.mark.parametrize(
    ("code", "message", "kind"),
    [
        (-32602, "query spans 49969 blocks (143978197 to 144028165), but only 30000 are allowed for this request", ErrorKind.LOG_RANGE),
        (-32602, "block range too large", ErrorKind.LOG_RANGE),
        (-32614, "eth_getLogs is limited to a 10,000 range", ErrorKind.LOG_RANGE),
        (-32602, "block range greater than 1000 max", ErrorKind.LOG_RANGE),
        (-32602, "query exceeds max block range 1000", ErrorKind.LOG_RANGE),
        (35, "ranges over 100 blocks are not supported on free plan", ErrorKind.LOG_RANGE),
        (-32005, "logs matched by query exceeds limit of 10000", ErrorKind.LOG_RESULTS),
        (-32005, "query returned more than 10000 results", ErrorKind.LOG_RESULTS),
        (-32000, "too many topics in filter (400), the limit is 100", ErrorKind.FILTER_SIZE),
        (-32000, "filter.topics can contain up to  32 topics per dimension; 400 were provided.", ErrorKind.FILTER_SIZE),
        (-32000, "query condition expanded too large", ErrorKind.FILTER_SIZE),
        (-32602, "[Request ID: 3d66f11b] Invalid parameter 'topics' for method", ErrorKind.FILTER_SIZE),
        (-32701, "Please specify an address in your request or, to remove restrictions, order a dedicated full node", ErrorKind.NEEDS_ADDRESS),
        (-32000, "Archive requests require a personal token. Get one at: https://www.allnodes.com/publicnode", ErrorKind.NO_HISTORY),
        (-32601, "public endpoint only serves recent blocks (last 1024). Register for more", ErrorKind.NO_HISTORY),
        (-32000, "couldn't fetch balance. Node state is pruned", ErrorKind.NO_HISTORY),
        (-32000, "missing trie Node 8ba38c9bc73845ab73e411b36f322026", ErrorKind.NO_HISTORY),
        (27, "Unknown state. First available state is 45769005", ErrorKind.NO_HISTORY),
        (-32002, "No state available for block 41192836 (0x322c32d0f60c0af3)", ErrorKind.NO_HISTORY),
        (-32603, "insufficient changesets to revert to block #145052432. Available changeset range:", ErrorKind.NO_HISTORY),
        (429, "Too Many Requests", ErrorKind.RATE_LIMIT),
        (-32011, "request limit reached", ErrorKind.RATE_LIMIT),
        (-32007, "25/second request limit reached", ErrorKind.RATE_LIMIT),
        (-32005, "rate limited", ErrorKind.RATE_LIMIT),
        (-32005, "limit exceeded", ErrorKind.RATE_LIMIT),
        (-32014, "too many RPC calls in batch request", ErrorKind.BATCH_SIZE),
        (3, "execution reverted", ErrorKind.OTHER),
    ],
)
def test_real_provider_errors_are_understood(code: int, message: str, kind: ErrorKind) -> None:
    assert classify_error(code, message) is kind


@pytest.mark.parametrize(
    ("message", "requested", "limit"),
    [
        ("query spans 49969 blocks (143978197 to 144028165), but only 30000 are allowed", 50_001, 30_000),
        ("eth_getLogs is limited to a 10,000 range", 50_001, 10_000),
        ("up to a 2K block range", 10_000, 2_000),
        ("block range too large", 10_000, None),
    ],
)
def test_stated_limit_is_read_from_the_message(message: str, requested: int, limit: int | None) -> None:
    assert stated_limit(message, requested) == limit


async def test_logs_are_complete_and_ordered_whatever_the_node_limit() -> None:
    node = FakeNode(max_span=100, span_message="block range too large", max_results=5)
    for block in range(10, 3000, 37):
        node.add_transfer(token=addr(1), sender=addr(2), recipient=addr(3), amount=block, block=block, tx=tx_hash(block))
    logs = await _rpc(node).get_logs(from_block=1, to_block=3000, topics=[TOPIC_TRANSFER])
    assert [int(log["blockNumber"], 16) for log in logs] == list(range(10, 3000, 37))


async def test_dense_blocks_are_split_when_there_are_too_many_results() -> None:
    node = FakeNode(max_results=3)
    for i in range(12):
        node.add_transfer(token=addr(1), sender=addr(2), recipient=addr(3), amount=i, block=100 + i, tx=tx_hash(i))
    logs = await _rpc(node).get_logs(from_block=1, to_block=5000)
    assert len(logs) == 12


async def test_a_stated_range_limit_is_learned_once() -> None:
    node = FakeNode(max_span=1000, span_message="block range greater than {limit} max")
    rpc = _rpc(node)
    await rpc.get_logs(from_block=1, to_block=20_000)
    assert rpc.endpoints[0].max_span == 1000
    refused = node.count("eth_getLogs") - 20
    assert refused == 1


async def test_no_block_is_skipped_when_the_limit_drops_midway() -> None:
    """The range limit can be learned while an already-split range is being
    fetched; every block must still be asked for exactly once."""
    node = FakeNode(max_span=100, span_message="block range too large")
    rpc = _rpc(node)
    rpc.endpoints[0].max_span, rpc.endpoints[0].span_settled = 1000, True
    await rpc.get_logs(from_block=1, to_block=3000)
    served = sorted(
        (int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16))
        for method, params in node.requests
        if method == "eth_getLogs" and int(params[0]["toBlock"], 16) - int(params[0]["fromBlock"], 16) < 100
    )
    assert served[0][0] == 1 and served[-1][1] == 3000
    assert all(previous[1] + 1 == following[0] for previous, following in itertools.pairwise(served))


async def test_an_unknown_refusal_wording_still_ends_up_narrowing_the_range() -> None:
    node = FakeNode(max_span=1000, span_message="nope, computer says no")
    node.add_transfer(token=addr(1), sender=addr(2), recipient=addr(3), amount=1, block=1500, tx=tx_hash(1))
    assert len(await _rpc(node).get_logs(from_block=1, to_block=8000)) == 1


async def test_a_wide_node_is_used_at_its_full_width() -> None:
    message = "query spans {span} blocks ({lo} to {hi}), but only {limit} are allowed for this request"
    node = FakeNode(head=1_000_000, max_span=30_000, span_message=message)
    await _rpc(node).get_logs(from_block=1, to_block=900_000)
    assert node.count("eth_getLogs") <= 900_000 / 30_000 + 3


async def test_wide_ranges_go_to_the_endpoint_that_needs_fewest_calls() -> None:
    narrow, wide = FakeNode(max_span=100), FakeNode(max_span=50_000)
    rpc = _rpc(narrow, wide)
    for endpoint, span in zip(rpc.endpoints, (100, 50_000), strict=True):
        endpoint.max_span, endpoint.span_settled = span, True
        endpoint.rate = endpoint.max_rate = 10
    await rpc.get_logs(from_block=1, to_block=90_000)
    assert narrow.count("eth_getLogs") == 0
    assert wide.count("eth_getLogs") == 2


async def test_code_is_read_as_it_was_at_an_old_block() -> None:
    node = FakeNode()
    node.births[addr(1)] = 500
    rpc = _rpc(node)
    assert await rpc.codes_at([(addr(1), 499), (addr(1), 500), (addr(2), 500)]) == [False, True, False]


async def test_old_state_is_asked_only_to_nodes_that_kept_it() -> None:
    pruned, archive = FakeNode(state_floor=90_000), FakeNode()
    archive.births[addr(1)] = 500
    rpc = _rpc(pruned, archive)
    questions = [(addr(1), block) for block in range(400, 600)]
    assert await rpc.codes_at(questions) == [block >= 500 for block in range(400, 600)]
    asked_before = pruned.count("eth_getCode")
    await rpc.codes_at(questions)
    assert pruned.count("eth_getCode") == asked_before
    assert await rpc.block_number() == 100_000  # still fine for everything else


async def test_missing_state_everywhere_is_reported_at_once() -> None:
    node = FakeNode(state_floor=90_000)
    with pytest.raises(NoUsableEndpoint, match="no old state"):
        await _rpc(node).codes_at([(addr(i), 10) for i in range(30)])
    assert node.count("eth_getCode") <= 30


async def test_endpoint_on_another_chain_is_never_used() -> None:
    wrong, right = FakeNode(chain_id=1, head=7), FakeNode(chain_id=4663, head=42)
    rpc = _rpc(wrong, right)
    assert await rpc.block_number() == 42
    assert "serves chain 1" in (rpc.endpoints[0].disabled_reason or "")
    with pytest.raises(NoUsableEndpoint, match="serves chain 1, expected 4663"):
        await _rpc(FakeNode(chain_id=1)).block_number()


async def test_node_without_history_is_skipped_for_old_blocks_only() -> None:
    pruned, archive = FakeNode(history_floor=90_000), FakeNode()
    for node in (pruned, archive):
        node.add_transfer(token=addr(1), sender=addr(2), recipient=addr(3), amount=1, block=500, tx=tx_hash(1))
    rpc = _rpc(pruned, archive)
    assert len(await rpc.get_logs(from_block=1, to_block=1000)) == 1
    assert rpc.endpoints[0].disabled_reason is None


async def test_node_refusing_open_log_queries_falls_back_to_another() -> None:
    picky, open_node = FakeNode(needs_address=True), FakeNode()
    open_node.add_transfer(token=addr(1), sender=addr(2), recipient=addr(3), amount=1, block=5, tx=tx_hash(1))
    assert len(await _rpc(picky, open_node).get_logs(from_block=1, to_block=10)) == 1
    with pytest.raises(NoUsableEndpoint, match="without an address"):
        await _rpc(FakeNode(needs_address=True)).get_logs(from_block=1, to_block=10)


async def test_rate_limits_slow_the_endpoint_down_and_recover() -> None:
    node = FakeNode(head=42)
    rpc = _rpc(node)
    await rpc.block_number()
    before = rpc.endpoints[0].rate
    node.throttle_next = 2
    assert await rpc.block_number() == 42
    assert rpc.stats.throttled == 2
    assert rpc.endpoints[0].rate < before


async def test_batches_shrink_to_what_the_node_accepts() -> None:
    node = FakeNode(max_batch=10)
    hashes = [tx_hash(i) for i in range(35)]
    for h in hashes:
        node.seal_receipt(h, sender=addr(9))
    rpc = _rpc(node)
    receipts = await rpc.get_receipts(hashes)
    assert set(receipts) == set(hashes)
    assert rpc.endpoints[0].batch_size <= 10


async def test_batches_grow_back_to_the_largest_accepted_size() -> None:
    node = FakeNode(max_batch=10)
    hashes = [tx_hash(i) for i in range(400)]
    for h in hashes:
        node.seal_receipt(h, sender=addr(9))
    rpc = _rpc(node)
    await rpc.get_receipts(hashes)
    assert 8 <= rpc.endpoints[0].batch_size <= 10


async def test_a_revert_is_an_answer_not_a_node_failure() -> None:
    node = FakeNode()
    rpc = _rpc(node)
    with pytest.raises(EvmRpcError, match="reverted"):
        await rpc.eth_call(addr(1), SEL_SYMBOL)
    assert node.count("eth_call") == 1
    assert await rpc.multicall([(addr(1), SEL_SYMBOL)]) == [None]


@pytest.mark.parametrize("block_time", [0.11, 1.0, 12.0])
async def test_block_clock_finds_a_moment_on_fast_and_slow_chains(block_time: float) -> None:
    node = FakeNode(head=5_000_000, block_time=block_time)
    clock = BlockClock(_rpc(node))
    target = node.time_of(3_210_987)
    block = await clock.block_at(target)
    assert abs(node.time_of(block) - target) <= 2 + block_time
    assert node.time_of(block) <= target


async def test_block_clock_clamps_to_the_chain() -> None:
    node = FakeNode(head=1000)
    clock = BlockClock(_rpc(node))
    assert await clock.block_at(node.time_of(10_000)) == 1000
    assert await clock.block_at(0) == 1


# -- a program that runs for days ----------------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(EvmRpc, "_now", staticmethod(lambda: now[0]))
    return now


async def test_a_node_that_was_down_is_tried_again_later(clock: list[float]) -> None:
    node = FakeNode()
    node.down = True
    rpc = _rpc(node)
    with pytest.raises(NoUsableEndpoint):
        await rpc.block_number()
    node.down = False
    with pytest.raises(NoUsableEndpoint):  # not at every call: a dead node costs seconds each time
        await rpc.block_number()
    clock[0] += 3600
    assert await rpc.block_number() == node.head
    assert "ok" in rpc.describe_endpoints()


async def test_a_node_that_refused_access_is_tried_again_later(clock: list[float]) -> None:
    """Public gateways answer 403 to a burst of traffic, then forget about it."""
    node, other = FakeNode(), FakeNode()
    node.forbidden = True
    rpc = _rpc(node, other)
    for _ in range(3):
        assert await rpc.block_number() == other.head
    assert rpc.endpoints[0].disabled_reason == "HTTP 403"
    node.forbidden, other.down = False, True
    clock[0] += 3600
    assert await rpc.block_number() == node.head


async def test_a_node_of_another_chain_is_never_given_a_second_chance(clock: list[float]) -> None:
    node = FakeNode(chain_id=1)
    rpc = _rpc(node, chain_id=4663)
    with pytest.raises(NoUsableEndpoint):
        await rpc.block_number()
    node.chain_id = 4663
    clock[0] += 30 * 86_400
    with pytest.raises(NoUsableEndpoint):
        await rpc.block_number()


async def test_ever_changing_error_messages_do_not_pile_up(clock: list[float]) -> None:
    node = FakeNode()
    rpc = _rpc(node)
    await rpc.block_number()
    for number in range(300):
        rpc._note_failure(rpc.endpoints[0], EvmRpcError(f"request {number} failed"))
        rpc._note_failure(rpc.endpoints[0], _NodeError(ErrorKind.OTHER, f"request {number} failed"))
    assert len(rpc.stats.errors) <= 50
    assert sum(rpc.stats.errors.values()) == 600
