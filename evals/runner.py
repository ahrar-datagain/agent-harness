"""Offline calibration & rubric scoring runner for Agent Harness behavioral evals."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from harness_core import evals_api

CASES_PATH = Path(__file__).resolve().parent / "cases.json"


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description="Run Agent Harness behavioral evals.")
    cli.add_argument(
        "--calibrate",
        action="store_true",
        help="Verify every sensor-backed case catches bad_code and passes good_code.",
    )
    cli.add_argument(
        "--score",
        type=Path,
        help="Path to JSON file mapping {case_id: model_response} to score against rubrics.",
    )
    cli.add_argument("--json", action="store_true", help="Print JSON output.")
    opts = cli.parse_args(argv)
    cases = evals_api.load_cases(CASES_PATH)
    if opts.score is not None:
        raw = json.loads(opts.score.read_text(encoding="utf-8"))
        report = evals_api.score_responses(
            cases, {str(k): str(v) for k, v in raw.items()}
        )
    else:
        report = evals_api.calibrate_sensors(cases)
    if opts.json:
        print(json.dumps(report, indent=2))
    else:
        status = "OK" if report["ok"] else "FAILED"
        print(f"evals: {status} ({len(report['results'])} case(s))")
        for row in report["results"]:
            ok = row.get("passed", row.get("ok"))
            print(f"  [{'ok' if ok else 'FAIL'}] {row['id']}")
    return 0 if report["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
