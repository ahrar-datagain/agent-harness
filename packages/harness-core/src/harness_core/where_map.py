import math
import re
import sqlite3
import sys
import threading
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import calm_git, reach, screen, where_facts, where_says

FORM: Final = 10
SAID: Final = 4000
_WORN: Final = 1.25
_TOGETHER: Final = 30

_TABLES: Final = """
CREATE TABLE about(name TEXT PRIMARY KEY, said) WITHOUT ROWID;
CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT UNIQUE, module INT, blob TEXT, lines INT, exports TEXT);
CREATE INDEX files_module ON files(module);
CREATE TABLE brings(file INT, name INT, of INT, via TEXT, PRIMARY KEY(file, name, of)) WITHOUT ROWID;
CREATE TABLE places(id INTEGER PRIMARY KEY, file INT, name TEXT, last INT, a INT, b INT, size INT, source TEXT);
CREATE INDEX places_file ON places(file);
CREATE INDEX places_last ON places(last, file);
CREATE TABLE names(id INTEGER PRIMARY KEY, name TEXT UNIQUE, defined INT DEFAULT 0, used INT DEFAULT 0);
CREATE TABLE uses(name INT, place INT, PRIMARY KEY(name, place)) WITHOUT ROWID;
CREATE INDEX uses_place ON uses(place);
CREATE TABLE through(place INT, name INT, of INT, via TEXT, parent INT, source TEXT, PRIMARY KEY(place, name, of, via, parent, source)) WITHOUT ROWID;
CREATE INDEX loads ON through(of, place) WHERE name = 0;
CREATE TABLE weak(place INT, name INT, PRIMARY KEY(place, name)) WITHOUT ROWID;
CREATE TABLE does(place INT, what TEXT, name TEXT, more TEXT, PRIMARY KEY(place, what, name, more)) WITHOUT ROWID;
CREATE INDEX does_what ON does(what, name);
CREATE VIRTUAL TABLE words USING fts5(name, path, body, content='', contentless_delete=1, tokenize='porter unicode61');
CREATE TABLE touched(commit_ INT, path TEXT);
CREATE INDEX touched_commit ON touched(commit_);
CREATE INDEX touched_path ON touched(path, commit_);
CREATE VIRTUAL TABLE told USING fts5(said, content='', tokenize='porter unicode61');
"""

_THROUGH: Final = re.compile(r"(?<![\w$])(?=([\w$]+)\s*\??\.\s*([\w$]+))")
_PLAINLY: Final = re.compile(r"(?<![\w$.\x01])([A-Za-z_$][\w$]{3,63}+)(?![\w$])(?!\s*(?::(?!:)|=(?![=>])))")
_SHORT: Final = re.compile(r"(?<![\w$.\x01])([A-Za-z_$][\w$]{0,2})(?=\()")
_BY_NAME: Final = re.compile(r"\bgetattr\(\s*([\w$]+)\s*,\s*[\"'](\w+)[\"']")
_PREFIX: Final = re.compile(r"\b([frtbu]{1,2})\Z", re.I)
_ESCAPE_SPACE: Final = re.compile(r"(?<!\\)\\[nrt]")
WORD: Final = re.compile(r"[A-Za-z][A-Za-z0-9]+")
_CAMEL: Final = re.compile(r"([a-z0-9])([A-Z])")
_SIGNS: Final = re.compile(r"[_./-]")


def apart(text: str) -> str:
    return _SIGNS.sub(" ", _CAMEL.sub(r"\1 \2", text))


def _body_words(path: str, body: str) -> str:
    if not path.lower().endswith((".py", ".pyi")):
        return apart(body)
    parts: list[str] = []
    at = 0
    for literal in reach.apart(path, body):
        before = body[at : literal.start()]
        prefix = _PREFIX.search(before)
        flags = prefix[1].lower() if prefix else ""
        if prefix and "f" in flags:
            before = before[: prefix.start()]
        value = literal[0] if "r" in flags else _ESCAPE_SPACE.sub(" ", literal[0])
        parts.extend((before, value))
        at = literal.end()
    parts.append(body[at:])
    return apart("".join(parts))


def _read(path: str, text: str) -> tuple[list[str], reach.File]:
    clean = reach.uncommented(path, text)
    return [line.rstrip() for line in clean.split("\n")], reach.read(path, clean)


def _body(lines: list[str], ranges: list[reach.Lines]) -> str:
    return "\n".join(line for n, m in ranges for line in lines[n - 1 : m] if line)


