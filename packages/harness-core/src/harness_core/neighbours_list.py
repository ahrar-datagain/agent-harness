"""The list of who changes what on all machines, as it is kept on each of them, and who changes the same place.

What a machine says of itself is in parts, each with a number that only grows. `neighbours_look` writes those of this
machine, `neighbours_meet` brings those of the others, and nobody here asks Git, T3 or another machine."""

import hashlib
import json
import os
import re
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import lru_cache, partial
from itertools import zip_longest
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, migration_view, neighbours, own_changes, threads
from harness_core.neighbours import APART, CLASH, CROWD, READY, Row, address
from harness_core.threads import Address

SAME_S: Final = 60
"""Two times that travelled apart from each other are the same if they are not further apart than this."""
TALK_S: Final = 1800
"""Who has talked so shortly before a thing began can have settled it already."""
THREADS: Final = "threads"
NEW: Final = (
    "how each machine counts its days, and since when it notes what the sorting takes",
    "what the pieces with a packet have cost",
    "the usage windows for each offered model, the review targets and the number of reader places",
    "why no reader is at a hand-in, and when one begins",
    "the T3 main thread reading, its time and the write log size",
    "which threads T3 itself has put to rest with something still out, and how their last turn ended",
    "whose turn it is to write the tickets, and which versions went back",
    "turn starts including no start, titles and starts in automatic rest, pending moves and explicitly held queues",
    "how each piece has begun: the conversation before it, and the words of its packet",
    "to whom each reading was given, and when it ended",
    "who received reports of an open or moved thread before its latest line",
    "which desk messages follow a writer and which address one recipient",
    "the project and repositories of a former desk or moved thread still named in a report",
    "the repository, unit, lead and time of an open hand-in before its commit is here",
    "host samples, observed helpers and activity beside the offer of room",
    "estimated extra agents or run cores and occupied intervals behind each estimate",
    "requested threads by provider, separate from running agents in machine activity",
    "verified work, observed releases and token coverage for each project's nightly numbers, until they were taken out",
    "individual ordinary helper outcomes with the original run, launch and first observation, until they were taken out",
    "which open faults a live commit names",
    "a helper's turn that nobody of its piece began, until that was taken out",
    "when the commit of each reading was handed in",
    "since when a turn that hasn't begun waits for its start",
    "since when a machine can't read what stands in its list from before",
    "when a hand-in was said that a verdict has renewed",
    "whose hand-in waits for a reader",
    "a question or a stopped thread of a kind that only a newer harness knows",
    "of each thread that rests its last words and whether something of its own wakes it, and when T3 told a lead of an end",
    "on which ticket a hand-in and its reading stand",
    "the writer targets each machine offers for new work",
    "which models and efforts a caller can keep for new work",
)
"""One line for every field that is new in `plain` since its 17th form, however deep, the newest last. It is a list and no number, because
two branches once raised the same number to the same value, and Git put them together without a word. Two new lines clash: keep both."""
DOOR: Final = 17 + len(NEW)
"""Which form `plain` knows.


A harness that does not know a field drops it, and passes the part on with the same number. So each part carries the oldest
door that it went through, and one that has a gap is asked for again wherever somebody has it without. Without a door it is
from a time when nobody counted."""
HANDED: Final = "handed"
"""The same as `handed.PART`, which a hook need not load for this."""
REPOSITORY: Final = "repo:"
READ: Final = "read"
READ_BEFORE: Final = "read-before"
"""What readers have said, today and before. Only whoever asks for it reads these two. See `who_read`."""
NUMBERS: Final = "numbers"
"""What each day has brought in each project (`numbers.days`). It is new once a night, and what `numbers.began` counts once an hour. Only whoever asks for it reads it."""
TEXTS: Final = "texts"
"""What each machine has said to its agents, and what of that is being tried (`improve`). Only that asks for it."""
PACKETS: Final = "packets"
"""Until 29 December 2026 each machine said here what its emptied conversations had cost. An older one still does. It isn't taken in here, so nobody gets it from this machine."""
SMALL: Final = 1 / 10
"""What two threads share is only listed while it is less than this of what each of them changes. Of 297 real pairs within
two hours that was so for 273."""
FEW: Final = 3
"""Two that change one function are told all the same, if no more threads than these change it. What more of them change is
a large screen or a helper of many tests, as real lists show."""
MOST: Final = 20
"""How many parts of a machine are kept in mind that did not get through the door."""
_NO_PART: Final = "no such part"
"""Only another version of the harness knows a part of this name. Nothing here needs it, so nothing is missing either."""
LARGEST: Final = 1 << 25
"""How much a part or an answer may be when it is unpacked. A thousand threads need about a third of it."""
_LINK: Final = "t3-thread:" + "//v2/"
"""In two parts: the check before a push would take it whole for the address of a real thread."""
ODD: Final = (ArithmeticError, AttributeError, LookupError, TypeError, ValueError)
"""What comes of a part that has another form than anybody thought of."""
AGAIN_S: Final = 3600
"""After so long a part that did not fit is tried again. The harness may be a newer one by then."""
LATEST: Final = 1e11
"""No time is as late as this, in seconds."""
GOES_ON: Final = ", the last ones go on"
"""How a line about settings ends that could not be read. Nothing is missing then."""
SETTINGS: Final = "the settings of "
"""How such a line begins, and no other one. A long line is cut at its end."""
_REF: Final = re.compile(r"\w[\w./+@#=-]{0,199}")
_DAY: Final = re.compile(r"\d{4}-\d\d-\d\d", re.ASCII)
_ID: Final = re.compile(r"[\w.:%@=+/-]{1,300}", re.ASCII)
_WAY: Final = re.compile(r"[\w.-]+/[\w.:/-]+(?: [\w-]+=[\w.-]+)*", re.ASCII)
_ENDS: Final = re.compile(r"[0-9a-f]{7,40}(\.\.[0-9a-f]{7,40})?")
_PULL: Final = re.compile(
    r"https://github\.com/[\w.-]{1,100}/[\w.-]{1,100}/pull/\d{1,9}", re.ASCII
)


class Part(NamedTuple):
    """One part of what a machine says."""

    machine: str
    name: str
    number: int
    shift: float
    """The difference between its clock and ours."""
    said: Row


def join(address: Address) -> str:
    return "\t".join(address)


