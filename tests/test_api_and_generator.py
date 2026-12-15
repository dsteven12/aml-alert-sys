"""Tests for the synthetic dataset generator and FastAPI Analyst Console."""

from aml.dataset_generator import generate_dataset
from aml.engine import AMLEngine


def test_generate_dataset_is_deterministic_and_produces_expected_5000_row_scale() -> None:
    """Verify generate_dataset produces identical 5,000-row batches for a fixed seed."""
    batch_a = generate_dataset(total_rows=5000, seed=42)
    batch_b = generate_dataset(total_rows=5000, seed=42)

    assert len(batch_a) == 5000
    assert batch_a == batch_b


def test_generate_dataset_triggers_planted_bad_actors_quarantines_and_skips_dupes() -> None:
    """Verify planted bad actors, near-misses, duplicates, and malformed rows behave accurately."""
    batch = generate_dataset(total_rows=5000, seed=42)
    engine = AMLEngine(db_path=":memory:", rules_path="config/rules.yaml")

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