def _bodies(path: str, lines: list[str], whole: reach.File) -> Iterator[tuple[reach.Place, list[reach.Lines], str, str]]:
    methods: dict[str, list[reach.Lines]] = {}
    python = path.lower().endswith((".py", ".pyi"))
    if python:
        for place, ranges in whole.places:
            if owner := place.name.rpartition(".")[0]:
                methods.setdefault(owner, []).extend(ranges)
    for place, ranges in whole.places:
        body = source = _body(lines, ranges)
        if python and (body.startswith("class ") or body.startswith("@") and "\nclass " in body):
            if members := methods.get(place.name):
                source = _body(lines, sorted([*ranges, *members]))
            source = f"{screen.name(path)}\n{source}"
        yield place, ranges, body, where_says.redacted(source)


def sources(path: str, text: str) -> dict[str, tuple[int, str]]:
    lines, whole = _read(path, text)
    return {place.name: (ranges[0][0], source) for place, ranges, _, source in _bodies(path, lines, whole)}


def _name(db: sqlite3.Connection, names: Iterable[str]) -> dict[str, int]:
    db.execute("CREATE TEMP TABLE IF NOT EXISTS asked(name TEXT PRIMARY KEY) WITHOUT ROWID")
    rows = [(name,) for name in dict.fromkeys(names)]
    db.executemany("INSERT OR IGNORE INTO names(name) VALUES(?)", rows)
    db.executemany("INSERT OR IGNORE INTO asked VALUES(?)", rows)
    return dict(db.execute("SELECT name, id FROM asked JOIN names USING(name)"))


def _count(db: sqlite3.Connection) -> None:
    db.execute(
        "UPDATE names SET defined = (SELECT count(*) FROM places WHERE last = names.id),"
        " used = (SELECT count(*) FROM uses WHERE name = names.id) WHERE name IN (SELECT name FROM asked)"
    )
    db.execute("DELETE FROM asked")


def replace(
    db: sqlite3.Connection,
    gone: Collection[str],
    files: Iterable[tuple[str, str, str]],
    *,
    checkout: tuple[Path, Path, str, str] | None = None,
) -> int:
    db.execute("CREATE TEMP TABLE IF NOT EXISTS gone(place INTEGER PRIMARY KEY)")
    db.execute("DELETE FROM gone")
    rows = [(path,) for path in gone]
    db.executemany("INSERT INTO gone SELECT p.id FROM files f JOIN places p ON p.file = f.id WHERE f.path = ?", rows)
    had = db.execute(
        "SELECT n.name FROM names n WHERE n.id IN (SELECT name FROM uses WHERE place IN (SELECT place FROM gone)"
        " UNION SELECT last FROM places WHERE id IN (SELECT place FROM gone))"
    ).fetchall()
    _name(db, [name for (name,) in had])
    db.execute("DELETE FROM words WHERE rowid IN (SELECT place FROM gone)")
    db.execute("DELETE FROM uses WHERE place IN (SELECT place FROM gone)")
    db.execute("DELETE FROM through WHERE place IN (SELECT place FROM gone)")
    db.execute("DELETE FROM weak WHERE place IN (SELECT place FROM gone)")
    db.execute("DELETE FROM does WHERE place IN (SELECT place FROM gone)")
    db.execute("DELETE FROM places WHERE id IN (SELECT place FROM gone)")
    db.executemany("DELETE FROM does WHERE place = (SELECT -id FROM files WHERE path = ?)", rows)
    db.executemany("DELETE FROM brings WHERE file = (SELECT id FROM files WHERE path = ?)", rows)
    db.executemany("DELETE FROM files WHERE path = ?", rows)
    many = _take(db, files, checkout)
    _count(db)
    return many


class _Binding(NamedTuple):
    of: str
    via: str = "*"
    parent: str = ""
    source: str = "*"


class _Place(NamedTuple):
    name: str
    a: int
    b: int
    source: str
    names: frozenset[str]
    through: frozenset[tuple[str, _Binding]]
    weak: frozenset[str]
    facts: frozenset[where_facts.Fact]
    words: str


class _File(NamedTuple):
    lines: int
    exports: str
    brings: frozenset[tuple[str, str, str]]
    places: tuple[_Place, ...]
    alone: frozenset[where_facts.Fact]


class _Refs(NamedTuple):
    plain: set[str]
    fields: set[tuple[str, str]]
    hidden: set[str]


