from __future__ import annotations

import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Container, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from functools import cached_property, lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import files, migration_view, own_changes, paths, t3_runs
from harness_core.bench import store
from harness_core.errors import HarnessError
from harness_core.numbers import lines

if TYPE_CHECKING:
    from harness_core import parity

type Row = dict[str, Any]
RULE: Final = 2
OUTSIDE: Final = "outside:"
DAY_S: Final = 86_400
KEPT: Final = 42
AGAIN: Final = 3
HOURS: Final = (0.25, 0.5, 1, 2, 3, 4, 6, 8, 12, 16, 24, 36, 48, 72, 96, 168, 336)
SHOWN: Final = 3
_LATEST: Final = 5
_PROJECTS: Final = "projection_projects"
_THREADS: Final = "orchestration_v2_projection_threads"
_TURNS: Final = "orchestration_v2_projection_provider_turns"
_COLUMNS: Final[dict[str, Mapping[str, str]]] = {
    _PROJECTS: dict.fromkeys(("project_id", "title", "workspace_root"), "TEXT"),
    _THREADS: dict.fromkeys(("thread_id", "project_id", "updated_at"), "TEXT"),
    _TURNS: dict.fromkeys(("thread_id", "started_at", "payload_json"), "TEXT"),
}
_INDEXES: Final = {_TURNS + "_thread_idx": ("thread_id",)}
_USED: Final = f"""
    SELECT u.thread_id, substr(u.started_at, 1, 10), sum({t3_runs.tokens_of("u")})
      FROM {_THREADS} t CROSS JOIN {_TURNS} u INDEXED BY {_TURNS}_thread_idx ON u.thread_id = t.thread_id
     WHERE t.updated_at >= ? AND u.started_at >= ? GROUP BY 1, 2
"""


def file(state: Path) -> Path:
    return state / "numbers" / "own.json"


def own(state: Path) -> Row:
    at = file(state)
    try:
        return _own(at, at.stat().st_mtime_ns)
    except FileNotFoundError:
        return {}


@lru_cache(4)
def _own(at: Path, _: int) -> Row:
    row = cast(Row, files.read_state(at, default={}))
    return {key: row[key] for key in row.keys() - {"_turns", "results"}}


def part(row: Mapping[str, Any], *keys: str) -> Row:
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


class T3(NamedTuple):
    projects: dict[str, tuple[str, str]]
    threads: dict[str, str]
    used: list[tuple[str, str, int]]


def t3_of(since: str) -> T3:
    functions = ("coalesce", "json_extract", "json_valid", "substr", "sum")
    try:
        with t3_runs.table_reader(_COLUMNS, _INDEXES, functions=functions) as db:
            rows = db.execute(f"SELECT project_id, title, workspace_root FROM {_PROJECTS}").fetchall()  # fmt: skip
            threads = db.execute(f"SELECT thread_id, project_id FROM {_THREADS}").fetchall()  # fmt: skip
            used = db.execute(_USED, (since, since)).fetchall()
    except HarnessError as exc:
        if exc.code != "t3_run_source_missing":
            raise
        return T3({}, {}, [])
    return T3({id_: (title, folder.removesuffix(migration_view.MOVED)) for id_, title, folder in rows}, dict(threads), used)  # fmt: skip


class _Answer(NamedTuple):
    name: str
    thread: str
    at: float
    kind: str
    folder: str


def _answers(state: Path, since: float, known: Container[str]) -> list[_Answer]:
    if not (state / "bench" / "bench.sqlite3").is_file():
        return []
    with store.writing(state) as db:
        rows = db.execute("SELECT id, project, thread, at, kind FROM moments WHERE at >= ? ORDER BY at", (since,)).fetchall()  # fmt: skip
        worked = {one["id"]: one["steps"] for one in store.moments(db, [row[0] for row in rows if row[2] not in known])}  # fmt: skip
    folders = {id_: Counter(step[2] for step in steps if step[2]).most_common(1) for id_, steps in worked.items()}  # fmt: skip
    return [_Answer(name, thread, at, kind, folder[0][0] if (folder := folders.get(id_)) else "") for id_, name, thread, at, kind in rows]  # fmt: skip


def _took(state: Path, since: str) -> dict[str, int]:
    if not (state / "bench" / "bench.sqlite3").is_file():
        return {}
    with store.writing(state) as db:
        return dict(db.execute("SELECT day, tokens FROM costs WHERE day >= ?", (since,)).fetchall())  # fmt: skip


