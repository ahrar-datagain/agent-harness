import argparse
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from harness_core import catalog, line_versions
from harness_core.errors import HarnessError

_HELP = {
    "versions": "Show the version in use for each line and what people chose or left.",
    "use": "Use a version now. It stays until a person ends that.",
    "back": "Leave a version out of the choices for its line.",
    "pin": "Keep a line on one version.",
    "release": "End a choice and use the newest eligible version.",
    "allow": "Let a version that was left be chosen again.",
}
ACTIONS = tuple(_HELP)
_REFRESH = "In T3, open Settings, Providers, and select Refresh provider status."
_HINTS = {
    "line_versions_by": "Say who decided: --by lead or --by owner.",
    "line_versions_reason": f"Give the reason in one line of at most {line_versions.MAX_REASON} characters.",
    "line_versions_unknown_line": "Name a line that harness roster versions shows.",
    "line_versions_not_listed": "T3 does not list this version. harness roster shows what it lists.",
    "line_versions_two_readings": "This is the name of the line and of one version in it, so nobody can tell which is meant. Name another version. harness roster versions shows them.",
    "line_versions_never_here": "This version is not known here, or it was left already. Nothing was changed.",
    "line_versions_not_sent_back": "Nobody left this version. Nothing was changed.",
    "line_versions_nothing_left": "T3 lists no other version that nobody left. Nothing was changed.",
    "line_versions_not_held": "No person chose a version for this line. Nothing was changed.",
    "line_versions_owner": "The owner decided this. Only --by owner changes it.",
    "line_versions_no_list": f"T3's list for this provider cannot be read now, and the last one did not hold this version. {_REFRESH}",
    "line_versions_unreadable": "The record of the model versions cannot be read, so nothing can be written to it. harness roster versions says what to do.",
    "line_versions_readonly": "This session may not write the record of the model versions. Run it in one that may.",
    "line_versions_not_written": "Nothing was written. Look at the disk and run it again.",
    "line_versions_busy": "Another session is writing to the record of the versions. Try again.",
}


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="harness roster",
        description="Show or change which version of a model line is in use on this machine.",
        allow_abbrev=False,
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in _HELP.items():
        sub = actions.add_parser(name, description=text, allow_abbrev=False)
        sub.add_argument("--json", action="store_true")
        if name == "versions":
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


def _line(snapshot: catalog.Catalog, key: line_versions.Key) -> dict[str, Any]:
    line = snapshot.record.line(key)
    listed = snapshot.listed(*key)
    model, why = line.answer(listed)
    trouble = snapshot.list_trouble(*key)
    return {
        "instance": key[0],
        "line": key[1],
        "in_use": model,
        "why": why,
        "choice": line.choice and line.choice._asdict(),
        "left": {m: word._asdict() for m, word in line.left.items()},
        "list": trouble["text"] if trouble else "",
    }


def _versions(snapshot: catalog.Catalog) -> dict[str, Any]:
    keys = {(i, line) for i, line, _ in snapshot.models()}
    keys.update(key for key, line in snapshot.record.lines.items() if line.words)
    return {
        "lines": [_line(snapshot, key) for key in sorted(keys)],
        "notes": snapshot.record.notes(),
    }


def _say(snapshot: catalog.Catalog, args: argparse.Namespace) -> dict[str, Any]:
    key, name, already, line = line_versions.say(
        snapshot, args.action, args.target, by=args.by, reason=args.reason
    )
    model, why = line.answer(snapshot.listed(*key))
    trouble = snapshot.list_trouble(*key)
    stays = ""
    if args.action in line_versions.CHOOSE and name in line.left:
        stays = f"That {name} was left stays on record, and it counts again after a release. To take it back in: harness roster allow {key[0]}/{name} --by {args.by} --reason WHY."
    return {
        "instance": key[0],
        "line": key[1],
        "word": args.action,
        "model": name,
        "already": already,
        "in_use": model,
        "why": why,
        "stays": stays,
        "warning": trouble["text"] if trouble else "",
    }


_ANSWERS = {
    "chosen": "a person chose it",
    "newest": "it is the newest eligible version",
    "left": "a person left every version that T3 lists",
    "missing": "T3 lists no version of this line",
}


def _show_said(result: dict[str, Any]) -> None:
    if result["already"]:
        print("It is so already. Nothing was decided anew.")
    where = f"{result['instance']}/{result['line']}"
    print(f"{where} gives {result['in_use'] or 'none'} now: {_ANSWERS[result['why']]}.")
    if result["stays"]:
        print(result["stays"])
    if result["warning"]:
        print(f"Warning: {result['warning']}")


def _show_versions(result: dict[str, Any]) -> None:
    for note in result["notes"]:
        print("Warning:", note)
    for row in result["lines"]:
        _show_line(row)
    if not result["lines"] and not result["notes"]:
        print("No versions listed.")


def _show_line(row: dict[str, Any]) -> None:
    """Who made a choice is whoever ran the command, as it was recorded then. That is no proof."""
    parts = [f"{row['instance']}/{row['line']}"]
    parts.append(f"{row['in_use'] or 'none'} in use: {_ANSWERS[row['why']]}")
    if choice := row["choice"]:
        day = datetime.fromtimestamp(choice["at"], UTC).date().isoformat()
        parts.append(
            f"{choice['word']} {choice['model']} {day} by the {choice['by']}, from {choice['thread'] or 'no thread'}: {choice['why']}"
        )
    for model, word in row["left"].items():
        parts.append(f"{model} left by the {word['by']}: {word['why']}")
    print(" · ".join(parts))
    if row["list"]:
        print("  " + row["list"])


def run(argv: Sequence[str]) -> int:
    args = _parse(argv)
    snapshot = catalog.Catalog()
    try:
        if args.action == "versions":
            result, show = _versions(snapshot), _show_versions
        else:
            result, show = _say(snapshot, args), _show_said
    except HarnessError as exc:
        result = {"error": exc.code}
        if hint := _HINTS.get(exc.code):
            result["hint"] = hint
        print(json.dumps(result) if args.json else " · ".join(result.values()))
        return 1
    if args.json:
        print(json.dumps(result))
    else:
        show(result)
    return 0
