"""When was a contract deployed? Bisected on historical state.

Asking "was there code here at block N?" costs a few calls to two dozen per
contract, any number of contracts at once (they share the batches), where
looking for the creation log would mean reading every block of the period. About three quarters
of the small chains' free public nodes keep the state this needs; the others
raise NoUsableEndpoint and the caller falls back on logs.
"""
from __future__ import annotations

from collections.abc import Mapping

from snipe_rugg.evm.rpc import EvmRpc


async def find_births(rpc: EvmRpc, alive_at: Mapping[str, int], *, after: int) -> dict[str, int | None]:
    """The deployment block of each contract, given a block it was seen alive at.
    None for one that already existed at block `after`."""
    if not alive_at:
        return {}
    contracts = list(alive_at)
    existed = await rpc.codes_at([(contract, after) for contract in contracts])
    births: dict[str, int | None] = {c: None for c, old in zip(contracts, existed, strict=True) if old}
    ranges = {c: (after, alive_at[c]) for c in contracts if c not in births}
    # Contracts are usually met soon after their creation, so the first guesses
    # are close to where they were seen: 1 block before, then 16, 256...
    steps = dict.fromkeys(ranges, 1)
    while ranges:
        births.update({c: hi for c, (lo, hi) in ranges.items() if hi - lo <= 1})
        ranges = {c: (lo, hi) for c, (lo, hi) in ranges.items() if hi - lo > 1}
        guesses = {c: max(hi - steps[c], (lo + hi) // 2) for c, (lo, hi) in ranges.items()}
        alive = await rpc.codes_at(list(guesses.items())) if guesses else []
        for (contract, guess), there in zip(guesses.items(), alive, strict=True):
            lo, hi = ranges[contract]
            ranges[contract] = (lo, guess) if there else (guess, hi)
            steps[contract] = steps[contract] * 16 if there else hi - lo
    return births
