"""Show or change which version of a model line is in use on this machine."""

import argparse
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from harness_core import (
    catalog,
    line_versions,
    selection,
    version_news,
    version_trials,
)
from harness_core.errors import HarnessError

from .roster_runs import age

_HELP = {
    "versions": "Show the version of each line that everybody gets, what is on trial, what failed and what people left.",
    "upgrade": "Sync the record of runs, notice new versions and write down what passed and what failed.",
    "use": "Use a version now. It stays until a person ends that.",
    "back": "Leave a version, in use or on trial. It is not offered again.",
    "pin": "Keep a line on one version, and try nothing newer.",
    "release": "End what a person chose for a line. The rule decides again at once.",
    "allow": "Let a version that was left or failed be tried anew.",
    "noted": "Take a line about a version away. Nothing else changes. What lasts comes back after a week.",
}
ACTIONS = tuple(_HELP)
_REFRESH = "In T3, open Settings, Providers, and select Refresh provider status."
_HINTS = {
    "line_versions_off": "This machine does not follow model versions yet, so a line gives the newest one that T3 lists. The lead switches it on (docs/roster.md).",
    "line_versions_by": "Say who decided: --by lead or --by owner.",
    "line_versions_reason": f"Give the reason in one line of at most {line_versions.MAX_REASON} characters.",
    "line_versions_unknown_line": "Name a line that harness roster versions shows.",
    "line_versions_not_listed": "T3 does not list this version. harness roster shows what it lists.",
    "line_versions_two_readings": "This is the name of the line and of one version in it, so nobody can tell which is meant. Name another version. harness roster versions shows them.",
    "line_versions_never_here": "This version is not known here, or it was left already. Nothing was changed.",
    "line_versions_not_sent_back": "Nobody left this version, and it has not failed. Nothing was changed.",
    "line_versions_nothing_left": "T3 lists no other version that nobody left. Nothing was changed.",
    "line_versions_not_held": "No person chose a version for this line. Nothing was changed.",
    "line_versions_owner": "The owner decided this. Only --by owner changes it.",
    "line_versions_no_list": f"T3's list for this provider cannot be read now, and the last one did not hold this version. {_REFRESH}",
    "line_versions_unreadable": "The record of the model versions cannot be read, so nothing can be written to it. harness roster versions says what to do.",
    "line_versions_readonly": "This session may not write the record of the model versions. Run it in one that may.",
    "line_versions_not_written": "Nothing was written. Look at the disk and run it again.",
    "line_versions_busy": "Another session is writing to the record of the versions. Try again.",
    "version_news_none": "No line with this mark is shown now. A newer one has another mark. Nothing was changed.",
    "roster_config_invalid": "Check roster-facts.toml in the harness config directory.",
}
_FOUND = {
    "listed": "T3 lists it now",
    "passed": "it passed",
    "failed": "it failed",
    "not passed": "it has not passed any more",
    "not failed": "it has not failed any more",
}
_WHY = {
    "trial": "its trial is done",
    "worked_here": "it has worked here",
    "does_not_start": "it does not start here",
    "breaks_rules": "it broke one of our rules in two threads",
    "corrected": "a run was corrected",
}


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="harness roster", description=__doc__, allow_abbrev=False
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in _HELP.items():
        sub = actions.add_parser(name, description=text, allow_abbrev=False)
        sub.add_argument("--json", action="store_true")
        if name in ("versions", "upgrade"):
            continue
        if name == "noted":
            sub.add_argument("marks", metavar="MARK", nargs="+")
            continue
        whole = name == "release"
        sub.add_argument(
            "target", metavar="INSTANCE/LINE" if whole else "INSTANCE/MODEL"
        )
        sub.add_argument("--by", required=True, choices=line_versions.PEOPLE)
        sub.add_argument(
            "--reason", required=True, help="Why, in the words of who decided."
        )
    return parser.parse_args(argv)


