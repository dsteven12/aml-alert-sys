# aml-alert-system_v2

AML transaction monitoring engine with declarative YAML rules, rolling SQLite windows, case workflow, and a browser-based FastAPI Analyst Console.

## Design Note

This engine ingests raw payment batches, aligns every timestamp to UTC (`+00:00`), isolates malformed records into `quarantined_transactions`, and evaluates declarative rules from `config/rules.yaml` over `[T - window_days, T]` SQLite rolling windows. Triggered alerts store full pass/fail condition proof and `contributing_tx_ids` inside `alerts.evidence_json`, and route into severity-ranked customer cases (`OPEN` / `IN_REVIEW`) without ever reopening `CLOSED` cases.

## Quickstart (< 5 Minutes)

Install dependencies:

```powershell
pip install -r requirements.txt
```

Run the unit and API test suite, run the end-to-end 5,000-row CLI verifier, or launch the BSA Analyst Console:

```powershell
pytest -v
python run_all.py
python run_all.py --serve
```

Open `http://127.0.0.1:8000` when `--serve` is active (starts unseeded so KPI cards show `—` until you click **Run Pipeline**; pass `--seed` to pre-populate `aml.db`).

## Project Structure

- `aml/db.py` — 5-table SQLite schema (`transactions`, `quarantined_transactions`, `cases`, `alerts`, `ingest_runs`), idempotent inserts, and quarantine storage
- `aml/normalize.py` — UTC `+00:00` timestamp alignment, positive finite amount validation, and `FIELD_NORMALIZERS`
- `aml/ruleset.py` — Gatekeeper YAML validation, canonical SHA-256 `ruleset_hash`, and non-short-circuiting `evaluate_rule`
- `aml/engine.py` — `AMLEngine` (`RLock`), rolling SQL window aggregates, `evidence_json` snapshots, and customer case lifecycle
- `aml/dataset_generator.py` — Deterministic 5,000-row synthetic batch (`39` alerts across `14` cases, `10` duplicates, `28` malformed rows, near-miss boundaries)
- `api.py` — FastAPI `create_app(db_path, rules_path)` factory with uniform `_error` responses and `/api/rules/schema`
- `static/index.html` — Zero-build BSA Analyst Console (Case Queue, 3-tab Case Dossier, Typed Rule Builder, Pipeline Flow, Quarantine & API, Demo Tour)
- `run_all.py` — One-command verifier and `--serve` launcher
- `docs/` — Architectural decisions (`docs/decisions/ADR-001`..`003`) and interactive system visual (`docs/system-visuals.html`)

## Customer Assumptions

- **Selected v1 Topologies:** `STRUCTURING` (`cash_deposit`, `$8,000 <= amount < $10,000`, `count >= 3` in 5 days) and `HIGH_RISK_JURISDICTION` (`country in [IR, KP, SY, MM]`, `amount >= $1,000`).
- **CTR Exclusion:** Exact `$10,000` cash deposits are excluded (`amount < 10000`) so Currency Transaction Report events are not double-counted as structuring.
- **Immutability & Auditability:** Rules are immutable once created (`PUT` returns `405`); analysts toggle `enabled` or create new rules, while historical alerts keep their `ruleset_hash` snapshot.
- **Case Closure:** Closing a case requires an approved `disposition` (`CLOSED_NO_ACTION`, `SAR_ESCALATED`, or `FALSE_POSITIVE`), and `CLOSED` cases never reopen automatically.

## Tradeoffs & Deferred Scope

- **SQLite + RLock vs. External Database ([ADR-001](docs/decisions/ADR-001-sqlite-rlock.md)):** Embedded SQLite gives zero-config ACID persistence for single-node v1; multi-node horizontal scaling is deferred.
- **Zero-Build Single HTML File vs. React/Vite ([ADR-002](docs/decisions/ADR-002-zero-build-html.md)):** Serving `static/index.html` directly from FastAPI eliminates Node build tooling in exchange for keeping UI code in one structured file.
- **Rolling SQL Windows vs. Pre-Aggregated State ([ADR-003](docs/decisions/ADR-003-rolling-sql-windows.md)):** Querying indexed `(customer_id, timestamp)` ranges guarantees exact `[T - window_days, T]` auditability at v1 volume.
- **Deferred Scope:** Shadow Mode, Backtesting, authentication/RBAC, and streaming message brokers are excluded from v1.

## AI Notes

- Built incrementally via feature-branch TDD (`feat/ingest-and-schema` -> `feat/rules-and-windows` -> `feat/case-workflow` -> `feat/ui-and-runner` -> `feat/docs-and-visuals`), pausing after each micro-slice (`Red -> Green -> Commit`) and running subagent 5-axis reviews before merging to `main`.
- Caught and guarded key edge cases: Python `bool` subclassing `int` in numeric rule bounds, timezone-naive timestamps shifting rolling windows, mixed-case aggregate SQL filters, and `CaseNotFound` (`404`) precedence before `ValueError` (`400`).
