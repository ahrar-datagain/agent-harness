"""One machine gives the numbers of migrations, and all others ask it.

A list that can be lost makes no number unique, so for each repository one machine has it: the one with `numbers = true`
in `[machines.NAME]` of host.toml. It answers from its own list in one transaction and asks nobody itself. Whoever asks
sends along what it knows, and keeps a copy of the list. The copy is only ever shown, and brings the list back if it was
lost there.

Neither side believes the other: of what comes in only that is taken which has its place in `_ANSWERS`, `_SLOT` and
`_OTHER`, is of that kind, and can neither write a line of its own nor stand in the way of a later question."""

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import host, locks, machines, migration_map, parity, paths, radar
from harness_core import migration_view as view
from harness_core.errors import HarnessError
from harness_core.processes import alive, finish_group

type Row = dict[str, Any]
LIMIT_S: float = 60
LOOK_S: float = 20
PAUSE_S: float = 2
REFRESH_S: Final = 900
# If it cannot be started, a shell that takes its commands from the input has to be gone too. The question would be next.
_CALL: Final = 'exec "$HOME/.local/bin/harness" migration answer; exit 127'
_ENDS: Final = {
    0: "its answer is not understood",
    255: "no connection",
    127: "no harness there",
    126: "its harness cannot be started",
    2: "its harness is older and does not know the question",
}


# What there is to ask, and what an answer to it always has.
_ANSWERS: Final[dict[str, Row]] = {
    "next": {"revision": "", "parent_revision": "", "others": []},
    "give": {"ok": True, "why": "", "given": {}, "done": {}, "left": {}, "next": ""},
    "close": {"ok": True, "updated": 0, "owner_thread": ""},
    "list": {},
}
_OTHER: Final[Row] = dict.fromkeys(
    "revision parent_revision owner_thread slug".split(), ""
)
_TEXTS: Final = "revision parent_revision owner_thread provider checkout slug base_ref status folder given_by asked"
_SLOT: Final[Row] = dict.fromkeys(_TEXTS.split(), "") | dict(created_at=0, updated_at=0)


class NoNumber(ValueError):
    """Why the other machine gives none, in words."""


class Unreached(NoNumber):
    """It did not answer. What it did until then is not known."""


def giver(config: paths.HarnessPaths) -> str:
    """The machine that has the list, or nothing if that is this one."""
    known = machines.load(config).items()
    return next((name for name, row in known if row.get(machines.NUMBERS)), "")


