"""Serve the FastAPI BSA Analyst Console API and static web interface.

Provides create_app(db_path, rules_path) with lifespan cleanup and uniform JSON error responses.
"""

import ast
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from typing import Any

from fastapi import Body, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
import yaml

from aml.dataset_generator import generate_dataset
from aml.engine import AMLEngine, CaseNotFound
from aml.ruleset import VALID_SEVERITIES, bump_ruleset_version, validate_ruleset

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"
SYSTEM_VISUALS = Path(__file__).parent / "docs" / "system-visuals.html"
TESTS_DIR = Path(__file__).parent / "tests"

COUNTRY_LABELS = {
    "IR": "Iran (IR)",
    "KP": "North Korea (KP)",
    "SY": "Syria (SY)",
    "MM": "Myanmar (MM)",
    "RU": "Russia (RU)",
    "BY": "Belarus (BY)",
    "CU": "Cuba (CU)",
    "AF": "Afghanistan (AF)",
    "VE": "Venezuela (VE)",
    "US": "United States (US)",
    "GB": "United Kingdom (GB)",
    "CA": "Canada (CA)",
    "DE": "Germany (DE)",
    "SG": "Singapore (SG)",
    "FR": "France (FR)",
    "JP": "Japan (JP)",
}

V1_TOPOLOGY_PROFILES = {
    "STRUCTURING": {
        "label": "Cash Structuring",
        "example_name": "Cash Structuring (5-Day Rolling)",
        "default_severity": "HIGH",
        "default_logic": "ALL",
        "typical_logic": "ALL conditions must match (cash_deposit, $8,000-$9,999, 3+ in 5 days)",
        "illustrative_threshold": "$8,000 <= amount < $10,000 and 5-day count >= 3",
        "window": "5-day rolling window [T - 5d, T]",
        "mandatory_fields": ["tx_type", "amount"],
        "key_caveat": "Exclude exact $10,000 deposits so CTR-reported cash is not double-counted.",
    },
    "HIGH_RISK_JURISDICTION": {
        "label": "High-Risk Jurisdiction",
        "example_name": "High-Risk Corridor Transfer",
        "default_severity": "CRITICAL",
        "default_logic": "ALL",
        "typical_logic": "Country in sanctioned/high-risk list AND amount >= threshold",
        "illustrative_threshold": "country in [IR, KP, SY, MM] and amount >= $1,000",
        "window": "Single transaction evaluation",
        "mandatory_fields": ["country", "amount"],
        "key_caveat": "Maintain an explicit country list and non-zero amount floor to reduce noise.",
    },
}

FIELD_DEFINITIONS = {
    "tx_type": {
        "label": "Transaction Type",
        "type": "enum",
        "operators": ["==", "!=", "in", "not_in"],
        "options": ["cash_deposit", "wire", "ach", "card"],
        "value_labels": {
            "cash_deposit": "Cash Deposit",
            "wire": "Wire Transfer (WIRE)",
            "ach": "ACH Transfer (ACH)",
            "card": "Card Payment",
        },
    },
    "direction": {
        "label": "Direction",
        "type": "enum",
        "operators": ["==", "!=", "in", "not_in"],
        "options": ["inbound", "outbound"],
        "value_labels": {"inbound": "Inbound", "outbound": "Outbound"},
    },
    "channel": {
        "label": "Channel",
        "type": "enum",
        "operators": ["==", "!=", "in", "not_in"],
        "options": ["branch", "online", "mobile", "atm"],
        "value_labels": {"branch": "Branch", "online": "Online", "mobile": "Mobile", "atm": "ATM"},
    },
    "country": {
        "label": "Country",
        "type": "enum",
        "operators": ["in", "not_in", "==", "!="],
        "options": list(COUNTRY_LABELS.keys()),
        "value_labels": COUNTRY_LABELS,
    },
    "amount": {
        "label": "Amount (USD)",
        "type": "number",
        "operators": [">=", "<=", ">", "<", "==", "!="],
        "min": 0,
        "step": 100,
    },
    "structuring_tx_count_5d": {
        "label": "5-Day Structuring Count",
        "type": "number",
        "operators": [">=", "<=", ">", "<", "=="],
        "min": 1,
        "step": 1,
    },
}


