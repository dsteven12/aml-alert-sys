---
title: "aml-alert-system_v2"
description: "AML transaction monitoring engine with declarative YAML rules, rolling SQLite windows, case workflow, and FastAPI Analyst Console."
status: active
---

# aml-alert-system_v2 - Architecture & Module Contracts

Transaction monitoring engine that normalizes batches, evaluates YAML rules over rolling SQLite windows, routes customer cases, and serves a browser-based BSA Analyst Console.

## Inputs

- Reference (every run): `AGENTS.md`
- Reference (every run): `README.md`
- Working (this run): `config/rules.yaml`

Do NOT load: other folders in `builds/`, `_archive/`, or `external/`.

## Module Boundaries

| Module | Owns | Isolated From |
| :--- | :--- | :--- |
| `aml/db.py` | 5-table SQLite schema, idempotent insert, quarantine | Rule evaluation and HTTP routes |
| `aml/normalize.py` | UTC `+00:00` timestamps, field normalizers, row checks | SQLite connections and case routing |
| `aml/ruleset.py` | Symbol `OPS`, `validate_ruleset`, SHA-256 hash, `evaluate_rule` | SQLite queries and FastAPI |
| `aml/engine.py` | `CaseNotFound`, rolling SQL windows, `evidence_json`, case lifecycle | HTTP parsing and static UI |
| `aml/dataset_generator.py` | Deterministic 5,000-row synthetic batch generator | SQLite connections and HTTP routes |
| `api.py` | `create_app(db_path, rules_path)`, `_error` responses, `static/index.html` | Direct SQLite window math |

## Check

Run `pytest -v` and `python run_all.py` with 100% passing assertions.
