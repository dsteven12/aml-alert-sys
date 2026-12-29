"""Run the AML Transaction Monitoring pipeline from the command line and optionally start the Analyst Console server.

Supports `python run_all.py` for end-to-end verification and `python run_all.py --serve` to run verification before starting the web UI.
"""

import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

import uvicorn

from aml.dataset_generator import generate_dataset
from aml.engine import AMLEngine


def run_cli_verification() -> int:
    """Execute synthetic batch ingest, replay idempotency check, CLI queue print, and pytest."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "verify.db"
        engine = AMLEngine(db_path=db_path, rules_path="config/rules.yaml")
        batch = generate_dataset(total_rows=5000, seed=42)

        first_summary = engine.ingest(batch)
        replay_summary = engine.ingest(batch)
        cases = engine.list_cases()
        engine.close()

        print(f"Ingest Summary: {first_summary}")
        print(f"Replay Summary: {replay_summary}")
        print(f"Active Queue ({len(cases)} cases):")
        for case in cases[:5]:
            print(f"  - {case['case_id']} | {case['customer_id']} | {case['severity']} | {case['status']} | alerts={case['alert_count']}")

    result = subprocess.run([sys.executable, "-m", "pytest", "-v"], check=False)
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments, run verification, and optionally start the uvicorn Analyst Console."""
    parser = argparse.ArgumentParser(description="AML Transaction Monitoring Engine Runner")
    parser.add_argument("--serve", action="store_true", help="Start the FastAPI BSA Analyst Console server")
    parser.add_argument("--seed", action="store_true", help="Seed aml.db with 5,000 synthetic rows before serving")
    parser.add_argument("--host", default="127.0.0.1", help="Server bind host")
    parser.add_argument("--port", type=int, default=8000, help="Server bind port")
    args = parser.parse_args(argv)

    rc = run_cli_verification()
    if rc != 0:
        return rc

    if args.serve:
        if args.seed:
            engine = AMLEngine(db_path="aml.db", rules_path="config/rules.yaml")
            try:
                engine.ingest(generate_dataset(total_rows=5000, seed=42))
            finally:
                engine.close()
        uvicorn.run("api:create_app", factory=True, host=args.host, port=args.port, reload=False)
        return 0

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
