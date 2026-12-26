"""What the owner has typed on any of our machines, found on each of them within minutes.

Every machine keeps one list of what was typed there, and writes no other. When it asks the shared place for the notes, it
leaves its list there and takes those of the others along. A list has two parts, up to the last night and since then, and each
goes as a whole if it has changed. So nothing is merged, and what one machine forgets or cleans is so everywhere with the next
visit.

The list comes straight from T3. What was typed in a terminal comes from the daily text, so that is there after the next
night. A password never leaves the machine on which it was typed: each word goes through the known secrets of that machine
before anything of it is kept or cut (`_clean`). What T3 can't say of whom it is doesn't count (`_CAME`).

A search looks only into the copies here, and into T3 for the words of today. It says how old the part of each machine is."""

import hashlib
import json
import re
import signal
import sqlite3
import threading
import time
import zlib
from collections.abc import Collection, Generator, Iterable, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    files,
    history_state,
    machines,
    migration_view,
    neighbours,
    paths,
    shared,
    t3_runs,
    words,
)
from harness_core.errors import HarnessError
from harness_core.history_days import Damaged, Days, bytes_of
from harness_core.history_known import Known, Redactor, findable
from harness_core.history_rules import REASONING
from harness_core.history_state import Settings, State
from harness_core.history_t3 import ATTACHMENT_ONLY
from harness_core.history_text import (
    items_of,
    key_of,
    label,
    line_of,
    words_of,
)
from harness_core.processes import finish_group
from harness_core.shared import Again, No, Place
from harness_core.shared_get import heard, line_to

VERSION: Final = 1
_FORM: Final = 1
"""One more whenever a list has to be made anew after an update."""
FRESH_S: Final = 60.0
"""A search asks the place again if the last visit is longer ago."""
LATE_S: Final = 900.0
"""A machine that has said nothing for so long is named in an answer. It comes every five minutes."""
_BEHIND_S: Final = 600.0
"""So far back T3 is read again, because a message can be on its way while somebody reads."""
_LIMIT_S: Final = 120
_MOST: Final = 64 << 20
_ASKED: Final = 300
_PARTS: Final = 2
_NUMBER: Final = 64

_THREADS: Final = "orchestration_v2_projection_threads"
_MESSAGES: Final = "orchestration_v2_projection_messages"
_REQUESTS: Final = "orchestration_v2_projection_runtime_requests"
_ITEMS: Final = "orchestration_v2_projection_turn_items"
_PROJECTS: Final = "projection_projects"


def _texts(*names: str) -> dict[str, str]:
    return dict.fromkeys(names, "TEXT")


_COLUMNS: Final = {
    _THREADS: _texts("thread_id", "project_id", "title", "deleted_at", "payload_json"),
    _MESSAGES: _texts("message_id", "thread_id", "role", "created_at", "updated_at")
    | _texts("payload_json"),
    _REQUESTS: _texts("thread_id", "node_id", "kind", "status", "resolved_at")
    | _texts("payload_json"),
    _ITEMS: _texts("node_id", "type", "payload_json"),
    _PROJECTS: _texts("project_id", "title"),
}
_INDEXES: Final = {
    _MESSAGES + "_latest_user_idx": ("thread_id", "updated_at", "message_id"),
    _MESSAGES + "_thread_created_idx": ("thread_id", "created_at", "message_id"),
    _REQUESTS + "_thread_status_idx": ("thread_id", "status"),
    _ITEMS + "_node_ordinal_idx": ("node_id", "ordinal"),
}
_FUNCTIONS: Final = ("coalesce", "glob", "instr", "json_extract", "json_valid")
# What an agent has said last before it.
_BEFORE: Final = f"""(
    SELECT json_extract(a.payload_json, '$.text') FROM {_MESSAGES} a INDEXED BY {_MESSAGES}_thread_created_idx
     WHERE a.thread_id = m.thread_id AND a.created_at < m.created_at AND a.role = 'assistant'
       AND instr(a.message_id, '{REASONING}') = 0 AND json_valid(a.payload_json)
     ORDER BY a.created_at DESC, a.message_id DESC LIMIT 1)"""
