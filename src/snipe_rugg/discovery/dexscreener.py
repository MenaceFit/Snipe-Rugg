"""DexScreener's public API: no key, checked against live answers (December 2026).

https://docs.dexscreener.com/api/reference documents two families, with their own
limits: lists of promoted tokens (60 calls a minute) and pairs (300 a minute).
There is no "trending" endpoint; discovery/trending.py builds one from these.

Every field is optional on purpose: one that is renamed or missing must cost a
detail, not the whole answer.
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

DEXSCREENER_BASE_URL = "https://api.dexscreener.com"
SOLANA_CHAIN_ID = "solana"
PROMOTED = (
    "/token-boosts/top/v1",
    "/token-boosts/latest/v1",
    "/token-profiles/latest/v1",
    "/token-profiles/recent-updates/v1",
    "/community-takeovers/latest/v1",
)
_ADDRESSES_PER_CALL = 30
_PAUSES = (0.0, 2.0, 8.0)


class TokenRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    address: str | None = None
    name: str | None = None
    symbol: str | None = None


class Liquidity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    usd: float | None = None
    base: float | None = None
    quote: float | None = None


class WindowedFloats(BaseModel):
    """volume / priceChange: {m5, h1, h6, h24}."""

    model_config = ConfigDict(extra="ignore")

    m5: float | None = None
    h1: float | None = None
    h6: float | None = None
    h24: float | None = None


class TxnCounts(BaseModel):
    model_config = ConfigDict(extra="ignore")

    buys: int | None = None
    sells: int | None = None


class WindowedTxns(BaseModel):
    model_config = ConfigDict(extra="ignore")

    m5: TxnCounts | None = None
    h1: TxnCounts | None = None
    h6: TxnCounts | None = None
    h24: TxnCounts | None = None


class DexPair(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chain_id: str | None = Field(default=None, alias="chainId")
    dex_id: str | None = Field(default=None, alias="dexId")
    pair_address: str | None = Field(default=None, alias="pairAddress")
    url: str | None = None
    base_token: TokenRef = Field(default_factory=TokenRef, alias="baseToken")
    quote_token: TokenRef = Field(default_factory=TokenRef, alias="quoteToken")
    price_native: str | None = Field(default=None, alias="priceNative")
    price_usd: str | None = Field(default=None, alias="priceUsd")
    liquidity: Liquidity = Field(default_factory=Liquidity)
    fdv: float | None = None
    market_cap: float | None = Field(default=None, alias="marketCap")
    pair_created_at: int | None = Field(default=None, alias="pairCreatedAt")
    volume: WindowedFloats = Field(default_factory=WindowedFloats)
    price_change: WindowedFloats = Field(default_factory=WindowedFloats, alias="priceChange")
    txns: WindowedTxns = Field(default_factory=WindowedTxns)


class DexScreenerClient:
    def __init__(self, *, base_url: str = DEXSCREENER_BASE_URL, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=10.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def promoted(self) -> list[tuple[str, str]]:
        """(chain, address) of the tokens people pay to show, or gave a profile."""
        lists = await asyncio.gather(*(self._get(path) for path in PROMOTED), return_exceptions=True)
        failures = [answer for answer in lists if isinstance(answer, BaseException)]
        if len(failures) == len(lists):
            raise failures[0]
        found = [entry for answer in lists if isinstance(answer, list) for entry in answer if isinstance(entry, dict)]
        return list(dict.fromkeys((e["chainId"], e["tokenAddress"]) for e in found if e.get("chainId") and e.get("tokenAddress")))

    async def pairs_of(self, chain: str, addresses: Sequence[str]) -> list[DexPair]:
        """The pairs these tokens trade in."""
        chunks = [addresses[i : i + _ADDRESSES_PER_CALL] for i in range(0, len(addresses), _ADDRESSES_PER_CALL)]
        answers = await asyncio.gather(*(self._get(f"/tokens/v1/{chain}/{','.join(chunk)}") for chunk in chunks))
        return [DexPair.model_validate(raw) for answer in answers if isinstance(answer, list) for raw in answer]

    async def _get(self, path: str) -> Any:
        for pause in _PAUSES:
            await asyncio.sleep(pause)
            response = await self._client.get(path)
            if response.status_code != 429:
                break
        response.raise_for_status()
        return response.json()
