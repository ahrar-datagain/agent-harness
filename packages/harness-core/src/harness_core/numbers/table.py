"""The four numbers of all machines together: one row for each project, this week against the week before, and how sure that is.

Lower is better in all four. A difference counts only if days in another order would show one as large in fewer than 1 of 40 cases
(`sure.shuffled`). Whatever could make a week look better although it isn't doesn't count: a day that one of its machines hasn't told
yet, a day after which nothing went out, a fork."""

from __future__ import annotations

import datetime
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, neighbours, neighbours_list, paths, screen, threads
from harness_core.bench import sure
from harness_core.errors import HarnessError
from harness_core.numbers import days, lines
from harness_core.numbers.days import later

type Row = dict[str, Any]
type Case = tuple[float, ...]
BETTER: Final = "better"
WORSE: Final = "worse"
OPEN: Final = "can't be told yet"
NOTHING: Final = "nothing to count"
CHANCE: Final = 0.025
WEEK: Final = 7
LATE: Final = 3
"""If more days than that are missing of a machine, its name stands there."""
FEW: Final = 10
"""With fewer cases in both weeks a project isn't shown."""
ENOUGH: Final = 20
"""With fewer cases in one of the two weeks nothing is called better or worse."""
ALL: Final = "All projects together"
GOES: Final = 60
"""After so many days on which nobody has acted on a number, it goes."""


class Kind(NamedTuple):
    title: str
    of: str
    """What its cases are."""
    said: str
    keys: tuple[str, ...]
    """What is divided by what on each day, or the one list of hours."""
    times: float = 1
    lag: int = 0
    """So many days later it is known."""
    share: bool = False
    least: float = 0
    """A smaller value can't be. Tokens are counted where the threads are, so then others have done the work from another project."""

    def case(self, day: Row) -> Case:
        return tuple(day["hours"]) if self.keys == ("hours",) else (day[self.keys[0]], day[self.keys[1]])  # fmt: skip

    def many(self, cases: Iterable[Case]) -> int:
        return round(sum(sum(one) if self.keys == ("hours",) else one[1] for one in cases))  # fmt: skip

    def value(self, cases: Sequence[Case]) -> float | None:
        if self.keys == ("hours",):
            return _middle(cases)
        above, whole = (sum(one[n] for one in cases) for n in (0, 1))
        value = above * self.times / whole if whole else -1
        return value if value >= self.least else None


def _middle(cases: Sequence[Case]) -> float | None:
    """The middle value of all hours, as exactly as the steps in which they were counted."""
    steps = [sum(some) for some in zip(*cases, strict=True)]
    if not (half := sum(steps) / 2):
        return None
    for n, many in enumerate(steps):
        if many and half <= many:
            low = days.HOURS[n - 1] if n else 0.0
            high = days.HOURS[min(n, len(days.HOURS) - 1)]
            return low + (high - low) * half / many
        half -= many
    return None


KINDS: Final[dict[str, Kind]] = {
    "objections": Kind(
        "Objections, of 100 answers",
        "answers",
        "Of 100 answers of a person, {now} said that an agent had gone wrong.",
        ("objections", "answers"),
        times=100,
        share=True,
    ),
    "tokens": Kind(
        "Tokens for a change that went out, in millions",
        "changes",
        "Everybody in the project together read and wrote {now} million tokens for each change that went out.",
        ("tokens", "changes"),
        times=1e-6,
        # Ten steps of an agent read about as much.
        least=1,
    ),
    "hours": Kind(
        "Hours from made to on the main line",
        "changes",
        "Half of the changes were on the main line within {now} hours after they had been made.",
        ("hours",),
    ),
    "repaired": Kind(
        "Repaired within two days, of 100 changes",
        "changes",
        "Of 100 changes that went out, {now} had to be repaired or taken back within two days.",
        ("repaired", "judged"),
        times=100,
        lag=2,
        share=True,
    ),
}
_NO_HOURS: Final[list[int]] = [0] * (len(days.HOURS) + 1)
_EMPTY: Final[Row] = {**dict.fromkeys(("answers", "objections", "unsorted", "tokens", "changes", "judged", "repaired"), 0), "hours": _NO_HOURS}  # fmt: skip


