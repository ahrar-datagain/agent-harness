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
    version_files,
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
    "rebuild": "Go on with what both files prove when they go apart or none is whole. Both are kept.",
}
ACTIONS = tuple(_HELP)
_REFRESH = "In T3, open Settings, Providers, and select Refresh provider status."
_HINTS = {
    "line_versions_off": "This machine does not follow model versions yet, so a line gives the newest one that T3 lists. The lead switches it on (docs/roster.md).",
    "line_versions_by": "Say who decided: --by lead or --by owner.",
    "line_versions_reason": f"Give the reason in one line of at most {line_versions.MAX_REASON} characters.",
    "line_versions_unknown_line": "Name a line that harness roster versions shows.",
    "line_versions_not_listed": "T3 does not list this version. harness roster shows what it lists.",
    "line_versions_never_here": "This version is not listed and was never in use here, or it was sent back already. Nothing was changed.",
    "line_versions_sent_back": "This version was sent back. harness roster allow lets it be tried again.",
    "line_versions_not_sent_back": "This version was not sent back, and nothing is wrong with it. Nothing was changed.",
    "line_versions_nothing_left": "No other version is listed that was not sent back. Nothing was changed.",
    "line_versions_not_held": "No person chose a version for this line. Nothing was changed.",
    "line_versions_owner": "The owner decided this. Only --by owner changes it.",
    "line_versions_no_list": f"T3's list for this provider cannot be read now, so nobody can tell what else can be used. {_REFRESH}",
    "line_versions_unreadable": f"Neither file with the model versions is whole. harness roster versions names them. To go on with what they still prove: {line_versions.REBUILD}",
    "line_versions_split": f"The two files with the model versions go apart, and nothing is recorded before that is settled. harness roster versions says where. To go on with what both have: {line_versions.REBUILD}",
    "line_versions_closed": "One of the two files with the model versions cannot be opened, and nothing is recorded meanwhile. harness roster versions names it. Look at the disk and at the rights of its folder.",
    "line_versions_readonly": "This session may not write one of the two folders with the model versions. Run it in one that may.",
    "line_versions_not_written": "The step stands in neither file. Look at the disk and run it again.",
    "line_versions_sound": "The record of versions is in order. Nothing was changed.",
    "version_news_none": "No line with this mark is shown now. A newer one has another mark. Nothing was changed.",
    "selection_readonly": "This session may not write the harness state. Run it in one that may.",
    "selection_locked": "Another session is writing to the ledger. Try again.",
    "state_lock_busy": "Another session is writing to the record of versions. Try again.",
    "roster_config_invalid": "Check roster-facts.toml in the harness config directory.",
}
# What the rule means by its reasons. A person's are in their own words.
_REASONS = {
    "first_look": "the first look",
    "worked_here": "it worked here before",
    "newest_listed": "the newest one listed",
    "newer_listed": "T3 lists it now",
    "no_longer_listed": "the one before is not listed any more",
    "listed_again": "T3 lists it again",
    "conditions_met": "all conditions are met",
    "does_not_start": "it does not start here",
    "breaks_rules": "it broke one of our rules in two threads",
    "works_again": "it works again",
    "conditions_lost": "a condition is not met any more",
    "sent_back": "the one before was sent back",
    "unproven": "what a damaged file says about it proves nothing",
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
        if name != "rebuild":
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
    snapshot: catalog.Catalog, key: line_versions.Key, state: line_versions.State
) -> dict[str, Any]:
    """What is in effect now, and the choice behind it."""
    listed = snapshot.listed(*key)
    current, tried, chosen = state.current(listed), state.trial(listed), state.chosen
    return {
        "instance": key[0],
        "line": key[1],
        "in_use": None if state.paused else current,
        "listed": current in listed if listed and current else None,
        "stands_in": current is not None
        and not any(c.model == current for c in state.choices),
        "chosen": chosen and chosen._asdict(),
        "trial": tried,
        "trial_age_seconds": int(
            line_versions.now().timestamp() - state.known[tried or ""]
        )
        if tried
        else None,
        "trouble": state.trouble_text(),
        "sent_back": dict(sorted(state.sent_back.items())),
        "paused": state.paused,
    }


def _versions(snapshot: catalog.Catalog) -> dict[str, Any]:
    look = version_trials.view(snapshot)
    lines: list[dict[str, Any]] = []
    for key, state in sorted(look.recorded.lines.items()):
        row = _line(snapshot, key, state)
        after, tried = look.record.lines[key], row["trial"]
        # From the runs as they are now. None if nobody can ask them.
        row["ready"] = version_trials.ready(key, state, look)
        if tried and after.trial(snapshot.listed(*key)) == tried:
            row["why"] = version_trials.explain(key, after, look)
        if tried and (counts := look.counts.get((key[0], tried))):
            row["facts"] = look.of(key, tried).facts() | counts
        if state.trouble:
            row["trouble"] += " " + version_trials.remedy(key, state, look)
        if trouble := look.lists.get(key):
            row["list"] = trouble
        lines.append(row)
    return {
        "news": version_news.lines(look),
        "lines": lines,
        "notes": look.record.notes(),
        "health": look.record.health,
        "due": look.due,
        "stopped": _stopped(look),
    }


