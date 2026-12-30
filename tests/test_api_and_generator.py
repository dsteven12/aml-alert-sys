"""Tests for the synthetic dataset generator and FastAPI Analyst Console."""

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

import api
import run_all
from aml.dataset_generator import generate_dataset
from aml.engine import AMLEngine

BASELINE_RULES_YAML = """\
version: "1.0.0"

aggregates:
  structuring_tx_count_5d:
    metric: "count"
    window_days: 5
    tx_type: "cash_deposit"
    min_amount: 8000
    max_amount: 10000

rules:
  - id: "RULE_STRUCTURING_5D"
    name: "Cash Structuring (5-Day Rolling)"
    typology: "STRUCTURING"
    severity: "HIGH"
    enabled: true
    rule_version: 1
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

  - id: "RULE_HIGH_RISK_JURISDICTION"
    name: "High-Risk Jurisdiction Transfer"
    typology: "HIGH_RISK_JURISDICTION"
    severity: "CRITICAL"
    enabled: true
    rule_version: 1
    logic: "ALL"
    conditions:
      - field: "country"
        op: "in"
        value: ["IR", "KP", "SY", "MM"]
      - field: "amount"
        op: ">="
        value: 1000
"""


@pytest.fixture()
def client(tmp_path: Path):
    """Provide an isolated FastAPI TestClient backed by temporary SQLite and rules.yaml files."""
    rules_copy = tmp_path / "rules.yaml"
    rules_copy.write_text(BASELINE_RULES_YAML, encoding="utf-8")
    app = api.create_app(db_path=tmp_path / "api.db", rules_path=rules_copy)
    with TestClient(app) as test_client:
        yield test_client, rules_copy


def test_generate_dataset_is_deterministic_and_produces_expected_5000_row_scale() -> None:
    """Verify generate_dataset produces identical 5,000-row batches for a fixed seed."""
    batch_a = generate_dataset(total_rows=5000, seed=42)
    batch_b = generate_dataset(total_rows=5000, seed=42)

    assert len(batch_a) == 5000
    assert batch_a == batch_b


def test_generate_dataset_triggers_planted_bad_actors_quarantines_and_skips_dupes(
    tmp_path: Path,
) -> None:
    """Verify planted bad actors, near-misses, duplicates, and malformed rows behave accurately."""
    rules_file = tmp_path / "rules.yaml"
    rules_file.write_text(BASELINE_RULES_YAML, encoding="utf-8")
    batch = generate_dataset(total_rows=5000, seed=42)
    engine = AMLEngine(db_path=":memory:", rules_path=rules_file)

    first_run = engine.ingest(batch)
    replay_run = engine.ingest(batch)

    assert first_run["total_rows"] == 5000
    assert first_run["duplicates_skipped"] == 10
    assert first_run["quarantined"] >= 25
    assert first_run["cases_opened"] == 14
    assert first_run["alerts_created"] == 39

    assert replay_run["inserted"] == 0
    assert replay_run["alerts_created"] == 0
    assert replay_run["cases_opened"] == 0
    engine.close()


def test_api_overview_empty_state_then_synthetic_ingest_and_reset(client) -> None:
    """Verify /overview starts unseeded, updates on /ingest/synthetic, and clears on /api/reset."""
    test_client, _ = client

    empty_overview = test_client.get("/overview")
    assert empty_overview.status_code == 200
    assert empty_overview.json()["has_run"] is False
    assert empty_overview.json()["duplicates_skipped"] == 0

    ingest_res = test_client.post("/ingest/synthetic")
    assert ingest_res.status_code == 200
    overview = ingest_res.json()["overview"]
    assert overview["has_run"] is True
    assert overview["duplicates_skipped"] == 10
    assert overview["alerts_generated"] == 39
    assert overview["active_cases"] == 14
    assert overview["quarantined_count"] >= 25

    quarantine_res = test_client.get("/quarantine")
    assert quarantine_res.status_code == 200
    assert len(quarantine_res.json()) >= 25

    reset_res = test_client.post("/api/reset")
    assert reset_res.status_code == 200
    assert reset_res.json()["overview"]["has_run"] is False
    assert reset_res.json()["overview"]["duplicates_skipped"] == 0


def test_api_overview_tracks_replayed_duplicates_and_ui_displays_count(client) -> None:
    """Verify replayed transactions increment duplicates_skipped in /overview and render in the UI."""
    test_client, _ = client
    tx = [
        {
            "tx_id": "TX_DUP_1",
            "customer_id": "CUST_DUP_1",
            "timestamp": "2026-12-14T10:00:00Z",
            "tx_type": "ach",
            "direction": "inbound",
            "channel": "online",
            "country": "US",
            "amount": 100.0,
        }
    ]

    first = test_client.post("/ingest", json=tx)
    assert first.status_code == 200
    assert first.json()["overview"]["transactions_evaluated"] == 1
    assert first.json()["overview"]["duplicates_skipped"] == 0

    replay = test_client.post("/ingest", json=tx)
    assert replay.status_code == 200
    assert replay.json()["overview"]["transactions_evaluated"] == 1
    assert replay.json()["overview"]["duplicates_skipped"] == 1

    html = test_client.get("/").text
    assert "duplicates_skipped" in html
    assert "duplicates skipped" in html


