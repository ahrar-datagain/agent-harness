"""What a person has given once: every agent that may uses it by its name, on every machine, and nobody sees it.

Here are the names, the kinds and the rules, who used what and whether it worked. The values themselves lie in a store
behind this module, one for each time something was given (`_kept`, `_read`, `_gone`). That is `creds` now, and another one
can take its place there. The copies for a silent keeper (`_copied`) stay in the sealed files of `creds` in any case.

One machine keeps the vault, and the others ask it over ssh (`keeper` in vault.toml). Without that setting it is here. A value comes to the machine that uses it for one use. Of the kinds that say so (`Kind.copy_s`) a sealed copy stays
there for a while, and is used only while the keeper does not answer.

What this protects from is an accident: a password in a chat, a log, a commit or a copy. All agents run as the same
user, so one that wants a value gets at it. Kinds that need more than that are known and refused (`Kind.ready`).
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import tomllib
import unicodedata
import uuid
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple, cast
from urllib.parse import urlsplit

from harness_core import creds, files, host, machines, masked, neighbours, paths, radar
from harness_core.errors import HarnessError
from harness_core.memory import policy, stores
from harness_core.processes import finish_group

type Row = dict[str, Any]


class Kind(NamedTuple):
    means: str
    hidden: bool
    """Whether it has something to hide. Of the others an agent may read everything."""
    bound: bool
    """Only for the projects it was given for."""
    copy_s: int = 0
    """How long after its last use a machine can go on with it while the keeper does not answer. So long somebody who has
    been shut out can still use it, too."""
    ready: bool = True
    """Whether this vault is safe enough to hold it."""


KINDS: Final[dict[str, Kind]] = {
    "fact": Kind("something to know, such as an address or a customer number", False, True, 86_400),
    "test-account": Kind("a sign-in to a site for tests", True, False, 86_400),
    "service-key": Kind("a key or a sign-in for a service", True, True),
    "unsorted": Kind("from a card without a name, until somebody sorts it", True, True),
    "live-sign-in": Kind("a sign-in to a site that customers use", True, True, ready=False),
    "release-key": Kind("a key that only a release may use", True, True, ready=False),
}  # fmt: skip
"""The one place that says what each kind allows."""
USERS: Final = policy.KEEPERS
"""Who may use the vault if `users` in vault.toml does not name others."""
OLDER_S: Final = 7 * 86_400
"""How long the value before the present one is kept."""
USES_S: Final = 366 * 86_400
ANSWER_S: Final = 30.0
PROTOCOL: Final = 1
NAME: Final = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,58}[a-z0-9])?")
FIELD: Final = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_CALL: Final = 'exec "$HOME/.local/bin/harness" vault answer; exit 127'
_TABLES: Final = """
    CREATE TABLE IF NOT EXISTS entries(
        name TEXT PRIMARY KEY, kind TEXT NOT NULL, what TEXT NOT NULL, projects TEXT NOT NULL, n INTEGER NOT NULL) STRICT;
    CREATE TABLE IF NOT EXISTS given(
        name TEXT NOT NULL, n INTEGER NOT NULL, page TEXT NOT NULL, fields TEXT NOT NULL, at INTEGER NOT NULL,
        agent TEXT NOT NULL, thread TEXT NOT NULL, machine TEXT NOT NULL, chat INTEGER NOT NULL,
        mark TEXT NOT NULL, broken_at INTEGER NOT NULL DEFAULT 0, until INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(name, n)) STRICT;
    CREATE TABLE IF NOT EXISTS uses(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL UNIQUE, name TEXT NOT NULL, n INTEGER NOT NULL,
        at INTEGER NOT NULL, agent TEXT NOT NULL, thread TEXT NOT NULL, machine TEXT NOT NULL, project TEXT NOT NULL,
        what TEXT NOT NULL, worked INTEGER) STRICT;
    CREATE INDEX IF NOT EXISTS uses_name ON uses(name, id);
    CREATE INDEX IF NOT EXISTS uses_at ON uses(at);
    CREATE INDEX IF NOT EXISTS given_until ON given(until) WHERE until > 0;
    CREATE INDEX IF NOT EXISTS given_mark ON given(mark);
    CREATE INDEX IF NOT EXISTS given_page ON given(page) WHERE page != '';
"""
LATER: Final = 2000
"""How many of these lines go over at once."""
PAGE: Final = 50
"""How many entries."""
MOVE_S: Final = 120.0
RETRY_S: Final = 3600
"""How long something waits here after the keeper has refused it. Each try is a way to another machine and back."""
_HERE: Final = """
    CREATE TABLE IF NOT EXISTS later(id INTEGER PRIMARY KEY AUTOINCREMENT, what TEXT NOT NULL, row TEXT NOT NULL) STRICT;
    CREATE TABLE IF NOT EXISTS typed(
        thread TEXT NOT NULL, at TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(thread, at, name)) STRICT;