class Whose:
    def __init__(self, projects: Mapping[str, tuple[str, str]]) -> None:
        self.projects = projects
        self.names = defaultdict[str, set[str]](set)
        for id_, (_, folder) in projects.items():
            self.names[Path(folder).name].add(id_)
        self.found = dict[str, str | None]()

    @cached_property
    def repos(self) -> list[tuple[str, set[str]]]:
        rows = [(id_, {*_safe(folder)}) for id_, (_, folder) in self.projects.items()]
        return sorted(rows, key=lambda row: len(row[1]))

    def of(self, one: _Answer) -> str:
        if one.folder and one.folder not in self.found:
            self.found[one.folder] = self.by(one.folder)
        if (whose := self.found.get(one.folder)) is not None:
            return whose
        its = self.names.get(one.name, set[str]())
        return next(iter(its)) if len(its) == 1 else ""

    def by(self, folder: str) -> str | None:
        at = Path(folder)
        around = [(len(root), id_) for id_, (_, root) in self.projects.items() if at.is_relative_to(root)]  # fmt: skip
        if around:
            return max(around)[1]
        if not (here := _safe(folder)):
            return "" if at.is_dir() else None
        its = next((id_ for id_, repos in self.repos if repos & here.keys()), "")
        return its or OUTSIDE + min(here)


def _safe(folder: str) -> dict[str, Path]:
    with suppress(HarnessError, OSError):
        return _repositories(folder)[0]
    return {}


@lru_cache(256)
def _repositories(folder: str) -> tuple[dict[str, Path], dict[Path, parity.Broken]]:
    from harness_core import parity

    inside = [repo for repo, _ in own_changes.checkouts(Path(folder))]
    named, broken = parity.apart(inside, own_changes.identity)
    found: dict[str, Path] = {}
    for repo, name in named.items():
        if name:
            found.setdefault(name, repo)
    return found, broken


def _went_out(repo: Path, first: str, end: float) -> tuple[Row, Row]:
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
        waited = [(one.waited, one) for one in some if one.waited is not None]
        for its, _ in waited:
            hours[bisect_right(HOURS, its / 3600)] += 1
        days[day] = [moved[day], len(some), len(known), len(bad), hours]
        longest = [one for _, one in sorted(waited, key=lambda row: -row[0])[:SHOWN]]
        examples[day] = {
            "repaired": [[one.commit, one.repaired] for one in bad[-SHOWN:]],
            "hours": [[one.commit, ""] for one in longest],
        }
    return days, examples


