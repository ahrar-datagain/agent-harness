import json
import math
import re
import sqlite3
import time
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    migration_view,
    neighbours,
    neighbours_list,
    paths,
    receipts,
    t3_runs,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row

KEY: Final = threads.TICKET
PAGES: Final = 10
STEPS: Final = 40
_LETTERS: Final = 400
ORDER: Final = ".lane/ORDER.md"
ORDER_LETTERS: Final = 8000
_HEAD: Final = 3000
_FEW: Final = 1000
_BEGINS: Final = 1500
_T3_OWN: Final = re.compile(r"^\s*<t3_code_instructions>.*?</t3_code_instructions>\s*", re.S)
_MANY: Final = 2000
_KEPT_S: Final = 60 * 86_400
_KEYS: Final = "\tkeys"
_PAGES: Final = "\tpages"
_WALKS: Final = "\twalks"
_CONFLICTS: Final = "\twalk_conflicts"
_COMMITS: Final = "\tcommits"
_LINK: Final = 500
_ALONE: Final = r"(?!\s*(?:,|/|\.\.|…|–|-|and\b|or\b|to\b)\s*(?:and\s+|or\s+)?(?:[A-Z][A-Z0-9]+-)?\d)"
_ONE: Final = re.compile(rf"{KEY.pattern}{_ALONE}")
_FORM: Final = re.compile(rf"\bticket[:\s]+[`*\[(]*({KEY.pattern})", re.I)
_THREAD_LINK: Final = re.compile(r"\[[^\]\n]+\]\(t3-thread://[^)\s]+\)")
_REPORT_TO: Final = re.compile(r"\breport(?:s|ing)? (?:directly )?to\b", re.I)
_CLAUSES: Final = re.compile(r"\n+|(?<=[.!?”])\s+")
_LABEL: Final = re.compile(rf"^(?:(?:ticket|unit|assignment|task)[:\s]+)?\W*{KEY.pattern}", re.I)
_ITEM: Final = re.compile(rf"({KEY.pattern})\s+#\d+\b")
_ASSIGNED: Final = re.compile(
    r"^(?:your (?:(?:bounded|new|current|only) )*(?:work|assignment|ticket|task|unit)(?: is\b|:)"
    r"|you (?:are (?:[\w-]+ )*writer|own|are assigned|work on)\b"
    r"|(?:please )?(?:work on|fix|take|implement|build|handle)\b)",
    re.I,
)
_EXCLUDED: Final = re.compile(r"^(?:(?:do not|don['’]t|never) (?:work on|start|take|touch)|leave|exclude)\b", re.I)
_CONTEXT: Final = re.compile(r"""^(?:["'“‘>]|(?:if|when|once|unless|status|example)\b)""", re.I)
_ROLE: Final = re.compile(r"^(?:I|we|you)\b.*\b(?:captain|lead|team|supervisor)\b", re.I)
_ASIDE: Final = re.compile(
    r"\b(?:do not|don['’]t|never|not|leave|exclude|consult|see|refer to|for context|instead of|earlier ticket|previous(?:ly)?|closed ticket)\b", re.I
)
_REFUSAL: Final = re.compile(r"\b(?:leave (?:it|this|that) alone|(?:do not|don['’]t|never) (?:work on|start|take|touch) (?:it|this|that))\b", re.I)
_COUNT: Final = re.compile(r"^\s*(?:,|[-–—])\s*(?:\d{4}-\d\d-\d\d\b|\d+\s+(?:files?|items?|steps?|tests?|days?|changes?|checks?|issues?|tasks?)\b)", re.I)
_FILE: Final = re.compile(
    r"\border\b[^\n]{0,80}?((?:~|/)[^\s`'\"()<>]+\.md)\b|((?:~|/)[^\s`'\"()<>]+\.md)[^\n]{0,20}\bis your order\b",
    re.I,
)
_BEGINS_WITH: Final = re.compile(rf"\W*({KEY.pattern}){_ALONE}")
_BOX: Final = re.compile(r"\[([ xX])\]\s+(.+?)(?=\s*(?:[·|;]|\s-)?\s*\[[ xX]\]\s|\s*$)")
_BOXES: Final = re.compile(r"^\s*(?:[-*+]|\d+[.)])?\s*\[[ xX]\]\s")
_RECORDS: Final = (".lane/PIECE.md", "PIECE.md")

