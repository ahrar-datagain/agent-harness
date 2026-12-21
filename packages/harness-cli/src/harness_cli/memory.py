"""Ask the harness for notes: ``harness memory find`` and ``harness memory status``.

An answer is a few pointers, never the notes themselves: where each note is, when it last changed, its type, why
it matched and whether the files it cites are still there. Every caller gets project notes unless the workspace
narrows it (``[memory] project_readers``); a caller outside that list is told so in one line and still gets
machine-wide notes. For every reader alike, a line shaped like a credential is never printed: a marker naming the
note and the line number stands in its place.
"""

import argparse
import dataclasses
import functools
import json
import os
import sys
from collections.abc import Sequence
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from harness_core import paths, radar
from harness_core.memory import index, notes, policy, stores

if TYPE_CHECKING:
    from harness_core import leak

LIMIT_MAX: Final = 50
WARN_SHARE: Final = 0.8
"""`status` warns when an index file or the largest note reaches this share of its limit."""
_REFUSED: Final = (
    "memory: project notes are not returned to this caller (provider={provider}; the workspace "
    "policy memory.project_readers allows {readers}). {rest}"
)
_NOT_SHOWN: Final = (
    "[line {line} of {file} is not shown: it matches a credential pattern]"
)
_UNCHECKED: Final = (
    "[not shown: the note could not be read to check it for credentials]"
)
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


def _refusal(rules: policy.MemoryPolicy, provider: str, rest: str) -> str:
    readers = ", ".join(rules.project_readers) or "nobody"
    return _REFUSED.format(provider=provider, readers=readers, rest=rest)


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
    rules: policy.MemoryPolicy,
    args: argparse.Namespace,
) -> tuple[list[Found], index.Answer | None]:
    if not store.present or not _has_notes(store.real):
        return [], None
    state = stores.state_dir(config, store)
    with index.Index(store.real, state, max_note_bytes=rules.max_note_bytes) as idx:

        def search() -> index.Answer:
            return idx.search(
                words=args.words,
                path=args.path,
                topic=args.topic.split(),
                type_=args.type,
                limit=args.limit,
            )

        fresh = idx.refresh(refresh_seconds=rules.refresh_seconds, force=args.fresh)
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
        Found(store, hit, answer.used, cited.get(hit.id, [])) for hit in answer.hits
    ], answer


def _screened(items: list[Found], config: paths.HarnessPaths) -> list[Found]:
    """Machine-wide notes go to every caller, so each one is returned only while it passes the leak scan with
    the private list: checked now, against the list as it is now, however the file got there. A workspace's
    ``leak.private_names = "allow"`` does not apply here."""
    if not any(item.store.scope == "machine" for item in items):
        return items
    from harness_core import leak

    try:
        private = leak.Denylist.load(config.leak_denylist)
    except leak.LeakError:
        private = leak.Denylist.empty()
    if private.literal_count + private.regex_count == 0:
        print(
            "memory: machine-wide notes are withheld: there is no private list to screen them with",
            file=sys.stderr,
        )
        return [item for item in items if item.store.scope != "machine"]
    screen = leak.Ruleset.local(private)
    kept: list[Found] = []
    for item in items:
        if item.store.scope == "machine":
            try:
                data = (item.store.real / item.hit.rel).read_bytes()
            except OSError:
                continue
            named = item.hit.rel.encode("utf-8", "surrogateescape") + b"\n"
            if not leak.scan_text(screen, named + data, path="note").ok:
                continue
        kept.append(item)
    if len(kept) != len(items):
        print(
            f"memory: {len(items) - len(kept)} machine-wide note(s) withheld: "
            "they do not pass the leak scan with the private list",
            file=sys.stderr,
        )
    return kept


@functools.cache
def _credential_rules() -> leak.Ruleset:
    from harness_core import leak

    return leak.Ruleset.local(
        None, classes=frozenset(c for c in leak.ALL_CLASSES if c.startswith("token."))
    )