def _upgrade(snapshot: catalog.Catalog) -> dict[str, Any]:
    synced = selection.drain()
    look = version_trials.advance(snapshot, failed=synced["error"])
    return {
        "sync": synced,
        "steps": look.steps,
        "due": look.due,
        "notes": look.record.notes(),
        "waiting": [*version_news.lines(look), *version_trials.waiting(look)],
        "lists": {
            "/".join(key): trouble
            for key, trouble in sorted(look.lists.items())
            if key in look.plan.lines
        },
        "stopped": _stopped(look),
        "settled": not (
            look.record.notes()
            or look.stopped
            or look.due
            or any(state.paused for state in look.record.lines.values())
        ),
    }


def _stopped(look: version_trials.Look) -> dict[str, Any] | None:
    if look.stopped is None:
        return None
    return look.stopped | {"way_out": version_trials.way_out(look.stopped)}


def _rebuild(snapshot: catalog.Catalog, by: str, reason: str) -> dict[str, Any]:
    taken, lost = line_versions.rebuild(snapshot, by=by, reason=reason)
    return _made(taken) | {
        "lost": [step | {"again": _again(snapshot, taken, step)} for step in lost],
        "asks": [
            {"line": "/".join(key), "text": state.paused}
            for key, state in sorted(taken.record.lines.items())
            if state.paused
        ],
    }


def _again(
    snapshot: catalog.Catalog, taken: line_versions.Taken, step: version_files.Step
) -> str:
    """The command that decides the same once more, if it would change anything now."""
    kind, by = step["step"], step["by"]
    name = step["line"] if kind == "release" else line_versions.about(step)
    target = f"{step['instance']}/{name}"
    if not line_versions.works(taken.record, snapshot, kind, target, by):
        return ""
    return f"harness roster {kind} {target} --by {by} --reason WHY"


def _made(taken: line_versions.Taken) -> dict[str, Any]:
    """What a command did. It is done only when both files have it."""
    return {
        "steps": taken.steps,
        "mended": taken.mended,
        "notes": taken.record.notes(),
    }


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
    return f"{what} · by the {row['by']}: {_why(row)}"


def _show_steps(result: dict[str, Any]) -> None:
    for row in result["steps"]:
        print(f"Change {row['n']} · {_step(row)}")
    for text in result["mended"]:
        print(text)
    for text in result["notes"]:
        print("Not safe in both files yet:", text)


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


def _show_rebuild(result: dict[str, Any]) -> None:
    _show_steps(result)
    for row in result["lost"]:
        again = f" To decide it again: {row['again']}." if row["again"] else ""
        print(f"No longer decided: {_step(row)}.{again}")
    for row in result["asks"]:
        print(f"{row['line']} gives no version. {row['text']}")
    print("What the rule had done after that it decides anew from the runs.")


def _show_versions(result: dict[str, Any]) -> None:
    for note in result["notes"]:
        print("Warning:", note)
    for line in result["news"]:
        print(line)
    for row in result["lines"]:
        _show_line(row)
    if not result["lines"] and not result["health"]:
        print(
            "No version is recorded yet. harness roster upgrade records what is used now."
        )
    for row in result["due"]:
        print("Due with the next upgrade or session start:", _step(row))
    _show_stopped(result["stopped"])


def _show_line(row: dict[str, Any]) -> None:
    parts = [f"{row['instance']}/{row['line']}"]
    chosen, current = row["chosen"], row["in_use"]
    if row["paused"]:
        parts.append("gives no version")
    elif current is None:
        parts.append("no listed version is left")
    elif row["stands_in"]:
        parts.append(f"{current} stands in")
    else:
        parts.append(f"{current} in use")
    if chosen:
        since = datetime.fromtimestamp(chosen["since"], UTC).date().isoformat()
        how = "pinned" if chosen["pinned"] else "chosen"
        what = f"{how} {since} by the {chosen['by']}: {_why(chosen)}"
        if current != chosen["model"] and not row["paused"]:
            what = f"{chosen['model']} was {what}, and is used again when T3 lists it"
        parts.append(f"{what} (change {chosen['change']})")
    if row["listed"] is False:
        parts.append("not listed any more")
    if row["trial"]:
        text = f"{row['trial']} on trial for {age(row['trial_age_seconds'])}"
        if facts := row.get("facts"):
            marked = facts["clean_count"] + facts["returned_count"]
            runs = "run" if facts["finished_count"] == 1 else "runs"
            text += (
                f", {facts['finished_count']} finished {runs}, "
                f"{facts['clean_count']} of {marked} hand-ins clean"
            )
        parts.append(text)
    if row["sent_back"]:
        parts.append("sent back " + ", ".join(row["sent_back"]))
    print(" · ".join(parts))
    listing = row.get("list", {}).get("text", "")
    # The reason for a trial names the list already.
    texts = (row["paused"], row["trouble"], row.get("why") or listing)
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
            result = {"noted": version_news.note(look, args.marks)}
            show = _show_noted
        elif args.action == "rebuild":
            result = _rebuild(snapshot, args.by, args.reason)
            show, status = _show_rebuild, int(bool(result["notes"]))
        else:
            taken = line_versions.act(
                snapshot, args.action, args.target, by=args.by, reason=args.reason
            )
            result, show = _made(taken), _show_steps
            status = int(bool(result["notes"]))
            decided = any(s["by"] in line_versions.PEOPLE for s in taken.steps)
            if not decided and not args.json:
                print("It is so already. Nothing was decided anew.")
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