@dataclass
class Project:
    name: str
    repos: set[str]
    until: str
    missing: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    """By machine: the days on which it was there and that it hasn't told yet. They count for nobody."""
    days: dict[str, Row] = field(default_factory=dict[str, Row])
    keys: tuple[str, ...] = tuple(KINDS)
    """What is counted of it."""
    examples: list[tuple[str, str, Row]] = field(default_factory=list[tuple[str, str, Row]])  # fmt: skip
    """The machine, the day, and what stands for that day."""

    def cases(self, kind: Kind, end: str, many: int) -> list[tuple[str, Case]]:
        """Of so many days up to this one, those on which there was anything."""
        # Before its first tokens nobody knows what a project has cost.
        first = min((day for day, row in self.days.items() if row["tokens"]), default="9")  # fmt: skip
        since = later(end, 1 - many)
        missing = set[str]().union(*self.missing.values())
        rows = [(day, kind.case(row)) for day, row in sorted(self.days.items()) if since <= day <= end and day not in missing and ("tokens" not in kind.keys or day >= first)]  # fmt: skip
        return [(day, case) for day, case in rows if any(case)]


class Number(NamedTuple):
    value: float | None
    before: float | None
    cases: int
    cases_before: int
    verdict: str
    until: str
    sentence: str


class Machine(NamedTuple):
    name: str
    heard: float
    said: Row


type Said = Mapping[str, Machine]


def everywhere(config: paths.HarnessPaths, now: float) -> dict[str, Machine]:
    """What each machine has counted, by its ID."""
    here, found = threads.machine(), dict[str, Machine]()
    with neighbours.opened(config.state) as db:
        if db:
            known = {id_: (name, heard) for id_, name, heard in db.execute("SELECT id, name, heard FROM machines")}  # fmt: skip
            rows = neighbours_list.parts(db, neighbours_list.NUMBERS)
            found = {one.machine: Machine(*known.get(one.machine, (one.machine, 0.0)), one.said) for one in rows if one.said.get("until")}  # fmt: skip
    if (mine := days.own(config.state)).get("until"):
        found[here] = Machine(neighbours.name_here(config.state) or "here", now, mine)
    return found


def _same(one: set[str], other: set[str]) -> bool:
    """One project can be a part of the other one's folder. Two that have a repository in common aren't one for that."""
    return len(one & other) > min(len(one), len(other)) / 2


def _untold(one: Machine, newest: str) -> set[str]:
    """The days since its last count on which it was still there. While it was off, nobody can have worked on it."""
    day, found = later(one.said["until"], 1), set[str]()
    while day <= min(newest, days.day_of(one.heard)):
        found.add(day)
        day = later(day, 1)
    return found


def together(said: Said) -> list[Project]:
    """A project on several machines is one, known by its repositories. Answers and tokens add up. What went out is taken from the
    machine that has looked most often in the last week, because the others have seen the same changes later or not at all."""
    if not said:
        return []
    newest, found = max(one.said["until"] for one in said.values()), list[Project]()
    rows = [(id_, own, one) for id_, machine in said.items() for own, one in machine.said["projects"].items() if one["repos"]]  # fmt: skip
    for id_, own, one in sorted(rows, key=lambda row: (-len(row[2]["repos"]), row[:2])):
        repos = {*one["repos"]}
        project = next((p for p in found if _same(p.repos, repos)), None)
        if not project:
            project = Project(one["name"], repos, newest)
            found.append(project)
        project.repos |= repos
        project.missing[said[id_].name] = _untold(said[id_], newest)
        for day, (answers, objections, unsorted, tokens) in one["days"].items():
            more = {"answers": answers, "objections": objections, "unsorted": unsorted, "tokens": tokens}  # fmt: skip
            _add(project, day, more)
        project.examples += _examples(said, id_, own)
    for project in found:
        for repo in sorted(project.repos):
            for id_, some in _went_out(said, repo, newest):
                project.missing.setdefault(said[id_].name, _untold(said[id_], newest))
                for day, (_, changes, judged, repaired, hours) in some.items():
                    more = {"changes": changes, "judged": judged, "repaired": repaired, "hours": hours}  # fmt: skip
                    _add(project, day, more)
                project.examples += [one for one in _examples(said, id_, repo) if one[1] in some]  # fmt: skip
    return found