def _python_refs(path: str, text: str, whole: reach.File, bindings: dict[str, _Binding]) -> dict[str, _Refs]:
    import ast
    import symtable

    text = text.removeprefix("\ufeff")
    try:
        tree = ast.parse(text)
        scopes = symtable.symtable(text, path, "exec").get_children()
    except SyntaxError, ValueError, RecursionError:
        return {}
    owner = {n: place.name for place, spans in whole.places for a, b in spans for n in range(a, b + 1)}
    local, visible = defaultdict[str, set[str]](set), defaultdict[str, set[str]](set)
    while scopes:
        scope = scopes.pop()
        scopes.extend(scope.get_children())
        if (name := owner.get(scope.get_lineno())) and scope.get_type() == symtable.SymbolTableType.FUNCTION:
            for symbol in scope.get_symbols():
                if symbol.is_global() or symbol.is_imported():
                    visible[name].add(symbol.get_name())
                else:
                    local[name].add(symbol.get_name())
    refs = {place.name: _Refs(set(), set(), local[place.name] - visible[place.name]) for place, _ in whole.places}
    exports = refs.get("__all__")
    for statement in tree.body:
        if isinstance(statement, ast.ImportFrom):
            root = "/".join(("", *path.split("/")[: -statement.level])) if statement.level else "*"
            module = (statement.module or "").replace(".", "/")
            source = f"{root}/{module}" if module else root
            for alias in statement.names:
                if alias.name != "*":
                    bindings[alias.asname or alias.name] = _Binding(alias.name, f"{source}/{alias.name}.py*", source.rpartition("/")[2], f"{source}.py*")
        elif isinstance(statement, ast.Import):
            for alias in statement.names:
                module = alias.name if alias.asname else alias.name.partition(".")[0]
                bindings[alias.asname or module] = _Binding(module.rpartition(".")[2], f"*/{module.replace('.', '/')}.py*")
        elif exports and isinstance(statement, (ast.Assign, ast.AnnAssign)) and isinstance(statement.value, (ast.List, ast.Tuple)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                exports.plain.update(e.value for e in statement.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str))
    if exports:
        exports.plain.intersection_update(refs.keys() | bindings.keys())
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (name := owner.get(node.lineno)) and name.rpartition(".")[2] == node.name:
            for expr in (*node.decorator_list, *node.args.defaults, *node.args.kw_defaults):
                if expr:
                    refs[name].hidden.difference_update(item.id for item in ast.walk(expr) if isinstance(item, ast.Name))
        if not isinstance(node, (ast.Name, ast.Attribute)) or not (name := owner.get(node.lineno)):
            continue
        ref = refs[name]
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id not in ref.hidden:
                ref.plain.add(node.id)
        else:
            ref.fields.add((node.value.id if isinstance(node.value, ast.Name) else "", node.attr))
    return refs