def test_api_rules_schema_create_toggle_and_immutability(client) -> None:
    """Verify /api/rules/schema, POST /api/rules validation, toggle, and 405 immutability."""
    test_client, _ = client

    schema_res = test_client.get("/api/rules/schema")
    assert schema_res.status_code == 200
    schema = schema_res.json()
    assert schema["typologies"] == ["STRUCTURING", "HIGH_RISK_JURISDICTION"]
    assert "field_definitions" in schema

    bad_bool = test_client.post(
        "/api/rules",
        json={
            "name": "Bad Bool Rule",
            "typology": "STRUCTURING",
            "severity": "HIGH",
            "logic": "ALL",
            "conditions": [{"field": "amount", "op": ">=", "value": True}],
        },
    )
    assert bad_bool.status_code == 400

    bad_empty_in = test_client.post(
        "/api/rules",
        json={
            "name": "Bad Empty List",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "HIGH",
            "logic": "ALL",
            "conditions": [{"field": "country", "op": "in", "value": []}],
        },
    )
    assert bad_empty_in.status_code == 400

    created = test_client.post(
        "/api/rules",
        json={
            "name": "Large Wire Watch",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "MEDIUM",
            "logic": "ALL",
            "conditions": [{"field": "amount", "op": ">=", "value": 5000}],
        },
    )
    assert created.status_code == 201
    rule_id = created.json()["rule"]["id"]
    assert rule_id == "RULE_LARGE_WIRE_WATCH"
    assert created.json()["rule"]["enabled"] is False

    toggled = test_client.patch(f"/api/rules/{rule_id}/toggle")
    assert toggled.status_code == 200
    assert toggled.json()["rule"]["enabled"] is True

    put_res = test_client.put(f"/api/rules/{rule_id}", json={"severity": "LOW"})
    assert put_res.status_code == 405


def test_api_cases_queue_dossier_and_disposition_errors(client) -> None:
    """Verify case ranking, 404 CaseNotFound, and 400 missing-disposition error handling."""
    test_client, _ = client

    ingest_res = test_client.post(
        "/ingest",
        json=[
            {
                "tx_id": "TX_API_1",
                "customer_id": "CUST_API_1",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 2500.0,
            }
        ],
    )
    assert ingest_res.status_code == 200

    queue_res = test_client.get("/cases")
    assert queue_res.status_code == 200
    cases = queue_res.json()
    assert len(cases) == 1
    case_id = cases[0]["case_id"]

    dossier_res = test_client.get(f"/cases/{case_id}")
    assert dossier_res.status_code == 200
    assert len(dossier_res.json()["alerts"]) == 1

    missing_res = test_client.get("/cases/CASE_MISSING")
    assert missing_res.status_code == 404
    assert "error" in missing_res.json()

    bad_close = test_client.patch(f"/cases/{case_id}", json={"status": "CLOSED"})
    assert bad_close.status_code == 400

    good_close = test_client.patch(
        f"/cases/{case_id}",
        json={"status": "CLOSED", "disposition": "SAR_ESCALATED", "notes": "Escalated"},
    )
    assert good_close.status_code == 200
    assert good_close.json()["status"] == "CLOSED"
    assert good_close.json()["disposition"] == "SAR_ESCALATED"


def test_root_serves_bsa_analyst_console_html(client) -> None:
    """Verify GET / serves the full BSA Analyst Console HTML with Rule Builder and Demo Tour."""
    test_client, _ = client
    res = test_client.get("/")

    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    html = res.text
    assert "BSA Analyst Console" in html
    assert "btn-demo-tour" in html
    assert "syncFieldAndOp" in html
    assert "renderValueControl" in html
    assert "Rule Evidence" in html
    assert "TOUR_STEPS" in html


def test_api_cases_filters_and_rules_yaml_audit(client) -> None:
    """Verify /cases status, typology, search filters and /rules YAML audit payload."""
    test_client, _ = client
    test_client.post("/ingest/synthetic")

    crit_cases = test_client.get("/cases", params={"typology": "HIGH_RISK_JURISDICTION"}).json()
    assert len(crit_cases) >= 6
    target_cust = crit_cases[0]["customer_id"]

    search_cases = test_client.get("/cases", params={"search": target_cust}).json()
    assert len(search_cases) == 1
    assert search_cases[0]["customer_id"] == target_cust

    rules_res = test_client.get("/rules")
    assert rules_res.status_code == 200
    body = rules_res.json()
    assert "RULE_STRUCTURING_5D" in body["rules_yaml"]
    assert len(body["ruleset_hash"]) == 64


