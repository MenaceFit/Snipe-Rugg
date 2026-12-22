"""DecodedTransaction + a subject wallet -> business-level events (spec section 9).

Trade detection (BUY/SELL/SWAP) is balance-delta based and *pool-anchored*: a
swap is a transaction where some non-signing account gave one asset and took
another. That test needs no per-DEX knowledge, and it is what separates a real
trade from the look-alikes that real transactions are full of: sweeps between
someone's own wallets through a custom program, rent, tips, airdrops, liquidity
being added or removed.

Spending a quote asset (SOL, stablecoins, majors) to receive another token is a
BUY, the reverse a SELL. A swap between two non-quote tokens is a SWAP, unless
the caller says which mint it is asking about (`focus_mint`), in which case that
mint is the subject and whatever was exchanged for it is the quote. A shape that
doesn't clearly fit becomes a low-confidence SWAP rather than a forced BUY/SELL
(spec section 62's "never a single-signal verdict").

Any of the wallet's balance movement not claimed by the trade is reported
separately as TRANSFER, so nothing silently disappears. MINT/BURN/APPROVAL/
TOKEN_CREATE/ACCOUNT_CREATE/ACCOUNT_CLOSE/STAKE/UNSTAKE come from the RPC's own
parsed System/Token/Stake instructions.

LIQUIDITY_ADD/LIQUIDITY_REMOVE are not emitted: both sides moving the same way
is recognised as "not a swap" and reported as the TRANSFERs it consists of.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from snipe_rugg.decoder.constants import QUOTE_MINTS, dex_label, has_external_program
from snipe_rugg.decoder.models import (
    DecodedTransaction,
    EventType,
    NormalizedActivity,
    NormalizedTrade,
)

# Below this, a SOL movement is rounding or priority-fee noise, not a payment:
# keeps "received a token, paid nothing for it" from registering as a dust BUY.
DUST_SOL = Decimal("0.0001")

# A SOL movement this small *alongside* a real quote leg is a cost of the trade
# (tip, trading-bot fee, rent for someone else's account), not a second leg.
SOL_COST_CEILING = Decimal("0.05")

SOL = "SOL"

Event = NormalizedTrade | NormalizedActivity
Deltas = dict[str, dict[str, Decimal]]


def classify(tx: DecodedTransaction, wallet: str, *, focus_mint: str | None = None) -> list[Event]:
    events: list[Event] = []
    if not tx.success:
        return events

    deltas = tx.asset_deltas()
    trade = _classify_trade(tx, wallet, deltas, focus_mint)
    consumed: set[str] = set()
    if trade is not None:
        events.append(trade)
        consumed |= {asset for asset in (trade.token_in, trade.token_out) if asset}
        if abs(deltas.get(wallet, {}).get(SOL, Decimal(0))) <= SOL_COST_CEILING:
            consumed.add(SOL)

    # Instruction-based activities (MINT/BURN/...) run before the balance-transfer
    # fallback so a mint/burn's own balance movement isn't *also* reported as a
    # generic TRANSFER of the same mint.
    instruction_activities = _classify_instruction_activities(tx, wallet)
    events.extend(instruction_activities)
    consumed |= {
        a.mint for a in instruction_activities if a.event_type in (EventType.MINT, EventType.BURN) and a.mint
    }

    events.extend(_classify_balance_transfers(tx, wallet, deltas, consumed))
    return events


def _classify_trade(
    tx: DecodedTransaction, wallet: str, deltas: Deltas, focus_mint: str | None
) -> NormalizedTrade | None:
    if not has_external_program(tx.programs):
        # No DEX/AMM/aggregator was invoked, so this can't be a trade - e.g.
        # minting tokens to yourself pays SOL rent and receives tokens, which is
        # the same balance-delta shape as a BUY but isn't one.
        return None

    pools = _pools(tx, wallet, deltas)
    if not pools and dex_label(tx.programs) is None:
        return None

    def is_base(asset: str) -> bool:
        if focus_mint is not None:
            return asset == focus_mint
        return asset != SOL and asset not in QUOTE_MINTS

    mine = {a: v for a, v in deltas.get(wallet, {}).items() if a != SOL or abs(v) > DUST_SOL}
    base = {a: v for a, v in mine.items() if is_base(a)}
    quote = {a: v for a, v in mine.items() if not is_base(a)}

    if not base:
        return _bought_for_another_wallet(tx, wallet, deltas, pools, quote, is_base)

    if len(base) == 1:
        [(mint, amount)] = base.items()
        opposite = {a: v for a, v in quote.items() if v * amount < 0}
        if not opposite:
            return None  # paid nothing (airdrop), or both sides moved together (liquidity)
        leg = _single_quote_leg(opposite)
        if leg is None:
            return _ambiguous_swap(tx, wallet, mint, amount, opposite)
        return _trade(tx, wallet, base=(mint, amount), quote=leg, confidence="high")

    if len(base) == 2 and focus_mint is None:
        (sold, sold_amount), (bought, bought_amount) = sorted(base.items(), key=lambda item: item[1])
        if sold_amount < 0 < bought_amount:
            return _build(tx, wallet, EventType.SWAP, (sold, -sold_amount), (bought, bought_amount), "medium")

    largest = max(base.items(), key=lambda item: abs(item[1]))
    opposite = {a: v for a, v in {**base, **quote}.items() if v * largest[1] < 0}
    return _ambiguous_swap(tx, wallet, *largest, opposite) if opposite else None


def _pools(tx: DecodedTransaction, wallet: str, deltas: Deltas) -> set[str]:
    """Accounts that gave one asset and took another without signing: the only
    party that behaves like that in a swap is the pool (or bonding curve)."""
    pools = set()
    for owner, assets in deltas.items():
        if owner == wallet or owner in tx.signers:
            continue
        moved = [v for a, v in assets.items() if a != SOL or abs(v) > DUST_SOL]
        if any(v > 0 for v in moved) and any(v < 0 for v in moved):
            pools.add(owner)
    return pools


def _single_quote_leg(legs: dict[str, Decimal]) -> tuple[str, Decimal] | None:
    """The one asset exchanged for the token, or None if several plausibly were."""
    tokens = [(a, v) for a, v in legs.items() if a != SOL]
    if not tokens:
        return (SOL, legs[SOL]) if SOL in legs else None
    if len(tokens) > 1 or abs(legs.get(SOL, Decimal(0))) > SOL_COST_CEILING:
        return None
    return tokens[0]


def _bought_for_another_wallet(
    tx: DecodedTransaction, wallet: str, deltas: Deltas, pools: set[str], quote: dict[str, Decimal], is_base: Any
) -> NormalizedTrade | None:
    """`wallet` signed and paid, but the pool's tokens landed in someone else's
    account. Common with volume bots and disposable buying wallets."""
    if wallet not in tx.signers:
        return None
    leg = _single_quote_leg({a: v for a, v in quote.items() if v < 0})
    given = {a for owner in pools for a, v in deltas[owner].items() if v < 0 and is_base(a)}
    if leg is None or len(given) != 1:
        return None
    [mint] = given
    receivers = [(o, assets[mint]) for o, assets in deltas.items() if o not in pools and assets.get(mint, 0) > 0]
    if len(receivers) != 1:
        return None
    receiver, amount = receivers[0]
    trade = _trade(tx, wallet, base=(mint, amount), quote=leg, confidence="high")
    return trade.model_copy(update={"delivered_to": receiver})


def _trade(
    tx: DecodedTransaction, wallet: str, *, base: tuple[str, Decimal], quote: tuple[str, Decimal], confidence: str
) -> NormalizedTrade:
    (mint, amount), (quote_asset, quote_amount) = base, quote
    if amount > 0:
        return _build(tx, wallet, EventType.BUY, (quote_asset, abs(quote_amount)), (mint, amount), confidence)
    return _build(tx, wallet, EventType.SELL, (mint, -amount), (quote_asset, abs(quote_amount)), confidence)


def _ambiguous_swap(
    tx: DecodedTransaction, wallet: str, mint: str, amount: Decimal, opposite: dict[str, Decimal]
) -> NormalizedTrade:
    other, other_amount = max(opposite.items(), key=lambda item: abs(item[1]))
    paid, received = ((other, abs(other_amount)), (mint, amount)) if amount > 0 else ((mint, -amount), (other, other_amount))
    return _build(tx, wallet, EventType.SWAP, paid, received, "low")


def _build(
    tx: DecodedTransaction,
    wallet: str,
    side: EventType,
    paid: tuple[str, Decimal],
    received: tuple[str, Decimal],
    confidence: str,
) -> NormalizedTrade:
    return NormalizedTrade(
        wallet=wallet,
        token_in=paid[0],
        token_out=received[0],
        amount_in=paid[1],
        amount_out=received[1],
        side=side,
        program=dex_label(tx.programs),
        slot=tx.slot,
        block_time=tx.block_time,
        signature=tx.signature,
        confidence=confidence,
    )


def _classify_balance_transfers(
    tx: DecodedTransaction, wallet: str, deltas: Deltas, consumed: set[str]
) -> list[NormalizedActivity]:
    return [
        _activity(
            tx,
            wallet,
            EventType.TRANSFER,
            mint=asset,
            amount=amount,
            counterparty=_find_transfer_counterparty(tx, wallet, mint=asset),
        )
        for asset, amount in deltas.get(wallet, {}).items()
        if asset not in consumed and (asset != SOL or abs(amount) > DUST_SOL)
    ]


def _account_owner(tx: DecodedTransaction, account: str | None) -> str | None:
    if account is None:
        return None
    for change in tx.spl_balance_changes:
        if change.account == account:
            return change.owner
    return None


def _find_transfer_counterparty(tx: DecodedTransaction, wallet: str, *, mint: str) -> str | None:
    """The other side of a balance-delta-detected transfer, read from the
    RPC's own already-parsed transfer instruction(s) rather than inferred
    from deltas alone (see "Why balance deltas" in ARCHITECTURE.md — this is
    the same "read what's already parsed" idea, applied to counterparty
    resolution). Returns None, not a guess, when no single parsed
    instruction explains the movement (e.g. a complex multi-hop transaction)
    — found via testing traders/backfill.py, which is the first caller to
    actually depend on this field being populated from a real transaction
    rather than a hand-built test fixture."""
    for instr in tx.all_instructions():
        parsed = instr.get("parsed")
        if not isinstance(parsed, dict):
            continue
        program, itype = instr.get("program"), parsed.get("type")
        info = parsed.get("info") or {}

        if mint == "SOL" and program == "system" and itype in ("transfer", "transferWithSeed"):
            source, destination = info.get("source"), info.get("destination")
            if wallet == source:
                return destination
            if wallet == destination:
                return source
        elif mint != "SOL" and program in ("spl-token", "spl-token-2022") and itype in ("transfer", "transferChecked"):
            source_owner = _account_owner(tx, info.get("source"))
            dest_owner = _account_owner(tx, info.get("destination"))
            if wallet == source_owner:
                return dest_owner
            if wallet == dest_owner:
                return source_owner
    return None


def _classify_instruction_activities(tx: DecodedTransaction, wallet: str) -> list[NormalizedActivity]:
    events: list[NormalizedActivity] = []
    for instr in tx.all_instructions():
        parsed = instr.get("parsed")
        if not isinstance(parsed, dict):
            continue
        itype = parsed.get("type")
        info = parsed.get("info") or {}
        program = instr.get("program")

        if program in ("spl-token", "spl-token-2022"):
            events.extend(_classify_token_instruction(tx, wallet, itype, info))
        elif program == "system" and itype == "createAccount":
            new_account, source = info.get("newAccount"), info.get("source")
            if wallet in (new_account, source):
                events.append(
                    _activity(tx, wallet, EventType.ACCOUNT_CREATE, counterparty=new_account, details={"funded_by": source})
                )
        elif program == "stake":
            events.extend(_classify_stake_instruction(tx, wallet, itype, info))

    # A new token account takes two instructions (system createAccount, then the
    # token program's initializeAccount); keep the one that says which mint.
    token_accounts = {e.counterparty for e in events if e.event_type is EventType.ACCOUNT_CREATE and e.mint}
    return [
        e
        for e in events
        if not (e.event_type is EventType.ACCOUNT_CREATE and e.mint is None and e.counterparty in token_accounts)
    ]


def _classify_token_instruction(
    tx: DecodedTransaction, wallet: str, itype: str | None, info: dict[str, Any]
) -> list[NormalizedActivity]:
    amount = _decimal_amount(info)

    if itype in ("mintTo", "mintToChecked") and info.get("mintAuthority") == wallet:
        return [_activity(tx, wallet, EventType.MINT, mint=info.get("mint"), amount=amount)]
    if itype in ("burn", "burnChecked") and info.get("authority") == wallet:
        return [_activity(tx, wallet, EventType.BURN, mint=info.get("mint"), amount=amount)]
    if itype in ("approve", "approveChecked") and info.get("owner") == wallet:
        return [_activity(tx, wallet, EventType.APPROVAL, mint=info.get("mint"), amount=amount, counterparty=info.get("delegate"))]
    if itype in ("initializeMint", "initializeMint2") and info.get("mintAuthority") == wallet:
        return [_activity(tx, wallet, EventType.TOKEN_CREATE, mint=info.get("mint"))]
    if itype in ("initializeAccount", "initializeAccount2", "initializeAccount3") and info.get("owner") == wallet:
        return [_activity(tx, wallet, EventType.ACCOUNT_CREATE, mint=info.get("mint"), counterparty=info.get("account"))]
    if itype == "closeAccount" and info.get("owner") == wallet:
        return [_activity(tx, wallet, EventType.ACCOUNT_CLOSE, counterparty=info.get("account"))]
    return []


def _classify_stake_instruction(
    tx: DecodedTransaction, wallet: str, itype: str | None, info: dict[str, Any]
) -> list[NormalizedActivity]:
    if itype == "delegate" and info.get("stakeAuthority") == wallet:
        return [_activity(tx, wallet, EventType.STAKE, counterparty=info.get("voteAccount"))]
    if itype == "deactivate" and info.get("stakeAuthority") == wallet:
        return [_activity(tx, wallet, EventType.UNSTAKE)]
    return []


def _decimal_amount(info: dict[str, Any]) -> Decimal | None:
    token_amount = info.get("tokenAmount")
    if isinstance(token_amount, dict) and token_amount.get("amount") is not None:
        return Decimal(token_amount["amount"]) / (Decimal(10) ** token_amount.get("decimals", 0))
    if info.get("amount") is not None:
        return Decimal(info["amount"])
    return None


def _activity(
    tx: DecodedTransaction,
    wallet: str,
    event_type: EventType,
    *,
    mint: str | None = None,
    amount: Decimal | None = None,
    counterparty: str | None = None,
    details: dict[str, Any] | None = None,
) -> NormalizedActivity:
    return NormalizedActivity(
        wallet=wallet,
        event_type=event_type,
        mint=mint,
        amount=amount,
        counterparty=counterparty,
        slot=tx.slot,
        block_time=tx.block_time,
        signature=tx.signature,
        details=details or {},
    )
