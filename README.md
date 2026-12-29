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
- `aml/engine.py` — `AMLEngine` (`RLock`), rolling SQL window aggregates, `evidence_json` snapshots, customer case lifecycle, and read-only `backtest()`
- `aml/dataset_generator.py` — Deterministic 5,000-row synthetic batch (`39` alerts across `14` cases, `10` duplicates, `28` malformed rows, near-miss boundaries, dormant `RU`/`BY` corridor history, and dynamic custom-rule rows)
- `api.py` — FastAPI `create_app(db_path, rules_path)` factory with uniform `_error` responses, `/api/rules/schema`, and read-only `POST /api/backtest`
- `static/index.html` — Zero-build BSA Analyst Console (Case Queue, 3-tab Case Dossier, Typed Rule Builder, Read-Only Backtest View, Pipeline Flow, Quarantine & API, Demo Tour)
- `run_all.py` — One-command verifier and `--serve` launcher
- `docs/` — Architectural decisions (`docs/decisions/ADR-001`..`003`) and interactive system visual (`docs/system-visuals.html`)

## Customer Assumptions

- **Selected v1 Topologies:** `STRUCTURING` (`cash_deposit`, `$8,000 <= amount < $10,000`, `count >= 3` in 5 days) and `HIGH_RISK_JURISDICTION` (`country in [IR, KP, SY, MM]`, `amount >= $1,000`).
- **CTR Exclusion:** Exact `$10,000` cash deposits are excluded (`amount < 10000`) so Currency Transaction Report events are not double-counted as structuring.
- **Immutability & Auditability:** Rules are immutable once created (`PUT` returns `405`); analysts toggle `enabled` or create new rules, while historical alerts keep their `ruleset_hash` snapshot.
- **Case Closure:** Closing a case requires an approved `disposition` (`CLOSED_NO_ACTION` or `SAR_ESCALATED`), and `CLOSED` cases never reopen automatically.

## Tradeoffs & Deferred Scope

- **SQLite + RLock vs. External Database ([ADR-001](docs/decisions/ADR-001-sqlite-rlock.md)):** Embedded SQLite gives zero-config ACID persistence for single-node v1; multi-node horizontal scaling is deferred.
- **Zero-Build Single HTML File vs. React/Vite ([ADR-002](docs/decisions/ADR-002-zero-build-html.md)):** Serving `static/index.html` directly from FastAPI eliminates Node build tooling in exchange for keeping UI code in one structured file.
- **Rolling SQL Windows vs. Pre-Aggregated State ([ADR-003](docs/decisions/ADR-003-rolling-sql-windows.md)):** Querying indexed `(customer_id, timestamp)` ranges guarantees exact `[T - window_days, T]` auditability at v1 volume.
- **Deferred Scope:** Shadow Mode, authentication/RBAC, and streaming message brokers are excluded from v1.

## AI Notes

- **Incremental TDD Workflow:** Built via feature-branch TDD (`feat/ingest-and-schema` -> `feat/rules-and-windows` -> `feat/case-workflow` -> `feat/ui-and-runner` -> `feat/docs-and-visuals`), pausing after each micro-slice (`Red -> Green -> Commit`) and running 5-axis code reviews before merging to `main`.
- **ICM Architect Navigation:** Used static navigation contracts (`AGENTS.md` and `CONTEXT.md`) to lock module boundaries (`db.py`, `normalize.py`, `ruleset.py`, `engine.py`, `api.py`) so AI edits stayed isolated and never leaked SQLite or HTTP concerns across layers.
- **UI Pushback (React vs. Static HTML):** Pushed back against scaffolding a React + Vite frontend in favor of one zero-build `static/index.html` file served directly by FastAPI ([ADR-002](docs/decisions/ADR-002-zero-build-html.md)). This removed Node build steps and preserved single-command startup (`python run_all.py --serve`).
- **UI Cleanup (Case Queue Column Clarity):** Originally, the Case Queue table rendered both typology pills (`Cash Structuring`, `High-Risk Jurisdiction`) and triggered rule tags (`Cash Structuring (5-Day Rolling)`, `High-Risk Jurisdiction Transfer`) in one `Triggered Rules & Typologies` column, creating redundant visual noise. We simplified the column to `Triggered Rules` and kept only the specific rule tags in `static/index.html` while preserving the `#filter-typology` dropdown for category filtering.
- **Edge Case Caught (Quarantine Table):** Originally, the design used one `transactions` table, which meant malformed or wrongly typed rows were either dropped or broke the batch. Examiners still need auditability on rejected data, so we added `quarantined_transactions` to store the raw payload and error reason while keeping valid monitoring running.
- **Bug Caught (Canonical Config Hashing):** Originally, the design took in `config/rules.yaml` and needed a reliable fingerprint for the exact config behind every alert. We compared hashing raw file bytes against parsing the config into sorted-key JSON before `SHA-256`, and chose sorted-key JSON so comments, key order, or extra spaces in YAML never create a false new rule version.
- **Read-Only Backtesting Redesign:** Backtesting was initially deferred out of v1, then added as a non-mutating simulation path (`AMLEngine.backtest()` and `POST /api/backtest`). It reuses Stage 02 (`compute_aggregate()`) and Stage 03 (`evaluate_rule()`) over stored `transactions` while skipping Stage 01/04 writes, letting managers test disabled draft rules and inspect `matched_hits`, `new_hits`, and `dropped_hits` with zero DB mutation.
- **Data Generation for Custom Demo Rules & Backtests:** Evolved `aml/dataset_generator.py` in two passes. First, we added `_build_custom_rule_rows()` and `_apply_condition_to_template()` so enabled custom rules dynamically synthesize matching transactions instead of yielding zero alerts on rerun. Second, after adding read-only backtesting for disabled rules, we added `_build_dormant_corridor_rows()` (`RU`/`BY` outbound wires that stay silent under baseline rules) and skipped duplicate custom-rule synthesis when dormant rows already satisfy the rule, so disabled rules hit realistic pre-existing history without regenerating data.
- **Additional Type & State Guards:** Caught and tested Python `bool` subclassing `int` in numeric bounds, timezone-naive timestamps shifting rolling windows, mixed-case aggregate SQL filters, and `CaseNotFound` (`404`) precedence before `ValueError` (`400`).
