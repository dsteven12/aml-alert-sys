"""Coordinate AML transaction ingestion, quarantine, and batch run tracking.

Provides AMLEngine with thread-safe SQLite access via RLock.
"""

from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Any

from aml.db import (
    create_schema,
    get_connection,
    insert_transaction,
    quarantine_transaction,
    record_ingest_run,
)
from aml.normalize import normalize_transaction


def _utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format (+00:00)."""
    return datetime.now(timezone.utc).isoformat()


class AMLEngine:
    """Manage AML database state, batch ingestion, and thread-safe operations."""

    def __init__(self, db_path: str | Path = "aml.db", rules_path: str | Path | None = None) -> None:
        """Initialize the engine connection, SQLite schema, and reentrant lock.

        Stores db_path and optional rules_path, opens SQLite, and creates the five core tables.
        """
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else db_path
        self.rules_path = Path(rules_path) if rules_path is not None else None
        # Serialize all SQLite reads and writes with one RLock so FastAPI threads do not interleave transactions.
        self.lock = threading.RLock()
        self.conn = get_connection(db_path)
        create_schema(self.conn)

    def ingest(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        """Validate, store, and track a batch of raw transaction records.

        Quarantines malformed rows without halting valid rows, skips duplicate tx_id values, and logs an ingest_run.
        """
        with self.lock:
            inserted = 0
            duplicates_skipped = 0
            quarantined = 0
            now_iso = _utc_now_iso()

            # 1. Normalize each row and route invalid payloads to quarantine without stopping the batch.
            for row in rows:
                try:
                    normalized = normalize_transaction(row)
                except (ValueError, TypeError) as exc:
                    quarantine_transaction(self.conn, row, str(exc), now_iso)
                    quarantined += 1
                    continue

                # 2. Insert valid normalized rows idempotently so batch replays do not duplicate transactions.
                if insert_transaction(self.conn, normalized):
                    inserted += 1
                else:
                    duplicates_skipped += 1

            # 3. Record batch summary metrics and commit the entire ingest unit atomically.
            record_ingest_run(
                self.conn,
                total_rows=len(rows),
                inserted=inserted,
                duplicates_skipped=duplicates_skipped,
                quarantined=quarantined,
                alerts_created=0,
                cases_opened=0,
                created_at=now_iso,
            )
            self.conn.commit()

            return {
                "total_rows": len(rows),
                "inserted": inserted,
                "duplicates_skipped": duplicates_skipped,
                "quarantined": quarantined,
                "alerts_created": 0,
                "cases_opened": 0,
            }

    def close(self) -> None:
        """Close the underlying SQLite connection safely under the engine lock."""
        with self.lock:
            self.conn.close()
