from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import files, screen
from harness_core.bench import store
from harness_core.errors import HarnessError

type Row = dict[str, Any]
_DAY: Final = 86_400
_AGE: Final = store.DAYS * _DAY
_PART: Final = "bench-wording"


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _book(state: Path) -> Row:
    book = files.read_state(state / "bench/wording.json", default={"waiting": {}, "closed": {}}, base=state)
    if not isinstance(book, dict) or not isinstance(book.get("waiting"), dict) or not isinstance(book.get("closed"), dict):
        raise HarnessError("state_file_invalid")
    return book


def require_lead(state: Path) -> None:
    from harness_core import paths, shared, threads, who_hears

    config = paths.resolve()
    place = shared.place(config)
    if state != config.state or (place and not place.here) or not (lead := who_hears.leads_part(state, "")) or lead[0] != threads.machine():
        raise HarnessError("bench_not_here")


@contextmanager
def _writing(state: Path) -> Generator[Row]:
    path = store.folder(state) / "wording.json"
    with files.exclusive_lock(path.with_suffix(".lock")):
        book = _book(state)
        before = json.dumps(book)
        yield book
        if (after := json.dumps(book)) != before:
            files.atomic_write(path, after.encode())


def _largest(db: sqlite3.Connection, now: float) -> tuple[str, set[str]]:
    from harness_core.bench import labels

    counts, origins = Counter[str](), defaultdict[str, set[str]](set)
    rows = db.execute(
        "SELECT about, project, count(*) FROM moments WHERE kind = 'A' AND at BETWEEN ? AND ? GROUP BY about, project",
        (now - _AGE, now),
    )
    for topic, project, count in rows:
        if topic in labels.ABOUT and project.strip() and project != "no project":
            counts[topic] += count
            origins[topic].add(project)
    _, topic = max(((n, k) for k, n in counts.items() if len(origins[k]) >= 2), default=(0, ""))
    return topic, origins[topic]


class Nomination(NamedTuple):
    pair: tuple[str, str]
    about: str
    origins: str
    setup: str
    second: bool

    @property
    def key(self) -> str:
        return _digest(self.pair)

    @property
    def id(self) -> str:
        return f"wording.{self.key}.{1 + self.second}"

    def check(self, book: Row, now: float) -> None:
        pending = book["waiting"].get(self.key)
        if self.key in book["closed"] or (pending and (not self.second or len(pending["samples"]) > 1)):
            raise HarnessError("bench_already_tried")
        if self.second and not (pending and pending["setup"] == self.setup and pending["samples"][0].get("agreed") and 0 <= now - pending["at"] < _AGE):
            raise HarnessError("bench_need_first")


def prepare(
    state: Path, db: sqlite3.Connection, pair: tuple[str, str], part: str, about: str, at: str, but: str, second: bool, now: float
) -> tuple[Nomination, list[str]]:
    from harness_core import desk

    before, after = pair
    if not after or before == after or len(after) > len(before) or len(after.split()) > len(before.split()):
        raise HarnessError("bench_bad_wording")
    if any(screen.line(text) != text for text in pair) or len(_question(about, pair)) > desk.LETTERS:
        raise HarnessError("bench_bad_wording")
    topic, origins = _largest(db, now)
    if not topic or topic != about:
        raise HarnessError("bench_wrong_group", detail={"topic": topic})
    sources = _digest(sorted(origins))
    proposal = Nomination(pair, topic, sources, _digest((part, topic, sources, at, but)), second)
    proposal.check(_book(state), now)
    ids = db.execute(
        """SELECT id FROM moments WHERE kind IN ('A','B','C') AND at BETWEEN ? AND ? AND trim(project) <> ''
           AND project NOT IN (SELECT value FROM json_each(?))""",
        (now - _AGE, now, json.dumps([*origins, "no project", but])),
    )
    return proposal, [one for (one,) in ids]


def _close(book: Row, key: str, outcome: str) -> None:
    book["waiting"].pop(key, None)
    book["closed"][key] = outcome


def tried(state: Path, proposal: Nomination, now: float, passed: str, result: str) -> None:
    with _writing(state) as book:
        proposal.check(book, now)
        if not passed:
            _close(book, proposal.key, "discarded")
            return
        row: Row = {"pair": proposal.pair, "about": proposal.about, "origins": proposal.origins, "setup": proposal.setup, "at": now, "samples": []}
        pending = book["waiting"].setdefault(proposal.key, row)
        pending["samples"].append({"id": proposal.id, "result": _digest(result), "why": passed})


