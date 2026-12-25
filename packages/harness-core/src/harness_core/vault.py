"""What a person has given once: every agent that may uses it by its name, on every machine, and nobody sees it.

This is what everybody calls. There is one vault. It is a server, and every machine asks it (`vault_ask`). What an entry is and
who may have it is in `vault_list`, and who asks, and what this machine allows, in `vault_rules`.

A value comes to the machine that uses it for one use, and nothing of it stays there. If the server doesn't answer, nobody gets
anything. What does stay here says no value: which command of a thread got which entry (`worked`), and under which name lies
what a person has typed into a message (`typed_names`).

What this protects from is an accident: a password in a chat, a log, a commit or a copy. All agents run as the same
user, so one that wants a value gets at it. Kinds that need more than that are known and refused (`Kind.ready`).
"""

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
    "entries",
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
"""How long a change waits for a sign-in with the same name that runs just now. What that one keeps goes at the next use."""
COMMANDS_S: Final = 30 * 86_400
TYPED: Final = 5000
"""So many words from messages are known by their names, the newest ones."""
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
            # harness: allow-loop-io two tables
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
    """``free`` is what a person gives: it goes in, whichever agent has opened the card."""
    me = me or who(conf)
    if not free:
        allow(conf, me)
    creds.sweep(conf)
    with Server(conf, me) as v:
        return vault_list.changed(v, lambda: do(v, me))


# ---- What others call -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """Something from the vault for one use. ``fields`` are values: never print one."""

    name: str
    pages: tuple[str, ...]
    """Where to sign in. A password is typed only on a page of exactly one of these origins. The first is the whole address,
    and each other one, which a person has added, only scheme, host and port."""
    trusts: bool
    """Whether a person has said that the site may remember this browser, and then ask for a code less often. Whoever gets at
    the machine could then sign in without one."""
    fields: dict[str, str] = field(repr=False)
    hidden: tuple[str, ...]
    version: str
    """Which value it is. It never comes back for another one, also when the name is taken out and given anew. So whatever was
    made with another one, such as a kept session, is old. Whoever only says what it is, with another name, page or kind, leaves
    it as it is, and with another user it is another one."""
    _conf: paths.HarnessPaths = field(repr=False)

    @property
    def page(self) -> str:
        return self.pages[0] if self.pages else ""

    def worked(self, ok: bool) -> None:
        """Say whether the site or service took it. After a no nobody gets it again until somebody gives another one, so
        no account is locked. Say nothing if nobody can know, for example when the site did not answer."""
        _say(self._conf, self.name, self.version, ok)


def _say(conf: paths.HarnessPaths, name: str, id_: str, ok: bool, at: int = 0) -> bool:  # fmt: skip
    return _asked(conf, lambda v, _: vault_list.worked(v, name, id_, ok, at), free=True)


@contextmanager
def using(conf: paths.HarnessPaths, name: str, *, what: str) -> Generator[Entry]:
    """One use. The server writes it down, and it is refused if it may not be. Keep the values out of arguments, output and
    errors. Whoever leaves without a word on whether it worked has said nothing about the value."""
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
    """Keep something under a name. The server keeps what was there before (`back`), and of it stays whatever is not said now:
    the kind, what it is for, the page, the projects, and the fields that agents may read. ``shown`` names those, ``chat``
    says that it was typed into a conversation, where it still stands. Says whether it is ``new``, and in ``closes`` whether it
    is another kind now, or for others."""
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
    """Take in what a person has given without a name for it, whoever has asked for it. Says under which ``name`` it is
    and its ``state``: ``new``, ``known`` or ``broken`` if the same is there already, or ``renewed``. ``may`` says whether whoever
    asks may use it, and ``never`` that they are to get no value at all. ``trusts`` is what a person has said on the same card
    (`Entry.trusts`), and in the answer whether that counts. ``at`` is the time of the message it was typed into, where it has
    no label of its own, and ``thread`` whose message, and ``chat`` says that it was a message if nobody knows which. ``agent``
    is who asks, where the environment doesn't say it."""
    me, rules = who(conf), settings(conf)
    me = me._replace(agent=agent or me.agent, thread=thread or me.thread)
    allowed = may(conf, me.agent)
    said: Row = {"label": label, "what": what, "chat": chat or bool(at), "page": page}
    said |= {"fields": dict(fields), "shown": [*shown], "named": not at}
    trusts = trusts and allowed
    got = _asked(conf, lambda v, me: vault_list.take(v, me, said, trusts=trusts), me, free=True)  # fmt: skip
    if at:
        with _here(conf) as db:
            db.execute("INSERT OR IGNORE INTO typed VALUES(?, ?, ?)", (me.thread, at, got["name"]))  # fmt: skip
            db.execute("DELETE FROM typed WHERE rowid <= (SELECT max(rowid) FROM typed) - ?", (TYPED,))  # fmt: skip
    return got | {"may": allowed, "never": me.agent in rules.never, "trusts": trusts}


