"""Create blinded tasks and summarize paired, externally verified work. Never start a model."""

import argparse
import hashlib
import json
import math
import random
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

type Record = dict[str, Any]
SUITE = Path(__file__).with_name("cases.json")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def unique(pairs: list[tuple[str, Any]]) -> Record:
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate field.")
    return result


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def cases(path: Path = SUITE) -> dict[str, Record]:
    data: list[Record] = json.loads(path.read_bytes(), object_pairs_hook=unique)
    result: dict[str, Record] = {}
    for task in data:
        key = task["id"]
        require(
            key not in result and LABEL.fullmatch(key) is not None,
            "Duplicate or invalid task.",
        )
        require(
            LABEL.fullmatch(task["role"]) is not None and bool(task["prompt"].strip()),
            "Missing task details.",
        )
        checks: list[str] = task["checks"]
        require(
            bool(checks)
            and len(set(checks)) == len(checks)
            and set(task["critical"]) <= set(checks),
            "Invalid rubric.",
        )
        result[key] = task
    require(bool(result), "No tasks.")
    return result


def design(
    suite: dict[str, Record],
    labels: list[str],
    repeats: int,
    seed: int,
    conditions: str,
) -> Record:
    require(
        len(set(labels)) == len(labels) >= 2
        and all(LABEL.fullmatch(x) for x in labels),
        "Use two or more distinct anonymous labels.",
    )
    require(
        type(repeats) is int
        and repeats > 0
        and type(seed) is int
        and bool(conditions.strip()),
        "Specify repeats, seed and conditions.",
    )
    # Counterbalance model order over consecutive trials. Keep each attempt
    # separate, including the ones that did not produce an answer.
    rng = random.Random(seed)
    block = list(labels)
    rng.shuffle(block)
    rows: list[Record] = []
    for attempt in range(repeats):
        order = list(suite)
        rng.shuffle(order)
        for index, key in enumerate(order):
            start = (index + attempt) % len(block)
            for label in block[start:] + block[:start]:
                rows.append(
                    dict(
                        case=key,
                        repeat=attempt + 1,
                        candidate=label,
                        state="pending",
                        checks=dict.fromkeys(suite[key]["checks"]),
                        seconds=None,
                        cost=None,
                        interventions=None,
                        evidence=None,
                    )
                )
    settings = {
        "schema": 1,
        "suite": digest(suite),
        "conditions": conditions,
        "labels": labels,
        "repeats": repeats,
        "seed": seed,
    }
    return settings | {"plan": digest(settings), "trials": rows}


def probability(wins: int, losses: int) -> float:
    """Two-sided exact sign test on distinct paired tasks. Ties carry no vote."""
    n = wins + losses
    if n == 0:
        return 1.0
    return min(
        1.0, 2 * sum(math.comb(n, i) for i in range(min(wins, losses) + 1)) / (1 << n)
    )


def metric(values: list[float]) -> Record | None:
    if not values:
        return None
    return {
        "median": statistics.median(values),
        "p90": sorted(values)[math.ceil(len(values) * 0.9) - 1],
    }


