"""Unit tests for the AML Transaction Monitoring Engine core slices."""

import json
import sqlite3

import pytest

from aml.db import create_schema, insert_transaction
from aml.engine import AMLEngine, CaseNotFound
from aml.normalize import normalize_transaction
from aml.ruleset import compute_ruleset_hash, evaluate_rule, load_ruleset, validate_ruleset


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


def test_normalize_transaction_converts_offset_timestamp_and_canonicalizes_fields() -> None:
    """Verify normalize_transaction aligns offsets to UTC and normalizes text fields."""
    raw = {
        "tx_id": " TX_100 ",
        "customer_id": " CUST_100 ",
        "timestamp": "2026-12-14T08:30:00-05:00",
        "tx_type": " Cash_Deposit ",
        "direction": " INBOUND ",
        "channel": " Branch ",
        "country": " us ",
        "amount": "9250.5",
    }

    normalized = normalize_transaction(raw)

    assert normalized["tx_id"] == "TX_100"
    assert normalized["customer_id"] == "CUST_100"
    assert normalized["timestamp"] == "2026-12-14T13:30:00+00:00"
    assert normalized["tx_type"] == "cash_deposit"
    assert normalized["direction"] == "inbound"
    assert normalized["channel"] == "branch"
    assert normalized["country"] == "US"
    assert normalized["amount"] == 9250.5


def test_normalize_transaction_rejects_naive_timestamp_and_non_positive_amount() -> None:
    """Verify naive timestamps and non-positive amounts raise ValueError for quarantine."""
    naive_tx = {
        "tx_id": "TX_101",
        "customer_id": "CUST_101",
        "timestamp": "2026-12-14T10:00:00",
        "tx_type": "cash_deposit",
        "direction": "inbound",
        "channel": "branch",
        "country": "US",
        "amount": 500.0,
    }
    zero_amount_tx = {
        **naive_tx,
        "tx_id": "TX_102",
        "timestamp": "2026-12-14T10:00:00Z",
        "amount": 0,
    }

    with pytest.raises(ValueError, match="timezone"):
        normalize_transaction(naive_tx)

    with pytest.raises(ValueError, match="positive"):
        normalize_transaction(zero_amount_tx)


def test_engine_ingest_quarantines_malformed_rows_without_halting_valid_rows() -> None:
    """Verify malformed rows go to quarantine while valid rows in the same batch still insert."""
    engine = AMLEngine(db_path=":memory:")
    batch = [
        {
            "tx_id": "TX_200",
            "customer_id": "CUST_200",
            "timestamp": "2026-12-14T10:00:00Z",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 5000.0,
        },
        {
            "tx_id": "TX_BAD",
            "customer_id": "CUST_200",
            "timestamp": "2026-12-14T10:05:00",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 5000.0,
        },
        {
            "tx_id": "TX_201",
            "customer_id": "CUST_201",
            "timestamp": "2026-12-14T10:10:00Z",
            "tx_type": "wire",
            "direction": "outbound",
            "channel": "online",
            "country": "GB",
            "amount": 2500.0,
        },
    ]

    summary = engine.ingest(batch)
    quarantined_rows = engine.conn.execute(
        "SELECT tx_id, error_reason FROM quarantined_transactions"
    ).fetchall()

    assert summary["total_rows"] == 3
    assert summary["inserted"] == 2
    assert summary["quarantined"] == 1
    assert len(quarantined_rows) == 1
    assert quarantined_rows[0]["tx_id"] == "TX_BAD"
    engine.close()


def test_engine_ingest_records_ingest_run_and_skips_duplicates() -> None:
    """Verify replaying a batch skips duplicate tx_id rows and logs each ingest run."""
    engine = AMLEngine(db_path=":memory:")
    row = {
        "tx_id": "TX_300",
        "customer_id": "CUST_300",
        "timestamp": "2026-12-14T11:00:00Z",
        "tx_type": "ach",
        "direction": "inbound",
        "channel": "online",
        "country": "US",
        "amount": 1200.0,
    }

    first_summary = engine.ingest([row])
    second_summary = engine.ingest([row])
    run_count = engine.conn.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0]

    assert first_summary["inserted"] == 1
    assert first_summary["duplicates_skipped"] == 0
    assert second_summary["inserted"] == 0
    assert second_summary["duplicates_skipped"] == 1
    assert run_count == 2
    engine.close()


