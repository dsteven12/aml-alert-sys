# aml-alert-system_v2

AML transaction monitoring engine with declarative YAML rules, rolling SQLite windows, case workflow, and FastAPI Analyst Console.

## Where Things Live

| Folder / File | Role | Target Modules |
| :--- | :--- | :--- |
| [CONTEXT.md](CONTEXT.md) | L1 Contract | Module boundaries, inputs, and verification rules |
| [README.md](README.md) | Overview | Design note, quickstart, assumptions, and tradeoffs |
| [aml/](aml/) | Core Package | `db.py`, `normalize.py`, `ruleset.py`, `engine.py`, `dataset_generator.py` |
| [config/](config/) | Declarative Config | `rules.yaml` |
| [static/](static/) | Analyst Console | `index.html` browser-based BSA Analyst UI |
| [tests/](tests/) | Verification | `test_engine.py`, `test_api_and_generator.py` |
| [docs/](docs/) | Visuals & ADRs | `system-visuals.html` and `decisions/ADR-001`..`003` |
| [docs/fincen-bsa-reference.md](docs/fincen-bsa-reference.md) | Compliance Guardrails | FinCEN/BSA rules, SAR/CTR invariants, model validation |

Root entrypoints:
- `api.py`
- `run_all.py`

## Checks

- Unit and API tests: `pytest -v`
- End-to-end runner: `python run_all.py`
- Analyst Console server: `python run_all.py --serve`

## Live Change Workflow

Apply this workflow automatically to any feature or live code change request:

1. **HTML Spec Doc First (`docs/change-spec.html`):** Before editing application code, read [docs/fincen-bsa-reference.md](docs/fincen-bsa-reference.md) and generate a standalone, zero-CDN, light-theme interactive HTML spec doc (`docs/change-spec.html`) safe for live screen sharing (no code identifiers in business questions, no mention of an interviewer). Include 4 tabs: Overview, Decisions (2–3 priority questions per feature, each with 1 Recommended POC + FinCEN/BSA option + 2 viable alternatives + Custom note + `Gain`/`Give Up`/`BSA & FinCEN Impact` + Visual Sample Impact table), Test Plan, and Approve (`Copy Approval Summary`). Run a **Scope & Duplication Check** before finalizing recommendations: if a request duplicates an existing capability (such as historical backtesting vs. live shadow mode) or exceeds a 20-minute live timebox, flag it upfront in the Overview tab and propose a lean single-feature POC cut. Limit follow-ups to at most 1 round.
2. **Feature Branch:** Create `feat/<slug>` from `main` after approval. Never commit feature work directly to `main`.
3. **Bundled Full-Stack TDD (`Red -> Green -> Auto-Repair Loop`):** Treat all slices (backend, API, UI) in one continuous pass. Write all focused failing `pytest` tests first (`Red`, confirm failure), implement all layers (`Green`), and run full `pytest -v`. If any new or existing test fails, loop automatically to fix the root cause until 100% pass, and commit on `feat/<slug>`.
4. **Single Plain-English Handoff Summary:** Include:
   - **Tests Added:** For each new test, list `Input -> Expected -> Why` in plain English.
   - **TDD Proof (Cited from `pytest`):** Exact `FAILED` lines, any **Repair Loop** explanation for caught regressions, and final `PASSED` lines plus the full `pytest -v` summary line.
   - **Code Changes:** Summarize each edited file in plain English (`File -> What changed`).
   - **Live Check:** Give `python run_all.py --serve` for live iteration.
5. **Verify & Merge (After User Approval):** Run `python run_all.py`, then merge `feat/<slug>` into `main` with `git merge --no-ff feat/<slug>`.
