"""Following wallets on one chain, as it happens.

Every few seconds: which tokens moved to or from the followed wallets since last
time, and were those trades? Free nodes sit behind load balancers whose members
are not at the same block, and one that lags answers "nothing" instead of "not
yet": the last blocks are therefore always read again, and transactions already
handled are skipped.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.rpc import BlockHeader, EvmRpc
from snipe_rugg.radar.desk import Desk, Signal
from snipe_rugg.radar.money import Money, appraise
from snipe_rugg.radar.pools import PoolBook
from snipe_rugg.radar.tape import record_tape
from snipe_rugg.radar.trades import Trade, TradeReader, transfers_of_wallets

_REMEMBERED = 20_000


@dataclass(slots=True, frozen=True)
class WatchSettings:
    poll_seconds: float = 5.0
    overlap_seconds: float = 45.0
    """Read again at each poll, for what lagging nodes left out."""
    catch_up_hours: float = 6.0
    catch_up_calls: int = 60
    """At the start or after an outage, read back this far, or as far as this many calls reach."""
    price_hours: float = 12.0
    price_samples: int = 24
    prices_every: float = 1800.0
    min_buy_usd: float = 10.0

    max_chains: int = 25
    major_chains: bool = False
    """Also watch the chains everybody watches. Those where a scan met the wallets always are."""
    only_strong: bool = False
    """Tell only when several people agree, or when they leave such a token."""
    convergence_hours: float = 6.0
    max_buys_per_hour: int = 12
    """A wallet buying more new tokens than this is only told about when others agree."""
    fresh_seconds: float = 600.0
    """What is older than this when the watch begins comes as one summary."""
    check_seconds: float = 12.0
    """An alert doesn't wait longer than this for the token's safety check."""
    longest_pause: float = 300.0
    """Between two tries on a chain that doesn't answer."""
    followed_every: float = 30.0
    arrivals_every: float = 900.0
    outcomes_every: float = 300.0
    remember_hours: float = 48.0


class ChainWatcher:
    def __init__(self, chain: Chain, rpc: EvmRpc, desk: Desk, settings: WatchSettings | None = None) -> None:
        self.chain = chain
        self.rpc = rpc
        self.desk = desk
        self.clock = BlockClock(rpc)
        self.book = PoolBook(rpc)
        self.money = Money(None, chain.native_symbol)
        self._settings = settings or WatchSettings()
        self._spacing = 1.0
        self._cursor = 0
        self._handled: dict[str, None] = {}

    async def refresh_prices(self) -> None:
        """What this chain's coins and dollars are worth; also learns its busiest pools."""
        settings = self._settings
        tape = await record_tape(self.rpc, self.clock, lookback=settings.price_hours * 3600, samples=settings.price_samples)
        await self.book.learn_from_swaps((swap for window in tape.windows for swap in window.swaps), min_swaps=2)
        self.money = await appraise(self.rpc, tape, self.book, native_symbol=self.chain.native_symbol)
        self._spacing = tape.seconds_per_block

    async def start(self, wallets: Mapping[str, bool]) -> list[Signal]:
        """Returns what the wallets did in the last hours."""
        await self.refresh_prices()
        head = await self.clock.head()
        self._cursor = self._reach_back(head)
        return await self._read(head, wallets)

    async def poll(self, wallets: Mapping[str, bool]) -> list[Signal]:
        """`wallets`: whether each one usually trades through a service that sends
        its transactions; for the others, a purchase sent by a stranger is a bait."""
        if not wallets:
            return []
        head = await self.rpc.get_block_header("latest")
        if head is None or head.number <= self._cursor:
            return []
        return await self._read(head, wallets)

    def _reach_back(self, head: BlockHeader) -> int:
        hours = int(self._settings.catch_up_hours * 3600 / self._spacing)
        affordable = self._settings.catch_up_calls * self.rpc.log_span // 2
        return max(0, head.number - min(hours, affordable))

    async def _read(self, head: BlockHeader, wallets: Mapping[str, bool]) -> list[Signal]:
        overlap = max(3, int(self._settings.overlap_seconds / self._spacing))
        since = max(self._reach_back(head), self._cursor - overlap) + 1
        transfers = await transfers_of_wallets(self.rpc, list(wallets), since, head.number)
        blocks = {
            t.tx_hash: t.block
            for t in transfers
            if t.tx_hash not in self._handled and not self.money.is_money(t.token) and t.token not in self.book.emitters
        }
        receipts = await self.rpc.get_receipts(list(blocks)) if blocks else {}
        await self.book.learn_from_receipts(receipts)
        reader = TradeReader(self.book, self.money, set(wallets))
        unpriced = [tx for tx, receipt in receipts.items() if reader.needs_value(receipt)]
        sent = await self.rpc.get_transactions(unpriced) if unpriced else {}

        times = await self._times_of({blocks[tx] for tx in receipts}, head)
        signals = []
        for tx in sorted(receipts, key=lambda tx: (blocks[tx], tx)):
            value = int(sent.get(tx, {}).get("value") or "0x0", 16)
            trades, _ = reader.read(receipts[tx], value, times[blocks[tx]])
            signals += [s for trade in trades if self._is_its_own(trade, wallets) and (s := self.desk.see(trade))]
        # A transaction whose receipt no node had yet stays to be handled.
        self._handled.update(dict.fromkeys(receipts))
        for old in list(self._handled)[: max(0, len(self._handled) - _REMEMBERED)]:
            del self._handled[old]
        self._cursor = head.number
        return signals

    async def _times_of(self, blocks: Collection[int], head: BlockHeader) -> dict[int, int]:
        numbers = sorted(blocks)
        found = await self.rpc.batch([("eth_getBlockByNumber", [hex(number), False]) for number in numbers])
        return {
            number: int(block["timestamp"], 16) if block else head.timestamp - round((head.number - number) * self._spacing)
            for number, block in zip(numbers, found, strict=True)
        }

    def _is_its_own(self, trade: Trade, wallets: Mapping[str, bool]) -> bool:
        if trade.buyer and not wallets.get(trade.wallet, False):
            return False
        worth = self.money.usd(trade.coins)
        return not trade.is_buy or worth is None or worth >= self._settings.min_buy_usd
