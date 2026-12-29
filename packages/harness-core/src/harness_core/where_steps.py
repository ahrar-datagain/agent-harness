"""The steps of a program: every place where somebody or something comes in, what it does with data, and who hands on to whom.

A page, a route, a command, a job, an event or a call from outside is a step. What it does is gathered along the sure links of the map
(`where_map.SURE`), and ends where another step begins. What nearly every step goes through, such as the look at who has signed in, says
nothing about any of them and weighs little. Nothing is guessed: a link that isn't sure is none."""

import json
import math
import re
import sqlite3
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import reach, routes, where, where_facts, where_map, where_says
from harness_core.where_facts import CHANGES, MAKES, READS, REMOVES

PAGE, ROUTE, COMMAND, JOB, EVENT, CALL = "page", "route", "command", "job", "event", "call"  # fmt: skip
DEEP: Final = 14
"""So many calls behind each other are followed."""
LEAST: Final = 0.12
"""What weighs less than this isn't named: nearly every step does it."""
_ROWS: Final = 4
"""A table with so many names and functions gives out commands or events."""
_SETTINGS: Final = re.compile(r"(?:^|/)(?:pyproject\.toml|package\.json)$")
_WORKS: Final = re.compile(r"(?:^|[/_.-])(?:workers?|jobs?|cron|tasks?|scheduler?|sweep\w*|daemon)(?:[/_.-]|$)", re.I)  # fmt: skip
_HELPS: Final = re.compile(r"(?:^|/)(?:scripts?|tools?|docs?|examples?|bench\w*|demos?|migrations?|alembic|deploy|probes?|design|ways|\.\w+|e2e|qa|testing)/|(?:^|[/_.-])(?:tests?|seed|fixtures?|mocks?|bench)[_.-][^/]*$|[_.-](?:tests?|seed|fixtures?|mocks?|bench)\.\w+$", re.I)  # fmt: skip
"""What is there for those who build the program."""
_BY_HAND: Final = re.compile(r"(?:^|/)(?:scripts?|tools?)/[^/]+$", re.I)
"""A program that somebody starts by hand. It counts if it makes something in more than one place of the data."""
_LIBRARY: Final = 3
"""With fewer doors than this it is a library, and what it gives to others are its doors."""


class Step(NamedTuple):
    key: str
    """The same from commit to commit: how somebody comes in, and by which name."""
    kind: str
    label: str
    """What the code calls it: `POST /bills`, `harness desk`."""
    path: str
    name: str
    does: dict[str, dict[str, float]]
    """What it reads, makes, changes and removes, and how much that says about it."""
    by: dict[tuple[str, str], tuple[str, int]]
    """The repository prefix and place where each of these is done."""
    outside: tuple[str, ...]
    reached: dict[str, float]
    """All places that it goes through, as `file:name`, and how much each says about it."""
    says: str


class Link(NamedTuple):
    a: str
    b: str
    by: str
    """The data that is handed on, `call`, or `INSIDE`."""


INSIDE: Final = "inside"
"""One command uses the code of another one. That doesn't say which of them comes first."""


class Program(NamedTuple):
    db: sqlite3.Connection
    places: dict[int, tuple[str, str, int, int, str]]
    """File, name, first and last line, and the key for its description."""
    to: dict[int, list[int]]
    users: Counter[int]
    facts: dict[int, list[tuple[str, str, str]]]
    named: dict[str, list[int]]


