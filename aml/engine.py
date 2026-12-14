"""Coordinate AML transaction ingestion, quarantine, and batch run tracking.

Provides AMLEngine with thread-safe SQLite access via RLock.
"""

from datetime import datetime, timedelta, timezone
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

    def compute_aggregate(self, tx: dict[str, Any], agg_def: dict[str, Any]) -> tuple[float, list[str]]:
        """Compute one rolling-window aggregate metric and its contributing transaction IDs.

        Queries [T - window_days, T] inclusive for the transaction customer using parameterized SQL filters.
        """
        with self.lock:
            # 1. Compute inclusive UTC [T - window_days, T] bounds from the transaction timestamp.
            end_dt = datetime.fromisoformat(tx["timestamp"])
            start_dt = end_dt - timedelta(days=float(agg_def["window_days"]))
            start_iso = start_dt.astimezone(timezone.utc).isoformat()
            end_iso = end_dt.astimezone(timezone.utc).isoformat()

            # 2. Build parameterized SQL filters so aggregate thresholds match rule definitions safely.
            clauses = ["customer_id = ?", "timestamp >= ?", "timestamp <= ?"]
            params: list[Any] = [tx["customer_id"], start_iso, end_iso]
            for field in ("tx_type", "direction", "channel", "country"):
                if agg_def.get(field) is not None:
                    clauses.append(f"{field} = ?")
                    params.append(agg_def[field])
            if agg_def.get("min_amount") is not None:
                clauses.append("amount >= ?")
                params.append(float(agg_def["min_amount"]))
            if agg_def.get("max_amount") is not None:
                # Use strict < for max_amount so exact $10,000 CTR-reported deposits are excluded from structuring.
                clauses.append("amount < ?")
                params.append(float(agg_def["max_amount"]))

            sql = (
                "SELECT tx_id, amount FROM transactions "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY timestamp ASC, tx_id ASC"
            )
            rows = self.conn.execute(sql, params).fetchall()
            contributing_ids = [row["tx_id"] for row in rows]
            matching_sum = float(sum(row["amount"] for row in rows))

            # 3. Compute the requested metric with a zero-denominator guard for ratio aggregates.
            metric = agg_def["metric"]
            if metric == "count":
                return float(len(rows)), contributing_ids
            if metric == "sum":
                return matching_sum, contributing_ids

            total_row = self.conn.execute(
                """SELECT COALESCE(SUM(amount), 0.0) AS total_amount
                   FROM transactions
                   WHERE customer_id = ? AND timestamp >= ? AND timestamp <= ?""",
                (tx["customer_id"], start_iso, end_iso),
            ).fetchone()
            total_amount = float(total_row["total_amount"])
            # Return 0.0 when total window volume is zero so ratio aggregates never raise ZeroDivisionError.
            ratio_value = matching_sum / total_amount if total_amount > 0 else 0.0
            return ratio_value, contributing_ids

    def close(self) -> None:
        """Close the underlying SQLite connection safely under the engine lock."""
        with self.lock:
            self.conn.close()
