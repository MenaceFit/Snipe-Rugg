"""ERC-20 metadata, many tokens per call. Every field is what the contract
claims about itself: a symbol is a label anyone can copy, never an identity."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from snipe_rugg.evm.abi import (
    SEL_DECIMALS,
    SEL_NAME,
    SEL_SYMBOL,
    SEL_TOTAL_SUPPLY,
    decode_string,
    to_uint,
)
from snipe_rugg.evm.rpc import EvmRpc

_FIELDS = (SEL_SYMBOL, SEL_NAME, SEL_DECIMALS, SEL_TOTAL_SUPPLY)


@dataclass(slots=True, frozen=True)
class TokenInfo:
    address: str
    symbol: str
    name: str
    decimals: int
    supply: int
    """Raw units, as of now."""

    def whole(self, amount: float) -> float:
        return amount / 10**self.decimals


def _number(data: str | None, default: int) -> int:
    body = (data or "0x")[2:66]
    return to_uint(body) if body else default


def _label(data: str | None, fallback: str) -> str:
    """One line, no control characters: this text ends up in alerts."""
    text = "".join(c for c in decode_string(data) or "" if c.isprintable()).strip()
    return text[:40] or fallback


async def describe_tokens(rpc: EvmRpc, tokens: Iterable[str]) -> dict[str, TokenInfo]:
    addresses = list(dict.fromkeys(tokens))
    answers = await rpc.multicall([(token, field) for token in addresses for field in _FIELDS])
    described: dict[str, TokenInfo] = {}
    for index, token in enumerate(addresses):
        symbol, name, decimals, supply = answers[index * 4 : index * 4 + 4]
        short = token[:6] + "…" + token[-4:]
        places = _number(decimals, 18)
        described[token] = TokenInfo(
            address=token,
            symbol=_label(symbol, short),
            name=_label(name, _label(symbol, short)),
            decimals=places if places <= 36 else 18,
            supply=_number(supply, 0),
        )
    return described