def _error(status: int, message: str, detail: Any) -> JSONResponse:
    """Build a uniform JSON error payload with an explicit HTTP status code."""
    return JSONResponse({"error": message, "detail": detail}, status_code=status)


def _compute_overview(engine: AMLEngine) -> dict[str, Any]:
    """Read live KPI counters, case breakdowns, and active ruleset metadata under engine.lock."""
    with engine.lock:
        run_count = engine.conn.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0]
        tx_count = engine.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        duplicates_skipped = engine.conn.execute(
            "SELECT COALESCE(SUM(duplicates_skipped), 0) FROM ingest_runs"
        ).fetchone()[0]
        quarantined_count = engine.conn.execute(
            "SELECT COUNT(*) FROM quarantined_transactions"
        ).fetchone()[0]
        alerts_count = engine.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
        monitored_customers = engine.conn.execute(
            "SELECT COUNT(DISTINCT customer_id) FROM transactions"
        ).fetchone()[0]
        open_cases = engine.conn.execute(
            "SELECT COUNT(*) FROM cases WHERE status = 'OPEN'"
        ).fetchone()[0]
        in_review_cases = engine.conn.execute(
            "SELECT COUNT(*) FROM cases WHERE status = 'IN_REVIEW'"
        ).fetchone()[0]
        closed_cases = engine.conn.execute(
            "SELECT COUNT(*) FROM cases WHERE status = 'CLOSED'"
        ).fetchone()[0]
        sar_escalations = engine.conn.execute(
            "SELECT COUNT(*) FROM cases WHERE disposition = 'SAR_ESCALATED'"
        ).fetchone()[0]

        version = (engine.ruleset or {}).get("version", "1.0.0")
        return {
            "has_run": run_count > 0,
            "transactions_evaluated": tx_count,
            "duplicates_skipped": duplicates_skipped,
            "quarantined_count": quarantined_count,
            "alerts_generated": alerts_count,
            "active_cases": open_cases + in_review_cases,
            "open_cases": open_cases,
            "in_review_cases": in_review_cases,
            "sar_escalations": sar_escalations,
            "closed_cases": closed_cases,
            "monitored_customers": monitored_customers,
            "ruleset_version": version,
            "ruleset_hash": engine.ruleset_hash or "",
        }


