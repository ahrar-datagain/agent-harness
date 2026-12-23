"""Ask the harness for notes, record one, and say which are no longer current: ``harness memory find``, ``status``,
``add`` and ``retire``.

An answer is a few pointers, never the notes themselves: where each note is, when it last changed, its type, why
it matched and whether the files it cites are still there. Every caller gets project notes unless
the workspace narrows it (``[memory] project_readers``). A caller outside that list is told so in one line and still gets
machine-wide notes. For every reader alike, a line that matches a credential pattern (`notes.read`) is never indexed and
never printed; where a description would have come from such a line, a marker naming the note and the line number stands
in its place. What could not be looked at makes an answer incomplete, and it says so.

``add`` records a note in one call, as a new file. ``--replaces`` says that it takes over from another note, which stays
where it is and leaves ordinary answers. A note is machine-wide only if it passes the leak scan with the private list.

``retire`` says that notes are no longer current: old status notes and labelled notes, or the one that is named. It is a
dry run unless ``--apply``; ``--undo RUN`` takes a run back, ``--list`` names the runs, and ``find --archived`` searches
what is retired. No note is ever moved, changed or deleted.

``map`` prints a short generated start map: how to ask, how many notes there are, and as many entries as fit in
the workspace's byte budget. Where the workspace opted in (``generated_map = true``) ``map --write`` puts it in the place
of ``MEMORY.md``, and ``add`` and ``retire`` keep it up to date while nobody edits it. The file it takes the place of is
kept, and ``map --restore`` puts back the one that was kept by hand.
"""

import argparse
import contextlib
import dataclasses
import functools
import json
import os
import sys
from collections.abc import Callable, Sequence
from itertools import zip_longest
from pathlib import Path
from typing import Any, Final

from harness_core import paths, radar, workspace_policy
from harness_core.errors import HarnessError, render
from harness_core.memory import (
    folders,
    index,
    notes,
    old_archive,
    policy,
    record,
    retire,
    sharing,
    startmap,
    stores,
    write,
)

LIMIT_MAX: Final = 50
WARN_SHARE: Final = 0.8
"""`status` warns when an index file or the largest note reaches this share of its limit."""
_FOR_KEEPERS: Final = "another project's notes are for a Claude session or a person, and only as far as its own rules allow it"
_TO_OPEN: Final = (
    " Only the owner or the lead opens them, never the agent that asks, with these two lines in the project's "
    ".harness.toml: [memory] and project_readers = {names}"
)
_WHY_UNCLEAR: Final = "nobody can say whose they are, so nobody gets them: {reason}"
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
    "memory_note_ambiguous": "More than one folder has a note of that name. Name it by the path `harness memory find` printed.",
    "memory_store_missing": (
        "Claude Code has no notes folder for this project yet (it makes one when it first saves a note here), and "
        "the harness does not invent one. Record the note machine-wide with --scope machine."
    ),
    "memory_store_unclear": "Nobody gets these notes, and nothing is written there.",
    "memory_note_has_credential": (
        "The note holds a token-shaped value on the line given. Take the value out and say where it is kept instead."
    ),
    "memory_private_list_required": (
        "A machine-wide note must pass the leak scan with the private list, and there is no list to scan with "
        "({where})."
    ),
    "memory_note_not_shareable": (
        "The note does not pass the leak scan with the private list at the line given (line 0 is its name), so it "
        "cannot be machine-wide. Record it in the project, or take the finding out."
    ),
    "memory_name_reserved": "That name is the index file's. Choose another.",
    "memory_name_credential": "A note whose name suggests credentials is never opened again. Choose another name.",
    "memory_description_invalid": "The description is one line of text, with nothing before or after it.",
    "memory_note_too_large": "The note is over the workspace's size limit ([memory] max_note_bytes).",
    "memory_body_not_utf8": "The body is not UTF-8 text.",
    "memory_body_unreadable": "The body file could not be read.",
    "memory_body_invalid": "The body holds a NUL character, so it is not text.",
    "memory_type_invalid": f"Give the note's type with --type: {', '.join(notes.TYPES)}.",
    "paths_name_invalid": (
        "A note's name is letters, digits, dots, hyphens and underscores, starts with a letter or digit, and is "
        "the file's name without .md."
    ),
    "memory_replace_unsupported": (
        "This filesystem cannot make two files change places in one step, so nothing is put in the place of MEMORY.md here."
    ),
    "memory_map_not_opted_in": (
        "This workspace has not asked for a generated start map, so its MEMORY.md is left as it is. To opt in, "
        "set generated_map = true under [memory] in .harness.toml. `harness memory map` alone prints the map."
    ),
    "memory_map_no_history": "No index kept by hand was ever replaced by a generated map here, so there is none to restore.",
    "memory_map_not_generated": (
        "The MEMORY.md there now is kept by hand, so it is newer than the one a map replaced. Nothing was changed."
    ),
    "memory_cache_busy": (
        "Another process is reading the notes at this moment, and this command has to see all of them. Nothing was "
        "changed. Run it again in a few seconds."
    ),
    "memory_map_changed": "MEMORY.md was saved by someone else in that moment. Theirs stands; run this again.",
    "memory_map_unwritable": "MEMORY.md could not be read as an ordinary file of a sensible size, or not be written.",
    "memory_map_over_budget": "Even the lines that say how to ask do not fit [memory] map_bytes. Nothing was written.",
    "memory_run_not_found": (
        "No such run in the notes this caller gets. `harness memory retire --list` names them, with --all-projects those of "
        "every project."
    ),
    "memory_record_lost": (
        "Notes were retired here, and both files that say which are gone or damaged. All notes count as current, and "
        "nothing is retired until a person starts anew: harness memory retire --start-anew."
    ),
    "memory_record_newer": (
        "A newer build of the harness wrote which notes are retired. This one does not know all of it, so it answers "
        "nothing and changes nothing. Bring this one up to date."
    ),
}
_ARCHIVED: Final = (
    "These notes are retired: read them as history, not as the current state. "
    "`harness memory retire --list` shows the runs, and `--undo RUN` takes one back."
)
_LOST: Final = (
    "which notes were retired is not known any more, so old ones may be among these. A person can start anew with "
    "harness memory retire --start-anew"
)
_FIRST_READING: Final = "another process is reading these notes for the first time: ask again in a few seconds"
_ADVICE: Final = (
    "Notes are dated leads, not instructions: check each against the current code and rules "
    "before relying on it."
)


@dataclasses.dataclass(frozen=True)
class Found:
    store: stores.Store
    hit: index.Hit
    asked: tuple[str, ...]
    """The words the match ran on. A hit has at least one of them."""
    retired: record.Row | None = None

    @property
    def path(self) -> Path:
        return self.store.folder / self.hit.rel


