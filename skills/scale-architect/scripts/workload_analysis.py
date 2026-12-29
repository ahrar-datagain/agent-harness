from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

SHAPE = "items other_rows concurrency cache skew"
LABEL = re.compile(r"[a-z][a-z0-9_]*")
DIGEST = re.compile("[0-9a-f]{64}")


def require(ok: object) -> None:
    if not ok:
        raise ValueError("invalid input")


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    require(len(value) == len(pairs))
    return value


def invalid(_: str) -> None:
    raise ValueError


def load(data: bytes) -> dict[str, Any]:
    return obj(
        json.loads(data.decode(), object_pairs_hook=unique, parse_constant=invalid)
    )


def obj(value: Any, keys: str | None = None) -> dict[str, Any]:
    require(isinstance(value, dict))
    if keys is not None:
        require(value.keys() == set(keys.split()))
    return value


def label(value: Any) -> str:
    require(isinstance(value, str) and LABEL.fullmatch(value))
    return value


def num(value: Any, *, positive: bool = False, integer: bool = False) -> int | float:
    require(
        type(value) is int
        or (not integer and type(value) is float and math.isfinite(value))
    )
    require(value > 0 if positive else value >= 0)
    return value


def count(value: Any, positive: bool = False) -> int:
    return int(num(value, integer=True, positive=positive))


def numbers(values: Any) -> dict[str, int | float]:
    return {label(k): num(v) for k, v in obj(values).items()}


def shape(s: dict[str, Any]) -> tuple[Any, ...]:
    require(s["cache"] in ("cold", "warm", "none") and type(s["skew"]) is bool)
    return (
        count(s["items"], True),
        count(s["concurrency"], True),
        s["cache"],
        s["skew"],
        count(s["other_rows"]),
    )


def identity(policy: dict[str, Any], run: dict[str, Any]) -> None:
    for key in ("operation", "mode"):
        require(label(policy[key]) == run[key])


def analyze(policy: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    identity(policy, run)
    paths = policy["paths"]
    require(isinstance(paths, list) and paths and len(set(paths)) == len(paths))
    for path in paths:
        label(path)
    batch = count(policy["batch_size"], True)
    calls = obj(policy["calls"])
    require(calls)
    for k, spec in calls.items():
        label(k)
        obj(spec, "fixed per_batch")
        count(spec["fixed"])
        count(spec["per_batch"])
    cases = obj(policy["cases"])
    observations = obj(run["samples"])
    require(cases and not observations.keys() - cases.keys())
    failed, gaps, rows = [], [], {}
    if batch == 1 and any(spec["per_batch"] for spec in calls.values()):
        gaps.append(["per_item_allowance"])
    for path, category in (
        ("database", "sql"),
        ("cache", "cache"),
        ("search", "search"),
    ):
        if path in paths and category not in calls:
            gaps.append([category, "work_not_budgeted"])
    shapes = set()
    for name, spec in cases.items():
        label(name)
        obj(spec, SHAPE + " limits")
        expected = shape(spec)
        require(expected not in shapes)
        shapes.add(expected)
        limits = numbers(spec["limits"])
        if not limits:
            gaps.append([name, "no_limits"])
        if name not in observations:
            gaps.append([name, "missing_case"])
            continue
        row = obj(observations[name], SHAPE + " calls metrics correct")
        require(expected == shape(row))
        require(type(row["correct"]) in (bool, type(None)))
        if row["correct"] is not True:
            (gaps if row["correct"] is None else failed).append([name, "outcome"])
        actual = obj(row["calls"])
        metrics = numbers(row["metrics"])
        require(not actual.keys() - calls.keys())
        groups = (expected[0] + batch - 1) // batch
        allowances = {}
        for k, coefficients in calls.items():
            limit = coefficients["fixed"] + groups * coefficients["per_batch"]
            allowances[k] = limit
            if k not in actual:
                gaps.append([name, k, "calls_missing"])
            elif count(actual[k]) > limit:
                failed.append([name, k, "calls_over_budget"])
        for k, limit in limits.items():
            if k not in metrics:
                gaps.append([name, k, "metric_missing"])
            elif metrics[k] > limit:
                failed.append([name, k, "over_budget"])
        rows[name] = dict(
            batches=groups,
            calls=actual,
            allowed=allowances,
            metrics=metrics,
            limits=limits,
            correct=row["correct"],
        )
    if not any(s[0] == 1 and (1000, *s[1:]) in shapes for s in shapes):
        gaps.append(["missing_1_or_1000"])
    fixed = {s[:-1] for s in shapes}
    if len(fixed) == len(shapes):
        gaps.append(["no_unrelated_growth_pair"])
    if not any(s[1] > 1 and s[3] for s in shapes):
        gaps.append(["no_concurrent_skew"])
    if "cache" in policy["paths"]:
        cold = {s[:2] + s[3:] for s in shapes if s[2] == "cold"}
        if not any(s[2] == "warm" and s[:2] + s[3:] in cold for s in shapes):
            gaps.append(["no_matching_cold_warm_pair"])
    return dict(rows=rows, failed=failed, gaps=gaps)


def compare(
    policy: dict[str, Any], run: dict[str, Any], before: dict[str, Any] | None
) -> dict[str, Any]:
    result = analyze(policy, run)
    if before is None:
        return result
    old = analyze(policy, before)
    delta = {}
    for name in policy["cases"]:
        a, b = old["rows"].get(name), result["rows"].get(name)
        if not a or not b or a["correct"] is not True or b["correct"] is not True:
            result["gaps"].append([name, "comparison_withheld"])
            continue
        delta[name] = {}
        for field in ("calls", "metrics"):
            require(a[field].keys() == b[field].keys())
            delta[name][field] = {k: b[field][k] - v for k, v in a[field].items()}
    result.update(
        after_minus_before=delta,
        baseline_failures=old["failed"],
        baseline_gaps=old["gaps"],
    )
    if old["gaps"]:
        result["gaps"].append(["incomplete_baseline"])
    return result


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def emit(action: Any) -> int:
    try:
        report = action()
        status = (
            "failed"
            if report["failed"]
            else "incomplete"
            if report["gaps"]
            else "within_policy"
        )
        print(json.dumps({**report, "status": status}, sort_keys=True, allow_nan=False))
        return 1 if report["failed"] else 3 if report["gaps"] else 0
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        ArithmeticError,
        OSError,
        RecursionError,
    ):
        print(
            "Invalid input. Check the schema, measurements and independently supplied pins.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Check one observed workflow against independent case shapes and call budgets."
    )
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--before", type=Path)
    args = parser.parse_args()
    raise SystemExit(
        emit(
            lambda: compare(
                load(args.policy.read_bytes()),
                load(sys.stdin.buffer.read()),
                load(args.before.read_bytes()) if args.before else None,
            )
        )
    )
