from __future__ import annotations

import httpx
import pytest

from snipe_rugg.discovery.dexscreener import DexPair, DexScreenerClient

_REALISTIC_PAIR = {
    "chainId": "solana",
    "dexId": "raydium",
    "pairAddress": "PairAddr111111111111111111111111111111111",
    "url": "https://dexscreener.com/solana/PairAddr111111111111111111111111111111111",
    "baseToken": {"address": "MintXYZ111111111111111111111111111111111", "name": "Example", "symbol": "EX"},
    "quoteToken": {"address": "So11111111111111111111111111111111111111112", "name": "Wrapped SOL", "symbol": "SOL"},
    "priceNative": "0.0000123",
    "priceUsd": "0.0021",
    "liquidity": {"usd": 54321.0, "base": 1000000.0, "quote": 100.0},
    "fdv": 210000.0,
    "marketCap": 200000.0,
    "pairCreatedAt": 1755000000000,
    "volume": {"m5": 100.0, "h1": 5000.0, "h6": 20000.0, "h24": 80000.0},
    "priceChange": {"m5": 1.2, "h1": 5.0, "h6": -3.0, "h24": 42.0},
    "txns": {"m5": {"buys": 3, "sells": 1}, "h1": {"buys": 20, "sells": 8}, "h6": {"buys": 90, "sells": 40}, "h24": {"buys": 400, "sells": 150}},
}


def _client_with_transport(handler) -> DexScreenerClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(base_url="https://example.invalid", transport=transport)
    return DexScreenerClient(client=http_client)


async def test_pairs_parse_the_realistic_schema():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/tokens/v1/solana/MintA,MintB"
        return httpx.Response(200, json=[_REALISTIC_PAIR])

    client = _client_with_transport(handler)
    pairs = await client.pairs_of("solana", ["MintA", "MintB"])

    assert len(pairs) == 1
    pair = pairs[0]
    assert isinstance(pair, DexPair)
    assert pair.chain_id == "solana"
    assert pair.base_token.symbol == "EX"
    assert pair.liquidity.usd == 54321.0
    assert pair.volume.h24 == 80000.0
    assert pair.txns.h24 is not None and pair.txns.h24.buys == 400


async def test_unknown_fields_and_missing_fields_do_not_crash_parsing():
    minimal_pair = {"chainId": "solana", "someBrandNewField": {"nested": True}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[minimal_pair])

    client = _client_with_transport(handler)
    pairs = await client.pairs_of("solana", ["x"])

    assert len(pairs) == 1
    assert pairs[0].chain_id == "solana"
    assert pairs[0].volume.h24 is None
    assert pairs[0].liquidity.usd is None


async def test_a_busy_api_is_asked_again(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("snipe_rugg.discovery.dexscreener._PAUSES", (0.0, 0.0))
    answers = [httpx.Response(429), httpx.Response(200, json=[_REALISTIC_PAIR])]
    client = _client_with_transport(lambda request: answers.pop(0))
    assert len(await client.pairs_of("solana", ["MintA"])) == 1


async def test_no_address_needs_no_request():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("should not make an HTTP call for an empty address list")

    client = _client_with_transport(handler)
    assert await client.pairs_of("solana", []) == []