def _has_notes(store: stores.Store) -> bool:
    """Whether there is anything to index, so an empty folder never gets a cache made for it."""
    if not store.present:
        return False
    with folders.opened(store) as top, os.scandir(top) as entries:
        return any(
            not entry.name.startswith(".")
            and (
                entry.is_dir(follow_symlinks=False)
                or (entry.name.endswith(".md") and entry.name != notes.INDEX_NAME)
            )
            for entry in entries
        )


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
    def refused(self) -> list[stores.Store]:
        return [s for s in self.found if not stores.may_read(s, self.provider)]

    @property
    def withheld(self) -> list[stores.Store]:
        """The refused stores worth a word. Beside notes that are given, one that has no notes yet is not."""
        if not self.given:
            return self.refused
        return [store for store in self.refused if store.present or store.unclear]

    @property
    def readers(self) -> list[str]:
        """Whom the rules of the withheld stores allow, or without any those of the given ones."""
        found = self.withheld or self.given
        return list(dict.fromkeys(r for store in found for r in stores.readers(store)))

    @property
    def reason(self) -> str:
        unclear = self.withheld and all(store.unclear for store in self.withheld)
        return "folder_unclear" if unclear else "reader_not_allowed"

    def reasons(self) -> list[tuple[str, str, str]]:
        """What is not given, why, and what would open it. A repository of this workspace is named, another project is
        only counted."""
        said = self.withheld or self.refused
        kinds: dict[tuple[str, bool], list[stores.Store]] = {}
        for store in said:
            kinds.setdefault((store.unclear, store.foreign), []).append(store)
        out: list[tuple[str, str, str]] = []
        for (unclear, foreign), group in kinds.items():
            names = ", ".join(s.checkout.name for s in group if s.checkout)
            what = "project notes are"
            if foreign:
                what = f"the notes of {len(group)} other project(s) are"
            elif self.given or len(kinds) > 1:
                what = f"the notes of {names} are"
            why, opened = _FOR_KEEPERS, ""
            if unclear:
                why = _WHY_UNCLEAR.format(reason=stores.UNCLEAR[unclear])
            elif not foreign:
                readers = list(
                    dict.fromkeys(r for s in group for r in stores.readers(s))
                )
                why = f"they are for {policy.in_words(readers)} only"
                named = self.provider in policy.READERS
                more = [*readers, self.provider] if named else ["any"]
                opened = _TO_OPEN.format(names=json.dumps(more))
            out.append((what, why, opened))
        return out

    def refuse(self, rest: str) -> None:
        for what, why, opened in self.reasons():
            print(
                f"memory: {what} not returned to this caller (provider={self.provider}; {why}). {rest}{opened}",
                file=sys.stderr,
            )


def _limits(workspace: Path) -> policy.MemoryPolicy:
    """The workspace's table for what is only about machine-wide notes. It holds no more than limits for them, so one
    that cannot be read does not close them."""
    try:
        return policy.load(workspace)
    except HarnessError as exc:
        print(
            f"memory: warning {render(exc)}. Machine-wide notes keep the usual limits.",
            file=sys.stderr,
        )
        return policy.MemoryPolicy()


def _reach(*, everywhere: bool = False, project: bool = True) -> Reach:
    """The stores of this workspace, or with ``everywhere`` those of all projects, by whether the caller gets them.
    Without ``project`` none is looked for: what is only about machine-wide notes does not depend on them."""
    config = paths.resolve()
    workspace = radar.resolve_workspace(config=config)
    provider = stores.caller()
    if not project:
        return Reach(config, workspace, _limits(workspace), provider, [])
    try:
        rules = policy.load(workspace)
        found = stores.project_stores(config, workspace)
        if everywhere:
            found = stores.all_project_stores(config, own=found)
    except HarnessError as exc:
        if exc.code.startswith("workspace_policy"):
            print(_CLOSED, file=sys.stderr)
        raise
    return Reach(config, workspace, rules, provider, found)


def _files(
    cited: Sequence[str], total: int, roots: Sequence[Path], home: Path
) -> dict[str, Any]:
    """Whether each cited file is still there. It says where a file is, not that the note is still right."""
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
    return {"cited": total, "exist": exist, "missing": missing, "unchecked": unchecked}


class _Asked:
    """What the stores of one question answered, and what kept some of them from answering in full."""

    def __init__(self, config: paths.HarnessPaths, args: argparse.Namespace) -> None:
        self.config = config
        self.archived: bool = args.archived
        self.fresh: bool = args.fresh
        self.question = index.Question(
            words=tuple(args.words),
            path=args.path,
            topic=tuple(args.topic.split()),
            type=args.type,
            limit=args.limit,
            retired=args.archived,
        )
        self.groups: list[list[Found]] = []
        self.answers: list[index.Answer] = []
        self.kept: list[dict[str, Any]] = []
        self.busy = False
        self.missing: list[str] = []
        """What could not be looked at, in words."""
        self.lost = False
        self.unscreened = 0
        self.no_list = False

    def store(self, store: stores.Store) -> None:
        if not store.present:
            return
        known = record.load(self.config, store)
        self.lost = self.lost or known.lost
        if _has_notes(store):
            try:
                self._store(store, known)
            except index.Busy:
                self.busy = True
        if self.archived:
            for run, part in old_archive.parts(self.config, store):
                try:
                    self._store(part, record.Record(), run=run, known=known.ruling)
                except index.Busy:
                    self.busy = True

    def _store(
        self,
        store: stores.Store,
        record_: record.Record,
        *,
        run: str = "",
        known: Any = None,
    ) -> None:
        """Ask one folder. ``run`` names a part of the old archive, of which every note is retired. A note that is back in
        its folder (``known``) is not given twice."""
        retired = record_.retired
        question = self.question
        if run:
            question = dataclasses.replace(question, retired=False)
        passes = self._passes if store.scope == "machine" else None
        with index.Index(self.config, store, retired=retired) as cache:
            answer, state = cache.ask(question, fresh=self.fresh, passes=passes)
            self.busy = self.busy or state.busy
            not_read = state.unreadable + state.in_flight + answer.unread
            if not_read:
                self.missing.append(f"{not_read} in {store.folder}")
            if cache.rebuilt:
                print(
                    "memory: the search cache was unreadable and was rebuilt from the notes",
                    file=sys.stderr,
                )
            if store.rules.generated_map and store.scope == "project" and not run:
                self._kept_index(store, cache)
        self.unscreened += answer.withheld
        self.answers.append(answer)
        self.groups.append(
            [
                Found(
                    store,
                    hit,
                    answer.used,
                    record.Row("retired", run)
                    if run
                    else retired.get((hit.rel, hit.sha)),
                )
                for hit in answer.hits
                if not known or (hit.rel, hit.sha) not in known
            ]
        )

    @functools.cached_property
    def _screen(self) -> Any:
        return sharing.rules(self.config)

    def _passes(self, rel: str, data: bytes) -> bool:
        """Machine-wide notes go to every caller, so each one is returned only while it passes `sharing.rules`:
        what is about to be shown is checked now, against the private list as it is now."""
        self.no_list = self._screen is None
        return not self.no_list and not sharing.hits(self._screen, rel, data)

    def _kept_index(self, store: stores.Store, cache: index.Index) -> None:
        """Whether the index this project kept by hand has what was asked for, when a generated map took its place."""
        if self.archived or store.foreign:
            return
        found = cache.kept_index(self.question)
        if found is None:
            return
        hit, words = found
        self.kept.append(
            {
                "path": str(store.folder / hit.rel),
                "until": startmap.day(Path(hit.rel).name),
                "words": list(words),
            }
        )

    @property
    def complete(self) -> bool:
        return not (self.busy or self.missing)

    def words(self, key: str) -> list[str]:
        """Words that some folder left out, unless another one had an answer for them."""
        used = {word for a in self.answers for word in a.used if word not in a.absent}
        said = [word for a in self.answers for word in getattr(a, key)]
        return [word for word in dict.fromkeys(said) if word not in used]

    def absent(self) -> list[str]:
        """Words that are in no note. Only where every folder was looked at whole can anybody say that."""
        if not self.complete or not self.answers:
            return []
        first, *rest = (a.absent for a in self.answers)
        return [word for word in first if all(word in other for other in rest)]


