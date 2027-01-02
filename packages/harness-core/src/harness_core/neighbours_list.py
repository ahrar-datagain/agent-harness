import hashlib
import json
import os
import re
import sqlite3
import time
import zlib
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import lru_cache, partial
from itertools import chain, zip_longest
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, migration_view, neighbours, neighbours_identity, own_changes, threads
from harness_core.neighbours import APART, CLASH, CROWD, READY, Row, address
from harness_core.threads import Address

SAME_S: Final = 60
TALK_S: Final = 1800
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
    "the before and after comparisons a reviewer gives for a change",
    "the share of the processor available to agents",
    "orders and findings behind a return to a linked reader",
    "the latest progress report beside a hand-in",
    "the original order for a fresh review after verified closure",
    "the original assignment behind each retained review verdict",
    "the format issued with each review order",
    "one reproduction on the earlier version for new short review orders",
    "which order a resting thread acknowledged as a stop",
    "which local setting prevents the machine from taking new writers",
)
DOOR: Final = 17 + len(NEW)
HANDED: Final = "handed"
REPOSITORY: Final = "repo:"
READ: Final = "read"
READ_BEFORE: Final = "read-before"
NUMBERS: Final = "numbers"
TEXTS: Final = "texts"
PACKETS: Final = "packets"
SMALL: Final = 1 / 10
FEW: Final = 3
MOST: Final = 20
_NO_PART: Final = "no such part"
LARGEST: Final = 1 << 25
_LINK: Final = "t3-thread:" + "//v2/"
ODD: Final = (ArithmeticError, AttributeError, LookupError, TypeError, ValueError)
AGAIN_S: Final = 3600
LATEST: Final = 1e11
GOES_ON: Final = ", the last ones go on"
SETTINGS: Final = "the settings of "
_REF: Final = re.compile(r"\w[\w./+@#=-]{0,199}")
_DAY: Final = re.compile(r"\d{4}-\d\d-\d\d", re.ASCII)
_ID: Final = re.compile(r"[\w.:%@=+/-]{1,300}", re.ASCII)

_ENDS: Final = re.compile(r"[0-9a-f]{7,40}(\.\.[0-9a-f]{7,40})?")
_PULL: Final = re.compile(r"https://github\.com/[\w.-]{1,100}/[\w.-]{1,100}/pull/\d{1,9}", re.ASCII)


class Part(NamedTuple):
    machine: str
    name: str
    number: int
    shift: float
    said: Row


def join(address: Address) -> str:
    return "\t".join(address)


def text(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(text(value).encode()).hexdigest()[:16]


def keep(db: Any, now: float, **said: object) -> None:
    keep_all(db, now, said)


def keep_all(db: Any, now: float, said: Mapping[str, object]) -> None:
    db.executemany(
        "INSERT INTO kept(name, at, said) VALUES(?1, ?2, ?3) ON CONFLICT(name) DO UPDATE SET at = ?2, said = ?3",
        [(name, now, text(one)) for name, one in said.items()],
    )


def woke(db: Any, heard: Mapping[str, float], now: float) -> None:
    known = dict(db.execute("SELECT id, heard FROM machines"))
    new = {id_: at for id_, at in heard.items() if at - known.get(id_, 0.0) > neighbours.SILENT_S}
    if new:
        last = migration_view.kept(db, "awake").get("awake", {})
        keep(db, now, awake={id_: at for id_, at in last.items() if id_ in known} | new)


def files_beside(state: Path) -> Path:
    folder = neighbours.store(state).parent
    files.ensure_private_dir(folder, base=state)
    return folder


def unpacked(packed: bytes) -> Any:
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
    if isinstance(said, bool) or not isinstance(said, int | float) or not -LATEST < said < LATEST:
        raise ValueError("no time")
    return said


def _number(said: object) -> int:
    if type(said) is not int or not 0 <= said < 1 << 62:
        raise ValueError("no number")
    return said


def _table[T](said: object, key: Callable[[str], str], one: Callable[[Any], T]) -> dict[str, T]:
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
        "ranges": [[_id_or_none(key), _texts(400)(path), _time(at), _number(a), _number(b)] for key, path, at, a, b in said.get("ranges", ())],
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
        **({"ended": _time(said["ended"])} if said.get("ended") else {}),
        **({"stop_reply": _stop_reply(said["stop_reply"])} if "stop_reply" in said else {}),
        **({"typed": _time(said["typed"])} if said.get("typed") else {}),
        **({"created": _time(said["created"])} if said.get("created") else {}),
        **({"helper": True} if said.get("helper") is True else {}),
        **{key: bool(said[key]) for key in ("finished", "own")},
        "parent": _id_or_none(said["parent"]),
        "repos": _ids(said["repos"]),
    }


def _rested(said: Any) -> list[Any]:
    state, finished, last = said
    return [_texts(160)(state), int(bool(finished)), _time(last)]


def _rested_info(said: Any) -> list[Any]:
    title, began = said
    return [_texts(160)(title), _time(began)]


def _stop_reply(said: Any) -> list[Any]:
    (machine, sender), order, ended = said
    return [[_id(machine), _id(sender)], _time(order), _time(ended)]


def _threads_and_still(said: Row) -> tuple[Row, Row]:
    rows = _table(said["threads"], _id, _thread)
    still: Row = {}
    for name, (wakes, words) in said.get("still", {}).items():
        if isinstance(words, threads.StopReply):
            if not wakes and words.ended == rows.get(name, {}).get("ended"):
                rows[name]["stop_reply"] = _stop_reply(words)
            words = "Stopped."
        still[_id(name)] = [int(bool(wakes)), _texts(240)(words)]
    return rows, still


