"""What a person has given once: every agent that may uses it by its name, on every machine, and nobody sees it.

This is what everybody calls. One machine keeps the vault, and the others ask it over ssh (`keeper` in vault.toml). Without
that setting it is here. What can be asked is in `vault_list`, who may in `vault_rules`, and where the values lie in
`vault_store`.

A value comes to the machine that uses it for one use. Of the kinds that say so (`Kind.copy_s`) a sealed copy stays there
for a while, and is used only while the keeper does not answer. What this machine has to tell the keeper, that something
was used, that it did not work, or what a person has typed, is written down here first.

What this protects from is an accident: a password in a chat, a log, a commit or a copy. All agents run as the same
user, so one that wants a value gets at it. Kinds that need more than that are known and refused (`Kind.ready`).
"""

import json
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    creds,
    machines,
    paths,
    vault_list,
    vault_store,
)
from harness_core.errors import HarnessError
from harness_core.processes import finish_group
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
    called_here,
    checked,
    known,
    may,
    no,
    settings,
    who,
)

__all__ = [
    "KINDS",
    "TAKES",
    "USERS",
    "Entry",
    "Kind",
    "Place",
    "Row",
    "Settings",
    "Who",
    "answer",
    "at_hand",
    "back",
    "checked",
    "entries",
    "far",
    "give",
    "hand_in",
    "held",
    "hello",
    "left",
    "listing",
    "may",
    "read",
    "run",
    "settings",
    "sort",
    "take",
    "take_out",
    "tell",
    "typed_names",
    "used_on",
    "uses",
    "using",
    "who",
    "worked",
]

PROTOCOL: Final = 1
ANSWER_S: Final = 30.0
MOVE_S: Final = 120.0
FORGET_S: Final = 15.0
BUSY_S: Final = 3.0
"""How long a change waits for a sign-in with the same name that runs just now. What that one keeps goes at the next use."""
LATER: Final = 2000
"""How many of the lines that wait here go over at once."""
RETRY_S: Final = 3600
"""How long something waits here after the keeper has refused it. Each try is a way to another machine and back."""
COMMANDS_S: Final = 30 * 86_400
TYPED: Final = 5000
"""So many words from messages are known by their names, the newest ones."""
_READY: Final = b"harness-vault-ready"
_CALL: Final = (
    f"echo {_READY.decode()}; "
    'h="$HOME/.local/bin/harness"; [ -x "$h" ] || h=harness; exec "$h" vault answer; exit 127'
)
_HERE: Final = """
    CREATE TABLE IF NOT EXISTS later(id INTEGER PRIMARY KEY AUTOINCREMENT, what TEXT NOT NULL, row TEXT NOT NULL) STRICT;
    CREATE TABLE IF NOT EXISTS typed(
        thread TEXT NOT NULL, at TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(thread, at, name)) STRICT;
    CREATE TABLE IF NOT EXISTS commands(
        thread TEXT NOT NULL, name TEXT NOT NULL, ref TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY(thread, name)) STRICT;
    CREATE TABLE IF NOT EXISTS copies(
        do TEXT NOT NULL, name TEXT NOT NULL, n INTEGER NOT NULL, page TEXT NOT NULL, id TEXT NOT NULL,
        PRIMARY KEY(do, name)) STRICT;
    CREATE TABLE IF NOT EXISTS copy_for(
        do TEXT NOT NULL, name TEXT NOT NULL, agent TEXT NOT NULL, project TEXT NOT NULL, until INTEGER NOT NULL,
        PRIMARY KEY(do, name, agent, project)) STRICT;
    CREATE TABLE IF NOT EXISTS seen(
        agent TEXT NOT NULL, project TEXT NOT NULL, at INTEGER NOT NULL, said TEXT NOT NULL,
        PRIMARY KEY(agent, project)) STRICT;
"""
"""What a machine still has to tell the keeper (``later``), under which names lies what a person has typed into a message
here (``typed``), the last command of each thread that got something (``commands``), what is copied here, for whom and until
when, and the list as it was last seen."""


@contextmanager
def _here(
    conf: paths.HarnessPaths, *, change: bool = False
) -> Generator[sqlite3.Connection]:
    with vault_store.table(conf, "here", _HERE, change=change) as db:
        yield db


# ---- Here, or on the machine that keeps it --------------------------------------------------------------------------


_OVER: Final = ("vault_unknown", "vault_broken", "vault_not_ready")
"""After one of these nobody may go on with a copy of it."""