def _parse(path: str, text: str) -> _File:
    places: list[_Place] = []
    lines, whole = _read(path, text)
    some = reach.brings(path, "\n".join(filter(None, lines)))
    stands: dict[str, set[str]] = {name: {name} for name, _ in some}
    for name, of in some:
        stands[name].add(of)
    imports = [link for one, _ in whole.places for link in one.loads]
    imported = {alias: (name, link.targets()) for link in imports if link.top for alias, name in link.names}
    for link in imports:
        if link.namespace and link.top:
            stands[link.namespace] = set(link.targets())
    left = set(range(1, len(lines) + 1))
    own = {one.name for one, _ in whole.places}
    mine = stands.keys() | {name.rpartition(".")[2] for name in own}
    bindings: dict[str, _Binding] = {}
    refs = _python_refs(path, text, whole, bindings) if path.lower().endswith((".py", ".pyi")) else {}
    origins = {(v.of, v.parent): v.source for v in bindings.values() if v.parent}
    brings = frozenset((name, of, origins.get((name, of), "*")) for name, of in some)
    receivers = {m: {bindings[m]} if m in bindings else {_Binding(of) for of in modules if of} for m, modules in stands.items()}
    aliased = {v.of for alias, v in bindings.items() if alias != v.of}
    for one, at, body, code in _bodies(path, lines, whole):
        a, b = at[0]
        left.difference_update(*(range(n, m + 1) for n, m in at))
        source = where_says.key(code)
        ref = refs.get(one.name)
        if not ref:
            bare = reach.bare(path, body)
            ref = _Refs((set(_PLAINLY.findall(bare)) | set(_SHORT.findall(bare))) - one.local, set(_THROUGH.findall(bare)), set(one.local))
        goes = {(n, of) for m, n in ref.fields if m not in ref.hidden for of in receivers.get(m, ())}
        if "getattr(" in body:
            goes |= {(n, of) for m, n in _BY_NAME.findall(body) if m not in ref.hidden for of in receivers.get(m, ())}
        for link in one.loads:
            members = {name for _, name in link.names}
            if link.namespace:
                members.update(name for m, name in ref.fields if m == link.namespace)
            goes.update((name, _Binding(target)) for target in link.targets() for name in members)
        for alias in imported.keys() & ref.plain:
            name, targets = imported[alias]
            goes.update((name, _Binding(target)) for target in targets)
        owner = one.name.rpartition(".")[0]
        for m, n in ref.fields:
            if m in ("self", "cls") and (method := f"{owner}.{n}") in own:
                goes.add((n, _Binding(method)))
        qualified = {n for n, _ in goes}
        if one.name == "__all__" and refs:
            qualified.update(ref.plain)
        plain: set[str] = set()
        for alias in mine & ref.plain:
            binding = bindings.get(alias)
            name = binding.of if binding else alias
            plain.add(name)
            if name not in qualified and name not in aliased and len(name) >= 4:
                continue
            if binding and binding.parent:
                goes.add((name, _Binding(binding.parent, binding.source)))
            elif name in own:
                goes.add((name, _Binding(path)))
            else:
                goes.update((name, _Binding(of)) for of in stands.get(name, ()) if of and of != name)
        names = (one.names - ref.hidden - mine) | plain | {n for _, n in ref.fields if n in mine} | {n for n, _ in goes}
        weak = names & mine - plain - qualified
        goes.update(("", _Binding(target)) for link in one.loads for target in link.targets())
        terms = _body_words(path, body[:60_000])
        places.append(_Place(one.name, a, b, source, names, frozenset(goes), weak, where_facts.of(path, body, some), terms))
    alone = where_facts.alone(path, "\n".join(lines[n - 1] for n in sorted(left) if lines[n - 1]))
    exports = where_says.exports({p.name: p.source for p in places if not p.name.startswith("import ")})
    return _File(len(lines), exports, brings, tuple(places), alone)


_KEEP_BYTES: Final = 16 * 1024 * 1024


def _bytes(value: object) -> int:
    size = sys.getsizeof(value)
    if isinstance(value, (tuple, frozenset)):
        size += sum(map(_bytes, cast(Iterable[object], value)))
    return size


class _Previous(threading.local):
    checkout: tuple[Path, Path, str, str] | None = None
    parsed: dict[tuple[str, str], tuple[_File, int]]

    def __init__(self) -> None:
        self.parsed = {}


_previous = _Previous()