def load(db: sqlite3.Connection) -> Program:
    """All that is needed of a map, in a few questions. What lies in a hidden folder is none of the program here either (`where.COPIED`): a
    copy of it would have the same doors once more. `can("publish")` calls nothing, though the file brings in a function of that
    name, and a list of what a file gives to others does nothing itself. A name of very many places is sure as well if the code
    says whose it is: `improve.look()`. So is one that is too short to be looked for anywhere else, or that stands in a text:
    `creds.put()`, `getattr(queue, "send_again")`."""
    files = {-i: (path, lines, names) for i, path, lines, names in db.execute("SELECT id, path, lines, exports FROM files") if not where.COPIED.search(path)}  # fmt: skip
    places = {i: (files[-file][0], name, a, b, source) for i, file, name, a, b, source in db.execute("SELECT id, file, name, a, b, source FROM places") if -file in files}  # fmt: skip
    to: dict[int, list[int]] = defaultdict(list)
    users = Counter[int]()
    for a, b in db.execute(
        "SELECT a.id, b.id FROM places b JOIN names n ON n.id = b.last AND n.defined BETWEEN 1 AND 40 CROSS JOIN uses u ON u.name = n.id"
        f" CROSS JOIN places a ON a.id = u.place WHERE a.id <> b.id AND {where_map.SURE}"
        " AND NOT EXISTS(SELECT 1 FROM weak w WHERE w.place = a.id AND w.name = n.id)"
    ):
        if a in places and b in places and places[a][1] != "__all__":
            to[a].append(b)
            users[b] += 1
    for a, b in db.execute(
        "SELECT x.place, b.id FROM through x JOIN names n ON n.id = x.name AND (n.defined > 40 OR NOT EXISTS(SELECT 1 FROM uses u WHERE u.name = n.id AND u.place = x.place)) JOIN files f ON f.module = x.of JOIN places b ON b.file = f.id AND b.last = n.id"
        " WHERE x.place <> b.id AND b.name NOT LIKE '%.%'"
    ):
        if a in places and b in places:
            to[a].append(b)
            users[b] += 1
    facts: dict[int, list[tuple[str, str, str]]] = defaultdict(list)
    for place, what, name, more in db.execute("SELECT place, what, name, more FROM does"):  # fmt: skip
        if place in places or place in files:
            facts[place].append((what, name, more))
    named: dict[str, list[int]] = defaultdict(list)
    for i, (_, name, *_) in places.items():
        named[name.rpartition(".")[2]].append(i)
    _started(db, files, places, to, facts, named)
    return Program(db, places, to, users, facts, named)