_T3: Final = "orchestration_v2_projection_messages"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {_T3: dict.fromkeys(("message_id", "thread_id", "role", "updated_at", "payload_json"), "TEXT")}
_INDEXES: Final = {_T3 + "_latest_user_idx": ("thread_id", "updated_at", "message_id")}
_AFTER: Final = f"""
    FROM {_T3} INDEXED BY {_T3}_latest_user_idx
    WHERE thread_id = json_extract(j.value, '$[0]') AND role = 'user'
      AND (updated_at, message_id) > (json_extract(j.value, '$[1]'), json_extract(j.value, '$[2]'))
    ORDER BY updated_at, message_id
"""
_WAITING: Final = f"""
    SELECT j.value, EXISTS (SELECT 1 {_AFTER}),
        (SELECT count(message_id) FROM (
            SELECT message_id FROM {_T3} INDEXED BY {_T3}_latest_user_idx
            WHERE thread_id = json_extract(j.value, '$[0]') AND role = 'user'
              AND (updated_at, message_id) > (json_extract(j.value, '$[3]'), json_extract(j.value, '$[4]'))
              AND (updated_at, message_id) <= (json_extract(j.value, '$[6]'), json_extract(j.value, '$[7]'))
            LIMIT {2 * _MANY + 1}
        )),
        NOT EXISTS (
            SELECT 1 FROM json_each(json_extract(j.value, '$[5]')) check_id
            WHERE NOT EXISTS (SELECT 1 FROM {_T3} m WHERE m.message_id = check_id.value AND m.thread_id = json_extract(j.value, '$[0]') AND m.role = 'user')
        )
    FROM json_each(?) j
"""
_NEW: Final = f"""
    SELECT m.thread_id, m.updated_at, m.message_id, CASE WHEN json_valid(m.payload_json) THEN json_extract(m.payload_json, '$.text') END
    FROM json_each(?1) j CROSS JOIN {_T3} m
    WHERE m.message_id IN (SELECT message_id {_AFTER} LIMIT ?2)
    ORDER BY m.thread_id, m.updated_at, m.message_id
"""
_AHEAD: Final = f"""
    SELECT json_extract(j.value, '$[0]'),
        (SELECT json_array(count(message_id) OVER (), updated_at, message_id)
           FROM (SELECT updated_at, message_id {_AFTER} LIMIT ?2)
          ORDER BY updated_at DESC, message_id DESC LIMIT 1)
    FROM json_each(?1) j
"""


class _Message(NamedTuple):
    at: str
    id: str
    text: str | None

    def when(self) -> float:
        return threads._seconds(self.at)  # pyright: ignore[reportPrivateUsage]


class Of(NamedTuple):
    ticket: str
    since: float
    helps: bool


def store(state: Path) -> Path:
    return state / "tickets" / "of.sqlite3"


def _all(state: Path) -> Row:
    with migration_view.opened(store(state), 0.25) as db:
        ask = "SELECT name, said FROM kept WHERE json_valid(said) AND json_type(said) = 'object'"
        rows = db.execute(ask).fetchall() if db else []
    its: Row = {name: json.loads(said) for name, said in rows}
    return {name: one for name, one in its.items() if not one.get("ticket") or KEY.fullmatch(one["ticket"])}


def _ours(found: Iterable[str], keys: Collection[str]) -> list[str]:
    return list(dict.fromkeys(one for one in (x.upper() for x in found) if KEY.fullmatch(one) and one.rpartition("-")[0] in keys))


def heading(text: str, keys: Collection[str]) -> str:
    line = next((line for line in text.splitlines() if line.strip()), "")
    return next(iter(_ours(KEY.findall(line[:_LETTERS]), keys)), "")


def given(text: str, keys: Collection[str]) -> str:
    return _opening(text, keys, assigned=True) or ""


