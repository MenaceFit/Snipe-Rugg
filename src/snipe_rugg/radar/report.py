"""What a person reads in a terminal: tables that line up, no more than needed.

Nothing here computes or decides anything; every number comes from the radar.
"""
from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import UTC, datetime

from snipe_rugg.chains.footprint import Presence
from snipe_rugg.chains.models import Chain
from snipe_rugg.db.radar_models import RadarRunner
from snipe_rugg.radar import scan as scans
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.hot import Ranking
from snipe_rugg.radar.outcomes import MARKS, Results, results_of
from snipe_rugg.radar.runners import Runner
from snipe_rugg.radar.safety import Safety
from snipe_rugg.radar.store import Followed, WalletReport
from snipe_rugg.radar.text import ago, count, dollars, label, multiple
from snipe_rugg.radar.validate import Validation

_SYMBOL_WIDTH = 16
_CONVINCING = 0.05
_MANY_TOKENS = 20
_TRAPS_SHOWN = 8
"""Below this many, a median or a share says more about luck than about the alerts."""
_PARTS = {
    "repeat": "several finds", "precision": "buys few others", "wins": "win rate", "profit": "profit", "copy": "easy to copy"
}
"""What each part of a score rewards."""
_KINDS = {Kind.BUY: "one wallet buys", Kind.CONVERGENCE: "several agree", Kind.EXIT: "somebody leaves"}


def table(headers: Sequence[str], rows: Iterable[Sequence[object]], *, right: Collection[int] = ()) -> str:
    """Columns two spaces apart; `right`: those aligned to the right."""
    cells = [list(headers), *([str(cell) for cell in row] for row in rows)]
    widths = [max(len(row[i]) for row in cells) for i in range(len(headers))]
    lines = [
        "  ".join(cell.rjust(width) if i in right else cell.ljust(width) for i, (cell, width) in enumerate(zip(row, widths, strict=True)))
        for row in cells
    ]
    return "\n".join(line.rstrip() for line in lines)


def _symbol(text: str) -> str:
    return label(text)[:_SYMBOL_WIDTH]


# -- chains ------------------------------------------------------------------------------


def chains(known: Iterable[Chain]) -> str:
    rows = [
        (c.key, c.name[:28], c.chain_id, c.native_symbol, len(c.rpc_urls), f"{c.swaps_per_hour:,.0f}" if c.swaps_per_hour else "-")
        for c in sorted(known, key=lambda c: c.swaps_per_hour, reverse=True)
    ]
    listed = table(["chain", "name", "id", "coin", "nodes", "swaps/h"], rows, right={2, 4, 5})
    return f"{listed}\n\n{count(len(rows), 'chain')} can be scanned. swaps/h: when the list was made; `snipe-rugg hot` measures it now."


def hot(ranking: Ranking, *, limit: int = 15) -> str:
    if not ranking.heats:
        return f"No chain with any trading could be read ({len(ranking.unreachable)} did not answer)."
    rows = []
    for number, heat in enumerate(ranking.heats[:limit], 1):
        movers = ", ".join(f"{_symbol(info.symbol)} {multiple(climb)}" for info, climb in heat.movers[:3])
        rows.append((
            number, heat.chain.key, f"{heat.swaps_per_hour:,.0f}", multiple(heat.momentum), dollars(heat.usd_per_day),
            "?" if heat.new_tokens is None else heat.new_tokens, len(heat.movers), movers,
        ))
    headers = ["#", "chain", "swaps/h", "trend", "per day", "new tokens", "taking off", "for example"]
    notes = [f"{count(len(ranking.heats), 'chain')} with trading"]
    if ranking.silent:
        notes.append(f"{count(len(ranking.silent), 'chain')} where nobody trades")
    if ranking.unreachable:
        notes.append(f"{len(ranking.unreachable)} that did not answer")
    return "\n".join([
        table(headers, rows, right={0, 2, 3, 4, 5, 6}),
        "",
        f"{', '.join(notes)}. Estimates over the last two days, from samples; trend: second day against the first.",
        f"To find who got in early: snipe-rugg scan {ranking.heats[0].chain.key}",
    ])


# -- a scan --------------------------------------------------------------------------------


