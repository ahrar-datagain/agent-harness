"""What each day brought each project here: answers and objections, tokens, changes on the line, verified work and observed releases.

It holds sums, IDs of threads and commits, and no word that anybody has said. The exchange of `neighbours` takes it to the other
machines as it is, so nobody keeps a second list. A day is one of UTC, the same on all of them."""

from __future__ import annotations

import sqlite3
import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Container, Mapping
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from functools import cached_property, lru_cache
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import files, migration_view, own_changes, paths, t3_runs
from harness_core.bench import store
from harness_core.errors import HarnessError
from harness_core.numbers import lines, result_rows

if TYPE_CHECKING:
    from harness_core import parity

type Row = dict[str, Any]
RULE: Final = 2
"""How it is counted. When that changes, this goes up by one: then every day is counted anew, and nobody compares days of two rules."""
OUTSIDE: Final = "outside:"
"""So begins the ID of a project that T3 doesn't know here. Behind it stands the first commit of its repository."""
DAY_S: Final = 86_400
KEPT: Final = 42
"""Six weeks. Two are compared, and the rest shows on a page how it went. Thirty days after a part went on, the week before that is still there."""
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
    _THREADS: dict.fromkeys(("thread_id", "project_id", "updated_at"), "TEXT"),
    _TURNS: dict.fromkeys(("thread_id", "started_at", "payload_json"), "TEXT"),
}
_INDEXES: Final = {_TURNS + "_thread_idx": ("thread_id",)}
_COUNT_LIMIT: Final = 1 << 62  # The range of neighbours_list._number.
_UNREADABLE: Final = (HarnessError, OSError, sqlite3.Error, ValueError)


def _pair(key: str) -> str:
    """1 when both counts are known, 0 if either is missing, NULL for bad data that SQLite would silently add."""
    values = (
        f"""CASE WHEN json_type(u.payload_json, '$.{key}.{name}') = 'integer'
                 THEN CASE WHEN json_extract(u.payload_json, '$.{key}.{name}') >= 0 THEN 1 END
                 WHEN json_extract(u.payload_json, '$.{key}.{name}') IS NULL THEN 0 END"""
        for name in ("inputTokens", "outputTokens")
    )
    return f"min({', '.join(values)})"