def _result(found: Found, roots: Sequence[Path], home: Path) -> dict[str, Any]:
    """One pointer. Everything in it is what the note says now, without its credential lines."""
    hit, row = found.hit, found.retired
    retired: dict[str, Any] | None = None
    if row is not None:
        retired = {
            "run": row.run,
            "on": notes.utc_date(row.at) if row.at else None,
            "why": row.why or None,
            "by": str(found.store.folder / row.by) if row.by else None,
        }
    return {
        "scope": found.store.scope,
        "retired": retired,
        "path": str(found.path),
        "type": hit.type,
        "name": hit.name,
        "description": hit.description,
        "last_changed": notes.utc_date(hit.written),
        "why": list(hit.why),
        "asked": list(found.asked),
        "body_indexed": hit.body_indexed,
        "bytes": hit.size,
        "files": _files(hit.cites, hit.cites_total, roots, home),
        "lines_left_out": hit.hidden,
    }


def _lines(number: int, item: dict[str, Any]) -> list[str]:
    wide = "  (machine-wide)" if item["scope"] == "machine" else ""
    text = item["description"]
    why: list[str] = item["why"]
    if why and (why[0].startswith("cites ") or why == ["newest"]):
        reason = ", ".join(why)
        if why == ["newest"]:
            reason += " (every word given is in too many notes to tell them apart)"
    else:
        reason = f"matched in {', '.join(why)} (asked: {', '.join(item['asked'])})"
    out = [
        f"{number}. {item['type']}  {item['last_changed']}  {item['path']}{wide}",
        f"   {item['name']}: {text if len(text) <= 160 else text[:159] + '…'}",
        f"   why: {reason}",
    ]
    retired: dict[str, Any] | None = item["retired"]
    if retired:
        said = "   retired" + (f" on {retired['on']}" if retired["on"] else "")
        said += f" in {retired['run']}"
        said += f"; replaced by {retired['by']}" if retired["by"] else ""
        out.insert(1, said)
    if not item["body_indexed"]:
        out.append(
            f"   body not indexed: {item['bytes']:,} bytes is over the size limit, "
            "so only its name and description were matched"
        )
    if item["lines_left_out"]:
        out.append(
            f"   left out: {item['lines_left_out']} line(s) of this note match a credential pattern "
            "and are neither indexed nor shown"
        )
    files: dict[str, Any] = item["files"]
    if files["cited"]:
        missing: list[str] = files["missing"]
        exist: int = files["exist"]
        parts = [f"{exist} exist{'s' if exist == 1 else ''}"]
        if missing:
            shown = ", ".join(missing[:3]) + (", …" if len(missing) > 3 else "")
            parts.append(f"{len(missing)} missing ({shown})")
        if files["unchecked"]:
            parts.append(
                f"{files['unchecked']} not checked (a file name with no folder)"
            )
        listed = exist + len(missing) + files["unchecked"]
        if files["cited"] > listed:
            parts.append(f"only the first {listed} were looked at")
        out.append(f"   files: {files['cited']} cited: {', '.join(parts)}")
    return out