def _went_out(said: Said, repo: str, newest: str) -> list[tuple[str, Row]]:
    """The days of a repository, each from one machine. If a project has moved, the days before the new place knew it come from the
    old one."""
    has = {id_: days.part(one.said, "repos", repo, "days") for id_, one in said.items()}
    since, found, first = later(newest, 1 - WEEK), list[tuple[str, Row]](), "9"

    def looks(id_: str) -> tuple[int, int, str]:
        rows = has[id_].items()
        return sum(row[0] for day, row in rows if day >= since), sum(row[0] for _, row in rows), id_  # fmt: skip

    for id_ in sorted((id_ for id_ in has if has[id_]), key=looks, reverse=True):
        if some := {day: row for day, row in has[id_].items() if day < first}:
            found.append((id_, some))
            first = min(some)
    return found


def all_(projects: Iterable[Project]) -> Project:
    """The answers of a person in all projects. A version of the harness reaches all at once, and a project may be too young to have a
    week before. The other numbers differ too much between projects to be one."""
    rows, answers = [*projects], ("answers", "objections", "unsorted")
    found = Project(ALL, set(), max((one.until for one in rows), default=""), keys=("objections",))  # fmt: skip
    for one in rows:
        found.missing |= one.missing
        found.examples += one.examples
        for day, its in one.days.items():
            _add(found, day, {key: its[key] for key in answers})
    return found


def _add(project: Project, day: str, more: Row) -> None:
    its = project.days.setdefault(day, {**_EMPTY})
    for key, one in more.items():
        its[key] = [a + b for a, b in zip(its[key], one, strict=True)] if key == "hours" else its[key] + one  # fmt: skip


def _examples(said: Said, id_: str, whose: str) -> list[tuple[str, str, Row]]:
    rows = days.part(said[id_].said, "examples", whose)
    return [(id_, day, some) for day, some in rows.items()]


@lru_cache(1024)
def _chance(key: str, before: tuple[Case, ...], now: tuple[Case, ...]) -> float | None:
    return sure.shuffled(before, now, KINDS[key].value)


def number(project: Project, key: str) -> Number:
    """This week against the week before it."""
    kind = KINDS[key]
    end = later(project.until, -kind.lag)
    now, before = (tuple(case for _, case in project.cases(kind, one, WEEK)) for one in (end, later(end, -WEEK)))  # fmt: skip
    new, old = kind.value(now), kind.value(before)
    word = NOTHING if new is None else OPEN
    if new is not None and old is not None and min(kind.many(now), kind.many(before)) >= ENOUGH:  # fmt: skip
        chance = _chance(key, before, now)
        if chance is not None and abs(chance) <= CHANCE:
            word = WORSE if chance > 0 else BETTER
    sentence = "Nothing to count in this week."
    if new is not None:
        was = f"The week before it was {amount(old)}" if old is not None else "There is no week before to compare it with"  # fmt: skip
        end_ = {BETTER: ", and that is more than chance.", WORSE: ", and that is more than chance."}.get(word, ". Whether that is more than chance can't be told yet." if old is not None else ".")  # fmt: skip
        sentence = f"{kind.said.format(now=amount(new))} {was}{end_}"
    return Number(new, old, kind.many(now), kind.many(before), word, end, sentence)