def text(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(text(value).encode()).hexdigest()[:16]


def keep(db: Any, now: float, **said: object) -> None:
    """Remember things of this machine, by their names."""
    keep_all(db, now, said)


def keep_all(db: Any, now: float, said: Mapping[str, object]) -> None:
    db.executemany(
        "INSERT INTO kept(name, at, said) VALUES(?1, ?2, ?3) ON CONFLICT(name) DO UPDATE SET at = ?2, said = ?3",
        [(name, now, text(one)) for name, one in said.items()],
    )


def woke(db: Any, heard: Mapping[str, float], now: float) -> None:
    """Since when each machine is heard without a gap. Whoever has slept gets time to catch up (`versions`)."""
    known = dict(db.execute("SELECT id, heard FROM machines"))
    new = {id_: at for id_, at in heard.items() if at - known.get(id_, 0.0) > neighbours.SILENT_S}  # fmt: skip
    if new:
        last = migration_view.kept(db, "awake").get("awake", {})
        keep(db, now, awake={id_: at for id_, at in last.items() if id_ in known} | new)


def files_beside(state: Path) -> Path:
    folder = neighbours.store(state).parent
    files.ensure_private_dir(folder, base=state)
    return folder


def unpacked(packed: bytes) -> Any:
    """What was packed, as long as it is not far more than anybody here says."""
    one = zlib.decompressobj()
    raw = one.decompress(packed, LARGEST)
    if one.unconsumed_tail or not one.eof:
        raise ValueError("too much, or cut off")
    try:
        return json.loads(raw)
    except RecursionError:
        raise ValueError("too deep") from None


def _id(said: object) -> str:
    if not isinstance(said, str) or not _ID.fullmatch(said):
        raise ValueError("no ID")
    return said


def _id_or_none(said: object) -> str:
    return "" if said == "" else _id(said)


def _time(said: object) -> float:
    """Two of them can be added up and shown as a day. That leaves out what is no number as well."""
    if (
        isinstance(said, bool)
        or not isinstance(said, int | float)
        or not -LATEST < said < LATEST
    ):
        raise ValueError("no time")
    return said


def _number(said: object) -> int:
    if type(said) is not int or not 0 <= said < 1 << 62:
        raise ValueError("no number")
    return said


def _table[T](
    said: object, key: Callable[[str], str], one: Callable[[Any], T]
) -> dict[str, T]:
    if not isinstance(said, dict):
        raise ValueError("no table")
    return {key(name): one(value) for name, value in cast(Row, said).items()}


def _list[T](said: object, one: Callable[[Any], T]) -> list[T]:
    if not isinstance(said, list):
        raise ValueError("no list")
    return [one(value) for value in cast(list[Any], said)]


def _texts(most: int) -> Callable[[Any], str]:
    return partial(threads.one_line, most=most)


def _addresses(said: str) -> str:
    """IDs behind each other, as they stand for a thread, or for who has written to whom."""
    return "\t".join(map(_id, said.split("\t")))


def _places(said: object) -> Row:
    return _table(said, _texts(80), _time)


def _ids(said: object) -> list[str]:
    return _list(said, _id)


def _made(said: Any) -> list[Any]:
    when, changed = said
    return [_time(when), _table(changed, _texts(400), _places)]


def _person(said: Row) -> Row:
    return {
        "ranges": [
            [_id_or_none(key), _texts(400)(path), _time(at), _number(a), _number(b)]
            for key, path, at, a, b in said.get("ranges", ())
        ],
        "keys": _table(said["keys"], _id, _made),
        "loose": _table(said["loose"], _texts(400), _places),
    }


def _thread(said: Row) -> Row:
    short, long = _texts(80), _texts(400)
    return {
        **{key: _texts(160)(said[key]) for key in ("title", "ticket", "state")},
        **{"project": short(said["project"]), "branch": long(said["branch"])},
        **{"folder": long(said["folder"]), "last": _time(said["last"])},
        "began": _time(said.get("began", 0)),
        **({"no_start": True} if said.get("no_start") is True else {}),
        **({"asked": _time(said["asked"])} if said.get("asked") else {}),
        **{key: bool(said[key]) for key in ("finished", "own")},
        "parent": _id_or_none(said["parent"]),
        "repos": _ids(said["repos"]),
    }


def _rested(said: Any) -> list[Any]:
    """How the last turn ended of a thread that T3 has settled by itself, whether it is a child that is done, and since when."""
    state, finished, last = said
    return [_texts(160)(state), int(bool(finished)), _time(last)]


def _rested_info(said: Any) -> list[Any]:
    title, began = said
    return [_texts(160)(title), _time(began)]


def _still(said: Any) -> list[Any]:
    """Of a thread that rests: whether something of its own wakes it, and its last words. See `threads.ends`."""
    wakes, words = said
    return [int(bool(wakes)), _texts(240)(words)]


def _ref(said: object) -> str:
    """What a branch is called: nothing that could be an option or a sentence."""
    fits = isinstance(said, str) and _REF.fullmatch(said) and ".." not in said
    return str(said) if fits else ""


def _offer(said: Any) -> Row:
    """What a machine has for new work. In another form it says nothing: the threads there count all the same. An older harness
    doesn't say `cores` and what follows. Then nobody is put there without having named it."""
    from harness_core import machine_share

    def project(one: Row) -> Row:
        return {
            **{"id": _id(one["id"]), "repos": _ids(one["repos"])},
            **{"base": _ref(one["base"]), "server": bool(one["server"])},
            **{
                "confirmed": _time(one.get("confirmed", 0)),
                "current": one.get("current") is True,
            },
        }

    def limit(one: Any) -> list[float]:
        used, until = one
        return [_time(used), _time(until)]

    def measured(one: Any) -> list[list[float]]:
        return _list(one, limit)

    with suppress(*ODD):
        return {
            **{key: _time(said[key]) for key in ("busy", "memory", "disk")},
            "projects": _list(said["projects"], project),
            **{key: _ids(said[key]) for key in ("providers", "links")},
            "cores": _number(said.get("cores", 0)),
            **{k: _time(said[k]) for k in ("t3_main", "t3_at") if k in said},
            **({"t3_wal": _number(said["t3_wal"])} if "t3_wal" in said else {}),
            **{key: bool(said.get(key)) for key in ("takes", "last")},
            "used": _table(
                said.get("used", {}), _id, partial(_table, key=_id, one=limit)
            ),
            "read": _table(said.get("read", {}), _id, _time),
            "capacity": _table(
                said.get("capacity", {}), _id, partial(_table, key=_id, one=measured)
            ),
            "reader_slots": _number(said.get("reader_slots", 0)),
            "fresh": _fresh_targets(said.get("fresh", {})),
            **machine_share.clean(said),
        }
    return {}


def _fresh_targets(said: Row) -> Row:
    """A fresh start may use only options in a well-formed advertised selection."""
    if not said:
        return {}
    from harness_core import readings

    def target(row: Row) -> Row:
        if not row or row.keys() - {"providerInstanceId", "model", "options"}:
            raise ValueError("invalid placement target")
        return readings.target_from(row)

    def named(row: Row) -> Row:
        return {
            "providerInstanceId": _id(row["providerInstanceId"]),
            "model": _id(row["model"]),
            "effort": _id_or_none(row["effort"]),
            "tiers": _ids(row["tiers"]),
        }

    return {
        "review": _list(said.get("review", []), target),
        "writer": _list(said.get("writer", []), target),
        "named": _list(said.get("named", []), named),
    }


def _url(said: object) -> str:
    if not isinstance(said, str) or not _PULL.fullmatch(said):
        raise ValueError("no pull request")
    return said


def _pull(said: Row) -> Row:
    from harness_core.pulls import WHY

    if not (why := [str(one) for one in said["why"] if one in WHY]):
        raise ValueError("no reason")
    return {
        **{"url": _url(said["url"]), "repo": _texts(200)(said["repo"])},
        **{"title": _texts(120)(said["title"]), "branch": _texts(400)(said["branch"])},
        **{"id": _id_or_none(said["id"]), "why": why, "date": bool(said["date"])},
        **{key: _time(said[key]) for key in ("since", "asked")},
        "old": _number(said["old"]),
    }


def _those[T](said: object, one: Callable[[Any], T]) -> list[T]:
    """Those that have the right form. A newer harness may say something more in one of them, and all others count."""
    found: list[T] = []
    for value in _list(said, lambda value: value):
        with suppress(*ODD):
            found.append(one(value))
    return found


def _pulls(said: Any) -> Row:
    """The forgotten pull requests that a machine knows. In another form it says nothing of them, and all else counts."""
    with suppress(*ODD):
        return {
            "of": _those(said["of"], _pull),
            "holds": _table(said["holds"], _id_or_none, _number),
            "covered": _table(said["covered"], _id, _time),
            "lacks": _table(said["lacks"], _id, _texts(80)),
            "more": _number(said["more"]),
        }
    return {}


def _left(said: Any) -> Row:
    """Which pull requests somebody has said to leave alone: until when, and when that was said."""

    def one(row: Any) -> tuple[str, list[float]]:
        url, (until, at) = row
        return _url(url), [_time(until), _time(at)]

    with suppress(*ODD):
        return dict(_those([*said.items()], one))
    return {}


def _waits(said: Any) -> Row:
    """How many messages wait for a thread in T3's queue, since when, and whether they are held. And which threads are
    shown them at every step. An older harness doesn't say `left`."""

    def one(row: Any) -> tuple[str, list[Any]]:
        id_, (n, at, held) = row
        return _id(id_), [_number(n), _time(at), int(bool(held))]

    with suppress(*ODD):
        return {
            "of": dict(_those([*said["of"].items()], one)),
            "reads": _those(said["reads"], _id),
            "held": _those(said.get("held", []), _id),
            "left": _those(said.get("left", []), _id),
        }
    return {}


def _way(said: Any) -> str:
    """A provider with its model and options. It comes to stand in a call that an agent sends."""
    if len(said) > 200 or not _WAY.fullmatch(said):
        raise ValueError("no provider")
    return said


def _desk(said: Any) -> Row:
    """What agents have said to their leads, and what the leads have done with it. See `desk`."""

    from harness_core.desk import LETTERS

    def literal(value: object) -> str:
        return value if isinstance(value, str) and len(value) <= LETTERS and value.isprintable() else ""  # fmt: skip

    def route(row: Row) -> Row:
        from harness_core.desk import FOLLOW, ONCE

        return {"route": row["route"]} if row.get("route") in (FOLLOW, ONCE) else {}

    def line(row: Row) -> Row:
        claims = {
            "asked": literal(row.get("asked")),
            "seen": literal(row.get("seen")),
            "different": _texts(160)(row.get("different")),
            "ticket": _texts(30)(row.get("ticket")),
        }
        return {
            **{"thread": _id(row["thread"]), "lead": _addresses(row["lead"])},
            **route(row),
            **{key: _texts(160)(row[key]) for key in ("unit", "unchecked")},
            **{name: value for name, value in claims.items() if value},
            **{key: _texts(400)(row[key]) for key in ("text", "file")},
            **{"branch": _ref(row["branch"]), "tip": _id_or_none(row["tip"])},
            **{"ready": int(bool(row["ready"])), "at": _time(row["at"])},
            **(
                {"said": _time(row["said"])}
                if 0 < (row.get("said") or 0) < row["at"]
                else {}
            ),
        }

    def ask(row: Row) -> Row:
        return {
            **{"id": _id(row["id"]), "thread": _id(row["thread"])},
            **{"lead": _addresses(row["lead"]), "kind": _texts(20)(row["kind"])},
            **route(row),
            "unit": _texts(160)(row["unit"]),
            **{key: _texts(400)(row[key]) for key in ("text", "meanwhile")},
            **{"at": _time(row["at"]), "over": _time(row["over"])},
        }

    def stop(row: Row) -> Row:
        return {
            **{"id": _id(row["id"]), "thread": _id(row["thread"])},
            "kind": _texts(20)(row["kind"]),
            **{"unit": _texts(160)(row["unit"]), "text": _texts(400)(row["text"])},
            **{"at": _time(row["at"]), "resets": _time(row["resets"])},
            **{"until": _time(row.get("until", 0)), "goes": bool(row.get("goes"))},
            "word": None if row.get("word") is None else bool(row["word"]),
            "ways": _those(row.get("ways", []), _way),
            "to": _addresses(row["to"]) if row.get("to") else "",
        }

    def mark(both: Any) -> tuple[str, list[Any]]:
        what, (seen, over, text_, first) = both
        return _id(what), [_time(seen), _time(over), _texts(400)(text_), _time(first)]

    def heir(both: Any) -> list[Any]:
        old, new, at = both
        return [_addresses(old), _addresses(new), _time(at)]

    def origin(row: Any) -> list[Any]:
        thread, project, repos = row
        return [_id(thread), _texts(80)(project), _ids(repos)]

    def past(row: Any) -> list[Any]:
        at, thread, lead = row
        return [_time(at), _id(thread), _addresses(lead)]

    def led(both: Any) -> tuple[str, list[Any]]:
        what, (lead, at) = both
        return _id(what), [_addresses(lead) if lead != "" else "", _time(at)]

    def left(both: Any) -> tuple[str, float]:
        return _id(both[0]), _time(both[1])

    with suppress(*ODD):
        return {
            "lines": _those(said["lines"], line),
            "asks": _those(said["asks"], ask),
            "marks": dict(_those([*said["marks"].items()], mark)),
            "stops": _those(said.get("stops", []), stop),
            "heirs": _those(said.get("heirs", []), heir),
            "past": _those(said.get("past", []), past),
            "spoke": _those(said.get("spoke", []), past),
            "origins": _those(said.get("origins", []), origin),
            "led": dict(_those([*said.get("led", {}).items()], led)),
            "left": dict(_those([*said.get("left", {}).items()], left)),
        }
    return {}


def _readings(said: Any) -> Row:
    """Which commits readers have, whom the leads have named, and what is stopped. See `readings`. A machine with an older harness doesn't
    say when a reader ended, whom it was given to and when the commit was handed in, and nothing of hand-ins without a reader."""

    def one(row: Row) -> Row:
        from harness_core.readings import FOUND, STATES, target_from

        if row["state"] not in STATES:
            raise ValueError("no such state")
        return {
            **{key: _id(row[key]) for key in ("id", "thread", "tip")},
            **{"base": _id_or_none(row["base"]), "repo": _id_or_none(row["repo"])},
            **{"lead": _addresses(row["lead"]), "state": str(row["state"])},
            "reader": _addresses(row["reader"]) if row["reader"] else "",
            **{key: _texts(160)(row[key]) for key in ("unit", "model")},
            "why": _texts(400)(row["why"]),
            **{key: _number(row[key]) for key in ("round", "attempt")},
            "found": _list(row["found"], _texts(220))[:FOUND],
            **{key: _time(row[key]) for key in ("at", "began", "until")},
            **{
                "ended": _time(row.get("ended", 0)),
                "handed": _time(row.get("handed", 0)),
                "ticket": _texts(30)(row.get("ticket")),
                "target": target_from(row.get("target", {})),
            },
        }

    def plan(row: Row) -> Row:
        from harness_core.readings import target_from

        its = {key: _texts(160)(row[key]) for key in ("unit", "joined")}
        target = target_from(row["target"])
        return {**its, "lead": _id(row["lead"]), "target": target, "at": _time(row["at"])}  # fmt: skip

    def stop(row: Row) -> Row:
        its = {"who": _id_or_none(row["who"]), "unit": _texts(160)(row["unit"])}
        return {**its, "stops": int(bool(row["stops"])), "at": _time(row["at"])}

    def wait(row: Row) -> Row:
        whose = {"thread": _id(row["thread"])} if row.get("thread") else {}
        return {**whose, "tip": _id(row["tip"]), "why": _texts(400)(row["why"])}

    def repository(row: Row) -> Row:
        return {
            **{key: _id(row[key]) for key in ("thread", "tip", "repo")},
            "unit": _texts(160)(row["unit"]),
            "lead": _addresses(row["lead"]),
            "said": _time(row["said"]),
        }

    with suppress(*ODD):
        return {
            "readings": _those(said["readings"], one),
            "plans": _those(said["plans"], plan),
            "stops": _those(said["stops"], stop),
            "waits": _those(said.get("waits", []), wait),
            "repositories": _those(said.get("repositories", []), repository),
        }
    return {}


def plain_jobs(said: Any) -> list[Row]:
    """What runs on a machine because somebody has handed it out, and how it ended. See `handed`."""

    def job(row: Row) -> Row:
        from harness_core.handed import HOW, ID, KINDS

        if row["kind"] not in KINDS or row["how"] not in ("", *HOW):
            raise ValueError("no such kind")
        if not ID.fullmatch(row["id"]):
            raise ValueError("no ID")
        code = row["code"]
        if code is not None and (type(code) is not int or not -255 <= code <= 255):
            raise ValueError("no exit code")
        return {
            **{"id": str(row["id"]), "giver": _addresses(row["giver"])},
            **{"kind": str(row["kind"]), "how": str(row["how"]), "code": code},
            **{"name": _texts(160)(row["name"]), "said": _texts(400)(row["said"])},
            **{"result": _texts(400)(row["result"]), "why": _texts(200)(row["why"])},
            **{"waited": _time(row["waited"]), "waits": _time(row["waits"])},
            **{"begun": _time(row["begun"]), "ended": _time(row["ended"])},
        }

    with suppress(*ODD):
        return _those(said, job)
    return []


def _commits(said: object) -> str:
    if not isinstance(said, str) or not _ENDS.fullmatch(said):
        raise ValueError("no commit")
    return said


def said_of(row: Any) -> list[Any]:
    """One word of a reader, as it lies in `who_read`."""
    place, line, nth, unit, yes, ids, at, who, model = row
    about = _texts(400)(place), _number(line), _number(nth), _texts(60)(unit)
    whose = _addresses(who) if who.strip() else ""
    return [*about, int(bool(yes)), text(_list(json.loads(ids), _commits)), _time(at), whose, _texts(120)(model)]  # fmt: skip


def _pair(both: Any) -> list[str]:
    what, who = _list(both, _id)
    return [what, who]


def _words(said: Any) -> Row:
    """How much of what the owner has said is open in a thread. Numbers and what the project is called. See `words`."""

    def one(both: Any) -> tuple[str, list[Any]]:
        id_, (*many, since_, project) = both
        open_, waits, bare = map(_number, many)
        return _id(id_), [open_, waits, bare, _time(since_), _texts(80)(project)]

    with suppress(*ODD):
        return dict(_those([*said.items()], one))
    return {}


def _board(said: Any) -> Row:
    """The descriptions and examples for people. See `board`. An older harness says nothing of it. What
    nobody here understands is no reason to believe that there is nothing."""
    from harness_core import board

    form = board.Forms(_id, _time, _texts(160), _those)
    with suppress(*ODD):
        return board.plain(said, form)
    return (
        {"unread": "it says its part in a form that isn't known here"} if said else {}
    )


def _linked(said: Any) -> Row:
    """Which threads belong to a pull request, by its address, and since when it is over."""

    def one(way: Any) -> list[str]:
        who, kind = way
        return [_addresses(who), "thread" if kind == "thread" else "parent"]

    def ways(both: Any) -> tuple[str, list[list[str]]]:
        return _url(both[0]), _those(both[1], one)

    def over(both: Any) -> tuple[str, float]:
        return _url(both[0]), _time(both[1])

    with suppress(*ODD):
        return {
            "to": dict(_those([*said["to"].items()], ways)),
            "over": dict(_those([*said["over"].items()], over)),
        }
    return {}


def which_versions(said: Any) -> Row:
    """Which version each account of a machine has, and which are out (`versions`). In another form it says nothing. One that
    says nothing at all is from before this. That is another thing than one that has nothing to say."""

    def one(row: Row) -> Row:
        times = {key: _time(row[key]) for key in ("since", "seen", "back")}
        return {"has": _id(row["has"]), "why": _texts(120)(row["why"]), "id": _id_or_none(row.get("id", "")), **times}  # fmt: skip

    def out(row: Any) -> list[Any]:
        version, at, gone = row
        return [_id(version), _time(at), bool(gone)]

    with suppress(*ODD):
        return {"of": _table(said["of"], _texts(60), one), "out": _list(said["out"], out)}  # fmt: skip
    return {}


def _whose(said: Any) -> list[str]:
    """Of which repository each line of `unread` is. What does not say it can be of any."""
    with suppress(*ODD):
        return _list(said, _id_or_none)
    return []


def _numbers(said: Row) -> Row:
    """What a machine has counted, or nothing if it hasn't yet. An example is the ID of a thread, or of one or two commits."""

    def day(key: str) -> str:
        if not _DAY.fullmatch(key):
            raise ValueError("no day")
        return key

    def went(row: Any) -> list[Any]:
        *counts, hours = row
        return [*map(_number, counts), [*map(_number, hours)]]

    def project(row: Row) -> Row:
        rows = _table(row["days"], day, lambda one: [*map(_number, one)])
        return {"name": _texts(80)(row["name"]), "repos": _ids(row["repos"]), "days": rows}  # fmt: skip

    def repository(row: Row) -> Row:
        return {"name": _texts(80)(row["name"]), "days": _table(row["days"], day, went)}

    def examples(rows: Any) -> dict[str, Any]:
        return _table(rows, _id, lambda some: _list(some, lambda one: [*map(_id_or_none, one)]))  # fmt: skip

    def began(rows: Any) -> dict[str, Any]:
        return _table(rows, day, lambda some: _list(some, lambda one: [*map(_number, one)]))  # fmt: skip

    def acted(row: Any) -> list[Any]:
        at, what = row
        return [_time(at), _texts(200)(what)]

    if not said.get("until"):
        return {}
    return {
        **{key: day(said[key]) for key in ("until", "since")},
        "rule": _number(said.get("rule", 1)),
        "noted": day(said.get("noted", said["until"])),
        "projects": _table(said["projects"], _id, project),
        "repos": _table(said["repos"], _id, repository),
        "examples": _table(
            said["examples"], _id, lambda one: _table(one, day, examples)
        ),  # fmt: skip
        "spent": _table(said["spent"], day, _number),
        "acted": _table(said["acted"], _id, acted),
        "began": _table(said.get("began", {}), _id, began),
    }


def _tried(said: Row) -> Row:
    """How often a machine has said each of our texts, what came of the one that is being tried, and what was decided last."""
    name = _texts(40)

    def day(key: str) -> str:
        if not _DAY.fullmatch(key):
            raise ValueError("no day")
        return key

    def numbers(many: int) -> Callable[[Any], list[int]]:
        def one(row: Any) -> list[int]:
            if len(row) != many:
                raise ValueError("no sums")
            return [*map(_number, row)]

        return one

    def trial(row: Row) -> Row:
        return {"name": name(row["name"]), "since": _time(row["since"])} if row else {}

    def found(row: Any) -> list[Any]:
        says, why, at, with_, without, words = row
        return [name(says), _texts(80)(why), _time(at), numbers(2)(with_), numbers(2)(without), _number(words)]  # fmt: skip

    def decided(row: Row) -> Row:
        if not row:
            return {}
        return {"at": _time(row["at"]), "trial": trial(row["trial"]), "found": _table(row["found"], name, found)}  # fmt: skip

    if not said:
        return {}
    return {
        "days": _table(said["days"], day, lambda one: _table(one, name, numbers(2))),
        "trial": trial(said["trial"]),
        "sums": _list(said["sums"], lambda side: _list(side, numbers(6))),
        "counted": _time(said["counted"]),
        "decided": decided(said["decided"]),
    }


def plain(name: str, said: Row) -> Row:
    """The one door for all that is kept in the list, from here or from another machine: every ID is one, every time a
    number, and every text one line without quotes. Whatever does not have the right form is refused as a whole. So
    nobody who reads the list has to doubt it. What an older harness doesn't say yet may be missing."""
    try:
        if name.startswith(REPOSITORY):
            if not said.get("id"):
                return {}
            return {
                **{"id": _id(said["id"]), "name": _texts(80)(said["name"])},
                "people": _table(said["people"], _addresses, _person),
                "published": _ids(said["published"]),
            }
        if name in (READ, READ_BEFORE):
            return {
                "of": _texts(200)(said.get("of", "")),
                "why": _texts(200)(said.get("why", "")),
                "words": _list(said.get("words", []), said_of),
            }
        if name == NUMBERS:
            return _numbers(said)
        if name == TEXTS:
            return _tried(said)
        if name == HANDED:
            return {
                "jobs": plain_jobs(said.get("jobs", [])),
                "read": _those(said.get("read", []), _pair),
            }
        if name == THREADS:
            return {
                "threads": _table(said["threads"], _id, _thread),
                "moved": _table(said["moved"], _id, _addresses),
                "rested": _table(said.get("rested", {}), _id, _rested),
                "rested_info": _table(said.get("rested_info", {}), _id, _rested_info),
                "moving": _ids(said.get("moving", [])),
                "heard": _table(said["heard"], _addresses, _time),
                "still": _table(said.get("still", {}), _id, _still),
                "told": _table(said.get("told", {}), _addresses, _time),
                "lines": _table(said["lines"], _id, _ids),
                "unread": _list(said["unread"], _texts(120)),
                "trouble": _texts(120)(said["trouble"]),
                "since": _table(said.get("since", {}), _id, _time),
                "whose": _whose(said.get("whose", [])),
                "offer": _offer(said.get("offer", {})),
                "pulls": _pulls(said.get("pulls", {})),
                "linked": _linked(said.get("linked", {})),
                "left": _left(said.get("left", {})),
                "waits": _waits(said.get("waits", {})),
                "desk": _desk(said.get("desk", {})),
                "readings": _readings(said.get("readings", {})),
                "older": _older(said["older"]) if said.get("older") else {},
                "words": _words(said.get("words", {})),
                "full": _texts(200)(said.get("full", "")),
                "board": _board(said.get("board", {})),
                "called": _table(said.get("called", {}), _texts(40), _time),
                "versions": which_versions(said.get("versions", {})),
                "tickets": _tickets(said.get("tickets", {})),
            }
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError(f"another form ({type(exc).__name__})") from None
    raise ValueError(_NO_PART)


def given_to(said: Any) -> list[Any]:
    """Who has a matter of the owner that came here with a thread. A harness from before doesn't say it."""
    if not said:
        return []
    machine, thread, called, at, began = said
    return [_id(machine), _id(thread), _texts(60)(called), _time(at), _time(began)]


def _tickets(said: Any) -> Row:
    """In another form it says nothing: the threads there count all the same."""
    from harness_core import ticket_of

    with suppress(*ODD):
        return ticket_of.plain(said, _texts, _id, _time) if said else {}
    return {}


def _older(said: Row) -> Row:
    from harness_core import older

    with suppress(*ODD):
        return older.plain(said, _id, _texts, _time)
    return {}


def greeting(said: Row) -> Row:
    """The same door for what a machine says when it comes: who it is, and which parts it has. `gaps` says which of them have
    one. An older version doesn't say it."""

    def machine(one: Row) -> Row:
        heard = max(0.0, _time(one["heard"]))
        parts_ = _table(one["parts"], _id, _number)
        return {"name": _texts(60)(one["name"]), "heard": heard, "parts": parts_}

    try:
        return {
            "id": _id_or_none(said["id"]),
            "name": _texts(60)(said["name"]),
            "machines": _table(said["machines"], _id, machine),
            "gaps": _table(
                said.get("gaps", {}), _id, partial(_table, key=_id, one=_number)
            ),
        }
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"another form ({type(exc).__name__})") from None