def scan(chain: Chain, found: scans.Scan, *, limit: int = 15) -> str:
    hunt = found.hunt
    period = ago(hunt.tape.end.timestamp - hunt.tape.start.timestamp)
    effort = f"{found.seconds:.0f} s, {found.requests:,} requests"
    if not hunt.runners:
        looked = f"{count(hunt.tokens_seen, 'token')} traded, {len(hunt.rejected)} climbed without being real markets"
        return "\n".join([f"No runner on {chain.name} in the last {period} ({looked}; {effort}).", *_withdrawn(hunt.withdrawn)])
    now = hunt.tape.end.timestamp
    lines = [
        f"{count(len(hunt.runners), 'runner')} on {chain.name} in the last {period}, {found.early_buyers:,} early buyers ({effort})",
        "",
        table(
            ["token", "climb", "now/top", "age", "top value", "buyers", "address"],
            [_runner_row(runner, found, now) for runner in hunt.runners[:limit]],
            right={1, 2, 3, 4, 5},
        ),
    ]
    lines += _withdrawn(hunt.withdrawn)
    if found.records_problem:
        lines += ["", f"The wallets' full records could not be read: {found.records_problem[:200]}"]
    if found.wallets:
        lines += ["", "Best early buyers", _ranked_wallets(found, limit)]
        lines += ["", "To follow the best of them live: snipe-rugg follow --top 10"]
    return "\n".join(lines)


def _withdrawn(runners: Sequence[Runner]) -> list[str]:
    if not runners:
        return []
    shown = ", ".join(f"{_symbol(r.token.symbol)} {multiple(r.multiple)}" for r in runners[:_TRAPS_SHOWN])
    more = f" and {len(runners) - _TRAPS_SHOWN} more" if len(runners) > _TRAPS_SHOWN else ""
    return ["", f"Left out, their liquidity was withdrawn: {shown}{more}"]


def _runner_row(runner: Runner, found: scans.Scan, now: int) -> tuple[object, ...]:
    return (
        _symbol(runner.token.symbol),
        multiple(runner.multiple),
        f"{runner.now_vs_peak:.0%}",
        ago(now - runner.born_time) if runner.born_time else "old",
        dollars(found.hunt.money.usd(runner.peak_value)),
        len({buy.wallet for buy in runner.early_buys}),
        runner.token.address,
    )


def _ranked_wallets(found: scans.Scan, limit: int) -> str:
    rows: list[tuple[object, ...]] = []
    told: set[int] = set()
    for entry in found.wallets:
        if entry.cluster in told or len(rows) >= limit:
            continue
        others = 0
        if entry.cluster is not None:
            told.add(entry.cluster)
            others = len(found.clusters[entry.cluster].wallets) - 1
        record = entry.record
        positions = record.judged if record else []
        won = sum(p.won is True for p in positions)
        rows.append((
            f"{entry.score:.0f}", len(entry.hits), multiple(max(hit.multiple for hit in entry.hits)),
            f"{won}/{len(positions) - won}" if positions else "?", entry.wallet, _notes(others, entry.labels),
        ))
    return table(["score", "runners", "best", "won/lost", "wallet", "notes"], rows, right={0, 1, 2, 3})


def _notes(linked: int, labels: Sequence[str], *more: str) -> str:
    return ", ".join([*([f"+{linked} linked"] if linked else []), *labels, *(text for text in more if text)])


# -- what was found so far --------------------------------------------------------------------


def runners(rows: Sequence[RadarRunner], *, now: datetime) -> str:
    if not rows:
        return "No runner found yet. Start with: snipe-rugg hot, then snipe-rugg scan <chain>"
    return table(
        ["token", "chain", "climb", "now/top", "created", "top value", "buyers", "address"],
        [
            (
                _symbol(r.symbol), r.chain, multiple(r.multiple), f"{r.now_vs_peak:.0%}",
                f"{ago((now - r.born_at).total_seconds())} ago" if r.born_at else "long ago", dollars(r.peak_value_usd), r.buyers, r.token,
            )
            for r in rows
        ],
        right={2, 3, 4, 5, 6},
    )


