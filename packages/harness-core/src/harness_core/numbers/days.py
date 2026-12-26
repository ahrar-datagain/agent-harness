"""What each day has brought in each project, counted on this machine: answers of the person and how many of them object, tokens, and
what went out.

It holds sums, IDs of threads and commits, and no word that anybody has said. The exchange of `neighbours` takes it to the other
machines as it is, so nobody keeps a second list. A day is one of UTC, the same on all of them."""

from __future__ import annotations

import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, migration_view, own_changes, paths, t3_runs
from harness_core.bench import store
from harness_core.errors import HarnessError
from harness_core.numbers import lines

type Row = dict[str, Any]
DAY_S: Final = 86_400
KEPT: Final = 35
"""Five weeks. Two are compared, and the rest shows on a page how it went."""
AGAIN: Final = 3
"""So many days are counted once more: whether a change had to be repaired is known two days after it went out."""
HOURS: Final = (0.25, 0.5, 1, 2, 3, 4, 6, 8, 12, 16, 24, 36, 48, 72, 96, 168, 336)
"""Between these the hours of a day are counted. So the middle of many days can be found, and none needs a list of its changes."""
SHOWN: Final = 3
"""So many examples are kept of a day."""
_LATEST: Final = 5
"""Examples are for whoever looks why a number has got worse, so they needn't be old."""
_PROJECTS: Final = "projection_projects"
_THREADS: Final = "orchestration_v2_projection_threads"
_TURNS: Final = "orchestration_v2_projection_provider_turns"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _PROJECTS: dict.fromkeys(("project_id", "title", "workspace_root"), "TEXT"),
    _THREADS: dict.fromkeys(("thread_id", "project_id"), "TEXT"),
    _TURNS: dict.fromkeys(("thread_id", "started_at", "payload_json"), "TEXT"),
}
_USED: Final = f"""
    SELECT thread_id, substr(started_at, 1, 10), sum(CASE WHEN json_valid(payload_json) THEN
             coalesce(json_extract(payload_json, '$.turnTokenUsage.inputTokens'), 0)
             + coalesce(json_extract(payload_json, '$.turnTokenUsage.outputTokens'), 0) ELSE 0 END)
      FROM {_TURNS} WHERE started_at >= ? GROUP BY 1, 2
"""


def file(state: Path) -> Path:
    return state / "numbers" / "own.json"


def own(state: Path) -> Row:
    """What was counted here last. Empty before the first night. Nobody changes it: whoever stays asks every few seconds."""
    at = file(state)
    try:
        return _own(at, at.stat().st_mtime_ns)
    except FileNotFoundError:
        return {}


@lru_cache(4)
def _own(at: Path, _: int) -> Row:
    return cast(Row, files.read_state(at, default={}))


def part(row: Mapping[str, Any], *keys: str) -> Row:
    """What stands under these keys, one below the other, or nothing."""
    for key in keys:
        row = cast(Row, row.get(key) or {})
    return dict(row)


def day_of(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(at))


def clock(at: float) -> str:
    return time.strftime("%H:%M %Z", time.localtime(at))


def begins(day: str) -> float:
    return datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp()


def later(day: str, days: int) -> str:
    return day_of(begins(day) + days * DAY_S)


class _T3(NamedTuple):
    projects: dict[str, tuple[str, str]]
    """By its ID: the title and the folder."""
    threads: dict[str, str]
    used: list[tuple[str, str, int]]


def _t3(since: str) -> _T3:
    """Tokens come from here for every provider. A machine without T3 has none."""
    functions = ("coalesce", "json_extract", "json_valid", "substr", "sum")
    try:
        with t3_runs.table_reader(_COLUMNS, {}, functions=functions) as db:
            rows = db.execute(f"SELECT project_id, title, workspace_root FROM {_PROJECTS}").fetchall()  # fmt: skip
            threads = db.execute(f"SELECT thread_id, project_id FROM {_THREADS}").fetchall()  # fmt: skip
            used = db.execute(_USED, (since,)).fetchall()
    except HarnessError as exc:
        if exc.code != "t3_run_source_missing":
            raise
        return _T3({}, {}, [])
    return _T3({id_: (title, folder.removesuffix(migration_view.MOVED)) for id_, title, folder in rows}, dict(threads), used)  # fmt: skip


