"""Coordinate AML transaction ingestion, quarantine, rolling aggregates, and alert generation.

Provides AMLEngine with thread-safe SQLite access via RLock.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
from typing import Any
import uuid

from aml.db import (
    create_schema,
    get_connection,
    insert_alert,
    insert_transaction,
    quarantine_transaction,
    record_ingest_run,
)
from aml.normalize import normalize_transaction
from aml.ruleset import evaluate_rule, load_ruleset, normalize_value

SEVERITY_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
VALID_CASE_STATUSES = ("OPEN", "IN_REVIEW", "CLOSED")
VALID_DISPOSITIONS = ("CLOSED_NO_ACTION", "SAR_ESCALATED")


class CaseNotFound(ValueError):
    """Signal that a requested case_id does not exist in the cases table.

    Subclasses ValueError so engine callers can catch ValueError while REST routes map CaseNotFound to HTTP 404.
    """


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
        self.ruleset: dict[str, Any] | None = None
        self.ruleset_hash: str | None = None
        if self.rules_path is not None:
            self.ruleset, self.ruleset_hash = load_ruleset(self.rules_path)

    def ingest(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        """Validate, store, and track a batch of raw transaction records.

        Quarantines malformed rows without halting valid rows, skips duplicate tx_id values, and logs an ingest_run.
        """
        with self.lock:
            inserted = 0
            duplicates_skipped = 0
            quarantined = 0
            alerts_created = 0
            cases_opened = 0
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
                    # 3. Evaluate enabled rules for newly inserted rows and route alerts into customer cases.
                    if self.ruleset is not None:
                        created_count, opened_count = self._evaluate_transaction(normalized, now_iso)
                        alerts_created += created_count
                        cases_opened += opened_count
                else:
                    duplicates_skipped += 1

            # 4. Record batch summary metrics and commit the entire ingest unit atomically.
            record_ingest_run(
                self.conn,
                total_rows=len(rows),
                inserted=inserted,
                duplicates_skipped=duplicates_skipped,
                quarantined=quarantined,
                alerts_created=alerts_created,
                cases_opened=cases_opened,
                created_at=now_iso,
            )
            self.conn.commit()

            return {
                "total_rows": len(rows),
                "inserted": inserted,
                "duplicates_skipped": duplicates_skipped,
                "quarantined": quarantined,
                "alerts_created": alerts_created,
                "cases_opened": cases_opened,
            }

    def _evaluate_transaction(self, tx: dict[str, Any], now_iso: str) -> tuple[int, int]:
        """Compute rolling aggregates and evaluate every enabled rule for one inserted transaction.

        Captures full condition results in alerts.evidence_json and routes each new alert to a customer case.
        """
        assert self.ruleset is not None and self.ruleset_hash is not None
        aggregates = self.ruleset.get("aggregates", {})

        # 1. Compute all rolling-window aggregates once per transaction for reuse across rules.
        evaluated_metrics: dict[str, float] = {}
        agg_contributing: dict[str, list[str]] = {}
        for agg_name, agg_def in aggregates.items():
            val, tx_ids = self.compute_aggregate(tx, agg_def)
            evaluated_metrics[agg_name] = val
            agg_contributing[agg_name] = tx_ids

        # 2. Evaluate every enabled rule without short-circuiting so evidence records full pass/fail proof.
        context = {**tx, **evaluated_metrics}
        created = 0
        opened = 0
        for rule in self.ruleset.get("rules", []):
            # Skip disabled rules so analysts can toggle rules off in YAML without deleting them.
            if not rule.get("enabled", True):
                continue
            fired, condition_results = evaluate_rule(rule, context)
            if not fired:
                continue

            # 3. Build and store an idempotent alert, then attach it to an active or new customer case.
            contributing_ids = self._collect_contributing_ids(rule, agg_contributing, tx["tx_id"])
            alert_record = self._build_alert_record(
                rule=rule,
                tx=tx,
                condition_results=condition_results,
                aggregates=aggregates,
                evaluated_metrics=evaluated_metrics,
                contributing_ids=contributing_ids,
                now_iso=now_iso,
            )
            if insert_alert(self.conn, alert_record):
                created += 1
                case_id, is_new_case = self._route_alert_to_case(
                    tx["customer_id"], rule["severity"], now_iso
                )
                self.conn.execute(
                    "UPDATE alerts SET case_id = ? WHERE alert_id = ?",
                    (case_id, alert_record["alert_id"]),
                )
                if is_new_case:
                    opened += 1
        return created, opened

    def _route_alert_to_case(self, customer_id: str, severity: str, now_iso: str) -> tuple[str, bool]:
        """Attach an alert to an active customer case or open a fresh case without reopening CLOSED ones.

        Escalates the existing case severity when the new alert ranks higher in SEVERITY_RANK.
        """
        # Filter strictly to OPEN/IN_REVIEW so CLOSED cases are never automatically reopened by new alerts.
        existing = self.conn.execute(
            """SELECT case_id, severity FROM cases
               WHERE customer_id = ? AND status IN ('OPEN', 'IN_REVIEW')
               ORDER BY created_at DESC LIMIT 1""",
            (customer_id,),
        ).fetchone()
        if existing is not None:
            new_severity = (
                severity
                if SEVERITY_RANK[severity] > SEVERITY_RANK[existing["severity"]]
                else existing["severity"]
            )
            self.conn.execute(
                "UPDATE cases SET severity = ?, updated_at = ? WHERE case_id = ?",
                (new_severity, now_iso, existing["case_id"]),
            )
            return existing["case_id"], False

        case_id = f"CASE_{uuid.uuid4().hex[:10].upper()}"
        self.conn.execute(
            """INSERT INTO cases
               (case_id, customer_id, status, severity, assignee, disposition, notes, created_at, updated_at)
               VALUES (?, ?, 'OPEN', ?, NULL, NULL, NULL, ?, ?)""",
            (case_id, customer_id, severity, now_iso, now_iso),
        )
        return case_id, True

    @staticmethod
    def _collect_contributing_ids(
        rule: dict[str, Any],
        agg_contributing: dict[str, list[str]],
        tx_id: str,
    ) -> list[str]:
        """Collect ordered unique transaction IDs that contributed to a triggered rule."""
        ordered_ids: dict[str, None] = {}
        for cond in rule["conditions"]:
            for cid in agg_contributing.get(cond["field"], ()):
                ordered_ids[cid] = None
        return list(ordered_ids) if ordered_ids else [tx_id]

    def _build_alert_record(
        self,
        rule: dict[str, Any],
        tx: dict[str, Any],
        condition_results: list[dict[str, Any]],
        aggregates: dict[str, Any],
        evaluated_metrics: dict[str, float],
        contributing_ids: list[str],
        now_iso: str,
    ) -> dict[str, Any]:
        """Assemble one alert row with a self-contained evidence_json snapshot."""
        assert self.ruleset_hash is not None
        rule_version = int(rule.get("rule_version", 1))
        ruleset_version = str((self.ruleset or {}).get("version", "1.0.0"))
        evidence = {
            "ruleset_version": ruleset_version,
            "ruleset_hash": self.ruleset_hash,
            "rule_version": rule_version,
            "rule_conditions": rule["conditions"],
            "condition_results": condition_results,
            "aggregate_definitions": aggregates,
            "evaluated_metrics": evaluated_metrics,
            "contributing_tx_ids": contributing_ids,
        }
        return {
            "alert_id": f"ALT_{rule['id']}_v{rule_version}_{tx['tx_id']}",
            "case_id": None,
            "rule_id": rule["id"],
            "tx_id": tx["tx_id"],
            "customer_id": tx["customer_id"],
            "severity": rule["severity"],
            "ruleset_hash": self.ruleset_hash,
            "evidence_json": json.dumps(evidence, sort_keys=True),
            "created_at": now_iso,
        }

    @staticmethod
    def _build_window_query(
        tx: dict[str, Any],
        agg_def: dict[str, Any],
        start_iso: str,
        end_iso: str,
    ) -> tuple[str, list[Any]]:
        """Build a parameterized SQL query for matching transactions in [start_iso, end_iso]."""
        clauses = ["customer_id = ?", "timestamp >= ?", "timestamp <= ?"]
        params: list[Any] = [tx["customer_id"], start_iso, end_iso]
        for field in ("tx_type", "direction", "channel", "country"):
            if agg_def.get(field) is not None:
                clauses.append(f"{field} = ?")
                params.append(normalize_value(field, agg_def[field]))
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
        return sql, params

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

            # 2. Fetch matching window rows via parameterized SQL.
            sql, params = self._build_window_query(tx, agg_def, start_iso, end_iso)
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

    def list_cases(self, status: str | None = None, severity: str | None = None) -> list[dict[str, Any]]:
        """List investigation cases ranked by severity, earliest opened, and flagged volume.

        Orders CRITICAL cases first, then earliest created_at (FinCEN 30-day SAR SLA),
        then highest flagged_volume. Supports optional status and severity filters.
        """
        with self.lock:
            clauses: list[str] = []
            params: list[Any] = []
            if status is not None:
                clauses.append("c.status = ?")
                params.append(status.upper())
            if severity is not None:
                clauses.append("c.severity = ?")
                params.append(severity.upper())

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"""
                SELECT
                    c.*,
                    COUNT(a.alert_id) AS alert_count,
                    COALESCE(SUM(t.amount), 0.0) AS flagged_volume
                FROM cases c
                LEFT JOIN alerts a ON a.case_id = c.case_id
                LEFT JOIN transactions t ON t.tx_id = a.tx_id
                {where_sql}
                GROUP BY c.case_id
                ORDER BY
                    CASE c.severity
                        WHEN 'CRITICAL' THEN 4
                        WHEN 'HIGH' THEN 3
                        WHEN 'MEDIUM' THEN 2
                        ELSE 1
                    END DESC,
                    c.created_at ASC,
                    flagged_volume DESC,
                    c.case_id ASC
            """
            return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def get_case(self, case_id: str) -> dict[str, Any]:
        """Load one case dossier with its linked alerts, parsed evidence, and customer transactions.

        Raises CaseNotFound if case_id does not exist in the cases table.
        """
        with self.lock:
            row = self.conn.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
            if row is None:
                raise CaseNotFound(f"Case not found: {case_id}")
            case_dict = dict(row)

            alert_rows = self.conn.execute(
                "SELECT * FROM alerts WHERE case_id = ? ORDER BY created_at DESC",
                (case_id,),
            ).fetchall()
            alerts: list[dict[str, Any]] = []
            for alert_row in alert_rows:
                alert_dict = dict(alert_row)
                alert_dict["evidence"] = json.loads(alert_dict["evidence_json"])
                alerts.append(alert_dict)

            tx_rows = self.conn.execute(
                "SELECT * FROM transactions WHERE customer_id = ? ORDER BY timestamp DESC",
                (case_dict["customer_id"],),
            ).fetchall()
            case_dict["alerts"] = alerts
            case_dict["transactions"] = [dict(tx_row) for tx_row in tx_rows]
            return case_dict

    def update_case(
        self,
        case_id: str,
        status: str | None = None,
        assignee: str | None = None,
        disposition: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Update case workflow status, assignee, disposition, or analyst notes.

        Requires a valid disposition when closing a case and raises CaseNotFound if case_id is missing.
        """
        with self.lock:
            # 1. Verify the target case exists and is not already CLOSED before validating transitions.
            existing = self.conn.execute("SELECT * FROM cases WHERE case_id = ?", (case_id,)).fetchone()
            if existing is None:
                raise CaseNotFound(f"Case not found: {case_id}")
            # Enforce closed-case immutability so completed investigations cannot be reopened or altered.
            if existing["status"] == "CLOSED":
                raise ValueError("Closed cases cannot be reopened or modified")

            next_status = status.upper() if status is not None else existing["status"]
            if next_status not in VALID_CASE_STATUSES:
                raise ValueError(f"Invalid case status: {next_status!r}")

            next_disposition = disposition.upper() if disposition is not None else existing["disposition"]
            if next_disposition is not None and next_disposition not in VALID_DISPOSITIONS:
                raise ValueError(f"Invalid disposition: {next_disposition!r}")

            # 2. Enforce audit completeness: closing a case always requires an approved disposition.
            if next_status == "CLOSED" and next_disposition not in VALID_DISPOSITIONS:
                raise ValueError("Closing a case requires a valid disposition")

            next_assignee = assignee if assignee is not None else existing["assignee"]
            next_notes = notes if notes is not None else existing["notes"]
            now_iso = _utc_now_iso()

            # 3. Persist validated changes and return the refreshed case dossier.
            self.conn.execute(
                """UPDATE cases
                   SET status = ?, assignee = ?, disposition = ?, notes = ?, updated_at = ?
                   WHERE case_id = ?""",
                (next_status, next_assignee, next_disposition, next_notes, now_iso, case_id),
            )
            self.conn.commit()
            return self.get_case(case_id)

    def close(self) -> None:
        """Close the underlying SQLite connection safely under the engine lock."""
        with self.lock:
            self.conn.close()

    def reload_rules(self, rules_path: str | Path | None = None) -> None:
        """Reload and re-hash the YAML ruleset from disk under the engine lock.

        Updates self.rules_path, self.ruleset, and self.ruleset_hash atomically.
        """
        with self.lock:
            if rules_path is not None:
                self.rules_path = Path(rules_path)
            if self.rules_path is not None:
                self.ruleset, self.ruleset_hash = load_ruleset(self.rules_path)

    def backtest(self, rule_ids: list[str] | None = None) -> dict[str, Any]:
        """Simulate selected rules against stored transactions without mutating database state.

        Reads existing transactions and alerts under self.lock and returns hit counts and regression deltas.
        """
        with self.lock:
            all_rules = (self.ruleset or {}).get("rules", [])
            aggregates = (self.ruleset or {}).get("aggregates", {})

            # 1. Resolve which rules to simulate (default all; empty list selects none).
            if rule_ids is None:
                selected_rules = list(all_rules)
            else:
                selected_set = set(rule_ids)
                selected_rules = [r for r in all_rules if r["id"] in selected_set]

            # 2. Load stored transactions and existing alerts for read-only regression comparison.
            tx_rows = [
                dict(r)
                for r in self.conn.execute(
                    "SELECT * FROM transactions ORDER BY timestamp ASC, tx_id ASC"
                ).fetchall()
            ]
            selected_ids = [r["id"] for r in selected_rules]
            existing_pairs: set[tuple[str, str]] = set()
            if selected_ids:
                placeholders = ",".join("?" for _ in selected_ids)
                for row in self.conn.execute(
                    f"SELECT rule_id, tx_id FROM alerts WHERE rule_id IN ({placeholders})",
                    selected_ids,
                ).fetchall():
                    existing_pairs.add((row["rule_id"], row["tx_id"]))

            # 3. Evaluate selected rules without short-circuiting and compute regression deltas.
            hits: list[dict[str, Any]] = []
            simulated_pairs: set[tuple[str, str]] = set()
            for tx in tx_rows:
                evaluated_metrics = {
                    agg_name: self.compute_aggregate(tx, agg_def)[0]
                    for agg_name, agg_def in aggregates.items()
                }
                context = {**tx, **evaluated_metrics}
                for rule in selected_rules:
                    fired, condition_results = evaluate_rule(rule, context)
                    if not fired:
                        continue
                    pair = (rule["id"], tx["tx_id"])
                    simulated_pairs.add(pair)
                    hits.append(
                        {
                            "rule_id": rule["id"],
                            "rule_name": rule.get("name", rule["id"]),
                            "typology": rule.get("typology", rule["id"]),
                            "severity": rule["severity"],
                            "tx_id": tx["tx_id"],
                            "customer_id": tx["customer_id"],
                            "timestamp": tx["timestamp"],
                            "amount": tx["amount"],
                            "status": "EXISTING_ALERT" if pair in existing_pairs else "NEW_SIMULATED",
                            "condition_results": condition_results,
                        }
                    )

            matched_hits = len(simulated_pairs & existing_pairs)
            new_hits = len(simulated_pairs - existing_pairs)
            dropped_hits = len(existing_pairs - simulated_pairs)
            affected_customers = len({h["customer_id"] for h in hits})
            flagged_volume = float(sum(h["amount"] for h in hits))

            return {
                "has_run": len(tx_rows) > 0,
                "transactions_scanned": len(tx_rows),
                "selected_rule_ids": selected_ids,
                "simulated_hits": len(hits),
                "existing_alerts": len(existing_pairs),
                "matched_hits": matched_hits,
                "new_hits": new_hits,
                "dropped_hits": dropped_hits,
                "affected_customers": affected_customers,
                "flagged_volume": flagged_volume,
                "hits": hits,
            }
