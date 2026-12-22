"""Chains with runners on them, for tests that start where a scan ends."""
from __future__ import annotations

from typing import Any

from snipe_rugg.radar.settings import RadarSettings
from tests.evm_market import USDC, WETH, FakeMarket, climb, run_up
from tests.evm_node import addr

DAY, HOUR = 86_400, 3600
LAUNCH = 3e-9
"""Starting price of every token, in coins."""
SETTINGS = RadarSettings(lookback_days=2, samples=48, min_buyers=10, min_volume_usd=0)


def launch_market(**options: Any) -> FakeMarket:
    """Three days old, a dollar pool trading all along (1 coin = 3000 $), one block per second."""
    market = FakeMarket(head=3 * DAY, **options)
    usdc = market.pool(USDC, WETH)
    for block in range(DAY, 3 * DAY, 600):
        market.buy(addr(0x999), usdc, USDC, amount=3000, spend=1, block=block)
    return market


class Launch:
    """A token that runs, and room for a few chosen wallets among its first buyers."""

    def __init__(self, market: FakeMarket, number: int, *, top: float = 40, creator: str | None = None) -> None:
        self.market = market
        self.born = DAY + 2 * HOUR + number * 5 * HOUR
        self.token = market.token(f"RUN{number}", born=self.born, creator=creator or addr(0xC1000 + number))
        self.pool = market.pool(self.token)
        self.prices = climb(LAUNCH, top * LAUNCH, 200, hold=70)
        run_up(market, self.pool, self.token, start=self.born + 30, prices=self.prices, first_trader=(number + 1) * 0x10000)

    def buy(self, wallet: str, *, minute: int, spend: float = 0.5, **options: Any) -> float:
        price = self.prices[minute]
        self.market.buy(
            wallet, self.pool, self.token, amount=spend / price, spend=spend, block=self.born + 32 + minute * 60, **options
        )
        return spend / price

    def sell(self, wallet: str, amount: float, *, minute: int) -> None:
        self.market.sell(
            wallet, self.pool, self.token, amount=amount, receive=amount * self.prices[minute], block=self.born + 33 + minute * 60
        )