def test_demo_tour_includes_rule_builder_workflow_and_safety_guards(client) -> None:
    """Verify Demo Tour pops up Create Rule with a literal RU/BY rule and safety checks."""
    test_client, _ = client
    html = test_client.get("/").text

    assert "RU/BY Outbound Wire Watch" in html
    assert '"RU"' in html and '"BY"' in html
    assert "openRuleBuilder" in html
    assert "confirm-modal-backdrop" in html
    assert "405" in html
    assert "evidence_json" in html


def test_api_returns_uniform_string_error_on_422_and_ui_formats_detail_arrays(client) -> None:
    """Verify 422 validation errors return readable strings and UI uses buildPendingRulePayload."""
    test_client, _ = client

    res = test_client.post("/api/rules", json=None)
    assert res.status_code == 422
    body = res.json()
    assert body["error"] == "Validation Error"
    assert isinstance(body["detail"], str)

    html = test_client.get("/").text
    assert "buildPendingRulePayload" in html
    assert "formatApiError" in html


def test_status_banner_clears_on_navigation_and_has_ttl(client) -> None:
    """Verify status banner hides on view switch and auto-dismisses via TTL."""
    test_client, _ = client
    html = test_client.get("/").text

    assert "function hideBanner" in html
    assert "bannerTimer" in html


