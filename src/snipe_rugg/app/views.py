"""What the radar found, as plain values for the page. Names chosen by strangers are
cleaned here, and shown as text only there."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from snipe_rugg.app.french import french
from snipe_rugg.chains.footprint import Presence
from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.radar_models import RadarHit, RadarRunner
from snipe_rugg.radar.hot import Ranking
from snipe_rugg.radar.outcomes import Results, results_of, summarize
from snipe_rugg.radar.safety import Safety
from snipe_rugg.radar.scan import Scan
from snipe_rugg.radar.store import AlertRecord, Followed, WalletReport
from snipe_rugg.radar.text import label
from snipe_rugg.radar.validate import Validation

if TYPE_CHECKING:
    from snipe_rugg.app.control import Job


def links(chain: Chain | None, token: str) -> list[dict[str, str]]:
    if chain is None:
        return []
    pages = [("Graphique", chain.token_url(token)), ("Explorateur", chain.address_url(token))]
    return [{"name": name, "url": url} for name, url in pages if url and url.startswith("https://")]


def job(work: Job) -> dict[str, Any]:
    return {
        "id": work.id, "kind": work.kind, "chain": work.chain, "state": work.state, "started": work.started,
        "ended": work.ended, "steps": list(work.steps)[-12:], "result": work.result, "error": work.error,
    }


def facts(known: Mapping[str, Any]) -> dict[str, Any]:
    checked = known.get("safety")
    if not checked:
        return dict(known)
    return {**known, "safety": {**checked, "checks": [{**c, "detail": french(c["detail"])} for c in checked["checks"]]}}


def ranking(found: Ranking) -> dict[str, Any]:
    return {
        "heats": [
            {
                "chain": heat.chain.key, "name": heat.chain.name, "swaps_per_hour": heat.swaps_per_hour, "momentum": heat.momentum,
                "usd_per_day": heat.usd_per_day, "new_tokens": heat.new_tokens,
                "movers": [{"symbol": label(info.symbol), "climb": climb} for info, climb in heat.movers[:3]], "taking_off": len(heat.movers),
            }
            for heat in found.heats[:40]
        ],
        "silent": len(found.silent),
        "unreachable": len(found.unreachable),
    }


def scan(chain: Chain, found: Scan) -> dict[str, Any]:
    hunt = found.hunt
    return {
        "chain": chain.key, "name": chain.name, "runners": len(hunt.runners), "early_buyers": found.early_buyers, "seconds": found.seconds,
        "days": (hunt.tape.end.timestamp - hunt.tape.start.timestamp) / 86400,
        "best": [{"symbol": label(r.token.symbol), "climb": r.multiple} for r in hunt.runners[:5]],
        "withdrawn": [{"symbol": label(r.token.symbol), "climb": r.multiple} for r in hunt.withdrawn[:12]],
        "withdrawn_count": len(hunt.withdrawn),
        "records_missing": bool(found.records_problem),
    }


def _results(r: Results) -> dict[str, Any]:
    return {
        "kind": r.kind.value if r.kind else None, "tokens": r.tokens, "median": r.median, "best": r.best,
        "x2": r.reached[2], "x5": r.reached[5], "lost_half": r.lost_half, "withdrawn": r.withdrawn,
    }


def validation(chain: Chain, result: Validation) -> dict[str, Any]:
    def group(which: Any) -> dict[str, Any]:
        measured = [follow_up for _, follow_up in which.signals]
        return {"wallets": len(which.wallets), "results": _results(results_of(None, measured)) if measured else None}

    return {
        "chain": chain.key, "name": chain.name, "cut": result.cut, "end": result.end, "luck": result.luck,
        "unmeasured": result.unmeasured, "chosen": group(result.chosen), "others": group(result.others),
    }


def runner(row: RadarRunner, registry: Registry) -> dict[str, Any]:
    chain = registry.get(row.chain_id)
    return {
        "token": row.token, "symbol": label(row.symbol), "name": label(row.name), "chain": row.chain,
        "chain_name": chain.name if chain else row.chain, "climb": row.multiple, "now_vs_peak": row.now_vs_peak,
        "born_at": row.born_at.timestamp() if row.born_at else None, "peak_at": row.peak_at.timestamp(),
        "peak_value_usd": row.peak_value_usd, "volume_usd": row.volume_usd, "buyers": row.buyers, "links": links(chain, row.token),
    }


def buyer(hit: RadarHit, followed: Mapping[str, Followed]) -> dict[str, Any]:
    known = followed.get(hit.wallet)
    return {
        "wallet": hit.wallet, "name": known.name if known else None, "followed": known is not None, "rank": hit.rank,
        "bought_at": hit.bought_at.timestamp(), "cost_usd": hit.cost_usd, "climb": hit.multiple, "after": hit.seconds_after_first_trade,
    }


def wallet(known: WalletReport) -> dict[str, Any]:
    return {
        "wallet": known.wallet, "name": known.name, "followed": known.followed, "score": known.score, "parts": dict(known.grade.parts),
        "runners": len(known.hits), "best": max((hit.multiple for hit in known.hits), default=None), "wins": known.wins,
        "losses": known.losses, "bought": known.tokens_bought, "profit_usd": known.profit_usd, "chains": known.chains,
        "labels": known.labels, "linked": len(known.linked), "too_busy": known.too_busy,
    }


def people(reports: Sequence[WalletReport]) -> list[dict[str, Any]]:
    """One line per person: wallets linked to one already listed are only counted."""
    told: set[str] = set()
    lines = []
    for known in reports:
        if known.wallet not in told:
            told.update(known.linked)
            lines.append(wallet(known))
    return lines


def wallet_in_full(known: WalletReport, registry: Registry) -> dict[str, Any]:
    return wallet(known) | {
        "reasons": [french(reason) for reason in known.reasons],
        "linked_wallets": known.linked[:50],
        "hits": [
            {
                "token": hit.token, "symbol": label(hit.symbol), "chain": hit.chain, "climb": hit.multiple, "copied": hit.copy_multiple,
                "rank": hit.rank, "after": hit.seconds_after_first_trade, "cost_usd": hit.cost_usd, "bought_at": hit.bought_at.timestamp(),
                "links": links(registry.get(hit.chain_id), hit.token),
            }
            for hit in known.hits
        ],
    }


def places(found: Sequence[Presence]) -> list[dict[str, Any]]:
    return [{"chain": p.chain.key, "name": p.chain.name, "transactions": p.transactions} for p in found]


def followed(one: Followed) -> dict[str, Any]:
    return {"wallet": one.wallet, "name": one.name, "manual": one.source == "manual", "added_at": one.added_at.timestamp()}


def outcomes(alerts: Sequence[AlertRecord], registry: Registry) -> dict[str, Any]:
    first: dict[tuple[int, str], AlertRecord] = {}
    agreed: Counter[tuple[int, str]] = Counter()
    for alert in alerts:
        agreed[alert.chain_id, alert.token] = max(agreed[alert.chain_id, alert.token], alert.people)
        if alert.follow_up:
            first.setdefault((alert.chain_id, alert.token), alert)
    return {
        "results": [_results(r) for r in summarize([(a.kind, a.follow_up) for a in alerts if a.follow_up])],
        "tokens": [
            _sequel(alert, registry) | {"people": agreed[token]} for token, alert in list(first.items())[::-1][:200]
        ],
    }


def _sequel(alert: AlertRecord, registry: Registry) -> dict[str, Any]:
    chain, follow_up = registry.get(alert.chain_id), alert.follow_up
    assert follow_up is not None
    return {
        "token": alert.token, "symbol": label(alert.symbol), "chain": alert.chain, "chain_name": chain.name if chain else alert.chain,
        "at": alert.traded_at, "safety": alert.safety, "last": follow_up.last, "peak": follow_up.peak,
        "marks": follow_up.marks, "withdrawn": follow_up.withdrawn, "links": links(chain, alert.token),
    }


def safety(chain: Chain, verdict: Safety) -> dict[str, Any]:
    return {
        "token": verdict.token.address, "symbol": label(verdict.token.symbol), "name": label(verdict.token.name), "chain_name": chain.name,
        "level": verdict.level.value, "links": links(chain, verdict.token.address),
        "checks": [{"name": c.name, "level": c.level.value, "detail": french(c.detail)} for c in verdict.checks],
    }
