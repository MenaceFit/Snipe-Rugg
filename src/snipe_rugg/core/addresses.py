"""Telling a real address from a typo before anything is subscribed to it."""
from __future__ import annotations

import re

_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_EVM = re.compile(r"0x[0-9a-fA-F]{40}")


def is_solana_address(text: str) -> bool:
    """32 bytes in base58 (a leading '1' stands for a zero byte)."""
    if not 32 <= len(text) <= 44 or any(char not in _BASE58 for char in text):
        return False
    value = 0
    for char in text:
        value = value * 58 + _BASE58.index(char)
    zeros = len(text) - len(text.lstrip("1"))
    return zeros + (value.bit_length() + 7) // 8 == 32


def is_evm_address(text: str) -> bool:
    return _EVM.fullmatch(text) is not None
