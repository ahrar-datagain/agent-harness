"""Who uses what was changed: every place that calls or names it, for whoever reads a repair.

Two language servers know it: ty for Python and TypeScript 7 for the screens. They say what a file defines and where, who uses it,
and what a name means. Ours is only what they don't have: the two commits as files for them, which of the names the difference has
changed, and an answer by places. What else was tried, and why it became these two, stands in docs/reach.md.

Everything is read from commits and written into a folder that goes away afterwards. Nothing of the project is run. What nobody
could look for is always said, so that an empty list means that nobody uses it."""

import re
import tempfile
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

import ty

from harness_core import paths, reach, routes, seams, typescript
from harness_core.language_server import Server, Spot, Symbol, Where, is_python, lay_out

SHOWN: Final = 20
"""So many certain users of one changed thing are shown."""
UNSURE: Final = 5
"""And so many places of which nobody knows what the name means there."""
UNSEEN: Final = (
    "what is called by a name that is put together only while the program runs, or that stands in a text, SQL, settings, templates or "
    "another repository",
    "a screen that puts an address together from parts: `git grep` finds only one that is written in one piece",
    "who gets it handed on: whoever stores it in a list or gives it to a function calls it under another name",
    "what pytest hands to a test by the name of a parameter",
)

CHANGED: Final = "changed"
NEW: Final = "new"
GONE: Final = "no longer there"
MOVED: Final = "its file has another name now"
UNMADE: Final = "no longer there, and these use the class"
TOP: Final = "at the top of the file"
PASSES: Final = "only passes it on, or takes it and doesn't use it"
NO_TYPESCRIPT: Final = (
    "TypeScript 7 is not on this machine, so nobody looked for the users of what was changed in TypeScript and JavaScript. Each "
    "installation of the harness brings it along. To try that again: ~/.local/bin/harness skills install"
)
TOO_MANY: Final = 200
"""A name that stands at more places behind a dot is not asked at each of them."""


class User(NamedTuple):
    path: str
    name: str
    """The place, or `TOP`."""
    lines: tuple[int, ...]
    sure: bool
    how: str
    """What else is to be said."""
    changed: bool
    """It was changed in the same work, so whoever reads that sees it anyway."""
    addresses: tuple[str, ...]


class Part(NamedTuple):
    """Something that was changed, with its users. Those that were not changed themselves come first. Of what is gone these are the
    ones that still name it."""

    path: str
    name: str
    line: int
    state: str
    addresses: tuple[str, ...]
    users: list[User]
    unasked: int
    """So many places have the name behind a dot, too many to ask at each what it means there."""
    looked: bool
    """Without it nobody looked for users."""


class Users(NamedTuple):
    base: str
    tip: str
    commits: int
    files: int
    parts: list[Part]
    no_longer: list[str]
    """Addresses of the server that were there before."""
    pattern: str
    """For `git grep -E` in the repository of the screens: who asks the changed addresses."""
    not_looked: str
    """Why nobody looked for the users of some."""


class _Target(NamedTuple):
    path: str
    name: str


class _Sought(NamedTuple):
    """How a target is called for people, what became of it, and where it is given its name."""

    name: str
    state: str
    spots: tuple[Spot, ...]


type _Uses = dict[_Target, set[Where]]


def _typescript() -> list[str]:
    there = typescript.program(paths.resolve())
    return [str(there), "--lsp", "--stdio"] if there else []


# What was changed


def _innermost(some: Sequence[Symbol], line: int, bare: Sequence[str]) -> set[str]:
    """Several can stand on one line, and then nobody knows which of them it was."""
    around = [one.name for one in some if one.lines[0] <= line <= one.lines[1]]
    inner = {one for one in around if not any(other.startswith(one + ".") for other in around)}  # fmt: skip
    if not bare[line - 1].strip():
        # Between the members of a class an empty line or a remark is no change of the class.
        inner -= {one for one in inner if any(other.name.startswith(one + ".") for other in some)}  # fmt: skip
    return inner


