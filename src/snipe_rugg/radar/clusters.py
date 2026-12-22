"""Which of these wallets are probably run by the same people, and who had help?

Every link below has innocent explanations too, hence the wording: "possible"
side wallet, "possible" insider, always with the reason. Native coin transfers
leave no event on EVM chains, so a wallet funded that way can escape notice.
"""
from __future__ import annotations

import itertools
import math
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from snipe_rugg.evm.decode import Transfer, parse_transfers
from snipe_rugg.evm.rpc import EvmRpc
from snipe_rugg.radar.money import Money
from snipe_rugg.radar.pools import PoolBook
from snipe_rugg.radar.runners import Hunt, Runner

_LAUNCH_RUSH_SECONDS = 5
"""Unrelated snipers all buy in a token's first seconds."""
_TOGETHER_SECONDS = 1.0
_TOGETHER_TIMES = 2
_MAX_FUNDERS = 60
_PRIVATE_NONCE = 1000
"""Exchanges, bridges and airdrop senders have sent far more transactions than this."""
_LEAST_USD = 1.0
_TEAM_TOKENS, _TEAM_WALLETS = 3, 5
_TEAM_SURPRISE = 20
"""How many times more wallets than expected must share the same tokens."""


@dataclass(slots=True)
class Cluster:
    wallets: list[str]
    reasons: list[str]


@dataclass(slots=True)
class _Links:
    parent: dict[str, str]
    clues: list[tuple[str, str, list[str]]] = field(default_factory=list)
    """(a wallet concerned, what was seen, on which tokens or from whom)"""

    def find(self, wallet: str) -> str:
        while self.parent[wallet] != wallet:
            self.parent[wallet] = self.parent[self.parent[wallet]]
            wallet = self.parent[wallet]
        return wallet

    def join(self, wallets: Iterable[str], clue: str, details: Iterable[str] = ()) -> None:
        for one, two in itertools.pairwise(sorted(set(wallets))):
            self.parent[self.find(two)] = self.find(one)
            self.clues.append((one, clue, list(details)))

    def reasons(self, group: set[str]) -> list[str]:
        """One line per kind of clue, whatever the number of wallets it concerns."""
        merged: dict[str, dict[str, None]] = {}
        for wallet, clue, details in self.clues:
            if wallet in group:
                merged.setdefault(clue, {}).update(dict.fromkeys(details))
        return [f"{clue} ({_enumerate(list(details))})" if details else clue for clue, details in merged.items()]


def _enumerate(items: list[str], most: int = 5) -> str:
    return ", ".join(items[:most]) + (f" and {len(items) - most} more" if len(items) > most else "")


def look_alikes(tastes: Mapping[str, Collection[str]]) -> list[list[str]]:
    """Teams: wallets early on the same tokens far more often than chance explains.
    `tastes`: the tokens each early buyer was early on.

    Either one operator buys with many wallets, or many people follow the same tip;
    in both cases they are one opinion. Checked live in December 2026: the members of
    the three teams found on two chains shared 80 to 100% of what they bought in the
    36 hours that followed, unrelated early buyers 3 to 6%.
    """
    buyers = Counter(token for taste in tastes.values() for token in set(taste))
    teams = {wallet: wallet for wallet in tastes}
    links = _Links(teams)
    members: set[str] = set()
    for shared in {frozenset(taste) for taste in tastes.values() if len(set(taste)) >= _TEAM_TOKENS}:
        alike = [wallet for wallet, taste in tastes.items() if shared <= set(taste)]
        by_chance = len(tastes) * math.prod(buyers[token] / len(tastes) for token in shared)
        if len(alike) >= max(_TEAM_WALLETS, _TEAM_SURPRISE * by_chance):
            members.update(alike)
            links.join(alike, "")
    found: dict[str, list[str]] = defaultdict(list)
    for wallet in tastes:
        if wallet in members:
            found[links.find(wallet)].append(wallet)
    return list(found.values())


async def find_clusters(
    rpc: EvmRpc, hunt: Hunt, wallets: Sequence[str], transfers: Sequence[Transfer], teams: Sequence[Sequence[str]] = ()
) -> list[Cluster]:
    """Among `wallets`, whose records were read, and the `teams` some of them belong to."""
    known = set(wallets)
    wallets = [*wallets, *(wallet for team in teams for wallet in team if wallet not in known)]
    links = _Links({wallet: wallet for wallet in wallets})
    symbols = {runner.token.address: runner.token.symbol for runner in hunt.runners}
    early = {runner.token.address: {buy.wallet for buy in runner.early_buys} for runner in hunt.runners}
    for team in teams:
        shared = [symbols[token] for token, buyers in early.items() if len(buyers.intersection(team)) > len(team) / 2]
        links.join(team, f"{len(team)} wallets early on the same tokens, far more often than by chance", shared)
    await _bought_in_one_transaction(rpc, hunt, known, links)
    _bought_at_the_same_moments(hunt, known, links)
    _sent_to_each_other(hunt.money, known, transfers, links)
    await _paid_by_one_wallet(rpc, hunt.money, hunt.book, known, transfers, links)

    groups: dict[str, list[str]] = defaultdict(list)
    for wallet in wallets:
        groups[links.find(wallet)].append(wallet)
    return [Cluster(group, links.reasons(set(group))) for group in groups.values() if len(group) > 1]


