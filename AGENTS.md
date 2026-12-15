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

Root entrypoints:
- `api.py`
- `run_all.py`

## Checks

- Unit and API tests: `pytest -v`
- End-to-end runner: `python run_all.py`
- Analyst Console server: `python run_all.py --serve`
