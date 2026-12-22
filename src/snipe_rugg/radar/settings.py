"""The few choices that define a scan. Defaults suit a small chain."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class RadarSettings:
    lookback_days: float = 3.0
    samples: int = 96

    min_multiple: float = 5.0
    """Peak price over starting price that makes a token a runner."""
    early_factor: float = 3.0
    """An early purchase was made at least this many times below the peak."""
    early_hours: float = 12.0
    """How long before the take-off purchases are read in full."""

    min_buyers: int = 15
    min_volume_usd: float = 1000.0
    min_buy_usd: float = 10.0

    max_candidates: int = 40
    max_runners: int = 20
    max_wallets: int = 80
    copy_delay: float = 30.0
    """Seconds someone copying a wallet is behind it."""