def take_in(db: Any, rows: object, sender: str, here: str, now: float) -> bool:
    """Keep the parts that somebody has brought and that are newer, or the same with fewer gaps. One that does not get
    through the door is left out, and said of its machine, unless only a newer harness knows it (`_NO_PART`). True if there was
    anything. Nobody else writes in between: whoever writes here has the only lock."""
    refused: dict[str, dict[str, str]] = migration_view.kept(db, "refused").get(
        "refused", {}
    )
    before = text(refused)
    new: list[tuple[str, str, int, float, bytes]] = []
    for row in cast(list[Any], rows) if isinstance(rows, list) else []:
        machine, name = sender, "something"
        try:
            machine, name, number, age, raw = row
            machine, name = _id(machine), _id(name)
            if machine == here:
                continue
            said = unpacked(bytes.fromhex(raw))
            made = _time(said["made"])
            at = now - max(0.0, _time(age))
            door = min(_number(said.get("door", 0)), DOOR)
            kept = packed(plain(name, said), made, door)
            new.append((machine, name, _number(number), at, kept))
            refused.get(machine, {}).pop(name, None)
        except (ValueError, TypeError, KeyError, OverflowError, zlib.error) as exc:
            whose = machine if isinstance(machine, str) else sender
            why = threads.one_line(exc, 80)
            if why == _NO_PART:
                refused.get(whose, {}).pop(name, None)
                continue
            bad = refused.setdefault(whose, {})
            if len(bad) < MOST:
                bad[threads.one_line(name, 80)] = why
    has = {(machine, name): (number, door) for machine, name, number, door in doors(db)}
    better = [
        row for row in new if (row[2], door_of(row[4])) > has.get(row[:2], (-1, 0))
    ]
    db.executemany(
        """INSERT INTO parts(machine, name, number, at, said) VALUES(?1, ?2, ?3, ?4, ?5) ON CONFLICT(machine, name)
           DO UPDATE SET number = ?3, at = ?4, said = ?5 WHERE number <= ?3""",
        sorted(better, key=lambda row: (row[2], door_of(row[4]))),
    )
    if text(refused) != before:
        keep(db, now, refused={machine: of for machine, of in refused.items() if of})
    if received := [machine for machine, name, *_ in better if name == THREADS]:
        keep_roles(db, now, received)
    return bool(better) or text(refused) != before