def _ref(said: object) -> str:
    fits = isinstance(said, str) and _REF.fullmatch(said) and ".." not in said
    return str(said) if fits else ""


def _offer(said: Any) -> Row:
    from harness_core import machine_share, public_resets

    def followed(one: Row) -> Row:
        record = one.get("followed")
        return {"followed": {"commit": _id(record["commit"]), "at": _time(record["at"])}} if record else {}

    def project(one: Row) -> Row:
        return {
            **{"id": _id(one["id"]), "repos": _ids(one["repos"])},
            **{"base": _ref(one["base"]), "server": bool(one["server"])},
            **{
                "confirmed": _time(one.get("confirmed", 0)),
                "current": one.get("current") is True,
            },
            **followed(one),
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
            **({"agent_cores": _time(said["agent_cores"])} if "agent_cores" in said else {}),
            **{k: _time(said[k]) for k in ("t3_main", "t3_at") if k in said},
            **({"t3_wal": _number(said["t3_wal"])} if "t3_wal" in said else {}),
            **{key: bool(said.get(key)) for key in ("takes", "last")},
            "used": _table(said.get("used", {}), _id, partial(_table, key=_id, one=limit)),
            "read": _table(said.get("read", {}), _id, _time),
            "capacity": _table(said.get("capacity", {}), _id, partial(_table, key=_id, one=measured)),
            "reader_slots": _number(said.get("reader_slots", 0)),
            "fresh": _fresh_targets(said.get("fresh", {})),
            **({"trouble": _texts(160)(said["trouble"])} if said.get("trouble") else {}),
            **public_resets.clean(said),
            **machine_share.clean(said),
        }
    return {}


def _fresh_targets(said: Row) -> Row:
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
        "readers": _list(
            said.get("readers", []),
            lambda row: named(row) | {"lines": _ids(row["lines"])},
        ),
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
    found: list[T] = []
    for value in _list(said, lambda value: value):
        with suppress(*ODD):
            found.append(one(value))
    return found


def _pulls(said: Any) -> Row:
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

    def one(row: Any) -> tuple[str, list[float]]:
        url, (until, at) = row
        return _url(url), [_time(until), _time(at)]

    with suppress(*ODD):
        return dict(_those([*said.items()], one))
    return {}


def _waits(said: Any) -> Row:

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


def _desk(said: Any) -> Row:

    from harness_core.desk import LETTERS

    def literal(value: object) -> str:
        return value if isinstance(value, str) and len(value) <= LETTERS and value.isprintable() else ""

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
        progress: Row = {}
        if row["ready"] and (status := literal(row.get("progress"))):
            with suppress(*ODD):
                progress = {"progress": status, "reported": _time(row["reported"])}
                if row.get("progress_file"):
                    progress["progress_file"] = _texts(400)(row["progress_file"])
        return {
            **{"thread": _id(row["thread"]), "lead": _addresses(row["lead"])},
            **route(row),
            **progress,
            **{key: _texts(160)(row[key]) for key in ("unit", "unchecked")},
            **{name: value for name, value in claims.items() if value},
            **{key: _texts(400)(row[key]) for key in ("text", "file")},
            **{"branch": _ref(row["branch"]), "tip": _id_or_none(row["tip"])},
            **{"ready": int(bool(row["ready"])), "at": _time(row["at"])},
            **({"said": _time(row["said"])} if 0 < (row.get("said") or 0) < row["at"] else {}),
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
                "also": _ids(row.get("also", [])),
                "ticket": _texts(30)(row.get("ticket")),
                "replacement": _id_or_none(row.get("replacement", "")),
                "form": _id_or_none(row.get("form", "")),
                "target": target_from(row.get("target", {})),
            },
        }

    def returned(row: Row) -> Row:
        links = _list(row["mends"], lambda link: _list(link, _id_or_none))
        return one(row) | {"mends": [[number, reading, weight] for number, reading, weight in links]}

    def plan(row: Row) -> Row:
        from harness_core.readings import target_from

        its = {key: _texts(160)(row[key]) for key in ("unit", "joined")}
        target = target_from(row["target"])
        return {**its, "lead": _id(row["lead"]), "target": target, "at": _time(row["at"])}

    def stop(row: Row) -> Row:
        its = {"who": _id_or_none(row["who"]), "unit": _texts(160)(row["unit"])}
        return {**its, "stops": int(bool(row["stops"])), "at": _time(row["at"])}

    def wait(row: Row) -> Row:
        whose = {"thread": _id(row["thread"])} if row.get("thread") else {}
        return {**whose, "tip": _id(row["tip"]), "why": _texts(400)(row["why"])}

    def repository(row: Row) -> Row:
        return {
            **{key: _id(row[key]) for key in ("thread", "tip", "repo")},
            "base": _id_or_none(row.get("base", "")),
            "unit": _texts(160)(row["unit"]),
            "lead": _addresses(row["lead"]),
            "said": _time(row["said"]),
        }

    def successor(row: Row) -> Row:
        from harness_core.readings import target_from

        return {
            **{key: _id(row[key]) for key in ("lead", "repo", "fix", "source", "base", "tip", "from", "id", "command")},
            **{key: _addresses(row[key]) for key in ("captain", "writer", "reader")},
            "unit": _texts(60)(row["unit"]),
            "said": _time(row["said"]),
            "target": target_from(row["target"]),
        }

    with suppress(*ODD):
        return {
            "readings": _those(said["readings"], one),
            "returns": _those(said["returns"], returned) if isinstance(said.get("returns"), list) else [],
            "successors": _those(said.get("successors", []), successor),
            "plans": _those(said["plans"], plan),
            "stops": _those(said["stops"], stop),
            "waits": _those(said.get("waits", []), wait),
            "repositories": _those(said.get("repositories", []), repository),
        }
    return {}