# T3 has no index on the time of a turn. Whoever asks for that alone reads every turn there ever was. A thread is changed by each of its
# turns, so only the threads that were changed since then are gone through. Keep whatever was measured on a partial turn, but even
# a fully counted last step doesn't tell us what the whole turn cost.
_USED: Final = f"""
    SELECT u.thread_id, u.started_at, u.run_attempt_id, u.ordinal, {t3_runs.tokens_of("u")},
           CASE WHEN json_valid(u.payload_json) THEN
             CASE WHEN json_extract(u.payload_json, '$.turnTokenUsage.inputTokens') IS NULL
                  THEN min(0, {_pair("tokenUsage")})
                  ELSE min({_pair("turnTokenUsage")},
                           CASE WHEN json_extract(u.payload_json, '$.turnTokenUsage.otherUsage') IS NULL
                                THEN 1 ELSE {_pair("turnTokenUsage.otherUsage")} END) END
           END
      FROM {_THREADS} t CROSS JOIN {_TURNS} u INDEXED BY {_TURNS}_thread_idx ON u.thread_id = t.thread_id
     WHERE t.updated_at >= ?1 AND u.started_at >= ?1 AND u.started_at < ?2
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
    row = cast(Row, files.read_state(at, default={}))
    # neighbours_look sends own() directly. Membership is local even on
    # the first hop, before a receiver's exchange whitelist runs.
    row.pop("_turns", None)
    if results := result_rows.checked(
        row.pop("results", None), row.get("projects", {}), row.get("until", "")
    ):
        row["results"] = results
    return row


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


# Project -> day -> opaque turn -> measured tokens and whether the turn was complete.
type TurnDays = dict[str, dict[str, tuple[int, bool]]]


class T3(NamedTuple):
    projects: dict[str, tuple[str, str]]
    """By its ID: the title and the folder."""
    threads: dict[str, str]
    used: list[tuple[str, str, int]]
    gaps: dict[str, set[str]]
    turns: dict[str, TurnDays] | None = None


def t3_of(since: str, end: str = "9", *, required: bool = False) -> T3:
    """Tokens come from here for every provider. A machine without T3 has none."""
    functions = ("coalesce", "json_extract", "json_type", "json_valid", "min", "substr")
    totals, gaps = Counter[tuple[str, str]](), defaultdict[str, set[str]](set)
    try:
        turns: dict[str, TurnDays] = {}
        with ExitStack() as stack:
            columns = {
                **_COLUMNS,
                _TURNS: {
                    **_COLUMNS[_TURNS],
                    "run_attempt_id": "TEXT",
                    "ordinal": "INTEGER",
                },
            }
            query = _USED
            try:
                db = stack.enter_context(
                    t3_runs.table_reader(columns, _INDEXES, functions=functions)
                )
            except HarnessError as exc:
                if exc.code != "t3_run_schema":
                    raise
                # Older projections only identify a turn by thread and start.
                db = stack.enter_context(
                    t3_runs.table_reader(_COLUMNS, _INDEXES, functions=functions)
                )
                query = _USED.replace("u.run_attempt_id, u.ordinal", "NULL, NULL")
            rows = db.execute(f"SELECT project_id, title, workspace_root FROM {_PROJECTS}").fetchall()  # fmt: skip
            threads = dict(db.execute(f"SELECT thread_id, project_id FROM {_THREADS}"))
            for thread, started, attempt, ordinal, used, whole in db.execute(
                query, (since, end)
            ):
                day, project = started[:10], threads[thread]
                turn = (
                    f"{attempt}\0{ordinal}"
                    if attempt and ordinal is not None
                    else started
                )
                identity = sha256(f"{thread}\0{turn}".encode()).hexdigest()
                today = turns.setdefault(project, {}).setdefault(day, {})
                if (
                    whole is None
                    or type(used) is not int
                    or not 0 <= used < _COUNT_LIMIT
                ):
                    used, whole = 0, False
                if identity in today:
                    # Ambiguous starts in an older projection cannot prove a correction.
                    whole = False
                if not whole:
                    gaps[project].add(day)
                today[identity] = (
                    today.get(identity, (0, False))[0] + used,
                    bool(whole),
                )
                if whole or used:
                    totals[thread, day] += used
    except HarnessError as exc:
        if required or exc.code != "t3_run_source_missing":
            raise
        return T3({}, {}, [], {})
    except sqlite3.Error:
        raise HarnessError("t3_run_lookup_failed") from None
    return T3(
        {
            id_: (title, (folder or "").removesuffix(migration_view.MOVED))
            for id_, title, folder in rows
        },
        threads,
        [(thread, day, n) for (thread, day), n in totals.items()],
        dict(gaps),
        turns,
    )


class _Answer(NamedTuple):
    name: str
    """What the project is called there: in T3 its title, elsewhere the name of its folder."""
    thread: str
    at: float
    kind: str
    folder: str
    """Where the agent has worked, if T3 doesn't know the thread here."""


def _answers(state: Path, since: float, known: Container[str]) -> list[_Answer]:
    """The moments of the bench on this machine, those without a label too: it comes on a night with room."""
    if not (state / "bench" / "bench.sqlite3").is_file():
        return []
    with store.writing(state) as db:
        rows = db.execute("SELECT id, project, thread, at, kind FROM moments WHERE at >= ? ORDER BY at", (since,)).fetchall()  # fmt: skip
        worked = {one["id"]: one["steps"] for one in store.moments(db, [row[0] for row in rows if row[2] not in known])}  # fmt: skip
    folders = {id_: Counter(step[2] for step in steps if step[2]).most_common(1) for id_, steps in worked.items()}  # fmt: skip
    return [_Answer(name, thread, at, kind, folder[0][0] if (folder := folders.get(id_)) else "") for id_, name, thread, at, kind in rows]  # fmt: skip


def _took(state: Path, since: str) -> dict[str, int]:
    """What the sorting took on each day, by whomever it was started."""
    if not (state / "bench" / "bench.sqlite3").is_file():
        return {}
    with store.writing(state) as db:
        return dict(db.execute("SELECT day, tokens FROM costs WHERE day >= ?", (since,)).fetchall())  # fmt: skip


