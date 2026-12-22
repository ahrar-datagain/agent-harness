"""Ask the harness for notes, record one, and retire the ones that are no longer current: ``harness memory
find``, ``status``, ``add`` and ``retire``.

An answer is a few pointers, never the notes themselves: where each note is, when it last changed, its type, why
it matched and whether the files it cites are still there. Every caller gets project notes unless
the workspace narrows it (``[memory] project_readers``). A caller outside that list is told so in one line and still gets
machine-wide notes. For every reader alike, a line that matches a credential pattern
(`notes.credential_lines`) is never indexed and never printed; where a description would have come from such a line, a
marker naming the note and the line number stands in its place.

``add`` records a note in one call and writes no index line. ``--replaces`` keeps the old note in an archive run
and takes it out of ordinary results. A note is machine-wide only if it passes the leak scan with the private list.

``retire`` moves old status notes and labelled notes into an archive run and brings the index file and list notes
up to date. It is a dry run unless ``--apply``; ``--undo RUN`` puts a run back, ``--list`` names the runs, and
``find --archived`` searches what was moved. Nothing is ever deleted.

``map`` prints a short generated start map: how to ask, how many notes there are, and as many entries as fit in
the workspace's byte budget. Where the workspace opted in (``generated_map = true``) it takes the place of a
hand-kept ``MEMORY.md``, kept current by ``add``, ``retire`` and ``map --write`` and by nothing else; the file it
replaces is kept, and ``map --restore`` puts it back.
"""

import argparse
import contextlib
import dataclasses
import json
import os
import sys
from collections.abc import Sequence
from itertools import zip_longest
from pathlib import Path
from typing import Any, Final

from harness_core import files, paths, radar, workspace_policy
from harness_core.errors import HarnessError, render
from harness_core.memory import (
    archive,
    index,
    links,
    notes,
    policy,
    retire,
    sharing,
    startmap,
    stores,
    write,
)

