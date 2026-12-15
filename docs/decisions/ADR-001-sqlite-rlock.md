# ADR-001: Use SQLite with Reentrant RLock for Embedded Storage

## Status
Accepted

## Date
2026-12-15

## Context
The AML Transaction Monitoring Engine must run locally in under five minutes with zero external database setup while supporting concurrent FastAPI worker threads and CLI batch runs.

## Decision
Use embedded SQLite (`aml/db.py`) with `check_same_thread=False` and serialize all reads and writes inside `AMLEngine` using a `threading.RLock`.

## Alternatives Considered

### PostgreSQL
- Pros: Native multi-process concurrency and server-side connection pooling.
- Cons: Requires external service setup and credentials before running `pytest -v` or `run_all.py`.
- Rejected: Adds operational friction for a single-node v1 compliance engine.

## Consequences
- Zero-config local persistence with full ACID transactions and parameterized SQL.
- Write throughput is serialized on one node; migrating to PostgreSQL later requires swapping `get_connection` and DDL syntax in `aml/db.py`.
