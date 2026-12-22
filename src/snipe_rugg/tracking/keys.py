"""Subscription keys: how a consumer recognises which events are meant for it."""
from __future__ import annotations

_WALLET_PREFIX = "wallet:"
_TOKEN_PREFIX = "token:"

LAUNCH_FIREHOSE_KEY = "launch-firehose:pumpfun"


def wallet_subscription_key(address: str) -> str:
    return f"{_WALLET_PREFIX}{address}"


def wallet_address_from_key(key: str) -> str | None:
    return key.removeprefix(_WALLET_PREFIX) if key.startswith(_WALLET_PREFIX) else None


def token_subscription_key(mint: str) -> str:
    return f"{_TOKEN_PREFIX}{mint}"


def token_mint_from_key(key: str) -> str | None:
    return key.removeprefix(_TOKEN_PREFIX) if key.startswith(_TOKEN_PREFIX) else None
