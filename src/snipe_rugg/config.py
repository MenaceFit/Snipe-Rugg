"""Settings, from environment variables or a .env file (see .env.example). The radar
needs none of them; the Discord bot needs its token and the channel to write in."""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Lines left empty in the file mean "the default", not an empty value.
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore")

    discord_token: str = ""
    discord_alert_channel_id: int | None = None
    discord_webhook_url: str = ""
    """Where `snipe-rugg run` and `watch` also send their alerts; no bot is needed for that."""

    # The radar inside the bot; on the command line, options say the same.
    radar_autopilot: bool = True
    """Look for chains, runners and wallets every few hours, and follow the best ones."""
    radar_follow: int = 15
    radar_chains: int = 8
    """How many chains are scanned at each search."""
    radar_every_hours: float = 8.0
    radar_only_agreed: bool = False
    """Tell a purchase only when several of the people followed buy the same token."""
    radar_major_chains: bool = False
    """Follow the wallets on Ethereum, Base, BSC... too."""

    solana_rpc_http: str = "https://api.mainnet-beta.solana.com"
    solana_rpc_ws: str = "wss://api.mainnet-beta.solana.com"
    solana_rpc_rps: float | None = None
    """Requests per second allowed by your Solana endpoint. Left empty, the public
    endpoint is paced at 4/s (its documented 40 calls per 10 s) and any other one
    isn't paced."""

    launch_feed: bool = False
    """Watch every Pump.fun launch on the network (a constant ~200 messages/s)."""

    helius_api_key: str = ""

    database_url: str = ""
    """Left empty: a SQLite file in the current folder."""

    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "console"


PUBLIC_SOLANA_HOST = "api.mainnet-beta.solana.com"
PUBLIC_SOLANA_RPS = 4.0


def solana_request_rate(settings: Settings) -> float | None:
    if settings.solana_rpc_rps is not None:
        return settings.solana_rpc_rps or None
    return PUBLIC_SOLANA_RPS if PUBLIC_SOLANA_HOST in settings.solana_rpc_http else None


@lru_cache
def get_settings() -> Settings:
    return Settings()