def own(db: Any, machine: str) -> dict[str, tuple[int, Row]]:
    """What this machine has said of itself, with the number of each part."""
    asked = "SELECT name, number, said FROM parts WHERE machine = ?"
    rows = db.execute(asked, (machine,)).fetchall()
    return {name: (number, _known(name, packed)[0]) for name, number, packed in rows}


def packed(said: Row, made: float, door: int = DOOR) -> bytes:
    return zlib.compress(text({**said, "made": made, "door": door}).encode())


@lru_cache(512)
def door_of(said: bytes) -> int:
    """The oldest door that a part went through on its way. Whatever that one does not know is missing in it."""
    try:
        return _number(unpacked(said).get("door", 0))
    except (*ODD, zlib.error):
        return 0


def renews(db: Any, machine: str) -> None:
    """What this machine says of itself has come by no way at all. So it has the door of now, whichever version has written it
    down here, and keeps its number. What only the new version knows comes with its next look, and then the number is new."""
    ask = "SELECT name, said FROM parts WHERE machine = ?"
    old = [row for row in db.execute(ask, (machine,)).fetchall() if door_of(row[1]) < DOOR]  # fmt: skip
    rows = [(packed(said, said["made"]), machine, name) for name, raw in old for said, why in [_known(name, raw)] if not why]  # fmt: skip
    db.executemany("UPDATE parts SET said = ? WHERE machine = ? AND name = ?", rows)


