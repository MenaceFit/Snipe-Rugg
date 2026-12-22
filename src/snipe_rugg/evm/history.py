"""When was a contract deployed? Bisected on historical state.

Asking "was there code here at block N?" costs one call per halving, for any
number of contracts at once (they share the batches), where looking for the
creation log would mean reading every block of the period. About three quarters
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
    while ranges:
        open_ranges = {c: (lo, hi) for c, (lo, hi) in ranges.items() if hi - lo > 1}
        births.update({c: hi for c, (_, hi) in ranges.items() if c not in open_ranges})
        middles = {c: (lo + hi) // 2 for c, (lo, hi) in open_ranges.items()}
        alive = await rpc.codes_at(list(middles.items())) if middles else []
        ranges = {
            c: (open_ranges[c][0], middle) if there else (middle, open_ranges[c][1])
            for (c, middle), there in zip(middles.items(), alive, strict=True)
        }
    return births
