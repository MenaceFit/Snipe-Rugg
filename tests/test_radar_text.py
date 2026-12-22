"""Turning numbers and strangers' token names into text for people."""
from __future__ import annotations

import pytest

from snipe_rugg.radar.text import ago, dollars, label, multiple, short, unit_price


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "?"), (0.4, "$0.40"), (12.3, "$12"), (999, "$999"), (1234, "$1.2k"), (45_600, "$46k"), (3_400_000, "$3.4M"),
     (7_100_000_000, "$7.1B"), (-1234, "-$1.2k")],
)
def test_amounts_of_money(value: float | None, expected: str) -> None:
    assert dollars(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "?"), (0.0000000123456, "$0.0000000123"), (0.5, "$0.500"), (1234.5, "$1,234"), (0.0, "$0")],
)
def test_prices_keep_three_digits_that_mean_something(value: float | None, expected: str) -> None:
    assert unit_price(value) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(-3, "0 s"), (9, "9 s"), (59, "59 s"), (60, "1 min"), (3599, "59 min"), (7300, "2.0 h"), (100_000, "28 h"), (300_000, "3 d")],
)
def test_durations(seconds: float, expected: str) -> None:
    assert ago(seconds) == expected


@pytest.mark.parametrize(("value", "expected"), [(1.234, "x1.2"), (9.96, "x10"), (36.4, "x36"), (0.456, "x0.46"), (1500, "x1,500")])
def test_multiples(value: float, expected: str) -> None:
    assert multiple(value) == expected


def test_addresses_are_shortened_from_both_ends() -> None:
    assert short("0x1234567890abcdef1234567890abcdef12345678") == "0x1234…5678"


@pytest.mark.parametrize(
    "name",
    ["Claim at https://evil.xyz/airdrop", "visit www.evil.com now", "evil.io", "t.me/scam", "discord.gg/abc"],
)
def test_a_token_name_can_not_carry_a_link(name: str) -> None:
    """Chat apps turn anything that looks like an address into a link to click."""
    cleaned = label(name)
    assert "://" not in cleaned
    assert not any(part in cleaned for part in (".xyz", ".com", ".io", ".me", ".gg"))


@pytest.mark.parametrize("name", ["@everyone buy", "<@123456>", "**bold** `code` [x](y)", "a\nb\u202ec"])
def test_a_token_name_can_not_ping_or_format(name: str) -> None:
    cleaned = label(name)
    assert not set(cleaned) & set("@<>*`[]()|_~\n\u202e")


def test_ordinary_names_are_left_alone() -> None:
    assert label("PUMPKIN") == "PUMPKIN"
    assert label("Pepe 2.0") == "Pepe 2.0"
    assert label("$DOG") == "$DOG"
    assert label("柴犬") == "柴犬"


def test_a_name_made_of_nothing_is_still_shown() -> None:
    assert label("@@@") == "?"
    assert len(label("x" * 500)) <= 40