def wallets(reports: Sequence[WalletReport], *, limit: int = 25) -> str:
    """One line per person: wallets linked to one already listed are only counted."""
    rows: list[tuple[object, ...]] = []
    told: set[str] = set()
    for known in reports:
        if known.wallet in told or len(rows) >= limit:
            continue
        told.update(known.linked)
        best = max((hit.multiple for hit in known.hits), default=0.0)
        rows.append((
            f"{known.score:.0f}", len(known.hits), multiple(best), f"{known.wins}/{known.losses}", known.tokens_bought,
            dollars(known.profit_usd), ", ".join(known.chains)[:24], known.wallet,
            _notes(len(known.linked), known.labels, label(known.name) if known.name else "", "followed" if known.followed else ""),
        ))
    if not rows:
        return "No wallet found yet. Start with: snipe-rugg hot, then snipe-rugg scan <chain>"
    headers = ["score", "runners", "best", "won/lost", "bought", "profit", "chains", "wallet", "notes"]
    return table(headers, rows, right={0, 1, 2, 3, 4, 5})


def wallet(known: WalletReport, presences: Sequence[Presence]) -> str:
    name = f" ({label(known.name)})" if known.name else ""
    lines = [f"{known.wallet}{name}: score {known.score:.0f}/100{', followed' if known.followed else ''}"]
    if known.grade.parts:
        lines.append("  " + ", ".join(f"{_PARTS[part]} {value:.0%}" for part, value in known.grade.parts.items()))
    if known.hits:
        lines += ["", f"{count(len(known.hits), 'runner')} found early:"]
        lines += [
            f"  {_symbol(hit.symbol)} on {hit.chain}: {multiple(hit.multiple)} from its price to the top "
            f"({multiple(hit.copy_multiple)} for somebody copying it), number {hit.rank} to buy, "
            f"{ago(hit.seconds_after_first_trade)} after its first trade, for {dollars(hit.cost_usd)}, {hit.bought_at:%Y-%m-%d %H:%M} UTC"
            for hit in known.hits
        ]
    lines += ["", _track(known)]
    if known.labels:
        lines.append(f"{', '.join(known.labels)}: {'; '.join(known.reasons) or 'see the runners above'}")
    if known.linked:
        lines.append(f"Probably the same people: {', '.join(known.linked[:10])}{' ...' if len(known.linked) > 10 else ''}")
    if presences:
        lines.append(f"Active on: {_places(presences)}")
    return "\n".join(lines)


def _places(presences: Sequence[Presence]) -> str:
    return ", ".join(f"{p.chain.name} ({count(p.transactions, 'transaction')})" for p in presences[:15])


def stranger(presences: Sequence[Presence]) -> str:
    """About a wallet no scan ever met."""
    if not presences:
        return "This wallet was never met in a scan, and has sent no transaction on any chain that answered."
    return (
        f"This wallet was never met in a scan. It is active on: {_places(presences)}\n"
        f"To see whether it found runners there: snipe-rugg scan {presences[0].chain.key}"
    )


def followed(wallets_: Sequence[Followed]) -> str:
    if not wallets_:
        return "Nobody is followed. Add somebody with: snipe-rugg follow <address>, or --top 10"
    rows = [
        (f.wallet, label(f.name) if f.name else "", "by you" if f.source == "manual" else "best found", f"{f.added_at:%Y-%m-%d}")
        for f in wallets_
    ]
    return table(["wallet", "name", "chosen", "since"], rows)


def _track(known: WalletReport) -> str:
    if known.too_busy:
        return "Record: it trades too much to be read, and to be a person."
    rate = known.win_rate
    if rate is None:
        return "Record: no purchase seen from start to finish yet."
    return (
        f"Record: {known.wins} won / {known.losses} lost ({rate:.0%}), {count(known.tokens_bought, 'token')} bought, "
        f"profit {dollars(known.profit_usd)}"
    )


# -- a token, the alerts ------------------------------------------------------------------------


def safety(chain: Chain, verdict: Safety) -> str:
    checks = table(["check", "result", ""], [(c.name, c.level.value, c.detail) for c in verdict.checks])
    return f"{_symbol(verdict.token.symbol)} on {chain.name}: {verdict.summary}\n{verdict.token.address}\n\n{checks}"


