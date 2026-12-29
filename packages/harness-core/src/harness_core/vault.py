import json
import os
import sqlite3
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import creds, files, paths, vault_list, vault_rules
from harness_core.errors import HarnessError
from harness_core.vault_ask import Server
from harness_core.vault_list import NAME
from harness_core.vault_rules import (
    KINDS,
    TAKES,
    USERS,
    Kind,
    Row,
    Settings,
    Who,
    allow,
    may,
    no,
    settings,
    who,
)

__all__ = [
    "KINDS",
    "NAME",
    "TAKES",
    "USERS",
    "Entry",
    "Kind",
    "Listing",
    "Place",
    "Row",
    "Settings",
    "Site",
    "Who",
    "back",
    "give",
    "listing",
    "may",
    "read",
    "run",
    "settings",
    "site",
    "signed_in",
    "sort",
    "take",
    "take_out",
    "typed_names",
    "used_on",
    "uses",
    "using",
    "who",
    "worked",
]

BUSY_S: Final = 3.0
COMMANDS_S: Final = 30 * 86_400
TYPED: Final = 5000
_HERE: Final = (
    "CREATE TABLE IF NOT EXISTS typed(thread TEXT NOT NULL, at TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(thread, at, name)) STRICT",
    "CREATE TABLE IF NOT EXISTS commands("
    "thread TEXT NOT NULL, name TEXT NOT NULL, ref TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY(thread, name)) STRICT",
)  # fmt: skip


def _file(conf: paths.HarnessPaths) -> Path:
    return conf.state / "vault" / "here.sqlite3"


@contextmanager
def _here(conf: paths.HarnessPaths) -> Generator[sqlite3.Connection]:
    conf.ensure_state_dir(_file(conf).parent)
    db = files.open_sqlite(_file(conf), write=True, timeout=20, isolation_level=None)
    try:
        os.chmod(_file(conf), files.FILE_MODE)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        for one in _HERE:
            db.execute(one)
        yield db
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")
        db.close()


def _asked[T](
    conf: paths.HarnessPaths, do: Callable[[Server, Who], T], me: Who | None = None, *, free: bool = False
) -> T:  # fmt: skip
    me = me or who(conf)
    if not free:
        allow(conf, me)
    creds.sweep(conf)
    with Server(conf, me) as v:
        return vault_list.changed(v, lambda: do(v, me))


@dataclass(frozen=True)
class Entry:
    name: str
    pages: tuple[str, ...]
    trusts: bool
    fields: dict[str, str] = field(repr=False)
    hidden: tuple[str, ...]
    version: str
    _conf: paths.HarnessPaths = field(repr=False)

    @property
    def page(self) -> str:
        return self.pages[0] if self.pages else ""

    def worked(self, ok: bool) -> None:
        _say(self._conf, self.name, self.version, ok)


def _say(conf: paths.HarnessPaths, name: str, id_: str, ok: bool, at: int = 0) -> bool:  # fmt: skip
    return _asked(conf, lambda v, _: vault_list.worked(v, name, id_, ok, at), free=True)


@contextmanager
def using(conf: paths.HarnessPaths, name: str, *, what: str) -> Generator[Entry]:
    held = _asked(conf, lambda v, me: vault_list.use(v, me, name, what))
    about = held.about
    hidden = tuple(one for one, is_hidden in about["fields"].items() if is_hidden)
    yield Entry(name, tuple(about["pages"]), about["trusts"], held.values, hidden, about["id"], conf)  # fmt: skip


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
    said: Row = {"name": name, "kind": kind, "what": what, "page": page, "chat": chat}
    said |= {"fields": dict(fields), "shown": [*shown], "projects": [*projects]}
    return _asked(conf, lambda v, me: vault_list.give(v, me, said))


def take(
    conf: paths.HarnessPaths,
    label: str,
    *,
    what: str,
    fields: Mapping[str, str],
    shown: Collection[str] = (),
    page: str = "",
    trusts: bool = False,
    at: str = "",
    thread: str = "",
    agent: str = "",
    chat: bool = False,
) -> Row:
    me, rules = who(conf), settings(conf)
    me = me._replace(agent=agent or me.agent, thread=thread or me.thread)
    allowed = may(conf, me.agent)
    said: Row = {"label": label, "what": what, "chat": chat or bool(at), "page": page}
    said |= {"fields": dict(fields), "shown": [*shown], "named": not at}
    trusts = trusts and allowed
    got = _asked(conf, lambda v, me: vault_list.take(v, me, said, trusts=trusts), me, free=True)  # fmt: skip
    if at:
        with _here(conf) as db:
            db.execute("INSERT OR IGNORE INTO typed(thread, at, name) VALUES(?, ?, ?)", (me.thread, at, got["name"]))  # fmt: skip
            db.execute("DELETE FROM typed WHERE rowid <= (SELECT max(rowid) FROM typed) - ?", (TYPED,))  # fmt: skip
    return got | {"may": allowed, "never": me.agent in rules.never, "trusts": trusts}


def typed_names(
    conf: paths.HarnessPaths, words: Collection[tuple[str, object]]
) -> dict[tuple[str, str], list[str]]:
    asked = [(thread, str(at)) for thread, at in words]
    if not asked or not _file(conf).exists():
        return {}
    get = """SELECT t.* FROM typed t WHERE (t.thread, t.at) IN
             (SELECT value ->> 0, value ->> 1 FROM json_each(?)) ORDER BY t.name"""
    found: dict[tuple[str, str], list[str]] = {}
    with _here(conf) as db:
        for row in db.execute(get, (json.dumps(asked),)):
            found.setdefault((row["thread"], row["at"]), []).append(row["name"])
    return found


