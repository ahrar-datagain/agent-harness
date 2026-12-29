import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NotRequired, TypedDict, cast

from harness_core import (
    ask,
    calm_git,
    files,
    neighbours_list,
    paths,
    screen,
    where,
    where_map,
    where_parts,
    where_says,
    where_shared,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]

FORM: Final = 1
RULE: Final = 4
"""It goes up when other files belong to a picture than before. Then each one is made anew from the one that is there, and keeps its names."""
NAMED_BY: Final = 9
"""So many files of a part the model is told."""
SUBJECTS: Final = 7
"""So many subjects of a wide part are named."""
SUBJECT: Final = 1000
"""From this number on it is a subject and no part, in the question to the model."""
WAIT_S: Final = 120.0
AT_WORK: Final = ("running", "waiting", "starting")
STILL_S: Final = 7200
"""A thread that has rested for less than this still counts as working there."""
_SYSTEM: Final = """You name the parts of a program for the person who owns it. They don't read code. A program has already grouped the files. You get for each part its most central files and a short description of each when available.
Give each part a name of two to four plain words that says what it does for the people who use the program (no file names, no technical words, no abbreviations, no two names alike, none that is taken), and one sentence of at most eighteen words that says what happens there. Say nothing that the lines don't show. If a part had a name before, keep that name as long as it still fits: people know it.
Some parts are wide. Then you also get the subjects inside them. Give each subject a name of one to three plain words, and no sentence. It must not repeat the name of its part.
Answer with JSON only: {"parts": [{"id": 0, "name": "...", "does": "..."}], "subjects": [{"id": 1000, "name": "..."}]}"""


def store(config: paths.HarnessPaths, gits: Sequence[Path]) -> Path:
    name = hashlib.sha256(b"\0".join(sorted(map(os.fsencode, gits)))).hexdigest()[:16]
    return config.state / "where" / f"{name}.json"


def _moved(repo: Path, before: str, now: str, prefix: str) -> dict[str, str]:
    """Files that have another name since: they are the same ones. A commit that is gone says nothing."""
    asked = ("diff-tree", "-r", "-M", "--diff-filter=R", "--name-status", "-z")
    with suppress(HarnessError):
        said = calm_git.look(repo, *asked, before, now).decode(errors="surrogateescape").split("\0")  # fmt: skip
        return {prefix + said[n + 1]: prefix + said[n + 2] for n in range(0, len(said) - 2, 3)}  # fmt: skip
    return {}


def descriptions(one: where.Map, *, note: bool = False) -> dict[str, str]:
    wanted = {(p, ""): names for p, names in one.db.execute("SELECT path, exports FROM files ORDER BY path") if not where.COPIED.search(p)}  # fmt: skip
    known = where_says.lookup(one.sentences, wanted, note=note)
    if not note:
        return {p: known.get((p, ""), "") for p, _ in wanted}
    return {p: known.get((p, "")) or (screen.line("Defines " + ", ".join(json.loads(names)) + ".", 100) if names != "{}" else "") for (p, _), names in wanted.items()}  # fmt: skip


def _graph(maps: Sequence[tuple[str, where.Map]]) -> tuple[dict[str, int], dict[str, str], where_parts.Links]:  # fmt: skip
    """Each file with its lines and what it says of itself, and how much each uses another one. Two repositories hang together by
    the names that one of them defines and the other one has."""
    size: dict[str, int] = {}
    says: dict[str, str] = {}
    links: where_parts.Links = {}
    named: list[tuple[str, dict[str, list[str]], dict[str, list[str]]]] = []
    for prefix, one in maps:
        for path, lines in one.db.execute("SELECT path, lines FROM files"):
            if not where.COPIED.search(path):
                size[prefix + path] = lines
        says.update({prefix + p: line for p, line in descriptions(one).items()})
        links |= {(prefix + a, prefix + b): much for (a, b), much in where_map.between_files(one.db).items()}  # fmt: skip
        if len(maps) > 1:
            named.append((prefix, *where_map.known(one.db)))
    for prefix, _, uses in named:
        for other, defines, _ in named:
            for name in uses.keys() & defines.keys() if other != prefix else ():
                for a in uses[name]:
                    for b in defines[name]:
                        key = prefix + a, other + b
                        links[key] = links.get(key, 0.0) + 1 / len(uses[name])
    return size, says, {(a, b): much for (a, b), much in links.items() if a in size and b in size}  # fmt: skip


