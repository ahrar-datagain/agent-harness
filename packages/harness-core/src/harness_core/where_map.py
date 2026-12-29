import math
import re
import sqlite3
import sys
import threading
from collections.abc import Collection, Iterable, Sequence
from pathlib import Path
from typing import Final, NamedTuple, cast

from harness_core import calm_git, reach, where_facts

FORM: Final = 3
SAID: Final = 4000
_WORN: Final = 1.25
_TOGETHER: Final = 30

_TABLES: Final = """
CREATE TABLE about(name TEXT PRIMARY KEY, said) WITHOUT ROWID;
CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT UNIQUE, module INT, blob TEXT, lines INT, says TEXT);
CREATE INDEX files_module ON files(module);
CREATE TABLE brings(file INT, name INT, of INT, PRIMARY KEY(file, name, of)) WITHOUT ROWID;
CREATE TABLE places(id INTEGER PRIMARY KEY, file INT, name TEXT, last INT, a INT, b INT, doc TEXT);
CREATE INDEX places_file ON places(file);
CREATE INDEX places_last ON places(last, file);
CREATE TABLE names(id INTEGER PRIMARY KEY, name TEXT UNIQUE, defined INT DEFAULT 0, used INT DEFAULT 0);
CREATE TABLE uses(name INT, place INT, PRIMARY KEY(name, place)) WITHOUT ROWID;
CREATE INDEX uses_place ON uses(place);
CREATE TABLE through(place INT, name INT, of INT, PRIMARY KEY(place, name, of)) WITHOUT ROWID;
CREATE TABLE weak(place INT, name INT, PRIMARY KEY(place, name)) WITHOUT ROWID;
CREATE TABLE does(place INT, what TEXT, name TEXT, more TEXT, PRIMARY KEY(place, what, name, more)) WITHOUT ROWID;
CREATE INDEX does_what ON does(what, name);
CREATE VIRTUAL TABLE words USING fts5(name, path, doc, body, content='', contentless_delete=1, tokenize='porter unicode61');
CREATE TABLE touched(commit_ INT, path TEXT);
CREATE INDEX touched_commit ON touched(commit_);
CREATE INDEX touched_path ON touched(path, commit_);
CREATE VIRTUAL TABLE told USING fts5(said, content='', tokenize='porter unicode61');
"""

_THROUGH: Final = re.compile(r"(?<![\w$])(?=([\w$]+)\s*\??\.\s*([\w$]+))")
_PLAINLY: Final = re.compile(
    r"(?<![\w$.\x01])([A-Za-z_$][\w$]{3,63}+)(?![\w$])(?!\s*(?::(?!:)|=(?![=>])))"
)
_SHORT: Final = re.compile(r"(?<![\w$.\x01])([A-Za-z_$][\w$]{0,2})(?=\()")
_BY_NAME: Final = re.compile(r"\bgetattr\(\s*([\w$]+)\s*,\s*[\"'](\w+)[\"']")
_CAMEL: Final = re.compile(r"([a-z0-9])([A-Z])")
_SIGNS: Final = re.compile(r"[_./-]")
_REMARK: Final = ("#", "//", "*", "/*")
_DOC_PYTHON: Final = re.compile(r'\s*[rR]?"""(.*?)(?:"""|\n\s*\n)', re.S)
_FIRST: Final = (
    re.compile(r'\A(?:#!.*\n)?\s*[rR]?"""(.*?)(?:\n\s*\n|""")', re.S),
    re.compile(
        r"\A(?:\s*['\"]use \w+['\"];?)?\s*/\*\*?\s*(.*?)(?:\*/|\n\s*\*?\s*\n)", re.S
    ),
    re.compile(r"\A(?:#!.*\n)?\s*(?://|#)\s*(.*)"),
)


def apart(text: str) -> str:
    return _SIGNS.sub(" ", _CAMEL.sub(r"\1 \2", text))


def _above(lines: Sequence[str], a: int) -> str:
    k = a - 2
    while k >= 0 and lines[k].strip().startswith(_REMARK):
        k -= 1
    return " ".join(line.strip(" \t#/*") for line in lines[k + 1 : a - 1])


def _below(lines: Sequence[str], plain: Sequence[str], a: int, b: int) -> str:
    deep = 0
    at, begins = b, ""
    for n in range(a, b + 1):
        line = plain[n - 1]
        begins = begins or line.strip()
        deep += sum(map(line.count, "([{")) - sum(map(line.count, ")]}"))
        if deep or not begins:
            continue
        if not begins.startswith("@"):
            at = n if begins.startswith(("def ", "class ", "async def ")) else b
            break
        begins = ""
    found = _DOC_PYTHON.match("\n".join(lines[at : at + 60]))
    return found[1] if found else ""


def says(text: str) -> str:
    head = text[:3000]
    found = next((m for rule in _FIRST if (m := rule.match(head))), None)
    return " ".join(found[1].replace("*", " ").split())[:200] if found else ""