async def _bought_in_one_transaction(rpc: EvmRpc, hunt: Hunt, known: set[str], links: _Links) -> None:
    served: dict[str, set[str]] = defaultdict(set)
    symbols: dict[str, str] = {}
    for runner in hunt.runners:
        for buy in runner.trading.buys:
            if buy.shared_by > 1 and buy.wallet in known:
                served[buy.tx_hash].add(buy.wallet)
                symbols[buy.tx_hash] = runner.token.symbol
    shared = {tx: group for tx, group in served.items() if len(group) > 1}
    receipts = await rpc.get_receipts(list(shared)) if shared else {}
    for tx, group in shared.items():
        # Order-matching services settle strangers' trades together, but each pays for its own.
        payers = {
            t.sender for t in parse_transfers(receipts.get(tx, {}).get("logs") or []) if hunt.money.is_money(t.token)
        }
        links.join(group - payers, "served by the same transaction", [symbols[tx]])


def _bought_at_the_same_moments(hunt: Hunt, known: set[str], links: _Links) -> None:
    spacing = hunt.tape.seconds_per_block
    together: dict[tuple[str, str], list[str]] = defaultdict(list)
    for runner in hunt.runners:
        buys = runner.trading.buys
        calm = buys[0].block + _LAUNCH_RUSH_SECONDS / spacing if buys else 0
        moments = [b for b in buys if b.wallet in known and b.block > calm]
        pairs = set()
        for i, buy in enumerate(moments):
            for other in moments[i + 1 :]:
                if (other.block - buy.block) * spacing > _TOGETHER_SECONDS:
                    break
                if other.wallet != buy.wallet:
                    pairs.add((min(buy.wallet, other.wallet), max(buy.wallet, other.wallet)))
        for pair in pairs:
            together[pair].append(runner.token.symbol)
    for pair, symbols in together.items():
        if len(symbols) >= _TOGETHER_TIMES:
            links.join(pair, "bought within the same second", symbols)


def _sent_to_each_other(money: Money, known: set[str], transfers: Sequence[Transfer], links: _Links) -> None:
    for t in transfers:
        if t.sender != t.recipient and t.sender in known and t.recipient in known and _matters(money, t):
            links.join((t.sender, t.recipient), "sent tokens or money to each other")


async def _paid_by_one_wallet(
    rpc: EvmRpc, money: Money, book: PoolBook, known: set[str], transfers: Sequence[Transfer], links: _Links
) -> None:
    funded: dict[str, set[str]] = defaultdict(set)
    for t in transfers:
        outsider = t.sender not in known and t.sender not in book.emitters
        if outsider and t.recipient in known and money.is_money(t.token) and _matters(money, t):
            funded[t.sender].add(t.recipient)
    funders = [sender for sender, group in funded.items() if len(group) > 1][:_MAX_FUNDERS]
    if not funders:
        return
    codes = await rpc.get_codes(funders)
    nonces = await rpc.batch([("eth_getTransactionCount", [sender, "latest"]) for sender in funders])
    for sender, nonce in zip(funders, nonces, strict=True):
        if is_person(codes.get(sender)) and nonce is not None and 0 < int(nonce, 16) < _PRIVATE_NONCE:
            links.join(funded[sender], "funded by the same private wallet", [f"{sender[:10]}…"])


def _matters(money: Money, transfer: Transfer) -> bool:
    """Zero-value and dust transfers are how scammers write themselves into a wallet's history."""
    if transfer.amount <= 0:
        return False
    if not money.is_money(transfer.token):
        return True
    usd = money.usd(money.value(transfer.token, transfer.amount, transfer.timestamp or 0))
    return usd is None or usd >= _LEAST_USD


def is_person(code: str | None) -> bool:
    """An address without code, or one that merely delegates to some (EIP-7702)."""
    return code is not None and (len(code) <= 2 or code.lower().startswith("0xef0100"))


def insider_reasons(wallet: str, runners: Sequence[Runner], early_on: Sequence[Runner]) -> list[str]:
    """Signs that a wallet knew before the others. `early_on`: the runners it bought early."""
    reasons = []
    for runner in runners:
        symbol = runner.token.symbol
        if runner.creator == wallet:
            reasons.append(f"created {symbol}")
        elif runner.creator and any(g.wallet == wallet and g.sender == runner.creator for g in runner.trading.gifts):
            reasons.append(f"got free {symbol} from its creator")
        if runner.born_block is not None and any(
            b.wallet == wallet and b.block == runner.born_block for b in runner.trading.buys
        ):
            reasons.append(f"bought {symbol} in the very block it was created")
    creators: dict[str, list[str]] = defaultdict(list)
    for runner in early_on:
        if runner.creator:
            creators[runner.creator].append(runner.token.symbol)
    for creator, symbols in creators.items():
        if len(symbols) > 1:
            reasons.append(f"early on {len(symbols)} tokens of the same creator ({creator[:10]}…): {', '.join(symbols)}")
    return reasons
