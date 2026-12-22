"""One text per question, for the terminal and for Discord alike."""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from snipe_rugg.chains.registry import UnknownChain
from snipe_rugg.evm.rpc import EvmRpcError
from snipe_rugg.radar import report
from snipe_rugg.radar.outcomes import summarize
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import clean_address
from snipe_rugg.radar.text import count, label


class Refused(Exception):
    """Something the person can fix; its message says how."""


REFUSALS = (Refused, UnknownChain, EvmRpcError, ValueError)
"""What a question can end with because of who asks, or of a chain's nodes."""


def explain(exc: Exception) -> str:
    # A LookupError's own text comes with quotes around it.
    return str(exc.args[0]) if isinstance(exc, LookupError) and exc.args else str(exc)


class Answers:
    def __init__(self, radar: Radar, *, progress: Callable[[str], None] = lambda step: None) -> None:
        self.radar = radar
        self._progress = progress
        self.is_somebody_waiting = False

    @asynccontextmanager
    async def _turn(self) -> AsyncIterator[None]:
        """After the search under way, if there is one."""
        if self.is_somebody_waiting:
            raise Refused("Two searches are already asked for: ask again in a few minutes.")
        self.is_somebody_waiting = True
        try:
            await self.radar.search.acquire()
        finally:
            self.is_somebody_waiting = False
        try:
            yield
        finally:
            self.radar.search.release()

    async def hot(self, *, majors: bool = False) -> str:
        async with self._turn():
            return report.hot(await self.radar.hot(majors=majors, report=self._progress))

    async def scan(self, chain: str) -> str:
        where = await self.radar.chain(chain)
        async with self._turn():
            return report.scan(where, await self.radar.scan(where, report=self._progress))

    async def validate(self, chain: str, *, hours: float, count: int) -> str:
        where = await self.radar.chain(chain)
        async with self._turn():
            return report.validation(
                where, await self.radar.validate(where, hours=hours, count=count, report=self._progress)
            )

    async def runners(self, chain: str | None = None) -> str:
        return report.runners(await self.radar.store.runners(chain_id=await self._chain_id(chain)), now=datetime.now(UTC))

    async def wallets(self, chain: str | None = None) -> str:
        return report.wallets(await self.radar.store.best_wallets(chain_id=await self._chain_id(chain), limit=60))

    async def _chain_id(self, chain: str | None) -> int | None:
        return (await self.radar.chain(chain)).chain_id if chain else None

    async def wallet(self, address: str) -> str:
        wallet = clean_address(address)
        known = await self.radar.store.wallet(wallet)
        places = (await self.radar.whereabouts(wallet)).of(wallet)
        if known is None:
            raise Refused(report.stranger(places))
        return report.wallet(known, places)

    async def follow(self, address: str | None = None, name: str | None = None, *, top: int | None = None) -> str:
        if top:
            chosen = await self.radar.store.follow_best(top)
            if not chosen:
                raise Refused("No wallet worth following was found yet. Start with: snipe-rugg hot, then snipe-rugg scan <chain>")
            people = count(len(chosen), "person", "people")
            return "\n".join([f"Following {people}, with the wallets linked to them:", *(f"  {wallet}" for wallet in chosen)])
        if not address:
            raise Refused("Give a wallet's address, or --top 10 for the best ones found so far.")
        name = name[:64] if name else None
        new = await self.radar.store.follow(address, name=name)
        who = clean_address(address) + (f" ({label(name)})" if name else "")
        return f"Following {who}." if new else f"{who} was followed already."

    async def unfollow(self, address: str) -> str:
        if not await self.radar.store.unfollow(address):
            raise Refused("This wallet is not followed.")
        return "No longer followed."

    async def followed(self) -> str:
        return report.followed(await self.radar.store.followed())

    async def token(self, chain: str, address: str) -> str:
        where = await self.radar.chain(chain)
        return report.safety(where, await self.radar.check(where, address))

    async def outcomes(self) -> str:
        alerts = await self.radar.store.alerts()
        return report.outcomes(summarize([(alert.kind, alert.follow_up) for alert in alerts if alert.follow_up]))

    async def chains(self, *, refresh: bool = False) -> str:
        if refresh:
            await self.radar.refresh_chains(report=self._progress)
        return report.chains(self.radar.registry)