def description(
    path: str, lines: Sequence[str], plain: Sequence[str], a: int, b: int
) -> str:
    below = _below(lines, plain, a, b) if path.endswith((".py", ".pyi")) else ""
    return " ".join(f"{_above(lines, a)} {below}".split())


def reads(path: str, text: str) -> set[int]:
    first = next((m for rule in _FIRST if (m := rule.match(text[:3000]))), None)
    top = {text.count("\n", 0, first.start(1)) + 1} if first else set[int]()
    return top | {a - 1 for _, at in reach.read(path, text).places for a, _ in at}


def _name(db: sqlite3.Connection, names: Iterable[str]) -> dict[str, int]:
    db.execute(
        "CREATE TEMP TABLE IF NOT EXISTS asked(name TEXT PRIMARY KEY) WITHOUT ROWID"
    )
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
    db.executemany("INSERT INTO gone SELECT p.id FROM files f JOIN places p ON p.file = f.id WHERE f.path = ?", rows)  # fmt: skip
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
    db.executemany("DELETE FROM does WHERE place = (SELECT -id FROM files WHERE path = ?)", rows)  # fmt: skip
    db.executemany("DELETE FROM brings WHERE file = (SELECT id FROM files WHERE path = ?)", rows)  # fmt: skip
    db.executemany("DELETE FROM files WHERE path = ?", rows)
    many = _take(db, files, checkout)
    _count(db)
    return many


class _Place(NamedTuple):
    name: str
    a: int
    b: int
    said: str
    names: frozenset[str]
    through: frozenset[tuple[str, str]]
    weak: frozenset[str]
    facts: frozenset[where_facts.Fact]
    words: str


class _File(NamedTuple):
    lines: int
    says: str
    brings: frozenset[tuple[str, str]]
    places: tuple[_Place, ...]
    alone: frozenset[where_facts.Fact]


def _parse(path: str, text: str) -> _File:
    places: list[_Place] = []
    lines = text.split("\n")
    some = reach.brings(path, text)
    stands: dict[str, set[str]] = {name: {name} for name, _ in some}
    for name, of in some:
        stands[name].add(of)
    left = set(range(1, len(lines) + 1))
    whole = reach.read(path, text)
    own = {one.name for one, _ in whole.places}
    mine = stands.keys() | {name.rpartition(".")[2] for name in own}
    short = {name for name in (*own, *stands) if len(name) < 4}
    for one, at in whole.places:
        a, b = at[0]
        left.difference_update(*(range(n, m + 1) for n, m in at))
        body = "\n".join("\n".join(lines[n - 1 : m]) for n, m in at)
        said = description(path, lines, whole.lines, a, b)
        goes = {(n, of) for m, n in _THROUGH.findall(body) if n in one.names or len(n) < 4 for of in stands.get(m, ()) if of}  # fmt: skip
        if "getattr(" in body:
            goes |= {(n, of) for m, n in _BY_NAME.findall(body) for of in stands.get(m, ()) if of}  # fmt: skip
        if short:
            called = _SHORT.findall("\n".join("\n".join(whole.lines[n - 1 : m]) for n, m in at))  # fmt: skip
            goes |= {(n, of) for n in short.intersection(called) for of in ((reach.module(path),) if n in own else stands[n]) if of and n != one.name}  # fmt: skip
        weak: frozenset[str] = frozenset()
        if maybe := one.names & mine - {n for n, _ in goes}:
            plain = set(_PLAINLY.findall("\n".join("\n".join(whole.lines[n - 1 : m]) for n, m in at)))  # fmt: skip
            weak = frozenset(maybe - plain)
        places.append(_Place(one.name, a, b, said[:2000], one.names, frozenset(goes), weak, where_facts.of(path, body, some), apart(body[:60_000])))  # fmt: skip
    alone = where_facts.alone(path, "\n".join(lines[n - 1] for n in sorted(left)))
    return _File(len(lines), says(text), some, tuple(places), alone)


