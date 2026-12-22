"""Which tokens are people looking at on DexScreener, and really trading?"""
from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from snipe_rugg.discovery.dexscreener import DexScreenerClient
from snipe_rugg.discovery.trending import find_trending, prices_in_sol

WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


class Screener:
    """DexScreener's lists of promoted tokens, and the pairs it knows."""

    def __init__(self) -> None:
        self.lists: dict[str, list[dict[str, object]]] = {}
        self.pairs: dict[str, list[dict[str, object]]] = {}
        self.asked: list[int] = []
        self.down: set[str] = set()

    def client(self) -> DexScreenerClient:
        transport = httpx.MockTransport(self._handle)
        return DexScreenerClient(client=httpx.AsyncClient(base_url="https://screener.test", transport=transport))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in self.down:
            return httpx.Response(500)
        if path.startswith("/tokens/v1/"):
            chain, addresses = path.removeprefix("/tokens/v1/").split("/")
            self.asked.append(len(addresses.split(",")))
            return httpx.Response(200, json=[p for a in addresses.split(",") for p in self.pairs.get(a, []) if p["chainId"] == chain])
        return httpx.Response(200, json=self.lists.get(path, []))

    def promote(self, address: str, *, chain: str = "solana", where: str = "/token-boosts/top/v1") -> None:
        self.lists.setdefault(where, []).append({"chainId": chain, "tokenAddress": address})

    def trade(self, address: str, *, chain: str = "solana", hour: float = 5000, liquidity: float = 20_000) -> None:
        self.pairs.setdefault(address, []).append({
            "chainId": chain, "baseToken": {"address": address, "symbol": address.upper()},
            "quoteToken": {"address": WSOL, "symbol": "SOL"}, "liquidity": {"usd": liquidity},
            "volume": {"h1": hour, "h24": hour * 10},
        })


async def _symbols(screener: Screener, **options: object) -> list[str | None]:
    return [pair.base_token.symbol for pair in await find_trending(screener.client(), **options)]  # type: ignore[arg-type]


async def test_what_is_looked_at_is_ranked_by_what_is_really_traded() -> None:
    screener = Screener()
    for name, hour, where in (
        ("calm", 100, "/token-boosts/top/v1"), ("busy", 90_000, "/token-profiles/latest/v1"), ("some", 5000, "/community-takeovers/latest/v1")
    ):
        screener.promote(name, where=where)
        screener.trade(name, hour=hour)
    assert await _symbols(screener) == ["BUSY", "SOME", "CALM"]


async def test_a_token_in_several_lists_and_pools_comes_once_with_its_busiest_pool() -> None:
    screener = Screener()
    for where in ("/token-boosts/top/v1", "/token-boosts/latest/v1"):
        screener.promote("twice", where=where)
    screener.trade("twice", hour=100)
    screener.trade("twice", hour=9000)
    [pair] = await find_trending(screener.client())
    assert pair.volume.h1 == 9000


async def test_tokens_nobody_could_sell_are_left_out() -> None:
    screener = Screener()
    screener.promote("dust")
    screener.trade("dust", hour=90_000, liquidity=300)  # paid promotion, and wash trading in an empty pool
    screener.promote("untraded")
    assert await _symbols(screener) == []


async def test_other_chains_are_other_questions() -> None:
    screener = Screener()
    for name, chain in (("sun", "solana"), ("feather", "robinhood")):
        screener.promote(name, chain=chain)
        screener.trade(name, chain=chain)
    assert await _symbols(screener) == ["SUN"]
    assert await _symbols(screener, chain="robinhood") == ["FEATHER"]


async def test_many_tokens_are_asked_thirty_at_a_time() -> None:
    screener = Screener()
    for i in range(70):
        screener.promote(f"t{i}")
        screener.trade(f"t{i}", hour=i + 1)
    assert await _symbols(screener, limit=2) == ["T69", "T68"]
    assert sorted(screener.asked) == [10, 30, 30]


async def test_one_list_being_down_does_not_hide_the_others() -> None:
    screener = Screener()
    screener.promote("fine", where="/token-profiles/latest/v1")
    screener.trade("fine")
    screener.down = {"/token-boosts/top/v1"}
    assert await _symbols(screener) == ["FINE"]


async def test_every_list_being_down_is_an_error_not_an_empty_answer() -> None:
    screener = Screener()
    screener.down = {
        "/token-boosts/top/v1", "/token-boosts/latest/v1", "/token-profiles/latest/v1", "/token-profiles/recent-updates/v1",
        "/community-takeovers/latest/v1",
    }
    with pytest.raises(httpx.HTTPError):
        await _symbols(screener)


async def test_what_a_quote_token_is_worth_in_sol() -> None:
    """A trade paid in USDC still has a cost in SOL."""
    screener = Screener()
    pair = {
        "chainId": "solana", "baseToken": {"address": WSOL, "symbol": "SOL"}, "quoteToken": {"address": USDC, "symbol": "USDC"},
        "priceUsd": "200", "priceNative": "200.1", "liquidity": {"usd": 9e6}, "volume": {"h1": 1e6},
    }
    screener.pairs = {WSOL: [pair], USDC: [pair]}
    prices = await prices_in_sol(screener.client(), {USDC, "unknown"})
    assert prices.keys() == {USDC}
    assert prices[USDC] == pytest.approx(Decimal("0.005"), rel=Decimal("0.01"))