_TYPED: Final = f"""
    SELECT m.created_at, m.thread_id, p.title, t.title, json_extract(m.payload_json, '$.text', '$.attachments'), {_BEFORE}
      FROM {_THREADS} t CROSS JOIN {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
      LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE m.thread_id = t.thread_id AND m.role = 'user' AND m.updated_at >= ? AND t.deleted_at IS NULL AND {words.TYPED}
"""
# T3 marks every answer on a card as the owner's. In a helper's thread it was mostly an agent, so those don't count. A card
# for a password or a key is of another kind, and nothing here reads it.
_CARDS: Final = f"""
    SELECT r.resolved_at, r.thread_id, p.title, t.title, json_extract(r.payload_json, '$.answers'),
           json_extract(i.payload_json, '$.questions')
      FROM {_THREADS} t CROSS JOIN {_REQUESTS} r INDEXED BY {_REQUESTS}_thread_status_idx
      LEFT JOIN {_ITEMS} i INDEXED BY {_ITEMS}_node_ordinal_idx ON i.node_id = r.node_id AND i.type = 'user_input_request'
      LEFT JOIN {_PROJECTS} p ON p.project_id = t.project_id
     WHERE r.thread_id = t.thread_id AND r.status = 'resolved' AND r.kind = 'user_input' AND r.resolved_at >= ?
       AND t.deleted_at IS NULL AND json_valid(r.payload_json) AND coalesce(json_valid(i.payload_json), 1)
       AND NOT (json_valid(t.payload_json)
                AND coalesce(json_extract(t.payload_json, '$.lineage.relationshipToParent'), '') = 'subagent')
"""
_LIVE: Final = f"SELECT t.thread_id FROM {_THREADS} t WHERE t.deleted_at IS NULL"
# In a thread that came from another machine, or from before T3's time, all that anybody has said to it stands there as the
# owner's.
_CAME: Final = f"""
    SELECT t.thread_id FROM {_THREADS} t WHERE EXISTS (
      SELECT 1 FROM {_MESSAGES} m INDEXED BY {_MESSAGES}_latest_user_idx
       WHERE m.thread_id = t.thread_id AND m.role = 'user' AND {words.BROUGHT})
"""


class Row(NamedTuple):
    """One that was typed. ``at`` is in UTC, as T3 writes it."""

    at: str
    thread: str
    project: str
    title: str
    text: str
    before: str
    """The sentence of an agent that it answers, or the question on the card."""


class Age(NamedTuple):
    """Up to when the words of a machine are here. ``why`` says what is wrong, if anything is."""

    machine: str
    at: float
    why: str


class Found(NamedTuple):
    rows: list[tuple[str, Row]]
    """With the machine, or nothing for this one."""
    ages: list[Age]


# --- the list of this machine -----------------------------------------------------------------------------------------


class _Kept(NamedTuple):
    of: str
    """From what it was made: the last good night, the known secrets and what is forgotten."""
    since: str
    """From then on T3 is asked for what is new."""
    at: float
    came: list[str]
    rows: list[Row]


def _folder(config: paths.HarnessPaths) -> Path:
    return config.state / "said"


def _put(config: paths.HarnessPaths, name: str, data: bytes) -> None:
    files.ensure_private_dir(_folder(config), base=config.state)
    files.atomic_write(_folder(config) / name, data)


def _kept(config: paths.HarnessPaths) -> _Kept | None:
    with suppress(OSError, ValueError, TypeError):
        raw = json.loads((_folder(config) / "own.json").read_bytes())
        return _Kept(*raw)._replace(rows=[Row(*row) for row in raw[-1]])
    return None


def _state(config: Settings) -> tuple[State, Known, str]:
    """The known secrets of this machine, and from what a list is made now. Nothing is given before one night has gone through
    everything: until then a word can hold a password that only a later source names as one."""
    state = history_state.look(config)
    if not state or "whole" not in state.run:
        raise No("no night has gone through everything there yet")
    known = Known(config.secrets, state.secrets)
    made = [_FORM, state.run["whole"], *known.which(), len(state.forgotten)]
    return state, known, json.dumps(made)


@contextmanager
def _t3() -> Generator[sqlite3.Connection]:
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=_FUNCTIONS) as db:
        yield db


