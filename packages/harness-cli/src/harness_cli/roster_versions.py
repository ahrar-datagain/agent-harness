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
    "versions": "Show the version in use of each line, what is on trial and what was sent back.",
    "upgrade": "Sync the record of runs, notice new versions and take the steps that are due.",
    "use": "Put a version into use now. It stays until a person ends that.",
    "back": "Leave a version, in use or on trial. It is not offered again.",
    "pin": "Keep a line on one version, and try nothing newer.",
    "release": "End what a person chose for a line. The rule decides again from then on.",
    "allow": "Let a version that was sent back be tried again, or count one anew from now.",
    "noted": "Take away the line about a change of the rule. Nothing else changes.",
    "restore": "Put the last copy in the place of a record that is damaged or gone. The old one is kept.",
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
    "line_versions_never_here": "This version is not listed and was never in use here, or it was sent back already. Nothing was changed.",
    "line_versions_not_sent_back": "This version was not sent back, and it is not in use. Nothing was changed.",
    "line_versions_nothing_left": "No other version is listed that was not sent back and that has not failed here. Nothing was changed.",
    "line_versions_wrong_step": "This step lacks something that is said of it later, so it was not written. That is a mistake in the harness. Nothing was changed.",
    "line_versions_not_held": "No person chose a version for this line. Nothing was changed.",
    "line_versions_owner": "The owner decided this. Only --by owner changes it.",
    "line_versions_no_list": f"T3's list for this provider cannot be read now, so nobody can tell what else can be used. {_REFRESH}",
    "line_versions_unreadable": "The record of the model versions in use cannot be read, so nothing can be written to it. harness roster versions says what to do.",
    "line_versions_sound": "The record can be read, so it stays as it is. Nothing was changed.",
    "line_versions_closed": "The record is there and cannot be opened from here. Look at the disk and at the rights of its folder. Nothing was changed.",
    "line_versions_no_copy": "There is no whole copy, so nothing was changed. To begin anew, move both away: the folder model-versions in the data folder of the harness, and model-versions-copy.sqlite3 in its state folder.",
    "state_lock_busy": "Another session is putting the copy in place. Look again.",
    "line_versions_readonly": "This session may not write the record of the model versions in use. Run it in one that may.",
    "line_versions_not_written": "Nothing was written. Look at the disk and run it again.",
    "version_news_none": "No line with this mark is shown now. A newer one has another mark. Nothing was changed.",
    "selection_readonly": "This session may not write the harness state. Run it in one that may.",
    "selection_locked": "Another session is writing to the ledger. Try again.",
    "line_versions_busy": "Another session is writing to the record of versions. Try again.",
    "roster_config_invalid": "Check roster-facts.toml in the harness config directory.",
}
# What the rule means by its reasons. A person's are in their own words.
_REASONS = {
    "worked_here": "it worked here before",
    "newest_listed": "the newest one listed",
    "newer_listed": "T3 lists it now",
    "conditions_met": "all conditions are met",
    "does_not_start": "it does not start here",
    "breaks_rules": "it broke one of our rules in two threads",
    "conditions_lost": "a condition is not met any more",
    "noted": "taken note of",
}


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="harness roster", description=__doc__, allow_abbrev=False
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in _HELP.items():
        sub = actions.add_parser(name, description=text, allow_abbrev=False)
        sub.add_argument("--json", action="store_true")
        if name in ("versions", "upgrade", "restore"):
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
    key: line_versions.Key, state: line_versions.State, look: version_trials.Look
) -> dict[str, Any]:
    """What holds for one line now, and the step behind it."""
    listed = look.snapshot.listed(*key)
    served = state.served(listed)
    return {
        "instance": key[0],
        "line": key[1],
        "in_use": state.in_use,
        "served": served,
        "since": state.since,
        "by": state.by,
        "reason": state.reason,
        "change": state.change,
        "thread": state.thread,
        "chosen": state.held,
        "pinned": state.pinned,
        "standing_in": version_trials.standing_in(key, state, look),
        "trouble": version_trials.failing(key, state, look),
        "trials": [
            {
                "model": model,
                "age_seconds": int(line_versions.now().timestamp() - state.seen[model]),
                # From the runs as they are now. None if nobody can ask them.
                "ready": version_trials.ready(key, state, model, look),
                "why": version_trials.explain(key, state, model, look),
                "facts": look.of(key, model).facts()
                | look.counts.get((key[0], model), {}),
            }
            for model in state.tried(listed)
        ],
        "sent_back": dict(sorted(state.sent_back.items())),
        "list": look.lists[key]["text"] if key in look.lists else "",
    }


def _versions(snapshot: catalog.Catalog) -> dict[str, Any]:
    look = version_trials.view(snapshot)
    return {
        "news": version_news.lines(look),
        "lines": [_line(*of, look) for of in sorted(look.recorded.lines.items())],
        "notes": look.record.notes(),
        "due": _shown(look.due),
        "stopped": _stopped(look),
    }


def _shown(steps: Sequence[line_versions.Step]) -> list[line_versions.Step]:
    """That a version is known to work changes nothing by itself, so nobody is told."""
    return [step for step in steps if step["step"] != "worked"]