def _enrich_cases(engine: AMLEngine, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach flagged_volume, typologies, rule_ids, rule_names, and last_alert_at to queued cases."""
    if not cases:
        return []
    rules_list = (engine.ruleset or {}).get("rules", [])
    typology_map = {rule["id"]: rule.get("typology", rule["id"]) for rule in rules_list}
    rule_name_map = {rule["id"]: rule.get("name", rule["id"]) for rule in rules_list}
    case_ids = [c["case_id"] for c in cases]
    placeholders = ",".join("?" for _ in case_ids)
    by_case: dict[str, list[Any]] = {cid: [] for cid in case_ids}
    with engine.lock:
        alert_rows = engine.conn.execute(
            f"""SELECT a.case_id, a.rule_id, a.created_at, t.amount
                FROM alerts a
                LEFT JOIN transactions t ON t.tx_id = a.tx_id
                WHERE a.case_id IN ({placeholders})
                ORDER BY a.created_at DESC""",
            case_ids,
        ).fetchall()
    for row in alert_rows:
        by_case[row["case_id"]].append(row)

    enriched: list[dict[str, Any]] = []
    for case in cases:
        rows = by_case.get(case["case_id"], [])
        typologies = list(
            dict.fromkeys(typology_map.get(r["rule_id"], r["rule_id"]) for r in rows)
        )
        rule_ids = list(dict.fromkeys(r["rule_id"] for r in rows))
        rule_names = [rule_name_map.get(rid, rid) for rid in rule_ids]
        flagged_volume = float(sum(r["amount"] or 0.0 for r in rows))
        last_alert_at = rows[0]["created_at"] if rows else case["created_at"]
        enriched.append(
            {
                **case,
                "typologies": typologies,
                "rule_ids": rule_ids,
                "rule_names": rule_names,
                "flagged_volume": flagged_volume,
                "last_alert_at": last_alert_at,
            }
        )
    return enriched


def _validate_rule_condition(cond: Any) -> dict[str, Any]:
    """Validate one rule condition against FIELD_DEFINITIONS and operator value types."""
    if not isinstance(cond, dict):
        raise ValueError("Each condition must be an object")
    field = str(cond.get("field") or "").strip()
    op = str(cond.get("op") or "").strip()
    value = cond.get("value")
    field_def = FIELD_DEFINITIONS.get(field)
    if field_def is None:
        raise ValueError(f"Unsupported rule field: {field!r}")
    if op not in field_def["operators"]:
        raise ValueError(f"Operator {op!r} is not allowed for field {field!r}")
    if op in ("in", "not_in"):
        if not isinstance(value, list) or not value:
            raise ValueError(f"Operator {op!r} requires a non-empty list")
    elif field_def["type"] == "number":
        # Reject bool explicitly first because bool subclasses int in Python.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Numeric field {field!r} requires a number")
    return {"field": field, "op": op, "value": value}


def _validate_new_rule_payload(payload: dict[str, Any], existing_ids: set[str]) -> dict[str, Any]:
    """Validate and normalize an incoming rule creation payload before writing rules.yaml."""
    if not isinstance(payload, dict):
        raise ValueError("Rule payload must be a JSON object")

    # 1. Resolve rule ID (auto-generate RULE_<UPPER_SNAKE> if omitted) and check uniqueness.
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("Rule 'name' is required")
    raw_id = str(payload.get("id") or "").strip()
    if raw_id:
        rule_id = raw_id.upper()
    else:
        slug = re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")
        if not slug:
            raise ValueError("Rule 'name' must contain alphanumeric characters")
        rule_id = f"RULE_{slug}"
    if rule_id in existing_ids:
        raise ValueError(f"Rule ID already exists: {rule_id}")

    # 2. Validate typology, severity, and logic mode against v1 schema.
    typology = str(payload.get("typology") or "").strip().upper()
    if typology not in V1_TOPOLOGY_PROFILES:
        raise ValueError(f"Unsupported v1 typology: {typology!r}")
    severity = str(payload.get("severity") or "").strip().upper()
    if severity not in VALID_SEVERITIES:
        raise ValueError(f"Invalid severity: {severity!r}")
    logic = str(payload.get("logic") or "ALL").strip().upper()
    if logic not in ("ALL", "ANY"):
        raise ValueError("Logic must be 'ALL' or 'ANY'")

    # 3. Validate each condition type and reject bool numbers or empty set targets.
    conditions = payload.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        raise ValueError("Rule requires at least one condition")
    cleaned_conditions = [_validate_rule_condition(cond) for cond in conditions]

    # 4. Assemble the immutable v1 rule dictionary, defaulting enabled to False so new rules are reviewed before activation.
    return {
        "id": rule_id,
        "name": name,
        "typology": typology,
        "severity": severity,
        "enabled": bool(payload.get("enabled", False)),
        "rule_version": 1,
        "logic": logic,
        "conditions": cleaned_conditions,
    }


def _attach_contributing_transactions(engine: AMLEngine, dossier: dict[str, Any]) -> dict[str, Any]:
    """Attach ordered contributing transaction rows to each alert in a case dossier."""
    with engine.lock:
        for alert in dossier["alerts"]:
            tx_ids = alert["evidence"].get("contributing_tx_ids", [])
            if tx_ids:
                placeholders = ",".join("?" for _ in tx_ids)
                tx_rows = engine.conn.execute(
                    f"SELECT * FROM transactions WHERE tx_id IN ({placeholders}) ORDER BY timestamp ASC",
                    tx_ids,
                ).fetchall()
                alert["contributing_transactions"] = [dict(row) for row in tx_rows]
            else:
                alert["contributing_transactions"] = []
    return dossier


def _collect_test_summary(tests_dir: Path) -> dict[str, Any]:
    """Count pytest test functions across test_*.py files without importing or executing them."""
    engine_tests = 0
    api_ui_tests = 0
    other_tests = 0
    files: list[dict[str, Any]] = []

    test_paths = sorted(tests_dir.glob("test_*.py")) if tests_dir.exists() else []
    for path in test_paths:
        count = 0
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            tree = None
        if tree is not None:
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                    count += 1
                elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                    for member in node.body:
                        if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_"):
                            count += 1
        files.append({"file": path.name, "count": count})
        if path.name == "test_engine.py":
            engine_tests += count
        elif path.name == "test_api_and_generator.py":
            api_ui_tests += count
        else:
            other_tests += count

    return {
        "total_tests": engine_tests + api_ui_tests + other_tests,
        "test_files": len(files),
        "engine_tests": engine_tests,
        "api_ui_tests": api_ui_tests,
        "other_tests": other_tests,
        "files": files,
    }


def create_app(
    db_path: str | Path = "aml.db",
    rules_path: str | Path = "config/rules.yaml",
    tests_dir: str | Path | None = None,
) -> FastAPI:
    """Create the FastAPI application wired to an isolated AMLEngine instance.

    Closes the SQLite connection on shutdown via lifespan and maps CaseNotFound (404) before ValueError (400).
    """
    resolved_rules = Path(rules_path)
    resolved_tests_dir = Path(tests_dir) if tests_dir is not None else TESTS_DIR
    engine = AMLEngine(db_path=db_path, rules_path=resolved_rules)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            engine.close()

    app = FastAPI(title="BSA AML Analyst Console API", version="1.0.0", lifespan=lifespan)

    @app.exception_handler(CaseNotFound)
    async def _handle_case_not_found(_: Request, exc: CaseNotFound) -> JSONResponse:
        # Register CaseNotFound (404) separately from ValueError (400) because CaseNotFound subclasses ValueError.
        return _error(404, "Not Found", str(exc))

    @app.exception_handler(ValueError)
    async def _handle_value_error(_: Request, exc: ValueError) -> JSONResponse:
        return _error(400, "Bad Request", str(exc))

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Flatten FastAPI/Pydantic error dicts into a readable string so UI banners never show [object Object].
        parts = [
            f"{'.'.join(str(loc) for loc in err.get('loc', ()))}: {err.get('msg', 'Invalid input')}"
            for err in exc.errors()
        ]
        return _error(422, "Validation Error", "; ".join(parts) or "Invalid request payload")

    @app.get("/", include_in_schema=False)
    def serve_console() -> HTMLResponse:
        if STATIC_INDEX.exists():
            return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))
        return HTMLResponse("<html><body><h1>BSA AML Analyst Console</h1></body></html>")

    @app.get("/system-visuals", include_in_schema=False)
    def serve_system_visuals() -> HTMLResponse:
        if SYSTEM_VISUALS.exists():
            return HTMLResponse(SYSTEM_VISUALS.read_text(encoding="utf-8"))
        return HTMLResponse("<html><body><h1>System Visuals Not Found</h1></body></html>", status_code=404)

    @app.get("/api/test-summary")
    def get_test_summary() -> dict[str, Any]:
        return _collect_test_summary(resolved_tests_dir)

    @app.get("/overview")
    def get_overview() -> dict[str, Any]:
        return _compute_overview(engine)

    @app.get("/quarantine")
    def get_quarantine() -> list[dict[str, Any]]:
        with engine.lock:
            rows = engine.conn.execute(
                "SELECT * FROM quarantined_transactions ORDER BY id DESC"
            ).fetchall()
            return [dict(row) for row in rows]

    @app.get("/rules")
    def get_rules() -> dict[str, Any]:
        with engine.lock:
            rules_yaml = resolved_rules.read_text(encoding="utf-8")
            ruleset_data = engine.ruleset or {}
            return {
                "rules_yaml": rules_yaml,
                "version": ruleset_data.get("version", "1.0.0"),
                "ruleset": ruleset_data.get("rules", []),
                "ruleset_hash": engine.ruleset_hash or "",
            }

    @app.get("/api/rules/schema")
    def get_rules_schema() -> dict[str, Any]:
        return {
            "severities": list(VALID_SEVERITIES),
            "logic_modes": ["ALL", "ANY"],
            "operators": [">=", "<=", "==", "!=", ">", "<", "in", "not_in"],
            "typologies": list(V1_TOPOLOGY_PROFILES.keys()),
            "topology_profiles": V1_TOPOLOGY_PROFILES,
            "fields": list(FIELD_DEFINITIONS.keys()),
            "field_definitions": FIELD_DEFINITIONS,
        }

    @app.patch("/api/rules/{rule_id}/toggle")
    def toggle_rule(rule_id: str) -> JSONResponse:
        with engine.lock:
            raw = yaml.safe_load(resolved_rules.read_text(encoding="utf-8"))
            target_rule = None
            for rule in raw.get("rules", []):
                if rule.get("id") == rule_id:
                    rule["enabled"] = not bool(rule.get("enabled", True))
                    target_rule = rule
                    break
            if target_rule is None:
                return _error(404, "Not Found", f"Rule not found: {rule_id}")
            raw["version"] = bump_ruleset_version(raw.get("version"))
            validate_ruleset(raw)
            resolved_rules.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            engine.reload_rules()
            return JSONResponse(
                {
                    "rule": target_rule,
                    "ruleset_version": raw["version"],
                    "ruleset_hash": engine.ruleset_hash,
                }
            )

    @app.post("/api/rules", status_code=201)
    def create_rule(payload: dict[str, Any] = Body(...)) -> JSONResponse:
        with engine.lock:
            # 1. Load current rules.yaml and collect existing rule IDs for uniqueness checks.
            raw = yaml.safe_load(resolved_rules.read_text(encoding="utf-8"))
            existing_ids = {r.get("id", "") for r in raw.get("rules", [])}

            # 2. Validate incoming rule fields, operators, and numeric/list boundaries.
            new_rule = _validate_new_rule_payload(payload, existing_ids)
            raw.setdefault("rules", []).append(new_rule)

            # 3. Run full ruleset gatekeeper validation before writing YAML and updating version/hash.
            raw["version"] = bump_ruleset_version(raw.get("version"))
            validate_ruleset(raw)
            resolved_rules.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            engine.reload_rules()
            return JSONResponse(
                {
                    "rule": new_rule,
                    "ruleset_version": raw["version"],
                    "ruleset_hash": engine.ruleset_hash,
                },
                status_code=201,
            )

    @app.put("/api/rules/{rule_id}")
    def reject_rule_update(rule_id: str) -> JSONResponse:
        return _error(
            405,
            "Method Not Allowed",
            f"Rule {rule_id} is immutable in v1; create a new rule or toggle enabled.",
        )

    @app.delete("/api/rules/{rule_id}")
    def delete_rule(rule_id: str) -> JSONResponse:
        with engine.lock:
            raw = yaml.safe_load(resolved_rules.read_text(encoding="utf-8"))
            rules = raw.get("rules", [])
            remaining = [r for r in rules if r.get("id") != rule_id]
            if len(remaining) == len(rules):
                return _error(404, "Not Found", f"Rule not found: {rule_id}")
            raw["rules"] = remaining
            raw["version"] = bump_ruleset_version(raw.get("version"))
            validate_ruleset(raw)
            resolved_rules.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            engine.reload_rules()
            return JSONResponse(
                {
                    "deleted": rule_id,
                    "ruleset_version": raw["version"],
                    "ruleset_hash": engine.ruleset_hash,
                }
            )

    @app.post("/api/backtest")
    def run_backtest(payload: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
        rule_ids: list[str] | None = None
        if payload is not None:
            if not isinstance(payload, dict):
                return _error(400, "Bad Request", "Backtest payload must be a JSON object.")
            if "rule_ids" in payload and payload["rule_ids"] is not None:
                raw_ids = payload["rule_ids"]
                if not isinstance(raw_ids, list) or not all(
                    isinstance(rid, str) and rid.strip() for rid in raw_ids
                ):
                    return _error(
                        400,
                        "Bad Request",
                        "rule_ids must be a list of non-empty rule ID strings.",
                    )
                rule_ids = raw_ids

        result = engine.backtest(rule_ids=rule_ids)
        result["ruleset_hash"] = engine.ruleset_hash or ""
        return JSONResponse(result)

    @app.get("/cases")
    def list_cases_route(
        status: str | None = Query(default=None),
        search: str | None = Query(default=None),
        typology: str | None = Query(default=None),
        rule_id: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        raw_cases = engine.list_cases(status=status)
        enriched = _enrich_cases(engine, raw_cases)
        if typology:
            t_upper = typology.upper()
            enriched = [c for c in enriched if t_upper in c["typologies"]]
        if rule_id:
            enriched = [c for c in enriched if rule_id in c["rule_ids"]]
        if search:
            q = search.strip().lower()
            enriched = [
                c
                for c in enriched
                if q in c["case_id"].lower() or q in c["customer_id"].lower()
            ]
        return enriched

    @app.get("/cases/{case_id}")
    def get_case_route(case_id: str) -> dict[str, Any]:
        dossier = engine.get_case(case_id)
        return _attach_contributing_transactions(engine, dossier)

    @app.patch("/cases/{case_id}")
    def patch_case_route(case_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        dossier = engine.update_case(
            case_id=case_id,
            status=payload.get("status"),
            assignee=payload.get("assignee"),
            disposition=payload.get("disposition"),
            notes=payload.get("notes"),
        )
        return _attach_contributing_transactions(engine, dossier)

    @app.post("/ingest")
    def ingest_batch(rows: list[dict[str, Any]] = Body(...)) -> dict[str, Any]:
        # 1. Run batch ingestion, quarantine, rule evaluation, and case routing.
        summary = engine.ingest(rows)
        # 2. Return both batch summary and refreshed overview KPIs.
        return {"ingest": summary, "overview": _compute_overview(engine)}

    @app.post("/ingest/synthetic")
    def ingest_synthetic() -> dict[str, Any]:
        batch = generate_dataset(total_rows=5000, seed=42, ruleset=engine.ruleset)
        summary = engine.ingest(batch)
        return {"ingest": summary, "overview": _compute_overview(engine)}

    @app.get("/ingest/runs")
    def list_ingest_runs() -> list[dict[str, Any]]:
        with engine.lock:
            rows = engine.conn.execute(
                "SELECT * FROM ingest_runs ORDER BY run_id DESC LIMIT 25"
            ).fetchall()
            return [dict(row) for row in rows]

    @app.get("/transactions")
    def list_transactions_route(
        filter_mode: str = Query(default="all", alias="filter"),
        search: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        if filter_mode not in ("all", "in_case", "no_alerts"):
            raise ValueError(f"Invalid transaction filter: {filter_mode!r}")

        where_sql = ""
        params: list[Any] = []
        if search and search.strip():
            q = f"%{search.strip().lower()}%"
            where_sql = "WHERE (LOWER(t.tx_id) LIKE ? OR LOWER(t.customer_id) LIKE ?)"
            params.extend([q, q])

        having_sql = ""
        if filter_mode == "in_case":
            having_sql = "HAVING COUNT(a.case_id) > 0"
        elif filter_mode == "no_alerts":
            having_sql = "HAVING COUNT(a.alert_id) = 0"

        grouped_sql = f"""
            SELECT
                t.tx_id, t.customer_id, t.timestamp, t.tx_type, t.direction,
                t.channel, t.country, t.amount,
                MAX(a.case_id) AS case_id,
                COUNT(a.alert_id) AS alert_count,
                GROUP_CONCAT(DISTINCT a.rule_id) AS rule_ids_csv
            FROM transactions t
            LEFT JOIN alerts a ON a.tx_id = t.tx_id
            {where_sql}
            GROUP BY t.tx_id
            {having_sql}
        """

        with engine.lock:
            total = engine.conn.execute(
                f"SELECT COUNT(*) FROM ({grouped_sql})", params
            ).fetchone()[0]
            rows = engine.conn.execute(
                f"{grouped_sql} ORDER BY t.timestamp DESC, t.tx_id ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()

        items = []
        for row in rows:
            item = dict(row)
            csv_ids = item.pop("rule_ids_csv", None)
            item["rule_ids"] = csv_ids.split(",") if csv_ids else []
            items.append(item)
        return {"total": total, "limit": limit, "offset": offset, "items": items}

    @app.post("/api/reset")
    def reset_runtime_db() -> dict[str, Any]:
        with engine.lock:
            for table in (
                "alerts",
                "cases",
                "transactions",
                "quarantined_transactions",
                "ingest_runs",
            ):
                engine.conn.execute(f"DELETE FROM {table}")
            engine.conn.commit()
        return {"status": "reset", "overview": _compute_overview(engine)}

    return app