def amount(value: float | None) -> str:
    if value is None:
        return "none"
    return f"{value:.1f}" if 0 < value < 9.95 else f"{value:,.0f}"


def shown(project: Project) -> bool:
    return any(one.cases + one.cases_before >= FEW for one in (number(project, key) for key in project.keys if key != "repaired"))  # fmt: skip


def gone(said: Said) -> dict[str, str]:
    """By number: the day on which it goes, because nobody has acted on it for 60 days."""
    rows = [one.said for one in said.values()]
    since = min((row["since"] for row in rows), default="")
    if not since:
        return {}
    acted = {key: max((days.day_of(row["acted"][key][0]) for row in rows if key in row.get("acted", {})), default=since) for key in KINDS}  # fmt: skip
    return {key: later(max(since, day), GOES) for key, day in acted.items()}


def versions(config: paths.HarnessPaths) -> tuple[Path | None, list[tuple[str, float]]]:  # fmt: skip
    """Where the harness itself is developed on this machine, if it is, and the versions of it that went out, the oldest first."""
    kept = cast(Row, files.read_state(config.state / "checkout.json", default={}))
    at = Path(kept["path"]) if isinstance(kept.get("path"), str) else None
    try:
        return at, lines.moves(at) if at else []
    except HarnessError:
        return at, []


def data(config: paths.HarnessPaths) -> dict[str, Any]:
    """All of it, for `--json` and for a page: one small record for each project."""
    said = everywhere(config, time.time())
    ends, known = gone(said), together(said)
    until = max((one.said["until"] for one in said.values()), default="")
    keys = [key for key in KINDS if ends.get(key, "9") > until]
    found: list[Row] = []
    known.sort(key=lambda one: -sum(row["tokens"] for row in one.days.values()))
    for project in (all_(known), *known) if known else ():
        if not shown(project):
            continue
        numbers = {key: number(project, key) for key in keys if key in project.keys}
        found.append(
            {
                **{"project": project.name, "repos": sorted(project.repos)},
                "until": project.until,
                "missing": {
                    name: sorted(some) for name, some in project.missing.items() if some
                },
                "line": line(numbers),
                "numbers": {
                    key: {
                        **one._asdict(),
                        "title": KINDS[key].title,
                        "of": KINDS[key].of,
                    }
                    for key, one in numbers.items()
                },  # fmt: skip
                "unsorted": sum(
                    row["unsorted"]
                    for day, row in project.days.items()
                    if day > later(project.until, -WEEK)
                ),  # fmt: skip
                "days": [
                    {"day": day, **{key: _day(KINDS[key], row) for key in numbers}}
                    for day, row in sorted(project.days.items())
                ],  # fmt: skip
            }
        )
    costs = [(day, tokens) for one in said.values() for day, tokens in days.part(one.said, "spent").items()]  # fmt: skip
    week, last = later(until, 1 - WEEK) if until else "", later(until, 1 - 2 * WEEK) if until else ""  # fmt: skip
    out = Counter(days.day_of(at) for _, at in versions(config)[1])
    return {
        **{"until": until, "projects": found, "goes": ends},
        "versions": {
            day: many
            for day, many in sorted(out.items())
            if day > later(until, -days.KEPT)
        }
        if until
        else {},  # fmt: skip
        "little": sorted({project.name for project in known if not shown(project)}),
        "sorting": sum(tokens for day, tokens in costs if day >= week),
        "sorting_before": sum(tokens for day, tokens in costs if last <= day < week),
        "machines": {one.name: one.said["until"] for one in said.values()},
    }


def _day(kind: Kind, row: Row) -> float | None:
    case = kind.case(row)
    value = kind.value([case]) if any(case) else None
    return None if value is None else round(value, 2)