def plain_jobs(said: Any) -> list[Row]:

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


def _assignment(item: Any) -> tuple[str, list[Any]]:
    key, row = item
    thread, lead, repo, at, replacement = row
    return _id(key), [_id(thread), _addresses(lead), _id(repo), _time(at), _id_or_none(replacement)]


def said_of(row: Any) -> list[Any]:
    place, line, nth, unit, yes, ids, at, who, model = row
    about = _texts(400)(place), _number(line), _number(nth), _texts(60)(unit)
    whose = _addresses(who) if who.strip() else ""
    return [*about, int(bool(yes)), text(_list(json.loads(ids), _commits)), _time(at), whose, _texts(120)(model)]


def _pair(both: Any) -> list[str]:
    what, who = _list(both, _id)
    return [what, who]


def _words(said: Any) -> Row:

    def one(both: Any) -> tuple[str, list[Any]]:
        id_, (*many, since_, project) = both
        open_, waits, bare = map(_number, many)
        return _id(id_), [open_, waits, bare, _time(since_), _texts(80)(project)]

    with suppress(*ODD):
        return dict(_those([*said.items()], one))
    return {}


def _board(said: Any) -> Row:
    from harness_core import board

    form = board.Forms(_id, _time, _texts(160), _those)
    with suppress(*ODD):
        return board.plain(said, form)
    return {"unread": "it says its part in a form that isn't known here"} if said else {}


def _linked(said: Any) -> Row:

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

    def one(row: Row) -> Row:
        times = {key: _time(row[key]) for key in ("since", "seen", "back")}
        return {"has": _id(row["has"]), "why": _texts(120)(row["why"]), "id": _id_or_none(row.get("id", "")), **times}

    def out(row: Any) -> list[Any]:
        version, at, gone = row
        return [_id(version), _time(at), bool(gone)]

    with suppress(*ODD):
        return {"of": _table(said["of"], _texts(60), one), "out": _list(said["out"], out)}
    return {}


def _whose(said: Any) -> list[str]:
    with suppress(*ODD):
        return _list(said, _id_or_none)
    return []


def _numbers(said: Row) -> Row:

    def day(key: str) -> str:
        if not _DAY.fullmatch(key):
            raise ValueError("no day")
        return key

    def went(row: Any) -> list[Any]:
        *counts, hours = row
        return [*map(_number, counts), [*map(_number, hours)]]

    def project(row: Row) -> Row:
        rows = _table(row["days"], day, lambda one: [*map(_number, one)])
        return {"name": _texts(80)(row["name"]), "repos": _ids(row["repos"]), "days": rows}

    def repository(row: Row) -> Row:
        return {"name": _texts(80)(row["name"]), "days": _table(row["days"], day, went)}

    def examples(rows: Any) -> dict[str, Any]:
        return _table(rows, _id, lambda some: _list(some, lambda one: [*map(_id_or_none, one)]))

    def began(rows: Any) -> dict[str, Any]:
        return _table(rows, day, lambda some: _list(some, lambda one: [*map(_number, one)]))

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
        "examples": _table(said["examples"], _id, lambda one: _table(one, day, examples)),
        "spent": _table(said["spent"], day, _number),
        "acted": _table(said["acted"], _id, acted),
        "began": _table(said.get("began", {}), _id, began),
    }


def _tried(said: Row) -> Row:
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
        return [name(says), _texts(80)(why), _time(at), numbers(2)(with_), numbers(2)(without), _number(words)]

    def decided(row: Row) -> Row:
        if not row:
            return {}
        return {"at": _time(row["at"]), "trial": trial(row["trial"]), "found": _table(row["found"], name, found)}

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
            assignments = said.get("assignments")
            return {
                "of": _texts(200)(said.get("of", "")),
                "why": _texts(200)(said.get("why", "")),
                "words": _list(said.get("words", []), said_of),
                "assignments": dict(_those(list(cast(Row, assignments).items()), _assignment)) if isinstance(assignments, dict) else {},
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
            unread = _list(said["unread"], _texts(120))
            whose = _whose(said.get("whose", []))
            warning = "could not read which tickets the threads work on"
            tickets = _tickets(said.get("tickets", {}), unread=warning in unread)
            if tickets.get("unavailable") and warning not in unread:
                unread.insert(0, warning)
                whose.insert(0, "tickets")
            rows, still = _threads_and_still(said)
            return {
                "threads": rows,
                "moved": _table(said["moved"], _id, _addresses),
                "rested": _table(said.get("rested", {}), _id, _rested),
                "rested_info": _table(said.get("rested_info", {}), _id, _rested_info),
                "moving": _ids(said.get("moving", [])),
                "heard": _table(said["heard"], _addresses, _time),
                "still": still,
                "told": _table(said.get("told", {}), _addresses, _time),
                "lines": _table(said["lines"], _id, _ids),
                "unread": unread,
                "trouble": _texts(120)(said["trouble"]),
                "since": _table(said.get("since", {}), _id, _time),
                "whose": whose,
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
                "tickets": tickets,
            }
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError(f"another form ({type(exc).__name__})") from None
    raise ValueError(_NO_PART)


def given_to(said: Any) -> list[Any]:
    if not said:
        return []
    machine, thread, called, at, began = said
    return [_id(machine), _id(thread), _texts(60)(called), _time(at), _time(began)]


def _tickets(said: Any, *, unread: bool = False) -> Row:
    from harness_core import ticket_of

    unavailable = {"unavailable": True}
    if not isinstance(said, dict) or said == unavailable:
        return unavailable
    data = cast(Row, said)
    with suppress(*ODD):
        tickets = ticket_of.plain(data, _texts, _id, _time) if data else {}
        if unread or data.get("unavailable", False) is not False or not isinstance(data.get("history", {}), dict):
            tickets.pop("threads", None)
            tickets.pop("history", None)
            tickets.update(unavailable)
        return tickets
    return unavailable


def _older(said: Row) -> Row:
    from harness_core import older

    with suppress(*ODD):
        return older.plain(said, _id, _texts, _time)
    return {}


def greeting(said: Row) -> Row:

    def machine(one: Row) -> Row:
        heard = max(0.0, _time(one["heard"]))
        parts_ = _table(one["parts"], _id, _number)
        return {"name": _texts(60)(one["name"]), "heard": heard, "parts": parts_}

    try:
        return {
            "id": _id_or_none(said["id"]),
            "name": _texts(60)(said["name"]),
            "machines": _table(said["machines"], _id, machine),
            "gaps": _table(said.get("gaps", {}), _id, partial(_table, key=_id, one=_number)),
        }
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"another form ({type(exc).__name__})") from None