def _ask(
    config: paths.HarnessPaths,
    main: Path,
    do: str,
    actor: radar.Actor | None = None,
    limit: float = 0,
    **more: Any,
) -> Row:
    """One question. All numbers that are known here go along, so what lies only here is taken there as well, and so does
    the copy, for a list that was lost there. It is made anew from the answer."""
    name, home, main = giver(config), config.home.resolve(), main.resolve()
    there, limit = machines.reach(machines.load(config)[name]), limit or LIMIT_S
    try:
        root = ("rev-list", "--max-parents=0", "--first-parent", "HEAD")
        first = parity.read(main, *root).decode().split()[-1]
    except HarnessError:
        raise NoNumber("this repository has no commit yet") from None
    inside = main.is_relative_to(home)
    place = f"~/{main.relative_to(home)}" if inside else str(main)
    asked: Row = {"do": do, "path": place, "first": first, **more}
    try:
        known = _here(config, main)
    except (OSError, sqlite3.Error) as exc:
        raise NoNumber(f"nobody can read the numbers here ({exc})") from None
    asked |= {"machine": socket.gethostname(), "known": known}
    asked["copy"] = copied(config, main)
    if actor:
        asked |= {"who": actor.thread_id, "provider": actor.provider}
        asked["ids"] = sorted(radar.actor_ids(actor))
    data = json.dumps(asked).encode()
    until, code, err = time.monotonic() + limit, 0, b""
    # A harness that is just being replaced is there again a moment later.
    for pause in (PAUSE_S, 0):
        with subprocess.Popen(
            [*there.reach, there.shell or _CALL],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            try:
                sent = f"{_CALL}\n".encode() * bool(there.shell) + data
                out, err = process.communicate(sent, max(1, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise Unreached(f"{name} did not answer in {limit:.0f} s") from None
            finally:
                finish_group(process)
        said = _said(asked, out)
        if "no" in said:
            raise NoNumber(f"{name} says: {said['no']}")
        if said:
            keep(config, main, {"at": time.time(), **said["copy"]})
            return said["row"]
        code = process.returncode
        time.sleep(pause)
    last = locks.plain(err.decode(errors="replace").strip().rpartition("\n")[2], 120)
    why = _ENDS.get(code, f"its harness ended with {code}: {last}")
    raise Unreached(f"{name} can't be reached ({why})")


def _here(config: paths.HarnessPaths, main: Path) -> dict[str, list[str]]:
    """The numbers of each folder that this machine has in its own list."""
    ledger = locks.db_path(config, main)
    return view.numbers(ledger, wait=5) if ledger.is_file() else {}


def _said(asked: Row, out: bytes) -> Row:
    """The answer, if it has everything that belongs to it. Otherwise nothing: half an answer is none."""
    with suppress(ValueError, LookupError, TypeError, AttributeError):
        said = json.loads(out.splitlines()[-1])
        if isinstance(said.get("no"), str):
            return {"no": locks.plain(said["no"], 1000)}
        row, needs = _each(_plain(said["row"], 1000)), _ANSWERS[asked["do"]]
        fits = isinstance(said["row"], dict) and isinstance(said["copy"], dict)
        fits = fits and all(type(row.get(k)) is type(v) for k, v in needs.items())
        if fits and asked["do"] == "next":
            number, parent = row["revision"], row["parent_revision"]
            others = [_shaped(one, _OTHER) for one in _list(row["others"])]
            row["others"] = [*filter(None, others)]
            fits = _is_number(number) and number not in asked["known"][asked["folder"]]
            # What it follows is a name in Alembic, or nothing, and never a sentence.
            fits = fits and bool(re.fullmatch(r"[\w.-]{0,80}", parent, re.ASCII))
        if fits:
            return {"row": row, "copy": _copy(said["copy"])}
    return {}


def _plain(said: Any, most: int = 200) -> Any:
    """The same with every text in it as it may stand in what agents read."""
    if isinstance(said, dict):
        return {locks.plain(k, most): _plain(v, most) for k, v in _each(said).items()}
    if isinstance(said, list):
        return [_plain(one, most) for one in _list(said)]
    return locks.plain(said, most) if isinstance(said, str) else said


def _is_number(said: Any) -> bool:
    return isinstance(said, str) and bool(said) and migration_map.digits(said) == said


def _each(said: Any) -> Row:
    """What came as an object, or nothing."""
    return cast(Row, said) if isinstance(said, dict) else {}


def _list(said: Any) -> list[Any]:
    return cast(list[Any], said) if isinstance(said, list) else []


def _shaped(said: Any, like: Row) -> Row:
    """The fields of `like`, or nothing if one of them is of another kind or no list can take it. An older harness does
    not have all of them."""
    said = {k: v for k, v in _each(_plain(said)).items() if k in like}
    if any(type(v) is not type(like[k]) for k, v in said.items()):
        return {}
    times = [v for v in said.values() if type(v) is int]
    return like | said if all(0 <= time_ < 1 << 63 for time_ in times) else {}


def _numbers(said: Any) -> dict[str, list[str]]:
    """The numbers of each folder, without what is no number or no folder in a repository."""
    return {
        name: [*filter(_is_number, _list(numbers))]
        for name, numbers in _each(said).items()
        if name == locks.plain(name) and not {"", ".", ".."} & {*name.split("/")}
    }


def _copy(said: Any) -> Row:
    """A list as another machine tells it: the open reservations, all numbers, and the next one of each folder. A row that
    makes no sense is left out."""
    said = _each(said)
    slots = [_shaped(one, _SLOT) for one in _list(said.get("slots"))]
    slots = [s for s in slots if s and _is_number(s["revision"])]
    slots = [s for s in slots if migration_map.is_open(s)]
    numbers, following = _numbers(said.get("numbers")), _each(_plain(said.get("next")))
    for slot in slots:
        for name, number in _numbers({slot["folder"]: [slot["revision"]]}).items():
            numbers.setdefault(name, []).extend(number)
    return {
        "slots": slots,
        "numbers": numbers,
        "next": {k: v for k, v in following.items() if _is_number(v)},
    }


@contextmanager
def _wish(
    config: paths.HarnessPaths, main: Path, who: str, what: str
) -> Generator[str]:
    """The ID of one wish, written down before anybody is asked. If no number came back, the next try goes on with it,
    unless whoever asked is still waiting: then this is another wish."""
    with locks.open_db(config, main, write=True) as db:
        ask = "SELECT id, pid FROM asked WHERE who = ? AND what = ?"
        rows = db.execute(ask, (who, what)).fetchall()
        left = [row["id"] for row in rows if not alive(row["pid"])]
        id_ = [*left, uuid.uuid4().hex][0]
        new = (id_, who, what, os.getpid())
        db.execute("INSERT OR REPLACE INTO asked VALUES(?, ?, ?, ?)", new)
    over = "UPDATE asked SET pid = 0 WHERE id = ?"
    try:
        yield id_
        over = "DELETE FROM asked WHERE id = ?"
    finally:
        with locks.open_db(config, main, write=True) as db:
            db.execute(over, (id_,))


def next_number(
    config: paths.HarnessPaths, main: Path, m: Row, actor: radar.Actor, wish: Row
) -> Row:
    """The next number. If there is none, nobody stands still, and nobody can take the answer for a number."""
    folder, rules = m["folder"], m["rules"]
    try:
        what = json.dumps([folder, wish["slug"]])
        with _wish(config, main, actor.thread_id, what) as id_:
            more = dict(folder=folder, wish=wish | {"asked": id_})
            return _ask(config, main, "next", actor, **more)
    except NoNumber as no:
        way = "Write it under any name, ask again before you join it, and give it its number then"
        if start := rules["placeholder"]:
            known = locks.remember_numbers(config, main, folder, ())
            used = [int(n) for n in known if view.is_placeholder(rules, n)]
            low = int(start.ljust(rules["placeholder_digits"][0], "0"))
            free = str(max([*used, low - 1]) + 1).zfill(rules["placeholder_digits"][0])
            if view.is_placeholder(rules, free):
                way = f"Go on with placeholder {free}, and ask again before you join it"
        raise NoNumber(f"{no}. {way}") from None


def give(
    config: paths.HarnessPaths, main: Path, m: Row, actor: radar.Actor, **more: Any
) -> Row:
    """A whole page. What lies only on branches here goes along."""
    few = ("number", "name", "owner", "places", "unit", "threads")
    rows = [{k: r[k] for k in few} for r in m["migrations"] if r["places"]]
    return _ask(config, main, "give", actor, open=rows, folder=m["folder"], **more)


def mains(
    config: paths.HarnessPaths, ws: Path, only: str, shown: bool = False
) -> list[Path]:
    """The repositories of a workspace that have migrations. Mostly that is one. For what is only `shown`, one that cannot
    be opened hides none of the others."""
    ws = radar.canonical_workspace(ws)
    if shown:
        maps, _ = migration_map.each(config, ws, only)
    else:
        maps = migration_map.of_workspace(config, ws, only)
    some = {m["repo"] for m in maps}
    repos = dict.fromkeys(radar.repo_owner(r) or r for r in parity.members(ws))
    return [repo for repo in repos if radar.repo_key(repo, ws) in some]


def close(
    config: paths.HarnessPaths, ws: Path, only: str, actor: radar.Actor, **more: Any
) -> Row:
    found: Row = {"ok": True, "updated": 0}
    try:
        for main in mains(config, ws, only):
            # harness: allow-loop-io one question for each repository with migrations
            said = _ask(config, main, "close", actor, **more)
            found = said | {"updated": found["updated"] + said["updated"]}
            if not said["ok"]:
                break
    except NoNumber as no:
        return found | {"ok": False, "why": str(no)}
    return found


def refresh(config: paths.HarnessPaths, repos: Iterable[Path]) -> str:
    """Bring the copy up to date. If that fails, say why, and let nobody take its next number for one of now."""
    why: NoNumber | None = None
    for main in repos:
        try:
            if isinstance(why, Unreached):
                raise why
            # harness: allow-loop-io one question for each repository with migrations
            _ask(config, main, "list", limit=LOOK_S)
        except NoNumber as no:
            why = no
            keep(config, main, copied(config, main) | {"next": {}})
    return str(why or "")


def refresh_if_old(config: paths.HarnessPaths, main: Path) -> None:
    """For the reader in the background, and only there. A try that failed counts as well."""
    age = time.time() - copied(config, main).get("tried", 0)
    if giver(config) and not 0 <= age < REFRESH_S:
        if view.last(config.state, main, parity.store(main)):  # It has migrations.
            refresh(config, [main])


def reserved(
    config: paths.HarnessPaths, ws: Path, strict: bool = False
) -> tuple[list[Row], str]:
    """Every open reservation of a workspace, for whoever takes over there: those of the list here, and those of the
    machine that gives the numbers as they were last read, with how long ago that was. Nobody is asked.

    `machine` is where a reservation is if not here, and `asked_here` whether somebody on this machine wanted it."""
    rows = locks.list_migrations(config, ws, strict=strict)
    found = [s | {"machine": "", "asked_here": not view.far(s)} for s in rows]
    ws, ages = radar.canonical_workspace(ws), list[float]()
    if name := giver(config):
        for main in dict.fromkeys(radar.repo_owner(r) or r for r in parity.members(ws)):
            copy, key = copied(config, main), radar.repo_key(main, ws)
            if copy or view.last(config.state, main, parity.store(main)):
                ages.append(copy.get("at", 0))
            for slot in copy.get("slots", ()):
                if slot["status"] == "reserved":
                    here = view.far(slot) == f" on {socket.gethostname()}"
                    slot |= {"repo": key, "machine": name, "asked_here": here}
                    found.append(slot)
    old = {"machine": name, "at": min(ages)} if ages else None
    return found, view.copied(old, time.time()).removeprefix(" · ")


def copied(config: paths.HarnessPaths, main: Path) -> Row:
    with suppress(sqlite3.Error, OSError, ValueError):
        with view.opened(view.store(config.state, parity.store(main))) as db:
            return _each(view.kept(db, "giver").get("giver")) if db else {}
    return {}


def keep(config: paths.HarnessPaths, main: Path, copy: Row) -> None:
    store, now = view.store(config.state, parity.store(main)), time.time()
    with suppress(sqlite3.Error, OSError), view.writing(config.state, store) as db:
        row = ("giver", now, json.dumps(copy | {"tried": now}))
        db.execute("INSERT OR REPLACE INTO kept(name, at, said) VALUES(?, ?, ?)", row)


# --- the machine that gives them ---------------------------------------------------------------------------------------


def answer(config: paths.HarnessPaths, asked: Mapping[str, Any]) -> Row:
    """What another machine asks, from the list that lies here."""
    if other := giver(config):
        raise NoNumber(f"it has no list itself and asks {other}")
    main, kind = host.place(config, asked["path"]).resolve(), b""
    first = re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", asked["first"])
    if main.is_relative_to(config.home.resolve()) and (main / ".git").exists():
        if first and radar.canonical_workspace(main) == main:
            with suppress(HarnessError):
                kind = parity.read(main, "cat-file", "-t", first[0])
    if kind != b"commit\n":
        put = "`harness move project` puts it there"
        at = locks.plain(asked["path"])
        raise NoNumber(f"it has no such repository at {at}. {put}")
    own, copy = _numbers(asked["known"]), _copy(asked["copy"])
    asked = _plain({k: v for k, v in asked.items() if k not in ("known", "copy")})
    do, far, folder = asked["do"], asked["machine"], asked.get("folder", "")
    if do not in _ANSWERS:
        raise KeyError(do)
    row: Row = {}
    ws = radar.resolve_workspace(main, config=config)
    key = radar.repo_key(main, ws)
    slots, git = copy["slots"], parity.store(main)
    for name in own.keys() | copy["numbers"].keys():
        numbers = {*own.get(name, ()), *copy["numbers"].get(name, ())}
        # harness: allow-loop-io a repository has one folder of migrations, or a few
        locks.remember_numbers(config, main, name, numbers)
    locks.bring_back(config, ws, main, key, slots)
    maps = view.last(config.state, main, git) if do == "give" else []
    if do in ("next", "give") and folder not in [m["folder"] for m in maps]:
        try:
            maps = migration_map.read(config, ws, main)
            known = folder in [m["folder"] for m in maps]
            why = "" if known else migration_map.hidden(main)
        except HarnessError as exc:
            raise NoNumber(migration_map.unclear(main, exc)) from None
        if not known:
            none = f"no branch there has a folder of migrations {folder!r}"
            raise NoNumber(why or none)
    if do != "list":
        ids = frozenset(asked["ids"])
        actor = radar.Actor(asked["who"], asked["provider"], True, observed=ids)
        if do == "next":
            m = next(m for m in maps if m["folder"] == folder)
            if m["unsure"]:
                raise NoNumber(m["next"])
            wish = asked["wish"]
            wish["checkout"] += f" on {far}"
            wish["written"] = own.get(folder, ())
            try:
                row = locks.reserve_number(config, ws, main, m, actor, wish)
            except ValueError as exc:
                raise NoNumber(str(exc)) from None
        elif do == "give":
            rows = [r | {"owner": f"{view.at(r)} on {far}"} for r in asked["open"]]
            more = dict(by=asked["by"], rest=asked["rest"], at=(main, key, folder))
            row = locks.give_migrations(
                config, ws, actor, asked["page"], files_there=rows, **more
            )
        else:
            more: Row = {"status": asked["status"], "force": asked["force"] is True}
            closed = locks.close_migration_slots(
                config, ws, actor, _list(asked["numbers"]), repo_rel=key, **more
            )
            row = {"owner_thread": "", **closed}
    slots = locks.list_migrations(config, ws, repo_rel=key, include_closed=True)
    copy = {
        "slots": [s for s in slots if migration_map.is_open(s)],
        "numbers": _here(config, main),
        "next": {m["folder"]: m["next"] for m in view.last(config.state, main, git)},
    }
    return {"row": row, "copy": copy}


def serve() -> int:
    """`harness migration answer`: one question on standard input, one line as the answer, whatever the question is."""
    try:
        said = answer(paths.resolve(), json.loads(sys.stdin.buffer.read(1 << 24)))
    except HarnessError as exc:
        said = {"no": f"this cannot be answered ({exc.code})"}
    except (NoNumber, OSError, sqlite3.Error) as exc:
        said = {"no": str(exc)}
    except Exception as exc:
        kind = type(exc).__name__
        said = {"no": f"the question is not understood, one of us is older ({kind})"}
    print(json.dumps(said))
    return 0