def test_validate_ruleset_rejects_boolean_window_days_and_bad_operator() -> None:
    """Verify gatekeeper rejects bool window_days and unsupported condition operators."""
    bool_window_rules = {
        "aggregates": {"bad_agg": {"metric": "count", "window_days": True}},
        "rules": [],
    }
    bad_op_rules = {
        "aggregates": {},
        "rules": [
            {
                "id": "RULE_BAD_OP",
                "severity": "HIGH",
                "logic": "ALL",
                "conditions": [{"field": "country", "op": "contains", "value": "IR"}],
            }
        ],
    }

    with pytest.raises(ValueError, match="window_days"):
        validate_ruleset(bool_window_rules)

    with pytest.raises(ValueError, match="Unsupported operator"):
        validate_ruleset(bad_op_rules)


def test_load_ruleset_returns_deterministic_sha256_hash() -> None:
    """Verify load_ruleset validates config/rules.yaml and produces a stable 64-char SHA-256 hash."""
    ruleset, ruleset_hash = load_ruleset("config/rules.yaml")
    rule_ids = {r["id"] for r in ruleset["rules"]}

    assert {"RULE_STRUCTURING_5D", "RULE_HIGH_RISK_JURISDICTION"}.issubset(rule_ids)
    assert len(ruleset_hash) == 64
    assert ruleset_hash == compute_ruleset_hash(ruleset)


def test_compute_aggregate_counts_inclusive_window_and_excludes_10000_ctr() -> None:
    """Verify [T - window_days, T] is inclusive while max_amount excludes exact $10,000 CTR rows."""
    engine = AMLEngine(db_path=":memory:")
    engine.ingest(
        [
            {
                "tx_id": "TX_OUTSIDE",
                "customer_id": "CUST_WIN",
                "timestamp": "2026-12-09T11:59:59Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 9000.0,
            },
            {
                "tx_id": "TX_BOUNDARY_IN",
                "customer_id": "CUST_WIN",
                "timestamp": "2026-12-09T12:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 9000.0,
            },
            {
                "tx_id": "TX_CTR_EXCLUDED",
                "customer_id": "CUST_WIN",
                "timestamp": "2026-12-13T12:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 10000.0,
            },
            {
                "tx_id": "TX_CURRENT",
                "customer_id": "CUST_WIN",
                "timestamp": "2026-12-14T12:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 9500.0,
            },
        ]
    )

    agg_def = {
        "metric": "count",
        "window_days": 5,
        "tx_type": "cash_deposit",
        "min_amount": 8000,
        "max_amount": 10000,
    }
    current_tx = {
        "tx_id": "TX_CURRENT",
        "customer_id": "CUST_WIN",
        "timestamp": "2026-12-14T12:00:00+00:00",
    }

    value, contributing_ids = engine.compute_aggregate(current_tx, agg_def)

    assert value == 2.0
    assert contributing_ids == ["TX_BOUNDARY_IN", "TX_CURRENT"]
    engine.close()


def test_compute_aggregate_handles_sum_and_zero_denominator_ratio() -> None:
    """Verify sum totals matching rows and ratio returns 0.0 when window total is zero."""
    engine = AMLEngine(db_path=":memory:")
    engine.ingest(
        [
            {
                "tx_id": "TX_SUM_1",
                "customer_id": "CUST_SUM",
                "timestamp": "2026-12-12T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "US",
                "amount": 3000.0,
            },
            {
                "tx_id": "TX_SUM_2",
                "customer_id": "CUST_SUM",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "US",
                "amount": 4500.0,
            },
        ]
    )

    sum_val, sum_ids = engine.compute_aggregate(
        {"customer_id": "CUST_SUM", "timestamp": "2026-12-14T10:00:00+00:00"},
        {"metric": "sum", "window_days": 5, "tx_type": "wire"},
    )
    ratio_val, ratio_ids = engine.compute_aggregate(
        {"customer_id": "CUST_EMPTY", "timestamp": "2026-12-14T10:00:00+00:00"},
        {"metric": "ratio", "window_days": 5, "tx_type": "wire"},
    )

    assert sum_val == 7500.0
    assert sum_ids == ["TX_SUM_1", "TX_SUM_2"]
    assert ratio_val == 0.0
    assert ratio_ids == []
    engine.close()