def _ask(conf: paths.HarnessPaths, do: str, agent: str = "", **said: Any) -> Row:
    me, rules, name = who(conf), settings(conf), str(said.get("name", ""))
    me = me._replace(agent=agent or me.agent)
    creds.sweep(conf)
    if not (keeper := rules.keeper):
        allow(conf, me, do)
        return vault_list.DO[do](conf, me, said)
    if me.agent in rules.never and do != "take":
        # What this machine says itself counts too. The rest is the keeper's to say.
        raise no("not_for_you", agent=me.agent)
    _copies_over(conf)
    looks = do in ("list", "uses") or (do == "site" and not said["changes"])
    if do not in ("open", "read"):
        try:
            _hand_over(conf, me, keeper)
            return far(conf, me, keeper, do, said)
        finally:
            if not looks:
                # It is another one now, or none, also if the answer got lost.
                _forget(conf, name)
                _forget(conf, str(said.get("to", "")))
    try:
        _hand_over(conf, me, keeper)
        got = far(conf, me, keeper, do, said)
    except HarnessError as exc:
        if exc.code in _OVER:
            _forget(conf, name)
        if exc.code != "vault_keeper_silent":
            raise
        if (copy := _copy(conf, me, do, name)) is None:
            if do != "read" or (copy := _copy(conf, me, "open", name)) is None:
                raise
            # Of what it may use here it may also read what is open.
            shown = copy["fields"].keys() - {*copy["hidden"]}
            if not shown:
                raise no("nothing_to_read") from None
            copy |= {"fields": {one: copy["fields"][one] for one in sorted(shown)}}
        used = vault_list.used(name, copy["n"], me, str(said.get("what", "read")))
        _put_by(conf, [("used", used)])
        return copy | {"use": used[0]}
    if got["copy_s"]:
        _copied(conf, me, do, name, got)
    return got


# A sealed copy, for as long as the keeper said, and only for those who got the value from it.


def _copied(conf: paths.HarnessPaths, me: Who, do: str, name: str, got: Row) -> None:
    now, key = int(time.time()), (do, name)
    # What stands beside the value can change without a new one, and the same value can be written anew.
    beside = [got.get("page", ""), got.get("more", []), got.get("trusts", False), got["of"]]  # fmt: skip
    page, id_ = json.dumps(beside), vault_store.new_id()
    with _here(conf) as db:
        old = db.execute("SELECT * FROM copies WHERE (do, name) = (?, ?)", key).fetchone()  # fmt: skip
    new = old is None or (old["n"], old["page"]) != (got["n"], page)
    if new:
        vault_store.keep(conf, "copies", id_, got)
    with _here(conf, change=True) as db:
        if new:
            # Whoever had an older value got it before somebody changed what it is, or who may have it.
            db.execute("DELETE FROM copy_for WHERE (do, name) = (?, ?)", key)
            db.execute(
                "INSERT OR REPLACE INTO copies VALUES(?, ?, ?, ?, ?)",
                (*key, got["n"], page, id_),
            )
        db.execute(
            "INSERT OR REPLACE INTO copy_for VALUES(?, ?, ?, ?, ?)",
            (*key, me.agent, got["project"], now + int(got["copy_s"])),
        )
    if old and new:
        vault_store.gone(conf, "copies", [old["id"]])


def _copies_over(conf: paths.HarnessPaths) -> None:
    """Copies that nobody may use any more go, also those of names that nobody has asked for since."""
    if not (conf.state / "vault/here.sqlite3").exists():
        return
    with _here(conf) as db:
        over = "SELECT 1 FROM copy_for WHERE until <= ? LIMIT 1"
        if db.execute(over, (int(time.time()),)).fetchone() is None:
            return
    with _here(conf, change=True) as db:
        db.execute("DELETE FROM copy_for WHERE until <= ?", (int(time.time()),))
        old = "DELETE FROM copies WHERE (do, name) NOT IN (SELECT do, name FROM copy_for) RETURNING id"
        ended = [str(row["id"]) for row in db.execute(old).fetchall()]
        kept = {str(row["id"]) for row in db.execute("SELECT id FROM copies")}
        kept |= {
            json.loads(row["row"])[0]
            for row in db.execute("SELECT row FROM later WHERE what = 'take'")
        }
    vault_store.gone(conf, "copies", ended)
    vault_store.left_over(conf, "copies", kept)