"""
"""What a machine still has to tell the keeper: that something was used, whether it worked, and what a person has given
meanwhile (its value is sealed in `creds`). And under which names lies what a person has typed into a message here."""


def _no(code: str, **detail: int | str) -> HarnessError:
    return HarnessError("vault_" + code, detail=detail)


# ---- Who asks, and what the settings say -----------------------------------------------------------------------------


class Who(NamedTuple):
    agent: str
    """The provider, or ``shell`` for a person at a terminal."""
    thread: str
    machine: str
    project: str


def who(conf: paths.HarnessPaths) -> Who:
    project = radar.canonical_workspace(Path.cwd()).name
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    # Under the name that people and the other machines know, because somebody looks for it when a machine is gone.
    machine = neighbours.name_here(conf.state) or socket.gethostname()
    return Who(stores.caller(), thread, machine, project)


class Settings(NamedTuple):
    keeper: str
    users: tuple[str, ...]
    never: tuple[str, ...]
    """Who gets no value at all, also not from a card of its own."""
    take: tuple[str, ...]
    """From where something goes in by itself: what is typed into a ``card``, and into the ``chat``."""


TAKES: Final = ("card", "chat")


def settings(conf: paths.HarnessPaths) -> Settings:
    """vault.toml in the harness's folder for settings. A file of its own, because an older harness refuses all of host.toml
    for one part that it does not know."""
    try:
        said: Row = tomllib.loads((host.read(conf.vault_toml) or b"").decode())
    except HarnessError, ValueError:
        raise _no("settings", key="the file") from None
    return checked(conf, said)


def checked(conf: paths.HarnessPaths, said: Row) -> Settings:
    if unknown := said.keys() - {"keeper", *_LISTS}:
        raise _no("settings", key=min(unknown))
    keeper = said.get("keeper", "")
    if not isinstance(keeper, str) or (keeper and keeper not in machines.load(conf)):
        raise _no("settings", key="keeper")
    lists: list[tuple[str, ...]] = []
    for key, (known, unsaid) in _LISTS.items():
        value = said.get(key, unsaid)
        if not isinstance(value, list | tuple) or not known.issuperset(
            cast(Sequence[Any], value)
        ):
            raise _no("settings", key=key)
        lists.append(tuple(cast(Sequence[str], value)))
    return Settings(keeper, *lists)


_LISTS: Final[dict[str, tuple[frozenset[str], tuple[str, ...]]]] = {
    "users": (policy.READERS, USERS),
    "never": (policy.READERS - {"any", "shell"}, ()),
    "take": (frozenset(TAKES), TAKES),
}
"""What each list may name, and what counts if it is not there."""


def may(conf: paths.HarnessPaths, agent: str) -> bool:
    said = settings(conf)
    return agent not in said.never and ("any" in said.users or agent in said.users)


def _may(conf: paths.HarnessPaths, me: Who, do: str) -> None:
    """Whoever asks for something. What a person gives goes in, whichever agent has opened the card."""
    if do != "take" and not may(conf, me.agent):
        raise _no("not_for_you", agent=me.agent)


# ---- The store behind ------------------------------------------------------------------------------------------------


def _key(name: str, n: int) -> str:
    return f"vault:{name}:{n}"


def _kept(conf: paths.HarnessPaths, name: str, n: int, values: Row) -> None:
    creds.put(
        conf,
        _key(name, n),
        scope="vault",
        label="Held by harness vault",
        secret_bytes=json.dumps(values).encode(),
        ttl_days=creds.NO_END,
        # A keychain of the desktop stays closed for whoever comes over ssh.
        backend="openssl-sealed",
    )


def _read(conf: paths.HarnessPaths, name: str, n: int) -> dict[str, str]:
    try:
        return json.loads(creds.reveal(conf, _key(name, n)))
    except HarnessError as exc:
        # The list knows it and the store does not, or cannot open it.
        raise _no("value_lost", why=exc.code) from None


def _gone(conf: paths.HarnessPaths, name: str, n: int) -> None:
    creds.delete(conf, _key(name, n))


# ---- The list ---------------------------------------------------------------------------------------------------------


@contextmanager
def _db(
    conf: paths.HarnessPaths, name: str = "vault", tables: str = _TABLES
) -> Generator[sqlite3.Connection]:
    """One change or one look, whole or not at all."""
    path = conf.ensure_state_dir(conf.state / "vault") / f"{name}.sqlite3"
    db = files.open_sqlite(path, write=True, isolation_level=None)
    try:
        os.chmod(path, files.FILE_MODE)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            for one in tables.split(";"):
                # harness: allow-loop-io the few statements that make a new list
                db.execute(one)
            db.execute(f"PRAGMA user_version={PROTOCOL}")
        yield db
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")
        db.close()


_ONE: Final = """
    SELECT e.*, g.page, g.fields, g.at, g.agent, g.thread, g.machine, g.chat, g.broken_at
      FROM entries e JOIN given g ON g.name = e.name AND g.n = e.n
"""


def _entry(db: sqlite3.Connection, name: str) -> sqlite3.Row:
    if not NAME.fullmatch(name):
        raise _no("name")
    row = db.execute(_ONE + " WHERE e.name = ?", (name,)).fetchone()
    if row is None:
        raise _no("unknown")
    return row


def _in_project(row: sqlite3.Row, me: Who) -> None:
    if KINDS[row["kind"]].bound and me.project not in json.loads(row["projects"]):
        raise _no("other_project", project=me.project)


def _used(name: str, n: int, me: Who, what: str) -> list[Any]:
    ref = uuid.uuid4().hex
    return [ref, name, n, int(time.time()), *me, " ".join(what.split())[:200]]


_NOTE_USE: Final = """
    INSERT INTO uses(ref, name, n, at, agent, thread, machine, project, what) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(ref) DO NOTHING
"""


def _noted(db: sqlite3.Connection, name: str, n: int, me: Who, what: str) -> str:
    """Written down before anything is given out. If it can't be, nothing is."""
    row = _used(name, n, me, what)
    db.execute(_NOTE_USE, row)
    return row[0]


def _tidy(conf: paths.HarnessPaths, db: sqlite3.Connection) -> None:
    """Older values whose week is over, and uses of more than a year ago."""
    now = int(time.time())
    over = "SELECT name, n FROM given WHERE until > 0 AND until <= ?"
    for name, n in db.execute(over, (now,)).fetchall():
        _gone(conf, name, n)
    db.execute("DELETE FROM given WHERE until > 0 AND until <= ?", (now,))
    db.execute("DELETE FROM uses WHERE at < ?", (now - USES_S,))


def _checked_page(page: str) -> str:
    """An address where a password may be typed: encrypted, or on this machine."""
    if not page:
        return ""
    try:
        at = urlsplit(page)
        near = at.hostname in ("localhost", "127.0.0.1", "::1")
        good = at.scheme == "https" or (at.scheme == "http" and near)
        good = good and bool(at.hostname) and at.username is None and at.port != 0
    except ValueError:
        good = False
    if not good or not page.isprintable() or " " in page:
        raise _no("page")
    return page


def _renewed(conf: paths.HarnessPaths, old: sqlite3.Row, me: Who, said: Row) -> Row:
    """What is given under a name that is there already: whatever it does not name stays as it was. Mostly somebody gives
    a new password, and says nothing of the user, the page and the projects."""
    said = dict(said)
    before = cast(dict[str, bool], json.loads(old["fields"]))
    missing = before.keys() - said["fields"].keys()
    if hidden := [one for one in sorted(missing) if before[one]]:
        raise _no("missing", field=hidden[0])
    if missing:
        values = _read(conf, old["name"], old["n"])
        said["fields"] = said["fields"] | {one: values[one] for one in missing}
        said["shown"] = [*said["shown"], *missing]
    return _unsaid(old, me, said)


def _unsaid(old: sqlite3.Row, me: Who, said: Row) -> Row:
    """What an entry is, where nobody says it anew. And whether this one may say it."""
    said, projects = dict(said), json.loads(old["projects"])
    for one, value in (("kind", old["kind"]), ("what", old["what"])):
        said[one] = said[one] or value
    said["page"] = old["page"] if said["page"] is None else said["page"]
    said["projects"] = said["projects"] or projects
    if me.agent != "shell":
        wider = not {*said["projects"]} <= {*projects}
        other = said["kind"] != old["kind"] and old["kind"] != "unsorted"
        if other or (KINDS[old["kind"]].bound and wider):
            raise _no("loosened")
    return said