def _opening(text: str, keys: Collection[str], *, assigned: bool = False, title: str = "") -> str | None:
    top = text[:_FEW]
    if (file := _FILE.search(top)) and (body := _read(file[1] or file[2])):
        top = body
    top = _THREAD_LINK.sub("", top).strip()
    if (header := _FORM.match(top)) and top[header.end() :].lstrip().startswith("·"):
        return next(iter(_ours([header[1]], keys)), "")
    orders: set[str] = set()
    excluded: set[str] = set()
    items: set[str] = set()
    alternatives = False
    for i, part in enumerate(_CLAUSES.split(top)):
        line = _REPORT_TO.split(part, 1)[0].strip()
        if form := _FORM.search(line):
            line = line[: form.start(1)] + form[1].upper() + line[form.end(1) :]
        if not KEY.search(line):
            continue
        if re.match(r"^(?:or|and|alternatively)\b", line, re.I) and orders:
            return ""
        if _EXCLUDED.match(line):
            excluded.update(KEY.findall(line))
            continue
        if _CONTEXT.match(line):
            continue
        if _ASSIGNED.match(line) or _LABEL.match(line) or assigned and not i and not _ROLE.match(line):
            orders.add(_only(line, keys))
        elif not _ASIDE.search(line):
            listed = _ITEM.findall(line)
            if len(listed) > 1 and re.search(r"\bor\b|/", line, re.I):
                alternatives = True
            items.update(listed)
    if orders:
        return orders.pop() if len(orders) == 1 and orders.isdisjoint(excluded) else ""
    if len(items) > 1:
        return title if not alternatives and title in items and title not in excluded else ""
    return "" if excluded and (not title or title in excluded) else None


def _context_only(last: Row, at: float, text: str) -> bool:
    key = last.get("ticket", "")
    if not key or last.get("since") != at or last.get("order") != key or last.get("new"):
        return False
    if any(last.get(place) == key for place in ("title", "record", "branch", "commit")):
        return False
    top = text[:_FEW]
    if key not in KEY.findall(top):
        return False
    for part in _CLAUSES.split(_THREAD_LINK.sub("", top)):
        line = _REPORT_TO.split(part, 1)[0].strip()
        if key in KEY.findall(line) and not (_CONTEXT.match(line) or _ROLE.match(line)):
            return False
    return True


def _only(text: str, keys: Collection[str]) -> str:
    if aside := _ASIDE.search(text):
        rest, text = text[aside.start() :], text[: aside.start()]
        if _REFUSAL.match(rest) or rest.lower().startswith("for context") or set(KEY.findall(rest)).intersection(KEY.findall(text)):
            return ""
    found = set(KEY.findall(text))
    if len(found) != 1:
        return ""
    key = found.pop()
    if key.rpartition("-")[0] not in keys:
        return ""
    tail = text.partition(key)[2]
    status = re.search(rf"\bfix\s*\({KEY.pattern}\s+-\s+[45]\d\d\)", text, re.I)
    return key if _ONE.search(text) or _COUNT.match(tail) or status else ""


def _read(name: str) -> str:
    with suppress(OSError, ValueError, RuntimeError):
        file = Path(name).expanduser().resolve()
        if file.is_relative_to(paths.resolve().home) and file.is_file():
            with file.open(encoding="utf-8", errors="replace") as lines:
                return lines.read(_HEAD)
    return ""


def steps(text: str) -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    open_ = False
    for line in text.splitlines():
        if _BOXES.match(line):
            found += [(said.strip(" -·*"), box != " ") for box, said in _BOX.findall(line)]
            open_ = True
        elif open_ and line.startswith("  ") and line.strip() and found:
            said, done = found[-1]
            found[-1] = (f"{said} {line.strip()}", done)
        else:
            open_ = False
    return [(threads.one_line(said, _LETTERS), done) for said, done in found if said][:STEPS]


def _record(thread: threads.Thread) -> tuple[str, float]:
    for name in _RECORDS if thread.folder else ():
        with suppress(OSError, ValueError):
            file = Path(thread.folder) / name
            when = file.stat().st_mtime
            with file.open(encoding="utf-8", errors="replace") as lines:
                return lines.read(1 << 18), when
    return "", 0.0


def written(thread: threads.Thread) -> str:
    if not thread.id.startswith(desk.MADE) or not thread.folder or thread.state != "completed":
        return ""
    with suppress(OSError):
        with (Path(thread.folder) / ORDER).open(encoding="utf-8", errors="replace") as lines:
            return lines.read(ORDER_LETTERS).strip()
    return ""


