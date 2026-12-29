from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from capacity_budget import calculate
from workload_analysis import DIGEST, analyze, digest, emit, label, load, obj, require

CHECKS = {
    "database": "actual_plan scoped_access",
    "write": "atomic_commit duplicate_write",
    "cache": "scope_isolation invalidation cold_refill cache_outage permissions_changed",
    "events": "duplicates reordering delete replay reconciliation lag",
    "job": "resume retry fairness queue_saturation",
    "search": "partial_failure delete freshness authorization",
    "document": "bounded_document index_coverage",
    "stream": "restore skew state_growth",
    "config": "same_build reload rollback unaffected_scope",
}
COMMON = {"outcome", "access_boundary", "whole_path", "largest_case"}
REV = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def verify_sources(folder: Path, pins: set[str]) -> None:
    directory = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        for pin in sorted(pins):
            fd = os.open(
                pin, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_size > 0)
                require(hashlib.file_digest(source, "sha256").hexdigest() == pin)
    finally:
        os.close(directory)


def evaluate(
    raw_policy: bytes,
    raw: bytes,
    revision: str,
    expected_policy: str,
    expected_evidence: str | None,
    sources: Path | None = None,
) -> dict[str, Any]:
    require(REV.fullmatch(revision))
    require(digest(raw_policy) == expected_policy)
    if expected_evidence is not None:
        require(digest(raw) == expected_evidence)
    p = obj(load(raw_policy), "operation mode paths cases calls batch_size capacity")
    run = obj(
        load(raw), "operation mode samples revision policy_sha256 checks capacity"
    )
    require(run["revision"] == revision and run["policy_sha256"] == expected_policy)
    result = analyze(p, run)
    paths = p["paths"]
    needs = set(COMMON)
    for path in paths:
        needs.update(CHECKS[label(path)].split())
    if "stream" in paths:
        needs.update(CHECKS["events"].split())
    checks = obj(run["checks"])
    unknown = checks.keys() - needs
    if unknown and (missing := needs - checks.keys()):
        print(
            f"Unrecognized check name. The report is missing {', '.join(sorted(missing))}. "
            "Use the matching checker for historical reports or collect and pin new evidence.",
            file=sys.stderr,
        )
    require(not unknown)
    pins = set()
    gaps, failures = result["gaps"], result["failed"]
    for key in sorted(needs):
        if key not in checks:
            gaps.append([key, "missing_check"])
            continue
        entry = obj(checks[key], "ok source")
        good = entry["ok"]
        require(type(good) in (bool, type(None)))
        if good is False:
            failures.append([key, "failed_check"])
        if good is None or entry["source"] is None:
            gaps.append([key, "unverified"])
        if entry["source"] is not None:
            require(DIGEST.fullmatch(entry["source"]))
            pins.add(entry["source"])
    if expected_evidence is not None:
        require(sources is not None)
    if sources is not None:
        verify_sources(sources, pins)
    result["verified_source_files"] = len(pins) if sources is not None else 0
    for name, spec in p["cases"].items():
        required = {"p95_ms", "peak_bytes"}
        if "database" in paths:
            required.add("db_pages")
        for missing in sorted(required - spec["limits"].keys()):
            gaps.append([name, missing, "budget_missing"])
    if run["capacity"] is None:
        gaps.append(["capacity_missing"])
    else:
        cap = calculate(p["capacity"], run["capacity"])
        if "database" in paths and not run["capacity"]["pools"]:
            gaps.append(["database_pool_missing"])
        result["capacity"] = cap
        gaps.extend(["capacity", k] for k in cap["gaps"])
        failures.extend(["capacity", k] for k in cap["failed"])
        if (
            any(s in paths for s in ("stream", "job"))
            and run["capacity"]["workers"] is None
        ):
            gaps.append(["workers_missing"])
        if (
            "stream" in paths
            and (run["capacity"]["workers"] or {}).get("partitions") is None
        ):
            gaps.append(["partitions_missing"])
    result.update(
        revision=revision,
        policy_sha256=expected_policy,
        evidence_sha256=digest(raw),
        stage="release" if expected_evidence else "review",
        required_checks=sorted(needs),
    )
    return result


def main() -> int:
    cli = argparse.ArgumentParser(
        description="Review a workload or gate a release using independent policy, revision and evidence pins."
    )
    cli.add_argument("stage", choices=("review", "release"))
    cli.add_argument("--policy", required=True, type=Path)
    cli.add_argument("--policy-sha256", required=True)
    cli.add_argument("--revision", required=True)
    cli.add_argument("--evidence-sha256")
    cli.add_argument("--sources", type=Path)
    args = cli.parse_args()
    if (args.stage == "release") != (args.evidence_sha256 is not None):
        cli.error("Supply --evidence-sha256 for release only.")
    if args.stage == "release" and args.sources is None:
        cli.error("Supply --sources for release.")
    return emit(
        lambda: evaluate(
            args.policy.read_bytes(),
            sys.stdin.buffer.read(),
            args.revision,
            args.policy_sha256,
            args.evidence_sha256,
            args.sources,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
