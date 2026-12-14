"""Unit tests for the AML Transaction Monitoring Engine core slices."""

import sqlite3

from aml.db import create_schema, insert_transaction


def test_create_schema_creates_five_core_tables() -> None:
    """Verify create_schema creates all five core SQLite tables."""
    conn = sqlite3.connect(":memory:")
    create_schema(conn)

    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    table_names = {row[0] for row in rows}

    assert table_names == {
        "transactions",
        "quarantined_transactions",
        "cases",
        "alerts",
        "ingest_runs",
    }


def test_insert_transaction_is_idempotent_on_duplicate_tx_id() -> None:
    """Verify duplicate tx_id inserts return False without creating a second row."""
    conn = sqlite3.connect(":memory:")
    create_schema(conn)

    tx = {
        "tx_id": "TX_001",
        "customer_id": "CUST_001",
        "timestamp": "2026-12-14T10:00:00+00:00",
        "tx_type": "cash_deposit",
        "direction": "inbound",
        "amount": 9200.0,
        "country": "US",
        "channel": "branch",
        "counterparty_id": None,
        "raw_json": '{"tx_id": "TX_001"}',
    }

    first_inserted = insert_transaction(conn, tx)
    second_inserted = insert_transaction(conn, tx)
    row_count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    assert first_inserted is True
    assert second_inserted is False
    assert row_count == 1
