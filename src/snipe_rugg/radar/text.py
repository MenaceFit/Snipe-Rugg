"""Numbers, addresses and names as people like to read them."""
from __future__ import annotations

import math
import re

_LINK = re.compile(r"\w+://|(?<=[A-Za-z0-9])\.(?=[A-Za-z]{2,})|\bwww\.")
_FORMATTING = re.compile(r"[@<>*`\[\]()|_~\\]")
_MAX_LABEL = 40


def label(name: str) -> str:
    """A token's symbol or name. Whoever created the token chose it, so it can't
    be allowed to look like a link, mention people or format the message."""
    text = "".join(c for c in name if c.isprintable())
    text = _LINK.sub(" ", text)
    text = " ".join(_FORMATTING.sub("", text).split())
    return text[:_MAX_LABEL] or "?"


def count(number: int, one: str, many: str | None = None) -> str:
    """'1 chain', '2 chains'."""
    return f"{number:,} {one if number == 1 else many or one + 's'}"


def short(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}"


def dollars(value: float | None) -> str:
    if value is None:
        return "?"
    sign, value = ("-", -value) if value < 0 else ("", value)
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if value >= size:
            scaled = value / size
            return f"{sign}${scaled:.1f}{unit}" if scaled < 10 else f"{sign}${scaled:.0f}{unit}"
    return f"{sign}${value:.0f}" if value >= 10 else f"{sign}${value:.2f}"


def unit_price(value: float | None) -> str:
    """The price of one token: often a tiny fraction of a cent."""
    if value is None:
        return "?"
    if value <= 0:
        return "$0"
    if value >= 1000:
        return f"${value:,.0f}"
    return f"${value:.{max(0, 2 - math.floor(math.log10(value)))}f}"


def multiple(value: float) -> str:
    if value >= 9.95:
        return f"x{value:,.0f}"
    return f"x{value:.1f}" if value >= 1 else f"x{value:.2f}"


def ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.0f} s"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    hours = seconds / 3600
    if hours < 72:
        return f"{hours:.1f} h" if hours < 10 else f"{hours:.0f} h"
    return f"{int(hours // 24)} d"