def _speaks(
    thread: threads.Thread,
    last: Row,
    orders: list[tuple[float, str]],
    commit: tuple[str, float],
    record: tuple[str, float],
    keys: Collection[str],
    now: float,
    *,
    complete: bool = True,
    identities: Sequence[str] = (),
) -> Row:
    from harness_core import packet

    first = not last.get("cursor") and "on" not in last
    said: Row = {
        "title": _only(thread.title[:_LETTERS], keys),
        "record": _only(record[0].lstrip().partition("\n")[0][:_LETTERS], keys),
        "commit": next(iter(_ours([commit[0]], keys)), ""),
        "branch": "",
        "order": last.get("order", ""),
        "new": last.get("new", 0.0),
        "order_id": last.get("order_id", ""),
        "issued": last.get("issued", 0.0),
    }
    named = _ours(re.findall(r"(?<![a-z0-9])[a-z][a-z0-9]{1,15}-\d{1,6}(?![a-z0-9])", thread.branch, re.I), keys)
    said["branch"] = named[0] if len(named) == 1 else ""
    changes: dict[float, str] = {at: key for key, at in last.get("on", ())}
    if first and orders:
        at, text = orders[0]
        text = _T3_OWN.sub("", text)
        instruction = packet.ticket_order(text[:_BEGINS], keys)
        order = instruction
        if order is None and not packet.gives_piece(text[:_BEGINS]):
            order = _opening(text, keys, title=said["title"])
        if order is None and _context_only(last, at, text):
            order = ""
        said["order"] = order or ""
        if instruction is not None or order == "":
            said["new"] = at
        if order is not None:
            said["issued"], said["order_id"] = at, identities[0] if identities else ""
        initial = order or last.get("ticket") or said["title"] or said["record"] or said["branch"]
        if order == "":
            changes[at] = ""
        elif initial:
            began = last.get("since") if not said["order"] and last.get("ticket") else at
            changes[began or at] = initial
    for i, (when, whole) in enumerate(orders):
        if first and not i:
            continue
        message = identities[i] if identities else ""
        text = _T3_OWN.sub("", whole)[:_BEGINS]
        key = packet.ticket_order(text, keys)
        if key is None:
            if not message or message != said["order_id"] or when <= said["issued"]:
                continue
            key = _opening(text, keys, title=said["title"]) or ""
        changes[when] = key if changes.get(when, key) == key else ""
        if when >= said["issued"]:
            said.update(order=changes[when], new=when, order_id=message, issued=when)
    if complete:
        if not first and not said["new"] and not said["order"]:
            for place, when in (("branch", now), ("title", now), ("record", record[1])):
                if said[place] and said[place] != last.get(place) and when >= last.get("since", 0):
                    changes[when] = said[place]
                    break
        if said["commit"] and commit[1] >= max(changes, default=0) and (first or said["commit"] != last.get("commit")):
            changes.setdefault(commit[1], said["commit"])
    else:
        for place in ("branch", "title", "record", "commit"):
            said[place] = last.get(place, said[place])
    on: list[list[Any]] = []
    for at, key in sorted(changes.items()):
        if at and (not on or on[-1][0] != key):
            on.append([key, at])
    expired = sum(at < now - _KEPT_S for _, at in on)
    on = on[max(0, expired - 1) :]
    ticket, since = on[-1] if on else ("", last.get("since") or (orders[0][0] if orders else thread.last or now))
    return {**said, "ticket": ticket, "since": since, "on": on}


