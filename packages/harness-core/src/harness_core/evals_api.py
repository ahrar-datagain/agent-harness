"""Offline sensor calibration, behavioral rubric scoring, and failure-to-eval capture.

Lets any real QA catch or review rejection become a permanent calibrated regression case
in one command (`harness eval add-case ... --from-git-fix <path>`).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from harness_core import files, paths, sensors
from harness_core.errors import HarnessError


def resolve_cases_path(
    workspace: Path | None = None,
    *,
    explicit: Path | None = None,
    config: paths.HarnessPaths | None = None,
    for_write: bool = False,
) -> Path:
    """Locate cases.json: explicit > workspace/.harness-evals > workspace/evals > pinned checkout."""
    if explicit is not None:
        return explicit.resolve()
    if workspace is not None:
        ws = workspace.resolve()
        for rel in (".harness-evals/cases.json", "evals/cases.json"):
            cand = ws / rel
            if cand.is_file():
                return cand
    cfg = paths.resolve() if config is None else config
    pinned = cfg.state / "checkout.json"
    saved = files.read_state(pinned)
    if isinstance(saved, dict):
        raw_root = saved.get("path") or saved.get("checkout")
        if isinstance(raw_root, str) and raw_root.strip():
            cand = Path(raw_root) / "evals" / "cases.json"
            if cand.is_file():
                return cand
    # Package repo fallback (development checkout).
    repo_cand = Path(__file__).resolve().parents[4] / "evals" / "cases.json"
    if repo_cand.is_file():
        return repo_cand
    if for_write and workspace is not None:
        return workspace.resolve() / ".harness-evals" / "cases.json"
    raise HarnessError("evals_cases_not_found")


def load_cases(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Invalid cases.json schema")
    typed = cast(dict[str, Any], raw)
    items = typed.get("cases")
    if not isinstance(items, list):
        raise ValueError("Invalid cases.json schema")
    return [
        cast(dict[str, Any], item)
        for item in cast(list[Any], items)
        if isinstance(item, dict)
    ]


def calibrate_case(case: dict[str, Any]) -> dict[str, Any]:
    """Prove one sensor-backed case fails on bad_code and passes on good_code."""
    rule = str(case["sensor_rule"])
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

    return {
        "id": cid,
        "rule": rule,
        "caught_bad": caught_bad,
        "clean_good": clean_good,
        "passed": caught_bad and clean_good,
    }


def calibrate_sensors(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Run sensor calibration across every sensor-backed eval case."""
    results: list[dict[str, Any]] = []
    all_ok = True
    for case in cases:
        if not isinstance(case.get("sensor_rule"), str):
            continue
        row = calibrate_case(case)
        all_ok &= bool(row["passed"])
        results.append(row)
    return {
        "ok": all_ok and len(results) > 0,
        "checked": len(results),
        "results": results,
    }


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


def extract_git_fix_pair(repo: Path, rel_path: str) -> tuple[str, str]:
    """Read (HEAD bad_code, working-tree good_code) for a fixed file in a git repo."""
    rp = repo.resolve()
    full = (rp / rel_path).resolve()
    if not full.is_file():
        raise HarnessError("eval_fix_file_missing")
    rel = full.relative_to(rp).as_posix()
    proc = subprocess.run(
        ["git", "-C", str(rp), "show", f"HEAD:{rel}"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise HarnessError("eval_git_head_missing")
    bad_code = proc.stdout
    good_code = full.read_text(encoding="utf-8")
    if bad_code == good_code:
        raise HarnessError("eval_git_fix_unchanged")
    return bad_code, good_code


def add_case(
    cases_path: Path,
    *,
    case_id: str,
    rule: str,
    filename: str,
    bad_code: str,
    good_code: str,
    prompt: str = "",
    must_include_any: list[str] | None = None,
    must_avoid: list[str] | None = None,
    extra_files: dict[str, str] | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Calibrate and atomically append a new regression eval case to cases.json."""
    cid = case_id.strip()
    if not cid:
        raise HarnessError("eval_case_id_invalid")
    entry: dict[str, Any] = {
        "id": cid,
        "sensor_rule": rule,
        "prompt": prompt
        or f"Regression case for {rule} captured from real fix in {filename}.",
        "filename": filename,
        "bad_code": bad_code,
        "good_code": good_code,
        "must_include_any": must_include_any or [rule],
        "must_avoid": must_avoid or [],
    }
    if extra_files:
        entry["extra_files"] = extra_files

    cal = calibrate_case(entry)
    if not cal["passed"]:
        return {
            "ok": False,
            "saved": False,
            "calibration": cal,
            "path": str(cases_path),
        }

    doc: dict[str, Any]
    existing: list[dict[str, Any]]
    if cases_path.is_file():
        raw = json.loads(cases_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Invalid cases.json schema")
        doc = cast(dict[str, Any], raw)
        existing = cast(list[dict[str, Any]], doc.get("cases", []))
    else:
        cases_path.parent.mkdir(parents=True, exist_ok=True)
        existing = []
        doc = {"version": 1, "cases": existing}

    idx = next((i for i, c in enumerate(existing) if str(c.get("id")) == cid), None)
    if idx is not None:
        if not replace:
            raise HarnessError("eval_case_exists")
        existing[idx] = entry
    else:
        existing.append(entry)
    doc["cases"] = existing
    files.atomic_write(cases_path, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))
    return {
        "ok": True,
        "saved": True,
        "calibration": cal,
        "path": str(cases_path),
        "total_cases": len(existing),
    }
