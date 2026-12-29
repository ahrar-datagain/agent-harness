"""Compare sanitized measurements of one operation. This program never runs SQL."""

import json
import math
import sys
from typing import Any, cast

METRICS = ("elapsed_ms", "pages", "peak_rows", "estimate_factor")


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError("expected an array")
    return cast(list[Any], value)


def fields(obj: Any, allowed: str = "") -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError("expected an object")
    if allowed and obj.keys() - set(allowed.split()):
        raise ValueError("unknown measurement field")
    return cast(dict[str, Any], obj)


def label(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("use nonempty labels without surrounding whitespace")
    return value


def number(value: Any, *, integer: bool = False) -> int | float:
    if type(value) is int and value >= 0:
        return value
    if not integer and type(value) is float and math.isfinite(value) and value >= 0:
        return value
    raise ValueError("expected a nonnegative finite measurement")


def plan_cost(plan: Any) -> dict[str, Any]:
    """Use inclusive root buffers once and compare rows at the same per-loop scale.
    What a filter threw away counts too: the output can be tiny all the same."""
    if len(array(plan)) != 1:
        raise ValueError("expected a single PostgreSQL JSON plan")
    root = fields(fields(plan[0]).get("Plan"))
    stats: dict[str, Any] = {"executed_nodes": 0, "skipped_nodes": 0}
    if "Shared Hit Blocks" in root and "Shared Read Blocks" in root:
        stats["pages"] = sum(
            number(root[k], integer=True)
            for k in ("Shared Hit Blocks", "Shared Read Blocks")
        )
    for source, key in (
        ("Temp Read Blocks", "temp_reads"),
        ("Temp Written Blocks", "temp_writes"),
    ):
        if source in root:
            stats[key] = number(root[source], integer=True)
    stack = [("0", root)]
    while stack:
        path, node = stack.pop()
        children = array(node.get("Plans", []))
        stack.extend((f"{path}.{i}", fields(child)) for i, child in enumerate(children))
        loops = number(node.get("Actual Loops"), integer=True)
        if not loops:
            stats["skipped_nodes"] += 1
            continue
        stats["executed_nodes"] += 1
        actual = number(node.get("Actual Rows"))
        expected = number(node.get("Plan Rows"))
        work = number(actual * loops)
        if work > stats.get("peak_rows", -1):
            stats["peak_rows"] = work
            stats["peak_node"] = path
        for key in (
            "Rows Removed by Filter",
            "Rows Removed by Join Filter",
            "Rows Removed by Index Recheck",
        ):
            if key in node:
                removed = number(number(node[key]) * loops)
                if removed > stats.get("peak_removed", -1):
                    stats.update(peak_removed=removed, removed_at=path, removal=key)
        if not min(actual, expected):
            if actual != expected:
                stats.setdefault("zero_mismatch_nodes", []).append(path)
            continue
        factor = number(max(actual, expected) / min(actual, expected))
        if factor > stats.get("estimate_factor", 0):
            stats.update(
                estimate_factor=factor,
                estimate_node=path,
                expected_rows=expected,
                actual_rows=actual,
                loops=loops,
            )
    return stats


def measure(sample: Any) -> dict[str, Any]:
    row = fields(sample, "items correct calls elapsed_ms pages peak_rows plan")
    size = number(row.get("items"), integer=True)
    calls = fields(row.get("calls"))
    if not size or not calls:
        raise ValueError("each sample needs a positive size and measured call counts")
    correct = row.get("correct")
    if correct is not None and type(correct) is not bool:
        raise ValueError("correct must be true, false or null")
    observed: dict[str, Any] = {
        "items": size,
        "correct": correct,
        "calls": {label(k): number(v, integer=True) for k, v in calls.items()},
        "elapsed_ms": number(row.get("elapsed_ms")),
    }
    if "plan" in row:
        if {"pages", "peak_rows"} & row.keys():
            raise ValueError("provide either a plan or manual measurements")
        observed.update(plan_cost(row["plan"]))
    else:
        for k in ("peak_rows", "pages"):
            if k in row:
                observed[k] = number(row[k], integer=True)
    return observed


def series(data: Any, limits: dict[str, int | float]) -> dict[str, Any]:
    source = fields(data, "revision samples")
    samples = array(source.get("samples"))
    if len(samples) < 2:
        raise ValueError("use at least two sizes per revision")
    rows = sorted((measure(s) for s in samples), key=lambda r: r["items"])
    if len({r["items"] for r in rows}) != len(rows):
        raise ValueError("duplicate size. Separate repeated runs or cache modes")
    findings: list[dict[str, Any]] = []
    previous = rows[0]
    for row in rows:
        size = row["items"]
        if row["calls"].keys() != previous["calls"].keys():
            raise ValueError("call types differ across samples")
        issues: list[str] = []
        if row["correct"] is not True:
            issues.append(
                "wrong_result" if row["correct"] is False else "result_unverified"
            )
        if "pages" not in row:
            issues.append("pages_unmeasured")
        if "peak_rows" not in row:
            issues.append("rows_unmeasured")
        if row.get("zero_mismatch_nodes"):
            issues.append("zero_estimate_or_actual")
        for key, budget in limits.items():
            if key not in row:
                issues.append(f"{key}_unavailable")
            elif row[key] > budget:
                issues.append(f"{key}_over_budget")
        for key, n in row["calls"].items():
            if n > previous["calls"][key]:
                issues.append(f"{key}_calls_grew")
        if issues:
            findings.append({"items": size, "reasons": issues})
        previous = row
    return {
        "revision": label(source.get("revision")),
        "samples": rows,
        "findings": findings,
    }


def compare(raw: str) -> dict[str, Any]:
    doc = fields(
        json.loads(raw, object_pairs_hook=unique),
        "engine operation mode limits before after",
    )
    limits = {
        key: number(v)
        for key, v in fields(doc.get("limits", {}), " ".join(METRICS)).items()
    }
    report: dict[str, Any] = {
        k: label(doc.get(k)) for k in ("engine", "operation", "mode")
    }
    current = series(doc.get("after"), limits)
    report.update(
        limits=limits,
        after=current,
        requires_attention=bool(current["findings"]) or not limits,
        unbudgeted=[k for k in METRICS if k not in limits],
    )
    if "before" in doc:
        baseline = series(doc["before"], limits)
        report["before"] = baseline
        deltas: list[dict[str, Any]] = []
        if len(baseline["samples"]) != len(current["samples"]):
            raise ValueError("match sample counts before comparing revisions")
        for a, b in zip(baseline["samples"], current["samples"], strict=True):
            if a["items"] != b["items"] or a["calls"].keys() != b["calls"].keys():
                raise ValueError(
                    "match sizes and call types before comparing revisions"
                )
            diff: dict[str, Any] = {"items": b["items"]}
            if a["correct"] is True and b["correct"] is True:
                diff["calls"] = {k: b["calls"][k] - v for k, v in a["calls"].items()}
                diff.update({k: b[k] - a[k] for k in METRICS if k in a and k in b})
            else:
                diff["withheld"] = "results_not_verified"
                report["requires_attention"] = True
            deltas.append(diff)
        report["change_from_before"] = deltas
    report["verdict"] = (
        "measurement_only"
        if not limits
        else "review"
        if report["requires_attention"]
        else "within_supplied_limits"
    )
    return report


if __name__ == "__main__":
    try:
        result = compare(sys.stdin.buffer.read().decode("utf-8"))
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except (ValueError, TypeError, OverflowError, RecursionError) as err:
        msg = (
            str(err)
            if type(err) is ValueError
            else "check JSON, matching sizes and measured plan fields"
        )
        print(f"Invalid cost report. {msg}", file=sys.stderr)
        raise SystemExit(2) from None
    raise SystemExit(3 if result["requires_attention"] else 0)
