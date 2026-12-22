"""One operator with a hundred wallets is one person, not a hundred who agree."""
from __future__ import annotations

from snipe_rugg.radar.clusters import look_alikes

TWENTY = "abcdefghijklmnopqrst"


def _crowd(tokens: str, buyers: int) -> dict[str, set[str]]:
    """Everybody early on one token only."""
    return {f"{token}{i}": {token} for token in tokens for i in range(buyers)}


def test_wallets_that_find_the_same_tokens_again_and_again() -> None:
    tastes = _crowd(TWENTY, 100) | {f"team{i}": {"a", "b", "c", "d"} for i in range(12)}
    [team] = look_alikes(tastes)
    assert set(team) == {f"team{i}" for i in range(12)}


def test_members_who_sat_one_out_or_did_one_more_belong_too() -> None:
    tastes = _crowd(TWENTY, 100)
    tastes |= {f"team{i}": {"a", "b", "c", "d"} for i in range(6)}
    tastes |= {"lazy": {"a", "b", "c"}, "eager": {"a", "b", "c", "d", "h"}}
    [team] = look_alikes(tastes)
    assert {"lazy", "eager"} < set(team)


def test_tokens_everybody_buys_link_nobody() -> None:
    """On a small chain, regulars meet on the same few tokens."""
    regulars = {f"regular{i}": {"a", "b", "c"} for i in range(12)}
    assert look_alikes(_crowd("abcdefgh", 2) | regulars) == []


def test_two_tokens_in_common_or_two_friends_prove_little() -> None:
    crowd = _crowd(TWENTY, 100)
    assert look_alikes(crowd | {f"both{i}": {"a", "b"} for i in range(30)}) == []
    assert look_alikes(crowd | {f"friend{i}": {"a", "b", "c", "d"} for i in range(3)}) == []


def test_two_teams_stay_two() -> None:
    tastes = _crowd(TWENTY, 100)
    tastes |= {f"red{i}": {"a", "b", "c"} for i in range(8)} | {f"blue{i}": {"f", "g", "h"} for i in range(8)}
    assert sorted(len(team) for team in look_alikes(tastes)) == [8, 8]