def test_evaluate_rule_captures_all_conditions_without_short_circuiting() -> None:
    """Verify evaluate_rule records every condition outcome even when the first condition fails."""
    rule = {
        "id": "RULE_TEST",
        "logic": "ALL",
        "conditions": [
            {"field": "tx_type", "op": "==", "value": "WIRE"},
            {"field": "amount", "op": ">=", "value": 1000},
        ],
    }
    context = {"tx_type": "cash_deposit", "amount": 5000.0}

    fired, results = evaluate_rule(rule, context)

    assert fired is False
    assert len(results) == 2
    assert results[0]["passed"] is False
    assert results[1]["passed"] is True


def test_engine_ingest_creates_alert_with_evidence_json_and_skips_disabled_rule(tmp_path) -> None:
    """Verify 3 structuring deposits trigger an alert with evidence_json while disabled rules are skipped."""
    rules_file = tmp_path / "rules.yaml"
    rules_file.write_text(
        """version: "1.0.0"
aggregates:
  structuring_tx_count_5d:
    metric: "count"
    window_days: 5
    tx_type: "cash_deposit"
    min_amount: 8000
    max_amount: 10000
rules:
  - id: "RULE_STRUCTURING_5D"
    name: "Cash Structuring"
    typology: "STRUCTURING"
    severity: "HIGH"
    enabled: true
    rule_version: 2
    logic: "ALL"
    conditions:
      - field: "tx_type"
        op: "=="
        value: "cash_deposit"
      - field: "amount"
        op: ">="
        value: 8000
      - field: "amount"
        op: "<"
        value: 10000
      - field: "structuring_tx_count_5d"
        op: ">="
        value: 3
  - id: "RULE_DISABLED"
    name: "Disabled Rule"
    typology: "STRUCTURING"
    severity: "LOW"
    enabled: false
    rule_version: 1
    logic: "ALL"
    conditions:
      - field: "amount"
        op: ">="
        value: 1
""",
        encoding="utf-8",
    )
    engine = AMLEngine(db_path=":memory:", rules_path=rules_file)
    batch = [
        {
            "tx_id": "TX_S1",
            "customer_id": "CUST_S",
            "timestamp": "2026-12-10T10:00:00Z",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 8500.0,
        },
        {
            "tx_id": "TX_S2",
            "customer_id": "CUST_S",
            "timestamp": "2026-12-12T10:00:00Z",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 9100.0,
        },
        {
            "tx_id": "TX_S3",
            "customer_id": "CUST_S",
            "timestamp": "2026-12-14T10:00:00Z",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 9400.0,
        },
    ]

    summary = engine.ingest(batch)
    alert_rows = engine.conn.execute("SELECT * FROM alerts").fetchall()

    assert summary["alerts_created"] == 1
    assert len(alert_rows) == 1
    assert alert_rows[0]["alert_id"] == "ALT_RULE_STRUCTURING_5D_v2_TX_S3"
    evidence = json.loads(alert_rows[0]["evidence_json"])
    assert evidence["ruleset_hash"] == engine.ruleset_hash
    assert evidence["rule_version"] == 2
    assert len(evidence["condition_results"]) == 4
    assert evidence["evaluated_metrics"]["structuring_tx_count_5d"] == 3.0
    assert evidence["contributing_tx_ids"] == ["TX_S1", "TX_S2", "TX_S3"]
    engine.close()


def test_compute_aggregate_normalizes_mixed_case_filter_values() -> None:
    """Verify aggregate filters normalize mixed-case YAML values to match stored rows."""
    engine = AMLEngine(db_path=":memory:")
    engine.ingest(
        [
            {
                "tx_id": "TX_NORM_AGG",
                "customer_id": "CUST_NORM",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "us",
                "amount": 9000.0,
            }
        ]
    )

    value, ids = engine.compute_aggregate(
        {"customer_id": "CUST_NORM", "timestamp": "2026-12-14T10:00:00+00:00"},
        {"metric": "count", "window_days": 5, "tx_type": "Cash_Deposit", "country": "us"},
    )

    assert value == 1.0
    assert ids == ["TX_NORM_AGG"]
    engine.close()