def doors(db: Any) -> list[tuple[str, str, int, int]]:
    """Every part that is kept, with its number and its door."""
    rows = db.execute("SELECT machine, name, number, said FROM parts").fetchall()
    return [
        (machine, name, number, door_of(said)) for machine, name, number, said in rows
    ]


def say(
    db: Any, machine: str, said: Mapping[str, Row], now: float, first: int = 0
) -> set[str]:
    """Keep parts of what this machine says, each with a new number if it is not what it said last. Those are returned.

    The `first` number of a part comes from the clock, so that it counts more than what was said before a list was lost.
    Whoever knows less than was known then gives 1. So a new list begins above all that an older one here has given, unless the
    clock was set back. For that see `_goes_on` in `neighbours_meet`."""
    before = own(db, machine)
    rows: list[tuple[str, str, int, float, bytes]] = []
    for name, one in said.items():
        number, last = before.get(name, (0, {}))
        one = plain(name, one)
        if number and {**last, "made": 0} == {**json.loads(text(one)), "made": 0}:
            continue
        number = number + 1 if number else first or int(now * 1000)
        rows.append((machine, name, number, now, packed(one, now)))
    db.executemany(
        """INSERT INTO parts(machine, name, number, at, said) VALUES(?1, ?2, ?3, ?4, ?5) ON CONFLICT(machine, name)
           DO UPDATE SET number = ?3, at = ?4, said = ?5""",
        rows,
    )
    if THREADS in said:
        keep_roles(db, now)
    return {name for _, name, *_ in rows}


def keep_roles(db: Any, now: float, received: Sequence[str] = ()) -> None:
    from harness_core import desk

    missing = """SELECT p.machine, p.number, p.at, p.said FROM parts p
        LEFT JOIN kept k ON k.name = 'leaders:' || p.machine
        WHERE p.name = 'threads' AND ((k.said ->> 'number') IS NOT p.number
            OR (k.said ->> 'at') IS NOT p.at
            OR p.machine IN (SELECT value FROM json_each(?)))"""
    changes: Row = {}
    for machine, number, at, raw in db.execute(
        missing, (json.dumps(received),)
    ).fetchall():
        one, why = _known(THREADS, raw)
        if why:
            continue
        roles = {
            key: one[key]
            for key in ("made", "threads", "moved", "moving", "trouble", "unread")
        }
        roles["number"], roles["at"] = number, at
        roles["heard"] = {}
        roles["waits"] = {"held": one["waits"].get("held", ())}
        own = one["desk"]
        targets = {
            *one["moved"].values(),
            *(
                to
                for old, to, _ in own.get("heirs", ())
                if not old.startswith(desk.LED)
            ),
        }
        changes["leaders:" + machine] = {
            "number": number,
            "at": at,
            "to": sorted(targets),
        }
        candidates = {
            name
            for name, row in one["threads"].items()
            if row["title"].casefold().startswith("captain")
        }
        roles["candidates"] = sorted(candidates)
        candidates.update(one["moved"])
        lines = [line for line in own.get("lines", ()) if line["thread"] in candidates]
        keys = {desk.key(line["thread"], line["unit"]) for line in lines}
        roles["desk"] = {
            "led": {
                name: by
                for name, by in own.get("led", {}).items()
                if name in candidates
            },
            "heirs": own.get("heirs", ()),
            "left": own.get("left", {}),
            "lines": lines,
            "marks": {k: v for k, v in own.get("marks", {}).items() if k in keys},
        }
        changes["roles:" + machine] = roles
    if changes:
        keep_all(db, now, changes)


@lru_cache(4096)
def _known(name: str, said: bytes) -> tuple[Row, str]:
    """A part as it is kept, or why nobody can use it. It goes through the door again: an older harness may have let in
    what this one does not. The same part is read again and again by a process that stays, and hardly ever is one new.
    Nobody changes it."""
    try:
        raw = unpacked(said)
        return {**plain(name, raw), "made": _time(raw["made"])}, ""
    except (*ODD, zlib.error) as exc:
        return {"made": 0.0}, threads.one_line(exc, 80) or type(exc).__name__


def _read(db: Any, *names: str) -> tuple[list[Part], dict[str, dict[str, str]]]:
    """What every machine says, and by machine the parts that nobody can use, with the reason. Without names all but what
    readers have said, because that is much and hardly anybody asks for it."""
    good: list[Part] = []
    bad: dict[str, dict[str, str]] = {}
    for machine, name, number, at, raw in db.execute(
        f"SELECT machine, name, number, at, said FROM parts WHERE name {'' if names else 'NOT'} IN (SELECT value FROM json_each(?))",
        (json.dumps(names or (READ, READ_BEFORE, NUMBERS, TEXTS)),),
    ).fetchall():
        said, why = _known(name, raw)
        if why == _NO_PART:
            continue
        if why:
            bad.setdefault(machine, {})[name] = why
        else:
            good.append(Part(machine, name, number, at - said["made"], said))
    return good, bad


def parts(db: Any, *names: str) -> list[Part]:
    return _read(db, *names)[0]


@dataclass
class World:
    """What all machines say, by our clock."""

    machines: dict[str, tuple[str, float, float]]
    """The name of each machine, since when it is known here, and when it was last heard."""
    people: dict[Address, Row] = field(default_factory=dict[Address, Row])
    moved: dict[Address, Address] = field(default_factory=dict[Address, Address])
    heard: dict[tuple[Address, Address], float] = field(
        default_factory=dict[tuple[Address, Address], float]
    )
    names: dict[str, str] = field(default_factory=dict[str, str])
    changes: dict[tuple[str, str], dict[Address, dict[str, float]]] = field(
        default_factory=dict[tuple[str, str], dict[Address, dict[str, float]]]
    )
    """By repository and file: who changes which place, and when last."""
    ranges: dict[tuple[str, str], list[tuple[Address, float, int, int]]] = field(
        default_factory=dict[tuple[str, str], list[tuple[Address, float, int, int]]]
    )
    offers: dict[str, Row] = field(default_factory=dict[str, Row])
    """By machine: what it has for new work."""
    pulls: dict[str, Row] = field(default_factory=dict[str, Row])
    """Our forgotten pull requests by their address, as they were seen last."""
    linked: dict[str, list[list[str]]] = field(
        default_factory=dict[str, list[list[str]]]
    )
    """By address: who has linked each."""
    over: dict[str, float] = field(default_factory=dict[str, float])
    """By address: since when it is over."""
    left: dict[str, tuple[float, float]] = field(
        default_factory=dict[str, tuple[float, float]]
    )
    holds: dict[str, int] = field(default_factory=dict[str, int])
    """By repository: how many are on hold."""
    covered: dict[str, float] = field(default_factory=dict[str, float])
    """By repository: when it was asked for last."""
    lacks: dict[str, str] = field(default_factory=dict[str, str])
    """By repository: why it can't be asked for."""
    more: int = 0
    waits: dict[Address, tuple[int, float, bool, bool]] = field(
        default_factory=dict[Address, tuple[int, float, bool, bool]]
    )
    """How many wait in T3's queue, since when, if held, and if one leads back to a provider it has left."""
    full: dict[str, str] = field(default_factory=dict[str, str])
    """By machine: why its disk is too full now, or nothing."""
    unread: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    """What a machine could not read, and why it knows no threads."""
    whose: dict[tuple[str, str], set[str]] = field(
        default_factory=dict[tuple[str, str], set[str]]
    )
    """By machine and line of `unread`: the repositories, an empty one if unknown. Two can have one name."""
    odd: list[list[Any]] = field(default_factory=list[list[Any]])
    """The parts that did not fit, if any were found just now: machine, name, number and the reason."""

    def add(
        self, id_: str, path: str, who: Address, places: Mapping[str, float]
    ) -> None:
        for place, when in places.items():
            at = self.changes.setdefault((id_, path), {}).setdefault(who, {})
            at[place] = max(at.get(place, 0.0), when)

    def add_pulls(self, name: str, shift: float, all_: Row) -> None:
        """Whatever was said last of an address counts, on whichever machine. A machine can see a pull request of which it has
        no checkout, and another one that has it knows the repository."""
        said, linked = all_.get("pulls", {}), all_.get("linked", {})
        for url, (until, at) in all_.get("left", {}).items():
            new = at + shift, until
            self.left[url] = max(new, self.left.get(url, new))
        for row in said.get("of", ()):
            row = {**row, "since": row["since"] + shift, "asked": row["asked"] + shift}
            last = self.pulls.get(row["url"], row)
            id_ = row["id"] or last["id"]
            newest = max(last, row, key=lambda one: one["asked"])
            self.pulls[row["url"]] = {**newest, "id": id_}
        for id_, n in said.get("holds", {}).items():
            self.holds[id_] = max(n, self.holds.get(id_, 0))
        for id_, when in said.get("covered", {}).items():
            self.covered[id_] = max(when + shift, self.covered.get(id_, 0.0))
        for id_, why in said.get("lacks", {}).items():
            self.lacks.setdefault(id_, f"{why} on {name}")
        self.more = max(self.more, said.get("more", 0))
        for url, ways in linked.get("to", {}).items():
            self.linked.setdefault(url, []).extend(ways)
        for url, when in linked.get("over", {}).items():
            self.over[url] = max(when + shift, self.over.get(url, 0.0))


