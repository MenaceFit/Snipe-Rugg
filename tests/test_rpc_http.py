from __future__ import annotations

import asyncio
import time

import httpx
import orjson
import pytest

from snipe_rugg.providers.errors import RpcError
from snipe_rugg.providers.rpc_http import SolanaRpcHttpClient, fetch_transaction


def _client_with_transport(handler) -> SolanaRpcHttpClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    return SolanaRpcHttpClient("https://example.invalid", client=http_client, initial_backoff=0.01, max_backoff=0.02)


async def test_successful_call_returns_result():
    def handler(request: httpx.Request) -> httpx.Response:
        body = orjson.loads(request.content)
        assert body["method"] == "getSlot"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": 12345})

    client = _client_with_transport(handler)
    assert await client.get_slot() == 12345


async def test_rpc_error_raises_rpc_error():
    def handler(request: httpx.Request) -> httpx.Response:
        body = orjson.loads(request.content)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32602, "message": "invalid params"}}
        )

    client = _client_with_transport(handler)
    with pytest.raises(RpcError):
        await client.get_slot()


async def test_retries_on_429_then_succeeds():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        body = orjson.loads(request.content)
        if calls["count"] < 3:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": 999})

    client = _client_with_transport(handler)
    assert await client.get_slot() == 999
    assert calls["count"] == 3


async def test_get_signatures_for_address_passes_until_and_limit():
    seen_params = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = orjson.loads(request.content)
        seen_params.update(body["params"][1])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": []})

    client = _client_with_transport(handler)
    await client.get_signatures_for_address("Addr111", until="sig-abc", limit=50)
    assert seen_params == {"limit": 50, "until": "sig-abc", "commitment": "confirmed"}


def _recording_client(results, **kwargs) -> tuple[SolanaRpcHttpClient, list]:
    requests: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = orjson.loads(request.content)
        requests.append(body)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": next(results)})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SolanaRpcHttpClient("https://example.invalid", client=http_client, **kwargs), requests


async def test_transactions_of_every_version_are_requested_at_the_streaming_commitment():
    """Nodes answer -32015 for a version-1 transaction unless version 1 is
    declared; live events arrive once "confirmed", before the documented
    default ("finalized") would return them."""
    client, requests = _recording_client(iter([None, []]))
    await client.get_transaction("sig")
    await client.get_signatures_for_address("Addr")
    options = requests[0]["params"][1]
    assert options["maxSupportedTransactionVersion"] == 1
    assert options["commitment"] == requests[1]["params"][1]["commitment"] == "confirmed"


async def test_requests_are_spread_out_to_respect_the_endpoint_limit():
    client, _ = _recording_client(iter(range(100)), max_rps=50, burst=5)
    started = time.monotonic()
    await asyncio.gather(*(client.get_slot() for _ in range(15)))
    assert time.monotonic() - started >= 0.18  # 10 requests beyond the burst, at 50 per second


async def test_a_transaction_the_node_has_not_indexed_yet_is_asked_for_again():
    client, requests = _recording_client(iter([None, None, {"slot": 1}]))
    assert await fetch_transaction(client, "sig", delay=0.001) == {"slot": 1}
    assert len(requests) == 3


async def test_a_transaction_that_never_appears_is_given_up_on():
    client, requests = _recording_client(iter([None] * 50))
    assert await fetch_transaction(client, "sig", attempts=4, delay=0.001) is None
    assert len(requests) == 4