def _answers(state: Path, since: float) -> list[tuple[str, str, float, str]]:
    """The moments of the bench on this machine, those without a label too: it comes on a night with room."""
    if not (state / "bench" / "bench.sqlite3").is_file():
        return []
    with store.writing(state) as db:
        return db.execute("SELECT project, thread, at, kind FROM moments WHERE at >= ? ORDER BY at", (since,)).fetchall()  # fmt: skip


def _repositories(folder: str) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for repo, _ in own_changes.checkouts(Path(folder)):
        # harness: allow-loop-io the few repositories of one project
        if name := own_changes.identity(repo):
            found.setdefault(name, repo)
    return found


def _went_out(repo: Path, first: str, end: float) -> tuple[Row, Row]:
    """By day: how often the line was seen to move, how many changes went out, of how many it is known by now whether they had to be
    repaired, how many had to be, and the hours. And some that stand for them."""
    found = lines.changes(repo, begins(first))
    moved = Counter(day_of(at) for at in found.landings if at < end)
    of = defaultdict[str, list[lines.Change]](list)
    for one in found.changes:
        if one.out < end:
            of[day_of(one.out)].append(one)
    days, examples = dict[str, Any](), dict[str, Any]()
    for day, some in of.items():
        over = begins(day) + DAY_S + lines.SOON_S <= end
        known = [one for one in some if one.followed] if over else []
        bad = [one for one in known if one.repaired]
        hours = [0] * (len(HOURS) + 1)
        for one in some:
            hours[bisect_right(HOURS, one.waited / 3600)] += 1
        days[day] = [moved[day], len(some), len(known), len(bad), hours]
        longest = sorted(some, key=lambda one: -one.waited)[:SHOWN]
        examples[day] = {
            "repaired": [[one.commit, one.repaired] for one in bad[-SHOWN:]],
            "hours": [[one.commit, ""] for one in longest],
        }
    return days, examples


