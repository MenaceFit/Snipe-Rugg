from __future__ import annotations

from decimal import Decimal

from snipe_rugg.decoder.classifier import classify
from snipe_rugg.decoder.constants import USDC_MINT
from snipe_rugg.decoder.models import (
    DecodedTransaction,
    EventType,
    NormalizedActivity,
    NormalizedTrade,
    SolBalanceChange,
    SplBalanceChange,
)
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from tests.helpers import load_fixture

decoder = TransactionDecoder()
WALLET_BUYER = "WalletBuyer1111111111111111111111111111111"
DEV_WALLET = "DevWallet111111111111111111111111111111111"


def test_buy_detected_from_sol_and_token_deltas():
    tx = decoder.decode(load_fixture("tx_buy_pumpswap.json"))
    events = classify(tx, WALLET_BUYER)

    assert len(events) == 1
    trade = events[0]
    assert isinstance(trade, NormalizedTrade)
    assert trade.side is EventType.BUY
    assert trade.token_in == "SOL"
    assert trade.amount_in == Decimal(1)  # the 0.000005 SOL network fee is not part of the price
    assert trade.token_out == "TokenMintXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
    assert trade.amount_out == Decimal(5)
    assert trade.program == "PumpSwap"
    assert trade.confidence == "high"


def test_sell_detected_from_token_and_sol_deltas():
    tx = decoder.decode(load_fixture("tx_sell_pumpswap.json"))
    events = classify(tx, WALLET_BUYER)

    assert len(events) == 1
    trade = events[0]
    assert isinstance(trade, NormalizedTrade)
    assert trade.side is EventType.SELL
    assert trade.token_in == "TokenMintXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
    assert trade.amount_in == Decimal(5)
    assert trade.token_out == "SOL"
    assert trade.amount_out == Decimal("0.342505")  # before the network fee
    assert trade.program == "PumpSwap"


def test_plain_sol_transfer_is_not_a_trade():
    tx = decoder.decode(load_fixture("tx_sol_transfer.json"))
    events = classify(tx, WALLET_BUYER)

    assert len(events) == 1
    activity = events[0]
    assert isinstance(activity, NormalizedActivity)
    assert activity.event_type is EventType.TRANSFER
    assert activity.mint == "SOL"
    assert activity.amount == Decimal("-0.2")
    assert activity.counterparty == "SomeOtherWallet11111111111111111111111111111"


def test_sol_transfer_counterparty_is_populated_from_the_receivers_side_too():
    """Regression test: counterparty used to be silently left None for every
    balance-delta-detected TRANSFER (SOL or SPL), on both the sender's and
    receiver's side - never caught because every prior test built
    NormalizedActivity objects by hand instead of running a real transaction
    through classify(). traders/backfill.py's funder-detection is the first
    real caller that depends on this, and it surfaced the gap immediately."""
    tx = decoder.decode(load_fixture("tx_sol_transfer.json"))
    events = classify(tx, "SomeOtherWallet11111111111111111111111111111")

    assert len(events) == 1
    activity = events[0]
    assert isinstance(activity, NormalizedActivity)
    assert activity.amount == Decimal("0.2")
    assert activity.counterparty == WALLET_BUYER


def test_self_mint_is_not_misclassified_as_a_buy():
    """A wallet minting new tokens to itself pays SOL rent and receives tokens -
    the same balance-delta shape as a BUY - but no DEX was involved, so it must
    not be reported as one."""
    tx = decoder.decode(load_fixture("tx_token_create.json"))
    events = classify(tx, DEV_WALLET)

    assert not any(isinstance(e, NormalizedTrade) for e in events)


def test_token_create_emits_token_create_and_mint_not_a_redundant_transfer():
    tx = decoder.decode(load_fixture("tx_token_create.json"))
    events = classify(tx, DEV_WALLET)

    by_type = {e.event_type: e for e in events if isinstance(e, NormalizedActivity)}
    assert EventType.TOKEN_CREATE in by_type
    assert by_type[EventType.TOKEN_CREATE].mint == "NewMintAccount111111111111111111111111111"

    assert EventType.MINT in by_type
    mint_event = by_type[EventType.MINT]
    assert mint_event.mint == "NewMintAccount111111111111111111111111111"
    assert mint_event.amount == Decimal(1000000)

    # the minted tokens must not also show up as a plain TRANSFER of the same mint
    token_transfers = [
        e for e in events if isinstance(e, NormalizedActivity) and e.event_type is EventType.TRANSFER and e.mint != "SOL"
    ]
    assert token_transfers == []

    # rent for the mint account is reported; rent locked in the wallet's own
    # token account is not, since it still belongs to the wallet
    sol_transfers = [
        e for e in events if isinstance(e, NormalizedActivity) and e.event_type is EventType.TRANSFER and e.mint == "SOL"
    ]
    assert len(sol_transfers) == 1
    assert sol_transfers[0].amount == Decimal("-0.0014")