class _Night:
    def __init__(self, state: Path, now: float) -> None:
        self.state, self.last = state, own(state)
        self.same = self.last.get("rule") == RULE
        self.end = now // DAY_S * DAY_S
        self.until, self.oldest = day_of(self.end - 1), day_of(self.end - KEPT * DAY_S)  # fmt: skip
        self.first = self.oldest
        if self.same:
            self.first = max(self.oldest, later(self.last["until"], -AGAIN))
        self.examples = defaultdict[str, dict[str, Row]](dict)
        self.trouble = list[str]()
        self.unread = set[str]()

    def kept(self, last: Mapping[str, Any], new: Mapping[str, Any]) -> Row:
        old = {day: row for day, row in last.items() if day < self.first}
        return {day: row for day, row in sorted({**old, **new}.items()) if day >= self.oldest}  # fmt: skip

    def show(self, whose: str, day: str, rows: Row) -> None:
        if day > later(self.until, -_LATEST):
            self.examples[whose].setdefault(day, {}).update(rows)

    def shown(self, whose: str, day: str, key: str) -> list[list[str]]:
        return cast(list[list[str]], part(self.examples, whose, day).get(key, []))

    def projects(self) -> tuple[dict[str, Row], dict[str, Path]]:
        t3, last = t3_of(self.first), part(self.last, "projects")
        tokens = defaultdict[str, Counter[str]](Counter)
        for thread, day, used in sorted(t3.used, key=lambda row: -row[2]):
            if day <= self.until and (whose := t3.threads.get(thread)):
                tokens[whose][day] += used
                rows = [*self.shown(whose, day, "tokens"), [thread, ""]]
                self.show(whose, day, {"tokens": rows[:SHOWN]})
        answers = _answers(self.state, begins(self.oldest), t3.threads)
        said, outside, lost = defaultdict[str, dict[str, list[int]]](dict), dict[str, tuple[str, str]](), Counter[bool]()  # fmt: skip
        whose_is = Whose(t3.projects)
        for one in answers:
            whose, day = t3.threads.get(one.thread) or whose_is.of(one), day_of(one.at)
            if not whose:
                lost[whose_is.found.get(one.folder) is None] += 1
            if whose.startswith(OUTSIDE):
                name = _safe(one.folder)[whose.removeprefix(OUTSIDE)].name
                outside.setdefault(whose, (name, one.folder))
            if whose and day <= self.until:
                row = said[whose].setdefault(day, [0, 0, 0])
                for n, counts in enumerate((one.kind, one.kind == "A", not one.kind)):
                    row[n] += bool(counts)
                if one.kind == "A":
                    rows = [*self.shown(whose, day, "objections"), [one.thread, f"{one.at:.0f}"]]  # fmt: skip
                    self.show(whose, day, {"objections": rows[-SHOWN:]})
        for gone, many in sorted(lost.items()):
            why = "the folder is gone in which the agent worked, and none or several projects have its name" if gone else "the agent worked in a folder that T3 doesn't know, and no repository can be read in it"  # fmt: skip
            self.trouble.append(f"{many} answers count for no project: {why}")
        found, places = dict[str, Row](), dict[str, Path]()
        known = t3.projects | outside
        for id_ in sorted({*last, *tokens, *said} & known.keys()):
            title, folder = known[id_]
            before = part(last, id_)
            old = {day: row[-1] for day, row in part(before, "days").items()}
            if self.same:
                used_ = self.kept(old, tokens[id_])
            else:
                old = {day: many for day, many in old.items() if day >= self.oldest}
                used_ = {day: max(old.get(day, 0), tokens[id_][day]) for day in {*old, *tokens[id_]}}  # fmt: skip
            if not (days := sorted({*used_, *said[id_]})):
                continue
            try:
                its, broken = _repositories(folder)
            except (HarnessError, OSError) as exc:
                its, broken = dict[str, Path](), {Path(folder): exc}
            self.trouble += [f"{title}: {repo.name} can't be read ({_why(why)})" for repo, why in broken.items()]  # fmt: skip
            unread = {*before.get("repos", ())} - its.keys() if broken else set[str]()
            self.unread |= unread
            places |= {name: at for name, at in its.items() if name not in places}
            row = {day: [*said[id_].get(day, (0, 0, 0)), used_.get(day, 0)] for day in days}  # fmt: skip
            found[id_] = {"name": title, "repos": sorted({*its, *unread}) or before.get("repos", []), "days": row}  # fmt: skip
        return found, places

    def repositories(self, places: Mapping[str, Path]) -> dict[str, Row]:
        last, found = part(self.last, "repos") if self.same else {}, dict[str, Row]()
        for name in self.unread - places.keys():
            known = part(last, name)
            if days := self.kept(part(known, "days"), part(known, "days")):
                found[name] = {**known, "days": days}
        for name, repo in places.items():
            before = part(last, name)
            try:
                days, examples = _went_out(repo, self.first if before else self.oldest, self.end)  # fmt: skip
            except (HarnessError, OSError) as exc:
                self.trouble.append(f"{repo.name}: {_why(exc)}")
                days, examples = part(before, "days"), dict[str, Any]()
            if days := self.kept(part(before, "days"), days):
                found[name] = {"name": repo.name, "days": days}
            for day, rows in examples.items():
                self.show(name, day, rows)
        return found


def _why(exc: Exception) -> str:
    return exc.code if isinstance(exc, HarnessError) else type(exc).__name__


def count(config: paths.HarnessPaths, now: float) -> tuple[Row, list[str]]:
    files.ensure_private_dir(file(config.state).parent, base=config.state)
    with files.exclusive_lock(file(config.state).with_name("count.lock"), timeout_s=600):  # fmt: skip
        night = _Night(config.state, now)
        projects, places = night.projects()
        costs = Counter({day: one for day, one in part(night.last, "spent").items() if day >= night.oldest})  # fmt: skip
        costs |= Counter(_took(config.state, night.oldest))
        row: Row = {
            **{"rule": RULE, "until": night.until},
            **{"since": night.last.get("since", night.until)},
            "noted": night.last.get("noted", day_of(now)),
            **{"projects": projects, "repos": night.repositories(places)},
            **{"examples": dict(night.examples), "spent": dict(costs)},
        }

        def write(last: Any) -> Any:
            return row | {key: part(last, key) for key in ("acted", "began")}

        files.update_state(file(config.state), write)
        return own(config.state), night.trouble


def did(config: paths.HarnessPaths, number: str, what: str, now: float) -> None:
    files.ensure_private_dir(file(config.state).parent, base=config.state)

    def write(last: Any) -> Any:
        return last | {"acted": part(last, "acted") | {number: [now, what]}}

    files.update_state(file(config.state), write)
