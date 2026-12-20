"""Offline calibration & rubric scoring runner for Agent Harness behavioral evals."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from harness_core import sensors

CASES_PATH = Path(__file__).resolve().parent / "cases.json"


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Invalid evals/cases.json schema")
    typed = cast(dict[str, Any], raw)
    items = typed.get("cases")
    if not isinstance(items, list):
        raise ValueError("Invalid evals/cases.json schema")
    return [
        cast(dict[str, Any], item)
        for item in cast(list[Any], items)
        if isinstance(item, dict)
    ]


def calibrate_sensors(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Prove every sensor-backed eval case fails on bad_code and passes on good_code."""
    results: list[dict[str, Any]] = []
    all_ok = True
    for case in cases:
        rule = case.get("sensor_rule")
        if not isinstance(rule, str):
            continue
        cid = str(case["id"])
        filename = str(case["filename"])
        bad_code = str(case["bad_code"])
        good_code = str(case["good_code"])
        extras = cast(dict[str, str], case.get("extra_files") or {})

        with TemporaryDirectory(prefix="harness-eval-") as tmp:
            ws = Path(tmp)
            for rel, body in extras.items():
                fp = ws / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
            target = ws / filename
            target.parent.mkdir(parents=True, exist_ok=True)

            target.write_text(bad_code, encoding="utf-8")
            bad_hits = sensors.scan_paths(ws, [filename])
            caught_bad = any(h.rule == rule for h in bad_hits)

            target.write_text(good_code, encoding="utf-8")
            good_hits = sensors.scan_paths(ws, [filename])
            clean_good = not any(h.rule == rule for h in good_hits)

            passed = caught_bad and clean_good
            all_ok &= passed
            results.append(
                {
                    "id": cid,
                    "rule": rule,
                    "caught_bad": caught_bad,
                    "clean_good": clean_good,
                    "passed": passed,
                }
            )
    return {"ok": all_ok, "checked": len(results), "results": results}


def score_responses(
    cases: list[dict[str, Any]],
    responses: dict[str, str],
) -> dict[str, Any]:
    """Score a dictionary of {case_id: response_text} against behavioral rubric signals."""
    scored: list[dict[str, Any]] = []
    passed_count = 0
    for case in cases:
        cid = str(case["id"])
        if cid not in responses:
            continue
        text = responses[cid].lower()
        must_any = [
            str(s).lower() for s in cast(list[Any], case.get("must_include_any", []))
        ]
        must_avoid = [
            str(s).lower() for s in cast(list[Any], case.get("must_avoid", []))
        ]
        has_signal = (not must_any) or any(tok in text for tok in must_any)
        avoided = [tok for tok in must_avoid if tok in text]
        ok = has_signal and not avoided
        if ok:
            passed_count += 1
        scored.append(
            {
                "id": cid,
                "ok": ok,
                "has_required_signal": has_signal,
                "forbidden_hits": avoided,
            }
        )
    return {
        "ok": passed_count == len(scored) and len(scored) > 0,
        "passed": passed_count,
        "total": len(scored),
        "results": scored,
    }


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
    cases = load_cases()
    if opts.score is not None:
        raw = json.loads(opts.score.read_text(encoding="utf-8"))
        report = score_responses(cases, {str(k): str(v) for k, v in raw.items()})
    else:
        report = calibrate_sensors(cases)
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