def active(db: Any) -> World:
    """Who changes each function, without computing all the pairs of overlapping edits."""
    return _world({}, parts(db))


def _by_our_clock(offer: Row, shift: float) -> Row:
    """T3 checked on the peer's clock. Reset times come from the provider. Cached rows stay untouched."""
    from harness_core import machine_share

    offer = machine_share.shifted(offer, shift)
    if shift and offer.get("t3_at"):
        offer = offer | {"t3_at": offer["t3_at"] + shift}
    if shift and (read := offer.get("read")):
        return {
            **offer,
            "read": {k: at + shift if at else 0.0 for k, at in read.items()},
        }
    return offer


def _by_now(row: Row, shift: float, now: float) -> Row:
    """A thread by our clock, and whether it hangs. An older harness doesn't say since when its turn waits."""
    last, since = row["last"] + shift, row.get("asked") or row.get("began", 0)
    state = threads.stands(row["state"], since + shift if since else last, now)
    return {**row, "last": last, "state": state}


def placement(db: Any) -> World:
    """Only offers and active threads. Starting work needs no repository history or overlap search."""
    rows = db.execute("SELECT id, name, first, heard FROM machines")
    known = World({m: (name, first, heard) for m, name, first, heard in rows})
    reports, bad = _read(db, THREADS)
    known.unread = {machine: [errors[THREADS]] for machine, errors in bad.items()}
    now = time.time()
    for part in reports:
        if part.machine in known.machines:
            known.offers[part.machine] = _by_our_clock(part.said["offer"], part.shift)
            known.people.update(
                ((part.machine, who), _by_now(row, part.shift, now))
                for who, row in part.said["threads"].items()
            )
    return known


def world(db: Any, here: str) -> tuple[World, Found]:
    """What all machines say together, and what the threads of this one share with whom.

    A part that nobody can use is left out and named, and all others count. So whatever comes from another machine, and
    whatever nobody has thought of in it, the rest goes on. Which part it is only trying can say: each on top of those that fit.
    That is much, but once for each of them."""
    asked = "SELECT id, name, first, heard FROM machines"
    machines = {id_: (name, a, b) for id_, name, a, b in db.execute(asked).fetchall()}
    rows, bad = _read(db)
    kept = migration_view.kept(db, "refused", "odd")
    for machine, of in kept.get("refused", {}).items():
        bad.setdefault(machine, {}).update(of)

    def used(some: Sequence[Part]) -> tuple[World, Found]:
        all_ = _world(machines, some)
        for who in all_.people:
            _about(all_, who)
        return all_, overlaps(all_, here)

    odd: Row = kept.get("odd", {"at": 0.0, "of": []})
    if not 0 <= time.time() - odd["at"] < AGAIN_S:
        odd["of"] = []
    known = {tuple(one[:3]): str(one[3]) for one in cast(list[list[Any]], odd["of"])}
    for row in [row for row in rows if row[:3] in known]:
        bad.setdefault(row.machine, {})[row.name] = known[row[:3]]
        rows.remove(row)
    try:
        all_, found = used(rows)
    except ODD:
        fits: list[Part] = []
        for row in sorted(rows, key=lambda r: (r.machine != here, r.name != THREADS)):
            try:
                used([*fits, row])
                fits.append(row)
            except ODD as exc:
                why = f"does not fit, {type(exc).__name__}"
                bad.setdefault(row.machine, {})[row.name] = why
                odd["of"] = [*odd["of"], [*row[:3], why]][-1000:]
        all_, found = used(fits)
        all_.odd = odd["of"]
    for machine, of in bad.items():
        why = (
            f"{len(of)} parts of what it says cannot be read here ({[*of.values()][0]})"
        )
        all_.unread.setdefault(machine, []).append(why)
    return all_, found


def _world(
    machines: Mapping[str, tuple[str, float, float]], rows: Iterable[Part]
) -> World:
    all_, now = World({**machines}), time.time()
    repos: list[tuple[str, float, Row]] = []
    for machine, name, _, shift, said in rows:
        if name == HANDED:
            continue
        if name != THREADS:
            repos += [(machine, shift, said)] if said.get("id") else []
            continue
        for id_, row in said["threads"].items():
            all_.people[machine, id_] = _by_now(row, shift, now)
        all_.moved |= {(machine, old): address(to) for old, to in said["moved"].items()}
        for pair, when in said["heard"].items():
            to, _, sender = pair.partition("\t")
            both = (machine, to), address(sender)
            all_.heard[both] = max(all_.heard.get(both, 0.0), when + shift)
        all_.unread[machine] = [*filter(None, [said["trouble"]]), *said["unread"]]
        for why, id_ in zip_longest(said["unread"], said["whose"], fillvalue=""):
            all_.whose.setdefault((machine, why), set()).add(id_)
        all_.offers[machine] = _by_our_clock(said["offer"], shift)
        all_.full[machine] = said.get("full", "")
        name = machines[machine][0] if machine in machines else "another machine"
        all_.add_pulls(name, shift, said)
        queued = said.get("waits", {})
        for id_, (n, at, held) in queued.get("of", {}).items():
            left = id_ in queued.get("left", ())
            all_.waits[machine, id_] = n, at + shift, bool(held), left
    done = {(said["id"], key) for _, _, said in repos for key in said["published"]}
    first: dict[tuple[str, str], tuple[float, Address]] = {}
    ranges: list[tuple[str, str, str, Address, float, int, int]] = []
    made: list[tuple[str, Address, str, float, Row]] = []
    for _, shift, said in repos:
        id_ = said["id"]
        all_.names[id_] = said["name"]
        for person, about in said["people"].items():
            who = threads.follow(all_.moved, address(person))
            if who not in all_.people:
                continue
            for key, path, when, a, b in about.get("ranges", ()):
                ranges.append((id_, key, path, who, when + shift, a, b))
            for key, (when, at) in about["keys"].items():
                if (id_, key) not in done:
                    made.append((id_, who, key, shift, at))
                    mine = when + shift, who
                    first[id_, key] = min(first.get((id_, key), mine), mine)
            for path, places in about["loose"].items():
                times = {place: when + shift for place, when in places.items()}
                all_.add(id_, path, who, times)
    for id_, key, path, who, when, a, b in ranges:
        if not key or first.get((id_, key), (0, ("", "")))[1] == who:
            all_.ranges.setdefault((id_, path), []).append((who, when, a, b))
    for id_, who, key, shift, at in made:
        if first[id_, key][1] == who:
            for path, places in at.items():
                times = {place: when + shift for place, when in places.items()}
                all_.add(id_, path, who, times)
    return all_


def _same(
    by: Mapping[Address, Mapping[str, float]], here: str
) -> Iterable[tuple[str, list[Address]]]:
    """Each place that several change, one of them here. Where one names no place, the file is the place."""
    named = {who: [place for place in places if place] for who, places in by.items()}
    if whole := [who for who, places in named.items() if not places]:
        yield "", [*by]
        by = {who: places for who, places in by.items() if who not in whole}
    at: dict[str, list[Address]] = {}
    for who in by:
        for place in named[who]:
            at.setdefault(place, []).append(who)
    for place, people in at.items():
        if len(people) > 1 and any(machine == here for machine, _ in people):
            yield place, people


def _meets(whole: Collection[Address], one: Address, other: Address) -> bool:
    return one in whole or other in whole


class Shared(NamedTuple):
    """One thing that two threads change, or one with many others: when each of the two last did, and what it is."""

    mine: float
    theirs: float
    people: int
    said: Row


type Found = dict[tuple[str, str, str], Shared]


def overlaps(all_: World, here: str) -> Found:
    """What each thread of this machine shares with whom. Two that name their functions share the file only through somebody
    else. Even a crowd that edits one file has no second migration under its number."""
    found: Found = {}

    def add(
        place: Row,
        people: Mapping[Address, float],
        pair: Callable[[Address, Address], bool] | None = None,
    ) -> None:
        thing = "\t".join((place["id"], place["path"], place["place"]))
        said = {"repo": place["repo"], "path": place["path"], "place": place["place"]}
        mine = [who for who in people if who[0] == here]
        if len(people) > CROWD:
            latest = max(people.values())
            for me in mine:
                many = {**said, "crowd": len(people) - 1}
                found[me[1], "", thing] = Shared(people[me], latest, len(people), many)
            return
        for me in mine:
            for peer in people:
                if peer != me and (pair is None or pair(me, peer)):
                    shared = Shared(people[me], people[peer], len(people), said)
                    found[me[1], join(peer), thing] = shared

    numbers: dict[tuple[str, str, str], dict[Address, tuple[str, float]]] = {}
    for (id_, path), by in all_.changes.items():
        folder, _, name = path.rpartition("/")
        if name.endswith(".py") and folder.endswith(migration_view.FOLDERS):
            from harness_core.migration_map import number_in

            if number := number_in(name):
                rows = numbers.setdefault((id_, folder, number), {})
                rows |= {who: (name, max(at.values())) for who, at in by.items()}
        if len(by) < 2 or not any(machine == here for machine, _ in by):
            continue
        about = {"id": id_, "repo": all_.names[id_], "path": path}
        for place, people in _same(by, here):
            times = {who: by[who].get(place) or max(by[who].values()) for who in people}
            whole = {who for who in people if not any(by[who])}
            meets = partial(_meets, whole) if not place else None
            add({**about, "place": place}, times, meets)
    for (id_, folder, number), rows in numbers.items():
        if len({name for name, _ in rows.values()}) > 1:
            about = {
                "id": id_,
                "repo": all_.names[id_],
                "path": folder,
                "place": f"migration {number}",
            }
            names = {who: name for who, (name, _) in rows.items()}
            times = {who: when for who, (_, when) in rows.items()}
            add(about, times, partial(_differ, names))
    return found


