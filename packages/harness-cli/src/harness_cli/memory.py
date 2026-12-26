"""Ask the harness for notes, record one, and say that one no longer holds: ``harness memory find``, ``add``, ``retire`` and
``status``.

An answer is a few pointers, never the notes themselves: where each note is, when it last changed, its type, why it is given
and whether the files it names are still there. Every caller gets project notes unless the workspace narrows it
(``[memory] project_readers``). A caller outside that list is told so in one line and still gets machine-wide notes.

`harness_core.memory.ask` looks at the notes and says which of them still hold. This module says it in words and leaves
nothing out: what could not be read, what is withheld and what no longer holds is counted beside every answer. Everything it
prints about a note goes through `sharing.line` or `sharing.values` last.
"""

import argparse
import contextlib
import dataclasses
import functools
import json
import os
import re
import shlex
import stat
import sys
import time
from collections.abc import Generator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Final

from harness_core import paths, radar, workspace_policy
from harness_core.errors import HarnessError, render
from harness_core.memory import (
    ask,
    moments,
    notes,
    notice,
    old_archive,
    policy,
    retire,
    sharing,
    stores,
    write,
)

if TYPE_CHECKING:
    from harness_core import shared

LIMIT_MAX: Final = 50
_LAST: Final = 3
"""So many of the notes that were retired last does `status` name."""
_ARRIVES: Final = "The other machines get it within 5 minutes where an agent works, else when the next one starts there."
MANY: Final = 3_000
"""Notes in one workspace from which on `status` says that every question takes seconds."""
_TO_OPEN: Final = (
    " Only the owner or the lead opens them, never the agent that asks, with these two lines in the project's "
    ".harness.toml: [memory] and project_readers = {names}"
)
_CLOSED: Final = (
    "memory: no project notes are read or changed while the policy file that holds for them cannot be read. "
    "Machine-wide notes are still there with --scope machine."
)
_HINTS: Final = {
    "memory_note_exists": (
        "A note with that name exists, and a note is never written over. Choose another name, and name the note it takes "
        "over from with --replaces."
    ),
    "memory_replace_same_name": (
        "The new note needs a name of its own: the old one stays where it is. Choose another --name."
    ),
    "memory_note_not_found": "No such note here. Name it by the path `harness memory find` printed, or by its file name.",
    "memory_note_changed": (
        "Somebody has changed that note, or what holds for it, since it was read here. What it says now is not retired or "
        "replaced by this command, and no note was written. Look at it again, and repeat the command if you still want that."
    ),
    "memory_replace_name_odd": (
        "The old note's file name has a character that no line can hold, so the new note could not name it. Record the new "
        "note without --replaces, then retire the old one."
    ),
    "memory_note_ambiguous": "More than one folder has a note of that name. Name it by the path `harness memory find` printed.",
    "memory_store_missing": (
        "Claude Code has no notes folder for this project yet (it makes one when it first saves a note here), and "
        "the harness does not invent one. Record the note machine-wide with --scope machine."
    ),
    "memory_store_unclear": "Nobody gets these notes, and nothing is written there.",
    "memory_note_has_credential": (
        "The note holds a token-shaped value at the place given. Take the value out and say where it is kept instead."
    ),
    "memory_private_list_required": (
        "A machine-wide note must pass the leak scan with the private list, and there is no list to scan with "
        "({where}). On other machines than the one that keeps the notes of all, that one has to be set: docs/memory.md."
    ),
    "memory_note_stays": (
        "A line of the note looks like a credential, so the note would go to no other machine. It was not sent. Take the "
        "line out and say where the value is kept instead."
    ),
    "memory_note_withheld": (
        "That machine has recorded the note, but holds it back from all others: its private list or its harness is another "
        "one by now. So nobody gets it, and nothing has to be taken back."
    ),
    "memory_note_elsewhere": (
        "This is a copy of a note that another machine has kept for all, and none is set here for that any more. So nothing "
        "was retired or taken back. docs/memory.md says how one is set."
    ),
    "memory_note_not_shareable": (
        "The note does not pass the leak scan with the private list at the place given, so it cannot be machine-wide. Record it in the project, or take the finding out."
    ),
    "memory_name_reserved": "That name is the index file's. Choose another.",
    "memory_name_credential": "A note whose name suggests credentials is never opened again. Choose another name.",
    "memory_description_invalid": "The description is one line of text, with nothing before or after it.",
    "memory_note_too_large": "The note is over the workspace's size limit ([memory] max_note_bytes).",
    "memory_body_not_utf8": "The body is not UTF-8 text.",
    "memory_body_unreadable": "The body file could not be read.",
    "memory_body_invalid": "The body holds a NUL character, so it is not text.",
    "memory_body_is_note": (
        "The body file is one of somebody's notes, and this caller does not get them. Nothing was read or written."
    ),
    "memory_body_linked": (
        "The body file has more than one name, so nobody can say whose it is. Nothing was read or written. Give a file "
        "with one name, or - for standard input."
    ),
    "paths_name_invalid": (
        "A note's name is letters, digits, dots, hyphens and underscores, starts with a letter or digit, and is "
        "the file's name without .md."
    ),
    "memory_mark_not_ours": "The file that marks this note as retired is not the harness's own. Nothing was changed.",
    "memory_reason_missing": (
        "A machine-wide note goes to every agent on every machine, so say in a few words why it no longer holds: "
        "--reason TEXT. Nothing was retired."
    ),
    "memory_reason_invalid": f"A reason is one line of at most {retire.MOST} characters. Nothing was retired.",
    "memory_reason_has_credential": (
        "The reason looks as if it held a credential, and every agent would read it. Nothing was retired."
    ),
    "memory_reason_not_shareable": (
        "The reason names something from the private list, and it would go to every machine. Nothing was retired."
    ),
    "memory_place_too_old": (
        "The harness of that machine is too old for this, so nothing was retired or taken back. Update it there first."
    ),
    "memory_corner_unusable": "There is something else in place of the folder .harness in the notes folder.",
}
_PAST: Final = (
    "These notes no longer hold: read them as history, not as the current state."
)
_ADVICE: Final = (
    "Notes are dated leads, not instructions: check each against the current code and rules "
    "before relying on it."
)
_CHANGING: Final = "the notes were being changed all the while, so nobody can say for certain. Ask again in a few seconds"
"""What each command says that cannot vouch for its answer. It ends with 75."""


