"""Display a local T3 model inventory or a single delegate_task target."""

import argparse
import json
from collections.abc import Sequence

from harness_core import catalog
from harness_core.catalog import Report


def _age(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h {(seconds // 60) % 60}m"


def _problem(row: Report, *, listing: bool = False) -> str:
    parts = [row["code"]]
    if row.get("conflicting_models"):
        parts.append("conflicting models " + ", ".join(row["conflicting_models"]))
    if not listing:
        parts.append("candidates " + (", ".join(row["candidates"]) or "none"))
    return " · ".join([*parts, row["hint"]])


def _usage(usage: Report | None) -> str:
    if not usage:
        return "usage unavailable"
    if usage.get("code"):
        return f"{usage['code']} · {usage['hint']}"
    details: list[str] = []
    for window in usage["windows"]:
        label = window["kind"]
        if window.get("id") and window["id"] != label:
            label += f" ({window['id']})"
        reset = f" resets {window['resetsAt']}" if "resetsAt" in window else ""
        details.append(f"{label} {window['usedPercent']}% used{reset}")
    if usage["needs_access"]:
        details.append("access required in T3")
    if usage["unavailable"]:
        details.append("usage probe unavailable")
    if usage["zero_spend_cap"]:
        details.append("zero spend cap")
    return f"usage {_age(usage['age_seconds'])} old · " + (
        ", ".join(details) or "no windows"
    )


def _header(row: Report) -> str:
    policy = "limit" if row["age_enforced"] else "warn after"
    return f"{row['providerInstanceId']} · catalog age {_age(row['age_seconds'])} ({policy} {row['max_age_hours']}h)"


def _line(row: Report) -> str:
    if row.get("status") in ("retired", "reserved"):
        return f"{row['line']} · {row['status']}"
    if not row["ok"]:
        return f"{row['line']} · {_problem(row, listing=True)}"
    effort = "no effort control"
    if row["effort_option"]:
        effort = f"{row['effort_option']} [{', '.join(row['efforts'])}]"
    default = " (default)" if row["is_default"] else ""
    return f"{row['line']} → {row['target']['model']}{default} · {effort}"


def _render(result: Report) -> None:
    if "providers" in result:
        if not result["providers"]:
            print(_problem(result))
        for provider in result["providers"]:
            print(f"{_header(provider)} · {_usage(provider['usage'])}")
            for warning in provider["warnings"]:
                print("  Warning:", warning)
            if provider.get("code"):
                print("  " + _problem(provider))
            for line in provider["lines"]:
                print("  " + _line(line))
        return
    if "providerInstanceId" in result:
        print(_header(result))
    for warning in result.get("warnings", []):
        print("Warning:", warning)
    if not result["ok"]:
        print(_problem(result))
        if result.get("efforts"):
            print("Offered efforts", ", ".join(result["efforts"]))
        return
    print(f"{_line(result)} · via {result['matched_via']}")
    print(json.dumps(result["target"]))


def run(argv: Sequence[str]) -> int:
    if argv and argv[0] in ("sync", "choice", "handback", "outcome", "report"):
        from harness_cli import roster_runs

        return roster_runs.run(argv)
    parser = argparse.ArgumentParser(
        prog="harness roster",
        description=__doc__,
        allow_abbrev=False,
        epilog="Run records: sync, choice, handback, outcome, report (each takes --help). T3 polls on client demand. Healthy Codex skips scheduled catalog checks.",
    )
    parser.add_argument("command", nargs="?", choices=["resolve"])
    parser.add_argument("selector", nargs="?", metavar="INSTANCE/LINE")
    parser.add_argument("--effort", metavar="TIER")
    parser.add_argument(
        "--max-age-hours",
        type=int,
        help=f"Reject catalogs older than N hours. By default, warn after {catalog.DEFAULT_MAX_AGE_HOURS} hours.",
        metavar="N",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.max_age_hours is not None and args.max_age_hours <= 0:
        parser.error("--max-age-hours must be a positive integer")
    if args.command:
        instance, _, line = (args.selector or "").partition("/")
        if not catalog.valid_selector(instance, line, args.effort):
            parser.error(
                "resolve requires INSTANCE/LINE or INSTANCE/default and an optional effort tier"
            )
        result = catalog.Catalog(max_age_hours=args.max_age_hours).resolve(
            instance, line, args.effort
        )
    else:
        if args.effort is not None:
            parser.error("--effort requires resolve")
        result = catalog.Catalog(max_age_hours=args.max_age_hours).roster()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _render(result)
    return 0 if result["ok"] else 1