def keep_objections(db: Any, reports: Sequence[tuple[str, float, bytes]], previous: int | None = None) -> None:
    from harness_core import desk

    pending: Row = {}
    resolved: dict[str, float] = {}
    legacy: dict[str, float] = {}
    for index, (machine, at, packed) in enumerate(reports):
        part, error = _known(THREADS, packed)
        if error:
            continue
        report = part.get("desk", {})
        for row in report.get("asks", ()):
            if row["kind"] != desk.DONT:
                continue
            name = desk.objection((machine, row["thread"]), row["id"], row["at"])
            if row["over"]:
                resolved[name] = row["at"]
            else:
                pending[name] = [machine, row, at - part["made"]]
        for name, (seen, over, _, _) in report.get("marks", {}).items():
            if desk.receipt_for(name, seen, over):
                resolved[name] = over
            elif seen == over > 0 and re.fullmatch("[0-9a-f]{6}", name):
                question = f"dont:{name}:{float(over).hex()}"
                if previous is None or index < previous:
                    legacy[question] = over
                else:
                    legacy.pop(question, None)
    if legacy:
        for name in resolved:
            legacy.pop(name.rpartition(":")[0], None)
        desk.stage_answers(db, "!peer:", legacy)
    if resolved:
        db.execute("INSERT OR IGNORE INTO kept(name, at, said) SELECT key, value, '1' FROM json_each(?)", (json.dumps(resolved),))
        db.execute("DELETE FROM kept WHERE name IN (SELECT 'open:' || key FROM json_each(?))", (json.dumps(resolved),))
    if pending:
        db.execute(
            """INSERT OR IGNORE INTO kept(name, at, said)
               SELECT 'open:' || key, 0, value FROM json_each(?) j
               WHERE NOT EXISTS (SELECT 1 FROM kept WHERE name = j.key AND said = '1')""",
            (json.dumps(pending),),
        )


type _Report = tuple[str, str, int, float, bytes]


