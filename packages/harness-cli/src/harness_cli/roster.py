"""Display a local T3 model inventory or a single delegate_task target."""

import argparse
import json
from collections.abc import Sequence

from harness_core import catalog, roster_advice
from harness_core.catalog import Report
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS

from . import roster_runs, roster_versions
from .roster_runs import age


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
    return f"usage {age(usage['age_seconds'])} old · " + (
        ", ".join(details) or "no windows"
    )


def _header(row: Report) -> str:
    policy = "limit" if row["age_enforced"] else "warn after"
    return f"{row['providerInstanceId']} · catalog age {age(row['age_seconds'])} ({policy} {row['max_age_hours']}h)"


def _line(row: Report) -> str:
    if row.get("status") in ("retired", "reserved"):
        return f"{row['line']} · {row['status']}"
    if not row["ok"]:
        return f"{row['line']} · {_problem(row, listing=True)}"
    effort = "no effort control"
    if row["effort_option"]:
        effort = f"{row['effort_option']} [{', '.join(row['efforts'])}]"
    default = " (default)" if row["is_default"] else ""
    return (
        f"{row['line']} → {row['target']['model']}{default}{_version(row)} · {effort}"
    )


def _version(row: Report) -> str:
    """Only what differs from the plain case of one version, in use and not pinned."""
    version = row.get("version")
    if not version:
        return ""
    if row["matched_via"] == "trial":
        return f" (on trial, {version['in_use']} is in use)"
    pinned = " (pinned)" if version["pinned"] else ""
    return pinned + (f" ({version['trial']} is on trial)" if version["trial"] else "")


def _facts(row: Report) -> None:
    for fact in row.get("facts", []):
        due = " · review due" if fact["review_due"] else ""
        scope = f"{fact['line']} · " if "line" in fact else ""
        print(
            f"    {scope}{fact['summary']} · observed {fact['observed_at']} · review by {fact['review_by']}{due} · {fact['source_url']}"
        )


def _samples(entry: Report, result: Report) -> None:
    evidence = entry["local_evidence"]
    if not evidence:
        print("    Local evidence unavailable for this line.")
        return
    for group, days in result["evidence_windows_days"].items():
        scope = "all tasks" if group == "operations" else result["kind"]
        if group == "quality" and evidence["kind_sample_size"]:
            scope += f" n={evidence['kind_sample_size']}"
        samples = [
            f"{key} {s['count']}/{s['sample_size']}" if s else f"{key} unavailable"
            for key, s in evidence[group].items()
        ]
        print(f"    {scope} · {days}d · " + ", ".join(samples))


def _advice(result: Report) -> None:
    order = result["preference"]
    last = result["last_sync"]
    synced = f" · last good sync {age(last['age_seconds'])} ago" if last else ""
    print(
        f"{result['kind']} · {order['source']} · {order['observed_at']} · review by {order['review_by']} · local evidence {result['local_evidence']}{synced}"
    )
    for warning in result["warnings"]:
        print("Warning:", warning)
    for entry in result["candidates"]:
        mark = (
            "Recommended"
            if result["recommended"] == entry["selector"]
            else "Eligible"
            if entry["eligible"]
            else "Excluded"
        )
        detail = (
            entry["target"]["model"] + _version(entry)
            if entry["ok"]
            else f"{entry['code']} · {entry['hint']}"
        )
        print(
            f"{mark} · {entry['selector']} · {detail} · {entry['capacity']} · {entry['billing_model']}"
        )
        for warning in entry.get("warnings", []):
            print("  Warning:", warning)
        if entry["ok"] and result["local_evidence"] == "available":
            _samples(entry, result)
        _facts(entry)
        for prior in entry["priors"]:
            flags = ", ".join(prior["stale"]) or "current"
            print(
                f"    {prior['metric']} {prior['score']} · {prior['tested_version']} · {prior['tested_effort']} · {prior['tested_harness']} · {prior['observed_at']} · {flags} · {prior['source_url']}"
            )
    if result["enabled_instances"]:
        print("Enabled providers · " + ", ".join(result["enabled_instances"]))
    for instance, lines in result["alternative_lines"].items():
        print(f"{instance} lines · " + ", ".join(lines))
    if result["target"]:
        print(json.dumps(result["target"]))


def _render(result: Report) -> None:
    if "preference" in result:
        _advice(result)
        return
    if "providers" in result:
        for warning in result.get("warnings", []):
            print("Warning:", warning)
        if not result["providers"]:
            print(_problem(result))
        for provider in result["providers"]:
            header = [_header(provider), _usage(provider["usage"])]
            if "capacity" in provider:
                header.extend([provider["billing_model"], provider["capacity"]])
            print(" · ".join(header))
            _facts(provider)
            for warning in provider["warnings"]:
                print("  Warning:", warning)
            if provider.get("code"):
                print("  " + _problem(provider))
            for line in provider["lines"]:
                state = f" · {line['capacity']}" if "capacity" in line else ""
                print("  " + _line(line) + state)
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
        return roster_runs.run(argv)
    if argv and argv[0] in roster_versions.ACTIONS:
        return roster_versions.run(argv)
    parser = argparse.ArgumentParser(
        prog="harness roster",
        description=__doc__,
        allow_abbrev=False,
        epilog="Run records: sync, choice, handback, outcome, report. Versions in use: versions, upgrade, use, back, pin, release, allow, noted, restore (each takes --help). T3 polls on client demand. Healthy Codex skips scheduled catalog checks.",
    )
    parser.add_argument("command", nargs="?", choices=["resolve", "advise"])
    parser.add_argument("--kind", choices=KINDS, help="Task kind for read-only advice")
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
    result: Report
    if args.max_age_hours is not None and args.max_age_hours <= 0:
        parser.error("--max-age-hours must be a positive integer")
    if args.kind is not None and args.command != "advise":
        parser.error("--kind requires advise")
    if args.command == "resolve":
        instance, _, line = (args.selector or "").partition("/")
        if not catalog.valid_selector(instance, line, args.effort):
            parser.error(
                "resolve requires INSTANCE/LINE or INSTANCE/default and an optional effort tier"
            )
        result = catalog.Catalog(max_age_hours=args.max_age_hours).resolve(
            instance, line, args.effort
        )
    else:
        if args.effort is not None or args.selector is not None:
            parser.error("--effort requires resolve")
        if args.command == "advise" and args.kind is None:
            parser.error("advise requires --kind")
        snapshot = catalog.Catalog(max_age_hours=args.max_age_hours)
        try:
            advice = roster_advice.Advice(snapshot)
        except HarnessError as exc:
            if exc.code != "roster_config_invalid":
                raise
            hint = "Check roster-facts.toml in the harness config directory."
            if args.kind:
                result = {"ok": False, "code": exc.code, "hint": hint, "candidates": []}
            else:
                result = snapshot.roster()
                result["warnings"] = [
                    *result.get("warnings", []),
                    f"Showing the plain catalog without advice. {hint}",
                ]
        else:
            result = advice.advise(args.kind) if args.kind else advice.inventory()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _render(result)
    return 0 if result["ok"] else 1
