"""The words of an alert: enough to decide in ten seconds, nothing invented.

What couldn't be measured is said to be missing, never guessed; what is wrong
with a token comes first, before who bought it.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.tokens import TokenInfo
from snipe_rugg.radar.desk import Kind, Signal
from snipe_rugg.radar.money import Money
from snipe_rugg.radar.safety import Level, Safety
from snipe_rugg.radar.scan import Scan
from snipe_rugg.radar.store import WalletReport
from snipe_rugg.radar.text import ago, count, dollars, label, multiple, short, unit_price

_MAX_LINES = 10


@dataclass(slots=True, frozen=True)
class Alert:
    title: str
    text: str
    links: tuple[tuple[str, str], ...] = ()
    strong: bool = False
    """Several people agree: worth a notification even when single purchases aren't."""

    def plain(self) -> str:
        lines = [self.title, *(f"  {line}" for line in self.text.splitlines()), *(f"  {name}: {url}" for name, url in self.links)]
        return "\n".join(lines)


@dataclass(slots=True, frozen=True)
class Dossier:
    """What is known about a trade's token and wallets when the alert is written."""

    chain: Chain
    info: TokenInfo
    money: Money
    now: float
    age: float | None = None
    """Seconds since the token was created. None when it couldn't be told."""
    safety: Safety | None = None
    reports: Mapping[str, WalletReport] = field(default_factory=dict)
    names: Mapping[str, str] = field(default_factory=dict)
    since_alert: float | None = None
    """The price now over the price when its purchase was told about."""


def about_trade(signal: Signal, dossier: Dossier) -> Alert:
    chain, trade, token = dossier.chain, signal.trade, label(dossier.info.symbol)
    who = _who(trade.wallet, dossier.names)
    when = f"{ago(dossier.now - trade.timestamp)} ago"
    if signal.kind is Kind.EXIT:
        title = f"{who} is leaving {token} on {chain.name}"
        lines = _about_exit(signal, dossier, f"{who} sold", when)
    else:
        together = signal.kind is Kind.CONVERGENCE
        title = f"{signal.people} people are in {token} on {chain.name}" if together else f"{who} bought {token} on {chain.name}"
        lines = [f"Token created {ago(dossier.age)} ago."] if dossier.age is not None else []
        lines.append(f"{who} bought {_worth(signal, dossier)}, {when}.")
        lines += [f"{_who(wallet, dossier.names)}: {_record(dossier.reports.get(wallet))}" for wallet in signal.wallets[:_MAX_LINES]]
        verdict = dossier.safety.summary if dossier.safety else "Not checked for traps in time: check it before anything else."
        # What is wrong opens the message; that nothing was found can wait.
        reassuring = dossier.safety is not None and dossier.safety.level in (Level.OK, Level.UNKNOWN)
        lines = [*lines, verdict] if reassuring else [verdict, *lines]
    lines.append(trade.token)
    links = [("Chart", chain.token_url(trade.token)), ("Transaction", chain.transaction_url(trade.tx_hash))]
    links.append(("Token", chain.address_url(trade.token)))
    return Alert(title, "\n".join(lines), tuple((name, url) for name, url in links if url), signal.kind is Kind.CONVERGENCE)


def _about_exit(signal: Signal, dossier: Dossier, sold: str, when: str) -> list[str]:
    gain = f" at {multiple(signal.multiple)} its purchase price" if signal.multiple is not None else ""
    lines = [f"{sold}{gain}, {when}."]
    if dossier.since_alert is not None:
        lines.append(f"The price is {multiple(dossier.since_alert)} since the alert.")
    others = {0: "Nobody else you follow is in.", 1: "1 other person you follow is still in."}
    lines.append(others.get(signal.people, f"{signal.people} other people you follow are still in."))
    return lines