def _save_reports(db: Any, rows: Sequence[_Report], *, received: bool = False, renew: bool = False) -> None:
    update = "said=excluded.said" if renew else "number=excluded.number, at=excluded.at, said=excluded.said"
    if received:
        update += " WHERE parts.number <= excluded.number"
    insert = "INSERT INTO parts(machine, name, number, at, said) VALUES {} ON CONFLICT(machine, name) DO UPDATE SET " + update

    def save(batch: list[_Report]) -> None:
        values = ",".join(["(?,?,?,?,?)"] * len(batch))
        db.execute(insert.format(values), tuple(chain.from_iterable(batch)))

    other = (row for row in rows if not row[1].startswith(REPOSITORY))
    if renew:
        db.executemany("UPDATE parts SET said = ? WHERE machine = ? AND name = ?", ((raw, m, name) for m, name, _, _, raw in other))
    else:
        db.executemany(insert.format("(?,?,?,?,?)"), other)
    if not rows:
        return
    limit = min(1000, db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // 5)
    batch: list[_Report] = []
    size = 0
    for row in rows:
        if not row[1].startswith(REPOSITORY):
            continue
        more = len(row[4])
        if batch and (len(batch) == limit or size + more > LARGEST):
            save(batch)
            batch, size = [], 0
        batch.append(row)
        size += more
    if batch:
        save(batch)


type _ByWriter = tuple[float, dict[str, dict[str, float]]]


def _reported(raw: bytes) -> _ByWriter:
    report = unpacked(raw)
    people: Row = report["people"] if report.get("id") else {}
    return _time(report["made"]), {who: {key: one[0] for key, one in row["keys"].items()} for who, row in people.items() if row["keys"]}


@dataclass
class _Authors:
    rows: list[tuple[float, bytes]]
    reports: dict[bytes, _ByWriter] = field(default_factory=dict[bytes, _ByWriter])
    by_writer: dict[Address, list[tuple[bytes, dict[str, float]]]] = field(default_factory=lambda: defaultdict(list))
    by_key: dict[str, list[tuple[float, Address, bytes]]] = field(default_factory=lambda: defaultdict(list))

    def index(self, previous: Mapping[bytes, _ByWriter]) -> None:
        for at, raw in self.rows:
            made, people = self.reports[raw] = previous.get(raw) or _reported(raw)
            shift = at - made
            for who, keys in people.items():
                owner = address(who)
                self.by_writer[owner].append((raw, keys))
                for key, when in keys.items():
                    self.by_key[key].append((when + shift, owner, raw))


class _Snapshot(NamedTuple):
    reader: sqlite3.Connection
    version: int
    changes: int
    authors: _Authors


_last_authors: _Snapshot | None = None


def _authors(db: sqlite3.Connection, version: int) -> _Authors:
    global _last_authors
    last = _last_authors
    if not db.in_transaction and last and last.reader is db and last.version == version and last.changes == db.total_changes:
        return last.authors
    rows = db.execute("SELECT at, said FROM parts WHERE name GLOB 'repo:*'").fetchall()
    if last and rows == last.authors.rows:
        current = last.authors
    else:
        current = _Authors(rows)
        current.index(last.authors.reports if last else {})
    if not db.in_transaction:
        _last_authors = _Snapshot(db, version, db.total_changes, current)
    return current


def notice_folder(db: Any, machine: str, thread: str) -> str:
    row = db.execute("SELECT said FROM parts WHERE machine = ? AND name = ?", (machine, THREADS)).fetchone()
    if not row:
        return ""
    report, why = _known(THREADS, row[0])
    return "" if why else report["threads"].get(thread, {}).get("folder", "")


type Competition = Callable[[set[str]], tuple[set[Address], str]]


def first_authors(
    db: sqlite3.Connection,
    wanted: Collection[Address],
    moves: Mapping[Address, Address],
    on_branch: Callable[[set[str], Competition], set[str]],
    *,
    covered: set[Address],
    version: int,
) -> dict[str, Address] | None:
    candidates: set[str] = set()
    with suppress(*ODD, zlib.error):
        authors = _authors(db, version)
        for who in {*wanted, *moves}:
            owner = threads.follow(moves, who)
            if owner not in wanted:
                continue
            for raw, keys in authors.by_writer.get(who, ()):
                if owner not in covered and not _known(REPOSITORY, raw)[1]:
                    covered.add(owner)
                candidates.update(keys)

        def competition(keys: set[str]) -> tuple[set[Address], str]:
            shared = {who for k in keys if len(authors.by_key[k]) > 1 for _, who, _ in authors.by_key[k]}
            if not shared:
                return set(), ""
            times: defaultdict[bytes, set[float]] = defaultdict(set)
            writers: set[Address] = set()
            for k in candidates:
                if len(sources := authors.by_key[k]) > 1:
                    for when, who, raw in sources:
                        writers.add(who)
                        times[raw].add(when)
            reports = sorted((hashlib.sha256(raw).hexdigest(), sorted(when)) for raw, when in times.items())
            owners = {who: threads.follow(moves, who) for who in writers}
            return {owners[who] for who in shared}, digest((reports, sorted(owners.items())))

        if not candidates or not (matches := on_branch(candidates, competition)):
            return {}
        first: dict[str, Address] = {}
        for key in matches:
            sources = authors.by_key[key]
            if any(_known(REPOSITORY, raw)[1] for _, _, raw in sources):
                return None
            _, owner = min((at, threads.follow(moves, who)) for at, who, _ in sources)
            if owner in wanted:
                first[key] = owner
        return first
    return None


def take_in(db: Any, rows: object, sender: str, here: str, now: float) -> bool:
    saved = migration_view.kept(db, "refused", "refused_threads")
    refused: dict[str, dict[str, str]] = saved.get("refused", {})
    rejected: dict[str, list[int | float]] = saved.get("refused_threads", {})
    before = text((refused, rejected))
    has = {(machine, name): (number, door) for machine, name, number, door in doors(db)}
    first = dict(db.execute("SELECT id, first FROM machines")) if rows else {}
    better: list[_Report] = []
    for row in cast(list[Any], rows) if isinstance(rows, list) else []:
        machine, name = sender, "something"
        revision = None
        try:
            machine, name, number, age, raw = row
            machine, name = _id(machine), _id(name)
            if machine == here:
                continue
            current = has.get((machine, name), (-1, 0))
            if name == THREADS:
                revision = _number(number)
                if revision < current[0]:
                    continue
                if machine in rejected and THREADS in refused.get(machine, {}):
                    failed, epoch = rejected[machine]
                    restarted = current[0] < 0 and machine in first and first[machine] != epoch
                    if revision < failed and not restarted:
                        continue
            said = unpacked(bytes.fromhex(raw))
            made = _time(said["made"])
            at = now - max(0.0, _time(age))
            door = min(_number(said.get("door", 0)), DOOR)
            kept = packed(plain(name, said), made, door)
            if (_number(number), door) > current:
                better.append((machine, name, number, at, kept))
                if name == THREADS:
                    has[machine, name] = number, door
                    rejected.pop(machine, None)
            elif name == THREADS:
                continue
            refused.get(machine, {}).pop(name, None)
        except (ValueError, TypeError, KeyError, OverflowError, zlib.error) as exc:
            whose = machine if isinstance(machine, str) else sender
            why = threads.one_line(exc, 80)
            if why == _NO_PART:
                refused.get(whose, {}).pop(name, None)
                continue
            if revision is not None:
                if revision <= has.get((whose, THREADS), (-1, 0))[0]:
                    continue
                rejected[whose] = [revision, first.get(whose, 0)]
            bad = refused.setdefault(whose, {})
            if len(bad) < MOST or name == THREADS:
                bad[threads.one_line(name, 80)] = why
    if received := [machine for machine, name, *_ in better if name == THREADS]:
        old = "SELECT machine, at, said FROM parts WHERE name = ? AND machine IN (SELECT value FROM json_each(?))"
        reports = db.execute(old, (THREADS, text(received))).fetchall()
        previous = len(reports)
        reports.extend((machine, at, packed_) for machine, name, _, at, packed_ in better if name == THREADS)
        keep_objections(db, reports, previous)
    better.sort(key=lambda row: (row[2], door_of(row[4])))
    _save_reports(db, better, received=True)
    changed = text((refused, rejected)) != before
    if changed:
        keep(db, now, refused={machine: of for machine, of in refused.items() if of}, refused_threads=rejected)
    if received:
        keep_roles(db, now, received)
    return bool(better) or changed


def own(db: Any, machine: str) -> dict[str, tuple[int, Row]]:
    asked = "SELECT name, number, said FROM parts WHERE machine = ?"
    rows = db.execute(asked, (machine,)).fetchall()
    return {name: (number, _known(name, packed)[0]) for name, number, packed in rows}


def packed(said: Row, made: float, door: int = DOOR) -> bytes:
    return zlib.compress(text({**said, "made": made, "door": door}).encode())


@lru_cache(512)
def door_of(said: bytes) -> int:
    try:
        return _number(unpacked(said).get("door", 0))
    except (*ODD, zlib.error):
        return 0


def renews(db: Any, machine: str) -> None:
    rows: list[_Report] = []
    for name, number, at, raw in db.execute("SELECT name, number, at, said FROM parts WHERE machine = ?", (machine,)):
        if door_of(raw) < DOOR:
            said, why = _known(name, raw)
            if not why:
                rows.append((machine, name, number, at, packed(said, said["made"])))
    _save_reports(db, rows, renew=True)


def doors(db: Any) -> list[tuple[str, str, int, int]]:
    rows = db.execute("SELECT machine, name, number, said FROM parts").fetchall()
    return [(machine, name, number, door_of(said)) for machine, name, number, said in rows]


def say(db: Any, machine: str, said: Mapping[str, Row], now: float, first: int = 0) -> set[str]:
    before = own(db, machine)
    rows: list[_Report] = []
    for name, one in said.items():
        number, last = before.get(name, (0, {}))
        one = plain(name, one)
        if number and {**last, "made": 0} == {**json.loads(text(one)), "made": 0}:
            continue
        number = number + 1 if number else first or int(now * 1000)
        rows.append((machine, name, number, now, packed(one, now)))
    _save_reports(db, rows)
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
    for machine, number, at, raw in db.execute(missing, (json.dumps(received),)).fetchall():
        one, why = _known(THREADS, raw)
        if why:
            continue
        roles = {key: one[key] for key in ("made", "threads", "moved", "moving", "trouble", "unread")}
        roles["number"], roles["at"] = number, at
        roles["heard"] = {}
        roles["waits"] = {"held": one["waits"].get("held", ())}
        own = one["desk"]
        targets = {
            *one["moved"].values(),
            *(to for old, to, _ in own.get("heirs", ()) if not old.startswith(desk.LED)),
        }
        changes["leaders:" + machine] = {
            "number": number,
            "at": at,
            "to": sorted(targets),
        }
        candidates = {name for name, row in one["threads"].items() if row["title"].casefold().startswith("captain")}
        roles["candidates"] = sorted(candidates)
        candidates.update(one["moved"])
        lines = [line for line in own.get("lines", ()) if line["thread"] in candidates]
        keys = {desk.key(line["thread"], line["unit"]) for line in lines}
        roles["desk"] = {
            "led": {name: by for name, by in own.get("led", {}).items() if name in candidates},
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
    try:
        raw = unpacked(said)
        return {**plain(name, raw), "made": _time(raw["made"])}, ""
    except (*ODD, zlib.error) as exc:
        return {"made": 0.0}, threads.one_line(exc, 80) or type(exc).__name__


def _read(db: Any, *names: str) -> tuple[list[Part], dict[str, dict[str, str]]]:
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
    machines: dict[str, tuple[str, float, float]]
    people: dict[Address, Row] = field(default_factory=dict[Address, Row])
    moved: dict[Address, Address] = field(default_factory=dict[Address, Address])
    heard: dict[tuple[Address, Address], float] = field(default_factory=dict[tuple[Address, Address], float])
    names: dict[str, str] = field(default_factory=dict[str, str])
    changes: dict[tuple[str, str], dict[Address, dict[str, float]]] = field(default_factory=dict[tuple[str, str], dict[Address, dict[str, float]]])
    ranges: dict[tuple[str, str], list[tuple[Address, float, int, int]]] = field(default_factory=dict[tuple[str, str], list[tuple[Address, float, int, int]]])
    offers: dict[str, Row] = field(default_factory=dict[str, Row])
    routes: dict[str, tuple[str, bool, str]] = field(default_factory=dict[str, tuple[str, bool, str]])
    pulls: dict[str, Row] = field(default_factory=dict[str, Row])
    linked: dict[str, list[list[str]]] = field(default_factory=dict[str, list[list[str]]])
    over: dict[str, float] = field(default_factory=dict[str, float])
    left: dict[str, tuple[float, float]] = field(default_factory=dict[str, tuple[float, float]])
    holds: dict[str, int] = field(default_factory=dict[str, int])
    covered: dict[str, float] = field(default_factory=dict[str, float])
    lacks: dict[str, str] = field(default_factory=dict[str, str])
    more: int = 0
    waits: dict[Address, tuple[int, float, bool, bool]] = field(default_factory=dict[Address, tuple[int, float, bool, bool]])
    full: dict[str, str] = field(default_factory=dict[str, str])
    unread: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    whose: dict[tuple[str, str], set[str]] = field(default_factory=dict[tuple[str, str], set[str]])
    odd: list[list[Any]] = field(default_factory=list[list[Any]])
    desk_gaps: dict[str, set[str]] = field(default_factory=dict[str, set[str]])

    def desk_report(self, machine: str, said: Row) -> None:
        from harness_core import desk
        from harness_core.leak.repository import OID

        if said["trouble"] or not said["desk"] or not said["readings"]:
            self.desk_gaps[machine] = {""}
            return
        failures = {
            desk.NO_DESK,
            desk.NO_STOPS,
            desk.NO_READINGS,
            desk.NO_QUEUE,
            "could not read what readers have said",
            "could not read who has stopped which threads",
            "could not note who gave the threads their work",
        }
        scoped = len(said["unread"]) == len(said["whose"])
        for problem, repo in zip_longest(said["unread"], said["whose"], fillvalue=""):
            if problem in failures:
                self.desk_gaps.setdefault(machine, set()).add(repo if scoped and OID.fullmatch(repo) and repo.strip("0") else "")

    def rejected(self, bad: Mapping[str, Row]) -> None:
        for machine, parts in bad.items():
            if parts.keys() & {THREADS, READ, READ_BEFORE}:
                self.desk_gaps.setdefault(machine, set()).add("")

    def add(self, id_: str, path: str, who: Address, places: Mapping[str, float]) -> None:
        for place, when in places.items():
            at = self.changes.setdefault((id_, path), {}).setdefault(who, {})
            at[place] = max(at.get(place, 0.0), when)

    def add_pulls(self, name: str, shift: float, all_: Row) -> None:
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
    return _world({}, parts(db))


def _by_our_clock(offer: Row, shift: float) -> Row:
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
    last, since = row["last"] + shift, row.get("asked") or row.get("began", 0)
    state = threads.stands(row["state"], since + shift if since else last, now)
    return {**row, "last": last, "state": state}


def received_offer(offer: Row, shift: float) -> Row:
    return _by_our_clock(_offer(offer), shift)


def placement(db: Any, *, connected: bool = True) -> World:
    rows = db.execute("SELECT id, name, first, heard FROM machines")
    known = World({m: (name, first, heard) for m, name, first, heard in rows})
    reports, bad = _read(db, THREADS)
    known.unread = {machine: [errors[THREADS]] for machine, errors in bad.items()}
    now = time.time()
    for part in reports:
        if part.machine in known.machines:
            known.desk_report(part.machine, part.said)
            known.offers[part.machine] = _by_our_clock(part.said["offer"], part.shift)
            known.people.update(((part.machine, who), _by_now(row, part.shift, now)) for who, row in part.said["threads"].items())
    if connected:
        from harness_core import places_linked

        places_linked.expand(db, known)
    known.rejected(bad)
    try:
        kept = neighbours_identity.kept(db, "here", "offer", "refused")
        known.rejected(kept.get("refused", {}))
    except json.JSONDecodeError, AttributeError:
        kept = neighbours_identity.kept(db, "here", "offer")
        known.desk_gaps = {machine: {""} for machine in known.machines}
    _local_projects(kept, known)
    return known


def _local_projects(kept: Row, world: World) -> None:
    here = kept.get("here", {}).get("id", "")
    if here in world.offers:
        local = kept.get("offer", {}).get("said", {})
        allowed = {(p["id"], tuple(p["repos"])) for p in local.get("projects", ())}
        offer = world.offers[here]
        projects = [p for p in offer.get("projects", ()) if (p["id"], tuple(p["repos"])) in allowed]
        world.offers[here] = {**offer, "projects": projects}


def _local(db: Any, read: neighbours_identity.Read | None = None) -> Row:
    return neighbours_identity.kept(db, "here", "offer", "ids", "repos", "refused", "odd", read=read)


def world(db: Any, here: str, *, kept: Row | None = None) -> tuple[World, Found]:
    asked = "SELECT id, name, first, heard FROM machines"
    machines = {id_: (name, a, b) for id_, name, a, b in db.execute(asked).fetchall()}
    rows, bad = _read(db)
    if kept is None:
        kept = _local(db)
    local = {f"{REPOSITORY}{digest(git)}": root for git, root in kept.get("ids", {}).items()}
    rows = [r for r in rows if r.machine != here or not r.name.startswith(REPOSITORY) or local.get(r.name) == r.said.get("id")]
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
    all_.rejected(bad)
    for machine, of in bad.items():
        why = f"{len(of)} parts of what it says cannot be read here ({[*of.values()][0]})"
        all_.unread.setdefault(machine, []).append(why)
    from harness_core import places_linked

    places_linked.expand(db, all_)
    _local_projects(kept, all_)
    return all_, found


def _world(machines: Mapping[str, tuple[str, float, float]], rows: Iterable[Part]) -> World:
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
        all_.desk_report(machine, said)
        all_.unread[machine] = [*filter(None, [said["trouble"]]), *said["unread"]]
        if said["trouble"]:
            all_.whose.setdefault((machine, said["trouble"]), set()).add("")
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
            if who not in all_.people or id_ not in all_.people[who]["repos"]:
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


def _same(by: Mapping[Address, Mapping[str, float]], here: str) -> Iterable[tuple[str, list[Address]]]:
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
    mine: float
    theirs: float
    people: int
    said: Row


type Found = dict[tuple[str, str, str], Shared]


def overlaps(all_: World, here: str) -> Found:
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
    return mine > theirs if abs(mine - theirs) > SAME_S else me < peer


def _real(all_: World, found: Found, here: str) -> dict[tuple[str, str, str], bool]:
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
    much = {(me, peer) for (me, peer), (mine, theirs) in shared.items() if mine >= SMALL * size[here, me] or theirs >= SMALL * size[address(peer)]}
    return {
        (me, peer, thing): (me, peer) in much
        for (me, peer, thing), one in found.items()
        if (me, peer) in much or peer and one.said["place"] and one.people <= FEW and not all_.people[here, me]["finished"]
    }


class _Told(NamedTuple):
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
        if not self.at:
            return int(self.at is None)
        return 2 if self.at < 0 else 3


def _one_of(lines: Sequence[_Told]) -> _Told:
    if len(lines) == 1:
        return lines[0]
    top = max(one.kind() for one in lines)
    its = [one for one in lines if one.kind() == top]

    def answer(one: _Told) -> tuple[bool, int, list[float], str]:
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
    key: tuple[str, str, str]
    times: list[float]
    last: float
    folders: tuple[str, str]
    repository: str
    path: str
    place: str


class Asked(NamedTuple):
    here: str = ""
    now: float = 0.0
    asks: Sequence[Ask] = ()


def compare(db: Any, state: Path, here: str, now: float) -> Asked:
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
    every = {(me, at, thing) for me, to, thing in found.keys() | under.keys() for at in (to, *earlier.get(to, ()))}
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
        base = max(since.get(here, now), since.get(address(peer)[0], 0.0) if peer else 0.0)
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
    said = migration_view.kept(db, "clash").get("clash", {})
    lines: dict[tuple[str, str, str], tuple[str, list[float]]] = {}
    asks: list[Ask] = []
    for key, (mine, theirs, *_) in found.items():
        me, peer, thing = key
        if not peer or address(peer)[0] != here:
            continue
        was = old.get(key, _Told(now))
        if was.settled == 1 and was.at or key not in real and all_.people[here, me]["finished"]:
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
    row = all_.people[who]
    name, _, heard = all_.machines.get(who[0], (who[0], 0.0, 0.0))
    above = all_.people.get((who[0], row["parent"]))
    return {
        **{key: row[key] for key in ("title", "state", "last", "finished", "branch")},
        **{"machine": name, "heard": heard, "parent": row["parent"] if above else ""},
        **({"parent_state": above["state"]} if above else {}),
    }


def thread_link(environment: str, thread: str) -> str:
    return f"{_LINK}{environment}/{thread}"


def listing(state: Path, ws: Path | None, now: float) -> Row:
    inside = own_changes.around(ws) if ws else []
    try:
        with neighbours.opened(state) as db:
            if not db:
                return {"machines": [], "threads": [], "trouble": ""}
            read = neighbours_identity.Read()
            kept = _local(db, read)
            here = kept.get("here", {}).get("id", "")
            all_, _ = world(db, here, kept=kept)
    except neighbours.broken() as exc:
        return {"machines": [], "threads": [], "trouble": neighbours.why(exc)}
    ids = {
        repo["id"]
        for checkout, git in inside
        if (repo := kept.get("repos", {}).get(str(git))) and kept.get("ids", {}).get(str(git)) == repo.get("id") and read.published_in(checkout, git, repo)
    }
    changes: dict[Address, dict[str, Row]] = defaultdict(dict)
    for (id_, path), by in all_.changes.items():
        for who, places in by.items():
            changes[who].setdefault(id_, {})[path] = sorted(filter(None, places))
    rows: list[Row] = []
    for who, row in all_.people.items():
        if ws and not ids & {*row["repos"]}:
            continue
        mine = {all_.names[id_]: files_ for id_, files_ in changes[who].items() if not ws or id_ in ids}
        rows.append(
            {
                **{"environment": who[0], "thread": who[1], **_about(all_, who)},
                **{key: row[key] for key in ("project", "ticket", "folder", "own")},
                **{"link": thread_link(*who), "changes": mine},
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
        if path.endswith(".py") and path.rpartition("/")[0].endswith(migration_view.FOLDERS)
    }
    if not found:
        return found
    from harness_core.migration_map import number_in

    return {*map(number_in, found)} - {""}


def holding(found: Row, ws: Path, path: str) -> list[Row]:
    folder, name = os.path.split(os.path.normpath(ws.resolve() / path))
    at = os.path.join(os.path.realpath(folder), name)
    inside = [(checkout.name, threads.one_line(os.path.relpath(at, checkout), 400)) for checkout, _ in own_changes.around(ws)]
    inside = [(name, inner) for name, inner in inside if not inner.startswith("..")]
    name, inner = min(inside, key=lambda one: len(one[1]), default=("", ""))
    return [
        {**row, "places": files_[inner]}
        for row in found["threads"]
        for repo, files_ in row["changes"].items()
        if inner in files_ and (repo == name or len(inside) == 1)
    ]


def lines_of(found: Row, now: float) -> list[str]:
    out = [found["trouble"]] if found["trouble"] else []
    for machine in found["machines"]:
        rows = [row for row in found["threads"] if row["environment"] == machine["id"]]
        out += neighbours.named([(machine["name"], machine["heard"], len(rows))], now)
        out += [f"  {why}" for why in machine["unread"]]
        for row in rows:
            files_ = [path for paths_ in row["changes"].values() for path in paths_]
            contact = ""
            if row.get("source") == "windows":
                contact = f"Windows T3 · {row['project']} ({row['project_id']}) · {row['link']}"
            elif not row["finished"]:
                contact = neighbours.send(row["environment"], row["thread"], row["state"])
            said = [
                neighbours.state_of(row, now),
                f"{len(files_)} files" if files_ else "",
                f"migrations {', '.join(row['migrations'])}" if row["migrations"] else "",
                contact,
            ]
            out.append(f"  * {neighbours.called(row)} · " + " · ".join(filter(None, said)))
    return out