class Subject(TypedDict):
    """One of those that a wide part consists of."""

    name: str
    """Empty as long as no model has given it one. A folder says too little here."""
    named: list[str]
    """Its files when it got its name."""
    files: list[str]
    main_files: list[str]


class Part(TypedDict):
    """One part as it is kept."""

    id: int
    name: str
    does: str
    """Empty as long as only its folder gives it a name."""
    named: list[str]
    """Its files when it got its name. None: it needs one."""
    files: list[str]
    lines: int
    main_files: list[str]
    within: NotRequired[list[Subject]]
    """What a wide one consists of, the largest first."""


def _folder_name(some: Sequence[str], taken: Collection[str]) -> str:
    """What a part is called as long as no model has named it."""
    folders = Counter(file.rpartition("/")[0].rpartition("/")[2] for file in some)
    first = screen.name(some[0].rpartition("/")[2].partition(".")[0])
    name = screen.name(folders.most_common(1)[0][0]) or first
    return name if name not in taken else f"{name}, {first} and others"


def _ask(project: str, parts: Sequence[Part], says: Mapping[str, str]) -> Row:
    """Ask once for all parts and subjects that need a name. What the model gets: the names of files and what these say of themselves."""
    needs = [part for part in parts if not part["named"]]
    inside = [(part, one) for part in parts for one in part.get("within", ()) if not one["named"]]  # fmt: skip
    count = len(needs) + len(inside)
    needs = [
        part
        for part in needs
        if all(says.get(p) for p in part["main_files"][:NAMED_BY])
    ]
    inside = [
        (part, one)
        for part, one in inside
        if all(says.get(p) for p in one["main_files"][:NAMED_BY])
    ]
    left = count - len(needs) - len(inside)
    pending = {"why_not": where_says.WAITING, "waiting": left} if left else {}
    if not needs and not inside:
        return pending
    taken = [part["name"] for part in parts if part["named"]]
    said = [f"The program is called {screen.line(project, 80)}."]
    said += [f"Taken: {', '.join(taken)}."] if taken else []

    def lines(some: Sequence[str]) -> list[str]:
        return [f"- {screen.name(file)}: {screen.line(says[file], 170)}" for file in some]  # fmt: skip

    for part in needs:
        before = f", called {part['name']!r} until now" if part["does"] else ""
        head = f"Part {part['id']} ({len(part['files'])} files{before}):"
        said.append("\n".join([head, *lines(part["main_files"][:NAMED_BY])]))
    for n, (part, one) in enumerate(inside, SUBJECT):
        called = f" ({part['name']})" if part["named"] else ""
        head = f"Subject {n} inside part {part['id']}{called}, {len(one['files'])} files:"  # fmt: skip
        said.append("\n".join([head, *lines(one["main_files"][:NAMED_BY])]))
    reply = where_says.question(_SYSTEM, "\n\n".join(said), limit_s=60)
    why, rows = reply.why, dict[int, tuple[str, str]]()
    try:
        for row in (reply.answer or {}).get("parts", []):
            rows[int(row["id"])] = screen.line(row["name"], 60), screen.line(row["does"], 200)  # fmt: skip
        for row in (reply.answer or {}).get("subjects", []):
            rows[int(row["id"])] = screen.line(row["name"], 40), ""
    except KeyError, TypeError, ValueError:
        rows, why = {}, ask.BROKEN
    used = {name.lower() for name in taken}
    for part in needs:
        name, does = rows.get(part["id"], ("", ""))
        if name and does and name.lower() not in used:
            used.add(name.lower())
            part.update({"name": name, "does": does, "named": part["files"]})
    for n, (_, one) in enumerate(inside, SUBJECT):
        if name := rows.get(n, ("", ""))[0]:
            one.update({"name": name, "named": one["files"]})
    return {**pending, "why_not": why or pending.get("why_not",""), "tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out, "seconds": reply.seconds}  # fmt: skip


def _within(near: where_parts.Around, size: Mapping[str, int], some: Collection[str], was: Sequence[Subject]) -> list[Subject]:  # fmt: skip
    """The largest subjects of a part, each with the name that it had."""
    found = where_parts.subjects(near, size, some)[:SUBJECTS]
    old = where_parts.match({n: {*one["files"]} for n, one in enumerate(was)}, found, len(was))  # fmt: skip
    of = {min(files): n for n, files in old.items()}
    its: list[Subject] = []
    for files_ in found:
        n = of[min(files_)]
        before = was[n] if n < len(was) else None
        if before and where_parts.other([file for file in before["named"] if file in size], files_) > where_parts.THIRD:  # fmt: skip
            before = None
        hangs = {file: sum(much for other, much in near[file].items() if other in files_) for file in files_}  # fmt: skip
        its.append(
            Subject(
                name=before["name"] if before else "",
                named=before["named"] if before else [],
                files=sorted(files_),
                main_files=sorted(files_, key=lambda file: (-hangs[file], file))[
                    :NAMED_BY
                ],
            )
        )
    return its


def _again(kept: Row, repos: Mapping[str, tuple[Path, str]], near: where_parts.Around, size: Mapping[str, int]) -> tuple[where_parts.Parts, dict[int, Part]]:  # fmt: skip
    """The parts of this commit, begun from those that are kept, and what each of these was called."""
    moved: dict[str, str] = {}
    for prefix, (repo, now) in repos.items():
        if (before := kept["commits"].get(prefix)) and before != now:
            moved |= _moved(repo, before, now, prefix)

    def renamed(some: Sequence[str]) -> list[str]:
        return sorted({moved.get(file, file) for file in some})

    old: dict[int, Part] = {}
    for part in cast(list[Part], kept["parts"]):
        old[part["id"]] = {**part, "files": renamed(part["files"]), "named": renamed(part["named"])}  # fmt: skip
    parts = {n: {*part["files"]} for n, part in old.items()}
    parts = where_parts.go_on(near, size, parts, kept["next"])
    for n, part in old.items():
        if n in parts and where_parts.other(part["named"], parts[n]) > where_parts.THIRD:  # fmt: skip
            part["named"] = []
    return parts, old


def _make(project: str, kept: Row, maps: Sequence[tuple[str, where.Map]], made: float, *, busy: bool = False) -> Row:  # fmt: skip
    """A number is never given twice, also if its part is gone (`next`)."""
    size, says, links = _graph(maps)
    if not size:
        raise where.NoAnswer("where_no_code", others="")
    near = where_parts.around(links, size)
    repos = {prefix: (one.repo, one.commit) for prefix, one in maps}
    if kept:
        found, old = _again(kept, repos, near, size)
    else:
        found, old = dict(enumerate(where_parts.group(near, size))), dict[int, Part]()
        where_parts.settle(near, found)
    of = {file: n for n, some in found.items() for file in some}
    inner, between = defaultdict[str, float](float), defaultdict[tuple[int, int], float](float)  # fmt: skip
    for (a, b), much in links.items():
        if a not in of or b not in of:
            continue
        if of[a] != of[b]:
            between[of[a], of[b]] += much
        else:
            inner[a] += much
            inner[b] += much
    parts: list[Part] = []
    wide = where_parts.WIDE * sum(size.values())
    for n, some in sorted(found.items()):
        was = old.get(n)
        parts.append(
            Part(
                id=n,
                name=was["name"] if was else "",
                does=was["does"] if was else "",
                named=was["named"] if was else [],
                files=sorted(some),
                lines=sum(size[file] for file in some),
                main_files=sorted(some, key=lambda file: (-inner[file], file))[
                    :NAMED_BY
                ],
            )
        )
        if parts[-1]["lines"] > wide:
            before = was.get("within", []) if was else []
            parts[-1]["within"] = _within(near, size, some, before)
    named = {} if busy else _ask(project, parts, says)
    for part in parts:
        if not part["name"]:
            part["name"] = _folder_name(part["main_files"], [one["name"] for one in parts])  # fmt: skip
    uses = sorted(between.items(), key=lambda row: (-row[1], row[0]))
    return {
        **{"form": FORM, "rule": RULE, "project": project, "made": int(made), "commits": {prefix: commit for prefix, (_, commit) in repos.items()}},
        "next": max([kept.get("next", 0), *(n + 1 for n in found)]),
        **{"files": len(size), "lines": sum(size.values()), "alone": len(size) - len(of)},
        **{"parts": parts, "named": named},
        "links": [{"from": a, "to": b, "weight": round(much)} for (a, b), much in uses if much >= 1],
    }  # fmt: skip


def picture(
    root: Path, here: where_shared.Program, wait_s: float, idle: bool = False
) -> Row:
    """The named parts at precisely the commits that will also be used for the ways."""
    around = [(repo, git) for repo, git, _ in here.repos.values()]
    old = store(paths.resolve(), [git for _, git in around])

    def make(before: Row, busy: bool) -> Row:
        prefixes = before.get("prefixes", here.prefixes)
        with where.of_the_line(
            root, wait_s, idle, pinned=here.ordered(prefixes)
        ) as maps:
            if (
                where_shared.unfinished(before)
                and here.matches(before)
                and before["form"] == FORM
                and before["rule"] == RULE
            ):
                if busy:
                    return before
                says = {
                    prefix + path: said
                    for prefix, one in zip(prefixes.values(), maps, strict=True)
                    for path, said in descriptions(one).items()
                }
                return {
                    **before,
                    "named": _ask(before["project"], before["parts"], says),
                    "made": int(time.time()),
                }
            return _make(
                before.get("project", _project(around)),
                before,
                list(zip(prefixes.values(), maps, strict=True)),
                time.time(),
                busy=busy,
            )

    return where_shared.keep(here, "parts", old, make, wait_s)


def _picture(
    root: Path, wait_s: float, idle: bool = False
) -> tuple[Row, dict[str, tuple[Path, str]]]:
    here = where_shared.program(root)
    kept = picture(root, here, wait_s, idle)
    return kept, {
        prefix: (here.repos[first][0], kept["commits"][prefix])
        for first, prefix in kept["prefixes"].items()
    }


def kept(root: Path, wait_s: float) -> Row:
    """The parts alone, without their week, for a process that takes only what is idle."""
    return _picture(root, wait_s, idle=True)[0]


def _project(around: Sequence[tuple[Path, Path]]) -> str:
    """The name of its folder, the same from each worktree."""
    homes = [git.parent if git.name == ".git" else git for _, git in around]
    return homes[0].name if len(homes) == 1 else homes[0].parent.name


def kept_at(root: Path, ending: str) -> Path:
    """Where something else is kept that belongs to this picture."""
    config = paths.resolve()
    at = store(config, [git for _, git in where.repositories(root)])
    files.ensure_private_dir(at.parent, base=config.state)
    return at.with_suffix(ending)


def _week(
    repo: Path, commit: str, prefix: str, of: Mapping[str, int]
) -> dict[int, Row]:
    """What was changed in each part in the last seven days, and what the largest changes say."""
    raw = calm_git.look(repo, "log", "--since=7.days", "--no-merges", "--no-renames", "--numstat", "-z", "--format=%x01%ct%x02%s%x02", commit)  # fmt: skip
    found: dict[int, Row] = {}
    says: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for block in raw.decode(errors="replace").split("\x01")[1:]:
        when, said, rows = [*block.split("\x02"), "", ""][:3]
        here = Counter[int]()
        for row in rows.strip("\0\n").split("\0"):
            more, _, rest = row.strip("\n").partition("\t")
            less, _, path = rest.partition("\t")
            if more.isdigit() and (part := of.get(prefix + path)) is not None:
                here[part] += int(more) + int(less)
        for part, lines in here.items():
            row = found.setdefault(part, {"commits": 0, "lines": 0, "last": 0})
            row |= {"commits": row["commits"] + 1, "lines": row["lines"] + lines, "last": max(row["last"], int(when))}  # fmt: skip
            says[part].append((lines, said))
    for part, rows in says.items():
        found[part]["says"] = [screen.line(said, 200) for _, said in sorted(rows, reverse=True)[:3]]  # fmt: skip
    return found


def subjects(part: Part) -> list[str]:
    """What a wide part consists of, in words."""
    return [one["name"] for one in part.get("within", ()) if one["name"]]


def parts(root: Path, wait_s: float = WAIT_S) -> Row:
    """The program that this folder belongs to, for a picture: its parts, what they use of each other, and their week."""
    kept, repos = _picture(root, wait_s)
    of = {file: part["id"] for part in kept["parts"] for file in part["files"]}
    week: dict[int, Row] = {}
    for prefix, (repo, commit) in repos.items():
        for part, row in _week(repo, commit, prefix, of).items():
            if was := week.get(part):
                row = {"commits": was["commits"] + row["commits"], "lines": was["lines"] + row["lines"], "last": max(was["last"], row["last"]), "says": (was["says"] + row["says"])[:3]}  # fmt: skip
            week[part] = row
    shown = [
        {
            **{key: part[key] for key in ("id", "name", "does", "lines")},
            **{
                "files": len(part["files"]),
                "main_files": part["main_files"][:6],
                "within": subjects(part),
                "week": week.get(part["id"], {}),
            },
        }
        for part in kept["parts"]
    ]
    return {
        **({"busy": True} if kept.get("busy") else {}),
        **{
            key: kept[key]
            for key in (
                "project",
                "made",
                "commits",
                "files",
                "lines",
                "alone",
                "links",
                "named",
            )
        },  # fmt: skip
        **{
            "commit": "+".join(commit[:9] for commit in kept["commits"].values()),
            "parts": shown,
        },  # fmt: skip
    }


def working(root: Path, wait_s: float = WAIT_S) -> list[Row]:
    """Who is at work here now, and in which parts, the one with most files first. It's the list of `harness radar threads`. A
    repository goes by its name in that list, and here by its folder."""
    kept, repos = _picture(root, wait_s)
    of = {file: part["id"] for part in kept["parts"] for file in part["files"]}
    now = time.time()
    found: list[Row] = []
    for row in neighbours_list.listing(paths.resolve().state, root, now)["threads"]:
        if row["state"] not in AT_WORK and now - row["last"] > STILL_S:
            continue
        all_ = [(prefix if row["changes"].keys() - {""} and len(repos) > 1 else "", path) for name, some in row["changes"].items() for prefix, (repo, _) in repos.items() if len(repos) == 1 or repo.name == name for path in some]  # fmt: skip
        at = Counter(of[prefix + path] for prefix, path in all_ if prefix + path in of)
        found.append(
            {
                **{
                    key: row[key]
                    for key in ("title", "state", "last", "machine", "ticket", "link")
                },  # fmt: skip
                **{"parts": [part for part, _ in at.most_common()], "files": len(all_)},
            }
        )
    return sorted(found, key=lambda row: -row["last"])
