"""Synchronize local run facts, record a decision or read a rolling report."""

import argparse
import json
from collections.abc import Sequence
from typing import Any, NoReturn

from harness_core import catalog, line_versions, selection, t3_runs
from harness_core.errors import HarnessError
from harness_core.roster_contract import KINDS, REASONS


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse embeds raw arguments in errors. Do not copy them into diagnostics.
        self.print_usage()
        self.exit(2, "Invalid run record arguments. See --help for accepted values.\n")


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(prog="harness roster", description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("sync", "choice", "handback", "outcome", "report"):
        sub = actions.add_parser(name, allow_abbrev=False)
        sub.add_argument("--json", action="store_true")
        if name == "report":
            sub.add_argument("--days", type=int, default=7)
        elif name != "sync":
            sub.add_argument(
                "key",
                metavar="RUN-OR-THREAD",
                help="An exact run ID, or the thread's latest finished run. Use the exact ID to correct a record.",
            )
        if name in ("choice", "handback"):
            sub.add_argument("--kind", choices=KINDS, required=name == "choice")
        if name == "choice":
            sub.add_argument("--recommended", required=True, metavar="INSTANCE/LINE")
            sub.add_argument("--reason", choices=REASONS)
        if name == "handback":
            sub.add_argument(
                "--clean",
                choices=("yes", "no"),
                required=True,
                help="Did the lead's first read and gate require no changes?",
            )
        if name == "outcome":
            sub.add_argument("--verdict", required=True, choices=selection.VERDICTS)
            sub.add_argument("--cause", required=True, choices=selection.CAUSES)
            sub.add_argument(
                "--rounds",
                type=int,
                help="Certify landing and record exact fix rounds since first hand-back.",
            )
            sub.add_argument(
                "--confirmed",
                metavar="C,H,M,L",
                help="Confirmed findings charged to this model, in critical, high, medium, low order.",
            )
            sub.add_argument(
                "--broke",
                metavar="RULE",
                help="A rule of ours that the model broke, as one lower-case word with underscores. "
                "The same word in two threads sends a new version back.",
            )
    return parser.parse_args(argv)


def _act(args: argparse.Namespace) -> dict[str, Any]:
    if args.action == "sync":
        result = selection.sync(extra=15)
        # Between two pages some runs still carry the names being corrected.
        if not result["more"]:
            result["unread"] = selection.unread_names(catalog.Catalog())
        return result
    if args.action == "report":
        return selection.report(days=args.days) | {
            "unread": selection.unread_names(catalog.Catalog())
        }
    if args.action == "choice":
        run_id = selection.choice(
            args.key, kind=args.kind, recommended=args.recommended, reason=args.reason
        )
    elif args.action == "handback":
        run_id = selection.handback(args.key, kind=args.kind, clean=args.clean == "yes")
    else:
        try:
            confirmed = (
                None
                if args.confirmed is None
                else tuple(int(n) for n in args.confirmed.split(","))
            )
        except ValueError:
            raise HarnessError("selection_invalid_outcome") from None
        run_id = selection.outcome(
            args.key,
            verdict=args.verdict,
            cause=args.cause,
            rounds=args.rounds,
            confirmed=confirmed,
            broke=args.broke,
        )
    return {"run_id": run_id} | ({} if args.action == "choice" else _looked())


def _looked() -> dict[str, Any]:
    """What this judgment changes about the versions here. Another session may have looked at
    the run just before, so whoever corrects one looks again at once."""
    if not line_versions.switched_on():
        return {}
    from harness_core import version_trials

    from . import roster_versions

    try:
        look = version_trials.advance(catalog.Catalog(), judged=True)
    except HarnessError as exc:
        return {"versions": f"Model versions were not looked at ({exc.code})."}
    found = roster_versions.found([*look.changes, *look.due])
    said = [*look.record.notes(), *map(roster_versions.described, found)]
    return {"versions": ". ".join(said)}


def age(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h {(seconds // 60) % 60}m"


def refusal(run: dict[str, Any]) -> str:
    """What no longer is as recorded. The thread and the place are named with both values."""
    stored, found = run["stored"], run["found"]
    said: list[str] = []
    for what in run["differs"]:
        key = {"thread": "thread_id", "place": "ordinal"}.get(what)
        if what == "unreadable":
            said.append("cannot be read in T3")
            continue
        if key is None:
            said.append(f"another {what} in T3")
            continue
        new = "unreadable" if found[key] is None else found[key]
        said.append(f"{what} {stored[key]} recorded, {new} in T3")
    return f"{run['run_id']} · {', '.join(said)}"


def _show(result: dict[str, Any]) -> None:
    if "run_id" in result:
        print("Recorded for run", result["run_id"])
        if said := result.get("versions"):
            print(said)
        return
    print(
        f"Source {result['source']} · child threads with nothing recorded {result['unrecorded_children']}"
    )
    print(f"Last sync page · rows not accepted: {result['rows_not_accepted']}")
    for run in result["refused"]["runs"]:
        print("Refused run", refusal(run))
    if result["refused"]["count"] > len(result["refused"]["runs"]):
        print(f"Refused runs in total {result['refused']['count']}")
    if unread := result.get("unread"):
        for row in unread["lines"]:
            print(
                f"No advice reads {row['instance']}/{row['line']} · {row['runs']} runs and "
                f"{row['handbacks']} hand-backs lost to it · asked for {row['asked']}"
            )
        if unread["unchecked"]:
            print(
                f"Names of {unread['unchecked']} runs not checked. T3's model list is unavailable."
            )
    if "runs" in result:
        print(
            f"{result['runs']} retained · {result['unknown']} unknown status · {result['missing']} missing · {result['pruned']} retired"
        )
        if result["more"]:
            print("More pages pending. Run harness roster sync again.")
        if result.get("facts_more"):
            files = result["facts_left"]
            left = f"{files} files of receipts" if files else "some events"
            print(
                f"Every run is in. Of the results of checks, {left} are still to be read. Run harness roster sync again."
            )
        if result.get("facts_errors"):
            print("Local evidence sources unavailable", result["facts_errors"])
        if result["newer_host"]:
            print("Newer T3 schema with compatible shape", result["migration"])
        if result["capacity_warning"]:
            print("Run detail at or above 80% of retention capacity.")
        return
    print(
        f"First hand-backs in the last {result['days']} days · last good sync {age(result['sync_age_seconds'])} ago"
    )
    if result["sync_error"]:
        print(
            f"The last sync failed ({result['sync_error']}). These figures are {age(result['sync_age_seconds'])} old."
        )
    if result["uncredited"]:
        print(
            f"{result['uncredited']} runs count for no model, because more than one answered or the name is unclear."
        )
    if result["incomplete"]:
        print("Partial history for the selected window.")
    for row in result["lines"]:
        rounds = (
            f"{row['rounds']}/{row['landed']} (mean {row['rounds'] / row['landed']:.2f})"
            if row["landed"]
            else "— (n=0)"
        )
        counts = (
            "/".join(str(row[k]) for k in ("critical", "high", "medium", "low"))
            if row["assessed"]
            else "—"
        )
        print(
            f"{row['instance']}/{row['line'] or '?'} · {row['kind'] or '?'} ({row['kind_source']}) · "
            f"first clean {row['clean']}/{row['handbacks']} · rounds/landed {rounds} · "
            f"confirmed C/H/M/L {counts} (n={row['assessed']})"
        )
    _show_hand_ins(result)


def _show_hand_ins(result: dict[str, Any]) -> None:
    """What the hand-ins themselves showed. The marks above are the lead's, and are never mixed with it."""
    for row in result["first_hand_ins"]:
        reasons = f" ({row['reasons']})" if row["reasons"] else ""
        print(
            f"{row['instance']}/{row['line'] or '?'} · {row['kind'] or '?'} · first hand-ins with harness work submit: "
            f"{row['accepted']} accepted, {row['returned']} returned, {row['unknown']} not known{reasons}"
        )
    if result["without_hand_in"]:
        print(
            f"{result['without_hand_in']} threads with writing handed nothing in that way."
        )


def _stale() -> dict[str, str]:
    """How old the evidence is that a failed command leaves in use."""
    try:
        last = selection.last_sync()
    except HarnessError:
        # The store itself is the problem, and its code is already in the result.
        return {}
    if last is None:
        return {}
    return {"last_good_sync": f"last good sync {age(last['age_seconds'])} ago"}


def run(argv: Sequence[str]) -> int:
    args = _parse(argv)
    try:
        result = _act(args)
    except HarnessError as exc:
        result = {"error": exc.code}
        if args.action in ("sync", "report"):
            result["source"] = t3_runs.status()
            result |= _stale()
        if exc.code == "selection_sync_pending":
            result["hint"] = "Run harness roster sync."
        print(json.dumps(result) if args.json else " · ".join(result.values()))
        return 1
    if args.json:
        print(json.dumps(result))
    else:
        _show(result)
    return 0