def _line(
    key: line_versions.Key, line: line_versions.Line, look: version_trials.Look
) -> dict[str, Any]:
    """What holds for one line now, and what it rests on."""
    listed = look.snapshot.listed(*key)
    model, why = line.answer(listed)
    trouble = look.snapshot.list_trouble(*key)
    lasts = version_trials.lasting(key, line, look)
    now = line_versions.now().timestamp()
    return {
        "instance": key[0],
        "line": key[1],
        "in_use": model,
        "why": why,
        "choice": line.choice and line.choice._asdict(),
        "trouble": f"{lasts.text} {version_trials.offer(lasts.ways)}" if lasts else "",
        "trials": [
            {
                "model": tried,
                "age_seconds": int(now - line.versions[tried].begun),
                "why": version_trials.explain(key, line, tried, look),
            }
            for tried in line.tried(listed)
        ],
        "passed": {m: v.passed._asdict() for m, v in line.versions.items() if v.passed},
        "failed": {m: v.failed._asdict() for m, v in line.versions.items() if v.failed},
        "left": {m: word._asdict() for m, word in line.left.items()},
        "list": trouble["text"] if trouble else "",
    }


def found(changes: Sequence[version_trials.Change]) -> list[dict[str, Any]]:
    return [
        {"instance": key[0], "line": key[1], "model": model, "what": what, "why": why}
        for (key, model, what, why) in changes
    ]


def _versions(snapshot: catalog.Catalog) -> dict[str, Any]:
    look = version_trials.view(snapshot)
    return {
        "news": version_news.lines(look),
        "lines": [_line(*of, look) for of in sorted(look.record.lines.items())],
        "notes": look.record.notes(),
        "due": found(look.due),
        "stopped": _stopped(look),
    }


def _upgrade(snapshot: catalog.Catalog) -> dict[str, Any]:
    synced = selection.drain()
    look = version_trials.advance(snapshot, failed=synced["error"])
    lists = {key: look.snapshot.list_trouble(*key) for key in sorted(look.plan.lines)}
    return {
        "sync": synced,
        "found": found(look.changes),
        "due": found(look.due),
        "waiting": [*version_news.lines(look), *version_trials.waiting(look)],
        "lists": {"/".join(key): of["text"] for key, of in lists.items() if of},
        "stopped": _stopped(look),
        "settled": not (look.record.broken or look.stopped or look.due),
    }


def _stopped(look: version_trials.Look) -> dict[str, Any] | None:
    if look.stopped is None:
        return None
    return look.stopped | {"way_out": version_trials.way_out(look.stopped)}


def _say(snapshot: catalog.Catalog, args: argparse.Namespace) -> dict[str, Any]:
    said = version_trials.say(
        snapshot, args.action, args.target, by=args.by, reason=args.reason
    )
    listed = snapshot.again().listed(*said.key)
    model, why = said.line.answer(listed)
    known, left = said.line.versions.get(said.model), said.model in said.line.left
    stays = ""
    if args.action in line_versions.CHOOSE and (left or (known and known.failed)):
        had = "was left" if left else "failed"
        stays = f"That {said.model} {had} stays on record, and it counts again after a release."
        if not said.line.refusal(listed, "allow", said.model, args.by):
            stays += f" To take it back in: harness roster allow {said.key[0]}/{said.model} --by {args.by} --reason WHY."
    return {
        "instance": said.key[0],
        "line": said.key[1],
        "word": args.action,
        "model": said.model,
        "already": said.already,
        "found": found(said.found),
        "in_use": model,
        "why": why,
        "stays": stays,
        "warning": said.trouble,
    }


def described(row: Mapping[str, Any]) -> str:
    why = f" · {_WHY[row['why']]}" if row["why"] else ""
    return f"{row['instance']}/{row['model']}: {_FOUND[row['what']]}{why}"


_ANSWERS = {
    "chosen": "a person chose it",
    "passed": "it is the newest one that passed",
    "untried": "none has passed yet",
    "failed": "it failed too, and nothing else is left",
    "left": "a person left every version that T3 lists",
}