def line(numbers: Mapping[str, Number]) -> str:
    """One line about a project, for a person."""
    names = {"objections": "objections", "tokens": "tokens", "hours": "hours until it is out", "repaired": "repairs"}  # fmt: skip
    of = {word: [names[key] for key, one in numbers.items() if one.verdict == word] for word in (WORSE, BETTER)}  # fmt: skip
    said = [f"{word} in {' and '.join(some)}" for word, some in of.items() if some]
    if not said:
        return OPEN
    rest = sum(one.verdict == OPEN for one in numbers.values())
    return ", ".join(said) + (f", the other {rest} {OPEN}" if rest > 1 else f", the other one {OPEN}" if rest else "")  # fmt: skip


def text(found: Mapping[str, Any]) -> str:
    if not found["until"]:
        return "Nothing has been counted yet. The first night does it, and `harness numbers count` does it now."
    until = found["until"]
    said = [f"The week from {date(later(until, 1 - WEEK))} to {date(until)} against the week before. Lower is better in all four."]  # fmt: skip
    for one in cast(list[Row], found["projects"]):
        said.append(f"\n{screen.name(one['project'])}: {one['line']}")
        for number_ in one["numbers"].values():
            if number_["value"] is None and number_["before"] is None:
                continue
            before = f"before {amount(number_['before'])}, from {number_['cases_before']:,}" if number_["before"] is not None else "no week before"  # fmt: skip
            said.append(f"  {number_['title']:<48}{amount(number_['value']):>7}  {number_['verdict']:<18}({number_['cases']:,} {number_['of']}; {before})")  # fmt: skip
        if one["unsorted"]:
            said.append(f"  {one['unsorted']} answers of this week aren't sorted yet, because there was no room for it.")  # fmt: skip
        late = [f"{name} ({len(some)} days)" for name, some in one["missing"].items() if len(some) > LATE]  # fmt: skip
        if late:
            said.append(f"  Not counted, because they haven't been told yet: {screen.line(', '.join(late))}.")  # fmt: skip
    if stands := outstanding(found):
        said += ["", *stands]
    if found["little"]:
        said.append(f"\nToo little happened in: {screen.line(', '.join(found['little']))}.")  # fmt: skip
    for key, day in found["goes"].items():
        if day <= until:
            said.append(f"Gone since {date(day)}, because nobody had acted on it for {GOES} days: {KINDS[key].title}.")  # fmt: skip
        elif day <= later(until, 10):
            said.append(f"Goes on {date(day)} unless somebody acts on it (`harness numbers did {key} WHAT`): {KINDS[key].title}.")  # fmt: skip
    said.append(f"\nThe hours count to the main line, not to the moment when people can use it. The repairs are those of up to {date(later(until, -2))}.")  # fmt: skip
    if found["versions"]:
        week, before = (sum(many for day, many in found["versions"].items() if later(end, -WEEK) < day <= end) for end in (until, later(until, -WEEK)))  # fmt: skip
        said.append(f"{week} versions of the harness went out in this week, {before} in the one before.")  # fmt: skip
    said.append(f"Sorting the answers took {found['sorting']:,} tokens in this week, {found['sorting_before']:,} in the one before.")  # fmt: skip
    return "\n".join(said)


def date(day: str) -> str:
    return f"{datetime.date.fromisoformat(day):%-d %b}"


def outstanding(found: Mapping[str, Any]) -> list[str]:
    """At most three lines on what stands out, the worse ones first."""
    rows = [(one["project"], number_) for one in found["projects"] for number_ in one["numbers"].values() if number_["verdict"] in (WORSE, BETTER)]  # fmt: skip
    rows.sort(key=lambda row: (row[1]["verdict"] != WORSE, -abs((row[1]["value"] or 0) - row[1]["before"]) / max(1e-9, row[1]["before"])))  # fmt: skip
    return [f"{screen.name(name)}: {number_['sentence']}" for name, number_ in rows[:3]]