def test_engine_groups_multiple_alerts_for_same_customer_into_one_open_case_and_escalates_severity() -> None:
    """Verify multiple alerts for one customer share one OPEN case and escalate severity."""
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")
    batch = [
        {
            "tx_id": "TX_G1",
            "customer_id": "CUST_CASE_1",
            "timestamp": "2026-12-10T10:00:00Z",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 8500.0,
        },
        {
            "tx_id": "TX_G2",
            "customer_id": "CUST_CASE_1",
            "timestamp": "2026-12-12T10:00:00Z",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 9100.0,
        },
        {
            "tx_id": "TX_G3",
            "customer_id": "CUST_CASE_1",
            "timestamp": "2026-12-13T10:00:00Z",
            "tx_type": "cash_deposit",
            "direction": "inbound",
            "channel": "branch",
            "country": "US",
            "amount": 9400.0,
        },
        {
            "tx_id": "TX_G4",
            "customer_id": "CUST_CASE_1",
            "timestamp": "2026-12-14T10:00:00Z",
            "tx_type": "wire",
            "direction": "outbound",
            "channel": "online",
            "country": "IR",
            "amount": 2500.0,
        },
    ]

    summary = engine.ingest(batch)
    cases = engine.conn.execute("SELECT * FROM cases WHERE customer_id = 'CUST_CASE_1'").fetchall()
    alerts = engine.conn.execute("SELECT case_id FROM alerts WHERE customer_id = 'CUST_CASE_1'").fetchall()

    assert summary["alerts_created"] == 2
    assert summary["cases_opened"] == 1
    assert len(cases) == 1
    assert cases[0]["status"] == "OPEN"
    assert cases[0]["severity"] == "CRITICAL"
    assert all(row["case_id"] == cases[0]["case_id"] for row in alerts)
    engine.close()


def test_engine_never_reopens_closed_case_and_opens_new_case_instead() -> None:
    """Verify new alerts for a customer with a CLOSED case open a fresh case."""
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")
    first_summary = engine.ingest(
        [
            {
                "tx_id": "TX_CL1",
                "customer_id": "CUST_CASE_2",
                "timestamp": "2026-12-10T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "KP",
                "amount": 2000.0,
            }
        ]
    )
    first_case = engine.conn.execute(
        "SELECT case_id FROM cases WHERE customer_id = 'CUST_CASE_2'"
    ).fetchone()
    engine.conn.execute(
        "UPDATE cases SET status = 'CLOSED', disposition = 'CLOSED_NO_ACTION' WHERE case_id = ?",
        (first_case["case_id"],),
    )
    engine.conn.commit()

    second_summary = engine.ingest(
        [
            {
                "tx_id": "TX_CL2",
                "customer_id": "CUST_CASE_2",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "SY",
                "amount": 3000.0,
            }
        ]
    )
    cases = engine.conn.execute(
        "SELECT case_id, status FROM cases WHERE customer_id = 'CUST_CASE_2' ORDER BY created_at ASC"
    ).fetchall()

    assert first_summary["cases_opened"] == 1
    assert second_summary["cases_opened"] == 1
    assert len(cases) == 2
    assert cases[0]["status"] == "CLOSED"
    assert cases[1]["status"] == "OPEN"
    engine.close()


def test_list_cases_ranks_critical_before_high_and_get_case_returns_dossier() -> None:
    """Verify queue orders CRITICAL above HIGH and get_case returns dossier or CaseNotFound."""
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")
    engine.ingest(
        [
            {
                "tx_id": "TX_Q1",
                "customer_id": "CUST_HIGH",
                "timestamp": "2026-12-10T10:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8500.0,
            },
            {
                "tx_id": "TX_Q2",
                "customer_id": "CUST_HIGH",
                "timestamp": "2026-12-11T10:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8600.0,
            },
            {
                "tx_id": "TX_Q3",
                "customer_id": "CUST_HIGH",
                "timestamp": "2026-12-12T10:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8700.0,
            },
            {
                "tx_id": "TX_Q4",
                "customer_id": "CUST_CRIT",
                "timestamp": "2026-12-13T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 2000.0,
            },
        ]
    )

    queue = engine.list_cases()
    dossier = engine.get_case(queue[0]["case_id"])

    assert len(queue) == 2
    assert queue[0]["severity"] == "CRITICAL"
    assert queue[1]["severity"] == "HIGH"
    assert len(dossier["alerts"]) == 1
    assert len(dossier["transactions"]) == 1
    with pytest.raises(CaseNotFound):
        engine.get_case("CASE_MISSING")
    engine.close()


