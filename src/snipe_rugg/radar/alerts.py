"""The words of an alert: enough to decide in ten seconds, nothing invented.

What couldn't be measured is said to be missing, never guessed; what is wrong
with a token comes first, before who bought it.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.tokens import TokenInfo
from snipe_rugg.radar.desk import Kind, Signal
from snipe_rugg.radar.money import Money
from snipe_rugg.radar.safety import Level, Safety
from snipe_rugg.radar.scan import Scan
from snipe_rugg.radar.store import AlertRecord, WalletReport
from snipe_rugg.radar.text import ago, count, dollars, label, multiple, short, unit_price

_MAX_LINES = 10


@dataclass(slots=True, frozen=True)
class Alert:
    title: str
    text: str
    links: tuple[tuple[str, str], ...] = ()
    strong: bool = False
    """Several people agree: worth a notification even when single purchases aren't."""
    facts: Mapping[str, Any] = field(default_factory=dict, compare=False)
    """The same as plain values, `topic` first, for whoever words it otherwise."""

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
    return Alert(
        title,
        "\n".join(lines),
        tuple((name, url) for name, url in links if url),
        signal.kind is Kind.CONVERGENCE,
        _facts_of(signal, dossier),
    )


def _facts_of(signal: Signal, dossier: Dossier) -> dict[str, Any]:
    trade = signal.trade
    value = dossier.money.usd(trade.coins) if trade.coins is not None else None
    facts = _about(dossier.chain, trade.token, dossier.info.symbol) | {
        "topic": signal.kind.value,
        "traded_at": trade.timestamp,
        "people": signal.people,
        "wallets": [_person(wallet, dossier.names, dossier.reports.get(wallet)) for wallet in signal.wallets],
    }
    if signal.kind is Kind.EXIT:
        return facts | {"multiple": signal.multiple, "since_alert": dossier.since_alert}
    safety = dossier.safety
    return facts | {
        "age": dossier.age,
        "value_usd": value,
        "price_usd": None if value is None else value / max(dossier.info.whole(trade.amount), 1e-30),
        "safety": safety and {
            "level": safety.level.value,
            "checks": [{"name": c.name, "level": c.level.value, "detail": c.detail} for c in safety.checks],
        },
    }


def _about(chain: Chain, token: str, symbol: str) -> dict[str, Any]:
    return {"chain": chain.key, "chain_name": chain.name, "token": token, "symbol": label(symbol)}


def _person(wallet: str, names: Mapping[str, str], report: WalletReport | None) -> dict[str, Any]:
    return {
        "wallet": wallet,
        "name": names.get(wallet),
        "runners": len(report.hits) if report else 0,
        "best": max((hit.multiple for hit in report.hits), default=None) if report else None,
        "wins": report.wins if report else 0,
        "losses": report.losses if report else 0,
        "score": report.score if report else None,
        "labels": list(report.labels) if report else [],
    }


STEPS = (2, 5, 10, 25, 50, 100)
"""Climbs since the alert worth a message."""


def about_climb(chain: Chain, record: AlertRecord, step: int, *, now: float, holding: int) -> Alert:
    """The token climbed since its alert: the moment to decide what to do with it."""
    symbol = label(record.symbol)
    still = {0: "Nobody you follow is known to be in any more.", 1: "1 person you follow is still in."}
    lines = [
        f"It is now at {multiple(now)} the price of the alert.",
        still.get(holding, f"{holding} people you follow are still in."),
        "Most tokens that climb fall back, some to nothing.",
        record.token,
    ]
    facts = _about(chain, record.token, record.symbol) | {"topic": "climb", "step": step, "now": now, "people": holding}
    return Alert(f"{symbol} on {chain.name} reached x{step}", "\n".join(lines), _token_links(chain, record.token), True, facts)


def about_withdrawal(chain: Chain, record: AlertRecord) -> Alert:
    text = f"Nobody can sell it any more on {chain.name}: it is worth nothing.\n{record.token}"
    facts = _about(chain, record.token, record.symbol) | {"topic": "withdrawal"}
    title = f"The liquidity of {label(record.symbol)} was withdrawn"
    return Alert(title, text, _token_links(chain, record.token), True, facts)


def _token_links(chain: Chain, token: str) -> tuple[tuple[str, str], ...]:
    links = [("Chart", chain.token_url(token)), ("Token", chain.address_url(token))]
    return tuple((name, url) for name, url in links if url)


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
    return Alert(f"{who} started using {chain.name}", "\n".join(lines), links, strong=len(wallets) > 1, facts={
        "topic": "arrival", "chain": chain.key, "chain_name": chain.name,
        "wallets": [_person(wallet, names, reports.get(wallet)) | {"transactions": sent} for wallet, sent in transactions.items()],
    })


def about_round(scans: Sequence[tuple[Chain, Scan]], *, following: int) -> Alert:
    """What a search over several chains gave."""
    found = sum(len(scan.hunt.runners) for _, scan in scans)
    lines = []
    for chain, scan in sorted(scans, key=lambda entry: len(entry[1].hunt.runners), reverse=True):
        best = max(scan.hunt.runners, key=lambda runner: runner.multiple, default=None)
        what = f", the best {label(best.token.symbol)} {multiple(best.multiple)}" if best else ""
        lines.append(f"{chain.name}: {count(len(scan.hunt.runners), 'runner')}{what}")
    lines.append(f"Following {count(following, 'person', 'people')}.")
    return Alert(f"{count(found, 'runner')} found on {count(len(scans), 'chain')}", "\n".join(lines), facts={
        "topic": "round", "runners": found, "following": following,
        "chains": [{"chain": chain.key, "chain_name": chain.name, "runners": len(scan.hunt.runners)} for chain, scan in scans],
    })


def about_noise(wallet: str, tokens: int, *, names: Mapping[str, str]) -> Alert:
    who = _who(wallet, names)
    text = f"{who} buys too many tokens ({tokens} new ones within an hour): only those other people also buy will be told about."
    return Alert(f"{who} is now quiet", text, facts={"topic": "noise", "tokens": tokens, "wallets": [_person(wallet, names, None)]})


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
    return Alert(f"{chain.name}, last {hours:.0f} h: {len(held)} {plural} bought and still held", "\n".join(lines), facts={
        "topic": "start", "chain": chain.key, "chain_name": chain.name, "hours": hours,
        "held": [{"token": i.address, "symbol": label(i.symbol), "people": len(people), "since": since} for i, people, since in ranked],
    })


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
