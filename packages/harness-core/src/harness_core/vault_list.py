"""The list of the vault, on the machine that keeps it: what is there, what may be done with it, and who used what.

Every question and every change is one function in `DO`, asked by this machine or by another one (`vault`). The values lie
in a store behind four functions, `_kept`, `_read`, `_gone` and `_left_over`. That is `vault_store` now, and another one
can take its place there. A value is in the store before the list names it, and out of the list before the store lets it
go. So whatever is cut off, no name is without its value, and a value without a name goes at the next change.
"""

import hashlib
import hmac
import ipaddress
import json
import re
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager
from difflib import get_close_matches
from typing import Any, Final, NamedTuple, cast
from urllib.parse import urlsplit

from harness_core import paths, vault_rules, vault_store
from harness_core.errors import HarnessError
from harness_core.vault_rules import FIELD, KINDS, PERSON, Row, Who, no

OLDER_S: Final = 7 * 86_400
"""How long the value before the present one is kept."""
USES_S: Final = 366 * 86_400
SHORT: Final = 4
"""So many signs a hidden value has at least. A shorter one is a part of ordinary words, and nobody could take it out of
what a command prints without spoiling the rest."""
NAME: Final = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,58}[a-z0-9])?")
_TABLES: Final = """
    CREATE TABLE IF NOT EXISTS entries(
        name TEXT PRIMARY KEY, kind TEXT NOT NULL, what TEXT NOT NULL, projects TEXT NOT NULL, n INTEGER NOT NULL) STRICT;
    CREATE TABLE IF NOT EXISTS given(
        name TEXT NOT NULL, n INTEGER NOT NULL, id TEXT NOT NULL, page TEXT NOT NULL, fields TEXT NOT NULL,
        mark TEXT NOT NULL, at INTEGER NOT NULL, agent TEXT NOT NULL, thread TEXT NOT NULL, machine TEXT NOT NULL,
        chat INTEGER NOT NULL, broken_at INTEGER NOT NULL, until INTEGER NOT NULL, PRIMARY KEY(name, n)) STRICT;
    CREATE TABLE IF NOT EXISTS uses(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL UNIQUE, name TEXT NOT NULL, n INTEGER NOT NULL,
        at INTEGER NOT NULL, agent TEXT NOT NULL, thread TEXT NOT NULL, machine TEXT NOT NULL, project TEXT NOT NULL,
        what TEXT NOT NULL, worked INTEGER, copied INTEGER NOT NULL DEFAULT 0) STRICT;
    CREATE TABLE IF NOT EXISTS sites(name TEXT PRIMARY KEY, more TEXT NOT NULL, trusts INTEGER NOT NULL) STRICT;
    CREATE INDEX IF NOT EXISTS uses_name ON uses(name, id);
    CREATE INDEX IF NOT EXISTS uses_at ON uses(at);
    CREATE INDEX IF NOT EXISTS given_until ON given(until) WHERE until > 0;
    CREATE INDEX IF NOT EXISTS given_mark ON given(mark);
    CREATE INDEX IF NOT EXISTS given_page ON given(page) WHERE page != '';
"""
"""An entry has one value after the other (``given``), each with the page it was given for. What a person has allowed beside
that belongs to the entry (``sites``), so a new password changes nothing about it."""


# ---- The store behind ------------------------------------------------------------------------------------------------


def _kept(conf: paths.HarnessPaths, id_: str, values: Mapping[str, str]) -> None:
    vault_store.keep(conf, "values", id_, values)


def _read(conf: paths.HarnessPaths, id_: str) -> dict[str, str]:
    try:
        return vault_store.read(conf, "values", id_)
    except HarnessError as exc:
        # The list knows it and the store does not, or cannot open it.
        raise no("value_lost", why=exc.code) from None


def _gone(conf: paths.HarnessPaths, ids: Collection[str]) -> None:
    vault_store.gone(conf, "values", ids)


def _left_over(conf: paths.HarnessPaths, listed: Collection[str]) -> None:
    vault_store.left_over(conf, "values", listed)


# ---- The list ---------------------------------------------------------------------------------------------------------


@contextmanager
def _look(conf: paths.HarnessPaths) -> Generator[sqlite3.Connection]:
    with vault_store.table(conf, "vault", _TABLES) as db:
        yield db


@contextmanager
def _change(
    conf: paths.HarnessPaths, *, values: bool = True
) -> Generator[sqlite3.Connection]:
    """A change, and then whatever has no name any more leaves the store. Older values go when their week is over. Without
    ``values`` it is one of the many small ones that only write down a use."""
    now, before, after = int(time.time()), set[str](), set[str]()
    with vault_store.table(conf, "vault", _TABLES, change=True) as db:
        if values:
            before = _ids(db)
        over = "DELETE FROM given WHERE until > 0 AND until <= ? RETURNING id"
        ended = {str(row["id"]) for row in db.execute(over, (now,)).fetchall()}
        db.execute("DELETE FROM uses WHERE at < ?", (now - USES_S,))
        yield db
        if values:
            after = _ids(db)
    _gone(conf, ended | (before - after))
    if values:
        _left_over(conf, after)


def _ids(db: sqlite3.Connection) -> set[str]:
    return {str(row["id"]) for row in db.execute("SELECT id FROM given")}


_ONE: Final = """
    SELECT e.*, g.id, g.page, g.fields, g.at, g.agent, g.thread, g.machine, g.chat, g.broken_at,
           coalesce(s.more, '[]') AS more, coalesce(s.trusts, 0) AS trusts
      FROM entries e JOIN given g ON g.name = e.name AND g.n = e.n LEFT JOIN sites s ON s.name = e.name
"""


_NOW: Final = "now "