def _renamed(conf: paths.HarnessPaths, name: str, to: str) -> None:
    if _file(conf).exists():
        with _here(conf) as db:
            if to:
                db.execute("UPDATE OR IGNORE typed SET name = ? WHERE name = ?", (to, name))  # fmt: skip
                both = """INSERT INTO commands(thread, name, ref, at) SELECT thread, ?, ref, at FROM commands WHERE name = ?
                          ON CONFLICT DO UPDATE SET ref = excluded.ref, at = excluded.at WHERE excluded.at >= at"""
                db.execute(both, (to, name))
            db.execute("DELETE FROM typed WHERE name = ?", (name,))
    _session(conf, name, over=True)


def _session(conf: paths.HarnessPaths, name: str, *, over: bool = False) -> None:
    if not (conf.state / "sign-in").exists():
        return
    from harness_core import sign_in

    with suppress(HarnessError):
        (sign_in.forget if over else sign_in.look_again)(conf, name, wait_s=BUSY_S)


def sort(
    conf: paths.HarnessPaths,
    name: str,
    to: str,
    *,
    kind: str = "",
    what: str = "",
    page: str | None = None,
    projects: Collection[str] = (),
    texts: Mapping[str, str] | None = None,
    field: str = "",
) -> None:
    said: Row = {"name": name, "to": to, "kind": kind, "what": what, "page": page}
    said |= {"projects": [*projects], "fields": dict(texts or {}), "field": field}
    _asked(conf, lambda v, me: vault_list.sort(v, me, said))
    if to != name:
        _renamed(conf, name, to)
    else:
        _session(conf, name)


class Site(NamedTuple):
    pages: tuple[str, ...]
    trusts: bool
    version: str = ""


def site(
    conf: paths.HarnessPaths,
    name: str,
    *,
    add: str = "",
    remove: str = "",
    trusts: bool | None = None,
    person: bool = False,
    agent: str = "",
) -> Site:
    me = who(conf)
    me = me._replace(agent=agent or me.agent)
    said: Row = {"name": name, "add": add, "remove": remove, "trusts": trusts, "person": person}  # fmt: skip
    got = _asked(conf, lambda v, me: vault_list.site(v, me, said), me)
    if remove or trusts is False:
        _session(conf, name)
    return Site(tuple(got["pages"]), got["trusts"], got["id"])


def read(conf: paths.HarnessPaths, name: str) -> dict[str, str]:
    return _asked(conf, lambda v, me: vault_list.facts(v, me, name))


class Listing(NamedTuple):
    rows: list[Row]
    others: int
    odd: list[str]


def listing(conf: paths.HarnessPaths) -> Listing:
    return Listing(*_asked(conf, vault_list.entries))


def uses(conf: paths.HarnessPaths, name: str = "", *, most: int = 50) -> list[Row]:
    return _asked(conf, lambda v, _: vault_list.uses(v, name, "", most))[0]


def used_on(conf: paths.HarnessPaths, machine: str) -> tuple[list[Row], list[str]]:
    return _asked(conf, lambda v, _: vault_list.uses(v, "", machine, 0))


def worked(conf: paths.HarnessPaths, name: str, ok: bool) -> bool:
    row = None
    if _file(conf).exists():
        with _here(conf) as db:
            last = "SELECT ref, at FROM commands WHERE (thread, name) = (?, ?)"
            row = db.execute(last, (who(conf).thread, name)).fetchone()
    if row is None:
        raise no("not_used")
    return _say(conf, name, row["ref"], ok, row["at"])


def take_out(conf: paths.HarnessPaths, name: str) -> None:
    _asked(conf, lambda v, me: vault_list.take_out(v, me, name))
    _renamed(conf, name, "")


def signed_in(conf: paths.HarnessPaths, name: str) -> list[str]:
    rows = uses(conf, name, most=TYPED)
    begun = {row["machine"] for row in rows if row["for"].startswith(vault_list.SIGN_IN)}  # fmt: skip
    return sorted(begun - {vault_rules.here(conf)})


def back(conf: paths.HarnessPaths, name: str) -> Row:
    return _asked(conf, lambda v, me: vault_list.back(v, me, name))


class Place(NamedTuple):
    variable: str
    field: str = ""
    file: bool = False


def _field(entry: Entry, place: Place) -> str:
    if place.field:
        if place.field not in entry.fields:
            raise no("no_such_field")
        return entry.fields[place.field]
    those = entry.hidden or tuple(entry.fields)
    if len(those) != 1:
        raise no("which_field")
    return entry.fields[those[0]]


def run(
    conf: paths.HarnessPaths,
    name: str,
    command: Sequence[str],
    places: Sequence[Place],
    *,
    limit: float,
) -> int:
    if not command or not places or not all(creds.variable(p.variable) for p in places):
        raise no("command")
    what = f"command {Path(command[0]).name}"
    with using(conf, name, what=what) as entry:
        me, now = who(conf), int(time.time())
        with _here(conf) as db:
            db.execute("DELETE FROM commands WHERE at < ?", (now - COMMANDS_S,))
            last = "INSERT OR REPLACE INTO commands(thread, name, ref, at) VALUES(?, ?, ?, ?)"
            db.execute(last, (me.thread, name, entry.version, now))
        env = {one.variable: _field(entry, one) for one in places if not one.file}
        files_ = {one.variable: _field(entry, one).encode() for one in places if one.file}  # fmt: skip
        hide = [entry.fields[one] for one in entry.hidden]
        return creds.run_with(conf, command, env=env, files_=files_, hide=hide, limit=limit)  # fmt: skip