def _typed(db: sqlite3.Connection, since: str) -> list[Row]:
    """What was typed since then, with all that an agent has said before it. `_clean` makes one sentence of that."""
    rows: list[Row] = []
    for at, thread, project, title, raw, before in db.execute(_TYPED, (since,)):
        text, attached = json.loads(raw)
        said, quoted = words.plain(text if text and text != ATTACHMENT_ONLY else "")
        names = [f"[attached: {line_of(x.get('name'))}]" for x in items_of(attached)]
        said = "\n".join(filter(None, (said, *names)))
        about = line_of(project, "no project"), line_of(title, "untitled")
        rows.append(Row(at, thread, *about, said, quoted or before or ""))
    for at, thread, project, title, answers, asks in db.execute(_CARDS, (since,)):
        about = line_of(project, "no project"), line_of(title, "untitled")
        asked = {str(q.get("id")): words_of(q.get("question")) for q in items_of(json.loads(asks or "[]"))}  # fmt: skip
        given = cast(dict[str, object], json.loads(answers or "{}"))
        for key, said in given.items():
            rows.append(Row(at, thread, *about, words_of(said), asked.get(key, "")))
    return [row for row in rows if row.text.strip()]


def _from_text(config: Settings, state: State, known: Known, skip: Collection[str]) -> list[Row]:  # fmt: skip
    """What was typed where T3 has nothing: in a terminal, and in threads that are gone from T3. The night has cleaned it, but
    it couldn't see into T3's addresses."""
    days, rows, redact = Days(config.root, config.zone), list[Row](), Redactor(known)
    for key, found in days.walk().items():
        if key in skip or key in state.forgotten:
            continue
        for path in found.values():
            with suppress(Damaged, FileNotFoundError):
                if b" Owner (" not in bytes_of(path):
                    continue
                doc, before = days.read(path), ""
                thread = doc.about.get("thread", "")
                about = thread, doc.about.get("project", ""), label(doc)
                for e in doc.entries:
                    if e.who == "Agent":
                        before = e.text
                    elif e.who == "Owner":
                        at = _utc(e.at.timestamp())
                        said, quoted = words.plain(e.text)
                        asked = _asked(redact(quoted) if quoted else before)
                        rows.append(Row(at, *about, said, asked))
    known.use()
    return rows


def _utc(at: float) -> str:
    when = datetime.fromtimestamp(at, UTC)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


_ENDS: Final = re.compile(r"(?<=[.!?…:])\s+|\n+")


def _asked(said: str) -> str:
    """The sentence that somebody has answered: the last question near the end, or else the last sentence."""
    parts = [x for x in _ENDS.split(said.strip()) if any(c.isalnum() for c in x)][-8:]
    asks = [one for one in parts if one.rstrip(" *_`)").endswith("?")]
    one = " ".join((asks or parts or [""])[-1].split())
    return one if len(one) <= _ASKED else f"{one[: _ASKED - 1]}…"


def _clean(rows: Iterable[Row], known: Known) -> list[Row]:
    """The same without secrets, also where one word names what an earlier one has. Whole pieces go through it, and only
    then is anything cut. What is learned here is used here: only the nightly run writes the list of known secrets."""
    rows, redact = [*rows], Redactor(known)
    while True:
        size = len(known)
        done = [
            row._replace(
                title=redact(row.title),
                text=redact(row.text),
                before=redact(row.before),
            )
            for row in rows
        ]
        known.use()
        if len(known) == size:
            return [row._replace(before=_asked(row.before)) for row in done]


def settle() -> None:
    """Make the list of this machine anew, in a process of its own. It is due after each night, and after somebody has
    forgotten something."""
    config, why = paths.resolve(), ""
    with (
        suppress(HarnessError),
        files.exclusive_lock(_lock(config, "own"), timeout_s=0),
    ):
        try:
            _settle(config)
        except (No, HarnessError, sqlite3.Error) as exc:
            why = _why(exc)
        _put(config, "why", why.encode())


def _settle(config: paths.HarnessPaths) -> None:
    began, chosen = time.time(), history_state.settings()
    state, known, of = _state(chosen)
    last = _kept(config)
    if last and last.of == of:
        return
    with _t3() as db:
        rows = _typed(db, "")
        live = {thread for (thread,) in db.execute(_LIVE)}
        came = {thread for (thread,) in db.execute(_CAME)}
    came |= {*last.came} if last else set()
    skip = {*map(key_of, came | live)}
    size, rows = len(known), _clean(rows, known)
    text = _from_text(chosen, state, known, skip)
    if len(known) > size or known.which() != state.secrets:
        # A run is at work or was cut off, or somebody has named a password only today: the text can still have it.
        rows, text = _clean(rows, known), _clean(text, known)
    rows += text
    since = _utc(began - _BEHIND_S)
    kept = _Kept(of, since, began, sorted(came), sorted(rows))
    _put(config, "own.json", json.dumps(kept).encode())


