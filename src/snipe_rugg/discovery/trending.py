"""Tokens in the spotlight on DexScreener, ranked by what is really traded.

DexScreener doesn't publish its trending ranking. Being boosted, advertised or
given a profile only shows that somebody promotes a token; the volume of the last
hour, in a pool deep enough to sell into, shows that others follow.
"""
from __future__ import annotations

from collections.abc import Collection
from decimal import Decimal

from snipe_rugg.discovery.dexscreener import SOLANA_CHAIN_ID, DexPair, DexScreenerClient

MIN_LIQUIDITY_USD = 5_000.0
_WSOL = "So11111111111111111111111111111111111111112"


async def find_trending(
    client: DexScreenerClient,
    *,
    chain: str = SOLANA_CHAIN_ID,
    min_liquidity_usd: float = MIN_LIQUIDITY_USD,
    limit: int = 10,
) -> list[DexPair]:
    """Each token once, through its busiest pair. `chain`: as DexScreener calls it."""
    tokens = [address for on, address in await client.promoted() if on == chain]
    busiest: dict[str, DexPair] = {}
    for pair in await client.pairs_of(chain, tokens):
        address = pair.base_token.address
        if address in tokens and (pair.liquidity.usd or 0) >= min_liquidity_usd:
            busiest[address] = max(busiest.get(address, pair), pair, key=_last_hour)
    return sorted(busiest.values(), key=_last_hour, reverse=True)[:limit]


def _last_hour(pair: DexPair) -> float:
    return pair.volume.h1 or 0.0


async def prices_in_sol(client: DexScreenerClient, tokens: Collection[str]) -> dict[str, Decimal]:
    """What each token is worth in SOL right now; those nobody trades are left out."""
    usd: dict[str, Decimal] = {}
    for pair in sorted(await client.pairs_of(SOLANA_CHAIN_ID, [_WSOL, *tokens]), key=lambda pair: pair.liquidity.usd or 0):
        price, in_quote = Decimal(pair.price_usd or 0), Decimal(pair.price_native or 0)
        if price and in_quote and pair.base_token.address and pair.quote_token.address:
            usd[pair.base_token.address] = price
            usd[pair.quote_token.address] = price / in_quote
    sol = usd.get(_WSOL)
    return {token: usd[token] / sol for token in tokens if token in usd} if sol else {}