def test_api_delete_rule_removes_from_yaml_and_returns_404_when_missing(client) -> None:
    """Verify DELETE /api/rules/{id} removes a rule, updates hash, and returns 404 if missing."""
    test_client, _ = client

    created = test_client.post(
        "/api/rules",
        json={
            "name": "Temp Wire Watch",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "MEDIUM",
            "logic": "ALL",
            "conditions": [{"field": "amount", "op": ">=", "value": 3000}],
        },
    )
    assert created.status_code == 201
    rule_id = created.json()["rule"]["id"]

    deleted = test_client.delete(f"/api/rules/{rule_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == rule_id

    rules_after = test_client.get("/rules").json()["ruleset"]
    assert all(r["id"] != rule_id for r in rules_after)

    missing = test_client.delete(f"/api/rules/{rule_id}")
    assert missing.status_code == 404

    html = test_client.get("/").text
    assert "delete-rule-modal-backdrop" in html


def test_generate_dataset_dynamically_generates_matches_for_custom_enabled_rule() -> None:
    """Verify generate_dataset synthesizes matching rows for enabled custom rules."""
    custom_ruleset = {
        "aggregates": {},
        "rules": [
            {
                "id": "RULE_RU_BY_OUTBOUND_WIRE_WATCH",
                "typology": "HIGH_RISK_JURISDICTION",
                "severity": "HIGH",
                "enabled": True,
                "rule_version": 1,
                "logic": "ALL",
                "conditions": [
                    {"field": "tx_type", "op": "==", "value": "wire"},
                    {"field": "direction", "op": "==", "value": "outbound"},
                    {"field": "country", "op": "in", "value": ["RU", "BY"]},
                    {"field": "amount", "op": ">=", "value": 5000},
                ],
            }
        ],
    }

    batch = generate_dataset(total_rows=5000, seed=42, ruleset=custom_ruleset)
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")
    engine.ruleset = custom_ruleset
    engine.ruleset_hash = "custom_hash"
    engine.ingest(batch)

    alerts = engine.conn.execute(
        "SELECT * FROM alerts WHERE rule_id = 'RULE_RU_BY_OUTBOUND_WIRE_WATCH'"
    ).fetchall()
    assert len(batch) == 5000
    assert len(alerts) >= 2
    engine.close()


def test_api_ingest_synthetic_triggers_enabled_custom_rule(client) -> None:
    """Verify POST /ingest/synthetic dynamically triggers a newly enabled custom rule."""
    test_client, _ = client
    created = test_client.post(
        "/api/rules",
        json={
            "name": "RU/BY Outbound Wire Watch",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "HIGH",
            "logic": "ALL",
            "conditions": [
                {"field": "tx_type", "op": "==", "value": "wire"},
                {"field": "direction", "op": "==", "value": "outbound"},
                {"field": "country", "op": "in", "value": ["RU", "BY"]},
                {"field": "amount", "op": ">=", "value": 5000},
            ],
        },
    )
    rule_id = created.json()["rule"]["id"]
    test_client.patch(f"/api/rules/{rule_id}/toggle")

    ingest_res = test_client.post("/ingest/synthetic")
    assert ingest_res.status_code == 200
    assert ingest_res.json()["overview"]["alerts_generated"] > 39


def test_api_cases_rule_id_filter_and_ui_cascading_dropdown(client) -> None:
    """Verify /cases filters by rule_id within a typology and UI has cascading rule filter."""
    test_client, _ = client
    created = test_client.post(
        "/api/rules",
        json={
            "name": "RU/BY High-Value Wire Filter Test",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "HIGH",
            "logic": "ALL",
            "conditions": [
                {"field": "tx_type", "op": "==", "value": "wire"},
                {"field": "direction", "op": "==", "value": "outbound"},
                {"field": "country", "op": "in", "value": ["RU", "BY"]},
                {"field": "amount", "op": ">=", "value": 5000},
            ],
        },
    )
    rule_id = created.json()["rule"]["id"]
    test_client.patch(f"/api/rules/{rule_id}/toggle")
    test_client.post("/ingest/synthetic")

    filtered = test_client.get(
        "/cases",
        params={"typology": "HIGH_RISK_JURISDICTION", "rule_id": rule_id},
    )
    assert filtered.status_code == 200
    cases = filtered.json()
    assert len(cases) == 3
    assert all(rule_id in c["rule_ids"] for c in cases)
    assert all("RU/BY High-Value Wire Filter Test" in c["rule_names"] for c in cases)

    html = test_client.get("/").text
    assert "filter-rule" in html
    assert "syncRuleFilterOptions" in html


def test_api_rejects_reopening_closed_case_with_400(client) -> None:
    """Verify PATCH /cases/{id} returns 400 when attempting to reopen a CLOSED case."""
    test_client, _ = client
    test_client.post(
        "/ingest",
        json=[
            {
                "tx_id": "TX_API_NO_REOPEN",
                "customer_id": "CUST_API_NO_REOPEN",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "KP",
                "amount": 2500.0,
            }
        ],
    )
    case_id = test_client.get("/cases").json()[0]["case_id"]
    bad_fp = test_client.patch(
        f"/cases/{case_id}",
        json={"status": "CLOSED", "disposition": "FALSE_POSITIVE"},
    )
    assert bad_fp.status_code == 400
    assert "False Positive" not in test_client.get("/").text

    close_res = test_client.patch(
        f"/cases/{case_id}",
        json={"status": "CLOSED", "disposition": "CLOSED_NO_ACTION"},
    )
    assert close_res.status_code == 200

    reopen_res = test_client.patch(f"/cases/{case_id}", json={"status": "IN_REVIEW"})
    assert reopen_res.status_code == 400
    assert "Closed cases" in reopen_res.json()["detail"]

    html = test_client.get("/").text
    assert "cannot be reopened" in html


def test_api_serves_system_visuals_and_console_embeds_architecture_tab(client) -> None:
    """Verify GET /system-visuals serves live-syncing visuals and UI embeds it under Pipeline Flow."""
    test_client, _ = client

    vis_res = test_client.get("/system-visuals")
    assert vis_res.status_code == 200
    assert "text/html" in vis_res.headers["content-type"]
    vis_html = vis_res.text
    assert "syncLiveTelemetry" in vis_html
    assert "Seed 42" in vis_html
    assert "Seed 202605" not in vis_html
    assert "BATCH ROWS" in vis_html
    assert 'data-scenario="rules"' not in vis_html
    assert "scope-strip" in vis_html
    assert "Arrow connections" in vis_html
    assert "What this block does not do" in vis_html
    assert "conn-detail" in vis_html
    assert '<details class="conn-item">' in vis_html

    console_html = test_client.get("/").text
    assert "Pipeline Flow &amp; Architecture" in console_html
    assert 'src="/system-visuals"' in console_html


def test_ui_full_width_and_collapsible_sidebars(client) -> None:
    """Verify Console uses full width and both Console and Visuals support collapsible sidebars."""
    test_client, _ = client

    console_html = test_client.get("/").text
    assert "btn-toggle-sidebar" in console_html
    assert ".sidebar.collapsed" in console_html
    assert "max-width: 1360px" not in console_html
    assert "height:86vh" in console_html

    vis_html = test_client.get("/system-visuals").text
    assert "btn-toggle-palette" in vis_html
    assert "palette-collapsed" in vis_html
    assert "Hide Left" in vis_html
    assert "Hide Right" in vis_html
    assert ".workspace.inspector-collapsed .inspector" in vis_html


def test_api_transactions_filters_in_case_and_no_alerts_with_pagination(client) -> None:
    """Verify GET /transactions filters all, in_case, no_alerts, and search with pagination."""
    test_client, _ = client
    test_client.post(
        "/ingest",
        json=[
            {
                "tx_id": "TX_LEDGER_ALERT",
                "customer_id": "CUST_LEDGER_1",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 3000.0,
            },
            {
                "tx_id": "TX_LEDGER_CLEAN",
                "customer_id": "CUST_LEDGER_2",
                "timestamp": "2026-12-14T10:05:00Z",
                "tx_type": "ach",
                "direction": "inbound",
                "channel": "online",
                "country": "US",
                "amount": 250.0,
            },
        ],
    )

    all_res = test_client.get("/transactions", params={"filter": "all"})
    assert all_res.status_code == 200
    assert all_res.json()["total"] == 2

    in_case = test_client.get("/transactions", params={"filter": "in_case"}).json()
    assert in_case["total"] == 1
    assert in_case["items"][0]["tx_id"] == "TX_LEDGER_ALERT"
    assert in_case["items"][0]["case_id"] is not None

    no_alerts = test_client.get("/transactions", params={"filter": "no_alerts"}).json()
    assert no_alerts["total"] == 1
    assert no_alerts["items"][0]["tx_id"] == "TX_LEDGER_CLEAN"
    assert no_alerts["items"][0]["alert_count"] == 0

    searched = test_client.get("/transactions", params={"search": "TX_LEDGER_CLEAN"}).json()
    assert searched["total"] == 1
    assert searched["items"][0]["tx_id"] == "TX_LEDGER_CLEAN"


def test_api_ingest_runs_tracks_duplicates_skipped_and_ui_has_ledger(client) -> None:
    """Verify GET /ingest/runs reports duplicates_skipped and UI includes transaction ledger."""
    test_client, _ = client
    row = {
        "tx_id": "TX_RUN_LOG_1",
        "customer_id": "CUST_RUN_LOG",
        "timestamp": "2026-12-14T10:00:00Z",
        "tx_type": "ach",
        "direction": "inbound",
        "channel": "online",
        "country": "US",
        "amount": 100.0,
    }
    test_client.post("/ingest", json=[row])
    test_client.post("/ingest", json=[row])

    runs_res = test_client.get("/ingest/runs")
    assert runs_res.status_code == 200
    runs = runs_res.json()
    assert len(runs) == 2
    assert runs[0]["duplicates_skipped"] == 1
    assert runs[1]["inserted"] == 1

    html = test_client.get("/").text
    assert "btn-kpi-transactions" in html
    assert "view-transactions" in html
    assert "ingest-runs-tbody" in html


def test_api_backtest_simulates_disabled_rules_without_mutating_prod_tables(client) -> None:
    """Verify POST /api/backtest scans historical transactions for disabled rules without writing to PROD tables."""
    test_client, _ = client
    created = test_client.post(
        "/api/rules",
        json={
            "name": "RU/BY Outbound Wire Backtest",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "HIGH",
            "logic": "ALL",
            "conditions": [
                {"field": "tx_type", "op": "==", "value": "wire"},
                {"field": "direction", "op": "==", "value": "outbound"},
                {"field": "country", "op": "in", "value": ["RU", "BY"]},
                {"field": "amount", "op": ">=", "value": 5000},
            ],
        },
    )
    assert created.status_code == 201
    disabled_rule_id = created.json()["rule"]["id"]
    assert created.json()["rule"]["enabled"] is False

    test_client.post(
        "/ingest",
        json=[
            {
                "tx_id": "TX_BT_API_1",
                "customer_id": "CUST_BT_API_1",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "RU",
                "amount": 7500.0,
            },
            {
                "tx_id": "TX_BT_API_BAD",
                "customer_id": "CUST_BT_API_2",
                "timestamp": "2026-12-14T10:00:00",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "US",
                "amount": 100.0,
            },
        ],
    )

    before_overview = test_client.get("/overview").json()
    before_cases = test_client.get("/cases").json()
    before_quarantine = test_client.get("/quarantine").json()

    bt_res = test_client.post("/api/backtest", json={"rule_ids": [disabled_rule_id]})
    assert bt_res.status_code == 200
    data = bt_res.json()
    assert data["transactions_scanned"] == 1
    assert data["simulated_hits"] == 1
    assert data["existing_alerts"] == 0
    assert data["new_hits"] == 1
    assert data["dropped_hits"] == 0
    assert data["affected_customers"] == 1
    assert data["flagged_volume"] == 7500.0
    assert data["hits"][0]["status"] == "NEW_SIMULATED"
    assert data["hits"][0]["rule_id"] == disabled_rule_id
    assert len(data["ruleset_hash"]) == 64

    # Default POST /api/backtest (no body) evaluates all rules including disabled ones.
    bt_all = test_client.post("/api/backtest")
    assert bt_all.status_code == 200
    assert disabled_rule_id in bt_all.json()["selected_rule_ids"]
    assert bt_all.json()["new_hits"] == 1

    # PROD tables must remain completely unchanged.
    assert test_client.get("/overview").json() == before_overview
    assert test_client.get("/cases").json() == before_cases
    assert test_client.get("/quarantine").json() == before_quarantine


def test_api_backtest_rejects_invalid_rule_ids_and_ui_has_backtest_view(client) -> None:
    """Verify POST /api/backtest validates rule_ids and UI serves the Backtest view."""
    test_client, _ = client
    bad_res = test_client.post("/api/backtest", json={"rule_ids": [123]})
    assert bad_res.status_code == 400
    assert "rule_ids" in bad_res.json()["detail"]

    empty_res = test_client.post("/api/backtest", json={"rule_ids": []})
    assert empty_res.status_code == 200
    assert empty_res.json()["simulated_hits"] == 0

    html = test_client.get("/").text
    assert "view-backtest" in html
    assert "btn-run-backtest" in html
    assert "bt-kpi-new" in html


def test_ui_persona_switcher_settings_and_backtest_kpi_styles(client) -> None:
    """Verify UI exposes persona switcher, Settings view, reset confirmation modal, and Backtest KPI styles."""
    test_client, _ = client
    html = test_client.get("/").text

    assert "persona-switcher" in html
    assert 'data-persona="analyst"' in html
    assert 'data-persona="manager"' in html
    assert 'data-persona="engineering"' in html
    assert "view-settings" in html
    assert "reset-db-modal-backdrop" in html
    assert ".kpi-card" in html
    assert ".kpi-value" in html


def test_dormant_ru_by_rows_trigger_disabled_backtest_without_mutating_history(client) -> None:
    """Verify dormant RU/BY wires let disabled-rule backtesting return hits without mutating history."""
    test_client, _ = client

    ingest_res = test_client.post("/ingest/synthetic")
    assert ingest_res.status_code == 200
    assert ingest_res.json()["overview"]["alerts_generated"] == 39
    assert ingest_res.json()["overview"]["active_cases"] == 14

    created = test_client.post(
        "/api/rules",
        json={
            "name": "RU/BY Outbound Wire Watch",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "HIGH",
            "logic": "ALL",
            "conditions": [
                {"field": "tx_type", "op": "==", "value": "wire"},
                {"field": "direction", "op": "==", "value": "outbound"},
                {"field": "country", "op": "in", "value": ["RU", "BY"]},
                {"field": "amount", "op": ">=", "value": 5000},
            ],
        },
    )
    assert created.status_code == 201
    rule_id = created.json()["rule"]["id"]
    assert created.json()["rule"]["enabled"] is False

    bt_res = test_client.post("/api/backtest", json={"rule_ids": [rule_id]})
    assert bt_res.status_code == 200
    bt_data = bt_res.json()
    assert bt_data["new_hits"] == 6
    assert bt_data["affected_customers"] == 3

    after_overview = test_client.get("/overview").json()
    assert after_overview["alerts_generated"] == 39
    assert after_overview["active_cases"] == 14

    baseline_batch = generate_dataset(total_rows=5000, seed=42)
    enabled_ru_by_ruleset = {
        "aggregates": {},
        "rules": [
            {
                "id": rule_id,
                "typology": "HIGH_RISK_JURISDICTION",
                "severity": "HIGH",
                "enabled": True,
                "rule_version": 1,
                "logic": "ALL",
                "conditions": [
                    {"field": "tx_type", "op": "==", "value": "wire"},
                    {"field": "direction", "op": "==", "value": "outbound"},
                    {"field": "country", "op": "in", "value": ["RU", "BY"]},
                    {"field": "amount", "op": ">=", "value": 5000},
                ],
            }
        ],
    }
    after_enable_batch = generate_dataset(total_rows=5000, seed=42, ruleset=enabled_ru_by_ruleset)
    assert after_enable_batch == baseline_batch


def test_ui_case_dossier_includes_readable_why_summary(client) -> None:
    """Verify Case Dossier renders a plain-English Why summary and per-alert breach narratives."""
    test_client, _ = client
    html = test_client.get("/").text

    assert "why-summary-box" in html
    assert "summarizeCaseWhy" in html
    assert "summarizeAlertBreach" in html


def test_ui_decision_pipeline_has_guarantees_and_before_after_transforms(client) -> None:
    """Verify Decision Pipeline Architecture view shows Key Guarantee, BEFORE/AFTER cards, and stage deep-links."""
    test_client, _ = client
    html = test_client.get("/").text

    assert "Decision Pipeline Architecture" in html
    assert "Key Guarantee" in html
    assert "transform-box" in html
    assert "BEFORE" in html
    assert "AFTER" in html
    assert "data-stage-jump" in html


def test_run_all_serve_runs_cli_verification_before_uvicorn(monkeypatch) -> None:
    """Verify run_all.main(['--serve']) runs CLI verification before starting uvicorn."""
    calls: list[str] = []

    def fake_verify() -> int:
        calls.append("verify")
        return 0

    def fake_uvicorn_run(*args, **kwargs) -> None:
        calls.append("uvicorn")

    monkeypatch.setattr(run_all, "run_cli_verification", fake_verify)
    monkeypatch.setattr(run_all.uvicorn, "run", fake_uvicorn_run)

    rc = run_all.main(["--serve"])
    assert rc == 0
    assert calls == ["verify", "uvicorn"]


def test_run_all_serve_aborts_if_cli_verification_fails(monkeypatch) -> None:
    """Verify run_all.main(['--serve']) stops without starting uvicorn when verification fails."""
    uvicorn_called = False

    def fake_verify() -> int:
        return 1

    def fake_uvicorn_run(*args, **kwargs) -> None:
        nonlocal uvicorn_called
        uvicorn_called = True

    monkeypatch.setattr(run_all, "run_cli_verification", fake_verify)
    monkeypatch.setattr(run_all.uvicorn, "run", fake_uvicorn_run)

    rc = run_all.main(["--serve"])
    assert rc == 1
    assert uvicorn_called is False


def test_api_patch_case_includes_contributing_transactions(client) -> None:
    """Verify PATCH /cases/{case_id} attaches contributing_transactions to every alert."""
    test_client, _ = client
    ingest_res = test_client.post(
        "/ingest",
        json=[
            {
                "tx_id": "TX_PATCH_CONTRIB_1",
                "customer_id": "CUST_PATCH_CONTRIB",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "IR",
                "amount": 2500.0,
            }
        ],
    )
    assert ingest_res.status_code == 200

    case_id = test_client.get("/cases").json()[0]["case_id"]
    patch_res = test_client.patch(
        f"/cases/{case_id}",
        json={"status": "CLOSED", "disposition": "CLOSED_NO_ACTION", "notes": "Reviewed"},
    )
    assert patch_res.status_code == 200
    dossier = patch_res.json()
    assert dossier["status"] == "CLOSED"
    assert len(dossier["alerts"]) == 1
    for alert in dossier["alerts"]:
        expected_ids = alert["evidence"]["contributing_tx_ids"]
        actual_ids = [tx["tx_id"] for tx in alert["contributing_transactions"]]
        assert actual_ids == expected_ids


def test_ruleset_version_auto_bumps_on_create_toggle_delete_and_stamps_evidence(client) -> None:
    """Verify ruleset_version increments on create, toggle, and delete and stamps alert evidence."""
    from aml.ruleset import bump_ruleset_version

    test_client, _ = client
    v0 = test_client.get("/rules").json()["version"]
    v1 = bump_ruleset_version(v0)
    v2 = bump_ruleset_version(v1)
    v3 = bump_ruleset_version(v2)

    created = test_client.post(
        "/api/rules",
        json={
            "name": "Version Bump Wire Watch",
            "typology": "HIGH_RISK_JURISDICTION",
            "severity": "HIGH",
            "logic": "ALL",
            "conditions": [
                {"field": "tx_type", "op": "==", "value": "wire"},
                {"field": "direction", "op": "==", "value": "outbound"},
                {"field": "country", "op": "in", "value": ["CU"]},
                {"field": "amount", "op": ">=", "value": 4000},
            ],
        },
    )
    assert created.status_code == 201
    assert created.json()["ruleset_version"] == v1
    assert test_client.get("/overview").json()["ruleset_version"] == v1
    assert test_client.get("/rules").json()["version"] == v1
    rule_id = created.json()["rule"]["id"]

    toggled = test_client.patch(f"/api/rules/{rule_id}/toggle")
    assert toggled.status_code == 200
    assert toggled.json()["ruleset_version"] == v2
    toggled_hash = toggled.json()["ruleset_hash"]

    ingest_res = test_client.post(
        "/ingest",
        json=[
            {
                "tx_id": "TX_VER_STAMP_1",
                "customer_id": "CUST_VER_STAMP_1",
                "timestamp": "2026-12-14T10:00:00Z",
                "tx_type": "wire",
                "direction": "outbound",
                "channel": "online",
                "country": "CU",
                "amount": 5500.0,
            }
        ],
    )
    assert ingest_res.status_code == 200

    case_id = test_client.get("/cases").json()[0]["case_id"]
    dossier = test_client.get(f"/cases/{case_id}").json()
    matched = [a for a in dossier["alerts"] if a["rule_id"] == rule_id]
    assert len(matched) == 1
    assert matched[0]["evidence"]["ruleset_version"] == v2
    assert matched[0]["evidence"]["rule_version"] == 1
    assert matched[0]["evidence"]["ruleset_hash"] == toggled_hash

    deleted = test_client.delete(f"/api/rules/{rule_id}")
    assert deleted.status_code == 200
    assert deleted.json()["ruleset_version"] == v3


def test_api_cases_sorts_by_severity_earliest_opened_and_flagged_volume(client) -> None:
    """Verify GET /cases orders ties by flagged_volume DESC and UI displays FinCEN 30-day SLA sort note."""
    test_client, _ = client
    test_client.post("/ingest/synthetic")

    cases = test_client.get("/cases").json()
    assert len(cases) >= 2

    sev_rank = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}
    for prev, curr in zip(cases, cases[1:]):
        prev_sev = sev_rank.get(prev["severity"], 0)
        curr_sev = sev_rank.get(curr["severity"], 0)
        assert prev_sev >= curr_sev
        if prev_sev == curr_sev:
            assert prev["created_at"] <= curr["created_at"]
            if prev["created_at"] == curr["created_at"]:
                assert prev["flagged_volume"] >= curr["flagged_volume"]

    html = test_client.get("/").text
    assert "FinCEN 30-day SLA" in html
    assert "case-sort-note" in html


