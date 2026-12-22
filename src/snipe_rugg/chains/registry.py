"""The chains we know how to reach, from a list shipped with the package.

The list is a snapshot of what `discovery` found working, so a first run needs
no set-up; `snipe-rugg chains --refresh` rebuilds it, and any chain missing
from it can be added by hand or scanned directly from its RPC URL.
"""
from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Iterator
from importlib import resources
from pathlib import Path

import orjson

from snipe_rugg.chains.models import Chain

USER_CHAINS_FILE = Path("snipe_rugg_chains.json")
"""In the current folder: chains added by hand, or found by looking again."""


class UnknownChain(LookupError):
    pass


def _simple(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


class Registry:
    def __init__(self, chains: Iterable[Chain]) -> None:
        self._chains = {chain.chain_id: chain for chain in chains}

    def __iter__(self) -> Iterator[Chain]:
        return iter(self._chains.values())

    def __len__(self) -> int:
        return len(self._chains)

    def get(self, chain_id: int) -> Chain | None:
        return self._chains.get(chain_id)

    @classmethod
    def load(cls, user_file: Path | None = None) -> Registry:
        """The bundled list, with the user's own chains added or replacing it."""
        bundled = resources.files("snipe_rugg.chains").joinpath("data/chains.json").read_bytes()
        registry = cls(map(Chain.from_json, orjson.loads(bundled)))
        if user_file is not None and user_file.exists():
            for chain in cls.read(user_file):
                registry.add(chain)
        return registry

    @classmethod
    def read(cls, file: Path) -> Registry:
        """The chains of one file, and nothing else."""
        try:
            return cls(map(Chain.from_json, orjson.loads(file.read_bytes())))
        except (orjson.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{file} is not a valid chain list: {exc!r}") from exc

    def add(self, chain: Chain) -> None:
        """Replaces the one with the same id."""
        self._chains[chain.chain_id] = chain

    def save(self, file: Path) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(orjson.dumps([chain.to_json() for chain in self], option=orjson.OPT_INDENT_2))

    def find(self, query: str) -> Chain:
        """By key, name or chain id; an unambiguous beginning is enough."""
        text = query.strip()
        if text.isdigit() and int(text) in self._chains:
            return self._chains[int(text)]
        wanted = _simple(text)
        names = {chain.chain_id: {_simple(n) for n in (chain.key, chain.name, *chain.aliases)} for chain in self}
        by_key = [chain for chain in self if _simple(chain.key) == wanted]
        exact = by_key or [chain for chain in self if wanted in names[chain.chain_id]]
        if exact:
            return max(exact, key=lambda chain: chain.swaps_per_hour)
        started = [chain for chain in self if wanted and any(n.startswith(wanted) for n in names[chain.chain_id])]
        if len(started) == 1:
            return started[0]
        close = [chain.key for chain in started] or difflib.get_close_matches(text.lower(), [c.key for c in self], n=5)
        hint = f" Did you mean: {', '.join(close[:8])}?" if close else ""
        raise UnknownChain(f"No chain called {text!r}.{hint}")