def _copy(conf: paths.HarnessPaths, me: Who, do: str, name: str) -> Row | None:
    now = int(time.time())
    mine = "SELECT project FROM copy_for WHERE (do, name, agent) = (?, ?, ?) AND until > ?"  # fmt: skip
    with _here(conf) as db:
        rows = db.execute(mine, (do, name, me.agent, now)).fetchall()
        copy = db.execute("SELECT id FROM copies WHERE (do, name) = (?, ?)", (do, name)).fetchone()  # fmt: skip
    if copy is None or not any(
        row["project"] in ("", known(me.project)) for row in rows
    ):
        return None
    try:
        return cast(Row, vault_store.read(conf, "copies", copy["id"]))
    except HarnessError:
        return None


def _forget(conf: paths.HarnessPaths, name: str) -> None:
    if not NAME.fullmatch(name) or not (conf.state / "vault/here.sqlite3").exists():
        return
    with _here(conf, change=True) as db:
        db.execute("DELETE FROM copy_for WHERE name = ?", (name,))
        old = "DELETE FROM copies WHERE name = ? RETURNING id"
        ended = [str(row["id"]) for row in db.execute(old, (name,)).fetchall()]
    vault_store.gone(conf, "copies", ended)


# What the keeper has to hear is written down here first, so nothing is lost when it does not answer.


def _put_by(
    conf: paths.HarnessPaths, rows: Iterable[tuple[str, Sequence[Any]]]
) -> None:
    with _here(conf, change=True) as db:
        add = "INSERT INTO later(what, row) VALUES(?, ?)"
        db.executemany(add, ((what, json.dumps(row)) for what, row in rows))


def _hand_over(
    conf: paths.HarnessPaths, me: Who, keeper: str, heard: dict[str, Row] | None = None
) -> bool:
    """In the order in which it happened, and before anything else is asked: a value that did not work here is not given
    out again. If the keeper is silent, that is said, and so nobody has to wait for it twice. Says whether there may be
    more, and in ``heard`` what the keeper has said to each thing that a person had typed."""
    if not (conf.state / "vault" / "here.sqlite3").exists():
        return False
    with _here(conf) as db:
        next_ = "SELECT * FROM later ORDER BY id LIMIT ?"
        rows = db.execute(next_, (LATER,)).fetchall()
    if not rows:
        return False
    said: Row = {"used": [], "worked": [], "take": []}
    for row in rows:
        said[row["what"]].append(json.loads(row["row"]))
    takes, good = cast(list[list[Any]], said.pop("take")), True
    if said["used"] or said["worked"]:
        try:
            far(conf, me, keeper, "later", said)
        except HarnessError as exc:
            if exc.code == "vault_keeper_silent":
                raise
            # It stays written down here, and the next one says it.
            good = False
    if good:
        with _here(conf, change=True) as db:
            over = "DELETE FROM later WHERE id <= ? AND what != 'take'"
            db.execute(over, (rows[-1]["id"],))
        # Until now the keeper did not know that a session is here. So nobody could say that it has to go.
        signed_in = {str(use[1]): str(use[1]) for use in said["used"] if use[-1].startswith(vault_list.SIGN_IN)}  # fmt: skip
        _sessions(conf, signed_in, wait_s=0.1)
    # Rarely more than one: what a person has typed while the keeper was silent.
    for take in takes:
        if len(take) == 3 or take[4] <= time.time():
            got = _handed(conf, keeper, *take[:3])
            if got and heard is None:
                tell(conf, got)
            elif got and heard is not None:
                heard[take[0]] = got
    return good and len(rows) == LATER > len(takes)


def _handed(
    conf: paths.HarnessPaths, keeper: str, id_: str, given_by: Sequence[str], at: str
) -> Row | None:
    """What a person has typed goes from here only when the keeper has it, or when it cannot be opened here any more. If
    two hand it over at once, the keeper knows the second time that it has it."""
    giver, got, mine = Who(*given_by), None, "what = 'take' AND instr(row, ?)"
    try:
        said = vault_store.read(conf, "copies", id_)
    except HarnessError as exc:
        if exc.code != "sealed_gone":
            raise
    else:
        try:
            got = far(conf, giver, keeper, "take", said)
        except HarnessError as exc:
            if exc.code == "vault_keeper_silent":
                raise
            # Its disk is full, or its harness is older. `held` says it, and it is tried again.
            again = json.dumps([id_, giver, at, exc.code, int(time.time()) + RETRY_S])
            with _here(conf, change=True) as db:
                db.execute(f"UPDATE later SET row = ? WHERE {mine}", (again, id_))
            return None
    if got and at:
        _typed(conf, giver.thread, at, got["name"])
    with _here(conf, change=True) as db:
        db.execute(f"DELETE FROM later WHERE {mine}", (id_,))
    vault_store.gone(conf, "copies", [id_])
    return got


