import argparse
import json
from collections.abc import Sequence

from harness_core import catalog, public_resets, roster_advice
from harness_core.catalog import Report
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS, task_text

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
    return f"usage {age(usage['age_seconds'])} old · " + (", ".join(details) or "no windows")


def _header(row: Report) -> str:
    policy = "limit" if row["age_enforced"] else "warn after"
    return f"{row['providerInstanceId']} · catalog age {age(row['age_seconds'])} ({policy} {row['max_age_hours']}h)"


def _public_reset(row: Report) -> str:
    details = [f"Public reset · {row['status']}"]
    if "banked_grant_at" in row:
        details.append(f"banked grant at {row['banked_grant_at']}")
    if "announced_at" in row:
        details.append(f"reported {row['announced_at']}")
        details.append(f"completion reported {row['completed_at']}" if row["completed_at"] else "no completion reported")
    if "evidence" in row:
        details.append(f"{row['evidence']} at {row['changed_at']} · {row['used_before']:g}% to {row['used_after']:g}% used")
        if "used_follow_up" in row:
            details.append(f"still {row['used_follow_up']:g}% at {row['follow_up_at']}")
    for field, label in (("read_at", "account read"), ("checked_at", "feed checked")):
        if field in row:
            details.append(f"{label} {row[field]}")
    return " · ".join(details)


def _line(row: Report) -> str:
    if row.get("status") in ("retired", "reserved"):
        return f"{row['line']} · {row['status']}"
    if not row["ok"]:
        return f"{row['line']} · {_problem(row, listing=True)}"
    effort = "no effort control"
    if row["effort_option"]:
        effort = f"{row['effort_option']} [{', '.join(row['efforts'])}]"
    default = " (default)" if row["is_default"] else ""
    return f"{row['line']} → {row['target']['model']}{default}{_version(row)} · {effort}"


def _version(row: Report) -> str:
    return " (pinned)" if row.get("version", {}).get("pinned") else ""


def _facts(row: Report) -> None:
    for fact in row.get("facts", []):
        due = " · review due" if fact["review_due"] else ""
        scope = f"{fact['line']} · " if "line" in fact else ""
        print(f"    {scope}{fact['summary']} · observed {fact['observed_at']} · review by {fact['review_by']}{due} · {fact['source_url']}")


def _samples(entry: Report, result: Report) -> None:
    evidence = entry["local_evidence"]
    if not evidence:
        print("    Local evidence unavailable for this line.")
        return
    samples = [f"{key} {s['count']}/{s['sample_size']}" if s else f"{key} unavailable" for key, s in evidence["operations"].items()]
    days = result["evidence_windows_days"]["operations"]
    print(f"    all tasks · {days}d · " + ", ".join(samples))


def _local_usage(entry: Report) -> None:
    if not (usage := entry.get("local_usage")):
        return
    if not usage.get("windows"):
        status = "not confirmed at the moment" if usage["status"] == "unconfirmed" else usage["status"]
        print(f"    Local usage {status}.")
        return
    details = [f"{window['used_pct']:g}% used, resets {window['reset_at']}" for window in usage["windows"]]
    pace = usage["pace_pct_hour"]
    details.append("pace unknown" if pace is None else f"fastest pace {pace:g} percentage points per hour")
    if usage["pending"] is None:
        details.append("pending starts unknown")
    elif usage["pending"]:
        details.append("starts pending")
    print("    Local usage · " + " · ".join(details))