def _differ(names: Mapping[Address, str], one: Address, other: Address) -> bool:
    return names[one] != names[other]


def _begins(me: Address, peer: Address, mine: float, theirs: float) -> bool:
    """Which of two writes to the other: the one whose change made them meet, because it is at work right now. Both
    machines find the same, so not both write and not both wait."""
    return mine > theirs if abs(mine - theirs) > SAME_S else me < peer


def _real(all_: World, found: Found, here: str) -> dict[tuple[str, str, str], bool]:
    """What is told, because somebody has to do something with it. All else that two threads share is only listed.

    True is much of what one of them changes, or one number for two migrations: then all that they share is told, and one
    of the two is asked to write. False is one function that both change. Nobody knows whether their lines meet, so each
    is told, and no time decides it: two machines never have quite the same ones. Of the first three such threads the one
    that had finished long before was the first to write. Where the whole file is the place, all that they do in it is
    shared."""
    size: dict[Address, int] = defaultdict(int)
    for by in all_.changes.values():
        for who, places in by.items():
            size[who] += len(places)
    shared: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    for (me, peer, thing), one in found.items():
        if peer:
            place, path = one.said["place"], one.said["path"]
            by = all_.changes.get((thing.partition("\t")[0], path), {})
            for n, who in enumerate(((here, me), address(peer))):
                whole = 1 if place else len(by.get(who, ()))
                number = neighbours.numbered(one.said)
                shared[me, peer][n] += LARGEST if number else whole
    much = {
        (me, peer)
        for (me, peer), (mine, theirs) in shared.items()
        if mine >= SMALL * size[here, me] or theirs >= SMALL * size[address(peer)]
    }
    return {
        (me, peer, thing): (me, peer) in much
        for (me, peer, thing), one in found.items()
        if (me, peer) in much
        or peer
        and one.said["place"]
        and one.people <= FEW
        and not all_.people[here, me]["finished"]
    }


class _Told(NamedTuple):
    """What is known of one line: see `told` in `neighbours`. `asked` is what `_of_lines` says, as text."""

    began: float
    last: float = 0.0
    at: float | None = 0.0
    settled: int = 0
    light: int = 0
    lines: str = ""
    warned: int = 0
    asked: str | None = None

    def said(self, thing: Row) -> str:
        more = {"light": self.light, "lines": self.lines, "warned": self.warned}
        return text({**thing, **more, "asked": json.loads(self.asked or "[]")})

    def kind(self) -> int:
        """What was read, what lies ready, what is new and was too small so far, and what was there before."""
        if not self.at:
            return int(self.at is None)
        return 2 if self.at < 0 else 3


def _one_of(lines: Sequence[_Told]) -> _Told:
    """What is known of one thing with one thread, if it stands there under several addresses of that thread.

    The highest kind counts, and with it all that belongs to its notice. So nothing that nobody has read takes the place of
    what was read. To have been in touch without a notice is no answer to one, and a warning that nobody has read is still
    to be told."""
    if len(lines) == 1:
        return lines[0]
    top = max(one.kind() for one in lines)
    its = [one for one in lines if one.kind() == top]

    def answer(one: _Told) -> tuple[bool, int, list[float], str]:
        """Git's latest one, of the highest kind for which it was asked. When it was given is the last of its times."""
        asked = json.loads(one.asked or "[]")
        return bool(asked), one.kind(), asked[::-1], one.lines

    git = max(lines, key=answer)
    live = 0 if any(one.settled < 2 for one in lines) else 2
    return _Told(
        began=min(one.began for one in its),
        last=max(one.last for one in lines),
        at=None if top == 1 else max(one.at or 0.0 for one in its),
        settled=1 if any(one.settled == 1 for one in its) else live,
        light=min(one.light for one in its),
        lines=git.lines,
        warned=max(one.warned for one in its),
        asked=git.asked or "[]",
    )


class Ask(NamedTuple):
    """Whether the lines of two threads clash at one place of a file, before the first of them is told of it. With the
    times at which the two changed it, so that an answer is not taken for a later one, and when it was answered last."""

    key: tuple[str, str, str]
    times: list[float]
    last: float
    folders: tuple[str, str]
    repository: str
    path: str
    place: str


class Asked(NamedTuple):
    """What a comparison wants to know of Git, on which machine and at which time."""

    here: str = ""
    now: float = 0.0
    asks: Sequence[Ask] = ()


def compare(db: Any, state: Path, here: str, now: float) -> Asked:
    """Write down for each thread of this machine what it shares with others, and what it has not been told yet.

    Of two that both work here Git can say whether their lines clash. What is to be asked comes back, and until all of a
    pair is answered nothing changes for it. `neighbours_clash.settle` asks and compares again. What is over is by far the most
    after a few days, so it is only read if it begins again, and then under each address that the thread has had. A line that is
    touched here is touched as a whole. The latest come first, because only the first few are named in one reading. For one
    number for two migrations no line has to be known. Nobody could have said anything before both machines knew of each other.
    Whoever was told something else hears it once more if their lines begin to clash or it is much only now, because so far
    nobody was asked to write. Not if they have talked since. It begins when it is told, and until then it is only listed. Once
    they have talked about it, it stays settled, because T3's messages are read only for a day, and nobody asks Git any more. If
    they talked before this began, it may have been about something else: then it is said once they have not talked for a while
    and one of them changes it again. Both machines have the same times of the talk and of the edits, whichever of them hears
    what first. A time that has only travelled another way is no new one. What lies ready stays there, whatever becomes of it:
    the other one may have been told. That no pull request is forgotten is an answer too. What is over stands under the new
    address as well, and is remembered for a while, because it may only be gone for a moment. Of a full disk each machine knows
    itself whether somebody there has heard it, and else says nothing (`disk_said.alarm`)."""
    all_, found = world(db, here)
    if all_.odd:
        keep(db, now, odd={"at": now, "of": all_.odd})
    since = {id_: first for id_, (_, first, _) in all_.machines.items()}
    ask = """SELECT told.me, told.peer, told.thing, since, latest, at, settled, coalesce(said ->> 'light', 0),
        coalesce(said ->> 'lines', ''), coalesce(said ->> 'warned', 0), said ->> 'asked', said FROM """
    live = f"{ask} told WHERE settled < 2"
    back = f"""{ask} json_each(?) one JOIN told
        ON told.me = one.value ->> 0 AND told.peer = one.value ->> 1 AND told.thing = one.value ->> 2"""
    lying = neighbours.lying(state)
    under: dict[tuple[str, str, str], list[_Told]] = defaultdict(list)
    left: dict[tuple[str, str, str], str] = {}
    known = set[tuple[str, str, str]]()

    def knows(rows_: Iterable[Any]) -> None:
        """What lay ready for somebody and is gone was read. `left` has the lines that stand under an address that the thread no
        longer has, and what they say."""
        for me, peer, thing, began, latest, at, *more, said in rows_:
            if at == READY and neighbours.slot(me) not in lying:
                at = now
            to = join(threads.follow(all_.moved, address(peer))) if peer else ""
            known.add((me, peer, thing))
            if to != peer:
                left[me, peer, thing] = said
            under[me, to, thing].append(_Told(began, latest, at, *more))

    knows(db.execute(live).fetchall())
    earlier: dict[str, list[str]] = defaultdict(list)
    for was_ in all_.moved:
        earlier[join(threads.follow(all_.moved, was_))].append(join(was_))
    every = {
        (me, at, thing)
        for me, to, thing in found.keys() | under.keys()
        for at in (to, *earlier.get(to, ()))
    }
    knows(db.execute(back, (text([*(every - known)]),)).fetchall())
    old = {key: _one_of(lines) for key, lines in under.items()}
    db.executemany("DELETE FROM told WHERE me = ? AND peer = ? AND thing = ?", [*left])
    last_: dict[tuple[str, str], tuple[float, float]] = {}
    for (me, peer, _), (mine, theirs, *_) in found.items():
        a, b = last_.get((me, peer), (0.0, 0.0))
        last_[me, peer] = max(a, mine), max(b, theirs)
    real = _real(all_, found, here)
    rows: list[tuple[Any, ...]] = []
    ready: dict[str, list[Row]] = defaultdict(list)
    lines_, asks = _of_lines(db, all_, here, found, real, old, now)
    open_ = {ask.key[:2] for ask in asks}
    in_turn = sorted(found.items(), key=lambda one: -max(one[1].mine, one[1].theirs))
    for (me, peer, thing), (mine, theirs, _, said) in in_turn:
        key = me, peer, thing
        was = old.get(key, _Told(now))
        began, last, at, settled, light, before, warned, _ = was
        if (me, peer) in open_ and not neighbours.numbered(said):
            if at == READY:
                who = _named(all_, here, me, peer, last_)
                ready[me].append({**who, **said, "light": light, "lines": before})
            if key in old:
                rows.append((*key, *was[:4], was.said(said)))
            continue
        base = max(
            since.get(here, now), since.get(address(peer)[0], 0.0) if peer else 0.0
        )
        latest = max(mine, theirs)
        again = latest > max(base, last + SAME_S)
        lines, asked = lines_.get(key, ("", []))
        both = (here, me), address(peer)
        talked = min(all_.heard.get(both, 0.0), all_.heard.get((both[1], both[0]), 0.0))
        new = at == 0 and again or bool(light and real.get(key))
        if lines == CLASH and not warned and (light or before == APART):
            new = new or not (at and talked > began)
        if new:
            at = None
        if at is None:
            began, settled = now, 0
        settled = int(settled == 1 or bool(peer) and talked > began - TALK_S)
        latest = latest if again or not last else last
        much = real.get(key)
        says = {CLASH: True, APART: bool(much)}.get(lines, much is not None)
        tells = at == READY or at is None and says
        if at is None:
            light = int(tells and not much and lines != CLASH)
        if tells and settled:
            at = now if talked > min(began, latest) else 0
        elif tells and peer:
            who = _named(all_, here, me, peer, last_)
            ready[me].append({**who, **said, "light": light, "lines": lines})
            at, warned = READY, int(warned or lines == CLASH)
        if settled and at:
            lines = ""
        is_ = _Told(began, latest, at, settled, light, lines, warned, text(asked))
        rows.append((*key, *is_[:4], is_.said(said)))
    from harness_core import pulls

    for me, thing in pulls.tell(db, state, all_, here, lying, now):
        ready[me].append(thing)
    neighbours.lay(state, ready, lying)
    over = {key: was for key, was in old.items() if key not in found}
    for (me, peer, thing), said in left.items():
        key = me, join(threads.follow(all_.moved, address(peer))), thing
        if was := over.pop(key, None):
            rows.append((*key, *was[:3], 2, was.said(json.loads(said))))
    db.executemany(
        "INSERT OR REPLACE INTO told(me, peer, thing, since, latest, at, settled, said) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    db.executemany(
        "UPDATE told SET settled = 2, at = ? WHERE me = ? AND peer = ? AND thing = ?",
        [(was.at, *key) for key, was in over.items()],
    )
    db.execute(
        "DELETE FROM told WHERE settled = 2 AND coalesce(at, 0) < ?",
        (now - 7 * 86_400,),
    )
    db.execute("DELETE FROM peers")
    db.executemany(
        "INSERT INTO peers(peer, said) VALUES(?, ?)",
        [(p, text(_about(all_, address(p)))) for p in {k[1] for k in found} - {""}],
    )
    counts: dict[str, int] = defaultdict(int)
    for machine, _ in all_.people:
        counts[machine] += 1
    waits: list[Row] = [
        {
            **{"environment": who[0], "thread": who[1], "n": n, "at": at},
            **{"held": held, "left": left},
            "title": all_.people[who]["title"] if who in all_.people else who[1],
        }
        for who, (n, at, held, left) in all_.waits.items()
    ]
    full = {id_: why for id_, why in all_.full.items() if why}
    keep(db, now, counts=counts, unread=all_.unread, waits=waits, full=full)
    return Asked(here, now, asks)