def outcomes(results: Sequence[Results]) -> str:
    if not results:
        return "No alert has been measured yet: the first results come 15 minutes after an alert, while the watch goes on."
    lines = [
        _results("alert", [(_KINDS[r.kind] if r.kind else "all", r) for r in results]),
        "",
        "Prices against the one when the first alert about a token was sent: the median token at each moment, the best",
        "price it reached, then the share of tokens that reached x2 and x5, and of those now worth half or less.",
        "Withdrawn: the liquidity left, nobody can sell any more; these count as lost.",
        "Fees and slippage not included.",
    ]
    if any(r.tokens < _MANY_TOKENS for r in results):
        lines.append(f"Under {_MANY_TOKENS} tokens in a line, there are too few to conclude anything.")
    return "\n".join(lines)


def _results(what: str, rows: Sequence[tuple[str, Results]]) -> str:
    cells = [
        (
            name, r.tokens, *(multiple(r.median[mark]) if mark in r.median else "-" for mark in MARKS), multiple(r.best),
            *(f"{share:.0%}" for share in r.reached.values()), f"{r.lost_half:.0%}", f"{r.withdrawn:.0%}",
        )
        for name, r in rows
    ]
    return table([what, "tokens", *(f"after {mark}" for mark in MARKS), "best", "to x2", "to x5", "lost half", "withdrawn"], cells, right=range(1, 11))


def validation(chain: Chain, result: Validation) -> str:
    """Did the wallets chosen at some moment do better than others afterwards?"""
    cut, end = (datetime.fromtimestamp(moment, UTC) for moment in (result.cut, result.end))
    if not result.chosen.wallets:
        return f"No runner on {chain.name} in the days before {cut:%Y-%m-%d %H:%M} UTC: nobody to choose."
    groups = [("chosen", result.chosen), ("others", result.others)]
    lines = [
        (
            f"{count(len(result.chosen.wallets), 'wallet')} chosen on {chain.name} with what was known on {cut:%Y-%m-%d %H:%M} UTC, "
            f"against {len(result.others.wallets)} other early buyers of the same runners."
        ),
        f"What they bought in the {ago((end - cut).total_seconds())} that followed, at the price 30 s behind them:",
        "",
    ]
    if not result.chosen.signals:
        return "\n".join([*lines[:1], "The chosen ones bought nothing that could be followed since: it proves nothing either way."])
    results = {name: results_of(None, [f for _, f in group.signals]) for name, group in groups if group.signals}
    lines.append(_results("wallets", list(results.items())))
    agreed = [f for kind, f in result.chosen.signals if kind is Kind.CONVERGENCE]
    if agreed:
        together = results_of(None, agreed)
        lines.append(f"Of these tokens, {together.tokens} had several of the chosen people in: {_in_short(together)}.")
    lines.append("")
    lines += _verdict(result.luck, results["chosen"].tokens)
    if result.unmeasured:
        lines.append(f"{count(result.unmeasured, 'purchase')} could not be followed, too recent or in a pool nobody else used.")
    return "\n".join([*lines, "The top is only theirs who sold there: compare with the price after 24 h. Fees and slippage are not",
        "included, and one period says little about the next."])


def _verdict(luck: float | None, tokens: int) -> list[str]:
    few = f"{count(tokens, 'token')} {'is' if tokens == 1 else 'are'} too few to conclude anything on this alone"
    if luck is None:
        return [f"{few}."] if tokens < _MANY_TOKENS else []
    often = "less than 1%" if luck < 0.01 else f"{luck:.0%}"
    convincing = luck <= _CONVINCING
    verdict = "unlikely to be luck" if convincing else "it proves nothing"
    reserve = f", {'but' if convincing else 'and'} {few}" if tokens < _MANY_TOKENS else ""
    return [f"As many people drawn at random find tokens that climb as high {often} of the time: {verdict}{reserve}."]


def _in_short(r: Results) -> str:
    return f"best {multiple(r.best)}, {r.reached[2]:.0%} reached x2, {r.lost_half:.0%} lost half, {r.withdrawn:.0%} withdrawn"