def test_api_test_summary_reports_live_counts_and_reflects_new_tests(tmp_path: Path) -> None:
    """Verify GET /api/test-summary reports live test counts and updates when new tests are added."""
    rules_copy = tmp_path / "rules.yaml"
    rules_copy.write_text(BASELINE_RULES_YAML, encoding="utf-8")

    app = api.create_app(db_path=tmp_path / "real.db", rules_path=rules_copy)
    with TestClient(app) as real_client:
        res = real_client.get("/api/test-summary")
        assert res.status_code == 200
        data = res.json()
        for key in ("total_tests", "test_files", "engine_tests", "api_ui_tests", "other_tests", "files"):
            assert key in data
        assert data["total_tests"] == data["engine_tests"] + data["api_ui_tests"] + data["other_tests"]
        assert data["test_files"] >= 2
        assert data["engine_tests"] >= 20
        assert data["api_ui_tests"] >= 30

    custom_tests = tmp_path / "custom_tests"
    custom_tests.mkdir()
    (custom_tests / "test_engine.py").write_text("def test_one():\n    pass\n", encoding="utf-8")
    (custom_tests / "test_api_and_generator.py").write_text(
        "def test_a():\n    pass\n\ndef test_b():\n    pass\n",
        encoding="utf-8",
    )

    app2 = api.create_app(db_path=tmp_path / "custom.db", rules_path=rules_copy, tests_dir=custom_tests)
    with TestClient(app2) as custom_client:
        first = custom_client.get("/api/test-summary").json()
        assert first["total_tests"] == 3
        assert first["engine_tests"] == 1
        assert first["api_ui_tests"] == 2
        assert first["other_tests"] == 0
        assert first["test_files"] == 2

        (custom_tests / "test_engine.py").write_text(
            "def test_one():\n    pass\n\ndef test_two():\n    pass\n",
            encoding="utf-8",
        )
        (custom_tests / "test_extra.py").write_text(
            "def test_extra_case():\n    pass\n",
            encoding="utf-8",
        )

        second = custom_client.get("/api/test-summary").json()
        assert second["total_tests"] == 5
        assert second["engine_tests"] == 2
        assert second["api_ui_tests"] == 2
        assert second["other_tests"] == 1
        assert second["test_files"] == 3