def _of_lines(
    db: Any,
    all_: World,
    here: str,
    found: Found,
    real: Mapping[tuple[str, str, str], bool],
    old: Mapping[tuple[str, str, str], _Told],
    now: float,
) -> tuple[dict[tuple[str, str, str], tuple[str, list[float]]], list[Ask]]:
    """What Git has said of the lines of two that work here, with the two times of their changes and its own. And what is
    to be asked: each place once a minute, if somebody has changed it since. What is only listed is told if it clashes, to
    whoever can still do something. So a talk settles only what was told, and not what began after it. The latest come first, as
    they are told."""
    said = migration_view.kept(db, "clash").get("clash", {})
    lines: dict[tuple[str, str, str], tuple[str, list[float]]] = {}
    asks: list[Ask] = []
    for key, (mine, theirs, *_) in found.items():
        me, peer, thing = key
        if not peer or address(peer)[0] != here:
            continue
        was = old.get(key, _Told(now))
        if (
            was.settled == 1
            and was.at
            or key not in real
            and all_.people[here, me]["finished"]
        ):
            continue
        asked: list[float] = json.loads(was.asked or "[]")
        answer = was.lines
        if new := said.get("\t".join(key)):
            *asked, answer = new
        lines[key] = answer, asked
        if asked and (asked[:2] == [mine, theirs] or 0 <= now - asked[2] < SAME_S):
            continue
        id_, path, place = thing.split("\t")
        by = all_.changes.get((id_, path), {})
        both = (here, me), address(peer)
        one, other = (str(all_.people[who]["folder"]) for who in both)
        if one != other and both[0] in by and both[1] in by:
            last = asked[2] if asked else 0.0
            asks.append(Ask(key, [mine, theirs], last, (one, other), id_, path, place))
    return lines, sorted(asks, key=lambda ask: -max(ask.times))


def _named(
    all_: World,
    here: str,
    me: str,
    peer: str,
    last: Mapping[tuple[str, str], tuple[float, float]],
) -> Row:
    begins = _begins((here, me), address(peer), *last[me, peer])
    return {**_about(all_, address(peer)), "begins": begins, "peer": peer}


def _about(all_: World, who: Address) -> Row:
    """What is said about a thread in a line."""
    row = all_.people[who]
    name, _, heard = all_.machines.get(who[0], (who[0], 0.0, 0.0))
    above = all_.people.get((who[0], row["parent"]))
    return {
        **{key: row[key] for key in ("title", "state", "last", "finished", "branch")},
        **{"machine": name, "heard": heard, "parent": row["parent"] if above else ""},
        **({"parent_state": above["state"]} if above else {}),
    }


def listing(state: Path, ws: Path | None, now: float) -> Row:
    """Every open thread on every machine, with what it changes. With a workspace only those that work in its
    repositories. `trouble` says why there is none."""
    inside = [str(git) for _, git in own_changes.around(ws)] if ws else []
    try:
        with neighbours.opened(state) as db:
            if not db:
                return {"machines": [], "threads": [], "trouble": ""}
            kept = migration_view.kept(db, "here", "ids")
            here = kept.get("here", {}).get("id", "")
            all_, _ = world(db, here)
    except neighbours.broken() as exc:
        return {"machines": [], "threads": [], "trouble": neighbours.why(exc)}
    ids = {id_ for git, id_ in kept.get("ids", {}).items() if git in inside}
    changes: dict[Address, dict[str, Row]] = defaultdict(dict)
    for (id_, path), by in all_.changes.items():
        for who, places in by.items():
            changes[who].setdefault(id_, {})[path] = sorted(filter(None, places))
    rows: list[Row] = []
    for who, row in all_.people.items():
        if ws and not ids & {*row["repos"]}:
            continue
        mine = {
            all_.names[id_]: files_
            for id_, files_ in changes[who].items()
            if not ws or id_ in ids
        }
        rows.append(
            {
                **{"environment": who[0], "thread": who[1], **_about(all_, who)},
                **{key: row[key] for key in ("project", "ticket", "folder", "own")},
                **{"link": f"{_LINK}{who[0]}/{who[1]}", "changes": mine},
                "migrations": sorted(_migrations(mine)),
            }
        )
    rows.sort(key=lambda row: (row["machine"], -row["last"]))
    machines = [
        dict(
            id=id_,
            name=name,
            heard=now if id_ == here else heard,
            unread=all_.unread.get(id_, []),
        )
        for id_, (name, _, heard) in all_.machines.items()
    ]
    return {"machines": machines, "threads": rows, "trouble": ""}


def _migrations(changes: Mapping[str, Mapping[str, Any]]) -> set[str]:
    found = {
        path.rpartition("/")[2]
        for files_ in changes.values()
        for path in files_
        if path.endswith(".py")
        and path.rpartition("/")[0].endswith(migration_view.FOLDERS)
    }
    if not found:
        return found
    from harness_core.migration_map import number_in

    return {*map(number_in, found)} - {""}


def holding(found: Row, ws: Path, path: str) -> list[Row]:
    """The threads of a `listing` that change a file, named from the workspace, and where in it. Of a repository in another one
    the inner one has the file."""
    folder, name = os.path.split(os.path.normpath(ws.resolve() / path))
    at = os.path.join(os.path.realpath(folder), name)
    inside = [
        (checkout.name, threads.one_line(os.path.relpath(at, checkout), 400))
        for checkout, _ in own_changes.around(ws)
    ]
    inside = [(name, inner) for name, inner in inside if not inner.startswith("..")]
    name, inner = min(inside, key=lambda one: len(one[1]), default=("", ""))
    return [
        {**row, "places": files_[inner]}
        for row in found["threads"]
        for repo, files_ in row["changes"].items()
        if inner in files_ and (repo == name or len(inside) == 1)
    ]


def lines_of(found: Row, now: float) -> list[str]:
    """The list for whoever reads it in a terminal."""
    out = [found["trouble"]] if found["trouble"] else []
    for machine in found["machines"]:
        rows = [row for row in found["threads"] if row["environment"] == machine["id"]]
        out += neighbours.named([(machine["name"], machine["heard"], len(rows))], now)
        out += [f"  {why}" for why in machine["unread"]]
        for row in rows:
            files_ = [path for paths_ in row["changes"].values() for path in paths_]
            said = [
                neighbours.state_of(row, now),
                f"{len(files_)} files" if files_ else "",
                f"migrations {', '.join(row['migrations'])}"
                if row["migrations"]
                else "",
                neighbours.send(row["environment"], row["thread"], row["state"])
                if not row["finished"]
                else "",
            ]
            out.append(
                f"  * {neighbours.called(row)} · " + " · ".join(filter(None, said))
            )
    return out