def _typed(conf: paths.HarnessPaths, thread: str, at: str, name: str) -> None:
    with _here(conf, change=True) as db:
        add = "INSERT OR IGNORE INTO typed VALUES(?, ?, ?)"
        db.execute(add, (thread, at, name))
        db.execute("DELETE FROM typed WHERE rowid <= (SELECT max(rowid) FROM typed) - ?", (TYPED,))  # fmt: skip


def held(conf: paths.HarnessPaths) -> list[str]:
    """For each thing that a person has typed here and that the keeper did not take: what it said."""
    if not (conf.state / "vault" / "here.sqlite3").exists():
        return []
    with _here(conf) as db:
        rows = db.execute("SELECT row FROM later WHERE what = 'take' ORDER BY id")
        takes = [cast(list[Any], json.loads(row["row"])) for row in rows]
    return [str(take[3]) for take in takes if len(take) > 3]


# ---- To another machine, and what it is asked there -----------------------------------------------------------------


def far(
    conf: paths.HarnessPaths,
    me: Who,
    keeper: str,
    do: str,
    said: Mapping[str, Any],
    limit: float = 0,
) -> Row:
    there = machines.reach(machines.load(conf)[keeper])
    data = json.dumps({"v": PROTOCOL, "do": do, "who": me, "said": said}).encode()
    with subprocess.Popen(
        [*there.reach, there.shell or _CALL],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        late = threading.Timer(limit or ANSWER_S, finish_group, [process])
        late.start()
        try:
            out = _talk(process, f"{_CALL}\n".encode() * bool(there.shell), data)
        finally:
            slow = not late.is_alive()
            late.cancel()
            finish_group(process)
    if slow:
        raise no("keeper_silent", machine=keeper)
    with suppress(ValueError, IndexError, TypeError, AttributeError):
        got = json.loads(out.splitlines()[-1])
        if (why := str(got.get("no", ""))) in ("vault_keeper_old", "vault_keeper_new"):
            raise HarnessError(why, detail={"machine": keeper})
        if why:
            raise HarnessError(why, detail=got.get("detail") or {})
        return cast(Row, got["yes"])
    old = process.returncode == 2
    raise no("keeper_old" if old else "keeper_silent", machine=keeper)


def _talk(process: subprocess.Popen[bytes], first: bytes, data: bytes) -> bytes:
    """The data goes only when the other end has said that it reads it. A shell that takes its commands from the same line
    can take more of it than its command, and then the question would be gone."""
    assert process.stdin and process.stdout
    with suppress(BrokenPipeError):
        process.stdin.write(first)
        process.stdin.flush()
        while (line := process.stdout.readline()) and _READY not in line:
            pass
        if line:
            process.stdin.write(data)
        process.stdin.close()
    out = process.stdout.read()
    process.wait()
    return out


def answer() -> int:
    """What another machine asks this one, which keeps the vault. Nothing but the answer goes out, and only here."""
    try:
        asked = json.load(sys.stdin.buffer)
        do = str(asked["do"])
        if asked["v"] < PROTOCOL:
            raise no("keeper_new")
        if asked["v"] > PROTOCOL or do not in (*vault_list.DO, "keeper", "forget"):
            raise no("keeper_old")
        conf, me = paths.resolve(), Who(*(str(one) for one in asked["who"]))
        allow(conf, me, do)
        said: Row = {"yes": _answered(conf, me, do, asked["said"])}
    except HarnessError as exc:
        said = {"no": exc.code, "detail": dict(exc.detail)}
    except OSError, sqlite3.Error, ValueError, KeyError, TypeError, StopIteration:
        said = {"no": "vault_not_understood"}
    print(json.dumps(said))
    return 0


def _answered(conf: paths.HarnessPaths, me: Who, do: str, said: Row) -> Row:
    if do == "keeper":
        from harness_core import vault_keeper

        return vault_keeper.set_here(conf, me, said)
    if do == "forget":
        _renamed(conf, said)
        # Whoever asks may not reach every machine that this one reaches.
        told = _told(conf, me, said, {*said.get("to", ())})
        return {"called": sorted(called_here(conf)), "told": sorted(told)}
    if do == "hello" and said.get("name"):
        return hello(conf) | {"leads_to": _leads_to(conf, me, str(said["name"]))}
    if do != "hello" and (keeper := settings(conf).keeper):
        # What lies here is not the vault any more, and nobody would hear of it.
        raise no("moved", machine=keeper)
    return vault_list.DO[do](conf, me, said | {"far": True})


# ---- When a keeper is set -------------------------------------------------------------------------------------------
# What this machine has kept until then goes there. It leaves here only when the keeper has said under which name it has
# it, so the same once more goes on where it was cut off.


def hello(conf: paths.HarnessPaths) -> Row:
    me = who(conf)
    allow(conf, me, "hello")
    return vault_list.DO["hello"](conf, me, {})


def _leads_to(conf: paths.HarnessPaths, me: Who, name: str) -> str:
    """Which vault this machine means by that name. Empty if it knows none, or if that one does not answer."""
    if name in machines.load(conf):
        with suppress(HarnessError):
            return str(far(conf, me, name, "hello", {}, ANSWER_S / 2)["id"])
    return ""


def left(conf: paths.HarnessPaths) -> int:
    """How many entries still lie here although another machine keeps the vault."""
    return vault_list.count(conf) if settings(conf).keeper else 0


def hand_in(conf: paths.HarnessPaths, me: Who, keeper: str) -> Row:
    """All that lies here. Says how many entries, which have ``other`` names there, and which ``stay`` and why."""
    names: dict[str, str] = {}
    stay: dict[str, str] = {}
    others: dict[str, str] = {}
    if not (conf.state / "vault" / "vault.sqlite3").exists():
        return {"entries": 0, "other": {}, "stay": {}}

    def note(rows: Iterable[tuple[str, str]]) -> None:
        with _here(conf, change=True) as db:
            db.executemany("INSERT INTO later(what, row) VALUES(?, ?)", rows)

    after = ""
    while rows := vault_list.some(conf, after):
        after = rows[-1]["name"]
        good = [one for one in rows if one["values"]]
        stay |= {one["name"]: "vault_value_lost" for one in rows if not one["values"]}
        # harness: allow-loop-io a page of them each time
        got = far(conf, me, keeper, "move", {"entries": good}, MOVE_S)["names"]
        stay |= {name: to["no"] for name, to in got.items() if "no" in to}
        there = {name: to for name, to in got.items() if "no" not in to}
        if there:
            vault_list.gone_over(conf, there, note)
        names |= {name: to["name"] for name, to in there.items()}
        others |= {name: "" for name, to in there.items() if name != to["name"]}
    vault_list.gone_over(conf, {}, note)
    # Under this name the keeper has another account, and nobody may get this session for it.
    _sessions(conf, others)
    while _hand_over(conf, me, keeper):
        pass
    other = {name: to for name, to in names.items() if name != to}
    with _here(conf, change=True) as db:
        new = "coalesce(json_extract(?, '$.\"' || name || '\"'), name)"
        db.execute(f"UPDATE OR IGNORE typed SET name = {new}", (json.dumps(other),))
    return {"entries": len(names), "other": other, "stay": stay}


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
    version: int
    """Which of the values under this name it is. The number never comes back, also when the name is taken out and given
    anew. So whatever was made with another one, such as a kept session, is old."""
    id: str
    """Which value it is, wherever it lies. It goes along into the vault of another machine, and there the same name and number
    can be another account. Whoever only says what it is, with another name, page or kind, leaves it as it is, and with
    another user it is another one. Nothing if the harness on the keeper is older and does not say it."""
    use: str
    """The line in the log of uses."""
    _conf: paths.HarnessPaths = field(repr=False)

    @property
    def page(self) -> str:
        return self.pages[0] if self.pages else ""

    def worked(self, ok: bool) -> None:
        """Say whether the site or service took it. After a no nobody gets it again until somebody gives another one, so
        no account is locked. Say nothing if nobody can know, for example when the site did not answer."""
        _say(self._conf, who(self._conf), self.name, self.use, ok)


def _say(conf: paths.HarnessPaths, me: Who, name: str, ref: str, ok: bool) -> None:
    """First here, so a silent keeper hears it later. And after a no nobody gets it here either."""
    if not (keeper := settings(conf).keeper):
        vault_list.DO["later"](conf, me, {"used": [], "worked": [(ref, ok)]})
        return
    _put_by(conf, [("worked", (ref, ok))])
    if not ok:
        _forget(conf, name)
    with suppress(HarnessError):
        _hand_over(conf, me, keeper)


@contextmanager
def using(conf: paths.HarnessPaths, name: str, *, what: str) -> Generator[Entry]:
    """One use. It is written down first, and refused if it may not be. Keep the values out of arguments, output and
    errors. Whoever leaves without a word on whether it worked has said nothing about the value."""
    got = _ask(conf, "open", name=name, what=what)
    hidden = tuple(got["hidden"])
    pages = (got["page"], *got.get("more", ())) if got["page"] else ()
    site = (pages, bool(got.get("trusts")))
    which = (got["n"], vault_store.own(got.get("of", "")))
    yield Entry(name, *site, got["fields"], hidden, *which, got["use"], conf)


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
    says that it was typed into a conversation, where it still stands. Says whether it is ``new``, and ``silent`` are the
    machines that may still go on with a copy of before (`take_out`). ``closes``: it is another kind now, or for others."""
    more: Row = {"fields": dict(fields), "shown": [*shown], "projects": [*projects]}
    got = _ask(conf, "give", name=name, kind=kind, what=what, page=page, chat=chat, **more)  # fmt: skip
    return {"name": name, "new": got["new"], "closes": got["closes"], "silent": tell(conf, got)}  # fmt: skip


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
    and its ``state``: ``new``, ``known`` or ``broken`` if the same is there already, ``renewed``, or ``later`` if the
    keeper has not taken it yet and it waits here. ``may`` says whether whoever asks may use it, and ``never`` that they
    are to get no value at all. ``trusts`` is what a person has said on the same card (`Entry.trusts`), and in the answer
    whether that counts now. ``at`` is the time of
    the message it was typed into, where it has no label of its own, and ``thread`` whose message, and ``chat`` says that it
    was a message if nobody knows which. ``agent`` is who asks, where the environment doesn't say it. Whoever calls hands the
    answer to `tell` afterwards, because that can take a while."""
    said, _ = vault_list.loose(
        {
            **{"label": label, "what": what, "chat": chat or bool(at), "page": page},
            **{"fields": dict(fields), "shown": [*shown], "trusts": trusts},
            "named": not at,
        }
    )
    me, rules = who(conf), settings(conf)
    me = me._replace(agent=agent or me.agent, thread=thread or me.thread)
    never = me.agent in rules.never
    # The keeper doesn't know who may what on this machine.
    said["trusts"] = trusts and may(conf, me.agent)
    if not rules.keeper:
        got = vault_list.DO["take"](conf, me, said)
        if at:
            _typed(conf, me.thread, at, got["name"])
    else:
        id_ = vault_store.new_id()
        vault_store.keep(conf, "copies", id_, said)
        _put_by(conf, [("take", (id_, me, at))])
        later: Row = {"name": "", "state": "later", "may": may(conf, me.agent)}
        got = _taken(conf, me, rules.keeper, id_, said) or later | {"never": never}
    return got | {"never": never or got["never"], "may": got["may"] and not never}


def _taken(
    conf: paths.HarnessPaths, me: Who, keeper: str, id_: str, said: Row
) -> Row | None:
    """What the keeper says to it, or nothing as long as it does not take it."""
    heard = dict[str, Row]()
    with suppress(HarnessError):
        while _hand_over(conf, me, keeper, heard) and id_ not in heard:
            pass
        with _here(conf) as db:
            waits = "SELECT 1 FROM later WHERE what = 'take' AND instr(row, ?)"
            gone = db.execute(waits, (id_,)).fetchone() is None
        if gone and id_ not in heard:
            # Somebody beside us has handed it over just now, so the keeper has it already.
            return far(conf, me, keeper, "take", said)
    mine = heard.pop(id_, None)
    for other in heard.values():
        tell(conf, other)
    return mine


def typed_names(
    conf: paths.HarnessPaths, words: Collection[tuple[str, object]]
) -> dict[tuple[str, str], list[str]]:
    """Under which names lies what a person typed into these messages on this machine, each the thread and the time. One
    that is missing means: not yet."""
    asked = [(thread, str(at)) for thread, at in words]
    if not asked or not (conf.state / "vault" / "here.sqlite3").exists():
        return {}
    get = """SELECT t.* FROM typed t WHERE (t.thread, t.at) IN
             (SELECT value ->> 0, value ->> 1 FROM json_each(?)) ORDER BY t.name"""
    found: dict[tuple[str, str], list[str]] = {}
    with _here(conf) as db:
        for row in db.execute(get, (json.dumps(asked),)):
            found.setdefault((row["thread"], row["at"]), []).append(row["name"])
    return found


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
) -> list[str]:
    """Say of something what it is, and put it under the name it belongs to. Under a name that is there it is the new
    value. ``field`` renames its one hidden field, and ``texts`` are more fields that agents may read. Says which machines
    may still go on with a copy of before (`take_out`)."""
    more: Row = {"projects": [*projects], "fields": dict(texts or {}), "field": field}
    got = _ask(conf, "sort", name=name, to=to, kind=kind, what=what, page=page, **more)
    return tell(conf, got)