def about_arrival(
    chain: Chain, transactions: Mapping[str, int], *, reports: Mapping[str, WalletReport], names: Mapping[str, str]
) -> Alert:
    """Wallets that had never sent anything on this chain until now."""
    wallets = list(transactions)
    who = _who(wallets[0], names) if len(wallets) == 1 else f"{len(wallets)} wallets you follow"
    lines = [
        f"{_who(wallet, names)}, {count(sent, 'transaction')} so far there: {_record(reports.get(wallet))}"
        for wallet, sent in list(transactions.items())[:_MAX_LINES]
    ]
    lines.append(f"Purchases there will be told from now on. To see what runs there: snipe-rugg scan {chain.key}")
    url = chain.address_url(wallets[0])
    links = (("Wallet", url),) if url and len(wallets) == 1 else ()
    return Alert(f"{who} started using {chain.name}", "\n".join(lines), links, strong=len(wallets) > 1)


def about_round(scans: Sequence[tuple[Chain, Scan]], *, following: int) -> Alert:
    """What a search over several chains gave."""
    found = sum(len(scan.hunt.runners) for _, scan in scans)
    lines = []
    for chain, scan in sorted(scans, key=lambda entry: len(entry[1].hunt.runners), reverse=True):
        best = max(scan.hunt.runners, key=lambda runner: runner.multiple, default=None)
        what = f", the best {label(best.token.symbol)} {multiple(best.multiple)}" if best else ""
        lines.append(f"{chain.name}: {count(len(scan.hunt.runners), 'runner')}{what}")
    lines.append(f"Following {count(following, 'person', 'people')}.")
    return Alert(f"{count(found, 'runner')} found on {count(len(scans), 'chain')}", "\n".join(lines))


def about_noise(wallet: str, tokens: int, *, names: Mapping[str, str]) -> Alert:
    who = _who(wallet, names)
    text = f"{who} buys too many tokens ({tokens} new ones within an hour): only those other people also buy will be told about."
    return Alert(f"{who} is now quiet", text)


def about_start(
    chain: Chain, held: Sequence[tuple[TokenInfo, Sequence[str], int]], *, now: float, hours: float
) -> Alert | None:
    """What the wallets bought shortly before the watch began, as one message.
    Each token comes with who holds it and when the first one bought it."""
    if not held:
        return None
    ranked = sorted(held, key=lambda entry: (len(entry[1]), entry[2]), reverse=True)
    lines = [
        f"{label(info.symbol)}: {len(people)} {'people' if len(people) > 1 else 'person'}, first one {ago(now - since)} ago, {info.address}"
        for info, people, since in ranked[:_MAX_LINES]
    ]
    if len(ranked) > _MAX_LINES:
        lines.append(f"and {len(ranked) - _MAX_LINES} more")
    plural = "tokens" if len(held) > 1 else "token"
    return Alert(f"{chain.name}, last {hours:.0f} h: {len(held)} {plural} bought and still held", "\n".join(lines))


def _who(wallet: str, names: Mapping[str, str]) -> str:
    name = names.get(wallet)
    return label(name) if name else short(wallet)


def _worth(signal: Signal, dossier: Dossier) -> str:
    trade, money = signal.trade, dossier.money
    if trade.coins is None:
        return "an unknown amount"
    value = money.usd(trade.coins)
    if value is None:
        return f"{trade.coins:.3g} {label(money.native_symbol or dossier.chain.native_symbol)} worth"
    return f"{dollars(value)} at {unit_price(value / max(dossier.info.whole(trade.amount), 1e-30))}"


def _record(report: WalletReport | None) -> str:
    if report is None:
        return "no record yet"
    parts = []
    if report.hits:
        best = max(hit.multiple for hit in report.hits)
        parts.append(f"{len(report.hits)} runner{'s' * (len(report.hits) != 1)} found early (best {multiple(best)})")
    if report.wins + report.losses:
        parts.append(f"{report.wins} won / {report.losses} lost")
    parts.append(f"score {report.score:.0f}/100")
    return ", ".join([*parts, *report.labels])