def test_system_visuals_includes_test_architecture_tab_and_live_test_sync(client) -> None:
    """Verify /system-visuals exposes the Test Architecture tab with three pills and live sync."""
    test_client, _ = client
    vis_res = test_client.get("/system-visuals")
    assert vis_res.status_code == 200
    vis_html = vis_res.text

    assert 'data-scenario="tests"' in vis_html
    assert "2. Test Architecture" in vis_html
    assert "Full Verification Gate" in vis_html
    assert "Engine Unit Suite" in vis_html
    assert "API & UI Contract Suite" in vis_html
    assert "/api/test-summary" in vis_html
    assert "Isolated Test Sandbox" in vis_html
    assert "Production State (Never Touched)" in vis_html

    for node_label in (
        "CLI Startup Gate",
        "Pytest Runner",
        "Pytest Fixtures",
        "Seed 42 Generator",
        "Engine Unit Suite",
        "API & UI Contract Suite",
        "Temp SQLite & YAML",
        "Prod DB & Rules Guard",
    ):
        assert node_label in vis_html

    for tel_label in ("TOTAL TESTS", "TEST FILES", "ISOLATION", "SMOKE BATCH", "SERVE GATE"):
        assert tel_label in vis_html


def test_system_visuals_has_variant_briefs_and_collapsed_defaults(client) -> None:
    """Verify /system-visuals shows path difference briefs and defaults left and bottom panels collapsed."""
    test_client, _ = client
    vis_res = test_client.get("/system-visuals")
    assert vis_res.status_code == 200
    vis_html = vis_res.text

    assert 'id="variant-brief"' in vis_html
    assert "Unlike CLI Verifier" in vis_html
    assert "Stops at Quarantine" in vis_html
    assert "Stops at the SQLite Ledger" in vis_html
    assert "Bypasses the CLI gate" in vis_html

    assert 'class="workspace palette-collapsed" id="workspace-grid"' in vis_html
    assert "paletteCollapsed: true" in vis_html
    assert 'id="btn-toggle-palette"' in vis_html
    assert "Show Left" in vis_html

    assert 'class="bottom-drawer collapsed" id="bottom-drawer"' in vis_html
    assert 'id="btn-toggle-bottom"' in vis_html
    assert "Show KPIs &amp; Scope" in vis_html
    assert "Hide KPIs & Scope" in vis_html


def test_system_visuals_edges_are_clickable_with_why_useful_and_without_it(client) -> None:
    """Verify arrow pills are clickable and explain why each connection is useful and what breaks without it."""
    test_client, _ = client
    vis_res = test_client.get("/system-visuals")
    assert vis_res.status_code == 200
    vis_html = vis_res.text

    assert "data-edge-id=" in vis_html
    assert "selectedEdgeId" in vis_html
    assert "Why it is useful" in vis_html
    assert "What breaks without it" in vis_html
    assert "whyUseful:" in vis_html
    assert "withoutIt:" in vis_html
    assert "edge-pill" in vis_html
    assert "RLock" in vis_html and "database is locked" in vis_html
    assert "REST JSON" in vis_html and "raw Python tracebacks" in vis_html