class Site(NamedTuple):
    pages: tuple[str, ...]
    trusts: bool
    silent: list[str]
    """Machines that may still go on with a copy of before (`take_out`)."""
    id: str = ""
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
    more = {"add": add, "remove": remove, "trusts": trusts, "person": person}
    changes = bool(add or remove or trusts is not None)
    got = _ask(conf, "site", agent, name=name, changes=changes, **more)
    id_ = vault_store.own(got.get("of", ""))
    return Site(tuple(got["pages"]), got["trusts"], tell(conf, got), id_)


def read(conf: paths.HarnessPaths, name: str) -> dict[str, str]:
    """The fields that agents may read."""
    return _ask(conf, "read", name=name)["fields"]


class Listing(NamedTuple):
    rows: list[Row]
    others: int
    """How many more there are, for other projects."""
    at: int = 0
    """When this was the list, if the keeper is silent now."""


def listing(conf: paths.HarnessPaths) -> Listing:
    """All that this project may have, with the last use of each, and no value. If the keeper is silent, as this machine has
    last seen it."""
    me, keeper = who(conf), settings(conf).keeper
    key = (me.agent, known(me.project))
    try:
        got = _ask(conf, "list")
    except HarnessError as exc:
        if exc.code != "vault_keeper_silent":
            raise
        with _here(conf) as db:
            last = "SELECT at, said FROM seen WHERE (agent, project) = (?, ?)"
            row = db.execute(last, key).fetchone()
        if row is None:
            raise
        got = json.loads(row["said"])
        return Listing(got["entries"], got["others"], row["at"])
    if keeper:
        with _here(conf, change=True) as db:
            seen = "INSERT OR REPLACE INTO seen VALUES(?, ?, ?, ?)"
            db.execute(seen, (*key, int(time.time()), json.dumps(got)))
    return Listing(got["entries"], got["others"])


