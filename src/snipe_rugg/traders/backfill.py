"""Bounded-window historical backfill for the top-trader / insider feature.

Reuses decoder/transaction_decoder.py and decoder/classifier.py exactly as
they already exist — no new decoding logic. The only new idea is *who* to
classify a transaction for: everywhere else in this codebase, that's a
wallet the user is already tracking (`classify(tx, tracked_address)`); here
it's the transaction's own signer, since the whole point is discovering
wallets nobody added yet by watching a *token* instead of a *wallet*.

Bounded, not "all time": per the scope agreed for this feature, this
fetches at most `limit` recent signatures per address (not a full historical
backfill) via `getSignaturesForAddress`, then decodes each transaction
concurrently (paced by the RPC client itself — see providers/rpc_http.py). A wallet's true all-time history is not computed
anywhere in this codebase; every report built from this data says "over the
last N observed transactions," never "all-time."
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from snipe_rugg.decoder.classifier import classify
from snipe_rugg.decoder.models import EventType, NormalizedActivity, NormalizedTrade
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from snipe_rugg.providers.base import TransactionProvider

logger = logging.getLogger(__name__)

DEFAULT_MINT_BACKFILL_LIMIT = 300
FIRST_TRANSACTIONS = 12  # enough to cover how a wallet was first funded
SIGNATURE_PAGE = 1000  # the most one getSignaturesForAddress call returns
HUB_WINDOW_SECONDS = 24 * 3600


async def fetch_transactions(rpc: TransactionProvider, signatures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ok_signatures = [entry["signature"] for entry in signatures if entry.get("err") is None and entry.get("signature")]

    async def _fetch(signature: str) -> dict[str, Any] | None:
        try:
            return await rpc.get_transaction(signature)
        except Exception:
            logger.exception("backfill_get_transaction_failed", extra={"fields": {"signature": signature}})
            return None

    results = await asyncio.gather(*(_fetch(sig) for sig in ok_signatures))
    return [raw for raw in results if raw is not None]


async def backfill_mint_trades(
    rpc: TransactionProvider, mint: str, *, limit: int = DEFAULT_MINT_BACKFILL_LIMIT
) -> list[NormalizedTrade]:
    """Every trade of `mint` within the last `limit` signatures observed for its
    own mint account, attributed to each transaction's own signer, oldest first —
    this is what makes "top traders of a token nobody explicitly tracks" possible
    at all."""
    signatures = await rpc.get_signatures_for_address(mint, limit=limit)
    # Newest first as received, also within one slot; the order matters because a
    # sell can only be priced against buys that came before it.
    raw_transactions = await fetch_transactions(rpc, signatures[::-1])

    decoder = TransactionDecoder()
    trades: list[NormalizedTrade] = []
    for raw in raw_transactions:
        decoded = decoder.decode(raw)
        if decoded.signer is None:
            continue
        for event in classify(decoded, decoded.signer, focus_mint=mint):
            if isinstance(event, NormalizedTrade) and mint in (event.token_in, event.token_out):
                trades.append(event)
    return trades


async def is_hub(rpc: TransactionProvider, address: str) -> bool:
    """An exchange or service wallet: at least a full page of transactions within
    a day. Sharing one says nothing about two wallets having the same owner."""
    signatures = await rpc.get_signatures_for_address(address, limit=SIGNATURE_PAGE)
    times = [entry["blockTime"] for entry in signatures if entry.get("blockTime")]
    return len(signatures) >= SIGNATURE_PAGE and bool(times) and max(times) - min(times) < HUB_WINDOW_SECONDS


async def backfill_wallet_funders(
    rpc: TransactionProvider, wallet: str, *, first: int = FIRST_TRANSACTIONS
) -> set[str]:
    """Addresses that sent SOL to `wallet` in the oldest transactions one page of
    history reaches: a wallet is funded before it trades. traders/insiders.py
    correlates these against the token's creator and the other top traders."""
    signatures = await rpc.get_signatures_for_address(wallet, limit=SIGNATURE_PAGE)
    raw_transactions = await fetch_transactions(rpc, signatures[-first:])

    decoder = TransactionDecoder()
    funders: set[str] = set()
    for raw in raw_transactions:
        decoded = decoder.decode(raw)
        for event in classify(decoded, wallet):
            if not isinstance(event, NormalizedActivity) or event.event_type is not EventType.TRANSFER:
                continue
            if event.mint == "SOL" and event.amount is not None and event.amount > 0 and event.counterparty:
                funders.add(event.counterparty)
    return funders