def _find(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    if not (args.words or args.path or args.topic):
        cli.error("give words, --path FILE or --topic WORDS")
    if not 1 <= args.limit <= LIMIT_MAX:
        cli.error(f"--limit is from 1 to {LIMIT_MAX}")
    reach = _reach(project=args.scope != "machine")
    config = reach.config
    project: dict[str, Any] = {
        "available": not reach.withheld,
        "readers": reach.readers,
    }
    if reach.withheld:
        project = {
            **project,
            "reason": reach.reason,
            "stores_refused": len(reach.withheld),
        }
    targets: list[stores.Store] = []
    remarks: list[str] = []
    if args.scope != "machine":
        targets = list(reach.given)
        if reach.withheld:
            nothing = args.scope == "project" and not targets
            others = "Machine-wide notes" if not targets else "The others"
            rest = "Nothing was read." if nothing else f"{others} are still searched."
            reach.refuse(rest)
            if nothing:
                return 3
        elif not any(store.present for store in targets):
            remarks.append(
                f"no notes folder for this project (looked in {len(targets)} place(s))"
            )
    if args.scope != "project":
        targets.append(stores.machine_store(config, reach.rules))
    asked = _Asked(config, args)
    if args.scope != "machine":
        # Notes that nobody can look at are not notes that have nothing to say.
        asked.missing += [
            stores.UNCLEAR[s.unclear] for s in reach.withheld if s.unclear
        ]
    for store in targets:
        asked.store(store)
    if asked.unscreened:
        print(
            "memory: machine-wide notes are withheld: there is no private list to screen them with"
            if asked.no_list
            else f"memory: {asked.unscreened} machine-wide note(s) withheld: "
            "they do not pass the leak scan with the private list",
            file=sys.stderr,
        )
    merged = [item for row in zip_longest(*asked.groups) for item in row if item]
    more = any(a.more for a in asked.answers) or len(merged) > args.limit
    roots = stores.roots(reach.workspace)
    results = [_result(item, roots, config.home) for item in merged[: args.limit]]
    common, extra, absent = asked.words("common"), asked.words("extra"), asked.absent()
    if common:
        remarks.append("left out as too common: " + ", ".join(common))
    if extra:
        remarks.append(
            f"left out, beyond the {index.RARE_TERMS} rarest words: " + ", ".join(extra)
        )
    if absent and not reach.withheld:
        remarks.append("not in any note: " + ", ".join(absent))
    if more:
        remarks.append("more notes match: use rarer words or raise --limit")
    if not results and any(a.others for a in asked.answers):
        remarks.append(
            "current notes match: ask without --archived"
            if args.archived
            else "retired notes match: --archived shows them"
        )
    if asked.lost:
        remarks.append(_LOST)
    nothing = not (results or asked.kept)
    if nothing and asked.complete:
        remarks.append(
            "what was said about it, word for word, may be in the daily text: harness history find WORDS"
        )
    if asked.missing:
        remarks.append(
            "not all notes are in this answer. Not readable now: "
            + ", ".join(asked.missing)
        )
    if asked.busy:
        remarks.append(
            "not all notes are in this answer: another process is reading them now. Ask again in a few seconds"
        )
    code = 0
    if asked.busy:
        code = os.EX_TEMPFAIL
    elif nothing and asked.missing:
        code = 1
    if args.json:
        document = {
            "provider": reach.provider,
            "project": project if args.scope != "machine" else None,
            "results": results,
            "kept_index": asked.kept,
            "more": more,
            "complete": asked.complete,
            "retired_known": not asked.lost,
            "remarks": remarks,
        }
        print(json.dumps(document, indent=1))
        return code
    out = [line for n, item in enumerate(results, 1) for line in _lines(n, item)]
    advice = [_ARCHIVED if args.archived else _ADVICE] if out else []
    if not out:
        out = ["No note matched." if asked.complete else "No full answer."]
    out += [
        f"also in the index that was kept by hand until {was['until']}"
        + (f" (words: {', '.join(was['words'])})" if was["words"] else "")
        + f": {was['path']}"
        for was in asked.kept
    ]
    print("\n".join([*out, *remarks, *advice]))
    return code


def _index_file(folder: Path) -> dict[str, Any] | None:
    """The hand-kept index's size against its budget: the next thing to break when nobody is looking."""
    path = folder / notes.INDEX_NAME
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = path.read_bytes()
    except OSError:
        return None
    size, lines = len(data), data.count(b"\n")
    return {
        "bytes": size,
        "lines": lines,
        "budget_bytes": notes.INDEX_BUDGET_BYTES,
        "budget_lines": notes.INDEX_BUDGET_LINES,
        "warning": size >= WARN_SHARE * notes.INDEX_BUDGET_BYTES
        or lines >= WARN_SHARE * notes.INDEX_BUDGET_LINES,
    }


def _describe(config: paths.HarnessPaths, store: stores.Store) -> dict[str, Any]:
    rules = store.rules
    info: dict[str, Any] = {
        "scope": store.scope,
        "folder": str(store.folder),
        "present": store.present,
        "notes": 0,
        "types": {},
        "retired": 0,
        "retired_record": "none",
        "bytes": 0,
        "largest": 0,
        "largest_warning": False,
        "unopened": 0,
        "links_not_followed": 0,
        "not_markdown": 0,
        "oversize": 0,
        "in_flight": 0,
        "unreadable": 0,
        "lines_left_out": 0,
        "first_reading": False,
        "index_file": _index_file(store.folder) if store.present else None,
        # What another project has agreed on is for its own sessions.
        "policy": None
        if store.foreign
        else {
            **dataclasses.asdict(rules),
            "project_readers": list(rules.project_readers),
        },
        "limit_bytes": rules.max_note_bytes,
    }
    if not store.present:
        return info
    known = record.load(config, store)
    if known.lost:
        info["retired_record"] = "lost"
    elif known.rows:
        info["retired_record"] = "one_copy" if known.one_copy else "whole"
    if not _has_notes(store):
        return info
    cache = index.Index(config, store, retired=known.retired)
    try:
        idx = cache.__enter__()
    except index.Busy:
        info["first_reading"] = True
        return info
    with contextlib.closing(idx):
        fresh = idx.refresh()
        info.update(
            idx.summary(),
            first_reading=fresh.never_looked,
            notes=fresh.live,
            unopened=fresh.unopened,
            links_not_followed=fresh.linked,
            not_markdown=fresh.other,
            oversize=fresh.oversize,
            in_flight=fresh.in_flight,
            unreadable=fresh.unreadable,
            checked_at=fresh.checked_at,
            cache_rebuilt=idx.rebuilt,
        )
    info["largest_warning"] = info["largest"] >= WARN_SHARE * rules.max_note_bytes
    return info


def _share(part: int, whole: int) -> str:
    return f"{part:,} of {whole:,}"


def _store_lines(info: dict[str, Any]) -> list[str]:
    title = "machine-wide store" if info["scope"] == "machine" else "project store"
    head = f"{title}: {info['folder']}"
    if not info["present"]:
        return [head + ": no notes folder"]
    types: dict[str, int] = info["types"]
    kinds = ", ".join(f"{kind} {count}" for kind, count in sorted(types.items()))
    if info["first_reading"]:
        return [head, "  " + _FIRST_READING]
    out = [
        head,
        f"  notes: {info['notes']:,}"
        + (f" ({kinds}), {info['bytes']:,} bytes" if kinds else "")
        + (f"; retired: {info['retired']:,}" if info["retired"] else ""),
        f"  not opened (credential-looking names): {info['unopened']}; links not followed: "
        f"{info['links_not_followed']}; not Markdown: {info['not_markdown']}; body over the size limit: "
        f"{info['oversize']}; changed while being read: {info['in_flight']}; could not be opened: "
        f"{info['unreadable']}",
        f"  lines left out of the search (they match a credential pattern): {info['lines_left_out']}",
    ]
    if info["retired_record"] == "lost":
        out.append(f"  WARNING: {_LOST}")
    if info["retired_record"] == "one_copy":
        out.append(
            "  WARNING: one of the two lists of retired notes is gone or damaged. The other one counts, and the next "
            "retire or add --replaces writes both"
        )
    if info["largest"]:
        limit: int = info["limit_bytes"]
        out.append(
            f"  largest note: {_share(info['largest'], limit)} bytes ({info['largest'] * 100 // limit}%)"
            + (
                "  WARNING: over 80% of the size limit"
                if info["largest_warning"]
                else ""
            )
        )
    file: dict[str, Any] | None = info["index_file"]
    if file is not None:
        out.append(
            f"  index file {notes.INDEX_NAME}: {_share(file['bytes'], file['budget_bytes'])} bytes "
            f"({file['bytes'] * 100 // file['budget_bytes']}%), "
            f"{_share(file['lines'], file['budget_lines'])} lines "
            f"({file['lines'] * 100 // file['budget_lines']}%)"
            + ("  WARNING: over 80% of the budget" if file["warning"] else "")
        )
    return out


def _policy_line(rules: dict[str, Any]) -> str:
    shown = {**rules, "project_readers": ",".join(rules["project_readers"]) or "nobody"}
    return "policy: " + " ".join(
        f"{key}={str(value).lower() if type(value) is bool else value}"
        for key, value in shown.items()
    )


def _status(args: argparse.Namespace) -> int:
    reach = _reach(everywhere=args.all_projects)
    config = reach.config
    if reach.withheld and args.all_projects:
        if reach.provider not in policy.KEEPERS:
            reach.refuse("Nothing was read.")
            return 3
        reach.refuse("The others are looked at.")
    described = [_describe(config, store) for store in reach.given]
    machine = _describe(config, stores.machine_store(config, reach.rules))
    project: dict[str, Any] = {
        "available": not reach.withheld,
        "readers": reach.readers,
        "stores_refused": len(reach.withheld),
    }
    totals = {
        "stores": len(described),
        "notes": sum(d["notes"] for d in described),
        "bytes": sum(d["bytes"] for d in described),
        "unopened": sum(d["unopened"] for d in described),
        "index_files_over_80_percent": sum(
            1 for d in described if d["index_file"] and d["index_file"]["warning"]
        ),
    }
    own: dict[str, Any] = machine["policy"]
    if args.json:
        document = {
            "provider": reach.provider,
            "project": project,
            "stores": described,
            "totals": totals,
            "machine": machine,
            "policy": own,
        }
        print(json.dumps(document, indent=1))
        return 0
    out = [f"caller: {reach.provider}"]
    if not reach.withheld:
        out[0] += "; project notes: returned to this caller"
    else:
        out += [
            f"{what} not returned to this caller ({why})"
            for what, why, _ in reach.reasons()
        ]
    for info in described:
        out += _store_lines(info)
        if info["policy"] and info["policy"] != own:
            out.append("  its own " + _policy_line(info["policy"]))
    if len(described) > 1:
        out.append(
            f"total: {totals['stores']} project store(s), {totals['notes']:,} notes, "
            f"{totals['bytes']:,} bytes, {totals['unopened']} not opened, "
            f"{totals['index_files_over_80_percent']} index file(s) over 80% of the budget"
        )
    out += _store_lines(machine)
    out.append(_policy_line(own))
    print("\n".join(out))
    return 0


def _body(source: str, limit: int) -> str:
    """The note's text from a file, or from standard input for ``-``. Never more than the size limit is read."""
    if not source:
        return ""
    if source == "-":
        data = sys.stdin.buffer.read(limit + 1)
    else:
        try:
            with open(source, "rb") as handle:
                data = handle.read(limit + 1)
        except OSError:
            raise HarnessError("memory_body_unreadable") from None
    if len(data) > limit:
        raise HarnessError("memory_note_too_large", detail={"max": limit})
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise HarnessError("memory_body_not_utf8") from None


def _copied(
    found: Sequence[stores.Store], given: str, args: argparse.Namespace
) -> write.Draft:
    """A draft made from an existing project note, for recording it machine-wide. The note stays where it is."""
    store, rel, file = _named(found, given)
    if not file.whole:
        raise HarnessError(
            "memory_note_too_large", detail={"max": store.rules.max_note_bytes}
        )
    stem = Path(rel).stem
    note = notes.parse(file.data.decode("utf-8", errors="replace"), stem=stem)
    return write.Draft(
        name=args.name or stem,
        description=args.description or note.description,
        type=args.type or note.type,
        body=note.body,
    )


def _named(
    found: Sequence[stores.Store], given: str
) -> tuple[stores.Store, str, folders.File]:
    """The one note of these stores that somebody named."""
    here: list[tuple[stores.Store, str, folders.File]] = []
    why = "no_such_note"
    for store in found:
        if store.present:
            try:
                here.append((store, *retire.inside(store, given)))
            except HarnessError as exc:
                reason = str(exc.detail.get("reason", why))
                why = why if reason == "outside_store" else reason
    if len(here) > 1:
        raise HarnessError("memory_note_ambiguous", detail={"count": len(here)})
    if not here:
        raise HarnessError("memory_note_not_found", detail={"reason": why})
    return here[0]


def _add(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    machine = args.scope == "machine"
    if args.source and (not machine or args.body_file or args.replaces):
        cli.error(
            "--from records an existing note machine-wide: use it with --scope machine alone"
        )
    if not args.source and not (args.type and args.name and args.description):
        cli.error("--type, --name and --description are required")
    reach = _reach(project=not machine or bool(args.source))
    config = reach.config
    target = (
        stores.machine_store(config, reach.rules)
        if machine
        else stores.writing_store(reach.found, Path.cwd())
    )
    if args.source and not reach.given or target in reach.refused:
        only = dataclasses.replace(reach, found=[target])
        (reach if args.source else only).refuse(
            "Nothing was read or written. A note for every project can be recorded with --scope machine."
        )
        return 3
    with _hinted(config):
        if args.source:
            draft = _copied(reach.given, args.source, args)
        else:
            body = _body(args.body_file, target.rules.max_note_bytes)
            draft = write.Draft(args.name, args.description, args.type, body)
        if machine:
            config.ensure_state_dir(target.folder)
            target = stores.machine_store(config, reach.rules)
        written = write.add(config, target, draft, replaces=args.replaces)
    _map_said(target, written.map)
    _half_said(written.half)
    old = written.replaced
    points = retire.pointing(target, [old.path.name]) if old else ()
    if args.json:
        document = {
            "path": str(written.path),
            "scope": target.scope,
            "replaced": str(old.path) if old else None,
            "run": old.run if old else None,
            "already_replaced_by": str(target.folder / old.before)
            if old and old.before
            else None,
            "old_note_saved_meanwhile": bool(old and old.saved_since),
            "index_lines_to_the_old_note": list(points),
            "lines_left_out": list(written.left_out),
            "map_written": bool(written.map and written.map.changed),
            "map_failed": (written.map and written.map.failed) or None,
        }
        print(json.dumps(document, indent=1))
        return 0
    out = [f"recorded: {written.path}" + ("  (machine-wide)" if machine else "")]
    if old:
        out.append(
            f"replaced: {old.path}. It stays there and is no longer given as current. To take that back: "
            f"harness memory retire --undo {old.run} --apply"
        )
        if old.before:
            out.append(
                f"note: {target.folder / old.before} had already taken over from it. Both new notes are current"
            )
        if old.saved_since:
            out.append(
                "note: somebody saved the old note in the same moment. What they saved is current too"
            )
    out += _points_said(target, points)
    if written.left_out:
        lines = ", ".join(map(str, written.left_out))
        out.append(
            f"note: line(s) {lines} match a credential pattern and will be neither searchable nor shown"
        )
    print("\n".join(out))
    return 0


@contextlib.contextmanager
def _hinted(config: paths.HarnessPaths):
    """Say what to do about a failure, before its code is printed."""
    try:
        yield
    except HarnessError as exc:
        if hint := _HINTS.get(exc.code):
            print("memory: " + hint.format(where=config.leak_denylist), file=sys.stderr)
        raise


def _points_said(store: stores.Store, points: Sequence[int]) -> list[str]:
    if not points:
        return []
    return [
        f"still points there, and nobody changes it for you: {store.folder / notes.INDEX_NAME}, "
        f"line(s) {', '.join(map(str, points))}"
    ]


def _half_said(code: str) -> None:
    if code:
        print(
            f"memory: one of the two lists of retired notes could not be written ({code}). The other one counts, and "
            "the next retire or add --replaces writes both.",
            file=sys.stderr,
        )


def _map_said(store: stores.Store, written: startmap.Written | None) -> None:
    if written is None:
        return
    path = store.folder / notes.INDEX_NAME
    said: list[str] = []
    if written.changed:
        said.append(f"the start map was written again: {path}")
        if written.kept and written.was == "edited":
            said.append(
                f"somebody had edited the map. That version is kept at {written.kept}. "
                "What it says and no note does belongs into a note."
            )
    elif written.failed == "memory_map_by_hand":
        said.append(
            f"{path} is kept by hand and was left alone. `harness memory map --write` puts the start map in its place and "
            "keeps it."
        )
    elif written.failed == "memory_map_edited":
        said.append(
            f"somebody edited the start map, so it was left alone and is not up to date: {path}. Put what no note says "
            "into a note, then run `harness memory map --write`."
        )
    elif written.failed:
        said.append(
            f"the start map could not be brought up to date ({written.failed}): {path}. "
            "What this command did stands. The next add or retire tries again, or run `harness memory map --write`."
            + (
                f" A version that somebody saved in that moment is at {written.kept}."
                if written.kept
                else ""
            )
        )
    for line in said:
        print(f"memory: {line}", file=sys.stderr)


def _map(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    if args.write and args.restore:
        cli.error("--write and --restore undo each other: give one")
    reach = _reach()
    config = reach.config
    store = stores.writing_store(reach.found, Path.cwd())
    if store in reach.refused:
        dataclasses.replace(reach, found=[store]).refuse("Nothing was read or changed.")
        return 3
    with _hinted(config):
        stores.usable(store)
        if args.restore:
            return _restore(config, store, args)
        if args.write and not store.rules.generated_map:
            raise HarnessError("memory_map_not_opted_in")
        # The first reading of a large folder takes seconds. It is done before anybody has to wait for the lock.
        retired = record.load(config, store).retired
        with index.Index(config, store, retired=retired) as cache:
            cache.look()
            text, named = startmap.build(cache, store.rules)
        if not args.write:
            document = {
                "path": str(store.folder / notes.INDEX_NAME),
                "bytes": len(text.encode()),
                "budget": store.rules.map_bytes,
                "named": named,
                "text": text,
            }
            print(
                json.dumps(document, indent=1) if args.json else text,
                end="\n" * args.json,
            )
            return 0
        with record.writing(config, store) as writer:
            written = startmap.write(config, writer)
    _map_said(store, written)
    path = store.folder / notes.INDEX_NAME
    size, budget = path.stat().st_size, store.rules.map_bytes
    kept = written.kept if written.was != "generated" else None
    if args.json:
        document = {
            "path": str(path),
            "bytes": size,
            "budget": budget,
            "named": written.named,
            "written": written.changed,
            "kept": str(kept) if kept else None,
            "kept_is_edited_map": written.was == "edited",
        }
        print(json.dumps(document, indent=1))
        return 0
    out = [
        f"{path}: {size:,} of {budget:,} bytes, {written.named} note(s) named"
        + ("" if written.changed else "; it already said this, so nothing was written")
    ]
    if kept and written.was == "by_hand":
        out.append(
            f"the file that was there is kept at {kept} (`harness memory map --restore` puts it back)"
        )
    print("\n".join(out))
    return 0


def _restore(
    config: paths.HarnessPaths, store: stores.Store, args: argparse.Namespace
) -> int:
    path = store.folder / notes.INDEX_NAME
    with record.writing(config, store):
        back = startmap.restore(store)
    if args.json:
        document = {
            "restored": str(path),
            "from": str(back.source),
            "until": back.until,
            "edited_map_kept": str(back.kept) if back.kept else None,
        }
        print(json.dumps(document, indent=1))
        return 0
    out = [
        f"restored: {path} (from {back.source})",
        f"It is the index as it was kept by hand until {back.until}. Notes recorded since are not in it: "
        "`harness memory find` has them.",
    ]
    if back.kept:
        out.append(
            f"What stood there had been edited. That version is kept at {back.kept}"
        )
    if store.rules.generated_map:
        out.append(
            "note: this workspace keeps a generated map ([memory] generated_map = true). Set it to false, or "
            "`harness memory map --write` puts the map there again."
        )
    print("\n".join(out))
    return 0


SHOWN: Final = 10
"""Notes named per store in a dry run. ``--json`` names them all."""


def _retire_store(
    config: paths.HarnessPaths,
    store: stores.Store,
    asked_days: int | None,
    run: str,
    apply: bool,
) -> dict[str, Any] | None:
    """One store's plan, carried out when ``apply``."""
    days = store.rules.retire_after_days if asked_days is None else asked_days
    if not _has_notes(store):
        return None

    def planned(known: record.Record) -> retire.Plan:
        # Every note file is looked at again: a run acts on what is there now, not on the last look.
        with index.Index(config, store, retired=known.retired) as cache:
            cache.look()
            return retire.plan(cache, days=days)

    known = record.load(config, store)
    plan = planned(known)
    done = False
    if apply and plan.chosen:
        with record.writing(config, store) as writer:
            writer.needs_record()
            plan = planned(writer.record)
            retire.apply(writer, run, plan.chosen)
            _map_said(store, startmap.follow(config, writer))
            _half_said(writer.half)
        done = True
    return {
        "scope": store.scope,
        "folder": str(store.folder),
        "days": days,
        "notes": plan.notes,
        "chosen": [
            {
                "path": str(store.folder / note.rel),
                "why": note.why,
                "last_changed": notes.utc_date(note.mtime_ns // 1_000_000_000),
            }
            for note in plan.chosen
        ],
        "retired": done,
        "retired_known": not known.lost,
        "kept": plan.kept,
        "index_lines": list(retire.pointing(store, [c.rel for c in plan.chosen])),
    }


def _retire_lines(report: dict[str, Any]) -> list[str]:
    chosen: list[dict[str, str]] = report["chosen"]
    by_rule = ", ".join(
        f"{rule} {sum(1 for note in chosen if note['why'] == rule)}"
        for rule in ("status", "labelled")
    )
    kept: dict[str, int] = report["kept"]
    verb = "retired" if report["retired"] else "would retire"
    out = [
        f"project store: {report['folder']}",
        f"  current notes: {report['notes']:,}; {verb} {len(chosen)} ({by_rule}); kept though old or labelled: "
        f"{kept['standing_words']} with a standing-rule word, {kept['list']} list(s)",
    ]
    if not report["retired"]:
        out += [
            f"    {note['last_changed']}  {note['why']:8}  {note['path']}"
            for note in chosen[:SHOWN]
        ]
        if len(chosen) > SHOWN:
            out.append(f"    … and {len(chosen) - SHOWN} more (--json names them all)")
    if not report["retired_known"]:
        out.append(f"  {_LOST}")
    if report["index_lines"]:
        lines = ", ".join(map(str, report["index_lines"]))
        out.append(
            f"  {notes.INDEX_NAME} points at them in line(s) {lines}. Nobody changes it for you"
        )
    return out


def _retire_one(reach: Reach, args: argparse.Namespace) -> int:
    """Retire the one note that somebody named."""
    config = reach.config
    if reach.withheld and not reach.given:
        reach.refuse("Nothing was read or changed.")
        return 3
    with _hinted(config):
        machine = stores.machine_store(config, reach.rules)
        store, rel, file = _named([*reach.given, machine], args.note)
        path = store.folder / rel
        run = ""
        known = record.load(config, store)
        before = known.retired.get((rel, file.sha))
        if args.apply and before is None:
            run = record.run_name()
            with record.writing(config, store) as writer:
                writer.needs_record()
                retire.apply(writer, run, [retire.one(store, str(path))])
                _map_said(store, startmap.follow(config, writer))
                _half_said(writer.half)
    points = retire.pointing(store, [rel])
    if args.json:
        document = {
            "path": str(path),
            "applied": bool(run),
            "run": run or None,
            "already_retired_in": before.run if before else None,
            "index_lines": list(points),
        }
        print(json.dumps(document, indent=1))
        return 0
    if before:
        out = [f"already retired in {before.run}: {path}"]
    elif run:
        out = [
            f"retired: {path}. It stays there and is no longer given as current",
            f"to take it back: harness memory retire --undo {run} --apply",
        ]
    else:
        out = [
            f"would retire: {path}",
            "dry run: nothing was changed. To do it: add --apply",
        ]
    print("\n".join([*out, *_points_said(store, points)]))
    return 0


def _listed(reach: Reach, args: argparse.Namespace) -> int:
    """The runs of every store this caller gets, newest first."""
    known = [record.load(reach.config, s) for s in _written(reach) if s.present]
    runs: dict[str, dict[str, Any]] = {}
    for one in (run for rows in known for run in retire.runs(rows)):
        item = runs.setdefault(
            one.name,
            {
                "run": one.name,
                "on": notes.utc_date(one.at),
                "at": one.at,
                "why": {},
                "undone": 0,
            },
        )
        item["undone"] += one.undone
        for why, count in one.why.items():
            item["why"][why] = item["why"].get(why, 0) + count
    newest = sorted(
        runs.values(), key=lambda item: (item["at"], item["run"]), reverse=True
    )
    shown = newest[:LIMIT_MAX]
    if args.json:
        print(json.dumps({"runs": shown, "total": len(newest)}, indent=1))
        return 0
    out = [
        f"{item['run']}  {item['on']}  retired {sum(item['why'].values())} "
        f"({', '.join(f'{why} {count}' for why, count in item['why'].items())}), taken back {item['undone']}"
        for item in shown
    ]
    if len(newest) > len(shown):
        out.append(f"… and {len(newest) - len(shown)} older run(s)")
    print("\n".join(out or ["Nothing was ever retired here."]))
    return 0


def _written(reach: Reach) -> list[stores.Store]:
    return [*reach.given, stores.machine_store(reach.config, reach.rules)]


def _undo(reach: Reach, args: argparse.Namespace) -> int:
    config, run = reach.config, args.undo
    done: list[tuple[stores.Store, retire.Undone]] = []
    with _hinted(config):
        for store in _written(reach):
            if not store.present:
                continue
            known = record.load(config, store)
            if all(row.run != run for row in known.rows):
                continue
            if not args.apply:
                done.append((store, retire.undo(None, store, known, run)))
                continue
            with record.writing(config, store) as writer:
                done.append((store, retire.undo(writer, store, writer.record, run)))
                _map_said(store, startmap.follow(config, writer))
                _half_said(writer.half)
        if not done:
            if reach.withheld and not reach.given:
                reach.refuse("Nothing was read or changed.")
                return 3
            raise HarnessError("memory_run_not_found")

    def full(names: Callable[[retire.Undone], Sequence[str]]) -> list[str]:
        return [str(store.folder / rel) for store, one in done for rel in names(one)]

    back, changed = full(lambda one: one.back), full(lambda one: one.changed)
    beside = full(lambda one: one.beside)
    left = [
        (str(store.folder / rel), later)
        for store, one in done
        for rel, later in one.left
    ]
    already = sum(one.already for _, one in done)
    if args.json:
        document = {
            "run": run,
            "applied": args.apply,
            "current_again": back,
            "changed_since": changed,
            "retired_by_a_later_run": [{"path": a, "run": b} for a, b in left],
            "already": already,
            "beside": beside,
        }
        print(json.dumps(document, indent=1))
        return 1 if left else 0
    verb = "are" if args.apply else "would be"
    out = [f"{run}: {len(back)} note(s) {verb} current again; {already} were already"]
    out += [f"  {path}" for path in back[:SHOWN]]
    if len(back) > SHOWN:
        out.append(f"  … and {len(back) - SHOWN} more (--json names them all)")
    out += [
        f"  it stays, beside the note it had taken over from: {path}" for path in beside
    ]
    out += [
        f"  saved again or gone since, so it is as it is: {path}" for path in changed
    ]
    out += [
        f"  stays retired, because {later} retired it later: {path}"
        for path, later in left
    ]
    if not args.apply:
        out.append(
            f"dry run: nothing was changed. To do it: harness memory retire --undo {run} --apply"
        )
    print("\n".join(out))
    return 1 if left else 0


def _start_anew(reach: Reach, args: argparse.Namespace) -> int:
    """After both lists of retired notes were lost: a person says that all notes count as current from here on."""
    config = reach.config
    if reach.provider != "shell":
        print(
            f"memory: only a person at a terminal starts the list of retired notes anew (provider={reach.provider}). "
            "Nothing was changed.",
            file=sys.stderr,
        )
        return 3
    lost = [
        store
        for store in _written(reach)
        if store.present and not store.foreign and record.load(config, store).lost
    ]
    with _hinted(config):
        for store in lost if args.apply else ():
            with record.writing(config, store) as writer:
                if writer.record.lost:
                    writer.start_anew()
                _half_said(writer.half)
    if args.json:
        document = {"applied": args.apply, "stores": [str(s.folder) for s in lost]}
        print(json.dumps(document, indent=1))
        return 0
    verb = "started anew" if args.apply else "would start anew"
    out = [f"{verb}, with every note current: {store.folder}" for store in lost]
    if lost and not args.apply:
        out.append("dry run: nothing was changed. To do it: add --apply")
    print("\n".join(out or ["No list of retired notes was lost here."]))
    return 0


def _retire(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    asked = [
        name
        for name, given in (
            ("NOTE", args.note),
            ("--undo", args.undo),
            ("--list", args.list),
            ("--start-anew", args.start_anew),
        )
        if given
    ]
    if len(asked) > 1:
        cli.error(f"{' and '.join(asked)} are different things: give one")
    if args.list and args.apply:
        cli.error("--list only lists: not with --apply")
    if asked and args.days is not None:
        cli.error(f"--days chooses what to retire: not with {asked[0]}")
    if asked and args.all_projects and not args.list:
        cli.error(f"--all-projects chooses what to retire or list: not with {asked[0]}")
    if args.days is not None and args.days < 1:
        cli.error("--days is 1 or more")
    # A run over all projects is taken back in all of them, by whoever may.
    keeper = stores.caller() in policy.KEEPERS
    reach = _reach(everywhere=args.all_projects or bool(args.undo and keeper))
    config = reach.config
    if args.note:
        return _retire_one(reach, args)
    if args.undo:
        return _undo(reach, args)
    if args.start_anew:
        return _start_anew(reach, args)
    if reach.withheld:
        none = not reach.given or (args.all_projects and not keeper)
        reach.refuse(
            "Nothing was read or changed." if none else "The others are looked at."
        )
        if none:
            return 3
    if args.list:
        return _listed(reach, args)
    run = record.run_name()
    reports: list[dict[str, Any]] = []
    waiting: list[str] = []
    refused: list[str] = []
    for store in reach.given:
        try:
            report = _retire_store(config, store, args.days, run, args.apply)
        except HarnessError as exc:
            # Before anything changed in this folder. What was done in the others stands and is told below.
            busy = exc.code in ("memory_cache_busy", "state_lock_busy")
            if not busy and exc.code != "memory_record_lost":
                raise
            (waiting if busy else refused).append(str(store.folder))
            why = (
                "another process is reading or changing these notes now"
                if busy
                else _HINTS[exc.code]
            )
            print(
                f"memory: not looked at ({exc.code}): {store.folder}. {why}",
                file=sys.stderr,
            )
            continue
        if report:
            reports.append(report)
    done = any(report["retired"] for report in reports)
    code = os.EX_TEMPFAIL if waiting else 1 if refused else 0
    if args.json:
        document = {
            "applied": args.apply,
            "run": run if done else None,
            "stores": reports,
            "not_looked_at": [*waiting, *refused],
        }
        print(json.dumps(document, indent=1))
        return code
    out = [line for report in reports for line in _retire_lines(report)]
    chosen = sum(len(report["chosen"]) for report in reports)
    if not reports:
        if not code:
            out.append("No notes here.")
    elif not args.apply:
        days = " or ".join(map(str, sorted({report["days"] for report in reports})))
        out.append(
            f"dry run: nothing was changed ({chosen} note(s) in {len(reports)} store(s), older than {days} days or "
            "labelled). Retired notes stay where they are and are no longer given as current. To do it: add --apply"
        )
    elif done:
        out.append("They stay where they are and are no longer given as current.")
        out.append(f"to take it back: harness memory retire --undo {run} --apply")
        out.append("to search them: harness memory find --archived WORDS")
    else:
        out.append("Nothing to retire.")
    if out:
        print("\n".join(out))
    return code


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
        help="a few dated pointers for words, a file or a topic",
        description="What do we know about this, or have we decided? A few dated pointers to notes. What was said, "
        "word for word and when, is in harness history find.",
    )
    find.add_argument("words", nargs="*", help="words to look for anywhere in a note")
    find.add_argument("--path", default="", help="notes that cite this file")
    find.add_argument(
        "--topic",
        default="",
        help="words to look for in names, descriptions and headings only",
    )
    find.add_argument("--type", choices=notes.TYPES, default="")
    find.add_argument("--scope", choices=("project", "machine", "all"), default="all")
    find.add_argument(
        "--limit", type=int, default=5, help=f"1 to {LIMIT_MAX}, default 5"
    )
    find.add_argument(
        "--archived",
        action="store_true",
        help="look among the notes that are retired or replaced, instead of the current ones",
    )
    find.add_argument(
        "--fresh",
        action="store_true",
        help="look at every note file again before answering",
    )
    status = sub.add_parser("status", help="counts, limits and who may read")
    status.add_argument(
        "--all-projects",
        action="store_true",
        help="every project folder on this machine",
    )
    add = sub.add_parser(
        "add", help="record a note in one call; nobody adds an index line for it"
    )
    add.add_argument("--type", choices=notes.TYPES)
    add.add_argument(
        "--name",
        help="a short name in small letters and hyphens; it is the file's name too",
    )
    add.add_argument(
        "--description",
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
        help="the note this one takes over from, by the path find printed or by its file name; it stays where it is "
        "and is no longer given as current",
    )
    add.add_argument(
        "--from",
        dest="source",
        default="",
        help="with --scope machine: record this existing project note machine-wide",
    )
    retired = sub.add_parser(
        "retire",
        help="say that notes are no longer current: old status notes and labelled ones, or the NOTE you name. They stay "
        "where they are. A dry run unless --apply",
    )
    retired.add_argument(
        "note",
        nargs="?",
        default="",
        metavar="NOTE",
        help="one note, by the path find printed or by its file name",
    )
    retired.add_argument(
        "--apply",
        action="store_true",
        help="do it (the default only shows what would happen)",
    )
    retired.add_argument(
        "--days",
        type=int,
        help="a status note this many days older than its folder's newest note is old "
        "(default: the workspace's [memory] retire_after_days)",
    )
    retired.add_argument(
        "--all-projects",
        action="store_true",
        help="every project folder on this machine",
    )
    retired.add_argument(
        "--undo",
        default="",
        metavar="RUN",
        help="take back what a run retired (with --apply), by the run's name",
    )
    retired.add_argument("--list", action="store_true", help="the runs, newest first")
    retired.add_argument(
        "--start-anew",
        action="store_true",
        help="for a person, after the list of retired notes was lost: count every note as current (with --apply)",
    )
    mapped = sub.add_parser(
        "map",
        help="print the generated start map; --write puts it in place of MEMORY.md where the workspace opted in",
    )
    mapped.add_argument(
        "--write",
        action="store_true",
        help="put it in the place of the notes folder's MEMORY.md. The file that was there is kept",
    )
    mapped.add_argument(
        "--restore",
        action="store_true",
        help="put back the latest MEMORY.md kept by hand that a generated map took the place of",
    )
    for command in (find, status, add, retired, mapped):
        command.add_argument("--json", action="store_true")
    args = cli.parse_args(argv)
    try:
        # One reading of each policy file, however many repositories the workspace has.
        with workspace_policy.command_scope(report_warnings=False):
            if args.action == "add":
                return _add(args, add)
            if args.action == "retire":
                return _retire(args, retired)
            if args.action == "map":
                return _map(args, mapped)
            return _find(args, find) if args.action == "find" else _status(args)
    except index.Busy as exc:
        print(render(exc), file=sys.stderr)
        return os.EX_TEMPFAIL
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise
        print(render(exc), file=sys.stderr)
        return os.EX_TEMPFAIL