def test_failed_transaction_yields_no_events():
    raw = load_fixture("tx_buy_pumpswap.json")
    raw["meta"]["err"] = {"InstructionError": [0, "Custom"]}
    tx = decoder.decode(raw)
    assert classify(tx, WALLET_BUYER) == []


def test_unrelated_wallet_yields_no_events():
    tx = decoder.decode(load_fixture("tx_buy_pumpswap.json"))
    assert classify(tx, "SomeUnrelatedWallet11111111111111111111111") == []


RAYDIUM_POOL = "PoolAuthority111111111111111111111111111111"
TOKEN_A, TOKEN_B = "TokenA" + "1" * 38, "TokenB" + "1" * 38


def _tx(*spl: tuple[str, str, int], sol: dict[str, int] | None = None, signer: str = WALLET_BUYER, fee: int = 0):
    """A decoded transaction from (owner, mint, delta) rows with 0-decimal tokens."""
    return DecodedTransaction(
        signature="sig",
        slot=1,
        success=True,
        signer=signer,
        signer_accounts=[signer],
        accounts=[signer],
        programs=["SomeUnknownDexProgram11111111111111111111111"],
        spl_balance_changes=[
            SplBalanceChange(
                account=f"{owner}:{mint}", owner=owner, mint=mint, decimals=0, account_index=i,
                pre_amount=1_000_000, post_amount=1_000_000 + delta,
            )
            for i, (owner, mint, delta) in enumerate(spl)
        ],
        sol_balance_changes=[
            SolBalanceChange(account=account, account_index=i, pre_lamports=10**12, post_lamports=10**12 + delta)
            for i, (account, delta) in enumerate((sol or {}).items())
        ],
        fee_lamports=fee,
    )


def test_a_swap_is_recognised_on_a_dex_nobody_listed():
    tx = _tx(
        (WALLET_BUYER, TOKEN_A, 500), (RAYDIUM_POOL, TOKEN_A, -500), (RAYDIUM_POOL, USDC_MINT, 40), (WALLET_BUYER, USDC_MINT, -40)
    )
    [trade] = classify(tx, WALLET_BUYER)
    assert (trade.side, trade.token_in, trade.confidence) == (EventType.BUY, USDC_MINT, "high")


def test_adding_liquidity_is_not_a_trade():
    tx = _tx(
        (WALLET_BUYER, TOKEN_A, -500), (WALLET_BUYER, USDC_MINT, -40), (RAYDIUM_POOL, TOKEN_A, 500), (RAYDIUM_POOL, USDC_MINT, 40)
    )
    assert [e.event_type for e in classify(tx, WALLET_BUYER)] == [EventType.TRANSFER, EventType.TRANSFER]


def test_swapping_one_unknown_token_for_another_is_a_swap_with_both_sides():
    tx = _tx(
        (WALLET_BUYER, TOKEN_A, -500), (RAYDIUM_POOL, TOKEN_A, 500), (RAYDIUM_POOL, TOKEN_B, -7), (WALLET_BUYER, TOKEN_B, 7)
    )
    [trade] = classify(tx, WALLET_BUYER)
    assert (trade.side, trade.token_in, trade.token_out) == (EventType.SWAP, TOKEN_A, TOKEN_B)
    [focused] = classify(tx, WALLET_BUYER, focus_mint=TOKEN_B)
    assert (focused.side, focused.token_in, focused.token_out) == (EventType.BUY, TOKEN_A, TOKEN_B)


def test_a_tip_next_to_a_stablecoin_payment_is_not_a_second_leg():
    tx = _tx(
        (WALLET_BUYER, TOKEN_A, 500), (RAYDIUM_POOL, TOKEN_A, -500), (RAYDIUM_POOL, USDC_MINT, 40), (WALLET_BUYER, USDC_MINT, -40),
        sol={WALLET_BUYER: -3_000_000}, fee=5_000,
    )
    [trade] = classify(tx, WALLET_BUYER)
    assert (trade.side, trade.token_in, trade.amount_in) == (EventType.BUY, USDC_MINT, Decimal(40))


def test_free_tokens_are_not_a_buy():
    tx = _tx((WALLET_BUYER, TOKEN_A, 500), (RAYDIUM_POOL, TOKEN_A, -900), (RAYDIUM_POOL, USDC_MINT, 40))
    [event] = classify(tx, WALLET_BUYER)
    assert event.event_type is EventType.TRANSFER