def at_hand(conf: paths.HarnessPaths) -> list[str]:
    """What whoever asks can still use on this machine while the keeper is silent."""
    if not (conf.state / "vault/here.sqlite3").exists():
        return []
    me, now = who(conf), int(time.time())
    with _here(conf) as db:
        mine = "SELECT DISTINCT name FROM copy_for WHERE agent = ? AND until > ? AND project IN ('', ?) ORDER BY name"
        rows = db.execute(mine, (me.agent, now, known(me.project))).fetchall()
    return [str(row["name"]) for row in rows]


def entries(conf: paths.HarnessPaths) -> list[Row]:
    return listing(conf).rows


def uses(conf: paths.HarnessPaths, name: str = "", *, most: int = 50) -> list[Row]:
    return _ask(conf, "uses", name=name, machine="", most=most)["uses"]


def used_on(conf: paths.HarnessPaths, machine: str) -> tuple[list[Row], list[str]]:
    """All that a machine has used, each name once. If it has used nothing, the names of those that have."""
    got = _ask(conf, "uses", name="", machine=machine, most=1)
    return got["uses"], got["machines"]


def worked(conf: paths.HarnessPaths, name: str, ok: bool) -> None:
    """Whether it worked, from somebody who gave it to a command: of the last command of this thread. The word is noted here
    first, so it is not lost when the keeper is silent."""
    me = who(conf)
    with _here(conf) as db:
        last = "SELECT ref FROM commands WHERE (thread, name) = (?, ?)"
        row = db.execute(last, (me.thread, name)).fetchone()
    if row is None:
        raise no("not_used")
    _say(conf, me, name, row["ref"], ok)