_KEEP_BYTES: Final = 4 * 1024 * 1024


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
    rows: list[tuple[int, int, str, int, int, str]] = []
    uses: list[tuple[int, frozenset[str]]] = []
    known: list[tuple[int, str, str, str, int, str]] = []
    brings: list[tuple[int, frozenset[tuple[str, str]]]] = []
    through: list[tuple[int, str, str]] = []
    words: list[tuple[int, str, str, str, str]] = []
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
            size = _bytes((key, (parsed, 0))) if checkout and len(text) <= left else left + 1  # fmt: skip
        if size <= left:
            keep[key] = parsed, size
            left -= size
        known.append((file, path, reach.module(path), blob, parsed.lines, parsed.says))
        brings.append((file, parsed.brings))
        said_path = apart(path)
        for one in parsed.places:
            place += 1
            rows.append((place, file, one.name, one.a, one.b, one.said[:600]))
            uses.append((place, one.names))
            through += [(place, n, of) for n, of in one.through]
            weak += [(place, n) for n in one.weak]
            does += [(place, fact.what, fact.name, fact.more) for fact in one.facts]
            words.append((place, apart(one.name), said_path, one.said, one.words))
        does += [(-file, fact.what, fact.name, fact.more) for fact in parsed.alone]
    if checkout:
        _previous.checkout, _previous.parsed = checkout, keep
    ids = _name(db, (*(n for _, names in uses for n in names), *(n for _, some in brings for both in some for n in both if n), *(n for _, *both in through for n in both), *(row[2].rpartition(".")[2] for row in rows), *(row[2] for row in known)))  # fmt: skip
    db.executemany("INSERT INTO files VALUES(?,?,?,?,?,?)", [(i, path, ids[module], *rest) for i, path, module, *rest in known])  # fmt: skip
    db.executemany("INSERT INTO brings VALUES(?,?,?)", [(i, ids[n], ids[of] if of else 0) for i, some in brings for n, of in some])  # fmt: skip
    named = [(i, f, name, ids[name.rpartition(".")[2]], a, b, doc) for i, f, name, a, b, doc in rows]  # fmt: skip
    db.executemany("INSERT INTO places VALUES(?,?,?,?,?,?,?)", named)
    db.executemany("INSERT INTO uses VALUES(?,?)", sorted((ids[n], i) for i, names in uses for n in names))  # fmt: skip
    db.executemany("INSERT INTO through VALUES(?,?,?)", [(i, ids[n], ids[of]) for i, n, of in through])  # fmt: skip
    db.executemany("INSERT INTO weak VALUES(?,?)", [(i, ids[n]) for i, n in weak])
    db.executemany("INSERT INTO does VALUES(?,?,?,?)", does)
    db.executemany("INSERT INTO words(rowid, name, path, doc, body) VALUES(?,?,?,?,?)", words)  # fmt: skip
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
    ever = _about(db, "ever") + replace(db, gone, ((path, now[path], text) for path, text in reach.texts(repo, fresh)))  # fmt: skip
    _past(db, repo, commit)
    about = {"form": FORM, "commit": commit, "read": len(fresh), "ever": ever}
    db.executemany("INSERT OR REPLACE INTO about VALUES(?,?)", about.items())
    db.execute("COMMIT")


_FROM_B: Final = """(x.of = f.module OR EXISTS(SELECT 1 FROM files g JOIN brings v ON v.file = g.id AND v.name = f.module
    WHERE g.module = x.of AND NOT EXISTS(SELECT 1 FROM places o WHERE o.last = n.id AND o.file = g.id)))"""
SURE: Final = f"""(a.file = b.file
OR EXISTS(SELECT 1 FROM through x JOIN files f ON f.id = b.file WHERE x.place = a.id AND x.name = n.id AND {_FROM_B})
OR NOT EXISTS(SELECT 1 FROM places o WHERE o.last = n.id AND o.file = a.file)
    AND EXISTS(SELECT 1 FROM brings x JOIN files f ON f.id = b.file WHERE x.file = a.file AND x.name = n.id AND {_FROM_B}))"""


def between_files(db: sqlite3.Connection) -> dict[tuple[str, str], float]:
    (places,) = db.execute("SELECT count(*) FROM places").fetchone()

    def worth(used: int) -> float:
        return weight(places, used)

    db.create_function("weight", 1, worth, deterministic=True)
    rows = db.execute(
        "WITH away AS MATERIALIZED (SELECT a.id AS place, n.id AS name FROM names n JOIN uses u ON u.name = n.id JOIN places a ON a.id = u.place"
        " WHERE n.defined BETWEEN 1 AND 40 AND NOT EXISTS(SELECT 1 FROM places o WHERE o.last = n.id AND o.file = a.file))"
        " SELECT one.path, other.path, sum(weight(n.used)) FROM away w JOIN places a ON a.id = w.place JOIN names n ON n.id = w.name"
        f" JOIN places b ON b.last = n.id JOIN files one ON one.id = a.file JOIN files other ON other.id = b.file WHERE {SURE} GROUP BY 1, 2"
    )
    return {(one, other): much for one, other, much in rows}


def known(db: sqlite3.Connection) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    defines: dict[str, list[str]] = {}
    uses: dict[str, list[str]] = {}
    for name, path in db.execute("SELECT DISTINCT n.name, f.path FROM names n JOIN places p ON p.last = n.id JOIN files f ON f.id = p.file WHERE n.defined <= 4 AND length(n.name) > 5"):  # fmt: skip
        defines.setdefault(name, []).append(path)
    for name, path in db.execute("SELECT DISTINCT n.name, f.path FROM names n JOIN uses u ON u.name = n.id JOIN places p ON p.id = u.place JOIN files f ON f.id = p.file WHERE n.defined = 0 AND n.used <= 40 AND length(n.name) > 5"):  # fmt: skip
        uses.setdefault(name, []).append(path)
    return defines, uses


def weight(places: int, used: int) -> float:
    return math.log(1 + places / (1 + used))