def _credential_lines(
    path: Path, cites: Sequence[str]
) -> tuple[int, int, dict[str, int]] | None:
    """Which printed parts of a note sit on a line that matches a credential pattern: the leak engine's token
    shapes, or a credential named in words (`notes.credential_words`). Returns (name line, description line,
    {cited file: line}), where 0 means "may be shown"; ``None`` when the note cannot be read now, so nothing of it
    can be vouched for. The same for every reader."""
    from harness_core import leak

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    text = data.decode("utf-8", errors="replace")
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")
    hits = leak.scan_text(_credential_rules(), data, path="note").hits
    marked = sorted(
        {hit.line for hit in hits}
        | {n for n, line in enumerate(lines, 1) if notes.credential_words(line)}
    )
    if not marked:
        return 0, 0, {}
    name, description = notes.source_lines(text)
    cited = {
        cite: line
        for cite in cites
        for line in marked
        if line <= len(lines) and cite in lines[line - 1]
    }
    return (
        name if name in marked else 0,
        description if description in marked else 0,
        cited,
    )


def _result(found: Found, roots: Sequence[Path], home: Path) -> dict[str, Any]:
    hit = found.hit
    where = found.store.real / hit.rel
    name, description, why = hit.name, hit.description, list(hit.why)
    files = _files(found.cites, hit.cites_total, roots, home)
    not_shown: list[int] = []
    checked = _credential_lines(where, found.cites)
    if checked is None:
        name, description, why = where.stem, _UNCHECKED, []
        files["missing"] = []
    else:
        name_line, description_line, cited = checked

        def mark(line: int) -> str:
            not_shown.append(line)
            return _NOT_SHOWN.format(line=line, file=where.name)

        if description_line:
            description = mark(description_line)
        if name_line:
            name = f"{where.stem} {mark(name_line)}"
        why = [
            "cites " + mark(cited[w[6:]]) if w[:6] == "cites " and w[6:] in cited else w
            for w in why
        ]
        files["missing"] = [
            mark(cited[path]) if path in cited else path for path in files["missing"]
        ]
    return {
        "scope": found.store.scope,
        "path": str(where),
        "type": hit.type,
        "name": name,
        "description": description,
        "last_changed": notes.utc_date(hit.written),
        "why": why,
        "words": list(found.words),
        "body_indexed": hit.body_indexed,
        "bytes": hit.size,
        "files": files,
        "lines_not_shown": sorted(set(not_shown)),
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
    if not item["body_indexed"]:
        out.append(
            f"   body not indexed: {item['bytes']:,} bytes is over the size limit, "
            "so only its name and description were matched"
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
    config = paths.resolve()
    workspace = radar.resolve_workspace(config=config)
    rules = policy.load(workspace)
    provider = stores.caller()
    allowed = stores.may_read(rules, provider)
    project: dict[str, Any] = {
        "available": allowed,
        "readers": list(rules.project_readers),
    }
    targets: list[stores.Store] = []
    remarks: list[str] = []
    if not allowed:
        project = {"available": False, "reason": "reader_not_allowed", **project}
        if args.scope != "machine":
            only = args.scope == "project"
            rest = (
                "Nothing was read."
                if only
                else "Machine-wide notes are still searched."
            )
            print(_refusal(rules, provider, rest), file=sys.stderr)
            if only:
                return 3
    elif args.scope != "machine":
        targets, warnings = stores.project_stores(
            config, workspace, rules, explicit=args.dir
        )
        for warning in warnings:
            print(f"memory: warning {warning}", file=sys.stderr)
        if not any(store.present for store in targets):
            rule = ", ".join(dict.fromkeys(store.source for store in targets))
            remarks.append(
                f"no notes folder for this project (looked in {len(targets)} place(s), rule: {rule})"
            )
    if args.scope != "project":
        targets.append(stores.machine_store(config))
    groups: list[list[Found]] = []
    more = False
    said: dict[str, list[str]] = {"common": [], "extra": [], "absent": []}
    for store in targets:
        found, answer = _ask(config, store, rules, args)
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
    roots = stores.roots(workspace)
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
    if args.json:
        document = {
            "provider": provider,
            "project": project,
            "results": results,
            "more": more,
            "remarks": remarks,
        }
        print(json.dumps(document, indent=1))
        return 0
    out = [line for n, item in enumerate(results, 1) for line in _lines(n, item)]
    print(
        "\n".join(
            [*(out or ["No note matched."]), *remarks, *([_ADVICE] if out else [])]
        )
    )
    return 0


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


def _describe(
    config: paths.HarnessPaths, store: stores.Store, rules: policy.MemoryPolicy
) -> dict[str, Any]:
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
        "index_file": _index_file(store.real) if store.present else None,
    }
    if store.present and _has_notes(store.real):
        state = stores.state_dir(config, store)
        with index.Index(store.real, state, max_note_bytes=rules.max_note_bytes) as idx:
            fresh = idx.refresh(refresh_seconds=rules.refresh_seconds)
            info.update(
                idx.summary(),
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


def _store_lines(info: dict[str, Any], rules: policy.MemoryPolicy) -> list[str]:
    title = "machine-wide store" if info["scope"] == "machine" else "project store"
    head = f"{title}: {info['folder']} (rule: {info['rule']})"
    if not info["present"]:
        return [head + ": no notes folder"]
    if info["linked"]:
        head += " (a link: read, never written through)"
    types: dict[str, int] = info["types"]
    kinds = ", ".join(f"{kind} {count}" for kind, count in sorted(types.items()))
    out = [
        head,
        f"  notes: {info['notes']:,}"
        + (f" ({kinds}), {info['bytes']:,} bytes" if kinds else ""),
        f"  not opened (credential-looking names): {info['unopened']}; links not followed: "
        f"{info['links_not_followed']}; not Markdown: {info['not_markdown']}; body over the size limit: "
        f"{info['oversize']}; changed while being read: {info['in_flight']}; could not be opened: "
        f"{info['unreadable']}",
    ]
    if info["largest"]:
        limit = rules.max_note_bytes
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


def _status(args: argparse.Namespace) -> int:
    config = paths.resolve()
    workspace = radar.resolve_workspace(config=config)
    rules = policy.load(workspace)
    provider = stores.caller()
    allowed = stores.may_read(rules, provider)
    if args.all_projects and not allowed:
        print(_refusal(rules, provider, "Nothing was read."), file=sys.stderr)
        return 3
    targets: list[stores.Store] = []
    if allowed and args.all_projects:
        targets = stores.all_project_stores(config)
    elif allowed:
        targets, warnings = stores.project_stores(
            config, workspace, rules, explicit=args.dir
        )
        for warning in warnings:
            print(f"memory: warning {warning}", file=sys.stderr)
    described = [_describe(config, store, rules) for store in targets]
    machine = _describe(config, stores.machine_store(config), rules)
    project: dict[str, Any] = {
        "available": allowed,
        "readers": list(rules.project_readers),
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
    if args.json:
        document = {
            "provider": provider,
            "project": project,
            "stores": described,
            "totals": totals,
            "machine": machine,
            "policy": {
                **dataclasses.asdict(rules),
                "project_readers": list(rules.project_readers),
            },
        }
        print(json.dumps(document, indent=1))
        return 0
    out = [f"caller: {provider}"]
    if allowed:
        out[0] += "; project notes: returned to this caller"
        for info in described:
            out += _store_lines(info, rules)
        if len(described) != 1:
            out.append(
                f"total: {totals['stores']} project store(s), {totals['notes']:,} notes, "
                f"{totals['bytes']:,} bytes, {totals['unopened']} not opened, "
                f"{totals['index_files_over_80_percent']} index file(s) over 80% of the budget"
            )
    else:
        readers = ", ".join(rules.project_readers) or "nobody"
        out.append(
            "project notes: not returned to this caller (the workspace policy "
            f"memory.project_readers allows {readers})"
        )
    out += _store_lines(machine, rules)
    shown = {
        **dataclasses.asdict(rules),
        "project_readers": ",".join(rules.project_readers) or "nobody",
    }
    out.append(
        "policy: "
        + " ".join(
            f"{key}={str(value).lower() if type(value) is bool else value}"
            for key, value in shown.items()
            if key != "dir"
        )
    )
    print("\n".join(out))
    return 0


def run(argv: Sequence[str]) -> int:
    cli = argparse.ArgumentParser(
        prog="harness memory",
        description="Find dated notes by asking. Nobody keeps the list of notes by hand.",
    )
    sub = cli.add_subparsers(dest="action", required=True)
    find = sub.add_parser(
        "find", help="a few dated pointers for words, a file or a topic"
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
    for command in (find, status):
        command.add_argument(
            "--dir", type=Path, help="the notes folder, when it is not the usual one"
        )
        command.add_argument("--json", action="store_true")
    args = cli.parse_args(argv)
    if args.dir is not None:
        args.dir = Path(os.path.abspath(args.dir))
    return _find(args, find) if args.action == "find" else _status(args)