class Whose:
    """To which project an answer belongs whose thread T3 doesn't know here: by the folder in which the agent worked, then by the repository
    in it. The name alone counts only if that folder is gone and just one project has it."""

    def __init__(self, projects: Mapping[str, tuple[str, str]]) -> None:
        self.projects = projects
        """By their ID: title and folder. Those outside T3 come in when the first answer to one of them is found."""
        self.names = defaultdict[str, set[str]](set)
        for id_, (_, folder) in projects.items():
            self.names[Path(folder).name].add(id_)
        self.found = dict[str, str | None]()
        """By folder: whose it is, nothing if it is there and nobody's, and None if it is gone."""

    @cached_property
    def repos(self) -> list[tuple[str, set[str]]]:
        """The repositories of T3's projects, those with the fewest first: a part of a project is meant before the whole."""
        rows = [(id_, {*_safe(folder)}) for id_, (_, folder) in self.projects.items()]
        return sorted(rows, key=lambda row: len(row[1]))

    def of(self, one: _Answer) -> str:
        """The ID of the project, or nothing if nobody can say it."""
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
    """The repositories of a folder. One that can't be read belongs to nobody, and is named where its project is counted."""
    with suppress(HarnessError, OSError):
        return _repositories(folder)[0]
    return {}


@lru_cache(256)
def _repositories(folder: str) -> tuple[dict[str, Path], dict[Path, parity.Broken]]:
    """Those of a project by their name on every machine, and those that can't be read."""
    from harness_core import parity

    inside = [repo for repo, _ in own_changes.checkouts(Path(folder))]
    named, broken = parity.apart(inside, own_changes.identity)
    found: dict[str, Path] = {}
    for repo, name in named.items():
        if name:
            found.setdefault(name, repo)
    return found, broken