def _upgrade(snapshot: catalog.Catalog) -> dict[str, Any]:
    synced = selection.drain()
    look = version_trials.advance(snapshot, failed=synced["error"])
    return {
        "sync": synced,
        "steps": _shown(look.steps),
        "due": _shown(look.due),
        "waiting": [*version_news.lines(look), *version_trials.waiting(look)],
        "lists": {
            "/".join(key): trouble
            for key, trouble in sorted(look.lists.items())
            if key in look.plan.lines
        },
        "stopped": _stopped(look),
        "settled": not (look.record.broken or look.trouble or look.stopped or look.due),
    }


def _stopped(look: version_trials.Look) -> dict[str, Any] | None:
    if look.stopped is None:
        return None
    return look.stopped | {"way_out": version_trials.way_out(look.stopped)}


def _why(row: Mapping[str, Any]) -> str:
    said: str = row["reason"]
    return said if row["by"] in line_versions.PEOPLE else _REASONS.get(said, said)


def _step(row: Mapping[str, Any]) -> str:
    model, before = row["model"], row["before"]
    what = row["step"].replace("_", " ")
    if model:
        what += f" {row['instance']}/{model}"
    if before and before != model:
        left = "after leaving" if row["step"] == "back" else "before"
        what += f" ({left} {before})"
    if over := row["facts"].get("failed"):
        what += f", also left because it fails here: {', '.join(over)}"
    return f"{what} · by the {row['by']}: {_why(row)}"


def _show_steps(result: dict[str, Any]) -> None:
    for row in result["steps"]:
        print(f"Change {row['n']} · {_step(row)}")
    if result["trouble"]:
        print(result["trouble"])
    if not result["steps"]:
        print("It is so already. Nothing was decided anew.")


def _show_upgrade(result: dict[str, Any]) -> None:
    for row in result["steps"]:
        print(f"Change {row['n']} · {_step(row)}")
    for row in result["due"]:
        print("Due, but it could not be recorded now:", _step(row))
    if not result["steps"] and not result["due"]:
        print("No step was due.")
    for line in result["waiting"]:
        print(line)
    if error := result["sync"]["error"]:
        print(f"The sync failed ({error}).")
    for name, trouble in result["lists"].items():
        print(f"{name}: {trouble['text']}")
    _show_stopped(result["stopped"])


def _show_stopped(stopped: dict[str, Any] | None) -> None:
    if stopped:
        print(f"Nothing is decided by itself now. {stopped['way_out']}")


def _show_noted(result: dict[str, Any]) -> None:
    changes = "change" if len(result["noted"]) == 1 else "changes"
    print(f"Noted. No session speaks of this {changes} any more.")
    if result["trouble"]:
        print(result["trouble"])


def _show_restored(result: dict[str, Any]) -> None:
    print(f"The record goes on with the copy of change {result['change']}.")
    print("What was decided after that is not in it. harness roster versions shows it.")
    if result["kept"]:
        print(f"What was there before is kept as {result['kept']}.")


def _show_versions(result: dict[str, Any]) -> None:
    for note in result["notes"]:
        print("Warning:", note)
    for line in result["news"]:
        print(line)
    for row in result["lines"]:
        _show_line(row)
    if not result["lines"] and not result["notes"]:
        print(
            "No version is recorded yet. harness roster upgrade records what is used now."
        )
    for row in result["due"]:
        print("Due with the next upgrade or session start:", _step(row))
    _show_stopped(result["stopped"])


def _show_line(row: dict[str, Any]) -> None:
    parts = [f"{row['instance']}/{row['line']}"]
    if row["in_use"]:
        since = datetime.fromtimestamp(row["since"], UTC).date().isoformat()
        how = "pinned" if row["pinned"] else "chosen"
        parts.append(f"{row['in_use']} in use")
        # Who ran the command of a person, as it was recorded then. That is no proof.
        ran = f", from {row['thread']}" if row["by"] in line_versions.PEOPLE else ""
        parts.append(
            f"{how} {since} by the {row['by']}: {_why(row)} (change {row['change']}{ran})"
        )
    for trial in row["trials"]:
        text = f"{trial['model']} on trial for {age(trial['age_seconds'])}"
        if "clean_count" in (facts := trial["facts"]):
            marked = facts["clean_count"] + facts["returned_count"]
            text += (
                f", {version_news.counted(facts['finished_count'], 'finished run')}, "
                f"{facts['clean_count']} of {marked} hand-ins clean"
            )
        parts.append(text)
    if row["sent_back"]:
        parts.append("sent back " + ", ".join(row["sent_back"]))
    print(" · ".join(parts))
    trials = [f"{t['model']}: {t['why']}" for t in row["trials"] if t["why"]]
    # The reason for a trial names the list already.
    texts = [row["standing_in"], row["trouble"], *(trials or [row["list"]])]
    for text in filter(None, texts):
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
            noted, trouble = version_news.note(look, args.marks)
            result = {"noted": noted, "trouble": trouble}
            show, status = _show_noted, int(bool(trouble))
        elif args.action == "restore":
            record, kept = line_versions.restore()
            result, show = {"change": record.last, "kept": kept}, _show_restored
        else:
            taken = version_trials.act(
                snapshot, args.action, args.target, by=args.by, reason=args.reason
            )
            result = {"steps": taken.steps, "trouble": taken.trouble}
            show, status = _show_steps, int(bool(taken.trouble))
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
    return status