def _sought(path: str, sides: reach.Sides, old: Sequence[Symbol], new: Sequence[Symbol], was: str, text: str) -> dict[_Target, _Sought]:  # fmt: skip
    """What was changed in a file. A changed line belongs to the innermost symbol around it. What is gone is sought under the name
    that its file had."""
    now, before = defaultdict[str, list[Symbol]](list), defaultdict[str, list[Symbol]](list)  # fmt: skip
    for one in new:
        now[one.name].append(one)
    for one in old:
        before[one.name].append(one)
    bare, bare_was = (reach.bare(path, one).split("\n") for one in (text, was))
    touched: set[str] = set()
    for (a, b), (c, d) in sides.hunks:
        # Where lines are only gone, it is the symbol that had them.
        some, lines, first, last = (new, bare, c, d) if d >= c else (old, bare_was, a, b)  # fmt: skip
        touched |= {name for n in range(first, min(last, len(lines)) + 1) for name in _innermost(some, n, lines)}  # fmt: skip
    found: dict[_Target, _Sought] = {}

    def add(name: str, state: str) -> None:
        holder, _, last = name.rpartition(".")
        there = state not in (GONE, MOVED)
        target, some = _Target(path if there else sides.was, name), (now if there else before)[name]  # fmt: skip
        if holder and (last == "constructor" or last.startswith("__") and last.endswith("__")):  # fmt: skip
            # Whoever makes an object calls it, and nobody else does by this name.
            target, some = _Target(path, holder), now[holder]
            state = state if there else UNMADE
        if target not in found or found[target].state == CHANGED != state:
            found[target] = _Sought(name, state, tuple(one.spot for one in some))

    for name in {**now, **before}:
        holder = name.rpartition(".")[0]
        # What a new class has is new with it, and what a class had that is gone went with it.
        if holder and not (now[holder] and before[holder]):
            continue
        if not before[name] or not now[name]:
            add(name, NEW if now[name] else GONE)
            # Whoever makes an object may have to give one value more, or one less.
            if holder and (now[name] or before[name])[0].value:
                add(holder, CHANGED)
        else:
            if name in touched:
                add(name, CHANGED)
            if sides.was != path and not holder:
                add(name, MOVED)
    return found


# Who uses it

_IMPORTS: Final = re.compile(
    r"^[ \t]*(?:from[ \t]+[\w.]+[ \t]+import[ \t]*(\([^)]*\)|(?:[^\n\\]|\\\n)+)|import[ \t]+(?:[^\n\\]|\\\n)+)",
    re.M,
)
_SCRIPT_IMPORTS: Final = re.compile(
    r"^(?:import|export)\b[^;=()]*?\bfrom\b|^export\s*(?:type\s*)?\{[^}]*\}|^export\s+default\s+[\w$]+[ \t]*;?[ \t]*$",
    re.M,
)
_TAKEN: Final = re.compile(r"(\w+)(?:\s+as\s+(\w+))?")


