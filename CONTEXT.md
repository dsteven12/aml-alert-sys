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
| `aml/ruleset.py` | Symbol `OPS`, `parse_and_validate`, SHA-256 hash, rule evaluation | SQLite queries and FastAPI |
| `aml/engine.py` | Rolling SQL windows, `evidence_json`, customer case lifecycle | HTTP parsing and static UI |
| `api.py` | `create_app(db_path, rules_path)`, `_error` responses, `static/index.html` | Direct SQLite queries |

## Check

Run `pytest -v` and `python run_all.py` (once implemented) with 100% passing assertions.