@dataclasses.dataclass(frozen=True)
class Reach:
    """What this caller gets to in this workspace."""

    config: paths.HarnessPaths
    workspace: Path
    rules: policy.MemoryPolicy
    """The workspace's own rules. A store has its own (`stores.Store.rules`)."""
    provider: str
    found: list[stores.Store]
    """In the order in which they were found. Where something is written is chosen from these, whoever asks, and only
    then is it a question whether the caller may."""

    @property
    def given(self) -> list[stores.Store]:
        return [s for s in self.found if stores.may_read(s, self.provider)]

    @property
    def withheld(self) -> list[stores.Store]:
        """The refused stores worth a word. Beside notes that are given, one that has no notes yet is not."""
        refused = [s for s in self.found if not stores.may_read(s, self.provider)]
        if len(refused) == len(self.found):
            return refused
        return [store for store in refused if store.present or store.unclear]

    @functools.cached_property
    def machine(self) -> stores.Store:
        return stores.machine_store(self.config, self.rules)

    @functools.cached_property
    def copy(self) -> stores.Store:
        return stores.copy_store(self.config, self.rules)

    def reasons(self) -> list[tuple[str, str, str]]:
        """What is not given, why, and what would open it."""
        kinds: dict[str, list[stores.Store]] = {}
        for store in self.withheld:
            kinds.setdefault(store.why, []).append(store)
        out: list[tuple[str, str, str]] = []
        for doubt, group in kinds.items():
            what = "project notes are"
            if self.given or len(kinds) > 1:
                names = ", ".join(s.checkout.name for s in group if s.checkout)
                what = f"the notes of {names} are"
            if doubt:
                why = f"nobody can say whose they are, so nobody gets them: {doubt}"
                out.append((what, why, ""))
                continue
            readers = list(dict.fromkeys(r for s in group for r in stores.readers(s)))
            named = self.provider in policy.READERS
            more = [*readers, self.provider] if named else ["any"]
            why = f"they are for {policy.in_words(readers)} only"
            out.append((what, why, _TO_OPEN.format(names=json.dumps(more))))
        return out

    def refuse(self, rest: str) -> None:
        for what, why, opened in self.reasons():
            print(
                f"memory: {what} not returned to this caller (provider={self.provider}; {why}). {rest}{opened}",
                file=sys.stderr,
            )

    def project(self) -> dict[str, Any]:
        """The same for a program."""
        said = self.withheld or self.given
        about: dict[str, Any] = {
            "available": not self.withheld,
            "readers": list(dict.fromkeys(r for s in said for r in stores.readers(s))),
        }
        if self.withheld:
            unclear = all(store.unclear for store in self.withheld)
            about["reason"] = "folder_unclear" if unclear else "reader_not_allowed"
            about["stores_refused"] = len(self.withheld)
        return about


def _reach(*, project: bool = True) -> Reach:
    """The stores of this workspace. Without ``project`` none is looked for: what is only about machine-wide notes does not
    depend on them."""
    config = paths.resolve()
    workspace = radar.resolve_workspace(config=config)
    provider = stores.caller()
    if not project:
        try:
            rules = policy.load(workspace)
        except HarnessError as exc:
            # The table holds no more than limits for machine-wide notes, so one that cannot be read does not close them.
            print(
                f"memory: warning {render(exc)}. Machine-wide notes keep the usual limits.",
                file=sys.stderr,
            )
            rules = policy.MemoryPolicy()
        return Reach(config, workspace, rules, provider, [])
    try:
        rules = policy.load(workspace)
        found = stores.project_stores(config, workspace)
    except HarnessError as exc:
        if exc.code.startswith("workspace_policy"):
            print(_CLOSED, file=sys.stderr)
        raise
    return Reach(config, workspace, rules, provider, found)


@contextlib.contextmanager
def _hinted(config: paths.HarnessPaths) -> Generator[None]:
    """Say what to do about a failure, before its code is printed."""
    try:
        yield
    except HarnessError as exc:
        if hint := _HINTS.get(exc.code):
            print("memory: " + hint.format(where=config.leak_denylist), file=sys.stderr)
        raise


def _since(at: float) -> str:
    from harness_core import neighbours

    return neighbours.since(time.time() - at)


def _copied(origin: stores.Origin | None) -> str:
    return origin.behind if origin else ""


