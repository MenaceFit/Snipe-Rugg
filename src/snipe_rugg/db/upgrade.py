"""In-place upgrades for databases created by an earlier release.

`create_all()` adds missing tables but never touches an existing one, so a table
whose shape changed needs an explicit step here. Each step checks the current
shape first, which makes running them on every startup safe.
"""
from __future__ import annotations

from sqlalchemy import Connection, inspect, text

_NUMBERED = (
    "SELECT id, row_number() OVER (PARTITION BY signature, wallet_address ORDER BY created_at, id) - 1 AS n"
    " FROM wallet_activity"
)


def upgrade_schema(connection: Connection) -> None:
    """Call before `create_all()`."""
    inspector = inspect(connection)
    if inspector.has_table("wallet_activity"):
        columns = {column["name"] for column in inspector.get_columns("wallet_activity")}
        if "ordinal" not in columns:
            _number_wallet_activity(connection)


def _number_wallet_activity(connection: Connection) -> None:
    """One transaction can hold several events of the same type for the same
    wallet; the old unique constraint on (signature, wallet, event_type) made the
    whole transaction fail to save. Rows are now numbered within a transaction."""
    connection.execute(text("ALTER TABLE wallet_activity ADD COLUMN ordinal INTEGER NOT NULL DEFAULT 0"))
    connection.execute(
        text(
            f"WITH numbered AS ({_NUMBERED}) UPDATE wallet_activity SET ordinal = numbered.n"
            " FROM numbered WHERE numbered.id = wallet_activity.id"
        )
    )
    if connection.dialect.name == "sqlite":
        _rebuild_sqlite_table(connection, "wallet_activity")
        return
    connection.execute(
        text("ALTER TABLE wallet_activity DROP CONSTRAINT IF EXISTS uq_activity_signature_wallet_type")
    )
    connection.execute(
        text(
            "ALTER TABLE wallet_activity ADD CONSTRAINT uq_activity_signature_wallet_ordinal"
            " UNIQUE (signature, wallet_address, ordinal)"
        )
    )


def _rebuild_sqlite_table(connection: Connection, name: str) -> None:
    """SQLite can't drop a constraint: recreate the table and copy the rows."""
    from snipe_rugg.db.base import Base

    table = Base.metadata.tables[name]
    for index in inspect(connection).get_indexes(name):
        if index["name"] and not index["name"].startswith("sqlite_"):
            connection.execute(text(f'DROP INDEX "{index["name"]}"'))
    connection.execute(text(f"ALTER TABLE {name} RENAME TO {name}_old"))
    table.create(connection)
    columns = ", ".join(column.name for column in table.columns)
    connection.execute(text(f"INSERT INTO {name} ({columns}) SELECT {columns} FROM {name}_old"))
    connection.execute(text(f"DROP TABLE {name}_old"))