def _take(
    db: sqlite3.Connection,
    files: Iterable[tuple[str, str, str]],
    checkout: tuple[Path, Path, str, str] | None,
) -> int:
    last = "SELECT (SELECT coalesce(max(id), 0) FROM files), (SELECT coalesce(max(id), 0) FROM places)"
    file, place = db.execute(last).fetchone()
    rows: list[tuple[int, int, str, int, int, int, str]] = []
    uses: list[tuple[int, frozenset[str]]] = []
    known: list[tuple[int, str, str, str, int, str]] = []
    brings: list[tuple[int, frozenset[tuple[str, str, str]]]] = []
    through: list[tuple[int, str, _Binding]] = []
    words: list[tuple[int, str, str, str]] = []
    does: list[tuple[int, str, str, str]] = []
    weak: list[tuple[int, str]] = []
    before = _previous.parsed if checkout and checkout == _previous.checkout else {}
    keep: dict[tuple[str, str], tuple[_File, int]] = {}
    left = _KEEP_BYTES
    for path, blob, text in files:
        file += 1
        key = path, text
        if cached := before.get(key):
            parsed, size = cached
        else:
            parsed = _parse(path, text)
            size = _bytes((key, (parsed, 0))) if checkout and len(text) <= left else left + 1
        if size <= left:
            keep[key] = parsed, size
            left -= size
        known.append((file, path, reach.module(path), blob, parsed.lines, parsed.exports))
        brings.append((file, parsed.brings))
        said_path = apart(path)
        for one in parsed.places:
            place += 1
            rows.append(
                (
                    place,
                    file,
                    one.name,
                    one.a,
                    one.b,
                    len(WORD.findall(one.words)),
                    one.source,
                )
            )
            uses.append((place, one.names))
            through += [(place, n, of) for n, of in one.through]
            weak += [(place, n) for n in one.weak]
            does += [(place, fact.what, fact.name, fact.more) for fact in one.facts]
            words.append((place, apart(one.name), said_path, one.words))
        does += [(-file, fact.what, fact.name, fact.more) for fact in parsed.alone]
    if checkout:
        _previous.checkout, _previous.parsed = checkout, keep
    ids = _name(
        db,
        (
            *(n for _, names in uses for n in names),
            *(n for _, some in brings for name, of, _ in some for n in (name, of) if n),
            *(n for _, name, target in through for n in (name, target.of, target.parent) if n),
            *(row[2].rpartition(".")[2] for row in rows),
            *(row[2] for row in known),
        ),
    )
    db.executemany("INSERT INTO files VALUES(?,?,?,?,?,?)", [(i, path, ids[module], *rest) for i, path, module, *rest in known])
    db.executemany("INSERT INTO brings VALUES(?,?,?,?)", [(i, ids[n], ids.get(of, 0), via) for i, some in brings for n, of, via in some])
    named = [(i, f, name, ids[name.rpartition(".")[2]], a, b, size, source) for i, f, name, a, b, size, source in rows]
    db.executemany("INSERT INTO places VALUES(?,?,?,?,?,?,?,?)", named)
    db.executemany("INSERT INTO uses VALUES(?,?)", sorted((ids[n], i) for i, names in uses for n in names))
    db.executemany("INSERT INTO through VALUES(?,?,?,?,?,?)", [(i, ids.get(n, 0), ids[t.of], t.via, ids.get(t.parent, 0), t.source) for i, n, t in through])
    db.executemany("INSERT INTO weak VALUES(?,?)", [(i, ids[n]) for i, n in weak])
    db.executemany("INSERT INTO does VALUES(?,?,?,?)", does)
    db.executemany("INSERT INTO words(rowid, name, path, body) VALUES(?,?,?,?)", words)
    return len(rows)


def _past(db: sqlite3.Connection, repo: Path, commit: str) -> None:
    raw = calm_git.look(
        *(repo, "log", "--no-merges", f"-{SAID}", "--name-only", "--no-renames", "-z"),
        *("--format=%x01%B%x02", commit),
    )
    said: list[tuple[int, str]] = []
    touched: list[tuple[int, str]] = []
    for n, row in enumerate(raw.decode(errors="replace").split("\x01")[1:], 1):
        text, names = [*row.split("\x02"), ""][:2]
        paths = [p for p in names.strip("\0\n").split("\0") if reach.is_code(p)]
        if paths and len(paths) <= _TOGETHER:
            said.append((n, apart(text[:4000])))
            touched += [(n, path) for path in paths]
    db.execute("DELETE FROM touched")
    db.execute("INSERT INTO told(told) VALUES('delete-all')")
    db.executemany("INSERT INTO told(rowid, said) VALUES(?,?)", said)
    db.executemany("INSERT INTO touched VALUES(?,?)", touched)


def _about(db: sqlite3.Connection, name: str) -> int:
    said = db.execute("SELECT said FROM about WHERE name = ?", (name,)).fetchone()
    return said[0] if said else 0


def worn(db: sqlite3.Connection) -> bool:
    (now,) = db.execute("SELECT count(*) FROM places").fetchone()
    return _about(db, "ever") > _WORN * now


def make(db: sqlite3.Connection, repo: Path, commit: str) -> None:
    if not db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
        db.executescript(_TABLES)
    db.execute("BEGIN")
    had = dict(db.execute("SELECT path, blob FROM files"))
    now = dict(reach.programs(repo, commit))
    fresh = [(path, blob) for path, blob in now.items() if had.get(path) != blob]
    gone = [path for path, blob in had.items() if now.get(path) != blob]
    ever = _about(db, "ever") + replace(db, gone, ((path, now[path], text) for path, text in reach.texts(repo, fresh)))
    _past(db, repo, commit)
    about = {"form": FORM, "commit": commit, "read": len(fresh), "ever": ever}
    db.executemany("INSERT OR REPLACE INTO about VALUES(?,?)", about.items())
    db.execute("COMMIT")