def _find(db: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    if not NAME.fullmatch(name):
        raise no("name")
    return db.execute(_ONE + " WHERE e.name = ?", (name,)).fetchone()


def _entry(db: sqlite3.Connection, me: Who, name: str) -> sqlite3.Row:
    """The entry of this name, if this project may have it."""
    if (row := _find(db, name)) is None:
        rows = db.execute("SELECT name, kind, projects FROM entries ORDER BY name")
        mine = [str(row["name"]) for row in rows if _mine(row, me)]
        # Whoever knows it by a name that it had before is led to the one that it has now.
        now = "SELECT substr(what, ?) FROM uses WHERE name = ? AND what GLOB ? ORDER BY id DESC LIMIT 1"
        last = db.execute(now, (len(_NOW) + 1, name, _NOW + "*")).fetchone()
        near = [last[0]] if last and last[0] in mine else []
        near += get_close_matches(name, mine, 1, 0.6)
        near += [one for one in mine if name in one or one in name]
        raise no("unknown", **{"near": one for one in near[:1]})
    if not _mine(row, me):
        raise no("other_project", project=vault_rules.called(me.project))
    if (now := vault_rules.grown(_projects(row), me.project)) != _projects(row):
        grown = "UPDATE entries SET projects = ? WHERE name = ?"
        db.execute(grown, (json.dumps(now), name))
        row = _find(db, name) or row
    return row


def _projects(row: sqlite3.Row) -> list[str]:
    return json.loads(row["projects"])


def _mine(row: sqlite3.Row, me: Who) -> bool:
    bound, for_ = KINDS[row["kind"]].bound, _projects(row)
    return not bound or any(vault_rules.fits(one, me.project) for one in for_)


def _may_change(db: sqlite3.Connection, me: Who, name: str) -> sqlite3.Row:
    """For whoever takes it out or goes back. A person at a terminal may, wherever they stand."""
    if me.agent == PERSON and (row := _find(db, name)):
        return row
    return _entry(db, me, name)


def _used(name: str, n: int, me: Who, what: str) -> list[Any]:
    ref = uuid.uuid4().hex
    return [ref, name, n, int(time.time()), *me, " ".join(what.split())[:200]]


_NOTE_USE: Final = """
    INSERT INTO uses(ref, name, n, at, agent, thread, machine, project, what) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(ref) DO NOTHING
"""


def _noted(db: sqlite3.Connection, name: str, n: int, me: Who, what: str, copy_s: int = 0) -> str:  # fmt: skip
    """Written down before anything is given out, and until when a copy of it can lie there. If it can't be, nothing is."""
    row = _used(name, n, me, what)
    db.execute(_NOTE_USE, row)
    if copy_s:
        until = "UPDATE uses SET copied = ? WHERE ref = ?"
        db.execute(until, (int(time.time()) + copy_s, row[0]))
    return row[0]


def _spread(conf: paths.HarnessPaths, db: sqlite3.Connection, name: str, to: str) -> Row:  # fmt: skip
    """For whoever changes what this entry is: on which machines a copy of it can still lie (``copies``) or a session that
    was signed in with it (``sessions``), and under which ``names``, each with the one that it has from now on. A machine
    that did not hear of an earlier change can still have it under a name from before that."""
    was = """WITH RECURSIVE was(name) AS (
        VALUES(?1) UNION SELECT u.name FROM uses u JOIN was w ON u.what = ?2 || w.name) """
    before = f"{was} SELECT w.name, e.name AS other FROM was w LEFT JOIN entries e ON e.name = w.name"
    names = {
        # One of them can be the name of something else by now. Then only the copy of it goes.
        row["name"]: row["name"] if row["other"] and row["name"] != name else to
        for row in db.execute(before, (name, _NOW)).fetchall()
    }
    there = f"""{was} SELECT machine, max(copied > ?3) AS copy, max(what GLOB ?4) AS session
                  FROM uses WHERE name IN was GROUP BY machine"""
    rows = db.execute(there, (name, _NOW, int(time.time()), f"{SIGN_IN}*")).fetchall()
    said: Row = {"names": names}
    called = vault_rules.as_called_now(conf)
    for key, has in (("copies", "copy"), ("sessions", "session")):
        said[key] = sorted({called(row["machine"]) for row in rows if row[has]})  # fmt: skip
    return said


SIGN_IN: Final = "sign-in"
"""So begins a use that can leave a session on its machine. It stays there longer than any copy, also of a kind of which no
copy may lie anywhere, and on the machine that keeps the vault."""


# ---- What may be kept ------------------------------------------------------------------------------------------------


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
    def says(self) -> dict[str, str]:
        """What may be read beside something hidden, such as the user."""
        some = len(self.shown) < len(self.values)
        return {one: self.values[one] for one in self.shown if some}


def checked_page(page: str) -> str:
    """An address where a password may be typed: encrypted, or on this machine. Its host comes out as a browser names it,
    so that a person who reads it sees which one it is: foreign letters can look like others."""
    if not page:
        return ""
    try:
        at = urlsplit(page)
        host, port = _host(at.hostname or ""), at.port
    except ValueError:
        raise no("page") from None
    near = host in ("localhost", "127.0.0.1", "[::1]")
    good = at.scheme == "https" or (at.scheme == "http" and near)
    good = good and at.username is None and port != 0
    if not good or not page.isprintable() or " " in page:
        raise no("page")
    usual = port in (None, 443 if at.scheme == "https" else 80)
    rest = page.split("//", 1)[1][len(at.netloc) :]
    return f"{at.scheme}://{host}" + (f":{port}" if not usual else "") + rest


def _host(name: str) -> str:
    if ":" in name and "%" not in name:
        return f"[{ipaddress.IPv6Address(name)}]"
    labels = unicodedata.normalize("NFKC", name.lower()).split(".")
    plain = [
        one if one.isascii() else "xn--" + one.encode("punycode").decode()
        for one in labels
    ]
    if not all(_LABEL.fullmatch(one) for one in plain):
        raise ValueError
    return ".".join(plain)


_LABEL: Final = re.compile(r"[a-z0-9-]{1,63}")


def origin(page: str) -> str:
    """Scheme, host and port of an address that was checked. A password may be typed at all of it, or at nothing of it."""
    at = urlsplit(page)
    return f"{at.scheme}://{at.netloc}"


def _pages(row: sqlite3.Row) -> list[str]:
    """Where the password of an entry may be typed: the page it was given for, and what a person has added."""
    first, more = str(row["page"]), cast(list[str], json.loads(row["more"]))
    return [first, *(one for one in more if one != origin(first))] if first else []


def _hidden(values: Mapping[str, str], shown: Collection[str]) -> list[str]:
    return [value for one, value in values.items() if one not in shown]


def _whole(said: Mapping[str, Any]) -> Whole:
    kind = str(said["kind"])
    values, shown = cast(dict[str, str], said["fields"]), {*said["shown"]}
    if kind not in KINDS:
        raise no("kind")
    if not KINDS[kind].ready:
        raise no("not_ready", kind=kind)
    if not values or not all(FIELD.fullmatch(one) for one in values):
        raise no("field")
    if not all(value.strip() for value in values.values()):
        raise no("empty")
    if len(json.dumps(values).encode()) > 65_536:
        raise no("too_large")
    if shown - values.keys():
        raise no("field")
    if KINDS[kind].hidden == (shown == values.keys()):
        # A fact with something hidden in it is no fact, and a key of which all may be read is no key.
        raise no("hidden" if KINDS[kind].hidden else "fact_hidden")
    if any(len(value.strip()) < SHORT for value in _hidden(values, shown)):
        raise no("short", least=SHORT)
    what = " ".join(str(said["what"]).split())
    page = checked_page(str(said["page"] or ""))
    if not what or not what.isprintable() or len(what) > 200:
        raise no("what")
    if any(value in what or value in page for value in _hidden(values, shown)):
        raise no("value_in_words")
    return Whole(values, shown, what, page)


def _next(db: sqlite3.Connection, name: str) -> int:
    """A number never comes back, also when the name was taken out meanwhile."""
    most = "SELECT max(n) FROM (SELECT n FROM given WHERE name = ?1 UNION ALL SELECT n FROM uses WHERE name = ?1)"
    return (db.execute(most, (name,)).fetchone()[0] or 0) + 1


_NOTE_GIVEN: Final = "INSERT INTO given VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"


def _given(
    conf: paths.HarnessPaths,
    db: sqlite3.Connection,
    me: Who,
    said: Row,
    before: sqlite3.Row | None = None,
    *,
    other: bool = False,
) -> Row:
    """The new value under this name. What was there goes on lying there for a week. ``before`` is the entry that it was
    until now: whoever sorts it has given nothing new. So it stays the same value, also one that a site has refused, and
    under the same name it stays where it is. With ``other`` it is for another account than it was, so it is a new one, and no
    session of before counts for it. Says where a copy or a session of before can lie (`_spread`), and in ``closes`` whether it
    is something else than it was, for others, for another account or for another site."""
    name, one, now = str(said["name"]), _whole(said), int(time.time())
    projects = sorted({*said["projects"]} or {me.project})
    spread: Row = {"names": {}, "copies": [], "sessions": [], "closes": False}
    old, broken = _find(db, name), before["broken_at"] if before else 0
    same = before is not None and before["name"] == name and not other
    n = before["n"] if before and same else _next(db, name)
    if old:
        spread |= _spread(conf, db, name, name)
        site = _elsewhere(old["page"], one.page)
        others = (old["kind"], _projects(old)) != (said["kind"], projects)
        spread["closes"] = site or others or other
        if not (site or other):
            # Which sessions a new password ends is for the site to say.
            spread["sessions"] = []
    else:
        # An older harness that took out this name knew nothing of what was allowed for it.
        db.execute("DELETE FROM sites WHERE name = ?", (name,))
    if before is None or other:
        id_ = vault_store.new_id()
    else:
        id_ = vault_store.anew(before["id"])
    mark = _mark(conf, one.values, one.shown)
    _kept(conf, id_, one.values)
    if same:
        db.execute("DELETE FROM given WHERE (name, n) = (?, ?)", (name, n))
    over = "UPDATE given SET until = ? WHERE name = ? AND until = 0"
    db.execute(over, (now + OLDER_S, name))
    chat = int(bool(said["chat"]))
    by = (now, *me[:3])
    if before:
        by = (before["at"], before["agent"], before["thread"], before["machine"])
    row = (name, n, id_, one.page, one.fields, mark, *by, chat, broken, 0)
    db.execute(_NOTE_GIVEN, row)
    entry = (name, said["kind"], one.what, json.dumps(projects), n)
    db.execute("INSERT OR REPLACE INTO entries VALUES(?, ?, ?, ?, ?)", entry)
    return spread | {"name": name, "new": old is None}


def _elsewhere(before: str, now: str) -> bool:
    """Whether a session that was signed in at the page of before is one that nobody would allow now."""
    return bool(before) and origin(before) != origin(now)


def _mark(
    conf: paths.HarnessPaths, values: Mapping[str, str], shown: Collection[str]
) -> str:
    """The same for the same hidden values, and of no use to anybody without the key of this machine. What is hidden is never
    the same as something that everybody may read."""
    hidden = _hidden(values, shown)
    said = json.dumps([bool(hidden), *sorted(hidden or values.values())])
    key = vault_store.own_key(conf, "marks")
    return hmac.new(key, said.encode(), hashlib.sha256).hexdigest()


# ---- Given by name ---------------------------------------------------------------------------------------------------


def _give(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    with _change(conf) as db:
        if old := _find(db, str(said["name"])):
            if me.agent != PERSON and not _mine(old, me):
                raise no("name_taken")
            said = _renewed(conf, old, me, said)
        else:
            meant = [vault_rules.meant(one, [me.project]) for one in said["projects"]]
            mine = all(vault_rules.inside(one, [me.project]) for one in meant)
            if me.agent != PERSON and not mine:
                # A name alone would open it to every project that is called so.
                raise no("loosened")
            said = said | {"projects": meant}
        return _given(conf, db, me, said)


def _renewed(conf: paths.HarnessPaths, old: sqlite3.Row, me: Who, said: Row) -> Row:
    """What is given under a name that is there already: whatever it does not name stays as it was. Mostly somebody gives
    a new password, and says nothing of the user, the page and the projects."""
    said = dict(said)
    before = cast(dict[str, bool], json.loads(old["fields"]))
    missing = before.keys() - said["fields"].keys()
    if hidden := [one for one in sorted(missing) if before[one]]:
        raise no("missing", field=hidden[0])
    if missing:
        values = _read(conf, old["id"])
        said["fields"] = said["fields"] | {one: values[one] for one in missing}
        said["shown"] = [*said["shown"], *missing]
    return _unsaid(old, me, said)


def _unsaid(old: sqlite3.Row, me: Who, said: Row) -> Row:
    """What an entry is, where nobody says it anew. And whether this one may say it."""
    said, projects = dict(said), vault_rules.grown(_projects(old), me.project)
    for one, value in (("kind", old["kind"]), ("what", old["what"])):
        said[one] = said[one] or value
    page = old["page"] if said["page"] is None else checked_page(str(said["page"]))
    said["page"] = page
    # A person writes only the name of a project. That means the one that is there, and not every other of this name.
    here = [*projects, me.project]
    said["projects"] = [
        vault_rules.meant(one, here) for one in said["projects"]
    ] or projects
    if me.agent != PERSON:
        wider = not all(vault_rules.inside(one, projects) for one in said["projects"])
        other = said["kind"] != old["kind"] and old["kind"] != "unsorted"
        if other or (KINDS[old["kind"]].bound and wider):
            raise no("loosened")
        if old["page"] and origin(page) != origin(old["page"]):
            raise no("only_a_person")
    return said


# ---- Given without a name --------------------------------------------------------------------------------------------


def _slug(label: str) -> str:
    plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return words[:50].strip("-") or "given"


def _free(db: sqlite3.Connection, name: str) -> str:
    """This name, or with a number behind it if somebody else has it."""
    like = "SELECT name FROM entries WHERE name = ? OR name GLOB ?"
    found = db.execute(like, (name, name[:50] + "*")).fetchall()
    taken, free, count = {row["name"] for row in found}, name, 2
    while free in taken:
        free, count = _with(name, f"-{count}"), count + 1
    return free


def _with(name: str, tail: str) -> str:
    return name[: 60 - len(tail)].rstrip("-.") + tail


def _nth(found: str, name: str) -> bool:
    """Whether one is called this, or is the second or a later one under this name (`_free`)."""
    tail = re.search(r"-\d+\Z", found)
    return found == name or (tail is not None and found == _with(name, tail[0]))


def _says(conf: paths.HarnessPaths, row: sqlite3.Row) -> dict[str, str]:
    """What may be read of an entry, such as the user. Nothing if its value is lost."""
    open_ = [one for one, hidden in json.loads(row["fields"]).items() if not hidden]
    if not open_:
        return {}
    try:
        values = _read(conf, row["id"])
    except HarnessError:
        return {}
    return {one: values[one] for one in open_}


def _alike(conf: paths.HarnessPaths, row: sqlite3.Row, name: str, one: Whole) -> bool:
    """Of something without a name of its own and an entry with the same hidden value: whether they are one. Many people have
    one password for several services, so the same page has to say it, or the same label, or that it is a key that nobody
    makes up twice."""
    if row["page"] and one.page and row["page"] != one.page:
        return False
    if one.says:
        there = _says(conf, row)
        # What is the user here can be the mail address there. But what has the same name in both has to say the same.
        named = one.says.items() <= (one.says | there).items()
        if not named or not {*one.says.values()} <= {*there.values()}:
            return False
    if row["page"] and one.page:
        return True
    if _nth(row["name"], name):
        return True
    hidden = _hidden(one.values, one.shown) or one.values.values()
    return not one.says and all(_KEY.fullmatch(value) for value in hidden)


_KEY: Final = re.compile(
    r"(?=.*[0-9])(?=.*[A-Za-z])[\w+/=.~-]{20,}|-----BEGIN .*", re.DOTALL
)


def _same_account(
    conf: paths.HarnessPaths, db: sqlite3.Connection, me: Who, name: str, one: Whole
) -> sqlite3.Row | None:
    """The entry for which this is a new value. Nobody has said so, so it has to be sure: a wrong guess would put one
    account in the place of another."""
    near = db.execute(
        _ONE + " WHERE (g.page != '' AND g.page = ?) OR e.name = ? ORDER BY e.name",
        (one.page, name),
    ).fetchall()
    for row in near:
        if row["fields"] != one.fields or not _mine(row, me):
            continue
        if row["page"] and one.page and row["page"] != one.page:
            continue
        here = one.shown and row["page"] and one.page
        if (here or row["broken_at"]) and one.says == _says(conf, row):
            return row
    return None


def loose(said: Row) -> tuple[Row, Whole]:
    """Something without a name and a kind, as it can be kept. Also for whoever puts it by until the keeper answers: what
    cannot be kept is refused there at once, while somebody still listens."""
    values, shown = cast(dict[str, str], said["fields"]), {*said["shown"]}
    said = said | {"kind": "unsorted" if _hidden(values, shown) else "fact"}
    try:
        said["page"] = checked_page(str(said["page"]))
    except HarnessError:
        # Whoever opened the card wrote something else there. The value is worth more than that.
        said["page"] = ""
    return said, _whole(said)


def _take(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What a person gave without a name for it. The same thing twice is one entry. ``trusts``: on the same card they said
    that the site may remember the browser."""
    said, one = loose(said)
    base, mark = _slug(str(said["label"])), _mark(conf, one.values, one.shown)
    rules = vault_rules.settings(conf)
    allowed = {
        "may": vault_rules.may(conf, me.agent),
        "never": me.agent in rules.never,
    }
    trust = "INSERT INTO sites VALUES(?, '[]', 1) ON CONFLICT(name) DO UPDATE SET trusts = 1"
    with _change(conf) as db:

        def done(name: str, state: str) -> Row:
            # A yes on the card of somebody who may not use the vault opens nothing, as with a card that asks only for that.
            if trusts := bool(said.get("trusts")) and allowed["may"]:
                db.execute(trust, (name,))
            return {"name": name, "state": state, "trusts": trusts, **allowed}

        for row in db.execute(_ONE + " WHERE g.mark = ?", (mark,)).fetchall():
            if _mine(row, me) and _alike(conf, row, base, one):
                page = (
                    "UPDATE given SET page = ? WHERE name = ? AND n = ? AND page = ''"
                )
                # harness: allow-loop-io once, and then it returns
                db.execute(page, (one.page, row["name"], row["n"]))
                return done(row["name"], "broken" if row["broken_at"] else "known")
        # What stands in a message has no label of its own. So the one before that did not work can be of another service.
        named = base if said.get("named", True) else ""
        if old := _same_account(conf, db, me, named, one):
            kept: Row = {"kind": "", "what": "", "projects": []}
            kept |= {"page": one.page or None, "name": old["name"]}
            spread = _given(conf, db, me, _renewed(conf, old, me, said | kept))
            return spread | done(old["name"], "renewed")
        name = _free(db, base)
        _given(conf, db, me, said | {"name": name, "projects": []})
        return done(name, "new")


def _sort(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """Its name, its kind and what it is for, from somebody who knows. Under a name that is there it is the new value."""
    name, to = str(said["name"]), str(said["to"])
    texts = cast(dict[str, str], said["fields"])
    with _change(conf) as db:
        row = _may_change(db, me, name)
        old = _find(db, to)
        fields = cast(dict[str, bool], json.loads(row["fields"]))
        hidden = [one for one, is_hidden in fields.items() if is_hidden]
        called = str(said["field"])
        if called and len(hidden) != 1:
            raise no("which_field")
        hidden = [called] if called else hidden
        open_ = fields.keys() - {one for one, is_hidden in fields.items() if is_hidden}
        # A hidden value never comes under a name that may be read, and no text takes the place of a hidden value.
        if {*hidden} & (open_ | texts.keys()):
            raise no("field_taken", field=min({*hidden} & (open_ | texts.keys())))
        values = {
            called if called and fields[one] else one: value
            for one, value in _read(conf, row["id"]).items()
        }
        other = any(values.get(one, text) != text for one, text in texts.items())
        new = {
            **{"name": to, "kind": said["kind"], "what": said["what"]},
            **{"fields": values | texts, "shown": [*open_ | texts.keys()]},
            **{"projects": said["projects"], "page": said["page"], "chat": row["chat"]},
        }
        if old and to != name:
            if me.agent != PERSON and not _mine(old, me):
                raise no("name_taken")
            if said["page"] is None:
                new["page"] = old["page"] or row["page"]
            new = _renewed(conf, old, me, new)
            _same_site(me, row, old, new["page"])
        else:
            new = _unsaid(row, me, new)
        done = _given(conf, db, me, new, row, other=other)
        if to != name:
            spread = _spread(conf, db, name, to)
            done["names"] |= spread["names"]
            for where in ("copies", "sessions"):
                done[where] = [*{*done[where], *spread[where]}]
            done["closes"] = True
            if not old:
                db.execute("UPDATE sites SET name = ? WHERE name = ?", (to, name))
            _dropped(db, me, name, _NOW + to)
    return done | {"typed": row["machine"] if row["chat"] else ""}


# ---- Where it may be typed -------------------------------------------------------------------------------------------


def _same_site(me: Who, row: sqlite3.Row, old: sqlite3.Row, page: str) -> None:
    """The value of ``row`` goes under the name of ``old``, for ``page``. Else an agent could lead a password to a site for
    which nobody gave it, by putting it under another name for which a person has allowed more. Only what has just come from
    a card and has no kind yet can go where more is allowed, because it is mostly the new password of that very name."""
    if me.agent == PERSON:
        return
    to = {origin(one) for one in _pages(old)} or {origin(page)} - {origin("")}
    here = {origin(one) for one in _pages(row)}
    if row["kind"] == "unsorted":
        wider = bool(here) and origin(row["page"]) not in to
    else:
        wider = (bool(here) and not to <= here) or old["trusts"] > row["trusts"]
    if wider:
        raise no("only_a_person")


def _site(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """One more address where its password may be typed, or one less, and whether the site may remember the browser. Only a
    person opens it to more: at a terminal, or on a card, which is ``person``. Without a change it says how it stands."""
    add, remove = (checked_page(str(said[one])) for one in ("add", "remove"))
    trusts: object = said["trusts"]
    person = me.agent == PERSON or bool(said["person"])
    with _change(conf, values=False) as db:
        row = _may_change(db, me, str(said["name"]))
        name, pages, trusted = str(row["name"]), _pages(row), bool(row["trusts"])
        before, notes = ([*pages], trusted), list[str]()
        if add and origin(add) not in map(origin, pages):
            if pages and not person:
                raise no("only_a_person")
            values = _read(conf, row["id"])
            hidden = [one for one, is_ in json.loads(row["fields"]).items() if is_]
            if any(values[one] in add for one in hidden):
                raise no("value_in_words")
            pages.append(origin(add) if pages else add)
            notes.append(f"also typed at {origin(add)}")
        if remove:
            gone = [one for one in pages if origin(one) == origin(remove)]
            if not gone:
                raise no("page_not_there")
            if len(pages) == 1:
                # Without any, the next agent could name whichever it likes.
                raise no("only_page")
            pages.remove(gone[0])
            notes.append(f"no longer typed at {origin(remove)}")
        if trusts is not None and bool(trusts) != trusted:
            if trusts and not person:
                raise no("only_a_person")
            trusted = bool(trusts)
            notes.append(
                f"the site may {'' if trusted else 'not '}remember the browser"
            )
        spread: Row = {"names": {}, "copies": [], "sessions": []}
        if before != (pages, trusted):
            if remove or before[1] > trusted:
                spread = _spread(conf, db, name, name)
            of = db.execute(
                "SELECT n, page FROM given WHERE name = ?", (name,)
            ).fetchall()
            over = [
                (pages[0], name, one["n"])
                for one in of
                if one["n"] == row["n"]
                or (remove and one["page"] and origin(one["page"]) == origin(remove))
            ]
            db.executemany("UPDATE given SET page = ? WHERE (name, n) = (?, ?)", over)
            keep = "INSERT OR REPLACE INTO sites VALUES(?, ?, ?)"
            db.execute(keep, (name, json.dumps(pages[1:]), int(trusted)))
            how = " on a card" * (me.agent != PERSON and bool(said["person"]))
            _noted(db, name, row["n"], me, f"{SAID}{', '.join(notes)}{how}")
    return spread | {"pages": pages, "trusts": trusted, "of": row["id"]}


SAID: Final = "said: "
"""So begins a line of the uses that is about the entry. It is no use of it."""


# ---- Used ------------------------------------------------------------------------------------------------------------


def _open(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    with _change(conf, values=False) as db:
        row = _entry(db, me, str(said["name"]))
        if not KINDS[row["kind"]].ready:
            raise no("not_ready", kind=row["kind"])
        if row["broken_at"]:
            raise no("broken")
        copy_s = _copy_s(row, said)
        use = _noted(db, row["name"], row["n"], me, str(said["what"]), copy_s)
    values = _read(conf, row["id"])
    hidden = [one for one, is_hidden in json.loads(row["fields"]).items() if is_hidden]
    more: Row = {"page": row["page"], "use": use, **_copy_for(row, me)}
    more |= {"more": _pages(row)[1:], "trusts": bool(row["trusts"])}
    return {"fields": values, "hidden": hidden, **more}


def _copy_s(row: sqlite3.Row, said: Row) -> int:
    """The machine that keeps the vault makes no copy for itself."""
    return KINDS[row["kind"]].copy_s if said.get("far") else 0


def _copy_for(row: sqlite3.Row, me: Who) -> Row:
    """How long the machine that asks may go on with it on its own, and for which project."""
    kind = KINDS[row["kind"]]
    return {
        "n": row["n"],
        "copy_s": kind.copy_s,
        "of": row["id"],
        "project": vault_rules.known(me.project) if kind.bound else "",
    }


def _facts(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What may be read of an entry, also of one that has a password too. Written down, because a copy of it stays there."""
    with _change(conf, values=False) as db:
        row = _entry(db, me, str(said["name"]))
        open_ = [one for one, hidden in json.loads(row["fields"]).items() if not hidden]
        if not open_:
            raise no("nothing_to_read")
        _noted(db, row["name"], row["n"], me, READ, _copy_s(row, said))
    values = _read(conf, row["id"])
    return {"fields": {one: values[one] for one in open_}, **_copy_for(row, me)}


READ: Final = "read"


def _later(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What was used, also while nobody could tell us, and whether it worked. Saying it twice changes nothing."""
    now = int(time.time())
    worked = [(int(bool(ok)), str(ref)) for ref, ok in said["worked"]]
    broken = [(now, ref) for ok, ref in worked if not ok]
    with _change(conf, values=False) as db:
        db.executemany(_NOTE_USE, said["used"])
        db.executemany("UPDATE uses SET worked = ? WHERE ref = ?", worked)
        # Of the value that was used. Somebody may have given another one meanwhile. And only a new one repairs it: a yes
        # that comes after a no is from a use that began before.
        db.executemany(
            "UPDATE given SET broken_at = ? WHERE broken_at = 0 AND (name, n) = (SELECT name, n FROM uses WHERE ref = ?)",
            broken,
        )
    return {}


def _dropped(db: sqlite3.Connection, me: Who, name: str, why: str) -> None:
    n = db.execute("SELECT max(n) FROM given WHERE name = ?", (name,)).fetchone()[0]
    _noted(db, name, n, me, why)
    for table in ("given", "entries", "sites"):
        # harness: allow-loop-io three tables
        db.execute(f"DELETE FROM {table} WHERE name = ?", (name,))


def _take_out(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """And where a copy or a session of it can still lie (`_spread`)."""
    with _change(conf) as db:
        row = _may_change(db, me, str(said["name"]))
        spread = _spread(conf, db, row["name"], "")
        _dropped(db, me, row["name"], "taken out")
    return spread | {"typed": row["machine"] if row["chat"] else ""}


def _back(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """The value that was the present one before this is it again, and this one goes in a week. Twice is as before."""
    with _change(conf) as db:
        row = _may_change(db, me, str(said["name"]))
        name, n = row["name"], row["n"]
        older = "SELECT n, page FROM given WHERE name = ? AND n != ? ORDER BY until DESC, n DESC LIMIT 1"
        before = db.execute(older, (name, n)).fetchone()
        if before is None:
            raise no("no_older")
        change = "UPDATE given SET until = ? WHERE name = ? AND n = ?"
        db.execute(change, (int(time.time()) + OLDER_S, name, n))
        db.execute(change, (0, name, before["n"]))
        db.execute("UPDATE entries SET n = ? WHERE name = ?", (before["n"], name))
        _noted(db, name, before["n"], me, "the older value again")
        spread, site = _spread(conf, db, name, name), _elsewhere(row["page"], before["page"])  # fmt: skip
        if not site:
            spread["sessions"] = []
        return spread | {"name": name, "closes": site}


# ---- Looked at -------------------------------------------------------------------------------------------------------

_LIST: Final = f"""
    SELECT o.*, u.at AS used_at, u.agent AS used_by, u.machine AS used_on, u.what AS used_for, u.worked,
           (SELECT count(*) FROM uses c WHERE c.name = o.name AND c.what != '{READ}' AND c.what NOT GLOB '{SAID}*') AS uses,
           (SELECT max(w.at) FROM uses w WHERE w.name = o.name AND w.n = o.n AND w.worked = 1) AS worked_at
      FROM ({_ONE}) o LEFT JOIN uses u ON u.id =
           (SELECT max(x.id) FROM uses x WHERE x.name = o.name AND x.what != '{READ}' AND x.what NOT GLOB '{SAID}*')
     ORDER BY o.name
"""


def _list(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What this project may have, and how many more there are. A person at a terminal sees all of it."""
    with _look(conf) as db:
        all_ = db.execute(_LIST).fetchall()
    rows: list[Row] = []
    for one in all_:
        if me.agent != PERSON and not _mine(one, me):
            continue
        row = dict(one)
        del row["id"], row["more"]
        row |= {"pages": _pages(one), "trusts": bool(one["trusts"])}
        fields = cast(dict[str, bool], json.loads(row["fields"]))
        row |= {"fields": fields, "projects": [*map(vault_rules.called, _projects(one))]}  # fmt: skip
        rows.append(row)
    return {"entries": rows, "others": len(all_) - len(rows)}


def _uses(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """The newest first. Of a machine each name once and none left out, for the day on which it is stolen."""
    name, machine = str(said["name"]), str(said["machine"])
    most = max(1, min(int(said["most"]), 1000))
    with _look(conf) as db:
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
    said_ = [
        dict(row) | {"project": vault_rules.called(row["project"])} for row in rows
    ]
    return {"uses": said_, "machines": others}


def _hello(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """Which vault this is, whatever the others call its machine, and whether it is one that itself asks another."""
    id_ = vault_store.own_key(conf, "which vault this is").hex()[:16]
    return {"id": id_, "keeper": vault_rules.settings(conf).keeper, "entries": count(conf)}  # fmt: skip


def count(conf: paths.HarnessPaths) -> int:
    if not (conf.state / "vault" / "vault.sqlite3").exists():
        return 0
    with _look(conf) as db:
        return db.execute("SELECT count(*) FROM entries").fetchone()[0]


# ---- From the vault of one machine into that of another --------------------------------------------------------------

PAGE: Final = 50
"""How many entries go over at once."""


def some(conf: paths.HarnessPaths, after: str) -> list[Row]:
    """The next entries by their names, each with its values, the oldest first. Without any if the present one is lost."""
    with _look(conf) as db:
        next_ = "SELECT name FROM entries WHERE name > ? ORDER BY name LIMIT ?"
        rows = db.execute(
            f"""SELECT e.kind, e.what, e.projects, s.more, s.trusts, g.*
                  FROM entries e JOIN given g ON g.name = e.name LEFT JOIN sites s ON s.name = e.name
                 WHERE e.name IN ({next_}) AND (g.until = 0 OR g.until > ?) ORDER BY g.name, g.n""",
            (after, PAGE, int(time.time())),
        ).fetchall()
    found: dict[str, Row] = {}
    lost: set[str] = set()
    called = vault_rules.as_called_now(conf)
    for row in rows:
        new = {"name": row["name"], "kind": row["kind"], "what": row["what"]}
        more: Row = {"projects": _projects(row), "values": []}
        more |= {"more": json.loads(row["more"] or "[]"), "trusts": bool(row["trusts"])}
        one = found.setdefault(row["name"], new | more)
        try:
            fields = _read(conf, row["id"])
        except HarnessError:
            lost |= {row["name"]} if not row["until"] else set()
            continue
        hidden = cast(dict[str, bool], json.loads(row["fields"]))
        told = {one: row[one] for one in ("n", "page", "at", "chat", "broken_at", "until")}  # fmt: skip
        told["own"] = vault_store.own(row["id"])
        by = [row["agent"], row["thread"], called(row["machine"])]
        shown = [one for one, is_hidden in hidden.items() if not is_hidden]
        one["values"].append(told | {"by": by, "fields": fields, "shown": shown})
    for name in lost:
        found[name]["values"] = []
    return [*found.values()]


def _move(conf: paths.HarnessPaths, me: Who, said: Row) -> Row:
    """What another machine has kept until now. Each entry has an answer of its own: under which name and numbers it is
    here, or why not. Nothing that is here is changed by it, except that a value that did not work there is broken."""
    done: dict[str, Row] = {}
    for one in cast(list[Row], said["entries"]):
        try:
            done[one["name"]] = _moved(conf, one)
        except HarnessError as exc:
            done[one["name"]] = {"no": exc.code}
    return {"names": done}


_OWN: Final = re.compile(r"[0-9a-f]{24}")


def _moved(conf: paths.HarnessPaths, one: Row) -> Row:
    values = cast(list[Row], one["values"])
    if not NAME.fullmatch(one["name"]):
        raise no("name")
    all_ = [(value, _whole(one | value)) for value in values]
    now, whole = next(pair for pair in all_ if not pair[0]["until"])
    bound, projects = KINDS[one["kind"]].bound, {*one["projects"]}
    more = [origin(checked_page(str(page))) for page in one.get("more", ())]
    # Also an older value of an entry: then the machine that hands it over is behind.
    known = """SELECT g.*, e.kind, e.projects FROM given g JOIN entries e ON e.name = g.name WHERE g.mark = ?
                ORDER BY g.until > 0, g.name"""
    mark = _mark(conf, whole.values, whole.shown)
    with _change(conf) as db:
        for row in db.execute(known, (mark,)).fetchall():
            # The very same in all that says what it is and who may have it. Else one of the two would be open to more.
            same = (row["kind"], row["page"], row["fields"]) == (one["kind"], whole.page, whole.fields)  # fmt: skip
            if not same or (bound and {*_projects(row)} != projects):
                continue
            # Many accounts have one user and one password. So the page has to say it too, or the name, or that this came
            # before under a name that was taken, and nobody heard it (`_free`).
            by = [row[key] for key in ("at", "agent", "thread", "machine")]
            before = _nth(row["name"], one["name"]) and by == [now["at"], *now["by"]]
            if not (row["page"] or row["name"] == one["name"] or before):
                continue
            if {it: whole.values[it] for it in whole.shown} == _says(conf, row):
                if now["broken_at"]:
                    broken = "UPDATE given SET broken_at = ? WHERE name = ? AND n = ? AND broken_at = 0"
                    # harness: allow-loop-io once, and then it returns
                    db.execute(broken, (now["broken_at"], row["name"], row["n"]))
                return {"name": row["name"], "n": {str(now["n"]): row["n"]}}
        name, numbers = _free(db, one["name"]), dict[str, int]()
        rows: list[tuple[Any, ...]] = []
        taken = {vault_store.own(id_) for id_ in _ids(db)}
        for n, (value, it) in enumerate(all_, _next(db, name)):
            # Whoever hands it over says it, so it is looked at first. An older harness says none.
            own = str(value.get("own", ""))
            own = own if _OWN.fullmatch(own) and own not in taken else ""
            id_, mark = vault_store.new_id(own), _mark(conf, it.values, it.shown)
            taken.add(vault_store.own(id_))
            _kept(conf, id_, it.values)
            told = (it.page, it.fields, mark, value["at"], *value["by"], value["chat"])
            rows.append((name, n, id_, *told, value["broken_at"], value["until"]))
            numbers[str(value["n"])] = n
        db.executemany(_NOTE_GIVEN, rows)
        entry = (name, one["kind"], whole.what, json.dumps(sorted(projects)))
        present = numbers[str(now["n"])]
        db.execute("INSERT INTO entries VALUES(?, ?, ?, ?, ?)", (*entry, present))
        site = "INSERT OR REPLACE INTO sites VALUES(?, ?, ?)"
        db.execute(site, (name, json.dumps(more), int(bool(one.get("trusts")))))
    return {"name": name, "n": numbers}


def gone_over(
    conf: paths.HarnessPaths,
    there: Mapping[str, Row],
    note: Callable[[Iterable[tuple[str, str]]], None],
) -> None:
    """Of these the keeper has said that it has them, so they go from here. ``note`` takes their uses first, with the names
    and numbers of the keeper. Without any: the uses of what was taken out long ago."""
    with _change(conf) as db:
        if there:
            gone = json.dumps([*there])
            uses = "SELECT * FROM uses WHERE name IN (SELECT value FROM json_each(?)) ORDER BY id"
            note(_lines(conf, db.execute(uses, (gone,)), there))
            for table in ("uses", "given", "entries", "sites"):
                # harness: allow-loop-io four tables
                db.execute(f"DELETE FROM {table} WHERE name IN (SELECT value FROM json_each(?))", (gone,))  # fmt: skip
        else:
            old = "FROM uses WHERE name NOT IN (SELECT name FROM entries)"
            note(_lines(conf, db.execute(f"SELECT * {old} ORDER BY id"), {}))
            db.execute(f"DELETE {old}")


def _lines(
    conf: paths.HarnessPaths, rows: Iterable[sqlite3.Row], there: Mapping[str, Row]
) -> Iterable[tuple[str, str]]:
    """Of a value that the keeper does not have, the number is 0."""
    called = vault_rules.as_called_now(conf)
    for row in rows:
        to = there.get(row["name"], {"name": row["name"], "n": {}})
        n = to["n"].get(str(row["n"]), 0)
        who_ = [row["agent"], row["thread"], called(row["machine"]), row["project"]]
        yield "used", json.dumps([row["ref"], to["name"], n, row["at"], *who_, row["what"]])  # fmt: skip
        if row["worked"] is not None:
            yield "worked", json.dumps([row["ref"], row["worked"]])


used = _used

DO: Final[dict[str, Callable[[paths.HarnessPaths, Who, Row], Row]]] = {
    "hello": _hello,
    "move": _move,
    "give": _give,
    "take": _take,
    "sort": _sort,
    "site": _site,
    "open": _open,
    "read": _facts,
    "later": _later,
    "take-out": _take_out,
    "back": _back,
    "list": _list,
    "uses": _uses,
}
"""What can be asked."""