def _show_said(result: dict[str, Any]) -> None:
    for row in result["found"]:
        print(described(row))
    if result["already"]:
        print("It is so already. Nothing was decided anew.")
    where = f"{result['instance']}/{result['line']}"
    print(f"{where} gives {result['in_use'] or 'none'} now: {_ANSWERS[result['why']]}.")
    if result["stays"]:
        print(result["stays"])
    if result["warning"]:
        print(f"Warning: {result['warning']}")


def _show_upgrade(result: dict[str, Any]) -> None:
    for row in result["found"]:
        print(described(row))
    for row in result["due"]:
        print("Found, but it could not be written now:", described(row))
    if not result["found"] and not result["due"]:
        print("Nothing new was found.")
    for line in result["waiting"]:
        print(line)
    if error := result["sync"]["error"]:
        print(f"The sync failed ({error}).")
    for name, trouble in result["lists"].items():
        print(f"{name}: {trouble}")
    _show_stopped(result["stopped"])


def _show_stopped(stopped: dict[str, Any] | None) -> None:
    if stopped:
        print(f"Nothing is decided by itself now. {stopped['way_out']}")


def _show_noted(result: dict[str, Any]) -> None:
    print(f"Noted: {', '.join(result['noted'])}.")


def _show_versions(result: dict[str, Any]) -> None:
    for note in result["notes"]:
        print("Warning:", note)
    for line in result["news"]:
        print(line)
    for row in result["lines"]:
        _show_line(row)
    if not result["lines"] and not result["notes"]:
        print(
            "Nothing is recorded yet. harness roster upgrade writes down what works here."
        )
    for row in result["due"]:
        print("Written with the next upgrade or session start:", described(row))
    _show_stopped(result["stopped"])


def _show_line(row: dict[str, Any]) -> None:
    parts = [f"{row['instance']}/{row['line']}"]
    parts.append(f"{row['in_use'] or 'none'} in use: {_ANSWERS[row['why']]}")
    if choice := row["choice"]:
        day = datetime.fromtimestamp(choice["at"], UTC).date().isoformat()
        # Who ran the command, as it was recorded then. That is no proof.
        parts.append(
            f"{choice['word']} {choice['model']} {day} by the {choice['by']}, from {choice['thread'] or 'no thread'}: {choice['why']}"
        )
    for trial in row["trials"]:
        parts.append(f"{trial['model']} on trial for {age(trial['age_seconds'])}")
    for model, fact in row["failed"].items():
        parts.append(f"{model} failed: {_WHY[fact['why']]}")
    for model, word in row["left"].items():
        parts.append(f"{model} left by the {word['by']}: {word['why']}")
    print(" · ".join(parts))
    trials = [f"{t['model']}: {t['why']}" for t in row["trials"] if t["why"]]
    for text in filter(None, [row["trouble"], *trials, row["list"]]):
        print("  " + text)


def run(argv: Sequence[str]) -> int:
    args = _parse(argv)
    snapshot = catalog.Catalog()
    status = 0
    try:
        if not line_versions.switched_on():
            raise HarnessError("line_versions_off")
        if args.action == "versions":
            result, show = _versions(snapshot), _show_versions
        elif args.action == "upgrade":
            result, show = _upgrade(snapshot), _show_upgrade
            status = int(not result["settled"])
        elif args.action == "noted":
            look = version_trials.view(snapshot)
            result = {"noted": version_news.note(look, args.marks)}
            show = _show_noted
        else:
            result, show = _say(snapshot, args), _show_said
    except HarnessError as exc:
        result = {"error": exc.code}
        off = exc.code == "line_versions_off" and line_versions.trouble()
        if hint := off or _HINTS.get(exc.code):
            result["hint"] = hint
        print(json.dumps(result) if args.json else " · ".join(result.values()))
        return 1
    if args.json:
        print(json.dumps(result))
    else:
        show(result)
    return status
