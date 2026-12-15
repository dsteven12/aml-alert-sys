# ADR-003: Rolling SQL Windows vs. Pre-Aggregated State

## Status
Accepted

## Date
2026-12-15

## Context
Structuring detection requires counting matching cash deposits over `[T - window_days, T]` inclusive while excluding exact `$10,000` CTR-reported deposits and handling out-of-order timestamps.

## Decision
Compute rolling-window aggregates (`count`, `sum`, `ratio`) directly via parameterized SQL queries indexed on `transactions(customer_id, timestamp)`.

## Alternatives Considered

### In-Memory Pre-Aggregated Counters
- Pros: O(1) lookup per incoming event.
- Cons: Must be rebuilt after restarts, drifts on out-of-order or replayed batches, and duplicates window state outside SQLite.
- Rejected: Harder to audit and reconcile against the transaction ledger.

## Consequences
- Exact `[T - window_days, T]` reproducibility on every batch and easy inspection of `contributing_tx_ids`.
- Bounded by single-customer index scan cost; high-volume production scale can add materialized daily buckets later without changing rule semantics.