def test_update_case_requires_valid_disposition_on_close_and_transitions_status() -> None:
    """Verify closing a case requires a valid disposition while IN_REVIEW allows assignee updates."""
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")
    engine.ingest(
        [
            {
                "tx_id": "TX_U1",
                "customer_id": "CUST_UPD",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "MM",
                "amount": 1500.0,
            }
        ]
    )
    case_id = engine.list_cases()[0]["case_id"]

    in_review = engine.update_case(case_id, status="IN_REVIEW", assignee="analyst_1")
    assert in_review["status"] == "IN_REVIEW"
    assert in_review["assignee"] == "analyst_1"

    with pytest.raises(ValueError, match="disposition"):
        engine.update_case(case_id, status="CLOSED")

    closed = engine.update_case(
        case_id,
        status="CLOSED",
        disposition="SAR_ESCALATED",
        notes="Confirmed high-risk wire",
    )
    assert closed["status"] == "CLOSED"
    assert closed["disposition"] == "SAR_ESCALATED"
    assert closed["notes"] == "Confirmed high-risk wire"
    engine.close()


def test_update_case_rejects_reopening_or_modifying_closed_case() -> None:
    """Verify update_case raises ValueError when attempting to reopen a CLOSED case."""
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")
    engine.ingest(
        [
            {
                "tx_id": "TX_NO_REOPEN",
                "customer_id": "CUST_NO_REOPEN",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 2000.0,
            }
        ]
    )
    case_id = engine.list_cases()[0]["case_id"]
    engine.update_case(case_id, status="CLOSED", disposition="CLOSED_NO_ACTION")

    with pytest.raises(ValueError, match="Closed cases"):
        engine.update_case(case_id, status="OPEN")
    engine.close()


def test_backtest_simulates_disabled_rule_on_history_without_mutating_db(tmp_path) -> None:
    """Verify backtest simulates a disabled rule on stored transactions without DB writes."""
    rules_file = tmp_path / "rules.yaml"
    rules_file.write_text(
        """version: "1.0.0"
aggregates: {}
rules:
  - id: "RULE_BASE_IR"
    name: "Base IR Rule"
    typology: "HIGH_RISK_JURISDICTION"
    severity: "CRITICAL"
    enabled: true
    rule_version: 1
    logic: "ALL"
    conditions:
      - field: "country"
        op: "=="
        value: "IR"
      - field: "amount"
        op: ">="
        value: 1000
  - id: "RULE_DRAFT_RU"
    name: "Draft RU Wire"
    typology: "HIGH_RISK_JURISDICTION"
    severity: "HIGH"
    enabled: false
    rule_version: 1
    logic: "ALL"
    conditions:
      - field: "country"
        op: "=="
        value: "RU"
      - field: "amount"
        op: ">="
        value: 5000
""",
        encoding="utf-8",
    )
    engine = AMLEngine(db_path=":memory:", rules_path=rules_file)
    engine.ingest(
        [
            {
                "tx_id": "TX_BT_1",
                "customer_id": "CUST_BT_1",
                "timestamp": "2026-12-10T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 2000.0,
            },
            {
                "tx_id": "TX_BT_2",
                "customer_id": "CUST_BT_2",
                "timestamp": "2026-12-11T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "RU",
                "amount": 6500.0,
            },
        ]
    )

    result = engine.backtest(rule_ids=["RULE_DRAFT_RU"])

    assert result["transactions_scanned"] == 2
    assert result["simulated_hits"] == 1
    assert result["new_hits"] == 1
    assert result["hits"][0]["tx_id"] == "TX_BT_2"
    assert result["hits"][0]["rule_id"] == "RULE_DRAFT_RU"
    assert engine.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 1
    assert engine.conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
    assert engine.conn.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0] == 1
    engine.close()