class _Night:
    """One counting: what was known before, and the days that are counted anew."""

    def __init__(self, state: Path, now: float) -> None:
        self.state, self.last = state, own(state)
        self.end = now // DAY_S * DAY_S
        self.until, self.oldest = day_of(self.end - 1), day_of(self.end - KEPT * DAY_S)  # fmt: skip
        self.first = self.oldest
        if "until" in self.last:
            self.first = max(self.oldest, later(self.last["until"], -AGAIN))
        self.examples = defaultdict[str, dict[str, Row]](dict)
        self.trouble = list[str]()

    def kept(self, last: Mapping[str, Any], new: Mapping[str, Any]) -> Row:
        """The older days stay as they were counted then, also when T3 has forgotten their threads."""
        old = {day: row for day, row in last.items() if self.oldest <= day < self.first}
        return dict(sorted({**old, **new}.items()))

    def show(self, whose: str, day: str, rows: Row) -> None:
        if day > later(self.until, -_LATEST):
            self.examples[whose].setdefault(day, {}).update(rows)

    def shown(self, whose: str, day: str, key: str) -> list[list[str]]:
        return cast(list[list[str]], part(self.examples, whose, day).get(key, []))

    def projects(self) -> tuple[dict[str, Row], dict[str, Path]]:
        """What T3's projects here have brought, and where their repositories lie."""
        t3, last = _t3(self.first), part(self.last, "projects")
        tokens = defaultdict[str, Counter[str]](Counter)
        for thread, day, used in sorted(t3.used, key=lambda row: -row[2]):
            if day <= self.until and (whose := t3.threads.get(thread)):
                tokens[whose][day] += used
                rows = [*self.shown(whose, day, "tokens"), [thread, ""]]
                self.show(whose, day, {"tokens": rows[:SHOWN]})
        by_name = {Path(folder).name: id_ for id_, (_, folder) in t3.projects.items()}
        said = defaultdict[str, dict[str, list[int]]](dict)
        for name, thread, at, kind in _answers(self.state, begins(self.oldest)):
            whose, day = t3.threads.get(thread) or by_name.get(name, ""), day_of(at)
            if whose and day <= self.until:
                row = said[whose].setdefault(day, [0, 0, 0])
                for n, counts in enumerate((kind, kind == "A", not kind)):
                    row[n] += bool(counts)
                if kind == "A":
                    rows = [*self.shown(whose, day, "objections"), [thread, f"{at:.0f}"]]  # fmt: skip
                    self.show(whose, day, {"objections": rows[-SHOWN:]})
        found, places = dict[str, Row](), dict[str, Path]()
        for id_ in sorted({*last, *tokens, *said} & t3.projects.keys()):
            title, folder = t3.projects[id_]
            before = part(last, id_)
            old = {day: row[-1] for day, row in part(before, "days").items()}
            used_ = self.kept(old, tokens[id_])
            if not (days := sorted({*used_, *said[id_]})):
                continue
            try:
                # harness: allow-loop-io the projects of this machine in which somebody works
                its = _repositories(folder)
            except (HarnessError, OSError) as exc:
                self.trouble.append(f"{title}: {_why(exc)}")
                its = dict[str, Path]()
            places |= {name: at for name, at in its.items() if name not in places}
            row = {day: [*said[id_].get(day, (0, 0, 0)), used_.get(day, 0)] for day in days}  # fmt: skip
            found[id_] = {"name": title, "repos": sorted(its) or before.get("repos", []), "days": row}  # fmt: skip
        return found, places

    def repositories(self, places: Mapping[str, Path]) -> dict[str, Row]:
        last, found = part(self.last, "repos"), dict[str, Row]()
        for name, repo in places.items():
            before = part(last, name)
            try:
                # harness: allow-loop-io each repository once, and after the first night only its last days
                days, examples = _went_out(repo, self.first if before else self.oldest, self.end)  # fmt: skip
            except (HarnessError, OSError) as exc:
                self.trouble.append(f"{repo.name}: {_why(exc)}")
                # What was known stays, and the next run counts what is missing.
                days, examples = part(before, "days"), dict[str, Any]()
            if days := self.kept(part(before, "days"), days):
                found[name] = {"name": repo.name, "days": days}
            for day, rows in examples.items():
                self.show(name, day, rows)
        return found


def _why(exc: Exception) -> str:
    return exc.code if isinstance(exc, HarnessError) else type(exc).__name__


def count(config: paths.HarnessPaths, now: float, spent: int = 0) -> tuple[Row, list[str]]:  # fmt: skip
    """Count the days that are over, and say what could not be read. ``spent`` are the tokens that the sorting of the answers took."""
    files.ensure_private_dir(file(config.state).parent, base=config.state)
    with files.exclusive_lock(file(config.state).with_name("count.lock"), timeout_s=600):  # fmt: skip
        night = _Night(config.state, now)
        projects, places = night.projects()
        costs = {day: one for day, one in part(night.last, "spent").items() if day >= night.oldest}  # fmt: skip
        if spent:
            costs[day_of(now)] = costs.get(day_of(now), 0) + spent
        row: Row = {
            **{"until": night.until, "since": night.last.get("since", night.until)},
            **{"projects": projects, "repos": night.repositories(places)},
            **{"examples": dict(night.examples), "spent": costs},
        }

        def write(last: Any) -> Any:
            # What somebody has done about a number can have been noted in the meantime.
            return row | {"acted": part(last, "acted")}

        files.update_state(file(config.state), write)
        return own(config.state), night.trouble


def did(config: paths.HarnessPaths, number: str, what: str, now: float) -> None:
    """Somebody has acted on a number. Without that for 60 days it goes."""
    files.ensure_private_dir(file(config.state).parent, base=config.state)

    def write(last: Any) -> Any:
        return last | {"acted": part(last, "acted") | {number: [now, what]}}

    files.update_state(file(config.state), write)
