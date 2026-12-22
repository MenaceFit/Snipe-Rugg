"""An existing database must keep working (and keep its rows) after an update.

Runs on SQLite by default; set TEST_DATABASE_URL to also exercise a real
PostgreSQL server, which takes a different upgrade path."""
from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.db.repository import WalletRepository
from snipe_rugg.decoder.classifier import classify
from snipe_rugg.decoder.transaction_decoder import TransactionDecoder
from tests.helpers import load_mainnet

# wallet_activity exactly as the previous release created it.
OLD_TABLE = """
CREATE TABLE wallet_activity (
    id VARCHAR(32) NOT NULL PRIMARY KEY, wallet_address VARCHAR(64) NOT NULL, signature VARCHAR(128) NOT NULL,
    event_type VARCHAR(32) NOT NULL, mint VARCHAR(64), amount {numeric}, counterparty VARCHAR(64), details JSON NOT NULL,
    slot INTEGER NOT NULL, block_time {timestamp}, created_at {timestamp} NOT NULL,
    CONSTRAINT uq_activity_signature_wallet_type UNIQUE (signature, wallet_address, event_type)
)"""
OLD_INDEXES = [
    "CREATE INDEX ix_wallet_activity_signature ON wallet_activity (signature)",
    "CREATE INDEX ix_wallet_activity_wallet_address ON wallet_activity (wallet_address)",
]
OLD_ROWS = [("a", "sig1", "TRANSFER", "SOL"), ("b", "sig1", "ACCOUNT_CLOSE", None), ("c", "sig2", "TRANSFER", "SOL")]


@pytest.fixture(params=["sqlite", "postgresql"])
async def old_database(request, tmp_path):
    if request.param == "postgresql":
        url = os.environ.get("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set")
        types = {"numeric": "NUMERIC(38, 18)", "timestamp": "TIMESTAMP WITH TIME ZONE"}
    else:
        url = f"sqlite+aiosqlite:///{tmp_path}/old.db"
        types = {"numeric": "VARCHAR(64)", "timestamp": "DATETIME"}
    engine = create_engine(url)
    async with engine.begin() as conn:
        if request.param == "postgresql":
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await conn.execute(text(OLD_TABLE.format(**types)))
        for statement in OLD_INDEXES:
            await conn.execute(text(statement))
        for row_id, signature, event_type, mint in OLD_ROWS:
            await conn.execute(
                text(
                    "INSERT INTO wallet_activity (id, wallet_address, signature, event_type, mint, details, slot, created_at)"
                    f" VALUES ('{row_id}', 'W', '{signature}', '{event_type}', {repr(mint) if mint else 'NULL'}, '{{}}', 1,"
                    " '2026-01-01 00:00:00')"
                )
            )
    yield engine
    await engine.dispose()


async def test_existing_rows_survive_the_upgrade(old_database):
    await init_models(old_database)
    await init_models(old_database)  # starting the bot twice must not upgrade twice
    async with old_database.connect() as conn:
        rows = (await conn.execute(text("SELECT id, signature, ordinal FROM wallet_activity ORDER BY id"))).all()
    assert [(r[0], r[1]) for r in rows] == [("a", "sig1"), ("b", "sig1"), ("c", "sig2")]
    assert {r[2] for r in rows if r[1] == "sig1"} == {0, 1}


async def test_an_upgraded_database_accepts_repeated_event_types(old_database):
    await init_models(old_database)
    tx = TransactionDecoder().decode(load_mainnet("buy_delivered_to_another_wallet"))
    events = classify(tx, tx.signer)
    async with create_session_factory(old_database)() as session:
        repo = WalletRepository(session)
        assert await repo.record_events(events) == events
        await session.commit()
        assert len(await repo.list_activity_for_wallet(tx.signer)) == len(events) - 1  # one of them is the trade