class _File:
    def __init__(self, path: str, text: str) -> None:
        self.path, self.text = path, text
        self.at = sorted((a, b, place.name) for place, some in reach.read(path, text).places for a, b in some)  # fmt: skip
        self.bare = reach.bare(path, text)
        self.begins = [0, *(one.end() for one in re.finditer("\n", text))]
        rule = _IMPORTS if is_python(path) else _SCRIPT_IMPORTS
        self.imports = {n for one in rule.finditer(self.bare) for n in range(self.line(one.start()), self.line(one.end()) + 1)}  # fmt: skip
        """The lines of each import, also of one inside a function."""

    def line(self, sign: int) -> int:
        return bisect_right(self.begins, sign)

    def place(self, line: int) -> str:
        n = bisect_right(self.at, line, key=lambda one: one[0]) - 1
        return self.at[n][2] if n >= 0 and line <= self.at[n][1] else ""

    def spot(self, begin: int, end: int) -> Spot:
        line = self.line(begin)
        before = self.text[self.begins[line - 1] : begin]
        return Spot(self.path, line, len(before.encode("utf-16-le", "replace")) // 2, self.text[begin:end])  # fmt: skip

    def spots(self, name: str, before: str = r"(?<![\w$])") -> list[Spot]:
        """Where the program itself says this name, and no remark or sentence."""
        asked = re.compile(rf"{before}({re.escape(name)})(?![\w$])")
        return [self.spot(*one.span(1)) for one in asked.finditer(self.bare)]


class _Files(dict[str, _File]):
    """Each file is read once, and only if somebody asks for it."""

    def __init__(self, texts: Mapping[str, str]) -> None:
        self.texts = texts

    def __missing__(self, path: str) -> _File:
        self[path] = _File(path, self.texts[path])
        return self[path]


def _items(files: _Files, names: Iterable[str]) -> dict[str, list[tuple[Spot, Spot | None]]]:  # fmt: skip
    """Where one of these is imported in Python, and what it is called from there on."""
    found: dict[str, list[tuple[Spot, Spot | None]]] = {name: [] for name in names}
    asked = re.compile("|".join(map(re.escape, sorted(found))))
    for path, text in files.texts.items():
        if not is_python(path) or not any(asked.search(one[0]) for one in _IMPORTS.finditer(text)):  # fmt: skip
            continue
        file = files[path]
        for some in _IMPORTS.finditer(file.bare):
            for one in _TAKEN.finditer(file.bare, *some.span(1)) if some[1] else ():
                if one[1] in found:
                    found[one[1]].append((file.spot(*one.span(1)), file.spot(*one.span(2)) if one[2] else None))  # fmt: skip
    return found


def _asked(server: Server, sought: Mapping[_Target, _Sought], files: _Files) -> _Uses:
    """All users of each. ty doesn't say who only imports a name, nor who uses it under another one that the import gave it, as in
    `from a import total as _total`. So that is asked as well."""
    each = [(one, spot) for one, said in sought.items() for spot in said.spots]
    found: _Uses = {one: set() for one in sought}
    for (one, _), some in zip(each, server.users([spot for _, spot in each], files.texts), strict=True):  # fmt: skip
        found[one].update(some)
    todo = {(one, one.name) for one in sought if "." not in one.name}
    done: set[tuple[_Target, str]] = set()
    while todo:
        done |= todo
        items = _items(files, {name for _, name in todo})
        rows = [(one, *row) for one, name in sorted(todo) for row in items[name]]
        means = server.meaning([old for _, old, _ in rows], files.texts)
        right = [row for row, some in zip(rows, means, strict=True) if {spot[:2] for spot in sought[row[0]].spots} & {*some}]  # fmt: skip
        for one, old, _ in right:
            found[one].add(old[:2])
        renamed = [(one, new) for one, _, new in right if new]
        for (one, _), some in zip(renamed, server.users([new for _, new in renamed], files.texts), strict=True):  # fmt: skip
            found[one].update(some)
        todo = {(one, new.name) for one, new in renamed} - done
    # Where it gets its name is no use of it, and neither is the place that an `export … from` has it from.
    passed = [(one, spot) for one, spot in each if spot.line in files[spot.path].imports]  # fmt: skip
    for (one, _), some in zip(passed, server.meaning([spot for _, spot in passed], files.texts), strict=True):  # fmt: skip
        found[one].difference_update(some)
    for one, spot in each:
        found[one].discard(spot[:2])
    return found


def _nobody_knows(server: Server, files: _Files, spots: Sequence[Spot]) -> list[bool]:
    """Whether the server has no meaning for what stands there. A name can lead to its own import, and then that one is asked. If
    it leads to itself, there is nothing behind it."""

    def rest(spot: Spot, some: Iterable[Where]) -> list[Where]:
        return [one for one in some if one[0] != spot.path or one[1] not in files[spot.path].imports]  # fmt: skip

    found = server.meaning(spots, files.texts)
    again: dict[int, Spot] = {}
    for n, (spot, some) in enumerate(zip(spots, found, strict=True)):
        if some and not rest(spot, some) and some[0] != spot[:2]:
            # In `from desk import desk` the last one is what is taken.
            there = [one for one in files[spot.path].spots(spot.name) if one.line == some[0][1]]  # fmt: skip
            again |= {n: one for one in there[-1:]}
    more = dict(zip(again, server.meaning([*again.values()], files.texts), strict=True))
    return [not rest(spot, more.get(n, some)) for n, (spot, some) in enumerate(zip(spots, found, strict=True))]  # fmt: skip


def _still(server: Server, files: _Files, was: _Uses, old: _Files) -> _Uses:
    """Of those that used something before it went, the ones that name it still and get nothing by it."""
    asked: list[tuple[_Target, Spot]] = []
    for one, some in was.items():
        places = {(path, old[path].place(n), n in old[path].imports) for path, n in some if path in files.texts}  # fmt: skip
        for path in sorted({path for path, _, _ in places}):
            file = files[path]
            asked += [(one, spot) for spot in file.spots(one.name.rpartition(".")[2]) if (path, file.place(spot.line), spot.line in file.imports) in places]  # fmt: skip
    found: _Uses = {one: set() for one in was}
    for (one, spot), nobody in zip(asked, _nobody_knows(server, files, [spot for _, spot in asked]), strict=True):  # fmt: skip
        if nobody:
            found[one].add(spot[:2])
    return found


def _unknown(server: Server, files: _Files, sure: _Uses) -> tuple[_Uses, dict[_Target, int]]:  # fmt: skip
    """Of what stands in a class: where its name stands behind something of which the server doesn't know what it is. And how many
    places there are if they are too many to ask."""
    names = defaultdict[str, list[_Target]](list)
    for one in sure:
        if "." in one.name:
            names[one.name.rpartition(".")[2]].append(one)
    unsure: _Uses = {}
    unasked: dict[_Target, int] = {}
    if not names:
        return unsure, unasked
    behind = re.compile(rf"\.({'|'.join(map(re.escape, sorted(names)))})(?![\w$])")
    rough = {name: list[str]() for name in names}
    for path, text in files.texts.items():
        for hit in behind.findall(text) if seams.counts(path) else ():
            rough[hit].append(path)
    for name, some in names.items():
        known = {where for one in some for where in sure[one]}
        if len(rough[name]) - len(known) > TOO_MANY:
            unasked |= dict.fromkeys(some, len(rough[name]) - len(known))
            continue
        spots = [spot for path in dict.fromkeys(rough[name]) for spot in files[path].spots(name, r"\.") if spot[:2] not in known]  # fmt: skip
        nobody = _nobody_knows(server, files, spots)
        where = {spot[:2] for spot, unknown in zip(spots, nobody, strict=True) if unknown}  # fmt: skip
        unsure |= {one: where for one in some}
    return unsure, unasked


class _Found(NamedTuple):
    sought: dict[_Target, _Sought]
    sure: _Uses
    unsure: _Uses
    unasked: dict[_Target, int]


def _find(name: str, command: Sequence[str], changed: Mapping[str, reach.Sides], texts: Mapping[str, str], old: Mapping[str, str], most: int) -> _Found:  # fmt: skip
    """All that one server knows. The texts are only those of its own language."""
    files, before = _Files(texts), _Files(old)
    with tempfile.TemporaryDirectory(prefix="harness-users-") as made:
        folder = Path(made).resolve()
        with Server(name, command, lay_out(folder, {})) as server:
            new = server.outline("new", {path: texts[path] for path in changed if path in texts})  # fmt: skip
            was = server.outline("old", {one.was: old[one.was] for one in changed.values() if one.was in old})  # fmt: skip
        sought: dict[_Target, _Sought] = {}
        for path, one in changed.items():
            sought |= _sought(path, one, was.get(one.was, ()), new.get(path, ()), old.get(one.was, ""), texts.get(path, ""))  # fmt: skip
        gone = {one: said for one, said in sought.items() if said.state in (GONE, MOVED)}  # fmt: skip
        here = {one: said for one, said in sought.items() if one not in gone}
        if not sought or most and len(here) > most:
            return _Found(sought, {}, {}, {})
        used: _Uses = {}
        if gone:
            with Server(name, command, lay_out(folder / "before", old)) as server:
                used = _asked(server, gone, before)
        with Server(name, command, lay_out(folder / "after", texts)) as server:
            sure = _asked(server, here, files) | _still(server, files, used, before)
            return _Found(sought, sure, *_unknown(server, files, sure))


# The addresses of the server

_ROUTER: Final = re.compile(
    r"\b(?:include_router|APIRouter|FastAPI|BaseSettings)\b|@\w+\.(?:get|post|put|patch|delete|api_route|websocket)\("
    r"|\.(?:get|post|put|patch|delete|use|route)\(|\b(?:GET|POST|PUT|PATCH|DELETE)\b"
)
_SIGNS: Final = re.compile(r"([.\[\]()*+?{}|^$\\])")
_VARIABLE: Final = re.compile(r"\{.*\}|\[.*\]|:.*")


def _said(row: Mapping[str, Any]) -> str:
    known = "" if row.get("mounted", True) else " (what stands before it isn't known)"
    return f"{row['method']} {row['path']}{known}"


def _addresses(repo: Path, texts: Mapping[str, str]) -> list[dict[str, Any]]:
    """Each address with its file and line."""
    code = {path: text for path, text in texts.items() if reach.is_code(path)}
    some = (
        {path: text for path, text in code.items() if is_python(path)},
        {path: text for path, text in code.items() if not is_python(path)},
    )
    found = routes.scan_routes(repo, repo_rel=repo.name, preloaded_sources={repo.name: some})  # fmt: skip
    return cast(list[dict[str, Any]], found["routes"])


def _pattern(path: str) -> str:
    """The address without what the screens mostly add in one place, and with anything where a value stands. Nothing for one that
    has no word of its own."""
    parts = [one for one in path.split("/") if one]
    while len(parts) > 1 and re.fullmatch(r"api|v\d+", parts[0]):
        parts = parts[1:]
    if all(map(_VARIABLE.fullmatch, parts)):
        return ""
    said = "/".join(
        ("[^/]+" if n < len(parts) - 1 else "")
        if _VARIABLE.fullmatch(one)
        else _SIGNS.sub(r"\\\1", one)
        for n, one in enumerate(parts)
    )
    before = "(^|[^[:alnum:]_-])" if len(parts) > 1 else "/"
    # Not `/bills.service` either, which is a file.
    ends = "[^[:alnum:]_./-]" if said.endswith("/") else "([^[:alnum:]_./-]|$)"
    return before + said + ends


# The answer


def _wanted(path: str) -> bool:
    """Programs, and what TypeScript has to know of a project."""
    name = path.rpartition("/")[2]
    return seams.counts(path) or name == "package.json" or bool(re.fullmatch(r"[tj]sconfig[\w.-]*\.json", name))  # fmt: skip


def look(repo: Path, base: str, tip: str, most: int = 0) -> Users:
    """Everything that uses what was changed between two commits. Of more than `most` changed things only the names are given."""
    repo = repo.resolve()
    base, tip, commits = reach.between(repo, base, tip)
    work = reach.changed(repo, base, tip, seams.counts)
    texts, old = (dict(reach.texts(repo, reach.programs(repo, one, _wanted))) for one in (tip, base))  # fmt: skip
    found: list[_Found] = []
    not_looked = ""
    for python in (True, False):
        changed = {path: one for path, one in work.files.items() if is_python(path) == python}  # fmt: skip
        command = [ty.find_ty_bin(), "server"] if python else _typescript()
        if changed and command:
            # A server knows only its own language, and must not be asked about another.
            here, was = ({path: text for path, text in some.items() if is_python(path) == python} for some in (texts, old))  # fmt: skip
            found.append(_find("ty" if python else "TypeScript", command, changed, here, was, most))  # fmt: skip
        elif changed:
            not_looked = NO_TYPESCRIPT
            names = {_Target(*key): _Sought(key[1], CHANGED if key in work.before else NEW, ()) for key in work.places if key[0] in changed}  # fmt: skip
            found.append(_Found(names, {}, {}, {}))
    files = _Files(texts)
    routed = any(_ROUTER.search(some.get(name, "")) for path, one in work.files.items() for some, name in ((texts, path), (old, one.was)))  # fmt: skip
    rows = _addresses(repo, texts)
    where = defaultdict[reach.Key, list[str]](list)
    named = {path for one in found for some in (one.sure, one.unsure) for lines in some.values() for path, _ in lines}  # fmt: skip
    for row in rows:
        if row["file"] in named or row["file"] in work.files:
            where[row["file"], files[row["file"]].place(row["line"])].append(_said(row))
    now = {_said(row) for row in rows}
    before = map(_said, _addresses(repo, old)) if routed else ()
    no_longer = [*dict.fromkeys(one for one in before if one not in now)]
    parts: list[Part] = []
    for some in found:
        for one, said in some.sought.items():
            users = _users(one, said.state, some, files, work, where)
            # A file that has another name now is only worth a line if somebody still looks for the old one.
            if said.state != MOVED or users:
                line = said.spots[0].line if said.spots and said.state not in (GONE, MOVED) else 0  # fmt: skip
                parts.append(Part(one.path, said.name, line, said.state, tuple(where.get((one.path, said.name), ())), users, some.unasked.get(one, 0), one in some.sure))  # fmt: skip
    # An address can hang on a call that has no name, as in `router.post("/pay", …)`.
    told = {(one.path, one.name) for one in parts}
    parts += [Part(path, name, place.line, CHANGED, tuple(where[path, name]), [], 0, True) for (path, name), place in work.places.items() if (path, name) in where and (path, name) not in told]  # fmt: skip
    # What is still named and no longer there is broken now.
    parts.sort(key=lambda one: not (one.state in (GONE, MOVED) and any(some.sure for some in one.users)))  # fmt: skip
    asked = dict.fromkeys(one.split(" ")[1] for one in (*(one for part in parts for one in part.addresses), *no_longer))  # fmt: skip
    pattern = "|".join(filter(None, map(_pattern, asked)))
    return Users(base, tip, commits, sum(map(seams.counts, texts)), parts, no_longer, pattern, not_looked)  # fmt: skip


def _users(one: _Target, state: str, some: _Found, files: _Files, work: reach.Changed, where: Mapping[reach.Key, Sequence[str]]) -> list[User]:  # fmt: skip
    found: dict[reach.Key, tuple[bool, set[int]]] = {}
    for sure, lines in ((True, some.sure.get(one, ())), (False, some.unsure.get(one, ()))):  # fmt: skip
        for path, line in lines:
            place = files[path].place(line)
            # What stands in the changed place itself is no user of it.
            if (path, place) != one:
                found.setdefault((path, place), (sure, set()))[1].add(line)
    users: list[User] = []
    for (path, place), (sure, lines) in found.items():
        # An import at the top is no use if the file has one.
        real = {n for n in lines if place or n not in files[path].imports}
        if not real and any(other[0] == path and other[1] for other in found):
            continue
        how = "" if real or state in (GONE, MOVED) else PASSES
        said = (path, place) in work.places, tuple(where.get((path, place), ()))
        users.append(User(path, place or TOP, tuple(sorted(real or lines)), sure, how, *said))  # fmt: skip
    users.sort(key=lambda user: (not user.sure, user.changed, not reach.is_code(user.path), user.path, user.lines))  # fmt: skip
    return users