LIMIT_MAX: Final = 50
WARN_SHARE: Final = 0.8
"""`status` warns when an index file or the largest note reaches this share of its limit."""
_REFUSED: Final = (
    "memory: {what} not returned to this caller (provider={provider}; {why}). {rest}"
)
_TO_OPEN: Final = (
    " Only the owner or the lead opens them, never the agent that asks, with these two lines in the project's "
    ".harness.toml: [memory] and project_readers = {names}"
)
_CLOSED: Final = (
    "memory: no project notes are read or changed while the policy file that holds for them cannot be read. "
    "Machine-wide notes are still there with --scope machine."
)
_HINTS: Final = {
    "memory_note_exists": "A note with that name exists. Choose another name, or replace it with --replaces and its path.",
    "memory_note_not_found": "No such note in this store. Name it by the path `harness memory find` printed, or by its file name.",
    "memory_store_missing": (
        "Claude Code has no notes folder for this project yet (it makes one when it first saves a note here), and "
        "the harness does not invent one. Record the note machine-wide with --scope machine, or name the folder with --dir."
    ),
    "memory_store_linked": "The notes folder is a link. The harness reads through it and never writes through it.",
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
        "This filesystem cannot make two files change places in one step, so a note cannot be replaced under "
        "its own name here. Give the new note another --name; the old one is still kept. Nothing was changed."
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
    "memory_map_changed": "MEMORY.md was saved by someone else in that moment. It is as they saved it; run this again.",
    "memory_map_unwritable": "MEMORY.md could not be read as an ordinary file of a sensible size, so it was left alone.",
    "memory_map_over_budget": "Even the lines that say how to ask do not fit [memory] map_bytes. Nothing was written.",
    "memory_map_history_changed": "The kept index file no longer has the content it is named by. Nothing was changed.",
    "memory_run_not_found": "No such archive run. `harness memory retire --list` names them.",
    "memory_manifest_invalid": (
        "The run's manifest holds a row this build cannot vouch for (the line given), so nothing was changed."
    ),
    "memory_file_changed_twice": (
        "A file was saved twice by someone else in the same instant. Nothing was removed: both versions are at "
        "the paths given."
    ),
    "memory_archive_failed": (
        "The new note is recorded. The old one could not be moved into the archive and is kept beside it, at "
        "the path given. Nothing was lost."
    ),
}
_ARCHIVED: Final = (
    "These notes were retired or replaced: read them as history, not as the current state. "
    "`harness memory retire --list` shows the runs, and `--undo RUN` brings one back."
)
_DIR_IS_A_PROJECT: Final = (
    "--dir names a project's notes folder: not with --scope machine"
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
    words: tuple[str, ...]
    cites: list[str]
    base: Path
    """The folder the hit's path starts from: the store's own, or the archive's for an archived note."""
    archived: bool = False

    @property
    def path(self) -> Path:
        return self.base / self.hit.rel

    @property
    def name(self) -> str:
        """The note's path inside its store, wherever it is kept now."""
        return self.hit.rel.split("/", 3)[3] if self.archived else self.hit.rel


def _has_notes(folder: Path) -> bool:
    """Whether there is anything to index, so an empty folder never gets a cache made for it."""
    try:
        with os.scandir(folder) as entries:
            return any(
                entry.is_dir(follow_symlinks=False)
                or (entry.name.endswith(".md") and entry.name != notes.INDEX_NAME)
                for entry in entries
            )
    except OSError:
        return False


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
        return [store for store in self.refused if store.present]

    @property
    def readers(self) -> list[str]:
        """Whom the rules of the withheld stores allow, or without any those of the given ones."""
        found = self.withheld or self.given
        return list(dict.fromkeys(r for store in found for r in stores.readers(store)))

    def refuse(self, rest: str) -> None:
        """Say what is not given and why. A repository of this workspace is named, another project is only counted."""
        said = self.withheld or self.refused
        ours = [store for store in said if not store.foreign]
        others = len(said) - len(ours)
        if ours:
            some = self.given or others
            names = ", ".join(s.checkout.name for s in ours if s.checkout)
            what = (
                f"the notes of {names} are" if some and names else "project notes are"
            )
            readers = list(dict.fromkeys(r for s in ours for r in stores.readers(s)))
            named = self.provider in policy.READERS
            opened = [*readers, self.provider] if named else ["any"]
            why = f"they are for {policy.in_words(readers)} only"
            self._say(what, why, rest + _TO_OPEN.format(names=json.dumps(opened)))
        if others:
            why = "its rules are not known here, so only a Claude session or a person gets to it"
            self._say(f"the notes of {others} other project(s) are", why, rest)

    def _say(self, what: str, why: str, rest: str) -> None:
        said = _REFUSED.format(what=what, provider=self.provider, why=why, rest=rest)
        print(said, file=sys.stderr)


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


def _reach(
    args: argparse.Namespace, *, everywhere: bool = False, project: bool = True
) -> Reach:
    """The stores of this workspace, or with ``everywhere`` those of all projects, by whether the caller gets them.
    Without ``project`` none is looked for: what is only about machine-wide notes does not depend on them."""
    config = paths.resolve()
    workspace = radar.resolve_workspace(config=config)
    provider = stores.caller()
    if not project:
        return Reach(config, workspace, _limits(workspace), provider, [])
    try:
        rules = policy.load(workspace)
        found, warnings = stores.project_stores(
            config, workspace, rules, explicit=args.dir
        )
    except HarnessError as exc:
        if exc.code.startswith("workspace_policy"):
            print(_CLOSED, file=sys.stderr)
        raise
    for warning in warnings:
        print(f"memory: warning {warning}", file=sys.stderr)
    if everywhere:
        found = stores.all_project_stores(config, own=found)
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


def _ask(
    config: paths.HarnessPaths,
    store: stores.Store,
    args: argparse.Namespace,
) -> tuple[list[Found], index.Answer | None]:
    rules = store.rules
    if args.archived:
        base = archive.root(config)
        if not base.is_dir():
            return [], None
        cache = retire.archive_cache(config, store, max_note_bytes=rules.max_note_bytes)
    elif not store.present or not _has_notes(store.real):
        return [], None
    else:
        base = store.real
        cache = index.Index(
            base, stores.state_dir(config, store), max_note_bytes=rules.max_note_bytes
        )
    with cache as idx:

        def search() -> index.Answer:
            return idx.search(
                words=args.words,
                path=args.path,
                topic=args.topic.split(),
                type_=args.type,
                limit=args.limit,
            )

        fresh = idx.refresh(refresh_seconds=rules.refresh_seconds, force=args.fresh)
        if fresh.never_looked:
            raise index.Busy
        if fresh.busy:
            print(
                "memory: another process is updating the search cache; this answer is from its "
                "last finished look",
                file=sys.stderr,
            )
        answer = search()
        # A returned note whose file changed since it was read is read again, once, before it is shown.
        if idx.stale(answer.hits):
            idx.refresh(refresh_seconds=rules.refresh_seconds, force=True)
            answer = search()
        cited = idx.cites_for([hit.id for hit in answer.hits])
        if idx.rebuilt:
            print(
                "memory: the search cache was unreadable and was rebuilt from the notes",
                file=sys.stderr,
            )
    return [
        Found(store, hit, answer.used, cited.get(hit.id, []), base, args.archived)
        for hit in answer.hits
    ], answer


def _in_kept_index(
    config: paths.HarnessPaths,
    store: stores.Store,
    args: argparse.Namespace,
    common: Sequence[str],
) -> dict[str, Any] | None:
    """Whether the index this project kept by hand has what was asked for, when a generated map took its place. Words
    that most notes hold do not count."""
    if args.archived or store.scope != "project" or store.foreign:
        return None
    asked = notes.tokens(" ".join([*args.words, args.topic]))
    words = [word for word in asked if word not in common]
    if not (words or args.path):
        return None
    cache = startmap.kept_index(config, store, store.rules)
    if cache is None:
        return None
    with cache as idx:
        fresh = idx.refresh(refresh_seconds=store.rules.refresh_seconds)
        if fresh.never_looked:
            raise index.Busy
        answer = idx.search(words=words, path=args.path, type_=args.type)
    if not answer.hits:
        return None
    latest = max(answer.hits, key=lambda hit: hit.written)
    return {
        "path": str(cache.folder / latest.rel),
        "until": notes.utc_date(latest.written),
        "words": [word for word in answer.used if word not in answer.absent],
    }


def _screened(items: list[Found], config: paths.HarnessPaths) -> list[Found]:
    """Machine-wide notes go to every caller, so each one is returned only while it passes `sharing.rules`:
    checked now, against the private list as it is now, however the file got there."""
    if not any(item.store.scope == "machine" for item in items):
        return items
    screen = sharing.rules(config)
    if screen is None:
        print(
            "memory: machine-wide notes are withheld: there is no private list to screen them with",
            file=sys.stderr,
        )
        return [item for item in items if item.store.scope != "machine"]
    kept: list[Found] = []
    for item in items:
        if item.store.scope == "machine":
            try:
                data = item.path.read_bytes()
            except OSError:
                continue
            if sharing.hits(screen, item.name, data):
                continue
        kept.append(item)
    if len(kept) != len(items):
        print(
            f"memory: {len(items) - len(kept)} machine-wide note(s) withheld: "
            "they do not pass the leak scan with the private list",
            file=sys.stderr,
        )
    return kept


def _result(found: Found, roots: Sequence[Path], home: Path) -> dict[str, Any]:
    """One pointer. Everything in it comes from the cache, which never holds a credential line."""
    hit = found.hit
    kept: dict[str, str] | None = None
    if found.archived:
        run, was = retire.archived_from(found.store, hit.rel)
        kept = {"run": run, "was": str(was)}
    return {
        "scope": found.store.scope,
        "archived": kept,
        "path": str(found.path),
        "type": hit.type,
        "name": hit.name,
        "description": hit.description,
        "last_changed": notes.utc_date(hit.written),
        "why": list(hit.why),
        "words": list(found.words),
        "body_indexed": hit.body_indexed,
        "bytes": hit.size,
        "files": _files(found.cites, hit.cites_total, roots, home),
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
        reason = f"matched in {', '.join(why)} (words: {', '.join(item['words'])})"
    out = [
        f"{number}. {item['type']}  {item['last_changed']}  {item['path']}{wide}",
        f"   {item['name']}: {text if len(text) <= 160 else text[:159] + '…'}",
        f"   why: {reason}",
    ]
    kept: dict[str, str] | None = item["archived"]
    if kept:
        out.insert(1, f"   archived in {kept['run']}; it was {kept['was']}")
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
    if args.dir and args.scope == "machine":
        cli.error(_DIR_IS_A_PROJECT)
    reach = _reach(args, project=args.scope != "machine")
    config = reach.config
    project: dict[str, Any] = {
        "available": not reach.withheld,
        "readers": reach.readers,
    }
    if reach.withheld:
        project = {
            **project,
            "reason": "reader_not_allowed",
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
            rule = ", ".join(dict.fromkeys(store.source for store in targets))
            remarks.append(
                f"no notes folder for this project (looked in {len(targets)} place(s), rule: {rule})"
            )
    if args.scope != "project":
        targets.append(stores.machine_store(config, reach.rules))
    groups: list[list[Found]] = []
    more = False
    said: dict[str, list[str]] = {"common": [], "extra": [], "absent": []}
    waiting = False
    kept: list[dict[str, Any]] = []
    for store in targets:
        try:
            found, answer = _ask(config, store, args)
        except index.Busy:
            waiting = True
            continue
        try:
            was = _in_kept_index(config, store, args, answer.common if answer else ())
        except index.Busy:
            waiting, was = True, None
        if was:
            kept.append(was)
        if answer is None:
            continue
        groups.append(found)
        more = more or answer.more
        for key in said:
            said[key] += [w for w in getattr(answer, key) if w not in said[key]]
    merged = _screened(
        [item for row in zip_longest(*groups) for item in row if item is not None],
        config,
    )
    more = more or len(merged) > args.limit
    roots = stores.roots(reach.workspace)
    results = [_result(item, roots, config.home) for item in merged[: args.limit]]
    if said["common"]:
        remarks.append("left out as too common: " + ", ".join(said["common"]))
    if said["extra"]:
        remarks.append(
            f"left out, beyond the {index.RARE_TERMS} rarest words: "
            + ", ".join(said["extra"])
        )
    if said["absent"]:
        remarks.append("not in any note: " + ", ".join(said["absent"]))
    if more:
        remarks.append("more notes match: use rarer words or raise --limit")
    if args.archived and not archive.root(config).is_dir():
        remarks.append("nothing has been archived on this machine")
    if not (results or kept or waiting):
        remarks.append(
            "what was said about it, word for word, may be in the daily text: harness history find WORDS"
        )
    if waiting:
        remarks.append("not all notes are in this answer: " + _FIRST_READING)
    if args.json:
        document = {
            "provider": reach.provider,
            "project": project if args.scope != "machine" else None,
            "results": results,
            "kept_index": kept,
            "more": more,
            "complete": not waiting,
            "remarks": remarks,
        }
        print(json.dumps(document, indent=1))
        return os.EX_TEMPFAIL if waiting else 0
    out = [line for n, item in enumerate(results, 1) for line in _lines(n, item)]
    nothing = "No answer yet." if waiting else "No note matched."
    print(
        "\n".join(
            [
                *(out or [nothing]),
                *(
                    f"also in the index that was kept by hand until {was['until']}"
                    + (f" (words: {', '.join(was['words'])})" if was["words"] else "")
                    + f": {was['path']}"
                    for was in kept
                ),
                *remarks,
                *([_ARCHIVED if args.archived else _ADVICE] if out else []),
            ]
        )
    )
    return os.EX_TEMPFAIL if waiting else 0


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
        "rule": store.source,
        "present": store.present,
        "linked": store.linked,
        "notes": 0,
        "types": {},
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
        "index_file": _index_file(store.real) if store.present else None,
        # Of another project the rules are not known here, so what is measured is measured against the usual ones.
        "policy": None
        if store.foreign
        else {
            **dataclasses.asdict(rules),
            "project_readers": list(rules.project_readers),
        },
        "limit_bytes": rules.max_note_bytes,
    }
    if store.present and _has_notes(store.real):
        state = stores.state_dir(config, store)
        cache = index.Index(store.real, state, max_note_bytes=rules.max_note_bytes)
        try:
            idx = cache.__enter__()
        except index.Busy:
            info["first_reading"] = True
            return info
        with contextlib.closing(idx):
            fresh = idx.refresh(refresh_seconds=rules.refresh_seconds)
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
    head = f"{title}: {info['folder']} (rule: {info['rule']})"
    if not info["present"]:
        return [head + ": no notes folder"]
    if info["linked"]:
        head += " (a link: read, never written through)"
    types: dict[str, int] = info["types"]
    kinds = ", ".join(f"{kind} {count}" for kind, count in sorted(types.items()))
    if info["first_reading"]:
        return [head, "  " + _FIRST_READING]
    out = [
        head,
        f"  notes: {info['notes']:,}"
        + (f" ({kinds}), {info['bytes']:,} bytes" if kinds else ""),
        f"  not opened (credential-looking names): {info['unopened']}; links not followed: "
        f"{info['links_not_followed']}; not Markdown: {info['not_markdown']}; body over the size limit: "
        f"{info['oversize']}; changed while being read: {info['in_flight']}; could not be opened: "
        f"{info['unreadable']}",
        f"  lines left out of the search (they match a credential pattern): {info['lines_left_out']}",
    ]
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
        if key != "dir"
    )


def _status(args: argparse.Namespace) -> int:
    reach = _reach(args, everywhere=args.all_projects)
    config = reach.config
    if reach.withheld and args.all_projects:
        reach.refuse("Nothing was read.")
        return 3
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
        names = ", ".join(s.checkout.name for s in reach.withheld if s.checkout)
        out.append(
            f"project notes{f' of {names}' if reach.given and names else ''}: not returned to this caller "
            f"(they are for {policy.in_words(reach.readers)} only)"
        )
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
    for store in found:
        if not store.present:
            continue
        try:
            rel = write.inside(store, given)
        except HarnessError:
            continue
        text = (store.real / rel).read_text(encoding="utf-8", errors="replace")
        note = notes.parse(text, stem=Path(rel).stem)
        return write.Draft(
            name=args.name or Path(rel).stem,
            description=args.description or note.description,
            type=args.type or note.type,
            body=note.body,
        )
    raise HarnessError("memory_note_not_found", detail={"reason": "no_such_note"})


def _add(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    machine = args.scope == "machine"
    if args.source and (not machine or args.body_file or args.replaces):
        cli.error(
            "--from records an existing note machine-wide: use it with --scope machine alone"
        )
    if not args.source and not (args.type and args.name and args.description):
        cli.error("--type, --name and --description are required")
    if args.dir and machine and not args.source:
        cli.error(_DIR_IS_A_PROJECT)
    reach = _reach(args, project=not machine or bool(args.source))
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
    try:
        if args.source:
            draft = _copied(reach.given, args.source, args)
        else:
            body = _body(args.body_file, target.rules.max_note_bytes)
            draft = write.Draft(args.name, args.description, args.type, body)
        if machine:
            config.ensure_state_dir(target.folder)
            target = stores.machine_store(config, reach.rules)
        written = write.add(config, target, draft, target.rules, replaces=args.replaces)
    except HarnessError as exc:
        hint = _HINTS.get(exc.code)
        if hint:
            print("memory: " + hint.format(where=config.leak_denylist), file=sys.stderr)
        raise
    _map_said(target, written.map, written.map_failed)
    if args.json:
        document = {
            "path": str(written.path),
            "scope": target.scope,
            "replaced": str(written.replaced) if written.replaced else None,
            "archived": str(written.archived) if written.archived else None,
            "lines_left_out": list(written.left_out),
            "map_written": bool(written.map and written.map.changed),
            "map_failed": written.map_failed or None,
            "relinked": [str(target.real / rel) for rel in written.relinked],
            "not_relinked": [
                {"path": str(target.real / rel) if rel else None, "why": why}
                for rel, why in written.not_relinked
            ],
        }
        print(json.dumps(document, indent=1))
        return 0
    out = [f"recorded: {written.path}" + ("  (machine-wide)" if machine else "")]
    if written.replaced:
        kept = (
            f"kept at {written.archived}"
            if written.archived
            else "which someone removed in the same moment, so there was nothing to keep"
        )
        out.append(f"replaced: {written.replaced}, {kept}")
    if written.relinked:
        where = ", ".join(str(target.real / rel) for rel in written.relinked)
        out.append(f"links now point at the new note in: {where}")
    out += [
        f"still points at the old note ({why}): {target.real / rel}"
        if rel
        else "other notes were not searched for links to the old note: the search cache could not be used just now"
        for rel, why in written.not_relinked
    ]
    if written.left_out:
        lines = ", ".join(map(str, written.left_out))
        out.append(
            f"note: line(s) {lines} match a credential pattern and will be neither searchable nor shown"
        )
    print("\n".join(out))
    return 0


def _map_said(
    store: stores.Store, written: startmap.Written | None, failed: str = ""
) -> None:
    path = store.real / notes.INDEX_NAME
    if failed:
        print(
            f"memory: the start map could not be brought up to date ({failed}): {path}. "
            "What this command did stands. The next add or retire tries again, or run `harness memory map --write`.",
            file=sys.stderr,
        )
    if written and written.changed:
        print(f"memory: the start map was written again: {path}", file=sys.stderr)
    if written and written.kept and written.edited:
        print(
            f"memory: somebody had edited the map. That version is kept at {written.kept}. "
            "What it says and no note does belongs into a note.",
            file=sys.stderr,
        )


def _map_again(config: paths.HarnessPaths, store: stores.Store) -> None:
    """After a command changed a store's notes: write the generated map again, where the workspace keeps one."""
    _map_said(store, *startmap.follow(config, store, store.rules))


def _map(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    if args.write and args.restore:
        cli.error("--write and --restore undo each other: give one")
    reach = _reach(args)
    config = reach.config
    store = stores.writing_store(reach.found, Path.cwd())
    if store in reach.refused:
        dataclasses.replace(reach, found=[store]).refuse("Nothing was read or changed.")
        return 3
    rules = store.rules
    path = store.real / notes.INDEX_NAME
    try:
        if not store.present:
            raise HarnessError("memory_store_missing")
        if args.restore:
            back = startmap.restore(config, store, rules)
            until = notes.utc_date(back.until_ns // 1_000_000_000)
            out = [
                f"restored: {path} (from {back.source})",
                f"It is the index as it was kept by hand until {until}. Notes recorded since are not in it: "
                "`harness memory find` has them.",
            ]
            if back.kept:
                out.append(
                    f"The map that stood there had been edited. That version is kept at {back.kept}"
                )
            if rules.generated_map:
                out.append(
                    "note: this workspace keeps a generated map ([memory] generated_map = true), so the next "
                    "add or retire writes it again. Set it to false to keep the hand-written file."
                )
            print(
                json.dumps(
                    {
                        "restored": str(path),
                        "from": str(back.source),
                        "until": until,
                        "edited_map_kept": str(back.kept) if back.kept else None,
                    },
                    indent=1,
                )
                if args.json
                else "\n".join(out)
            )
            return 0
        state = stores.state_dir(config, store)
        with index.Index(
            store.real, state, max_note_bytes=rules.max_note_bytes
        ) as cache:
            cache.look()
            text, named = startmap.build(cache, rules)
        document: dict[str, Any] = {
            "path": str(path),
            "bytes": len(text.encode()),
            "budget": rules.map_bytes,
            "named": named,
            "written": False,
            "kept": None,
            "kept_is_edited_map": False,
        }
        if args.write:
            if not rules.generated_map:
                raise HarnessError("memory_map_not_opted_in")
            if store.linked:
                raise HarnessError("memory_store_linked")
            with files.exclusive_lock(state / stores.LOCK):
                written = startmap.write(config, store, rules, text, named)
            document.update(
                written=written.changed,
                kept=str(written.kept) if written.kept else None,
                kept_is_edited_map=written.edited,
            )
            _map_said(store, written)
    except HarnessError as exc:
        hint = _HINTS.get(exc.code)
        if hint:
            print("memory: " + hint.format(where=config.leak_denylist), file=sys.stderr)
        raise
    if args.json:
        print(json.dumps({**document, "text": text}, indent=1))
    elif not args.write:
        sys.stdout.write(text)
    else:
        out = [
            f"{path}: {document['bytes']:,} of {rules.map_bytes:,} bytes, {named} note(s) named"
            + (
                ""
                if document["written"]
                else "; it already said this, so nothing was written"
            )
        ]
        if document["kept"] and not document["kept_is_edited_map"]:
            out.append(
                f"the file that was there is kept at {document['kept']} (`harness memory map --restore` puts it back)"
            )
        print("\n".join(out))
    return 0


SHOWN: Final = 10
"""Notes named per store in a dry run. ``--json`` names them all."""


def _retire_store(
    config: paths.HarnessPaths,
    store: stores.Store,
    asked_days: int | None,
    run: list[archive.Run],
    apply: bool,
) -> dict[str, Any] | None:
    """One store's plan, carried out when ``apply``. ``run`` holds the command's one run, made when the first
    note is about to move."""
    rules = store.rules
    days = rules.retire_after_days if asked_days is None else asked_days
    # Another project's index file is not ours to replace: whether it asked for a map is not known here.
    mapped = rules.generated_map and not store.foreign
    if not store.present or not _has_notes(store.real):
        return None
    state = stores.state_dir(config, store)
    with index.Index(store.real, state, max_note_bytes=rules.max_note_bytes) as cache:
        # Every note file is looked at again: a run acts on what is there now, not on the last look.
        cache.look()
        plan = retire.plan(cache, days=days)
    report: dict[str, Any] = {
        "scope": store.scope,
        "folder": str(store.real),
        "days": days,
        "notes": plan.notes,
        "would_move": [
            {
                "path": str(store.real / move.rel),
                "rule": move.rule,
                "last_changed": notes.utc_date(move.mtime_ns // 1_000_000_000),
            }
            for move in plan.moves
        ],
        "kept": plan.kept,
        "lists": len(plan.lists),
    }
    if not (apply and plan.moves):
        return report
    if store.linked:
        report["not_done"] = "the notes folder is a link"
        return report
    if not run:
        run.append(archive.Run.create(config, tool="harness memory retire"))
    outcome = retire.apply(
        config, store, plan, run[0], limit=rules.max_note_bytes, edit_index=not mapped
    )
    if mapped and outcome.moved:
        _map_again(config, store)
    report.update(
        moved=[str(store.real / rel) for rel, _ in outcome.moved],
        skipped=[
            {"path": str(store.real / rel), "why": why} for rel, why in outcome.skipped
        ],
        edited=[str(store.real / rel) for rel in outcome.edited.files],
        lines_dropped=outcome.edited.lines_dropped,
        links_reworded=outcome.edited.links_rewritten,
        not_edited=[
            {"path": str(store.real / rel), "why": why}
            for rel, why in outcome.edited.left
        ],
    )
    return report


def _retire_lines(report: dict[str, Any]) -> list[str]:
    planned: list[dict[str, str]] = report["would_move"]
    by_rule = ", ".join(
        f"{rule} {sum(1 for move in planned if move['rule'] == rule)}"
        for rule in ("status", "labelled")
    )
    kept: dict[str, int] = report["kept"]
    out = [f"project store: {report['folder']}"]
    stays = (
        f"kept though old or labelled: {kept['linked']} linked from a current note, "
        f"{kept['standing_words']} with a standing-rule word, {kept['list']} list(s)"
    )
    if "moved" not in report:
        out.append(
            f"  notes: {report['notes']:,}; would move {len(planned)} ({by_rule}); {stays}"
        )
        out += [
            f"    {move['last_changed']}  {move['rule']:8}  {move['path']}"
            for move in planned[:SHOWN]
        ]
        if len(planned) > SHOWN:
            out.append(f"    … and {len(planned) - SHOWN} more (--json names them all)")
        if "not_done" in report:
            out.append(f"  nothing moved here: {report['not_done']}")
        return out
    skipped: list[dict[str, str]] = report["skipped"]
    out.append(
        f"  notes: {report['notes']:,}; moved {len(report['moved'])} of {len(planned)} chosen ({by_rule}); {stays}"
    )
    if skipped:
        out.append(
            f"  not moved, because they changed or went while this ran: {len(skipped)}"
        )
    out.append(
        f"  index and lists: {len(report['edited'])} file(s) edited, {report['lines_dropped']} line(s) dropped, "
        f"{report['links_reworded']} link(s) reworded"
    )
    out += [
        f"  still points at a note that left ({item['why']}): {item['path']}"
        for item in report["not_edited"]
    ]
    return out


def _run_line(run: archive.Run) -> dict[str, Any]:
    try:
        rows = run.rows()
    except HarnessError:
        return {"run": run.name, "readable": False}
    first = rows[0] if rows and rows[0]["op"] == "format" else {}
    return {
        "run": run.name,
        "readable": True,
        "tool": str(first.get("tool", "a script older than this command")),
        **archive.summary(rows),
    }


def _undo(
    args: argparse.Namespace,
    run: archive.Run,
    config: paths.HarnessPaths,
    known: Sequence[stores.Store],
    rules: policy.MemoryPolicy,
) -> int:
    done = retire.undo(config, run, known, limit=rules.max_note_bytes, apply=args.apply)
    if args.json:
        document = {
            "run": run.name,
            "applied": args.apply,
            "restored": done.restored,
            "unedited": done.unedited,
            "set_aside": [{"note": a, "kept": b} for a, b in done.set_aside],
            "left": [{"path": a, "why": b} for a, b in done.left],
            "already": done.already,
            "replacements": done.replacements,
        }
        print(json.dumps(document, indent=1))
        return 1 if done.left else 0
    verb = "put back" if args.apply else "would put back"
    out = [
        f"{run.name}: {verb} {len(done.restored)} note(s) and {len(done.unedited)} edited file(s); "
        f"{done.already} step(s) needed nothing"
    ]
    out += [
        f"  the note that had replaced {note} is kept at {kept}"
        for note, kept in done.set_aside
    ]
    out += [
        f"  still there, beside the note it replaced: {note}"
        for note in done.replacements
    ]
    if done.left:
        out.append(
            f"left as {'it is' if len(done.left) == 1 else 'they are'} ({len(done.left)}): not what the run left there"
        )
        out += [f"  {why}: {path}" for path, why in done.left]
    if not args.apply:
        out.append(
            f"dry run: nothing was changed. To do it: harness memory retire --undo {run.name} --apply"
        )
    print("\n".join(out))
    return 1 if done.left else 0


def _retire(args: argparse.Namespace, cli: argparse.ArgumentParser) -> int:
    if args.list and (args.undo or args.apply):
        cli.error("--list only lists: give it alone")
    if (args.list or args.undo) and (args.all_projects or args.days is not None):
        cli.error(
            "--days and --all-projects choose what to retire: not with --undo or --list"
        )
    config = paths.resolve()
    if args.list:
        newest, total = archive.runs(config, limit=LIMIT_MAX)
        listed = [_run_line(run) for run in newest]
        if args.json:
            print(json.dumps({"runs": listed, "total": total}, indent=1))
            return 0
        out = [
            f"{item['run']}  {item['tool']}: moved {item['moved']}, put back {item['put_back']}, "
            f"files edited {item['files_edited']}, edits taken back {item['edits_taken_back']}"
            if item["readable"]
            else f"{item['run']}  its manifest is not one this build can read"
            for item in listed
        ]
        if total > len(listed):
            out.append(f"… and {total - len(listed)} older run(s)")
        print("\n".join(out or ["No archive run on this machine."]))
        return 0
    if args.days is not None and args.days < 1:
        cli.error("--days is 1 or more")
    reach = _reach(args, everywhere=bool(args.all_projects or args.undo))
    own = [store for store in reach.given if not store.foreign]
    run: list[archive.Run] = []
    reports: list[dict[str, Any]] = []
    waiting: list[str] = []
    try:
        if args.undo:
            known = [*reach.given, stores.machine_store(config, reach.rules)]
            chosen_run = archive.Run.named(config, args.undo)
            # What a run did to notes this caller does not get is neither shown nor undone, and not half of it either.
            if reach.refused and (not own or retire.touches(chosen_run, reach.refused)):
                reach.refuse("Nothing was read or changed.")
                return 3
            status = _undo(args, chosen_run, config, known, reach.rules)
            if args.apply:
                for store in own:
                    _map_again(config, store)
            return status
        if reach.withheld:
            none = args.all_projects or not reach.given
            reach.refuse(
                "Nothing was read or changed." if none else "The others are looked at."
            )
            if none:
                return 3
        for store in reach.given:
            try:
                report = _retire_store(config, store, args.days, run, args.apply)
            except index.Busy as exc:
                # Before anything moved in this folder. What was done in the others stands and is told below.
                waiting.append(str(store.real))
                print(
                    f"memory: not looked at, because another process is reading these notes now ({exc.code}): "
                    f"{store.real}. Run it again in a few seconds.",
                    file=sys.stderr,
                )
                continue
            if report:
                reports.append(report)
    except HarnessError as exc:
        hint = _HINTS.get(exc.code)
        if hint:
            print("memory: " + hint.format(where=config.leak_denylist), file=sys.stderr)
        raise
    name = run[0].name if run else None
    if args.json:
        document = {
            "applied": args.apply,
            "run": name,
            "stores": reports,
            "not_looked_at": waiting,
        }
        print(json.dumps(document, indent=1))
        return os.EX_TEMPFAIL if waiting else 0
    out = [line for report in reports for line in _retire_lines(report)]
    chosen = sum(len(report["would_move"]) for report in reports)
    if not reports:
        if not waiting:
            out.append("No notes here.")
    elif not args.apply:
        out.append(
            f"dry run: nothing was changed ({chosen} note(s) in {len(reports)} store(s), older than "
            f"{' or '.join(map(str, sorted({report['days'] for report in reports})))} days or labelled). "
            "To do it: add --apply"
        )
    elif name:
        out.append(f"run: {run[0].folder}")
        out.append(f"to bring it back: harness memory retire --undo {name} --apply")
        out.append(f"to search what was moved: {links.ASK} WORDS")
    else:
        out.append("Nothing to retire.")
    if out:
        print("\n".join(out))
    return os.EX_TEMPFAIL if waiting else 0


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
        help="look among the notes that were retired or replaced, instead of the current ones",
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
        help="the note this one takes over from, by the path find printed or by its file name; it is kept "
        "in an archive run and leaves ordinary results",
    )
    add.add_argument(
        "--from",
        dest="source",
        default="",
        help="with --scope machine: record this existing project note machine-wide",
    )
    retired = sub.add_parser(
        "retire",
        help="move notes that are no longer current into the archive; a dry run unless --apply",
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
        help="put back what a run moved and edited (with --apply), by the run's name",
    )
    retired.add_argument(
        "--list", action="store_true", help="the archive runs, newest first"
    )
    mapped = sub.add_parser(
        "map",
        help="print the generated start map; --write puts it in place of MEMORY.md where the workspace opted in",
    )
    mapped.add_argument(
        "--write",
        action="store_true",
        help="write it as the notes folder's MEMORY.md, keeping the file that was there",
    )
    mapped.add_argument(
        "--restore",
        action="store_true",
        help="put back the latest hand-written MEMORY.md that a generated map replaced",
    )
    for command in (find, status, add, retired, mapped):
        command.add_argument(
            "--dir", type=Path, help="the notes folder, when it is not the usual one"
        )
        command.add_argument("--json", action="store_true")
    args = cli.parse_args(argv)
    if args.dir is not None:
        args.dir = Path(os.path.abspath(args.dir))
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