def _lock(config: paths.HarnessPaths, name: str) -> Path:
    files.ensure_private_dir(_folder(config), base=config.state)
    return _folder(config) / f"{name}.lock"


def _own(config: paths.HarnessPaths) -> tuple[list[list[Row]], float]:
    """What was typed here, up to the last night and since then, and up to when that goes. It is this moment, or if T3 can't be
    read just now, when that went well last."""
    chosen = history_state.settings()
    state, known, of = _state(chosen)
    kept = _kept(config)
    new = not kept or kept.of != of
    if new and not files.lock_is_held(_lock(config, "own")):
        # As long as the night is at work, its text and what it knows change all the time.
        if not kept or not history_state.at_work(chosen):
            migration_view.away("from harness_core.shared_words import settle; settle()")  # fmt: skip
    if not kept:
        with suppress(OSError):
            if why := (_folder(config) / "why").read_text():
                raise No(f"its list can't be made: {why}")
        raise No("its list is just being made")
    old, since, at, size = kept.rows, list[Row](), kept.at, len(known)
    with suppress(HarnessError, sqlite3.Error):
        now = time.time()
        with _t3() as db:
            since = _typed(db, kept.since)
        since, at = _clean(since, known), now
    if new or len(known) > size:
        old = _clean(old, known)
    parts = [[x for x in y if key_of(x.thread) not in state.forgotten] for y in (old, since)]  # fmt: skip
    return parts, at


# --- from machine to machine --------------------------------------------------------------------------------------------


def _bare(text: str) -> bool:
    """Whether a word can be a password and little else. No rule sees one that nobody has named, so it stays here."""
    parts = text.split(None, 3)
    return len(parts) < 4 and any(findable(x.strip("\"'`.,;:")) for x in parts)


def _packed(rows: Iterable[Row]) -> bytes:
    """A part of a list as it lies and goes: first its number, so that nobody has to keep that beside it."""
    raw = json.dumps([row for row in rows if not _bare(row.text)]).encode()
    return hashlib.sha256(raw).hexdigest().encode() + zlib.compress(raw)


def _of(data: bytes) -> str:
    return data[:_NUMBER].decode("ascii", "replace")


def _rows(data: bytes) -> list[Row]:
    """A part as another machine has sent it. One that has not the form that is written here is refused as a whole."""
    try:
        raw = zlib.decompressobj().decompress(data[_NUMBER:], _MOST)
        rows = [Row(*row) for row in json.loads(raw)]
        if hashlib.sha256(raw).hexdigest() != _of(data):
            raise ValueError
        for row in rows:
            if any(type(one) is not str for one in row):
                raise ValueError
            datetime.fromisoformat(row.at)
    except TypeError, ValueError, zlib.error:
        raise No("a list that came can't be read") from None
    return rows


def _copies(config: paths.HarnessPaths, name: str) -> list[bytes]:
    """The parts of another machine's list that lie here, empty where there is none."""
    out: list[bytes] = []
    for n in range(_PARTS):
        try:
            out.append((_folder(config) / f"{name}.{n}.z").read_bytes())
        except FileNotFoundError:
            out.append(b"")
    return out


def _tidy(config: paths.HarnessPaths, names: Collection[str]) -> None:
    for old in _folder(config).glob("*.z"):
        if old.stem.rpartition(".")[0] not in names:
            # harness: allow-private-unlink The copy of a machine that no longer takes part.
            old.unlink(missing_ok=True)


def _seen(config: paths.HarnessPaths) -> dict[str, Any]:
    with suppress(OSError, ValueError, HarnessError):
        said: object = files.read_state(_folder(config) / "seen.json", default={})
        if isinstance(said, dict):
            return cast(dict[str, Any], said)
    return {}