def _give(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    name = str(said["name"])
    if not NAME.fullmatch(name):
        raise _no("name")
    with _db(conf) as db:
        _tidy(conf, db)
        old = db.execute(_ONE + " WHERE e.name = ?", (name,)).fetchone()
        return _given(conf, db, me, _renewed(conf, old, me, said) if old else said)


class Whole(NamedTuple):
    """What may be kept, looked at once."""

    values: dict[str, str]
    shown: set[str]
    what: str
    page: str

    @property
    def fields(self) -> str:
        return json.dumps({one: one not in self.shown for one in sorted(self.values)})

    @property
    def says(self) -> set[str]:
        """What may be read beside something hidden, such as the user."""
        some = len(self.shown) < len(self.values)
        return {self.values[one] for one in self.shown if some}


def _whole(said: Row) -> Whole:
    kind = str(said["kind"])
    values, shown = cast(dict[str, str], said["fields"]), {*said["shown"]}
    if kind not in KINDS:
        raise _no("kind")
    if not KINDS[kind].ready:
        raise _no("not_ready", kind=kind)
    if not values or not all(FIELD.fullmatch(one) for one in values):
        raise _no("field")
    if not all(value.strip() for value in values.values()):
        raise _no("empty")
    if len(json.dumps(values).encode()) > 65_536:
        raise _no("too_large")
    if shown - values.keys():
        raise _no("field")
    if KINDS[kind].hidden == (shown == values.keys()):
        # A fact with something hidden in it is no fact, and a key of which all may be read is no key.
        raise _no("hidden" if KINDS[kind].hidden else "fact_hidden")
    what, page = (
        " ".join(str(said["what"]).split()),
        _checked_page(str(said["page"] or "")),
    )
    if not what or not what.isprintable() or len(what) > 200:
        raise _no("what")
    if any(value in what or value in page for value in _hidden(values, shown)):
        raise _no("value_in_words")
    return Whole(values, shown, what, page)


def _next(db: sqlite3.Connection, name: str) -> int:
    """A number never comes back, also when the name was taken out meanwhile."""
    most = "SELECT max(n) FROM (SELECT n FROM given WHERE name = ?1 UNION ALL SELECT n FROM uses WHERE name = ?1)"
    return (db.execute(most, (name,)).fetchone()[0] or 0) + 1


_NOTE_GIVEN: Final = """
    INSERT INTO given(name, n, page, fields, mark, at, agent, thread, machine, chat, broken_at, until)
    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _given(conf: paths.HarnessPaths, db: sqlite3.Connection, me: Who, said: Row) -> Row:
    name, one, now = str(said["name"]), _whole(said), int(time.time())
    n, projects = _next(db, name), sorted({*said["projects"]} or {me.project})
    _kept(conf, name, n, one.values)
    mark = _mark(conf, one.values, one.shown)
    older = db.execute(
        "UPDATE given SET until = ? WHERE name = ? AND until = 0", (now + OLDER_S, name)
    )
    chat = int(bool(said["chat"]))
    db.execute(
        _NOTE_GIVEN,
        (name, n, one.page, one.fields, mark, now, *me[:3], chat, 0, 0),
    )
    db.execute(
        "INSERT OR REPLACE INTO entries VALUES(?, ?, ?, ?, ?)",
        (name, said["kind"], one.what, json.dumps(projects), n),
    )
    return {"name": name, "new": not older.rowcount}


def _mark(
    conf: paths.HarnessPaths, values: Mapping[str, str], shown: Collection[str]
) -> str:
    """The same for the same hidden values, and of no use to anybody who does not have the key that lies in the store."""
    try:
        key = _read(conf, "marks", 0)["key"]
    except HarnessError:
        key = secrets.token_hex(32)
        _kept(conf, "marks", 0, {"key": key})
    said = json.dumps(sorted(_hidden(values, shown) or values.values()))
    return hmac.new(bytes.fromhex(key), said.encode(), hashlib.sha256).hexdigest()


def _slug(label: str) -> str:
    plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return words[:50].strip("-") or "given"


def _mine(row: sqlite3.Row, me: Who) -> bool:
    return not KINDS[row["kind"]].bound or me.project in json.loads(row["projects"])


def _says(conf: paths.HarnessPaths, row: sqlite3.Row) -> set[str]:
    """What may be read of an entry, such as the user. Nothing if its value is lost."""
    open_ = [one for one, hidden in json.loads(row["fields"]).items() if not hidden]
    if not open_:
        return set()
    try:
        values = _read(conf, row["name"], row["n"])
    except HarnessError:
        return set()
    return {values[one] for one in open_}


def _alike(
    conf: paths.HarnessPaths, row: sqlite3.Row, page: str, says: Collection[str]
) -> bool:
    """Of two with the same hidden value: whether nothing says that they are two accounts, or one on two sites."""
    if row["page"] and page and row["page"] != page:
        return False
    return not says or {*says} <= _says(conf, row)


def _free(db: sqlite3.Connection, name: str) -> str:
    """This name, or with a number behind it if somebody else has it."""
    like = "SELECT name FROM entries WHERE name = ? OR name GLOB ?"
    found = db.execute(like, (name, name[:50] + "*")).fetchall()
    taken, free, count = {row["name"] for row in found}, name, 2
    while free in taken:
        tail, count = f"-{count}", count + 1
        free = name[: 60 - len(tail)].rstrip("-.") + tail
    return free


def _same_account(
    conf: paths.HarnessPaths, db: sqlite3.Connection, me: Who, name: str, said: Row
) -> sqlite3.Row | None:
    """The entry for which this is a new value. Nobody has said so, so it has to be sure: a wrong guess would put one
    account in the place of another."""
    values, shown = cast(dict[str, str], said["fields"]), {*said["shown"]}
    fields = {one: one not in shown for one in values}
    says = {values[one] for one in shown}
    near = db.execute(
        _ONE + " WHERE (g.page != '' AND g.page = ?) OR e.name = ? ORDER BY e.name",
        (said["page"], name),
    ).fetchall()
    for row in near:
        if json.loads(row["fields"]) != fields or not _mine(row, me):
            continue
        if row["page"] and said["page"] and row["page"] != said["page"]:
            continue
        here = shown and row["page"] and said["page"]
        if (here or row["broken_at"]) and says == _says(conf, row):
            return row
    return None


def _take(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What a person gave without a name for it. The same thing twice is one entry."""
    values, shown = cast(dict[str, str], said["fields"]), {*said["shown"]}
    said = said | {"kind": "unsorted" if _hidden(values, shown) else "fact"}
    try:
        said["page"] = _checked_page(str(said["page"]))
    except HarnessError:
        # Whoever opened the card wrote something else there. The value is worth more than that.
        said["page"] = ""
    mark, base = _mark(conf, values, shown), _slug(str(said["label"]))
    with _db(conf) as db:
        _tidy(conf, db)
        says = {values[one] for one in shown if len(shown) < len(values)}
        for row in db.execute(_ONE + " WHERE g.mark = ?", (mark,)).fetchall():
            if _mine(row, me) and _alike(conf, row, said["page"], says):
                page = (
                    "UPDATE given SET page = ? WHERE name = ? AND n = ? AND page = ''"
                )
                # harness: allow-loop-io once, and then it returns
                db.execute(page, (said["page"], row["name"], row["n"]))
                state = "broken" if row["broken_at"] else "known"
                return {"name": row["name"], "state": state}
        if old := _same_account(conf, db, me, base, said):
            kept: Row = {"kind": "", "what": "", "page": None, "projects": []}
            new = said | kept | {"name": old["name"]}
            _given(conf, db, me, _renewed(conf, old, me, new))
            return {"name": old["name"], "state": "renewed"}
        name = _free(db, base)
        _given(conf, db, me, said | {"name": name, "projects": []})
    return {"name": name, "state": "new"}


def _sort(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """Its name, its kind and what it is for, from somebody who knows. Under a name that is there it is the new value."""
    name, to = str(said["name"]), str(said["to"])
    if not NAME.fullmatch(to):
        raise _no("name")
    with _db(conf) as db:
        row = _entry(db, name)
        _in_project(row, me)
        values, fields = _read(conf, name, row["n"]), json.loads(row["fields"])
        hidden = [one for one, is_hidden in fields.items() if is_hidden]
        if called := str(said["field"]):
            if len(hidden) != 1:
                raise _no("which_field")
            values = {called if k in hidden else k: v for k, v in values.items()}
        shown = [one for one, is_hidden in fields.items() if not is_hidden]
        new = {
            **{"name": to, "kind": said["kind"], "what": said["what"]},
            **{"fields": values | said["fields"], "chat": row["chat"]},
            **{"shown": [*{*shown, *said["fields"]}], "projects": said["projects"]},
            "page": said["page"],
        }
        old = db.execute(_ONE + " WHERE e.name = ?", (to,)).fetchone()
        if old and to != name:
            _in_project(old, me)
            new = _renewed(conf, old, me, new)
        else:
            new = _unsaid(row, me, new)
        _given(conf, db, me, new)
        if to != name:
            _dropped(conf, db, me, name, f"now {to}")
    return {"name": to}


def _hidden(values: Mapping[str, str], shown: Collection[str]) -> list[str]:
    return [value for one, value in values.items() if one not in shown]


def _open(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    with _db(conf) as db:
        row = _entry(db, str(said["name"]))
        _in_project(row, me)
        if not KINDS[row["kind"]].ready:
            raise _no("not_ready", kind=row["kind"])
        if row["broken_at"]:
            raise _no("broken")
        use = _noted(db, row["name"], row["n"], me, str(said["what"]))
    values = _read(conf, row["name"], row["n"])
    hidden = [one for one, is_hidden in json.loads(row["fields"]).items() if is_hidden]
    more = {"page": row["page"], "use": use, **_copy_for(row, me)}
    return {"fields": values, "hidden": hidden, **more}


def _copy_for(row: sqlite3.Row, me: Who) -> Row:
    """How long the machine that asks may go on with it on its own, and for which project."""
    kind = KINDS[row["kind"]]
    project = me.project if kind.bound else ""
    return {"n": row["n"], "copy_s": kind.copy_s, "project": project}


def _facts(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What may be read of an entry, also of one that has a password too."""
    with _db(conf) as db:
        row = _entry(db, str(said["name"]))
        _in_project(row, me)
    open_ = [one for one, hidden in json.loads(row["fields"]).items() if not hidden]
    if not open_:
        raise _no("nothing_to_read")
    values = _read(conf, row["name"], row["n"])
    return {"fields": {one: values[one] for one in open_}, **_copy_for(row, me)}


def _later(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What was used, also while nobody could tell us, and whether it worked. Saying it twice changes nothing."""
    now = int(time.time())
    worked = [(int(bool(ok)), str(ref)) for ref, ok in said["worked"]]
    broken = [(now, ref) for ok, ref in worked if not ok]
    with _db(conf) as db:
        db.executemany(_NOTE_USE, said["used"])
        db.executemany("UPDATE uses SET worked = ? WHERE ref = ?", worked)
        # Of the value that was used. Somebody may have given another one meanwhile. And only a new one repairs it: a yes
        # that comes after a no is from a use that began before.
        db.executemany(
            "UPDATE given SET broken_at = ? WHERE broken_at = 0 AND (name, n) = (SELECT name, n FROM uses WHERE ref = ?)",
            broken,
        )
    return {}


def _said(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """Whether it worked, from somebody who gave it to a command: of the last use of this thread."""
    last = "SELECT ref FROM uses WHERE name = ? AND thread = ? AND machine = ? AND what LIKE 'command %' ORDER BY id DESC"
    with _db(conf) as db:
        name = _entry(db, str(said["name"]))["name"]
        row = db.execute(last + " LIMIT 1", (name, me.thread, me.machine)).fetchone()
    if row is None:
        raise _no("not_used")
    return _later(conf, me, {"used": [], "worked": [(row["ref"], said["ok"])]})


def _dropped(
    conf: paths.HarnessPaths, db: sqlite3.Connection, me: Who, name: str, why: str
) -> None:
    all_ = db.execute("SELECT n FROM given WHERE name = ?", (name,)).fetchall()
    for (n,) in all_:
        # The values go first. If this is cut off, the name is still there, and the same command ends it.
        _gone(conf, name, n)
    _noted(db, name, max(n for (n,) in all_), me, why)
    db.execute("DELETE FROM given WHERE name = ?", (name,))
    db.execute("DELETE FROM entries WHERE name = ?", (name,))


def _take_out(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    with _db(conf) as db:
        name = _entry(db, str(said["name"]))["name"]
        _dropped(conf, db, me, name, "taken out")
    return {"name": name}


def _back(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """The value before this one is the present one again, and this one goes in a week."""
    with _db(conf) as db:
        _tidy(conf, db)
        row = _entry(db, str(said["name"]))
        name, n = row["name"], row["n"]
        older = "SELECT max(n) FROM given WHERE name = ? AND n < ?"
        before = db.execute(older, (name, n)).fetchone()[0]
        if before is None:
            raise _no("no_older")
        change = "UPDATE given SET until = ? WHERE name = ? AND n = ?"
        db.execute(change, (int(time.time()) + OLDER_S, name, n))
        db.execute(change, (0, name, before))
        db.execute("UPDATE entries SET n = ? WHERE name = ?", (before, name))
        _noted(db, name, before, me, "the older value again")
    return {"name": name}


_LIST: Final = f"""
    SELECT o.*, u.at AS used_at, u.agent AS used_by, u.machine AS used_on, u.what AS used_for, u.worked,
           (SELECT count(*) FROM uses c WHERE c.name = o.name) AS uses,
           (SELECT max(w.at) FROM uses w WHERE w.name = o.name AND w.n = o.n AND w.worked = 1) AS worked_at
      FROM ({_ONE}) o LEFT JOIN uses u ON u.id = (SELECT max(x.id) FROM uses x WHERE x.name = o.name)
     ORDER BY o.name
"""


def _list(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    with _db(conf) as db:
        rows = [dict(row) for row in db.execute(_LIST)]
    for row in rows:
        fields = cast(dict[str, bool], json.loads(row["fields"]))
        row |= {"fields": fields, "projects": json.loads(row["projects"])}
    return {"entries": rows}


def _uses(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """The newest first. Of a machine each name once and none left out, for the day on which it is stolen."""
    name, machine = str(said["name"]), str(said["machine"])
    most = max(1, min(int(said["most"]), 1000))
    with _db(conf) as db:
        if machine:
            rows = db.execute(
                """SELECT *, max(id) AS id, count(*) AS uses FROM uses WHERE machine = ?1 AND (?2 = '' OR name = ?2)
                    GROUP BY name ORDER BY id DESC""",
                (machine, name),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM uses WHERE ?1 = '' OR name = ?1 ORDER BY id DESC LIMIT ?2",
                (name, most),
            ).fetchall()
        others: list[str] = []
        if not rows:
            known = db.execute("SELECT DISTINCT machine FROM uses ORDER BY machine")
            others = [str(row["machine"]) for row in known]
    return {"uses": [dict(row) for row in rows], "machines": others}


def _hello(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """Which vault this is, whatever the others call its machine, and whether it is one that itself asks another."""
    with _db(conf) as db:
        count = db.execute("SELECT count(*) FROM entries").fetchone()[0]
        id_ = _mark(conf, {"id": "vault"}, ())[:16]
    return {"id": id_, "keeper": settings(conf).keeper, "entries": count}


def hello(conf: paths.HarnessPaths) -> Row:
    me = who(conf)
    _may(conf, me, "hello")
    return _hello(conf, me, {})


def _move(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What another machine has kept until now. Each entry has an answer of its own: under which name and numbers it is
    here, or why not. Nothing that is here is changed by it, except that a value that did not work there is broken."""
    done: dict[str, Row] = {}
    with _db(conf) as db:
        for one in cast(list[Row], said["entries"]):
            # harness: allow-loop-io a page of what one machine hands over once
            db.execute("SAVEPOINT one")
            try:
                done[one["name"]] = _moved(conf, db, one)
            except HarnessError as exc:
                # harness: allow-loop-io as above
                db.execute("ROLLBACK TO one")
                done[one["name"]] = {"no": exc.code}
    return {"names": done}


def _moved(conf: paths.HarnessPaths, db: sqlite3.Connection, one: Row) -> Row:
    values = cast(list[Row], one["values"])
    if not NAME.fullmatch(one["name"]):
        raise _no("name")
    all_ = [(value, _whole(one | value)) for value in values]
    now, whole = next(pair for pair in all_ if not pair[0]["until"])
    bound, projects = KINDS[one["kind"]].bound, {*one["projects"]}
    # Also an older value of an entry: then the machine that hands it over is behind.
    known = """SELECT g.*, e.kind, e.projects FROM given g JOIN entries e ON e.name = g.name WHERE g.mark = ?
                ORDER BY g.until > 0, g.name"""
    mark = _mark(conf, whole.values, whole.shown)
    for row in db.execute(known, (mark,)).fetchall():
        narrow = KINDS[row["kind"]].bound
        if narrow and not (bound and projects <= {*json.loads(row["projects"])}):
            continue
        if _alike(conf, row, whole.page, whole.says):
            if now["broken_at"]:
                broken = "UPDATE given SET broken_at = ? WHERE name = ? AND n = ? AND broken_at = 0"
                # harness: allow-loop-io once, and then it returns
                db.execute(broken, (now["broken_at"], row["name"], row["n"]))
            return {"name": row["name"], "n": {str(now["n"]): row["n"]}}
    name, numbers, rows = _free(db, one["name"]), dict[str, int](), list[Row | Any]()
    for n, (value, it) in enumerate(all_, _next(db, name)):
        # harness: allow-loop-io this value and the one before it
        _kept(conf, name, n, it.values)
        mark = _mark(conf, it.values, it.shown)
        rest = (value["at"], *value["by"], value["chat"])
        rows.append((name, n, it.page, it.fields, mark, *rest, value["broken_at"], value["until"]))  # fmt: skip
        numbers[str(value["n"])] = n
    db.executemany(_NOTE_GIVEN, rows)
    entry = (name, one["kind"], whole.what, json.dumps(sorted(projects)))
    db.execute("INSERT INTO entries VALUES(?, ?, ?, ?, ?)", (*entry, numbers[str(now["n"])]))  # fmt: skip
    return {"name": name, "n": numbers}


_DO: Final = {
    "hello": _hello,
    "move": _move,
    "give": _give,
    "take": _take,
    "sort": _sort,
    "open": _open,
    "read": _facts,
    "later": _later,
    "said": _said,
    "take-out": _take_out,
    "back": _back,
    "list": _list,
    "uses": _uses,
}


# ---- Here, or on the machine that keeps it --------------------------------------------------------------------------


def _ask(conf: paths.HarnessPaths, do: str, **said: Any) -> Row:
    me, keeper = who(conf), settings(conf).keeper
    if not keeper:
        _may(conf, me, do)
        return _DO[do](conf, me, said)
    name = str(said.get("name", ""))
    if do not in ("open", "read"):
        try:
            _hand_over(conf, me, keeper)
            return far(conf, me, keeper, do, said)
        finally:
            if do not in ("list", "uses"):
                # It is another one now, or none, also if the answer got lost.
                _forget(conf, name)
                _forget(conf, str(said.get("to", "")))
    try:
        _hand_over(conf, me, keeper)
        got = far(conf, me, keeper, do, said)
    except HarnessError as exc:
        if exc.code != "vault_keeper_silent":
            _forget(conf, name)
            raise
        if (copy := _copy(conf, me, do, name)) is None:
            raise
        if do == "open":
            used = _used(name, copy["n"], me, str(said["what"]))
            _put_by(conf, "used", used)
            copy["use"] = used[0]
        return copy
    if got["copy_s"]:
        _copied(conf, me, do, name, got)
    return got


# A sealed copy, for as long as the keeper said, and only for those who got the value from it.


def _copy_key(do: str, name: str) -> str:
    return f"vault-copy:{do}:{name}"


def _lies_here(conf: paths.HarnessPaths, do: str, name: str) -> Row:
    try:
        return json.loads(creds.reveal(conf, _copy_key(do, name)))
    except HarnessError:
        return {"n": 0, "may": {}}


def _copied(conf: paths.HarnessPaths, me: Who, do: str, name: str, got: Row) -> None:
    old = _lies_here(conf, do, name)
    may = cast(dict[str, int], old["may"]) if old["n"] == got["n"] else {}
    may |= {f"{me.agent}/{got['project']}": int(time.time()) + int(got["copy_s"])}
    creds.put(
        conf,
        _copy_key(do, name),
        scope="vault",
        label="A copy for harness vault while its keeper is silent",
        secret_bytes=json.dumps(got | {"may": may}).encode(),
        ttl_days=creds.MIN_TTL_DAYS,
        backend="openssl-sealed",
    )


def _copy(conf: paths.HarnessPaths, me: Who, do: str, name: str) -> Row | None:
    found = _lies_here(conf, do, name)
    may = cast(dict[str, int], found["may"])
    if max(may.values(), default=0) <= time.time():
        _forget(conf, name)
        return None
    mine = [may.get(f"{me.agent}/{one}", 0) for one in ("", me.project)]
    return found if max(mine) > time.time() else None


def _forget(conf: paths.HarnessPaths, name: str) -> None:
    if NAME.fullmatch(name):
        for do in ("open", "read"):
            creds.delete(conf, _copy_key(do, name))


# What the keeper has to hear is written down here first, so nothing is lost when it does not answer.


def _put_by(conf: paths.HarnessPaths, what: str, row: Sequence[Any]) -> None:
    with _db(conf, "here", _HERE) as db:
        add = "INSERT INTO later(what, row) VALUES(?, ?)"
        db.execute(add, (what, json.dumps(row)))


def _hand_over(conf: paths.HarnessPaths, me: Who, keeper: str) -> bool:
    """In the order in which it happened, and before anything else is asked: a value that did not work here is not given
    out again. If the keeper is silent, that is said, and so nobody has to wait for it twice. Says whether there may be
    more."""
    if not (conf.state / "vault" / "here.sqlite3").exists():
        return False
    with _db(conf, "here", _HERE) as db:
        some = "SELECT * FROM later ORDER BY id LIMIT ?"
        rows = db.execute(some, (LATER,)).fetchall()
    if not rows:
        return False
    said: Row = {"used": [], "worked": [], "take": []}
    for row in rows:
        said[row["what"]].append(json.loads(row["row"]))
    takes = cast(list[list[Any]], said.pop("take"))
    if said["used"] or said["worked"]:
        try:
            far(conf, me, keeper, "later", said)
        except HarnessError as exc:
            if exc.code == "vault_keeper_silent":
                raise
            # Whoever may not use the vault cannot hand anything over either. The next one does.
            return False
    with _db(conf, "here", _HERE) as db:
        over = "DELETE FROM later WHERE id <= ? AND what != 'take'"
        db.execute(over, (rows[-1]["id"],))
    # Rarely more than one: what a person has typed while the keeper was silent.
    for take in takes:
        if len(take) == 3 or take[4] <= time.time():
            _handed(conf, keeper, *take[:3])
    return len(rows) == LATER


def _handed(
    conf: paths.HarnessPaths, keeper: str, key: str, given_by: Sequence[str], at: str
) -> None:
    """What a person has typed goes from here only when the keeper has it, or when it cannot be opened here any more."""
    giver, name, mine = Who(*given_by), "", "what = 'take' AND instr(row, ?)"
    try:
        said = json.loads(creds.reveal(conf, key))
    except HarnessError as exc:
        if exc.code != "creds_not_found":
            raise
    else:
        try:
            name = far(conf, giver, keeper, "take", said)["name"]
        except HarnessError as exc:
            if exc.code == "vault_keeper_silent":
                raise
            # Its disk is full, or its harness is older. `held` says it, and it is tried again.
            again = json.dumps([key, giver, at, exc.code, int(time.time()) + RETRY_S])
            with _db(conf, "here", _HERE) as db:
                db.execute(f"UPDATE later SET row = ? WHERE {mine}", (again, key))
            return
    with _db(conf, "here", _HERE) as db:
        db.execute(f"DELETE FROM later WHERE {mine}", (key,))
        if name and at:
            typed = "INSERT OR IGNORE INTO typed VALUES(?, ?, ?)"
            db.execute(typed, (giver.thread, at, name))
    creds.delete(conf, key)


def held(conf: paths.HarnessPaths) -> list[str]:
    """For each thing that a person has typed here and that the keeper did not take: what it said."""
    if not (conf.state / "vault" / "here.sqlite3").exists():
        return []
    with _db(conf, "here", _HERE) as db:
        rows = db.execute("SELECT row FROM later WHERE what = 'take' ORDER BY id")
        takes = [cast(list[Any], json.loads(row["row"])) for row in rows]
    return [str(take[3]) for take in takes if len(take) > 3]


def far(
    conf: paths.HarnessPaths,
    me: Who,
    keeper: str,
    do: str,
    said: Row,
    limit: float = ANSWER_S,
) -> Row:
    there = machines.reach(machines.load(conf)[keeper])
    data = json.dumps({"v": PROTOCOL, "do": do, "who": me, "said": said}).encode()
    if there.shell:
        data = f"{_CALL}\n".encode() + data
    with subprocess.Popen(
        [*there.reach, there.shell or _CALL],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        try:
            out, _ = process.communicate(data, limit)
        except subprocess.TimeoutExpired:
            raise _no("keeper_silent", machine=keeper) from None
        finally:
            finish_group(process)
    with suppress(ValueError, IndexError, TypeError, AttributeError):
        answer = json.loads(out.splitlines()[-1])
        if "no" in answer:
            raise HarnessError(str(answer["no"]), detail=answer.get("detail") or {})
        return cast(Row, answer["yes"])
    old = process.returncode == 2
    raise _no("keeper_old" if old else "keeper_silent", machine=keeper)


# When a keeper is set, what this machine has kept until then goes there. It leaves here only when the keeper has said
# under which name it has it, so the same once more goes on where it was cut off.


def left(conf: paths.HarnessPaths) -> int:
    """How many entries still lie here although another machine keeps the vault."""
    if not settings(conf).keeper or not (conf.state / "vault/vault.sqlite3").exists():
        return 0
    with _db(conf) as db:
        return db.execute("SELECT count(*) FROM entries").fetchone()[0]


def hand_in(conf: paths.HarnessPaths, me: Who, keeper: str) -> Row:
    """All that lies here. Says how many entries, which have ``other`` names there, and which ``stay`` and why."""
    names: dict[str, str] = {}
    stay: dict[str, str] = {}
    if not (conf.state / "vault" / "vault.sqlite3").exists():
        return {"entries": 0, "other": {}, "stay": {}}
    after = ""
    while rows := _some(conf, after):
        after = rows[-1]["name"]
        good = [one for one in rows if one["values"]]
        stay |= {one["name"]: "vault_value_lost" for one in rows if not one["values"]}
        # harness: allow-loop-io a page of them each time
        got = far(conf, me, keeper, "move", {"entries": good}, MOVE_S)["names"]
        stay |= {name: to["no"] for name, to in got.items() if "no" in to}
        there = {name: to for name, to in got.items() if "no" not in to}
        # harness: allow-loop-io as above
        _gone_over(conf, there)
        names |= {name: to["name"] for name, to in there.items()}
    _gone_over(conf, {})
    while _hand_over(conf, me, keeper):
        pass
    other = {name: to for name, to in names.items() if name != to}
    with _db(conf, "here", _HERE) as db:
        new = "coalesce(json_extract(?, '$.\"' || name || '\"'), name)"
        db.execute(f"UPDATE OR IGNORE typed SET name = {new}", (json.dumps(other),))
    return {"entries": len(names), "other": other, "stay": stay}


def _some(conf: paths.HarnessPaths, after: str) -> list[Row]:
    """The next entries by their names, each with its values, the oldest first. Without any if the present one is lost."""
    with _db(conf) as db:
        _tidy(conf, db)
        next_ = "SELECT name FROM entries WHERE name > ? ORDER BY name LIMIT ?"
        rows = db.execute(
            f"""SELECT e.kind, e.what, e.projects, g.* FROM entries e JOIN given g ON g.name = e.name
                 WHERE e.name IN ({next_}) ORDER BY g.name, g.n""",
            (after, PAGE),
        ).fetchall()
    found: dict[str, Row] = {}
    lost: set[str] = set()
    for row in rows:
        new = {"name": row["name"], "kind": row["kind"], "what": row["what"]}
        more: Row = {"projects": json.loads(row["projects"]), "values": []}
        one = found.setdefault(row["name"], new | more)
        try:
            # harness: allow-loop-io each value is sealed by itself
            fields = _read(conf, row["name"], row["n"])
        except HarnessError:
            lost |= {row["name"]} if not row["until"] else set()
            continue
        hidden = cast(dict[str, bool], json.loads(row["fields"]))
        told = {one: row[one] for one in ("n", "page", "at", "chat", "broken_at", "until")}  # fmt: skip
        by = [row["agent"], row["thread"], row["machine"]]
        shown = [one for one, is_hidden in hidden.items() if not is_hidden]
        one["values"].append(told | {"by": by, "fields": fields, "shown": shown})
    for name in lost:
        found[name]["values"] = []
    return [*found.values()]


def _gone_over(conf: paths.HarnessPaths, there: Mapping[str, Row]) -> None:
    """Of these the keeper has said that it has them. Their uses go the usual way, and wait here until then. Without any:
    the uses of what was taken out long ago, and every sealed value that no list names any more."""
    add = "INSERT INTO later(what, row) VALUES(?, ?)"
    with _db(conf) as db, _db(conf, "here", _HERE) as here:
        for name, to in there.items():
            # harness: allow-loop-io a page of what goes over once
            rows = db.execute("SELECT * FROM uses WHERE name = ? ORDER BY id", (name,))
            # harness: allow-loop-io a page of what goes over once
            here.executemany(add, _lines(rows, to["name"], to["n"]))
        if not there:
            rows = db.execute(
                "SELECT * FROM uses WHERE name NOT IN (SELECT name FROM entries) ORDER BY id"
            )
            here.executemany(add, _lines(rows, "", {}))
            db.execute("DELETE FROM uses WHERE name NOT IN (SELECT name FROM entries)")
        gone = json.dumps([*there])
        for table in ("uses", "given", "entries"):
            # harness: allow-loop-io three tables
            db.execute(f"DELETE FROM {table} WHERE name IN (SELECT value FROM json_each(?))", (gone,))  # fmt: skip
        listed = {_key(name, n) for name, n in db.execute("SELECT name, n FROM given")}
    if there:
        return
    for one in creds.list_all(conf)["credentials"]:
        key = str(one["name"])
        if key.startswith("vault:") and key not in listed | {_key("marks", 0)}:
            # harness: allow-loop-io what is left of a hand-over
            creds.delete(conf, key)


def _lines(
    rows: Iterable[sqlite3.Row], name: str, numbers: Mapping[str, int]
) -> Iterable[tuple[str, str]]:
    """Uses, with the names and the numbers of the keeper. Of a value that it does not have, the number is 0."""
    for row in rows:
        n = numbers.get(str(row["n"]), 0)
        who_ = [row["agent"], row["thread"], row["machine"], row["project"]]
        used = [row["ref"], name or row["name"], n, row["at"], *who_, row["what"]]
        yield "used", json.dumps(used)
        if row["worked"] is not None:
            yield "worked", json.dumps([row["ref"], row["worked"]])


def answer() -> int:
    """What another machine asks this one, which keeps the vault. Nothing but the answer goes out, and only here."""
    try:
        asked = json.load(sys.stdin.buffer)
        do = str(asked["do"])
        if asked["v"] != PROTOCOL or do not in (*_DO, "keeper"):
            raise _no("keeper_old")
        conf, me = paths.resolve(), Who(*(str(one) for one in asked["who"]))
        _may(conf, me, do)
        if do not in ("hello", "keeper") and (keeper := settings(conf).keeper):
            # What lies here is not the vault any more, and nobody would hear of it.
            raise _no("moved", machine=keeper)
        if do == "keeper":
            from harness_core import vault_keeper

            said: Row = {"yes": vault_keeper.set_here(conf, me, asked["said"])}
        else:
            said = {"yes": _DO[do](conf, me, asked["said"])}
    except HarnessError as exc:
        said = {"no": exc.code, "detail": dict(exc.detail)}
    except OSError, sqlite3.Error, ValueError, KeyError, TypeError:
        said = {"no": "vault_not_understood"}
    print(json.dumps(said))
    return 0


# ---- What others call -----------------------------------------------------------------------------------------------


@dataclass
class Entry:
    name: str
    page: str
    """Where to sign in. A password is typed only on a page of exactly this origin."""
    fields: dict[str, str] = field(repr=False)
    hidden: tuple[str, ...]
    version: int
    """Which of the values under this name it is. Whatever was made with another one, such as a kept session, is old."""
    _use: str
    _conf: paths.HarnessPaths = field(repr=False)

    def worked(self, ok: bool) -> None:
        """Say whether the site or service took it. After a no nobody gets it again until somebody gives another one, so
        no account is locked. Say nothing if nobody can know, for example when the site did not answer."""
        conf, me, keeper = self._conf, who(self._conf), settings(self._conf).keeper
        if not keeper:
            _later(conf, me, {"used": [], "worked": [(self._use, ok)]})
            return
        _put_by(conf, "worked", (self._use, ok))
        if not ok:
            _forget(conf, self.name)
        with suppress(HarnessError):
            _hand_over(conf, me, keeper)


@contextmanager
def using(conf: paths.HarnessPaths, name: str, *, what: str) -> Generator[Entry]:
    """One use. It is written down first, and refused if it may not be. Keep the values out of arguments, output and
    errors. Whoever leaves without a word on whether it worked has said nothing about the value."""
    got = _ask(conf, "open", name=name, what=what)
    hidden = tuple(got["hidden"])
    yield Entry(name, got["page"], got["fields"], hidden, got["n"], got["use"], conf)


def give(
    conf: paths.HarnessPaths,
    name: str,
    *,
    fields: Mapping[str, str],
    kind: str = "",
    what: str = "",
    shown: Collection[str] = (),
    projects: Collection[str] = (),
    page: str | None = None,
    chat: bool = False,
) -> Row:
    """Keep something under a name. What is there already stays for a week, and of it stays whatever is not said now: the
    kind, what it is for, the page, the projects, and the fields that agents may read. ``shown`` names those, ``chat``
    says that it was typed into a conversation, where it still stands."""
    more = {"fields": dict(fields), "shown": [*shown], "projects": [*projects]}
    return _ask(conf, "give", name=name, kind=kind, what=what, page=page, chat=chat, **more)  # fmt: skip


def take(
    conf: paths.HarnessPaths,
    label: str,
    *,
    what: str,
    fields: Mapping[str, str],
    shown: Collection[str] = (),
    page: str = "",
    at: str = "",
    chat: bool = False,
) -> Row:
    """Take in what a person has given without a name for it, whoever has asked for it. Says under which ``name`` it is
    and its ``state``: ``new``, ``known`` or ``broken`` if the same is there already, ``renewed``, or ``later`` if the
    keeper is silent and it waits here. ``at`` is the time of the message it was typed into, and ``chat`` says that it was
    a message if nobody knows which."""
    more = {"fields": dict(fields), "shown": [*shown], "page": page}
    said = {"label": label, "what": what, "chat": chat or bool(at), **more}
    try:
        got = _ask(conf, "take", **said)
    except HarnessError as exc:
        if exc.code != "vault_keeper_silent":
            raise
        key = f"vault-later:{uuid.uuid4().hex}"
        creds.put(
            conf,
            key,
            scope="vault",
            label="For harness vault, once its keeper answers",
            secret_bytes=json.dumps(said).encode(),
            ttl_days=creds.NO_END,
            backend="openssl-sealed",
        )
        _put_by(conf, "take", (key, who(conf), at))
        return {"name": "", "state": "later"}
    if at:
        with _db(conf, "here", _HERE) as db:
            typed = "INSERT OR IGNORE INTO typed VALUES(?, ?, ?)"
            db.execute(typed, (who(conf).thread, at, got["name"]))
    return got


def typed_names(conf: paths.HarnessPaths, thread: str, at: object) -> list[str]:
    """Under which names lies what a person typed into this message on this machine. No name also means: not yet."""
    path = conf.state / "vault" / "here.sqlite3"
    if not path.exists():
        return []
    with closing(files.open_sqlite(path)) as db:
        get = "SELECT name FROM typed WHERE thread = ? AND at = ? ORDER BY name"
        return [name for (name,) in db.execute(get, (thread, str(at)))]


def sort(
    conf: paths.HarnessPaths,
    name: str,
    to: str,
    *,
    kind: str = "",
    what: str = "",
    page: str | None = None,
    projects: Collection[str] = (),
    field: str = "",
    texts: Mapping[str, str] | None = None,
) -> None:
    """Put it under the name it belongs to. ``field`` names its one hidden field, ``texts`` adds what may be read."""
    more = {"projects": [*projects], "field": field, "fields": dict(texts or {})}
    _ask(conf, "sort", name=name, to=to, kind=kind, what=what, page=page, **more)


def read(conf: paths.HarnessPaths, name: str) -> dict[str, str]:
    """The fields that agents may read."""
    return _ask(conf, "read", name=name)["fields"]


def entries(conf: paths.HarnessPaths) -> list[Row]:
    """All of them with their last use, and no value."""
    return _ask(conf, "list")["entries"]


def uses(conf: paths.HarnessPaths, name: str = "", *, most: int = 50) -> list[Row]:
    return _ask(conf, "uses", name=name, machine="", most=most)["uses"]


def used_on(conf: paths.HarnessPaths, machine: str) -> tuple[list[Row], list[str]]:
    """Every name that this machine has used, once and with its last use. If there is none, the machines that have."""
    got = _ask(conf, "uses", name="", machine=machine, most=1)
    return got["uses"], got["machines"]


def worked(conf: paths.HarnessPaths, name: str, ok: bool) -> None:
    """Whether it worked in the command that this thread has run last with it. `Entry.worked` is the same for a use in
    here."""
    _ask(conf, "said", name=name, ok=ok)


def take_out(conf: paths.HarnessPaths, name: str) -> None:
    """From the one place where it is. A copy that another machine still has works there only while the keeper is silent,
    and not longer than its kind says."""
    _ask(conf, "take-out", name=name)


def back(conf: paths.HarnessPaths, name: str) -> None:
    """The older value again, within a week."""
    _ask(conf, "back", name=name)


class Place(NamedTuple):
    """Where a command finds a field: in the variable itself, or in a file that the variable names."""

    variable: str
    field: str = ""
    file: bool = False


def _field(entry: Entry, place: Place) -> str:
    if place.field:
        if place.field not in entry.fields:
            raise _no("no_such_field")
        return entry.fields[place.field]
    only = entry.hidden or tuple(entry.fields)
    if len(only) != 1:
        raise _no("which_field")
    return entry.fields[only[0]]


def run(
    conf: paths.HarnessPaths,
    name: str,
    command: Sequence[str],
    places: Sequence[Place],
    *,
    limit: float,
) -> int:
    """Give it to one command, and take it out of what the command prints."""
    if not command:
        raise _no("command")
    for place in places:
        creds.variable(place.variable)
    with (
        using(conf, name, what=f"command {Path(command[0]).name}") as entry,
        ExitStack() as stack,
    ):
        env = dict(os.environ)
        for place in places or [Place("VAULT_VALUE")]:
            value = _field(entry, place)
            if place.file:
                made = creds.private_file(conf, value.encode())
                env[place.variable] = str(stack.enter_context(made))
            else:
                env[place.variable] = value
        hide = [entry.fields[one] for one in entry.hidden]
        return masked.run(command, env=env, hide=hide, limit=limit)