def summarize(suite: dict[str, Record], experiment: Record) -> Record:
    labels: list[str] = experiment["labels"]
    repeats: int = experiment["repeats"]
    original = design(
        suite, labels, repeats, experiment["seed"], experiment["conditions"]
    )
    require(
        experiment["schema"] == 1 and experiment["suite"] == original["suite"],
        "Task set or rubric changed.",
    )
    require(
        experiment["plan"] == original["plan"],
        "Conditions, roster or schedule changed.",
    )
    expected = {(r["case"], r["repeat"], r["candidate"]) for r in original["trials"]}
    by_role: dict[str, dict[str, list[Record]]] = defaultdict(lambda: defaultdict(list))
    for row in experiment["trials"]:
        task_id, attempt, label = row["case"], row["repeat"], row["candidate"]
        key = (task_id, attempt, label)
        require(
            type(attempt) is int and key in expected, "Unexpected or repeated trial."
        )
        expected.remove(key)
        task = suite[task_id]
        status = row["state"]
        require(
            status in ("pending", "unavailable", "timeout", "graded"),
            "Unknown trial state.",
        )
        checks: Record = row["checks"]
        require(set(checks) == set(task["checks"]), "Rubric does not match the task.")
        if status == "graded":
            require(
                all(type(v) is bool for v in checks.values()),
                "Missing or nonboolean grade.",
            )
        else:
            require(
                all(v is None for v in checks.values()),
                "Do not grade unavailable or unfinished trials.",
            )
        if status != "pending":
            require(
                re.fullmatch(r"[a-f0-9]{64}", row["evidence"] or "") is not None,
                "Record a SHA-256 evidence reference.",
            )
        for field in ("cost", "seconds"):
            value = row[field]
            if value is not None:
                require(
                    type(value) in (float, int) and math.isfinite(value) and value >= 0,
                    "Invalid cost or duration.",
                )
        if status in ("graded", "timeout"):
            require(
                row["seconds"] is not None
                and type(row["interventions"]) is int
                and row["interventions"] >= 0,
                "Missing elapsed time or human intervention count.",
            )
        veto = any(checks[name] is False for name in task["critical"])
        passed = (
            status == "graded" and all(checks.values()) and row["interventions"] == 0
        )
        by_role[task["role"]][label].append(row | {"passed": passed, "veto": veto})
    require(
        not expected,
        "Missing trial. Mark a failed launch unavailable instead of deleting it.",
    )
    roles: Record = {}
    for role, groups in sorted(by_role.items()):
        results: Record = {}
        reliable: dict[str, dict[str, bool]] = {}
        for label in labels:
            rows = groups[label]
            all_tasks: dict[str, list[bool]] = defaultdict(list)
            complete = [r for r in rows if r["state"] in ("timeout", "graded")]
            for r in complete:
                all_tasks[r["case"]].append(r["passed"])
            reliable[label] = {
                case: all(tries)
                for case, tries in all_tasks.items()
                if len(tries) == repeats
            }
            first = [r for r in complete if r["repeat"] == 1]
            costs = [r["cost"] for r in complete if r["cost"] is not None]
            results[label] = {
                "planned": len(rows),
                "attempted": len(complete),
                "pending": sum(r["state"] == "pending" for r in rows),
                "unavailable": sum(r["state"] == "unavailable" for r in rows),
                "timeouts": sum(r["state"] == "timeout" for r in rows),
                "critical_failures": sum(r["veto"] for r in complete),
                "first_try_passes": sum(r["passed"] for r in first),
                "first_try_tasks": len(first),
                "unassisted_passes": sum(r["passed"] for r in complete),
                "passed_every_repeat": sum(reliable[label].values()),
                "fully_tested_tasks": len(reliable[label]),
                "interventions": sum(r["interventions"] for r in complete),
                "seconds": metric([r["seconds"] for r in complete]),
                "cost_total": sum(costs)
                if costs and len(costs) == len(complete)
                else None,
            }
        baseline = labels[0]
        comparisons: Record = {}
        for label in labels[1:]:
            a, b = reliable[baseline], reliable[label]
            paired = a.keys() & b.keys()
            wins = sum(b[k] and not a[k] for k in paired)
            losses = sum(a[k] and not b[k] for k in paired)
            incomplete = len(paired) * repeats != results[label]["planned"]
            flag = (
                "critical_failure"
                if results[label]["critical_failures"]
                else "incomplete"
                if incomplete
                else "matched"
            )
            comparisons[label] = {
                "against": baseline,
                "paired_tasks": len(paired),
                "wins": wins,
                "losses": losses,
                "ties": len(paired) - wins - losses,
                "state": flag,
                "two_sided_sign_p": None if incomplete else probability(wins, losses),
            }
        roles[role] = {"candidates": results, "paired": comparisons}
    return {
        "suite": experiment["suite"],
        "conditions": experiment["conditions"],
        "roles": roles,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--suite", type=Path, default=SUITE)
    sub = p.add_subparsers(dest="action", required=True)
    pack = sub.add_parser("brief")
    pack.add_argument("case")
    setup = sub.add_parser("plan")
    setup.add_argument("labels", nargs="+")
    setup.add_argument("--repeats", type=int, required=True)
    setup.add_argument("--seed", type=int, required=True)
    setup.add_argument("--conditions", required=True)
    report = sub.add_parser("report")
    report.add_argument("input", type=Path)
    args = p.parse_args()
    try:
        tasks = cases(args.suite)
        if args.action == "brief":
            print(tasks[args.case]["prompt"])
            return 0
        if args.action == "plan":
            output = design(
                tasks, args.labels, args.repeats, args.seed, args.conditions
            )
        else:
            output = summarize(
                tasks, json.loads(args.input.read_bytes(), object_pairs_hook=unique)
            )
        print(json.dumps(output, indent=2, allow_nan=False))
        return 0
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        OverflowError,
        RecursionError,
    ) as error:
        print(
            str(error)
            if type(error) is ValueError
            else "Invalid experiment or input file.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