def _others(config: paths.HarnessPaths) -> list[str]:
    """At the place: the machines that give their words and get those of the others. One that only takes runs does neither."""
    known, me = machines.load(config), neighbours.name_here(config.state)
    return [x for x, row in known.items() if x != me and not row.get(machines.NO_VAULT)]


def give(config: paths.HarnessPaths) -> int:
    """`harness commits words`, started over ssh: take the list of the machine that has come, and give it all others."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(_LIMIT_S)
    out: list[bytes] = []
    try:
        asked = shared.hear(0)
        if asked.get("v") != VERSION:
            raise No("its harness has another version of this")
        who = shared.caller(config, asked)
        if who not in _others(config):
            raise No(f"{who} only takes runs, so it gets no words of the owner")
        mine: dict[str, Any] = asked["mine"]
        have, others = cast(dict[str, list[str]], asked["have"]), _others(config)
        there = _there(config, [x for x in others if x != who], have, out)
        here = [*map(_of, _copies(config, who))]
        want = [n for n, of in enumerate(mine["of"][:_PARTS]) if of != here[n]]
        shared.say(1, {"want": want, "there": there})
        for n in want:
            data = shared.exactly(0, min(int(mine["size"][n]), _MOST))
            _rows(data)
            _put(config, f"{who}.{n}.z", data)
        at = _seen(config).get(who, {}).get("at", 0)
        if mine["of"]:
            at = time.time() - max(0.0, float(mine["ago"]))
        row = {"at": at, "why": str(mine["why"])}
        files.update_state(
            _folder(config) / "seen.json",
            lambda seen: {**cast(Any, seen or {}), who: row},
        )
        _tidy(config, others)
        for data in out:
            files.write_all(1, data)
        # The other one hangs up only after this. Else it could do so while its list is being put down here.
        shared.say(1, {"kept": True})
    except No as no:
        with suppress(BrokenPipeError):
            shared.say(1, shared.refusal(no))
    except BrokenPipeError:
        pass
    except (HarnessError, OSError, KeyError, TypeError, ValueError) as exc:
        with suppress(BrokenPipeError):
            no = No(f"its harness can't answer ({_why(exc)})")
            shared.say(1, shared.refusal(no))
    return 0


def _there(
    config: paths.HarnessPaths,
    others: Collection[str],
    have: dict[str, list[str]],
    out: list[bytes],
) -> dict[str, Any]:
    """What the place has of itself and of these machines. What the one that has come lacks goes to ``out``."""
    now, seen, there = time.time(), _seen(config), dict[str, Any]()

    def add(name: str, parts: Sequence[bytes], at: float, why: str) -> None:
        has = have.get(name) or [""] * _PARTS
        lacks = [b"" if _of(x) == has[n] else x for n, x in enumerate(parts)]
        out.extend(filter(None, lacks))
        ago = max(0.0, now - at) if at else None
        there[name] = {"size": [*map(len, lacks)], "ago": ago, "why": why}

    me = neighbours.name_here(config.state) or "the shared place"
    try:
        parts, at = _own(config)
        add(me, [*map(_packed, parts)], at, "")
    except (No, HarnessError) as exc:
        add(me, [], 0, _why(exc))
    for name in others:
        row = seen.get(name, {})
        add(name, _copies(config, name), row.get("at", 0), row.get("why", ""))
    return there


def _why(exc: Exception) -> str:
    if isinstance(exc, HarnessError):
        return exc.code
    return str(exc) if isinstance(exc, No) else type(exc).__name__


def due(config: paths.HarnessPaths, place: Place) -> None:
    """Go there again if it is time."""
    if not 0 <= time.time() - _seen(config).get("tried", 0) < 300:
        with suppress(No, HarnessError, OSError):
            visit(config, place)


def visit(config: paths.HarnessPaths, place: Place) -> None:
    """Leave the list of this machine at the place, and take along those of the others that have changed."""
    with files.exclusive_lock(_lock(config, "visit"), timeout_s=0):
        last, row = _seen(config), dict[str, Any]()
        try:
            try:
                row = _visit(config, place, last)
            except Again:
                # The place has only now left on this machine by what it is known.
                row = _visit(config, place, last)
        except (No, HarnessError, OSError, KeyError, TypeError, ValueError) as exc:
            why = _why(exc)
            row = {"why": shared.plain(why)}
            raise No(why) from None
        finally:
            said = {**last, "why": "", **row, "tried": time.time(), "place": place.name}
            _put(config, "seen.json", json.dumps(said).encode())


def _visit(
    config: paths.HarnessPaths, place: Place, last: dict[str, Any]
) -> dict[str, Any]:
    parts, ago, why = list[bytes](), 0.0, ""
    try:
        rows, at = _own(config)
        parts, ago = [*map(_packed, rows)], time.time() - at
    except (No, HarnessError) as exc:
        why = _why(exc)
    size = [*map(len, parts)]
    mine = {"of": [*map(_of, parts)], "size": size, "ago": ago, "why": why}
    have = {x: [*map(_of, _copies(config, x))] for x in last.get("there", {})}
    there: dict[str, Any] = {}
    with line_to(place, "words") as line:
        assert line.stdin and line.stdout
        ask = {"v": VERSION, "mine": mine, "have": have}
        said, now = heard(line, config, place, ask), time.time()
        late = threading.Timer(_LIMIT_S, finish_group, (line,))
        late.start()
        try:
            for n in cast(list[int], said["want"]):
                files.write_all(line.stdin.fileno(), parts[n])
            for name, one in said["there"].items():
                if not machines.NAME.fullmatch(name):
                    raise No("its answer can't be read")
                for n, size in enumerate(one["size"][:_PARTS]):
                    if size:
                        size = min(int(size), _MOST)
                        came = shared.exactly(line.stdout.fileno(), size)
                        _rows(came)
                        _put(config, f"{name}.{n}.z", came)
                at = now - float(one["ago"]) if one["ago"] is not None else 0
                there[name] = {"at": at, "why": shared.plain(one["why"])}
            shared.hear(line.stdout.fileno())
        finally:
            late.cancel()
    _tidy(config, there)
    return {"there": there, "at": now}


# --- the search ---------------------------------------------------------------------------------------------------------


def everywhere(config: paths.HarnessPaths, *, visits: bool = True) -> Found:
    """All that the owner has typed, as far as it is known here, and how old the part of each machine is. Without `visits` nobody
    else is asked first, for whoever can't wait."""
    place = shared.place(config)
    me = neighbours.name_here(config.state) or "this machine"
    if place and not place.here and visits:
        if not 0 <= time.time() - _seen(config).get("at", 0) < FRESH_S:
            with suppress(No, HarnessError, OSError):
                visit(config, place)
    rows, ages = list[tuple[str, Row]](), list[Age]()
    try:
        parts, at = _own(config)
        rows += (("", row) for part in parts for row in part)
        ages.append(Age(me, at, ""))
    except (No, HarnessError) as exc:
        ages.append(Age(me, 0, _why(exc)))
    seen = _seen(config)
    if place and not place.here:
        # As long as the place doesn't answer, nothing new comes from any other machine either.
        there, late = seen.get("there", {}), seen.get("why", "")
    else:
        # The place doesn't always stand in its own settings. It is the one to which others have come.
        others, late = _others(config), ""
        there = {x: seen.get(x, {}) for x in others if seen.keys() & {*others}}
    if place and not there:
        ages.append(Age(place.name, 0, late or "it was not asked yet"))
    for name, row in there.items():
        at, why = row.get("at", 0), row.get("why", "") or late
        try:
            copies = filter(None, _copies(config, name))
            rows += ((name, one) for data in copies for one in _rows(data))
        except No, OSError:
            at, why = 0, "its list here can't be read"
        ages.append(Age(name, at, why or ("" if at else "it has given nothing yet")))
    return Found(rows, ages)


def shown(ages: Sequence[Age], now: float) -> list[str]:
    """How far an answer goes, for a person: all machines in one line, and one more for each that is behind."""
    good = [one for one in ages if one.at and now - one.at < LATE_S]
    oldest = neighbours.since(now - min((one.at for one in good), default=now))
    out = [f"Asked: {', '.join(x.machine for x in good) or 'no machine'}. What was typed there up to {oldest} ago is in it."]  # fmt: skip
    for one in ages:
        if one not in good:
            why = f" ({one.why})" if one.why else ""
            until = f"since {neighbours.since(now - one.at)}" if one.at else "at all"
            out.append(f"NOT in it: what was typed on {one.machine} {until}{why}.")
    return out