def _advice(result: Report) -> None:
    order = result["preference"]
    last = result["last_sync"]
    synced = f" · last good sync {age(last['age_seconds'])} ago" if last else ""
    print(f"{result['kind']} · {order['source']} · {order['observed_at']} · review by {order['review_by']} · local evidence {result['local_evidence']}{synced}")
    for warning in result["warnings"]:
        print("Warning:", warning)
    for entry in result["candidates"]:
        mark = "Eligible" if entry["eligible"] else "Excluded"
        if entry["selector"] in result["tied"]:
            mark = "Tied"
        if result["recommended"] == entry["selector"]:
            mark = "Recommended"
        detail = f"{entry['target']['model']}{_version(entry)} {entry['applied_effort']}" if entry["ok"] else f"{entry['code']} · {entry['hint']}"
        print(f"{mark} · {entry['selector']} · {detail} · {entry['capacity']} · {entry['billing_model']}")
        _local_usage(entry)
        if mark == "Recommended" or mark == "Excluded" and entry["ok"]:
            print(f"    {entry['reason']}")
        if numbers := entry.get("ranking", {}).get("technical"):
            print(
                f"    This version here · {numbers['failures']}/{numbers['runs']} technical failures · "
                f"{numbers['unclassified']} unclassified · {numbers['since']} to {numbers['through']}"
            )
        for warning in entry.get("warnings", []):
            print("  Warning:", warning)
        if entry["ok"] and result["local_evidence"] == "available":
            _samples(entry, result)
        _facts(entry)
        for prior in entry["priors"]:
            flags = ", ".join(prior["stale"]).replace("_", " ") or "current"
            listed = prior.get("listed_as", prior["tested_version"])
            label = f"{prior['metric']} {prior['score']}"
            if suite := prior.get("suite"):
                label = f"{suite} · {prior['population']} · {label}" if not label.startswith(suite) else f"{label} {prior['unit']}"
            print(
                f"    {label} · {listed} · {prior['tested_effort']} · {prior['tested_harness']} · "
                f"{prior['observed_at']} · review by {prior['review_by']} · {flags} · {prior['source_url']}"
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
            print("  " + _public_reset(provider["public_reset"]))
            _facts(provider)
            for warning in provider["warnings"]:
                print("  Warning:", warning)
            if provider.get("code"):
                print("  " + _problem(provider))
            for line in provider["lines"]:
                state = f" · {line['capacity']}" if "capacity" in line else ""
                print("  " + _line(line) + state)
                _local_usage(line)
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
    if argv and argv[0] in roster_runs.ACTIONS:
        return roster_runs.run(argv)
    if argv and argv[0] in roster_versions.ACTIONS:
        return roster_versions.run(argv)
    parser = argparse.ArgumentParser(
        prog="harness roster",
        description="Display a local T3 model inventory or a single delegate_task target.",
        allow_abbrev=False,
        epilog=f"Run records: {', '.join(roster_runs.ACTIONS)}. Versions in use: {', '.join(roster_versions.ACTIONS)} (each takes --help). T3 polls on client demand. Healthy Codex skips scheduled catalog checks.",
    )
    parser.add_argument("command", nargs="?", choices=["resolve", "advise"])
    parser.add_argument("--kind", choices=KINDS, help="Task kind for read-only advice")
    parser.add_argument("--task", help="Title used for work place, to break ties repeatably")
    parser.add_argument("--ticket", help="Ticket used for work place, if any")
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
    if args.task is not None and (args.command != "advise" or not task_text(args.task)):
        parser.error("--task requires advise and a nonempty title")
    if args.ticket is not None and not args.task:
        parser.error("--ticket requires --task")
    if args.command == "resolve":
        instance, _, line = (args.selector or "").partition("/")
        if not catalog.valid_selector(instance, line, args.effort):
            parser.error("resolve requires INSTANCE/LINE or INSTANCE/default and an optional effort tier")
        result = catalog.Catalog(max_age_hours=args.max_age_hours).resolve(instance, line, args.effort)
    else:
        if args.effort is not None or args.selector is not None:
            parser.error("--effort requires resolve")
        if args.command == "advise" and args.kind is None:
            parser.error("advise requires --kind")
        snapshot = catalog.Catalog(max_age_hours=args.max_age_hours)
        try:
            advice = roster_advice.Advice(snapshot)
            result = advice.advise(args.kind, task=args.task or "", ticket=args.ticket or "") if args.kind else advice.inventory()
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
        if "providers" in result:
            public_resets.roster(snapshot, result["providers"])
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _render(result)
    return 0 if result["ok"] else 1