def _from_b(module: str, via: str, name: str) -> str:
    return f"""({module} = f.module AND '/' || replace(f.path, '/__init__.py', '.py') GLOB {via} OR {module} = (SELECT id FROM names WHERE name = f.path)
    OR EXISTS(SELECT 1 FROM files g JOIN brings v ON v.file = g.id AND v.name = {name} AND v.of = f.module
    WHERE g.module = {module} AND '/' || replace(g.path, '/__init__.py', '.py') GLOB {via} AND '/' || replace(f.path, '/__init__.py', '.py') GLOB v.via
    AND NOT EXISTS(SELECT 1 FROM places o WHERE o.last = {name} AND o.file = g.id)))"""


_FROM_B: Final = _from_b("x.of", "x.via", "n.id")
_CLASS: Final = _from_b("x.parent", "x.source", "x.of")
SURE: Final = f"""(CASE WHEN EXISTS(SELECT 1 FROM through x WHERE x.place = a.id AND x.name = n.id)
THEN EXISTS(SELECT 1 FROM through x JOIN files f ON f.id = b.file WHERE x.place = a.id AND x.name = n.id
    AND (b.name = n.name AND {_FROM_B} OR b.name <> n.name AND (
        a.file = b.file AND x.of = (SELECT id FROM names WHERE name = b.name)
        OR x.parent <> 0 AND b.name = (SELECT name FROM names WHERE id = x.of) || '.' || n.name AND {_CLASS})))
ELSE a.file = b.file AND b.name <> n.name
OR b.name = n.name AND NOT EXISTS(SELECT 1 FROM weak w WHERE w.place = a.id AND w.name = n.id) AND (
    a.file = b.file
    OR NOT EXISTS(SELECT 1 FROM places o WHERE o.last = n.id AND o.file = a.file)
        AND EXISTS(SELECT 1 FROM brings x JOIN files f ON f.id = b.file WHERE x.file = a.file AND x.name = n.id AND {_FROM_B})) END)"""


def between_files(db: sqlite3.Connection) -> dict[tuple[str, str], float]:
    (places,) = db.execute("SELECT count(*) FROM places").fetchone()

    def worth(used: int) -> float:
        return weight(places, used)

    db.create_function("weight", 1, worth, deterministic=True)
    rows = db.execute(
        "WITH away AS MATERIALIZED (SELECT a.id AS place, n.id AS name FROM names n JOIN uses u ON u.name = n.id JOIN places a ON a.id = u.place"
        " WHERE n.defined BETWEEN 1 AND 40 AND (EXISTS(SELECT 1 FROM through x WHERE x.name=n.id AND x.place=a.id)"
        " OR NOT EXISTS(SELECT 1 FROM places o WHERE o.last = n.id AND o.file = a.file)))"
        " SELECT one.path, other.path, sum(weight(n.used)) FROM away w JOIN places a ON a.id = w.place JOIN names n ON n.id = w.name"
        f" JOIN places b ON b.last = n.id JOIN files one ON one.id = a.file JOIN files other ON other.id = b.file WHERE a.file <> b.file AND {SURE} GROUP BY 1, 2"
    )
    result = {(one, other): much for one, other, much in rows}
    for pair in db.execute(
        "SELECT a.path, b.path FROM through x JOIN places p ON p.id=x.place JOIN files a ON a.id=p.file"
        " JOIN names n ON n.id=x.of JOIN files b ON b.path=n.name WHERE x.name=0 AND a.id<>b.id"
    ):
        result.setdefault(pair, 1.0)
    return result


def known(db: sqlite3.Connection) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    defines: dict[str, list[str]] = {}
    uses: dict[str, list[str]] = {}
    for name, path in db.execute(
        "SELECT DISTINCT n.name, f.path FROM names n JOIN places p ON p.last = n.id JOIN files f ON f.id = p.file WHERE n.defined <= 4 AND length(n.name) > 5"
    ):
        defines.setdefault(name, []).append(path)
    for name, path in db.execute(
        "SELECT DISTINCT n.name, f.path FROM names n JOIN uses u ON u.name = n.id JOIN places p ON p.id = u.place JOIN files f ON f.id = p.file WHERE n.defined = 0 AND n.used <= 40 AND length(n.name) > 5"
    ):
        uses.setdefault(name, []).append(path)
    return defines, uses


def weight(places: int, used: int) -> float:
    return math.log(1 + places / (1 + used))