def take_out(conf: paths.HarnessPaths, name: str) -> list[str]:
    """Out of the vault, and its copies and sessions on every machine that can have one. Says which of those did not answer:
    there a copy can still be used while the keeper is silent, and a session stays until the next sign-in."""
    return tell(conf, _ask(conf, "take-out", name=name))


def tell(conf: paths.HarnessPaths, got: Row) -> list[str]:
    """After a change: this machine, those with a copy or a session and the one where it was typed hear which ``names`` it has
    no more, and which one it has now. Says which of those with a copy or a session did not answer."""
    said, me = {"names": got.get("names", {})}, who(conf)
    if not said["names"]:
        return []
    _renamed(conf, said)
    there = {*got["copies"], *got.get("sessions", ())}
    waits = {*there, got.get("typed", "")} - {"", *called_here(conf)}
    waits -= _told(conf, me, said, waits)
    if waits and (keeper := settings(conf).keeper):
        with suppress(HarnessError):
            to = said | {"to": sorted(waits)}
            got_ = far(conf, me, keeper, "forget", to, 3 * FORGET_S)
            waits -= {*got_.get("told", ())}
    return sorted(waits & there)


def _told(conf: paths.HarnessPaths, me: Who, said: Row, waits: set[str]) -> set[str]:
    """Which of these machines have heard it from here. One can be written down under a name that nobody has given it: what it
    called itself before the others had met it. So if one is not known, all are told, and each says what it is called."""
    reached = {*machines.load(conf)}
    to = [*waits] if waits <= reached else [*reached]
    if not waits or not to:
        return set()

    def heard(one: str) -> set[str]:
        try:
            got = far(conf, me, one, "forget", {"names": said["names"]}, FORGET_S)
        except HarnessError:
            return set()
        # Under this name another machine can have answered than the one that is meant.
        return {*got["called"]} if "called" in got else {one}

    with ThreadPoolExecutor(min(len(to), 16)) as pool:
        return waits & {*chain.from_iterable(pool.map(heard, to))}


