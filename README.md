# aml-alert-system_v2

AML transaction monitoring engine with declarative YAML rules, rolling SQLite windows, case workflow, and FastAPI Analyst Console.

## Design Note

Summarize the architecture, core invariants, and design reasoning here as slices land.

## Quickstart

Install dependencies:

```powershell
pip install -r requirements.txt
```

Run tests, synthetic batch verification, or the browser Analyst Console:

```powershell
pytest -v
python run_all.py
python run_all.py --serve
```

Open `http://127.0.0.1:8000` when `--serve` is active.

## Project Structure

- `aml/` — SQLite schema (`db.py`), UTC normalization (`normalize.py`), YAML ruleset parser (`ruleset.py`), monitoring engine (`engine.py`), and synthetic dataset generator (`dataset_generator.py`)
- `config/` — Declarative `rules.yaml`
- `static/` — Browser-based BSA Analyst Console (`index.html`)
- `api.py` — FastAPI application factory (`create_app`) and REST endpoints
- `run_all.py` — One-command verifier and `--serve` launcher
- `tests/` — Engine unit tests (`test_engine.py`) and API/generator tests (`test_api_and_generator.py`)
- `docs/` — Code-backed architecture diagram (`architecture.html`)

## Customer Assumptions

Record kickoff defaults and confirmed business rules here.

## Tradeoffs & Deferred Scope

Record intentional v1 scope boundaries and deferred items here.
