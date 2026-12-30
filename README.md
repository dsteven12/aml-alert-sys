# aml-alert-sys

AML transaction monitoring engine with declarative YAML rules, rolling SQLite windows, case workflow, and a browser-based FastAPI Analyst Console.

## Design Note

- **Ingest & Quarantine:** Aligns every timestamp to UTC (`+00:00`) and isolates malformed records into `quarantined_transactions` without halting valid rows.
- **Declarative Rules & Windows:** Evaluates rules from `config/rules.yaml` over `[T - window_days, T]` SQLite rolling windows.
- **Audit-Proof Evidence:** Stores full pass/fail condition proof and `contributing_tx_ids` inside `alerts.evidence_json`.
- **Case Lifecycle:** Routes alerts into severity-ranked customer cases (`OPEN` / `IN_REVIEW`) and never reopens `CLOSED` cases.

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

- **Selected v1 Topologies:**
  - `STRUCTURING`: `cash_deposit`, `$8,000 <= amount < $10,000`, `count >= 3` in 5 days.
  - `HIGH_RISK_JURISDICTION`: `country in [IR, KP, SY, MM]`, `amount >= $1,000`.
- **CTR Exclusion:** Exact `$10,000` cash deposits are excluded (`amount < 10000`) so Currency Transaction Report events are not double-counted as structuring.
- **Immutability & Auditability:**
  - Rules are immutable once created (`PUT` returns `405`).
  - Analysts toggle `enabled` or create new rules, while historical alerts keep their `ruleset_hash` snapshot.
- **Case Closure:**
  - Closing a case requires an approved `disposition` (`CLOSED_NO_ACTION` or `SAR_ESCALATED`).
  - `CLOSED` cases never reopen automatically.

## Tradeoffs & Deferred Scope

- **SQLite + RLock vs. External Database ([ADR-001](docs/decisions/ADR-001-sqlite-rlock.md)):**
  - Gives zero-config ACID persistence for single-node v1.
  - Defers multi-node horizontal scaling and row-level concurrent writes (for example, PostgreSQL).
- **Zero-Build Single HTML File vs. React/Vite ([ADR-002](docs/decisions/ADR-002-zero-build-html.md)):**
  - Serves `static/index.html` directly from FastAPI with no Node build toolchain.
  - Trades modular frontend bundling for keeping UI code in one structured file.
- **Rolling SQL Windows vs. Pre-Aggregated State ([ADR-003](docs/decisions/ADR-003-rolling-sql-windows.md)):**
  - Queries indexed `(customer_id, timestamp)` ranges for exact `[T - window_days, T]` auditability at v1 volume.
- **Per `(rule, transaction)` Alerting vs. Entity-Level Alerting:**
  - **Current v1 behavior:** Evaluates one transaction at a time, creates one immutable alert per matching `(rule, transaction)` pair (`ALT_<rule_id>_v<ver>_<tx_id>`), and rolls alerts into one active case per `customer_id`.
  - **Tradeoff:** Keeps `evidence_json` simple to audit and supports incremental ingestion, but creates redundant alerts when one customer triggers a rule repeatedly (for example, structuring count `3` and then `4`), raising L1 analyst review cost at high volume.
  - **Production path (entity-level alerting):** Split `ingest()` into two passes:
    - Keep **Stage 1** row-level for normalization and quarantine so malformed rows still isolate cleanly.
    - Group distinct `customer_id` values in **Stages 2–4** to emit at most one alert per customer per batch window, bundling all triggered rules and contributing transactions with severity set to the max triggered rule severity.
  - **Stage 1 optimization:** Bulk-optimizing Stage 1 (such as batch inserts) stays decoupled as a separate throughput task rather than a functional blocker.
- **Deferred Scope:** Shadow Mode, authentication/RBAC, and streaming message brokers are excluded from v1.

## AI Notes

- **Incremental TDD Workflow:**
  - Built via feature-branch TDD (`feat/ingest-and-schema` -> `feat/rules-and-windows` -> `feat/case-workflow` -> `feat/ui-and-runner` -> `feat/docs-and-visuals`).
  - Paused after each micro-slice (`Red -> Green -> Commit`) and ran 5-axis code reviews before merging to `main`.
- **ICM Architect Navigation:**
  - Used static contracts (`AGENTS.md` and `CONTEXT.md`) to lock module boundaries (`db.py`, `normalize.py`, `ruleset.py`, `engine.py`, `api.py`).
  - Kept AI edits isolated so SQLite and HTTP concerns never leaked across layers.
- **UI Pushback (React vs. Static HTML):**
  - Pushed back against React + Vite in favor of one zero-build `static/index.html` served by FastAPI ([ADR-002](docs/decisions/ADR-002-zero-build-html.md)).
  - Removed Node build steps and preserved single-command startup (`python run_all.py --serve`).
- **UI Cleanup (Case Queue Column Clarity):**
  - Original table rendered both typology pills and triggered rule tags in one `Triggered Rules & Typologies` column.
  - Simplified to `Triggered Rules` with rule tags only in `static/index.html`, while keeping `#filter-typology` for category filtering.
- **Edge Case Caught (Quarantine Table):**
  - Original single `transactions` table either dropped bad rows or halted the batch.
  - Added `quarantined_transactions` to store raw payloads and error reasons for examiners while keeping valid monitoring running.
- **Bug Caught (Canonical Config Hashing):**
  - Compared hashing raw `config/rules.yaml` bytes against parsing into sorted-key JSON before `SHA-256`.
  - Chose sorted-key JSON so YAML comments, key order, or whitespace never create a false new rule version.
- **Read-Only Backtesting Redesign:**
  - Added non-mutating simulation via `AMLEngine.backtest()` and `POST /api/backtest`.
  - Reuses Stage 02 (`compute_aggregate()`) and Stage 03 (`evaluate_rule()`) over stored `transactions` while skipping Stage 01/04 writes.
  - Lets managers test disabled draft rules and inspect `matched_hits`, `new_hits`, and `dropped_hits` with zero DB mutation.
- **Data Generation for Custom Demo Rules & Backtests:**
  - **Pass 1:** Added `_build_custom_rule_rows()` and `_apply_condition_to_template()` in `aml/dataset_generator.py` so enabled custom rules synthesize matching rows on rerun.
  - **Pass 2:** Added `_build_dormant_corridor_rows()` (`RU`/`BY` outbound wires silent under baseline rules) and skipped duplicate synthesis when dormant rows already match, so disabled rules hit realistic history without regenerating data.
- **Additional Type & State Guards:**
  - Caught and tested Python `bool` subclassing `int` in numeric bounds.
  - Caught timezone-naive timestamps shifting rolling windows and mixed-case aggregate SQL filters.
  - Enforced `CaseNotFound` (`404`) precedence before `ValueError` (`400`).