def _started(db: sqlite3.Connection, files: Mapping[int, tuple[str, int, str]], places: dict[int, tuple[str, str, int, int, str]], to: dict[int, list[int]], facts: Mapping[int, list[tuple[str, str, str]]], named: Mapping[str, list[int]]) -> None:  # fmt: skip
    """The code of a file outside its functions is a place here too, with the number of the file and a minus. What it calls stands in the
    same file, or in the one that it brings the name in from."""
    mine = [i for i in facts if i < 0]
    brings: dict[int, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for file, name, of in db.execute("SELECT b.file, n.name, m.name FROM brings b JOIN names n ON n.id = b.name JOIN names m ON m.id = b.of"):  # fmt: skip
        brings[-file][name].add(of)
    for i in mine:
        path, lines, says = files[i]
        places[i] = (path, "", 1, lines, says)
        for what, name, more in facts[i]:
            word = name if what == where_facts.STARTS else more.partition(">")[2]
            of = brings[i].get(word, ())
            to[i] += [j for j in named.get(word, ()) if places[j][0] == path or reach.module(places[j][0]) in of]  # fmt: skip


def _data(program: Program) -> dict[int, list[tuple[str, str]]]:
    """What each place itself does with data: a class goes by its table, and a file by the name that its place gives it."""
    table: dict[str, str] = {}
    for i, some in program.facts.items():
        for what, name, _ in some:
            if what == where_facts.IS:
                table.setdefault(program.places[i][1].rpartition(".")[2], name)
    gives = {i: name for i, some in program.facts.items() for what, name, _ in some if what == where_facts.GIVES}  # fmt: skip
    known = {name for some in program.facts.values() for what, name, _ in some if what in (MAKES, CHANGES, where_facts.IS)} - {""}  # fmt: skip
    found: dict[int, list[tuple[str, str]]] = {}
    for i, some in program.facts.items():
        rows: list[tuple[str, str]] = []
        for what, name, _ in some:
            if what in (MAKES, CHANGES, REMOVES, READS):
                if name[:1] == "@":
                    name = next((gives[j] for j in program.to.get(i, ()) if j in gives and program.places[j][1].rpartition(".")[2] == name[1:]), "")  # fmt: skip
                name = table.get(name[1:], "") if name[:1] == "=" else name
                if name and (what != READS or name in known or len(known) < 5):
                    rows.append((what, name))
        found[i] = rows
    _files(program, found)
    return {i: rows for i, rows in found.items() if rows}


_NO_FILE: Final = re.compile(r"^[^\w.]|[^\w./ -]|^(?:\.git|\.local|\.config|\.cache|\.new|\.tmp|\.venv|\.env|Library|Applications|Documents|environ|cmdline|bin|lib|src|tmp|home|proc|fd|stat|lock|usr|etc|dev|node_modules|index)$|(?:^|/)bin/|\.(?:py|ts|js|sh|lock|tmp)$")  # fmt: skip


def _files(program: Program, found: dict[int, list[tuple[str, str]]]) -> None:
    """One place often knows where a file lies, and those that use it write or read it."""
    puts, gets, of = set[int](), set[int](), dict[int, list[str]]()
    for i, some in program.facts.items():
        names = [name.split("/")[0] if "/" in name else name for what, name, _ in some if what == where_facts.PATH]  # fmt: skip
        names = [name for name in names if not _NO_FILE.search(name)]
        if names:
            of[i] = sorted(set(names))
        for what, _, _ in some:
            if what == where_facts.PUTS:
                puts.add(i)
            elif what == where_facts.GETS:
                gets.add(i)
    for i in puts | gets:
        near = [i, *(j for j in program.to.get(i, ()) if j in of and j not in puts and j not in gets)]  # fmt: skip
        for j in near:
            for name in of.get(j, ()):
                rows = found.setdefault(i, [])
                rows += [(MAKES, name)] * (i in puts) + [(READS, name)] * (i in gets)


class _Door(NamedTuple):
    kind: str
    label: str
    place: int


def _at(program: Program) -> dict[str, list[int]]:
    found: dict[str, list[int]] = defaultdict(list)
    for i, (path, *_) in program.places.items():
        found[path].append(i)
    return found


def _goes(program: Program, i: int, said: str) -> int | None:
    """The function that a name in place `i` stands for."""
    module, _, word = said.rpartition(".")
    here = program.places[i][0]
    some = [j for j in program.named.get(word, ()) if program.places[j][1] == word or not module]  # fmt: skip
    if module:
        end = "/" + module.replace(".", "/")
        some = [j for j in some if ("/" + program.places[j][0]).rpartition(".")[0].removesuffix("/__init__").endswith(end)]  # fmt: skip
        return some[0] if len(some) == 1 else None
    linked = {*program.to.get(i, ())}
    some = [j for j in some if j in linked or program.places[j][0] == here]
    return some[0] if some else None


def _web(program: Program, repo: Path, commit: str) -> list[_Door]:
    """Routes and pages, as `routes` finds them."""
    around = _at(program)
    doors: list[_Door] = []
    sources = routes.load_repo_sources_at_ref(repo, commit)
    clean = [
        {path: reach.uncommented(path, text) for path, text in some.items()}
        for some in sources
    ]
    for one in routes.scan_routes(
        repo, preloaded_sources={repo.name: (clean[0], clean[1])}
    )["routes"]:
        some = around.get(one["file"], ())
        page = one["method"] == "PAGE"
        hits = [i for i in some if program.places[i][1] == one["handler"]]
        hits = hits or [i for i in some if program.places[i][2] <= one["line"] <= program.places[i][3]]  # fmt: skip
        hits = hits or [i for i in some if program.places[i][1] in ("default", one["method"])]  # fmt: skip
        if hits:
            label = one["path"] if page else f"{one['method']} {one['path']}"
            doors.append(_Door(PAGE if page else ROUTE, label, hits[0]))
    return doors


def _programs(program: Program, repo: Path, commit: str) -> list[tuple[str, int]]:
    """What is installed as a command, by the settings of the packages."""
    found: list[tuple[str, int]] = []
    around = _at(program)
    for path, text in reach.texts(repo, reach.programs(repo, commit, lambda path: bool(_SETTINGS.search(path)))):  # fmt: skip
        folder = path.rpartition("/")[0]
        with suppress(ValueError, AttributeError, TypeError):
            if path.endswith(".toml"):
                scripts = tomllib.loads(text).get("project", {}).get("scripts", {})
                for name, said in scripts.items():
                    module, _, word = said.partition(":")
                    end = module.replace(".", "/")
                    found += [(name, i) for i in program.named.get(word, ()) if program.places[i][0].removesuffix(".py").removesuffix("/__init__").endswith(end)][:1]  # fmt: skip
            else:
                said = json.loads(text)
                programs = said.get("bin", {})
                programs = {said.get("name", "").rpartition("/")[2]: programs} if isinstance(programs, str) else programs  # fmt: skip
                for name, at in programs.items():
                    stem = at.rpartition("/")[2].partition(".")[0]
                    found += [(name, i) for one in around for i in around[one] if one.startswith(folder) and one.rpartition("/")[2].partition(".")[0] == stem and program.places[i][1] in ("main", "run", "cli")][:1]  # fmt: skip
    return found


def _given(program: Program, i: int) -> list[tuple[int, str]]:
    """What another file uses of the file whose loose code is `i`. What begins with a capital there is a type."""
    path = program.places[i][0]
    mine = {j: name for j, (at, name, *_) in program.places.items() if at == path and j > 0}  # fmt: skip
    others = {j for k, some in program.to.items() if program.places[k][0] != path for j in some if j in mine}  # fmt: skip
    return [(j, mine[j]) for j in sorted(others) if mine[j][:1].islower()]


def doors_of(program: Program, repo: Path, commit: str) -> list[_Door]:
    """Whoever starts a process of its own doesn't wait for it, so that is a door too. The name by which somebody calls a
    command goes before one that it asks for itself. Small constant tables of handlers count alongside a command table
    used by the same code in the same file. The first table supplies the name."""
    doors = _web(program, repo, commit)
    installed = _programs(program, repo, commit)
    rows: list[_Door] = []
    large = set[int]()
    tables: dict[int, list[_Door]] = {}
    for i, some in program.facts.items():
        name = program.places[i][1]
        given: list[_Door] = []
        for what, label, how in some:
            if what == where_facts.TAKES:
                doors.append(_Door(EVENT, label, i))
            if what == where_facts.AWAY and (to := _goes(program, i, label)):
                doors.append(_Door(JOB, label.rpartition(".")[0].rpartition(".")[2] + "." + program.places[to][1], to))  # fmt: skip
                program.to[i].append(to)
            if what != where_facts.COMES:
                continue
            if how == "actions":
                doors += [_Door(CALL, name, j) for j, name in _given(program, i)]
                continue
            kind, _, goes = how.partition(">")
            if kind in ("row", "case"):
                if (to := _goes(program, i, goes)) and to != i:
                    given.append(_Door(COMMAND, label, to))
            elif kind == JOB and goes:
                if to := _goes(program, i, goes):
                    doors.append(_Door(JOB, program.places[to][1], to))
            elif kind == COMMAND:
                rows.append(_Door(COMMAND, label or name.replace("_", "-"), i))
            else:
                doors.append(_Door(kind, label or name, i))
        if len({door.place for door in given}) >= _ROWS or len(given) >= 2 * _ROWS:
            large.add(i)
        elif not given or not name.isupper() or any(program.places[d.place][1].isupper() for d in given):  # fmt: skip
            continue
        tables[i] = given
    gives = large.copy()
    for i, used in program.to.items():
        if not large.isdisjoint(used):
            local = {j for j in used if j in tables and program.places[j][0] == program.places[i][0]}  # fmt: skip
            if local & large:
                gives.update(local)
    ordered = sorted(gives, key=lambda i: (program.places[i][0], program.places[i][2]))
    rows[:0] = [door for i in ordered for door in tables[i]]
    known = {door.place for door in (*doors, *rows)}
    behind = {j for door in (*doors, *rows) for j in _reached(program, door.place, frozenset(), DEEP) if j != door.place}  # fmt: skip
    doors += [door for door in rows if door.place not in behind]
    prog = {i for _, i in installed}
    if len({name for name, _ in installed}) == 1:
        first = installed[0][0]
        doors = [door._replace(label=f"{first} {door.label}") if door.kind == COMMAND else door for door in doors]  # fmt: skip
    doors += [_Door(COMMAND, name, i) for name, i in installed if not (rows and i not in known)]  # fmt: skip
    return _left(program, doors, behind | known | prog | gives)


def _left(program: Program, doors: list[_Door], behind: set[int]) -> list[_Door]:
    """What nobody in the program calls, and what still does something with data: a worker that a service starts, or a library.
    In a program that people come into by other doors it is mostly a leftover that only its tests call."""
    data = _data(program)
    library = len(doors) < _LIBRARY
    for i, (path, name, *_) in program.places.items():
        if i in behind or program.users[i] or "." in name or name == "__all__":
            continue
        works = _WORKS.search(path) or _WORKS.search(name)
        given = library and i > 0 and not name.startswith("_")
        if i > 0 and not works and not given:
            continue
        helps = _HELPS.search(path)
        if helps and (i > 0 or _HELPS.search(path.rpartition("/")[2]) or not _BY_HAND.search(path)):  # fmt: skip
            continue
        reached = _reached(program, i, frozenset(), DEEP)
        writes = [(what, one) for j in reached for what, one in data.get(j, ()) if what != READS]  # fmt: skip
        if len(writes) < 2 and not (given and any(j in data for j in reached)) or helps and len({one for what, one in writes if what == MAKES}) < 2:  # fmt: skip
            continue
        label = name if name not in ("", "main", "run", "cli") else path.rpartition("/")[2].partition(".")[0]  # fmt: skip
        kind = JOB if works else CALL if label == name else COMMAND
        doors.append(_Door(kind, f"{reach.module(path)}.{name}" if kind == CALL else label, i))  # fmt: skip
    return doors


def _reached(program: Program, start: int, ends: Iterable[int], deep: int) -> dict[int, int]:  # fmt: skip
    """All places behind this one, and how far away each is. It goes up to the next step, and not through it."""
    ends = ends if isinstance(ends, set | frozenset) else set(ends)
    found = {start: 0}
    edge = [start]
    for far in range(1, deep + 1):
        after: list[int] = []
        for i in edge:
            for j in program.to.get(i, ()):
                if j not in found:
                    found[j] = far
                    if j not in ends:
                        after.append(j)
        if not after:
            break
        edge = after
    return found


def _address(said: str) -> str:
    return routes.normal(re.sub(r"^\$\{[\w.]+\}(?=/)", "", said)) or ""


class Repo(NamedTuple):
    db: sqlite3.Connection
    at: Path
    commit: str
    sentences: Path
    prefix: str = ""
    """What stands before its files if there are several."""


def _keys(program: Program, doors: Mapping[int, _Door], prefix: str) -> dict[int, str]:
    """Only a name used in different files needs its file in the key. When several match a call, prefer the one
    in the caller's folder. The map keeps the module name of a relative import, so './actions' can match them all."""
    keys = {i: f"{door.kind} {prefix}{door.label}" for i, door in doors.items()}
    files = defaultdict[str, set[str]](set)
    for i, key in keys.items():
        files[key].add(program.places[i][0])
    folders = {i: program.places[i][0].rpartition("/")[0] for i, key in keys.items() if len(files[key]) > 1}  # fmt: skip
    if folders:
        for i, used in program.to.items():
            here = program.places[i][0].rpartition("/")[0]
            local = {keys[j] for j in used if folders.get(j) == here}
            if local:
                program.to[i] = [j for j in used if keys.get(j) not in local or folders.get(j) == here]  # fmt: skip
        for i in folders:
            keys[i] += f" @ {program.places[i][0]}"
    return keys


def steps(repos: Sequence[Repo]) -> tuple[list[Step], list[Link]]:
    """Every step with what it does, and the links that a call makes between two of them. A screen in one repository may ask a server in
    another one. Whoever waits for a message or is started by a name, as in `send_task("workers.pay")`, is found by that
    name."""
    some: list[tuple[Repo, Program, dict[int, _Door]]] = []
    keys: dict[Repo, dict[int, str]] = {}
    for repo in repos:
        program = load(repo.db)
        doors: dict[int, _Door] = {}
        for door in doors_of(program, repo.at, repo.commit):
            doors.setdefault(door.place, door)
        wanted = {(path, name): source for i in doors for path, name, _, _, source in [program.places[i]]}  # fmt: skip
        known = where_says.lookup(repo.sentences, wanted)
        for i in doors:
            path, name, a, b, _ = program.places[i]
            program.places[i] = path, name, a, b, known.get((path, name), "")
        keys[repo] = _keys(program, doors, repo.prefix)
        some.append((repo, program, doors))

    def key(repo: Repo, door: _Door) -> str:
        return keys[repo][door.place]

    addresses = routes.Addresses({(door.label.partition(" ")[2], door.label.partition(" ")[0]): key(repo, door) for repo, _, doors in some for door in doors.values() if door.kind == ROUTE})  # fmt: skip
    found: list[Step] = []
    links: list[Link] = []
    waits: dict[str, str] = {}
    for repo, _, doors in some:
        for door in doors.values():
            if door.kind in (JOB, EVENT, CALL):
                waits.setdefault(door.label, key(repo, door))
    for repo, program, doors in some:
        mine, its = _does(program, doors, keys[repo], addresses, waits, repo.prefix)
        found += mine
        links += its
    return found, list(dict.fromkeys(links))


def _does(program: Program, doors: Mapping[int, _Door], keys: Mapping[int, str], addresses: routes.Addresses, waits: Mapping[str, str], prefix: str) -> tuple[list[Step], list[Link]]:  # fmt: skip
    """Collect data and calls behind each door. A route may just return a URL, so a request from it needs an HTTP method."""
    data = _data(program)
    ends = frozenset(doors)
    reached = {i: _reached(program, i, ends, DEEP) for i in doors}
    through = Counter(j for some in reached.values() for j in some)
    whole = math.log(max(len(doors), 3))

    def much(j: int) -> float:
        """How much it says about a step that it goes through this place."""
        return math.log(max(len(doors), 3) / through[j]) / whole

    found: list[Step] = []
    links: list[Link] = []
    for i, door in doors.items():
        path, name, _, _, says = program.places[i]
        does: dict[str, dict[str, float]] = {what: {} for what in (READS, MAKES, CHANGES, REMOVES)}  # fmt: skip
        by: dict[tuple[str, str], tuple[str, int]] = {}
        outside = Counter[str]()
        for j, far in reached[i].items():
            if j != i and j in ends:
                links.append(Link(keys[i], keys[j], "call" if doors[j].kind in (JOB, EVENT, CALL) else INSIDE))  # fmt: skip
                continue
            weight = much(j) * 0.93**far
            for what, one in data.get(j, ()):
                if weight > does[what].get(one, 0.0):
                    does[what][one], by[what, one] = weight, (prefix, j)
            for what, one, more in program.facts.get(j, ()):
                if what == where_facts.OUTSIDE and weight >= LEAST:
                    outside[one] += 1
                elif what == where_facts.SENDS and (to := waits.get(one)) and to != keys[i]:  # fmt: skip
                    links.append(Link(keys[i], to, "call"))
                elif what == where_facts.ASKS and (more or door.kind != ROUTE) and (address := _address(one)):  # fmt: skip
                    links += [Link(keys[i], to, "call") for to in addresses.of(address, more) if to != keys[i]]  # fmt: skip
        found.append(
            Step(
                *(keys[i], door.kind, door.label, prefix + path, name),
                {what: {one: w for one, w in sorted(some.items(), key=lambda row: (-row[1], row[0])) if w >= LEAST} for what, some in does.items()},
                by,
                tuple(one for one, _ in outside.most_common(6)),
                {f"{prefix}{program.places[j][0]}:{program.places[j][1]}": much(j) * 0.93**far for j, far in reached[i].items() if j == i or j not in ends},
                says,
            )
        )  # fmt: skip
    return found, links