def typed_names(
    conf: paths.HarnessPaths, words: Collection[tuple[str, object]]
) -> dict[tuple[str, str], list[str]]:
    """Under which names lies what a person typed into these messages on this machine, each the thread and the time. One
    that is missing means: not yet."""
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
    """No session stays on this machine that was signed in under the name of before. On every other one it ends at its next
    use, because it is one of another value or of no name (`sign_in`)."""
    if _file(conf).exists():
        with _here(conf) as db:
            if to:
                db.execute("UPDATE OR IGNORE typed SET name = ? WHERE name = ?", (to, name))  # fmt: skip
                # Whoever has used it can still say under both names whether it worked.
                both = """INSERT INTO commands SELECT thread, ?, ref, at FROM commands WHERE name = ?
                          ON CONFLICT DO UPDATE SET ref = excluded.ref, at = excluded.at WHERE excluded.at >= at"""
                db.execute(both, (to, name))
            db.execute("DELETE FROM typed WHERE name = ?", (name,))
    _session(conf, name, over=True)


def _session(conf: paths.HarnessPaths, name: str, *, over: bool = False) -> None:
    if not (conf.state / "sign-in").exists():
        return
    from harness_core import sign_in

    # One that is just being signed in looks by itself at its end.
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
    """Say of something what it is, and put it under the name it belongs to. Under a name that is there it is the new
    value. ``field`` renames its one hidden field, and ``texts`` are more fields that agents may read."""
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
    """As in `Entry`."""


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
    """Where its password may be typed, and whether the site may remember the browser (`Entry`), after this change or as it
    stands. A new password keeps both. Only a person opens it to more: at a terminal, or on a card, and ``person`` says that
    whoever calls has seen their yes there. ``agent`` is as with `take`."""
    me = who(conf)
    me = me._replace(agent=agent or me.agent)
    said: Row = {"name": name, "add": add, "remove": remove, "trusts": trusts, "person": person}  # fmt: skip
    got = _asked(conf, lambda v, me: vault_list.site(v, me, said), me)
    if remove or trusts is False:
        _session(conf, name)
    return Site(tuple(got["pages"]), got["trusts"], got["id"])


def read(conf: paths.HarnessPaths, name: str) -> dict[str, str]:
    """The fields that agents may read."""
    return _asked(conf, lambda v, me: vault_list.facts(v, me, name))


class Listing(NamedTuple):
    rows: list[Row]
    others: int
    """How many more there are, for other projects."""
    odd: list[str]
    """Those that somebody has put in, changed or deleted in the server's own page, so that nobody can read what they are."""


def listing(conf: paths.HarnessPaths) -> Listing:
    """All that this project may have, with the last use of each, and no value."""
    return Listing(*_asked(conf, vault_list.entries))


def entries(conf: paths.HarnessPaths) -> list[Row]:
    return listing(conf).rows


def uses(conf: paths.HarnessPaths, name: str = "", *, most: int = 50) -> list[Row]:
    return _asked(conf, lambda v, _: vault_list.uses(v, name, "", most))[0]


def used_on(conf: paths.HarnessPaths, machine: str) -> tuple[list[Row], list[str]]:
    """All that a machine has used, each name once. If it has used nothing, the names of those that have."""
    return _asked(conf, lambda v, _: vault_list.uses(v, "", machine, 0))


def worked(conf: paths.HarnessPaths, name: str, ok: bool) -> bool:
    """Whether it worked, from somebody who gave it to a command: of the last command of this thread. False if somebody has given
    another value since then, so it changes nothing for that one."""
    row = None
    if _file(conf).exists():
        with _here(conf) as db:
            last = "SELECT ref, at FROM commands WHERE (thread, name) = (?, ?)"
            row = db.execute(last, (who(conf).thread, name)).fetchone()
    if row is None:
        raise no("not_used")
    return _say(conf, name, row["ref"], ok, row["at"])


def take_out(conf: paths.HarnessPaths, name: str) -> None:
    """Out of the vault, with all its versions."""
    _asked(conf, lambda v, me: vault_list.take_out(v, me, name))
    _renamed(conf, name, "")


def signed_in(conf: paths.HarnessPaths, name: str) -> list[str]:
    """The other machines that have signed in with it lately. A session there ends at the next sign-in with this name."""
    rows = uses(conf, name, most=TYPED)
    begun = {row["machine"] for row in rows if row["for"].startswith(vault_list.SIGN_IN)}  # fmt: skip
    return sorted(begun - {vault_rules.here(conf)})


def back(conf: paths.HarnessPaths, name: str) -> Row:
    """Make the older value the present one again. Says in ``closes`` whether that is something that nobody may have now,
    because it is for another site."""
    return _asked(conf, lambda v, me: vault_list.back(v, me, name))


class Place(NamedTuple):
    """Where a command gets one field: in the environment variable itself, or in a file that the variable names."""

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
    """Give one entry to one command. What it prints is read first, and the hidden values are taken out of it. The command's
    exit says nothing about the value, so the caller says with `worked` whether it was good."""
    if not command or not places or not all(creds.variable(p.variable) for p in places):
        raise no("command")
    what = f"command {Path(command[0]).name}"
    with using(conf, name, what=what) as entry:
        me, now = who(conf), int(time.time())
        with _here(conf) as db:
            db.execute("DELETE FROM commands WHERE at < ?", (now - COMMANDS_S,))
            last = "INSERT OR REPLACE INTO commands VALUES(?, ?, ?, ?)"
            db.execute(last, (me.thread, name, entry.version, now))
        env = {one.variable: _field(entry, one) for one in places if not one.file}
        files_ = {one.variable: _field(entry, one).encode() for one in places if one.file}  # fmt: skip
        hide = [entry.fields[one] for one in entry.hidden]
        return creds.run_with(conf, command, env=env, files_=files_, hide=hide, limit=limit)  # fmt: skip