def test_backtest_select_none_returns_zero_hits_and_tracks_existing_matches(tmp_path) -> None:
    """Verify empty rule selection returns 0 hits while existing rule backtest tracks matches."""
    rules_file = tmp_path / "rules.yaml"
    rules_file.write_text(
        """version: "1.0.0"
aggregates: {}
rules:
  - id: "RULE_BASE_IR"
    name: "Base IR Rule"
    typology: "HIGH_RISK_JURISDICTION"
    severity: "CRITICAL"
    enabled: true
    rule_version: 1
    logic: "ALL"
    conditions:
      - field: "country"
        op: "=="
        value: "IR"
""",
        encoding="utf-8",
    )
    engine = AMLEngine(db_path=":memory:", rules_path=rules_file)
    engine.ingest(
        [
            {
                "tx_id": "TX_BT_3",
                "customer_id": "CUST_BT_3",
                "timestamp": "2026-12-12T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 1500.0,
            }
        ]
    )

    none_result = engine.backtest(rule_ids=[])
    existing_result = engine.backtest(rule_ids=["RULE_BASE_IR"])

    assert none_result["simulated_hits"] == 0
    assert none_result["hits"] == []
    assert existing_result["simulated_hits"] == 1
    assert existing_result["existing_alerts"] == 1
    assert existing_result["matched_hits"] == 1
    assert existing_result["new_hits"] == 0
    assert existing_result["dropped_hits"] == 0
    engine.close()


def test_list_cases_sorts_by_severity_earliest_opened_then_flagged_volume() -> None:
    """Verify list_cases orders severity DESC, created_at ASC, flagged_volume DESC."""
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")
    engine.ingest(
        [
            {
                "tx_id": "TX_SORT_CRIT",
                "customer_id": "CUST_CRIT_NEW",
                "timestamp": "2026-12-15T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 1500.0,
            },
            # CUST_HIGH_OLD (oldest HIGH case, smaller volume)
            {
                "tx_id": "TX_SORT_HO1",
                "customer_id": "CUST_HIGH_OLD",
                "timestamp": "2026-12-01T10:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8100.0,
            },
            {
                "tx_id": "TX_SORT_HO2",
                "customer_id": "CUST_HIGH_OLD",
                "timestamp": "2026-12-01T11:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8100.0,
            },
            {
                "tx_id": "TX_SORT_HO3",
                "customer_id": "CUST_HIGH_OLD",
                "timestamp": "2026-12-01T12:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8100.0,
            },
            # CUST_HIGH_NEW_BIG (newer HIGH case, higher flagged volume)
            {
                "tx_id": "TX_SORT_HB1",
                "customer_id": "CUST_HIGH_NEW_BIG",
                "timestamp": "2026-12-10T10:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 9500.0,
            },
            {
                "tx_id": "TX_SORT_HB2",
                "customer_id": "CUST_HIGH_NEW_BIG",
                "timestamp": "2026-12-10T11:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 9500.0,
            },
            {
                "tx_id": "TX_SORT_HB3",
                "customer_id": "CUST_HIGH_NEW_BIG",
                "timestamp": "2026-12-10T12:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 9500.0,
            },
            # CUST_HIGH_NEW_SMALL (same created_at as BIG, lower flagged volume)
            {
                "tx_id": "TX_SORT_HS1",
                "customer_id": "CUST_HIGH_NEW_SMALL",
                "timestamp": "2026-12-10T10:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8200.0,
            },
            {
                "tx_id": "TX_SORT_HS2",
                "customer_id": "CUST_HIGH_NEW_SMALL",
                "timestamp": "2026-12-10T11:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8200.0,
            },
            {
                "tx_id": "TX_SORT_HS3",
                "customer_id": "CUST_HIGH_NEW_SMALL",
                "timestamp": "2026-12-10T12:00:00Z",
                "tx_type": "cash_deposit",
                "direction": "inbound",
                "channel": "branch",
                "country": "US",
                "amount": 8200.0,
            },
        ]
    )
    engine.conn.execute(
        "UPDATE cases SET created_at = '2026-12-15T10:00:00+00:00' WHERE customer_id = 'CUST_CRIT_NEW'"
    )
    engine.conn.execute(
        "UPDATE cases SET created_at = '2026-12-01T10:00:00+00:00' WHERE customer_id = 'CUST_HIGH_OLD'"
    )
    engine.conn.execute(
        "UPDATE cases SET created_at = '2026-12-10T10:00:00+00:00' WHERE customer_id IN ('CUST_HIGH_NEW_BIG', 'CUST_HIGH_NEW_SMALL')"
    )
    engine.conn.commit()

    queue = engine.list_cases()

    assert [c["customer_id"] for c in queue] == [
        "CUST_CRIT_NEW",
        "CUST_HIGH_OLD",
        "CUST_HIGH_NEW_BIG",
        "CUST_HIGH_NEW_SMALL",
    ]
    assert all("flagged_volume" in c for c in queue)
    assert queue[2]["flagged_volume"] > queue[3]["flagged_volume"]
    engine.close()