def judge(state: Path, name: str, answers: Path, key: Mapping[str, Any], agreed: int | None = None) -> None:
    if not name.startswith("wording."):
        return
    identity = name.split(".")[1]
    if answers.absolute() != state / "bench/judge" / f"{name}.answers.json" or not key:
        raise HarnessError("bench_answers_broken")
    with _writing(state) as book:
        pending = book["waiting"].get(identity)
        if not pending or pending.get("offered"):
            return
        sample = next((one for one in pending["samples"] if one["id"] == name), None)
        if not sample:
            raise HarnessError("bench_answers_broken")
        if agreed is None:
            if sample.get("key") != _digest(key):
                sample.pop("agreed", None)
            sample["key"] = _digest(key)
        elif sample.get("key") != _digest(key):
            raise HarnessError("bench_answers_broken")
        elif agreed:
            sample["agreed"] = f"{agreed} of {len(key)}"
        else:
            _close(book, identity, "judge disagreed")


def _question(about: str, pair: tuple[str, str]) -> str:
    return f"Change “{pair[0]}” to “{pair[1]}” or keep the original? Both samples for {about} passed on other projects. See `harness bench wording {_digest(pair)[:16]}`."


def evidence(state: Path, reference: str, now: float) -> list[str]:
    matches = [row for key, row in _book(state)["waiting"].items() if key.startswith(reference) and 0 <= now - row["at"] < _AGE]
    if not reference or len(matches) != 1:
        raise HarnessError("bench_no_trial")
    row = matches[0]
    return [
        _question(row["about"], row["pair"]) if row.get("offered") else "No decision requested.",
        *(f"{s['id']} · {s['why']} · judge agreement {s.get('agreed', 'not verified')}" for s in row["samples"]),
    ]


def propose(state: Path, now: float) -> None:
    from harness_core import desk, threads, who_hears

    if not (state / "bench/wording.json").is_file() or not (here := threads.machine()):
        return
    with _writing(state) as book:
        waiting: dict[str, Row] = book["waiting"]
        for key in [k for k, row in waiting.items() if now - row["at"] >= _AGE]:
            _close(book, key, "expired")
        current = book.get("current")
        ready = {
            k: row
            for k, row in waiting.items()
            if (not row.get("offered") or k == current) and row["at"] <= now and len(row["samples"]) == 2 and all(s.get("agreed") for s in row["samples"])
        }
        if not current and (not ready or now // _DAY <= book.get("asked", 0)):
            return
        world = desk.world(state, here)
        earlier = [one for one in world.asks if one.sender == (here, _PART)]
        opened = any(world.open(one) for one in earlier)
        if current and not opened:
            book.pop("current")
            ready.pop(current, None)
            current = None
        if not opened and (not ready or now // _DAY <= book.get("asked", 0)):
            return
        if opened and not current:
            return
        if not (lead := who_hears.leads_part(state, "", world=world)) or lead[0] != here:
            return
        with files.connection(state / "bench/bench.sqlite3", 1) as db:
            topic, sources = _largest(db, now)
            origins = _digest(sorted(sources))
            ids = [sample["id"] for row in ready.values() for sample in row["samples"]]
            rows = db.execute(
                """SELECT t.id, t.said FROM json_each(?) j CROSS JOIN trials t ON t.id = j.value
                   CROSS JOIN answers a ON a.trial = t.id CROSS JOIN moments m ON m.id = a.moment
                   WHERE t.at BETWEEN ? AND ? AND m.at BETWEEN ? AND ?
                     AND m.project NOT IN (SELECT value FROM json_each(?))
                     AND a.error = '' AND a.side IN ('old', 'new') GROUP BY t.id
                   HAVING count(*) = 2 * json_extract(t.said,'$[3][3][0]')""",
                (json.dumps(ids), now - _AGE, now, now - _AGE, now, json.dumps([*sources, "no project", ""])),
            )
            results = {name: _digest(said) for name, said in rows}
        for key, row in ready.items():
            if topic != row["about"] or origins != row["origins"] or _digest(row["pair"]) != key:
                continue
            if not all(s["id"] == f"wording.{key}.{i}" and results.get(s["id"]) == s["result"] for i, s in enumerate(row["samples"], 1)):
                continue
            if current:
                if key == current:
                    return
                continue
            question = _question(topic, row["pair"])
            if any(one.text == question for one in earlier) or who_hears.matter(state, _PART, "THE HARNESS", question, to=lead, kind=desk.WORD):
                row["offered"] = True
                book["asked"] = now // _DAY
                book["current"] = key
            break
        if current:
            who_hears.matter(state, _PART, "THE HARNESS", "")
            book.pop("current")
