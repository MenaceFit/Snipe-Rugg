"""Decoding and classification checked against real mainnet transactions.

The hand-written fixtures all passed while 13 of 19 real transactions crashed
the tracker, so these exist to keep the decoder honest about what the chain
actually looks like: volume bots, disposable wallets, transfer-fee tokens,
rent, tips, and pairs quoted in something other than SOL.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from snipe_rugg.decoder.classifier import classify
from snipe_rugg.decoder.models import EventType, NormalizedTrade
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from snipe_rugg.launchpad.detector import detect_launch
from snipe_rugg.launchpad.instructions import program_instructions
from tests.helpers import load_mainnet

ZOGE = "61ZExsqwkQdbSBDjkPYya4UFHGvCtDCTAzz34iYuf4A4"
ZEC = "A7bdiYdS5GjqGFtxf17ppRHtDKPkkRqbKtR27dxvQXaS"
BURNER = "8iAmRXPWFEWagUuxhxdp4v5BaQcYiAFncojjXZHRochJ"


def _decode(name: str):
    return TransactionDecoder().decode(load_mainnet(name))


def _trades(name: str, wallet: str | None = None, **kwargs) -> list[NormalizedTrade]:
    tx = _decode(name)
    return [e for e in classify(tx, wallet or tx.signer, **kwargs) if isinstance(e, NormalizedTrade)]


def test_sell_against_a_quote_token_that_is_not_a_known_one_is_a_sell():
    [trade] = _trades("sell_for_zec", focus_mint=ZOGE)
    assert trade.side is EventType.SELL
    assert (trade.token_in, trade.token_out) == (ZOGE, ZEC)
    assert trade.amount_in == Decimal("95.464633")
    assert trade.amount_out == Decimal("0.00013966")


def test_small_sol_costs_do_not_hide_the_real_quote_leg():
    """This sell also moved -0.00076 SOL (rent for the ZEC account). Two "quote
    legs" used to make it an ambiguous low-confidence SWAP."""
    [trade] = _trades("sell_for_zec")
    assert trade.side is EventType.SELL
    assert trade.token_out == ZEC


def test_buy_paid_by_one_wallet_and_delivered_to_another_is_attributed_to_the_payer():
    [trade] = _trades("buy_delivered_to_another_wallet", focus_mint=ZOGE)
    assert trade.wallet == BURNER
    assert trade.side is EventType.BUY
    assert (trade.token_in, trade.token_out) == (ZEC, ZOGE)
    assert trade.amount_out == Decimal("20.4632")  # what arrived, after the token's own transfer fee
    assert trade.delivered_to is not None and trade.delivered_to.startswith("BpV7tyqG")


def test_moving_funds_between_own_wallets_is_not_a_trade():
    """A custom program is involved, but no pool gave one asset for another."""
    assert _trades("sweep_between_own_wallets") == []


def test_plain_token_transfer_is_not_a_trade():
    assert _trades("token_transfer") == []


def test_version_1_transactions_decode():
    tx = _decode("version_1")
    assert tx.success
    assert tx.signer == "Rayryur66i8XWs5KEywdGFZeUfz1RZT73YQfJzK6NpC"


def test_a_graduation_is_not_reported_as_a_new_launch():
    """MigrateV2 creates the PumpSwap pool's LP mint, which looks like a token
    creation if you only look for initializeMint."""
    assert detect_launch(_decode("pumpfun_graduation")) is None


def test_program_instructions_reads_the_call_stack_from_logs():
    names = [name for _, name in program_instructions(_decode("pumpfun_graduation").log_messages)]
    assert "MigrateV2" in names and "CreatePool" in names


@pytest.mark.parametrize("row", [r for r in load_mainnet("pumpfun_logs") if r.get("expected")])
def test_real_launch_logs_are_recognised(row):
    from snipe_rugg.decoder.constants import PUMP_FUN_PROGRAM

    assert (PUMP_FUN_PROGRAM, row["expected"]) in program_instructions(row["logs"])


def test_one_created_account_is_reported_once():
    """createAccount (system) + initializeAccount3 (token) are two instructions
    for the same new account."""
    tx = _decode("sell_for_zec")
    created = [e for e in classify(tx, tx.signer) if getattr(e, "event_type", None) is EventType.ACCOUNT_CREATE]
    assert [e.mint for e in created] == [ZEC]