def _renamed(conf: paths.HarnessPaths, said: Row) -> Row:
    """No copy of it stays here and no session that was signed in with it, and `typed_names` gives the name that it has
    now, or none."""
    names = cast(dict[str, str], said["names"])
    over = [name for name, to in names.items() if to != name]
    if names and (conf.state / "vault/here.sqlite3").exists():
        for name in names:
            _forget(conf, name)
        new = [(names[name], name) for name in over if names[name]]
        with _here(conf, change=True) as db:
            db.executemany("UPDATE OR IGNORE typed SET name = ? WHERE name = ?", new)
            db.executemany("DELETE FROM typed WHERE name = ?", ((name,) for name in over))  # fmt: skip
    _sessions(conf, names)
    return {}


def _sessions(
    conf: paths.HarnessPaths, names: Mapping[str, str], wait_s: float = BUSY_S
) -> None:
    """No session stays here under a name that means nothing or something else now. Under the same name an address or the
    yes can have been taken back. One that is just being signed in looks by itself at its end."""
    if not names or not (conf.state / "sign-in").exists():
        return
    from harness_core import sign_in

    for name, to in names.items():
        ends = sign_in.forget if to != name else sign_in.look_again
        with suppress(HarnessError):
            ends(conf, name, wait_s=wait_s)


def back(conf: paths.HarnessPaths, name: str) -> Row:
    """Make the older value the present one again. Says in ``silent`` which machines may still go on with the other
    (`take_out`), and in ``closes`` whether that is something that nobody may have now, because it is for another site."""
    got = _ask(conf, "back", name=name)
    # A keeper of an older harness does not say it.
    return {"closes": got.get("closes", False), "silent": tell(conf, got)}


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
        with _here(conf, change=True) as db:
            db.execute("DELETE FROM commands WHERE at < ?", (now - COMMANDS_S,))
            last = "INSERT OR REPLACE INTO commands VALUES(?, ?, ?, ?)"
            db.execute(last, (me.thread, name, entry.use, now))
        env = {one.variable: _field(entry, one) for one in places if not one.file}
        files_ = {one.variable: _field(entry, one).encode() for one in places if one.file}  # fmt: skip
        hide = [entry.fields[one] for one in entry.hidden]
        return creds.run_with(conf, command, env=env, files_=files_, hide=hide, limit=limit)  # fmt: skip