def _went_out(repo: Path, first: str, end: float) -> tuple[Row, Row]:
    """By day: how often the line was seen to move, how many changes went out, of how many it is known by now whether they had to be
    repaired, how many had to be, and the hours of those of which they are known. And some that stand for them."""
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
    """One counting: what was known before, and the days that are counted anew."""

    def __init__(self, config: paths.HarnessPaths, now: float) -> None:
        self.config = config
        self.last = cast(Row, files.read_state(file(config.state), default={}))
        self.turns: dict[str, dict[str, dict[str, int]]] = {}
        self.same = self.last.get("rule") == RULE
        """Whether the days before were counted like these."""
        self.end = int(now // DAY_S) * DAY_S
        self.start = self.end - KEPT * DAY_S
        self.until, self.oldest = day_of(self.end - 1), day_of(self.start)
        self.first = self.oldest
        if self.same:
            self.first = max(self.oldest, later(self.last["until"], -AGAIN))
        self.examples = defaultdict[str, dict[str, Row]](dict)
        self.results: dict[str, Row] = {}
        self.trouble = list[str]()
        self.unread = defaultdict[str, set[str]](set)
        """By project, the repositories that it had the last time and of which nobody can say anything now."""

    def kept(self, last: Mapping[str, Any], new: Mapping[str, Any]) -> Row:
        """The older days stay as they were counted then, and go once they are too old."""
        old = {day: row for day, row in last.items() if day < self.first}
        return {day: row for day, row in sorted({**old, **new}.items()) if day >= self.oldest}  # fmt: skip

    def show(self, whose: str, day: str, rows: Row) -> None:
        if day > later(self.until, -_LATEST):
            self.examples[whose].setdefault(day, {}).update(rows)

    def shown(self, whose: str, day: str, key: str) -> list[list[str]]:
        return cast(list[list[str]], part(self.examples, whose, day).get(key, []))

    def _results(
        self, key: str, title: str, folder: Path
    ) -> tuple[dict[str, Path], Row]:
        """Both stores can correct an earlier day. Rebuild the retained window, once per project, even on a quiet night."""
        from harness_core.numbers import delivery, proof

        row: Row = {"v": 1, "complete": True, "work": [], "live": []}
        if not folder.is_absolute():
            self.trouble.append(f"{title}: no project folder")
            return {}, {**row, "complete": False}
        try:
            repos, broken = _repositories(str(folder))
        except (HarnessError, OSError, ValueError) as exc:
            repos, broken = dict[str, Path](), {folder: exc}
        for repo, exc in broken.items():
            self.trouble.append(f"{title}: {repo.name} can't be read ({_why(exc)})")
        if broken:
            row["complete"] = False
            had = part(self.last, "projects", key).get("repos", ())
            self.unread[key] = {*had} - repos.keys()
        try:
            row["work"] = proof.collect(
                self.config, folder, repos, self.start, self.end
            )
        except _UNREADABLE as exc:
            row["complete"] = False
            self.trouble.append(f"{title}: work: {_why(exc)}")
        try:
            row["live"] = delivery.collect(self.config, repos, self.start, self.end)
            if ways := delivery.comparisons(self.config, repos, self.start, self.end):
                row["ways"] = ways
        except _UNREADABLE as exc:
            row["complete"] = False
            self.trouble.append(f"{title}: releases: {_why(exc)}")
        return repos, row

    def _evidence(
        self, known: Mapping[str, tuple[str, str]]
    ) -> dict[str, tuple[dict[str, Path], Row]]:
        """Work is kept by workspace, but all hand-ins are in one store. Read it once, including projects without turns."""
        from harness_core.numbers import handins

        found: dict[str, tuple[dict[str, Path], Row]] = {}
        batch: dict[str, tuple[Path, Mapping[str, Path], list[Row]]] = {}
        for key, (title, folder) in known.items():
            root = Path(folder)
            # harness: allow-loop-io each workspace has its own work store and repositories
            repos, row = found[key] = self._results(key, title, root)
            if root.is_absolute():
                batch[key] = root, repos, row["work"]
        if batch:
            try:
                augmented = handins.augment(self.config, batch, self.start, self.end)
                if augmented.keys() != batch.keys():
                    raise ValueError("hand-ins for different projects")
            except _UNREADABLE as exc:
                self.trouble.append(f"hand-ins: {_why(exc)}")
                for key in batch:
                    found[key][1]["complete"] = False
            else:
                for key, rows in augmented.items():
                    found[key][1]["work"] = rows
        return found

    def _costs(
        self,
        key: str,
        before: Row,
        used: Counter[str],
        gaps: set[str],
        window: set[str],
        turns: TurnDays,
    ) -> None:
        """Replace only identified turns. Lost rows still count once, with a gap until they return."""
        earlier = part(self.last, "_turns", key)
        previous = set(part(self.last, "results", key).get("gaps", ()))
        retained: dict[str, dict[str, int]] = {}
        self.turns[key] = retained
        prior = part(before, "days")
        for day in (prior.keys() | used.keys() | gaps) & window:
            old = cast(list[Any], prior.get(day, [0, 0, 0, 0]))
            if (
                type(old) is not list
                or len(old) != 4
                or type(old[3]) is not int
                or old[3] < 0
            ):
                gaps.add(day)
                old = [0, 0, 0, 0]
            if (
                day not in used
                and day not in gaps
                and not old[3]
                and day not in previous
                and day not in earlier
            ):
                continue
            known = part(earlier, day)
            floor = known.pop("", 0)
            if not known and (old[3] and old[3] != used.get(day) or day in previous):
                # Pre-membership snapshots may overlap every fresh row. Keep
                # the larger observation, never add them or call it complete.
                floor = old[3]
            now = {
                identity: amount if whole else max(known.get(identity, 0), amount)
                for identity, (amount, whole) in turns.get(day, {}).items()
            }
            if lost := known.keys() - now.keys():
                gaps.add(day)
                now.update((identity, known[identity]) for identity in lost)
            total = max(floor, sum(now.values()), used[day])
            if floor or not now and day in previous:
                now[""] = floor
                gaps.add(day)
            if total >= _COUNT_LIMIT:
                total = old[3]
                gaps.add(day)
            used[day] = total
            retained[day] = now

    def projects(self) -> tuple[dict[str, Row], dict[str, Path]]:
        """What T3's projects here have brought, and where their repositories lie. A lost T3 store must not stop answers, releases and Git
        counts. A missing source supplies neither a new zero nor a withdrawal."""
        last = part(self.last, "projects")
        had_t3 = self.last.get("until", "") >= self.oldest and any(
            not key.startswith(OUTSIDE) for key in last
        )
        t3 = t3_of(self.oldest, day_of(self.end))
        if had_t3 and t3.turns is None:
            self.trouble.append("T3 unavailable: retaining previously observed usage")
        tokens = defaultdict[str, Counter[str]](Counter)
        window = {day_of(at) for at in range(self.start, self.end, DAY_S)}
        unknown = {key for key, missing in t3.gaps.items() if not missing <= window}
        recent = later(self.until, -_LATEST)
        examples = list[tuple[int, str, str, str]]()
        for thread, day, used in t3.used:
            if not (whose := t3.threads.get(thread)):
                continue
            if day not in window:
                unknown.add(whose)
                continue
            tokens[whose][day] += used
            if day > recent:
                examples.append((-used, thread, whose, day))
        for _, thread, whose, day in sorted(examples):
            rows = [*self.shown(whose, day, "tokens"), [thread, ""]]
            self.show(whose, day, {"tokens": rows[:SHOWN]})
        answers = _answers(self.config.state, self.start, t3.threads)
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
        evidence = self._evidence(known)
        for id_ in sorted(known.keys() | last.keys()):
            before = part(last, id_)
            gaps = t3.gaps.get(id_, set()) & window
            used = tokens[id_]
            if not id_.startswith(OUTSIDE):
                self._costs(
                    id_, before, used, gaps, window, (t3.turns or {}).get(id_, {})
                )
            if id_ in known:
                title, _ = known[id_]
                its, results = evidence[id_]
            elif used:
                title, its = before["name"], dict[str, Path]()
                results = dict[str, Any](v=1, complete=False, work=[], live=[])
                previous = part(self.last, "results", id_)
                for kind in ("work", "live", "ways"):
                    if kind in previous:
                        results[kind] = [
                            r
                            for r in previous[kind]
                            if self.start <= r["at"] < self.end
                        ]
            else:
                continue
            if id_ in unknown:
                self.trouble.append(f"{title}: turn with an invalid day")
            days = sorted({*used, *said[id_]})
            if (
                not (
                    days
                    or results["work"]
                    or results["live"]
                    or results.get("ways")
                    or id_ in unknown
                )
                and results["complete"]
            ):
                continue
            self.results[id_] = {
                **results,
                "tokens": id_ in t3.projects and id_ not in unknown,
                "gaps": sorted(gaps),
            }
            places |= {name: at for name, at in its.items() if name not in places}
            row = {day: [*said[id_].get(day, (0, 0, 0)), used[day]] for day in days}  # fmt: skip
            repos = sorted({*its, *self.unread[id_]}) or before.get("repos", [])
            found[id_] = {"name": title, "repos": repos, "days": row}
        return found, places

    def repositories(self, places: Mapping[str, Path]) -> dict[str, Row]:
        """How each of them went. Of one that can't be read what was known stays, and the next run counts what is missing."""
        last, found = part(self.last, "repos") if self.same else {}, dict[str, Row]()
        for name in set[str]().union(*self.unread.values()) - places.keys():
            known = part(last, name)
            if days := self.kept(part(known, "days"), part(known, "days")):
                found[name] = {**known, "days": days}
        for name, repo in places.items():
            before = part(last, name)
            try:
                # harness: allow-loop-io each repository once, and after the first night only its last days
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
    """Count the days that are over, and say what could not be read."""
    files.ensure_private_dir(file(config.state).parent, base=config.state)
    with files.exclusive_lock(file(config.state).with_name("count.lock"), timeout_s=600):  # fmt: skip
        night = _Night(config, now)
        projects, places = night.projects()
        results = result_rows.checked(night.results, projects, night.until)
        for key in night.results.keys() - results.keys():
            night.trouble.append(f"{projects[key]['name']}: invalid result data")
        costs = Counter({day: one for day, one in part(night.last, "spent").items() if day >= night.oldest})  # fmt: skip
        # The higher one: before there was this list, only what a night had sorted was noted.
        costs |= Counter(_took(config.state, night.oldest))
        row: Row = {
            **{"rule": RULE, "until": night.until},
            **{"since": night.last.get("since", night.until)},
            # Before that nobody noted what it took to sort by hand.
            "noted": night.last.get("noted", day_of(now)),
            **{"projects": projects, "repos": night.repositories(places)},
            **({"results": results} if results else {}),
            **{"examples": dict(night.examples), "spent": dict(costs)},
        }

        def write(last: Any) -> Any:
            # What somebody has done about a number can have been noted in the meantime, and `began` counts every hour.
            return (
                row
                | {"_turns": night.turns}
                | {key: part(last, key) for key in ("acted", "began")}
            )

        files.update_state(file(config.state), write)
        return own(config.state), night.trouble


def did(config: paths.HarnessPaths, number: str, what: str, now: float) -> None:
    """Somebody has acted on a number. Without that for 60 days it goes."""
    files.ensure_private_dir(file(config.state).parent, base=config.state)

    def write(last: Any) -> Any:
        return last | {"acted": part(last, "acted") | {number: [now, what]}}

    files.update_state(file(config.state), write)
