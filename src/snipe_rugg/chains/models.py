from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(slots=True, frozen=True)
class Chain:
    chain_id: int
    key: str
    """Short name to type: ink, robinhood, hyperevm..."""
    name: str
    native_symbol: str
    """Empty for a chain no list describes: read from its wrapped coin when needed."""
    rpc_urls: tuple[str, ...]
    explorer: str | None = None
    geckoterminal: str | None = None
    """Its name on geckoterminal.com, when listed there."""
    aliases: tuple[str, ...] = ()
    swaps_per_hour: float = 0.0
    """DEX activity when the list was made; `snipe-rugg hot` measures it now."""

    def to_json(self) -> dict[str, Any]:
        return {name: value for name, value in asdict(self).items() if value not in (None, (), 0.0)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Chain:
        return cls(
            chain_id=int(data["chain_id"]),
            key=str(data["key"]),
            name=str(data.get("name") or data["key"]),
            native_symbol=str(data.get("native_symbol", "ETH")),
            rpc_urls=tuple(data["rpc_urls"]),
            explorer=data.get("explorer"),
            geckoterminal=data.get("geckoterminal"),
            aliases=tuple(data.get("aliases") or ()),
            swaps_per_hour=float(data.get("swaps_per_hour") or 0.0),
        )

    def transaction_url(self, tx_hash: str) -> str | None:
        return f"{self.explorer.rstrip('/')}/tx/{tx_hash}" if self.explorer else None

    def address_url(self, address: str) -> str | None:
        return f"{self.explorer.rstrip('/')}/address/{address}" if self.explorer else None

    def token_url(self, token: str) -> str:
        """Its chart. DexScreener's search finds a token by address on any chain it lists."""
        if self.geckoterminal:
            return f"https://www.geckoterminal.com/{self.geckoterminal}/tokens/{token}"
        return f"https://dexscreener.com/search?q={token}"