def _orders(ids: Mapping[str, Row]) -> tuple[dict[str, list[_Message]], int, Row]:
    if not ids:
        return {}, _MANY, {}
    starts: list[list[Any]] = []
    for thread, last in ids.items():
        cursor = last.get("cursor", ("", ""))
        check = last.get("check", ("", ""))
        through = last.get("through", cursor)
        expected = [name for name in (cursor[1], last.get("next"), last.get("order_id"), through[1]) if name]
        starts.append([thread, *cursor, *check, expected, *through])
    with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=("json_extract", "json_valid", "count", "json_array")) as db:
        waiting: list[list[str]] = []
        found: dict[str, list[_Message]] = {}
        for raw, more, count, intact in db.execute(_WAITING, (json.dumps(starts),)):
            thread, at, name, begin, first, *_ = json.loads(raw)
            prior = ids[thread].get("count", 0)
            if not intact or count < prior and (not more or ids[thread].get("partial")):
                continue
            if count > prior or more:
                waiting.append([thread, begin, first] if count > prior else [thread, at, name])
            if at or more:
                found[thread] = []
        size = max(1, _MANY // max(1, len(waiting)))
        for thread, at, name, text in db.execute(_NEW, (json.dumps(waiting), size + 1)):
            found[thread].append(_Message(at, name, text))
        pending = [[thread, page[size - 1].at, page[size - 1].id] for thread, page in found.items() if len(page) > size]
        ahead: Row = {thread: json.loads(raw) for thread, raw in db.execute(_AHEAD, (json.dumps(pending), size))} if pending else {}
    return found, size, ahead


def everywhere(config: paths.HarnessPaths, open_: Collection[threads.Thread], heard: Collection[str], now: float) -> Row:
    known = _all(config.state)
    own: list[str] = known.get(_KEYS, {}).get("keys", [])
    keys = {*own, *heard}
    pages = {"pages": known.get(_PAGES, {}), "walks": known.get(_WALKS, {})}
    if pages["walks"]:
        _, builds = _observations(config.state, known)
        for versions in pages["walks"].values():
            for version, page in versions.items():
                runs = builds.get((page["site_id"], version), {})
                page["ran"] = sorted([repo, oid] for repo, ids in runs.items() for oid in ids)
    if not keys:
        return pages if pages["walks"] else {}
    history: Row = {}
    current, unavailable = _scan(config.state, known, open_, keys, now, history)
    said: Row = {
        "threads": current,
        "history": history,
        "keys": own,
        **pages,
        "orders": {one.id: text for one in open_ if (text := written(one))},
    }
    if unavailable:
        said["unavailable"] = True
    with suppress(HarnessError, sqlite3.Error, OSError):
        said["rests"] = {id_: rest._asdict() for id_, rest in threads.rests([one.id for one in open_]).items()}
    return said


def _page(
    one: threads.Thread,
    last: Row,
    page: list[_Message] | None,
    size: int,
    commit: tuple[str, float],
    record: tuple[str, float],
    keys: Collection[str],
    now: float,
) -> Row:
    batch = page[:size] if page else []
    if page is None or any(not item.when() or not isinstance(item.text, str) for item in batch):
        return {**last, "missing": True, "ticket": ""} if last else {}
    cursor = last.get("cursor", ["", ""])
    ordered = sorted(batch, key=_Message.when)
    orders = [(item.when(), item.text or "") for item in ordered]
    row = _speaks(one, last, orders, commit, record, keys, now, complete=len(page) <= size, identities=[item.id for item in ordered])
    if batch:
        second = batch[-1].at[:19]
        check = cursor if cursor[0][:19] == second else [second, ""]
        if (batch[0].at, batch[0].id) <= tuple(cursor):
            check = last["check"] if cursor[0][:19] == second else [second, ""]
        count = sum(item.at[:19] == second for item in batch)
        cursor = [batch[-1].at, batch[-1].id]
        row.update(check=check, count=count)
    else:
        row.update(check=last["check"], count=last["count"])
    row.update(cursor=cursor, until=cursor[0])
    if len(page) > size:
        after = page[size]
        at = batch[-1].when()
        row["partial"] = after.when() if 0 < after.when() <= at else math.nextafter(at, math.inf)
        row["ticket"] = ""
        row["next"] = after.id
    return row


def look(config: paths.HarnessPaths, open_: Collection[threads.Thread], keys: Collection[str], now: float, *, history: Row | None = None) -> Row:
    return _scan(config.state, _all(config.state), open_, keys, now, history)[0]


def _scan(state: Path, kept: Row, open_: Collection[threads.Thread], keys: Collection[str], now: float, history: Row | None) -> tuple[Row, bool]:
    commits = kept.get(_COMMITS, {})
    unavailable = False
    try:
        orders, size, ahead = _orders({one.id: kept.get(one.id, {}) for one in open_})
    except HarnessError, sqlite3.Error, OSError:
        orders, size, ahead = {}, 0, {}
        unavailable = True
    said: Row = {}
    changed: Row = {}
    for one in open_:
        last: Row = kept.get(one.id, {})
        if not last and not orders.get(one.id):
            continue
        record = _record(one)
        row = _page(one, last, orders.get(one.id), size, tuple(commits.get(one.id, ("", 0.0))), record, keys, now)
        if history is not None and not unavailable and (not row or row.get("missing")):
            history[one.id] = {}
        if not row:
            continue
        if one.id in ahead and not row.get("missing"):
            count, at, name = ahead[one.id]
            row["through"] = [at, name]
            row["count"] += count
        row.pop("at", None)
        row["parent"] = one.parent
        if row != {k: v for k, v in last.items() if k != "at"}:
            kept[one.id] = changed[one.id] = {**row, "at": now}
        fits = row["ticket"] and row["record"] in ("", row["ticket"]) and record[1] >= row["since"]
        said[one.id] = {"steps": steps(record[0]) if fits else []}
    for id_ in said:
        found = _of(kept, id_)
        said[id_] = {"ticket": found.ticket, "since": found.since, "helps": found.helps, "steps": [] if found.helps else said[id_]["steps"]}
    old: list[str] = []
    for id_, row in kept.items():
        if id_.startswith("\t"):
            continue
        if id_ not in said:
            if now - row.get("at", now) > _KEPT_S:
                old.append(id_)
                continue
            if not row.get("partial") and (not row.get("on") or row["on"][-1][0]):
                continue
        if history is not None and (not row.get("missing") or row.get("partial")):
            on = row.get("on", [])
            if end := row.get("partial"):
                on = [[key, at] for key, at in on if at < end] + [["", end]]
            if on:
                history[id_] = {"on": on, "direct": row.get("issued", 0), "partial": bool(end)}
    if changed or old:
        with migration_view.writing(state, store(state)) as db:
            db.execute(
                """INSERT INTO kept(name, at, said) SELECT value ->> 0, ?, value -> 1 FROM json_each(?) WHERE true
                   ON CONFLICT(name) DO UPDATE SET at = excluded.at, said = excluded.said WHERE kept.at <= excluded.at""",
                (now, json.dumps([*changed.items()])),
            )
            db.execute("DELETE FROM kept WHERE name IN (SELECT value FROM json_each(?)) AND at < ?", (json.dumps(old), now - _KEPT_S))
    return {id_: one for id_, one in said.items() if one["ticket"]}, unavailable


def knows(state: Path, keys: Collection[str], now: float) -> None:
    with migration_view.writing(state, store(state)) as db:
        neighbours_list.keep_all(db, now, {_KEYS: {"keys": sorted(keys)}})


def of_hand(state: Path, thread: str, unit: str, title: str, keys: Collection[str]) -> str:
    begins, its = _BEGINS_WITH.match(title), of(state, thread)
    said = (begins[1] if begins else "", _only(unit, keys), _only(title, keys), "" if its.helps else its.ticket)
    return next(iter(_ours(said, keys)), "")


def handed(state: Path, thread: str, title: str, now: float) -> None:
    if not (named := _BEGINS_WITH.match(title)):
        return
    with migration_view.writing(state, store(state)) as db:
        row = db.execute("SELECT said FROM kept WHERE name = ?", (_COMMITS,)).fetchone()
        before: Row = json.loads(row[0]) if row else {}
        its = {who: one for who, one in before.items() if now - one[1] < _KEPT_S}
        neighbours_list.keep_all(db, now, {_COMMITS: {**its, thread: [named[1], now]}})


def walk_id(ticket: str, site: str, outcome: str, first: str = "") -> str:
    name = f"harness ticket\n{ticket}\n{site}\n{outcome}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name + (f"\n{first}" if first else "")))


def walk_pin(
    ticket: str,
    site: str,
    version: str,
    outcome: str,
    at: int,
    when: float,
    first: str = "",
    *,
    published_at: float | None = None,
) -> Row:
    named = datetime.fromtimestamp(when, UTC)
    purpose = f"Walk for {ticket} at ticket version {at}, named {named:%Y-%m-%d %H:%M:%S.%f} UTC."
    if published_at is not None:
        stamp = datetime.fromtimestamp(published_at, UTC).replace(tzinfo=None)
        purpose += f" Page published {stamp} UTC."
    return dict(
        id=walk_id(ticket, site, outcome, first),
        site_id=site,
        version_id=version,
        path="index.html",
        work_id=outcome,
        purpose=purpose,
    )


def _told(state: Path) -> list[tuple[float, Row]]:
    with neighbours.opened(state) as db:
        parts = neighbours_list.parts(db, neighbours_list.THREADS) if db else []
    return [(p.shift, p.said.get("tickets", {})) for p in parts]


type _Pins = dict[tuple[str, str, str], tuple[float, str, str]]
type _Builds = dict[tuple[str, str], dict[str, set[str]]]


def _observations(state: Path, known: Row) -> tuple[_Pins, _Builds]:
    builds: _Builds = {}
    pins: _Pins = {}
    active: set[tuple[str, str]] = set()
    local = {"walks": known.get(_WALKS, {})}
    for shift, said in [(0.0, local), *_told(state)]:
        for ticket, versions in said.get("walks", {}).items():
            for version, page in versions.items():
                key = page["site_id"], version
                if page["shows"]:
                    active.add(key)
                for outcome, (_, _, when) in page["shows"].items():
                    pin = ticket, outcome, page["site_id"]
                    first = page.get("pins", {}).get(outcome, "")
                    last = pins.get(pin)
                    if not last or when + shift > last[0]:
                        pins[pin] = when + shift, first, version
                    elif when + shift == last[0] and (first, version) != last[1:]:
                        pins[pin] = last[0], first, ""
                for repo, commit in page["ran"]:
                    builds.setdefault(key, {}).setdefault(repo, set()).add(commit)
    before = {tuple(row) for row in known.get(_CONFLICTS, {}).get("ran", ())}
    for site, version, repo, oid in before:
        if (site, version) in active:
            builds.setdefault((site, version), {}).setdefault(repo, set()).add(oid)
    conflicts = {(site, version, repo, oid) for site, version in active for repo, ids in builds.get((site, version), {}).items() if len(ids) > 1 for oid in ids}
    if conflicts != before:
        with migration_view.writing(state, store(state)) as db:
            last = migration_view.kept(db, _CONFLICTS).get(_CONFLICTS, {})
            added = {tuple(row) for row in last.get("ran", ())} - before
            neighbours_list.keep_all(db, time.time(), {_CONFLICTS: {"ran": sorted(conflicts | added)}})
    return pins, builds


def walk_runs(state: Path) -> dict[tuple[str, str, str, str, str], set[str]]:
    pins, builds = _observations(state, _all(state))
    return {
        (ticket, outcome, walk_id(ticket, site, outcome, first), version, repo): ids
        for (ticket, outcome, site), (_, first, version) in pins.items()
        if version
        for repo, ids in builds.get((site, version), {"": set[str]()}).items()
    }


def published(state: Path, thread: str, link: str, now: float, proof: Row | None = None) -> set[str]:
    proof = proof or {}
    if proof and (proof["state"] != "proven" or proof["link"] != link):
        raise ValueError("Only a proven walk can be noted for the ticket.")
    kept = _all(state)
    shows: dict[str, dict[str, Row]] = {}
    for one in proof.get("shows", []):
        shows.setdefault(one["ticket"], {})[one["outcome"]] = one
    tickets = set(shows) or {_of(kept, thread).ticket} - {""}
    with migration_view.writing(state, store(state)) as db:
        rows = db.execute("SELECT name, said FROM kept WHERE name IN (?, ?)", (_PAGES, _WALKS))
        saved = {name: json.loads(said) for name, said in rows}
        before: Row = saved.get(_PAGES, {})
        pages = {key: its for key, its in before.items() if now - its[-1][1] < _KEPT_S}
        walks: Row = saved.get(_WALKS, {})
        same: dict[str, Row] = {}
        if proof:
            same = {key: prior for key, versions in walks.items() if (prior := versions.get(proof["version_id"])) and prior["site_id"] == proof["site_id"]}
            if not shows:
                tickets = {key for key, prior in same.items() if prior["shows"]} or tickets
        if not tickets and not same:
            return set()
        for ticket in tickets:
            if ticket in same:
                pages.setdefault(ticket, [[link, same[ticket]["at"]]])
            else:
                its = [one for one in pages.get(ticket, []) if one[0] != link]
                pages[ticket] = [*its, [link, now]][-PAGES:]
            if proof:
                versions = walks.setdefault(ticket, {})
                if proof["version_id"] in versions and ticket not in same:
                    raise ValueError("Two sites claim the same page version on this ticket.")
                page = versions.setdefault(proof["version_id"], {"at": now, "shows": {}, "ran": []})
                page.update(link=link, site_id=proof["site_id"], named=bool(shows or page["shows"]))
                if proof.get("published_at") is not None:
                    page["published_at"] = proof["published_at"]
                same[ticket] = page
                named = shows.get(ticket, {})
                for outcome, one in named.items():
                    page["shows"][outcome] = [one["version"], one["words"], now]
                    if first := one.get("pin_version"):
                        page.setdefault("pins", {})[outcome] = first
                for old in versions.values():
                    if old is not page and old["site_id"] == page["site_id"]:
                        old["shows"] = {i: s for i, s in old["shows"].items() if i not in named}
                        if "pins" in old:
                            old["pins"] = {i: p for i, p in old["pins"].items() if i in old["shows"]}
                recent = dict(pages[ticket])
                walks[ticket] = {v: p for v, p in versions.items() if p["shows"] or (not p["named"] and p["at"] == recent.get(p["link"]))}
        if same:
            receipts.share_walk_builds(same.values(), proof.get("ran", ()))
        neighbours_list.keep_all(db, now, {_PAGES: pages, _WALKS: walks})
    if not shows:
        return set()
    known = {one.get("ticket") for one in kept.values()}
    if tickets - known:
        known.update(one["ticket"] for _, said in _told(state) for one in said.get("threads", {}).values() if not one["helps"])
    return tickets - known


def _of(kept: Row, thread: str) -> Of:
    seen: set[str] = set()
    who = thread
    while who and who not in seen and (row := kept.get(who)):
        seen.add(who)
        if row.get("partial") or row.get("missing"):
            break
        if row.get("ticket"):
            return Of(row["ticket"], float(row["since"]), who != thread)
        if row.get("new"):
            break
        who = row.get("parent", "")
    return Of("", 0.0, False)


def of(state: Path, thread: str) -> Of:
    try:
        return _of(_all(state), thread)
    except sqlite3.Error, OSError, HarnessError, ValueError, TypeError:
        return Of("", 0.0, False)


def _lines(said: object) -> str:
    return "".join(one for one in str(said)[:ORDER_LETTERS] if one == "\n" or one.isprintable())


def _history(said: Any, id_: Any, time_: Any) -> Row:
    found: Row = {}
    if not isinstance(said, Mapping):
        return found
    for name, row in cast(Row, said).items():
        with suppress(ValueError, TypeError, KeyError, AttributeError):
            thread = id_(name)
            found[thread] = {}
            on = [[key, time_(at)] for key, at in row["on"]]
            if not on or any(not at or key != "" and not KEY.fullmatch(key) for key, at in on):
                continue
            if any(left[1] >= right[1] for left, right in pairwise(on)):
                continue
            if not isinstance(row.get("partial", False), bool) or row.get("partial") and on[-1][0]:
                continue
            found[thread] = {"on": on, "direct": time_(row.get("direct", 0)), "partial": row.get("partial") is True}
    return found


def _assignment(one: Row, text: Any, time_: Any) -> Row:
    key, helps, given_steps = one["ticket"], one["helps"], one["steps"]
    if (key != "" and not KEY.fullmatch(key)) or not isinstance(helps, bool) or not isinstance(given_steps, list | tuple):
        raise ValueError("invalid ticket assignment")
    checked: list[list[Any]] = []
    for step, done in cast(Sequence[Any], given_steps)[:STEPS]:
        if not isinstance(step, str) or not isinstance(done, bool):
            raise ValueError("invalid ticket step")
        checked.append([text(_LETTERS)(step), done])
    return {"ticket": key, "since": time_(one["since"]), "helps": helps, "steps": checked}


def plain(said: Any, text: Any, id_: Any, time_: Any) -> Row:
    history = _history(said.get("history"), id_, time_)
    current: Row = {}
    for name, one in said.get("threads", {}).items():
        thread = id_(name)
        if thread in history and not history[thread]:
            continue
        try:
            current[thread] = _assignment(one, text, time_)
        except neighbours_list.ODD:
            history[thread] = {}
    return {
        **({"unavailable": True} if said.get("unavailable") is True else {}),
        "history": history,
        "threads": current,
        "keys": [text(30)(key) for key in said.get("keys", [])],
        "pages": {text(30)(key): [[text(_LINK)(link), time_(at)] for link, at in its[-PAGES:]] for key, its in said.get("pages", {}).items()},
        "walks": {
            id_(key): {
                id_(version): {
                    "link": text(_LINK)(p["link"]),
                    "site_id": id_(p["site_id"]),
                    "at": time_(p["at"]),
                    "named": bool(p["named"]),
                    "published_at": time_(p["published_at"]) if p.get("published_at") is not None else None,
                    "shows": {id_(i): [int(v), id_(words), time_(at)] for i, (v, words, at) in p["shows"].items()},
                    "pins": {id_(i): id_(first) for i, first in p.get("pins", {}).items() if i in p["shows"]},
                    "ran": [[id_(repo), id_(oid)] for repo, oid in p["ran"] if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)],
                }
                for version, p in versions.items()
            }
            for key, versions in said.get("walks", {}).items()
        },
        "orders": {id_(thread): _lines(order) for thread, order in said.get("orders", {}).items()},
        "rests": {
            id_(thread): {
                "at": time_(one["at"]),
                "by": "\t".join(map(id_, one["by"].split("\t"))) if one["by"] else "",
                "why": text(_LETTERS)(one["why"]),
                "until": time_(one["until"]),
            }
            for thread, one in said.get("rests", {}).items()
        },
    }