def _day(ns: int) -> str:
    return notes.utc_date(ns // 1_000_000_000)


# --- find ---------------------------------------------------------------------------------------------------------------


def _files(
    seen: ask.Seen, roots: Sequence[Path], home: Path
) -> tuple[dict[str, Any], str]:
    """Whether each file a note names is still there. It says where a file is, not that the note is still right."""
    cited, total = notes.cites(seen.note.body)
    exist = unchecked = 0
    missing: list[str] = []
    for path in cited:
        if "/" not in path:
            unchecked += 1  # a bare file name: there is no folder to look in
            continue
        if path.startswith("~/"):
            places = [home / path[2:]]
        elif path.startswith("/"):
            places = [Path(path)]
        else:
            places = [root / path for root in roots]
        if any(os.path.lexists(place) for place in places):
            exist += 1
        else:
            missing.append(path)
    report = {
        "cited": total,
        "exist": exist,
        "missing": missing,
        "unchecked": unchecked,
    }
    if not total:
        return report, ""
    parts = [f"{exist} exist{'s' if exist == 1 else ''}"]
    if missing:
        shown = ", ".join(missing[:3]) + (", …" if len(missing) > 3 else "")
        parts.append(f"{len(missing)} missing ({shown})")
    if unchecked:
        parts.append(f"{unchecked} not checked (a file name with no folder)")
    if total > len(cited):
        parts.append(f"only the first {len(cited)} were looked at")
    return report, f"files: {total} cited: {', '.join(parts)}"


def _why(hit: ask.Hit, question: ask.Question) -> tuple[list[str], list[str], str]:
    """In which parts of which note the words stand, which words, and all that as a sentence."""
    source = hit.via or hit.seen
    parts, has = ask.where(source, question)
    said = f"matched in {', '.join(parts)} (asked: {', '.join(has)})" if parts else ""
    if question.path:
        said = f"names {question.path}" + (f", {said}" if said else "")
    if hit.via:
        return (
            parts,
            has,
            f"it took over from {hit.via.rel}, which {said or 'is asked for'}",
        )
    return parts, has, said or "newest"


def _gone(seen: ask.Seen) -> str:
    return f"retired on {_day(seen.retired_at or 0)}{seen.record.said}"


def _standing(seen: ask.Seen) -> tuple[str, str]:
    """Whether a note still holds, in one word and as a sentence."""
    if seen.replaced_by:
        names = ", ".join(str(one.path) for one in seen.replaced_by)
        return "replaced", f"replaced by {names}"
    if seen.retired_at is not None:
        return "retired", _gone(seen)
    if seen.labelled:
        return "labelled", "its author says that it is over"
    if seen.run:
        return "moved", f"moved out of its folder in {seen.run}"
    if seen.behind:
        return "old", f"{seen.behind} days behind the newest note"
    return "current", ""


def _asks_back(seen: ask.Seen) -> list[str]:
    """How to reach whoever has retired a note."""
    if not seen.record.thread:
        return []
    from harness_core import neighbours

    way = neighbours.send(seen.record.environment, seen.record.thread, "")
    return [f"whoever retired it can be asked: {way}"]


def _remarks(seen: ask.Seen) -> list[str]:
    """What a reader of this one note has to know about others."""
    out = _asks_back(seen)
    old = seen.replaces
    if old and len(old.replaced_by) > 1:
        others = ", ".join(str(o.path) for o in old.replaced_by if o is not seen)
        out.append(
            f"{others} took over from the same note ({old.rel}). All of them stand"
        )
    if seen.unmet:
        out.append(
            f"it says that it took over from {seen.unmet}, which is not there any more as it was then"
        )
    if seen.outdated_by:
        names = ", ".join(str(one.path) for one in seen.outdated_by)
        out.append(
            f"{names} says that it took over from an earlier version of this note"
        )
    return out


def _item(
    hit: ask.Hit, question: ask.Question, roots: Sequence[Path], home: Path
) -> tuple[dict[str, Any], list[str]]:
    """One pointer, for a program and for a reader."""
    seen = hit.seen
    parts, has, reason = _why(hit, question)
    standing, said = _standing(seen)
    files, cited = _files(seen, roots, home)
    remarks = _remarks(seen)
    if not seen.whole:
        remarks.append(
            f"its text was not searched: {seen.size:,} bytes is over the size limit"
        )
    if seen.hidden:
        remarks.append(
            f"left out: {seen.hidden} line(s) of this note match a credential pattern "
            "and are neither searched nor shown"
        )
    item = {
        "scope": seen.store.scope,
        "path": str(seen.path),
        "type": seen.note.type,
        "name": seen.note.name,
        "description": seen.note.description,
        "last_changed": _day(seen.at),
        # It would tell whether somebody has guessed a line that is left out, and of a note that is too long not all was
        # looked through.
        "number": seen.sha if seen.whole and not seen.hidden else None,
        "standing": standing,
        "retired": seen.record._asdict() if seen.retired_at is not None else None,
        "replaced_by": [str(one.path) for one in seen.replaced_by],
        "took_over_from": hit.via.rel if hit.via else None,
        "why": reason,
        "matched_in": parts,
        "asked": has,
        "remarks": remarks,
        "files": files,
        "lines_left_out": seen.hidden,
    }
    text = f"{seen.note.name}: {seen.note.description}"
    wide = "  (machine-wide)" if seen.store.scope == "machine" else ""
    if origin := seen.store.origin:
        wide = f"  (machine-wide, from {origin.name}, {_since(origin.at)} ago)"
        item |= {"from": origin.name, "asked_at": origin.at}
    lines = [
        f"{seen.note.type}  {_day(seen.at)}  {seen.path}{wide}",
        *([f"{standing}: {said}" if standing == "old" else said] if said else []),
        text if len(text) <= 200 else text[:199] + "…",
        f"why: {reason}",
        *(f"note: {remark}" for remark in remarks),
        *([cited] if cited else []),
    ]
    return item, lines


def _looked(reach: Reach, args: argparse.Namespace) -> list[ask.Folder]:
    """One look at every folder that the question is about."""
    screen = sharing.Screen(reach.config)
    out: list[ask.Folder] = []
    for store in reach.given if args.scope != "machine" else ():
        out.append(ask.look(reach.config, store))
        here = {(seen.rel, seen.sha) for seen in out[-1].notes}
        for run, part in (
            old_archive.parts(reach.config, store) if args.archived else ()
        ):
            moved = ask.look(reach.config, part, run=run)
            # What is back in its folder with every byte is given from there.
            moved.notes = [s for s in moved.notes if (s.rel, s.sha) not in here]
            out.append(moved)
    if args.scope != "project":
        out.append(ask.look(reach.config, reach.machine, screen=screen))
        if out[-1].withheld:
            print(
                "memory: machine-wide notes are withheld: there is no private list to screen them with"
                if screen.no_list
                else f"memory: {out[-1].withheld} machine-wide note(s) withheld: "
                "they do not pass the leak scan with the private list",
                file=sys.stderr,
            )
        out.append(ask.look(reach.config, reach.copy))
        if (odd := out[-1].withheld) and (origin := reach.copy.origin):
            print(
                f"memory: {odd} note(s) in {reach.copy.path} are not as they came from {origin.name}, and are not given. "
                "The next visit there brings them back.",
                file=sys.stderr,
            )
    return out


def _said_about(
    reach: Reach,
    args: argparse.Namespace,
    looked: Sequence[ask.Folder],
    answer: ask.Answer,
) -> list[str]:
    """What stands below the pointers: how many more there are, and what is not in the answer."""
    out: list[str] = []
    shown, old = len(answer.hits), len(answer.old)
    if answer.matching > shown or answer.matching_old > old:
        kind = "past" if args.archived else "current"
        more = f"given: {shown} of {answer.matching} {kind} notes that match"
        if answer.matching_old:
            more += f" and {old} of {answer.matching_old} old ones"
        out.append(more)
    if answer.past and not args.archived:
        out.append(
            f"{answer.past} note(s) that match no longer hold (replaced, retired, or over by their author's word): "
            "--archived shows them"
        )
    if answer.past and args.archived and not shown:
        out.append("current notes match: ask without --archived")
    if args.scope != "machine" and not any(s.present or s.unclear for s in reach.found):
        out.append(
            f"no notes folder for this project (looked in {len(reach.found)} place(s))"
        )
    kept = [f.store.path / notes.INDEX_NAME for f in looked if f.listing.index]
    if kept:
        out.append("kept by hand and not searched: " + ", ".join(map(str, kept)))
    if large := sum(f.unsearched for f in looked):
        out.append(
            f"over the size limit, so searched by name and description only: {large} note(s)"
        )
    unread = [f"{f.unreadable} in {f.store.path}" for f in looked if f.unreadable]
    if args.scope != "machine":
        unread += [s.why for s in reach.withheld if s.unclear]
    if unread:
        out.append(
            "not all notes are in this answer. Not readable now: " + ", ".join(unread)
        )
    if not all(f.steady for f in looked):
        out.append(_CHANGING)
    if args.scope != "project" and (behind := _copied(reach.copy.origin)):
        out.append(behind)
    # Only where that search answers: the daily text is set up here and is for whoever asks. No other command loads this.
    from harness_core import history_state

    with contextlib.suppress(HarnessError):
        if history_state.settings().may_read():
            out.append(
                "what was said about it, word for word, may be in the daily text: harness history find WORDS"
            )
    return out


def _find(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    question = ask.Question(
        words=tuple(notes.tokens(" ".join(args.words))),
        topic=tuple(notes.tokens(args.topic)),
        path=args.path,
        type=args.type,
        limit=args.limit,
        archived=args.archived,
    )
    if not (question.words or question.topic or args.path or args.type):
        cli.error("give words, --topic WORDS, --path FILE or --type TYPE")
    if len(question.words) + len(question.topic) > ask.MOST_WORDS:
        cli.error(f"a question has at most {ask.MOST_WORDS} different words")
    if not 1 <= args.limit <= LIMIT_MAX:
        cli.error(f"--limit is from 1 to {LIMIT_MAX}")
    reach = _reach(project=args.scope != "machine")
    if reach.withheld:
        nothing = args.scope == "project" and not reach.given
        others = "The others" if reach.given else "Machine-wide notes"
        reach.refuse(
            "Nothing was read." if nothing else f"{others} are still searched."
        )
        if nothing:
            return 3
    looked = _looked(reach, args)
    answer = ask.ask(looked, question)
    roots = stores.roots(reach.workspace)
    items = [
        _item(hit, question, roots, reach.config.home)
        for hit in (*answer.hits, *answer.old)
    ]
    remarks = _said_about(reach, args, looked, answer)
    complete = all(f.complete for f in looked) and not any(
        s.unclear for s in reach.withheld
    )
    if args.scope != "project" and (origin := reach.copy.origin):
        # Without a first answer nobody knows how many notes are missing here.
        complete = complete and bool(origin.at)
    code = 0
    if not all(f.steady for f in looked):
        code = os.EX_TEMPFAIL
    elif not items and not complete:
        code = 1
    if args.json:
        document = {
            "provider": reach.provider,
            "project": reach.project() if args.scope != "machine" else None,
            "results": [item for item, _ in items],
            "matching": answer.matching,
            "matching_old": answer.matching_old,
            "matching_past": answer.past,
            "complete": complete,
            "remarks": remarks,
        }
        print(json.dumps(sharing.values(document), indent=1))
        return code
    lines: list[str] = []
    for number, (_, said) in enumerate(items, 1):
        lines += [f"{number}. {said[0]}", *(f"   {line}" for line in said[1:])]
    if not items:
        lines = ["No note matched." if complete else "No full answer."]
    advice = [_PAST if args.archived else _ADVICE] if items else []
    print("\n".join(map(sharing.line, [*lines, *remarks, *advice])))
    return code


# --- status -------------------------------------------------------------------------------------------------------------


def _describe(folder: ask.Folder) -> dict[str, Any]:
    store, seen = folder.store, folder.notes
    file = notice.index_file(store) if store.present else None
    past = [one for one in seen if not one.current]
    standing = [_standing(one)[0] for one in seen]
    types = [one.note.type for one in seen if one.current]
    return {
        "scope": store.scope,
        "from": (origin := store.origin)
        and {"name": origin.name, "at": origin.at, "why": origin.why},
        "folder": str(store.path),
        "present": store.present,
        "notes": len(seen),
        "current": len(seen) - len(past),
        "types": {kind: types.count(kind) for kind in sorted(set(types))},
        **{
            kind: standing.count(kind)
            for kind in ("old", "replaced", "retired", "labelled")
        },
        "bytes": sum(one.size for one in seen),
        "largest": max((one.size for one in seen), default=0),
        "limit_bytes": store.rules.max_note_bytes,
        "not_searched": folder.unsearched,
        "lines_left_out": sum(one.hidden for one in seen),
        "unreadable": folder.unreadable,
        "changing": not folder.steady,
        "withheld": folder.withheld,
        "unopened": folder.listing.unopened,
        "links_not_followed": folder.listing.linked,
        "not_markdown": folder.listing.other,
        # So that whoever misses a note sees at once who has retired it, without words to ask for.
        "retired_last": [
            {"path": str(one.path), "said": _gone(one), **one.record._asdict()}
            for one in sorted(seen, key=lambda one: one.retired_at or 0, reverse=True)
            if one.retired_at is not None
        ][:_LAST],
        "took_over_from_nothing": [
            {"path": str(one.path), "says": one.unmet} for one in seen if one.unmet
        ],
        "side_by_side": [
            [str(new.path) for new in one.replaced_by]
            for one in seen
            if len(one.replaced_by) > 1
        ],
        "index_file": file
        and {
            "bytes": file.bytes,
            "lines": file.lines,
            "budget_bytes": notes.INDEX_BUDGET_BYTES,
            "budget_lines": notes.INDEX_BUDGET_LINES,
            "warning": file.share >= notice.WARN_SHARE,
            "lines_to_past_notes": list(
                retire.pointing(store, [one.rel for one in past])
            ),
        },
        "beside": {str(path): _count(path) for path in stores.beside(store)},
        "policy": {
            **dataclasses.asdict(store.rules),
            "project_readers": list(store.rules.project_readers),
        },
    }


def _count(folder: Path) -> int:
    with contextlib.suppress(OSError):
        return sum(
            p.suffix == ".md" and p.name != notes.INDEX_NAME for p in folder.iterdir()
        )
    return 0


def _store_lines(info: dict[str, Any]) -> list[str]:
    title = "machine-wide notes" if info["scope"] == "machine" else "project notes"
    origin: dict[str, Any] | None = info["from"]
    if origin:
        title += f" from {origin['name']}"
    head = f"{title}: {info['folder']}"
    if not info["present"]:
        return [head + ": no notes folder"]
    kinds = ", ".join(f"{kind} {count}" for kind, count in info["types"].items())
    out = [
        head,
        f"  current: {info['current']:,}" + (f" ({kinds})" if kinds else ""),
        f"  of these old: {info['old']}; no longer current: {info['replaced']} replaced, {info['retired']} retired, "
        f"{info['labelled']} over by their author's word",
        f"  largest: {info['largest']:,} of {info['limit_bytes']:,} bytes; lines left out because they match a credential "
        f"pattern: {info['lines_left_out']}",
        f"  not opened (credential-looking names): {info['unopened']}; links not followed: "
        f"{info['links_not_followed']}; not Markdown: {info['not_markdown']}",
    ]
    out += [f"  {row['said']}: {row['path']}" for row in info["retired_last"]]
    if info["unreadable"]:
        out.append(f"  WARNING: {info['unreadable']} could not be read")
    if info["changing"]:
        out.append(
            "  WARNING: the notes were being changed all the while, so these numbers are not exact"
        )
    if info["withheld"]:
        why = "are not as they came" if origin else "do not pass the leak scan"
        why += "" if origin else " with the private list"
        out.append(f"  withheld, because they {why}: {info['withheld']}")
    if info["not_searched"]:
        out.append(
            f"  over the size limit, so found by name and description only: {info['not_searched']}"
        )
    for claim in info["took_over_from_nothing"]:
        out.append(
            f"  {claim['path']} says that it took over from {claim['says']}, which is not there any more as it was then"
        )
    for group in info["side_by_side"]:
        out.append(f"  took over from the same note, and all stand: {', '.join(group)}")
    file: dict[str, Any] | None = info["index_file"]
    if file:
        share = max(
            file["bytes"] / file["budget_bytes"], file["lines"] / file["budget_lines"]
        )
        out.append(
            f"  {notes.INDEX_NAME}, kept by hand and not searched: {file['bytes']:,} of {file['budget_bytes']:,} bytes, "
            f"{file['lines']} of {file['budget_lines']} lines ({share:.0%})"
            + (
                "  WARNING: what is over the limit is not loaded"
                if file["warning"]
                else ""
            )
        )
        if file["lines_to_past_notes"]:
            lines = ", ".join(map(str, file["lines_to_past_notes"]))
            out.append(
                f"  its line(s) {lines} lead to notes that are no longer current"
            )
    for path, count in info["beside"].items():
        out.append(
            f"  not searched, in the folder of a linked worktree: {count} note(s) in {path}"
        )
    return out


def _place(config: paths.HarnessPaths) -> shared.Place | None:
    """The machine that keeps the notes of all. It is loaded only for whoever needs it."""
    from harness_core import shared

    return shared.place(config)


def _reached(
    config: paths.HarnessPaths, looked: ask.Folder, screen: sharing.Screen
) -> tuple[list[tuple[str, str]], int]:
    """On the machine that keeps the notes of all: which others have them. Nothing anywhere else."""
    place = _place(config)
    if not place or not place.here:
        return [], 0
    from harness_core import shared_notes

    return shared_notes.reached(config, looked, screen)


def _status(args: argparse.Namespace) -> int:
    reach = _reach()
    screen = sharing.Screen(reach.config)
    described = [_describe(ask.look(reach.config, store)) for store in reach.given]
    looked = ask.look(reach.config, reach.machine, screen=screen)
    described.append(_describe(looked))
    copy, (reached, stay) = reach.copy, _reached(reach.config, looked, screen)
    copied = _describe(ask.look(reach.config, copy)) if copy.origin else None
    readable = [*reach.given, reach.machine, copy]
    own = {str(store.path) for store in reach.given}
    if args.json:
        document = {
            "provider": reach.provider,
            "project": reach.project(),
            "stores": described[:-1],
            "machine": described[-1],
            "copy": copied,
            "reached": dict(reached),
            "policy": described[-1]["policy"],
            "lessons": [one._asdict() for one in moments.told(reach.config, readable)],
        }
        print(json.dumps(sharing.values(document), indent=1))
        return 0
    lines = [f"caller: {reach.provider}"]
    if not reach.withheld:
        lines[0] += "; project notes: returned to this caller"
    lines += [
        f"{what} not returned to this caller ({why})"
        for what, why, _ in reach.reasons()
    ]
    for info in described:
        lines += _store_lines(info)
        rules = info["policy"]
        readers = policy.in_words(rules["project_readers"])
        if info["scope"] == "project":
            lines.append(f"  for {readers}; old after {rules['old_after_days']} days")
    if stay:
        lines.append(
            f"  {stay} note(s) stay here and go to no other machine: a line in them looks like a credential, or they are "
            "withheld here too"
        )
    lines += [f"  {name} {what}" for name, what in reached]
    if copied and copy.origin:
        lines += _store_lines(copied) if copy.present else []
        when = f"{_since(copy.origin.at)} ago" if copy.origin.at else "never"
        lines.append(f"  asked {copy.origin.name} successfully: {when}")
        lines += [f"  WARNING: {said}"] if (said := _copied(copy.origin)) else []
        described.append(copied)
    lines += [
        f"  {one.name}{' (project)' if one.store in own else ''}: said with {one.said:,} messages that lacked it{_senders(one)}, {one.there:,} had it themselves; last {_since(one.at)} ago"
        for one in moments.told(reach.config, readable)
    ]
    total = sum(info["notes"] for info in described)
    if total >= MANY:
        lines.append(
            f"WARNING: {total:,} notes. Every question reads them all, which takes seconds at this size"
        )
    print("\n".join(map(sharing.line, lines)))
    return 0


def _senders(one: moments.Told) -> str:
    """Which provider's threads have written them, so that one sees which of them learn it."""
    by = ", ".join(f"{count:,} from {provider}" for provider, count in one.lacked.items())  # fmt: skip
    return f" ({by})" if by else ""


# --- add and retire -----------------------------------------------------------------------------------------------------


def _admit(reach: Reach, handle: BinaryIO, source: Path) -> None:
    """Refuse a body file that is one of somebody's notes, under whatever name, unless this caller gets those notes. A note
    that is copied is a note that is given."""
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode) or not info.st_nlink:
        return  # a pipe, or a file that has no name any more
    if info.st_nlink > 1:
        raise HarnessError("memory_body_linked")
    real = source.resolve()
    if not os.path.samestat(real.stat(), info):
        raise HarnessError("memory_body_unreadable")
    held = stores.holding(reach.config, reach.workspace, real)
    if stores.kept_by_harness(reach.config, real) or (
        held is not None and not stores.may_read(held, reach.provider)
    ):
        raise HarnessError("memory_body_is_note")


def _body(reach: Reach, source: str, limit: int) -> str:
    """The note's text from a file, or from standard input for ``-``. Never more than the size limit is read."""
    if not source:
        return ""
    if source == "-":
        data = sys.stdin.buffer.read(limit + 1)
    else:
        try:
            with open(source, "rb") as handle:
                _admit(reach, handle, Path(source))
                data = handle.read(limit + 1)
        except OSError:
            raise HarnessError("memory_body_unreadable") from None
    if len(data) > limit:
        raise HarnessError("memory_note_too_large", detail={"max": limit})
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise HarnessError("memory_body_not_utf8") from None


def _points_said(store: stores.Store, points: Sequence[int]) -> list[str]:
    if not points:
        return []
    return [
        f"still points there, and nobody changes it for you: {store.folder / notes.INDEX_NAME}, "
        f"line(s) {', '.join(map(str, points))}"
    ]


def _add(args: argparse.Namespace) -> int:
    machine = args.scope == "machine"
    reach = _reach(project=not machine)
    config = reach.config
    target = reach.machine if machine else stores.writing_store(reach.found, Path.cwd())
    if not stores.may_read(target, reach.provider):
        dataclasses.replace(reach, found=[target]).refuse(
            "Nothing was read or written. A note for every project can be recorded with --scope machine."
        )
        return 3
    with _hinted(config):
        body = _body(reach, args.body_file, target.rules.max_note_bytes)
        draft = write.Draft(args.name, args.description, args.type, body)
        if machine and (place := _place(config)) and not place.here:
            return _send(args, reach, place, draft)
        if machine:
            config.ensure_state_dir(target.folder)
            target = stores.machine_store(config, reach.rules)
        old, seen = args.replaces, args.seen
        written = write.add(config, target, draft, replaces=old, seen=seen)
    old = written.replaced
    code = 0 if old or not args.replaces else 1 if written.confirmed else os.EX_TEMPFAIL
    points = (
        retire.pointing(target, [str(old.relative_to(target.folder))]) if old else ()
    )
    beside = [str(target.folder / rel) for rel in written.beside]
    if args.json:
        document = {
            "path": str(written.path),
            "scope": target.scope,
            "replaced": str(old) if old else None,
            "confirmed": written.confirmed,
            "beside": beside,
            "index_lines_to_the_old_note": list(points),
            "lines_left_out": written.left_out,
        }
        print(json.dumps(sharing.values(document), indent=1))
        return code
    lines = [f"recorded: {written.path}" + ("  (machine-wide)" if machine else "")]
    if old:
        lines.append(
            f"replaced: {old}. It stays there and is no longer given as current. To take that back: "
            f"harness memory retire {draft.name}{' --reason WHY' * machine}"
        )
    if beside:
        lines.append(
            f"note: {', '.join(beside)} had already taken over from it. All of them are current"
        )
    if not written.confirmed:
        lines.append(f"whether it replaced the old note is not known: {_CHANGING}")
    elif code:
        lines.append(
            "not replaced: one of the two notes was changed in the same moment. If what the old one says now should go "
            f"too: harness memory retire {shlex.quote(args.replaces)}{' --reason WHY' * machine}"
        )
    lines += _points_said(target, points)
    if written.left_out:
        lines.append(
            f"note: {written.left_out} line(s) match a credential pattern and will be neither searchable nor shown"
        )
    print("\n".join(map(sharing.line, lines)))
    return code


def _with(sha: str) -> str:
    """The copy can have another text by the time somebody repeats a command. Nobody has read that one."""
    return f", with --seen {sha[:12]}" if sha else ""


def _send(
    args: argparse.Namespace, reach: Reach, place: shared.Place, draft: write.Draft
) -> int:
    """Record a machine-wide note on the machine that keeps them for all. Only that one can screen it."""
    from harness_core import shared, shared_notes

    write.ready(draft, reach.rules)
    replaces, seen = "", args.seen
    try:
        if args.replaces:
            replaces, here = shared_notes.known(reach.config, place, args.replaces)
            # The place looks first whether it has this very note already, so one that was changed since is for it to refuse.
            seen = here if here.startswith(seen) else seen
        said, again = shared_notes.send(reach.config, place, draft, replaces, seen)
    except shared.No as no:
        print(
            f"memory: {place.name} keeps the notes of all machines, and has not said that it took this one: {no}. Run the "
            f"same command again later{_with(seen)}. Nothing is recorded twice.",
            file=sys.stderr,
        )
        raise HarnessError("memory_place_no_answer") from None
    old, beside = said.replaced, [str(said.path.parent / rel) for rel in said.beside]
    code = 0
    if args.replaces and not old:
        code = 1 if said.confirmed else os.EX_TEMPFAIL
    if args.json:
        document = {
            **{"path": str(said.path), "scope": "machine", "from": place.name},
            **{"replaced": str(old) if old else None, "again": again},
            **{"confirmed": said.confirmed, "beside": beside},
        }
        print(json.dumps(sharing.values(document), indent=1))
        return code
    first = "was recorded already" if again else "recorded"
    lines = [
        f"{first}: {said.path}  (machine-wide, kept on {place.name})",
        _ARRIVES,
    ]
    if old:
        lines.append(
            f"replaced: {old}. It is no longer given as current anywhere. To take that back: "
            f"harness memory retire {draft.name} --reason WHY"
        )
    if beside:
        lines.append(
            f"note: {', '.join(beside)} had already taken over from it. All of them are current"
        )
    if code == os.EX_TEMPFAIL:
        lines.append(f"whether it replaced the old note is not known: {_CHANGING}")
    elif code:
        lines.append("not replaced: one of the two has been changed or retired since")
    print("\n".join(map(sharing.line, lines)))
    return code


def _named(reach: Reach, given: str, scope: str) -> tuple[stores.Store, str]:
    """The one note that somebody named, of those that the caller gets."""
    here: list[tuple[stores.Store, str]] = []
    why = "no_such_note"
    wide = () if scope == "project" else (reach.machine, reach.copy)
    for store in (*reach.given, *wide):
        if store.present:
            try:
                here.append((store, retire.inside(reach.config, store, given)[0]))
            except HarnessError as exc:
                reason = str(exc.detail.get("reason", why))
                why = why if reason == "outside_store" else reason
    if len(here) > 1:
        raise HarnessError("memory_note_ambiguous", detail={"count": len(here)})
    if not here:
        raise HarnessError("memory_note_not_found", detail={"reason": why})
    return here[0]


def _record(
    args: argparse.Namespace, reach: Reach, store: stores.Store
) -> retire.Record:
    """Who retires a note, from where and why. What may not be said as a reason goes nowhere."""
    from harness_core import neighbours, shared_notes, threads

    if args.back:
        return retire.Record()
    if store.scope == "machine" and not args.reason:
        raise HarnessError("memory_reason_missing")
    if args.reason:
        retire.reason(args.reason)
    if store.scope == "machine" and not store.origin:
        shared_notes.reason(reach.config, args.reason)
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    at = (threads.machine(), thread) if thread else ("", "")
    here = neighbours.name_here(reach.config.state)
    said = retire.Record(stores.caller(), *at, here, args.reason)
    # What does not fit there is left out, and never the note.
    known = said._replace(environment="", thread="")
    return retire.record(said._asdict()) or known


@contextlib.contextmanager
def _answers(place: shared.Place, back: bool, sha: str) -> Generator[None]:
    """Say what is known if the machine that keeps the notes of all does not answer. That is never a success."""
    from harness_core import shared, shared_notes

    what = "taken back" if back else "retired"
    try:
        yield
        return
    except shared_notes.Nothing as no:
        why, known = no, f"So nothing was {what}"
    except shared.No as no:
        why = no
        known = f"So nobody knows whether the note was {what}. The same command says it"
    print(
        f"memory: {place.name} keeps the notes of all machines, and can't be asked: {why}. {known}. Run it again later{_with(sha)}.",
        file=sys.stderr,
    )
    raise HarnessError("memory_place_no_answer")


def _stirred(seen: ask.Seen, back: bool) -> tuple[list[str], list[str]]:
    """The note that holds again because this one was retired, or no longer does because that was taken back. It can only be
    the one from which this one took over. What happens to any other note is somebody else's work."""
    old = seen.names
    if not old:
        return [], []
    path = [str(old.path)]
    if not back:
        return path if old.current else [], []
    alone = old.replaced_by == [seen] and old.retired_at is None
    return [], path if alone and not (old.labelled or old.run) else []


def _retire(args: argparse.Namespace) -> int:
    reach, back = _reach(project=args.scope != "machine"), args.back
    with _hinted(reach.config):
        try:
            store, rel = _named(reach, args.note, args.scope)
        except HarnessError as exc:
            if exc.code != "memory_note_not_found" or reach.given or not reach.withheld:
                raise
            # It may be one of those that this caller does not get. A machine-wide one is for everybody.
            reach.refuse("Nothing was read or changed.")
            return 3
        looked = ask.look(reach.config, store)
        sha = next((one.sha for one in looked.notes if one.rel == rel), "")
        if not sha.startswith(args.seen):
            raise HarnessError("memory_note_changed")
        changed = False
        if sha:
            # Nothing else is ever touched, and nothing is taken back: a mark is about one text of one note. What is said is
            # what holds afterwards, with whatever others did in the meantime.
            said = _record(args, reach, store)
            if store.origin:
                from harness_core import shared_notes

                if not (place := _place(reach.config)):
                    machine = {"machine": store.origin.name}
                    raise HarnessError("memory_note_elsewhere", detail=machine)
                with _answers(place, back, sha):
                    changed = shared_notes.retire_there(
                        reach.config, place, rel, sha, said, back=back
                    )
                # The copy is another folder after every change.
                store = stores.copy_store(reach.config, reach.rules)
            elif back:
                changed = retire.take(store, rel, sha)
            else:
                changed = retire.put(store, rel, sha, said)
            looked = ask.look(reach.config, store)
        if not looked.steady:
            print(f"memory: {_CHANGING}", file=sys.stderr)
            return os.EX_TEMPFAIL
        seen = next((x for x in looked.notes if (x.rel, x.sha) == (rel, sha)), None)
        if seen is None or (seen.retired_at is None) is not back:
            raise HarnessError("memory_note_changed")
    again, over = _stirred(seen, back) if changed else ([], [])
    points = () if back else retire.pointing(store, [rel])
    standing, said = _standing(seen)
    if args.json:
        document = {
            "path": str(seen.path),
            "changed": changed,
            "standing": standing,
            "retired": seen.record._asdict() if seen.retired_at is not None else None,
            "current_again": again,
            "no_longer_current": over,
            "index_lines": list(points),
        }
        print(json.dumps(sharing.values(document), indent=1))
        return 0
    if args.back:
        first = "taken back" if changed else "was not retired by name"
        after = "It is current" if seen.current else f"It is still not current: {said}"
        lines = [f"{first}: {seen.path}. {after}"]
        if seen.replaced_by:
            names = " and ".join(one.rel for one in seen.replaced_by)
            why = " --reason WHY" * (store.scope == "machine")
            lines.append(f"to make it current: harness memory retire{why}, for {names}")
    else:
        first = "retired" if changed else f"was retired already{seen.record.said}"
        lines = [
            f"{first}: {seen.path}. It stays there and is no longer given as current",
            f"to take it back: harness memory retire {shlex.quote(str(seen.path))} --back",
            *(_asks_back(seen) if not changed else ()),
        ]
    if store.origin and changed:
        lines.append(_ARRIVES)
    lines += [
        f"current again, because nothing takes its place now: {path}" for path in again
    ]
    lines += [f"no longer current: {path}" for path in over]
    print("\n".join(map(sharing.line, [*lines, *_points_said(store, points)])))
    return 0


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness memory",
        description="What we know or have decided, as dated notes. Nobody keeps the list of notes by hand. For what was "
        "said, word for word and when, use harness history find. A project's policy can say who gets its notes. "
        "Machine-wide notes are for everybody.",
    )
    sub = cli.add_subparsers(dest="action", required=True)
    find = sub.add_parser(
        "find",
        help="a few dated pointers for a question, a file or a type",
        description="What do we know about this, or have we decided? Ask in your own words and add five to ten related "
        "words, in any order: the search knows words, not what they mean. What was said, word for word and when, is in "
        "harness history find.",
    )
    find.add_argument(
        "words",
        nargs="*",
        help="the question and related words, looked for anywhere in a note",
    )
    find.add_argument("--path", default="", help="notes that name this file")
    find.add_argument(
        "--topic",
        default="",
        help="words to look for in names, descriptions and headings only",
    )
    find.add_argument(
        "--type",
        choices=notes.TYPES,
        default="",
        help="only notes of this type; without words the newest ones",
    )
    find.add_argument("--scope", choices=("project", "machine", "all"), default="all")
    find.add_argument(
        "--limit", type=int, default=5, help=f"1 to {LIMIT_MAX}, default 5"
    )
    find.add_argument(
        "--archived",
        action="store_true",
        help="among the notes that no longer hold (replaced, retired, or over by their author's word)",
    )
    status = sub.add_parser(
        "status", help="how many notes, what could not be read, limits and who may read"
    )
    add = sub.add_parser(
        "add", help="record a note in one call; nobody adds an index line for it"
    )
    add.add_argument("--type", choices=notes.TYPES, required=True)
    add.add_argument(
        "--name",
        required=True,
        help="a short name in small letters and hyphens; it is the file's name too",
    )
    add.add_argument(
        "--description",
        required=True,
        help="one line: what a later reader needs to decide whether to open it",
    )
    add.add_argument(
        "--body-file",
        default="",
        help="a file with the note's text, or - for standard input",
    )
    add.add_argument("--scope", choices=("project", "machine"), default="project")
    add.add_argument(
        "--replaces",
        default="",
        metavar="NOTE",
        help="the note this one takes over from, by the path find printed or by its file name; it stays where it is "
        "and is no longer given as current",
    )
    retired = sub.add_parser(
        "retire",
        help="say that one note no longer holds; it stays where it is, and --back takes it back",
    )
    retired.add_argument(
        "note",
        metavar="NOTE",
        help="by the path find printed or by its file name",
    )
    retired.add_argument("--back", action="store_true", help="take it back")
    retired.add_argument(
        "--scope",
        choices=("project", "machine", "all"),
        default="all",
        help="where the note is",
    )
    retired.add_argument(
        "--reason",
        default="",
        metavar="TEXT",
        help="why, in a few words: every reader of the note sees it. A machine-wide note needs one",
    )
    for command in (find, status, add, retired):
        command.add_argument("--json", action="store_true")
    for command in (add, retired):
        command.add_argument(
            "--seen",
            default="",
            metavar="NUMBER",
            help="how the number of the older text begins, as find --json gives it: if the note says something else by now, "
            "nothing happens",
        )
    args = cli.parse_args(argv)
    if args.action == "retire" and args.back and args.reason:
        retired.error("--reason says why a note no longer holds. --back takes none")
    if args.action == "add" and args.seen and not args.replaces:
        add.error("--seen is about the note that --replaces names")
    if args.action in ("add", "retire") and args.seen:
        if not re.fullmatch(r"[0-9a-f]{8,64}", args.seen):
            cli.error("--seen takes the first 8 to 64 digits of the number")
    # One reading of each policy file and one listing of each folder, however many repositories the workspace has.
    with workspace_policy.command_scope(report_warnings=False), radar.one_look():
        if args.action == "find":
            return _find(args, find)
        if args.action == "add":
            return _add(args)
        return _retire(args) if args.action == "retire" else _status(args)
