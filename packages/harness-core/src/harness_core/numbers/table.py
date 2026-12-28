"""The four numbers and verified deliveries of each project across machines, this week against the week before.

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
from harness_core.numbers import began, days, lines, outcomes
from harness_core.numbers.days import later

type Row = dict[str, Any]
type Case = tuple[float, ...]
BETTER: Final = "better"
WORSE: Final = "worse"
OPEN: Final = "can't be told yet"
NOTHING: Final = "nothing to count"
CHANCE: Final = sure.CHANCE
WEEK: Final = 7
LATE: Final = 2
"""For so many days everybody waits for a machine that is there and hasn't told them. After that it has stopped counting, and the others are
held against themselves without it. Otherwise one that nobody looks after would leave all of them without a number for good."""
MUCH: Final = 0.1
"""If one that has stopped used at least so much of a project's tokens, their sum says nothing without it."""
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
    """A smaller value can be true of small changes, or others have done the work from another project: tokens are counted where the threads
    are. So it is shown, but nothing is called better or worse from one side of it to the other."""

    def case(self, day: Row) -> Case:
        return tuple(day["hours"]) if self.keys == ("hours",) else (day[self.keys[0]], day[self.keys[1]])  # fmt: skip

    def many(self, cases: Iterable[Case]) -> int:
        return round(sum(sum(one) if self.keys == ("hours",) else one[1] for one in cases))  # fmt: skip

    def value(self, cases: Sequence[Case]) -> float | None:
        if self.keys == ("hours",):
            return _middle(cases)
        above, whole = (sum(one[n] for one in cases) for n in (0, 1))
        # None at all for a change that is there: somebody else has made it.
        return (
            above * self.times / whole if whole and (above or not self.least) else None
        )

    def alike(self, one: float, other: float) -> bool:
        """Whether two values can be held against each other."""
        return (one < self.least) == (other < self.least)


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
        "Mended within two days, of 100 changes",
        "changes",
        # A model read 106 of them without knowing which: 47 were real repairs.
        "Of 100 changes that went out, {now} were mended by a small later one within two days. About half of these had a real fault, the others got a finishing touch.",
        ("repaired", "judged"),
        times=100,
        lag=2,
        share=True,
    ),
}
_NO_NUMBER: Final = "Nothing to count in this week."
_NO_HOURS: Final[list[int]] = [0] * (len(days.HOURS) + 1)
_EMPTY: Final[Row] = {**dict.fromkeys(("answers", "objections", "unsorted", "tokens", "changes", "counted", "judged", "repaired"), 0), "hours": _NO_HOURS}  # fmt: skip
"""`counted` are those of the changes that a machine has told which still counts. Of the others nobody says hours or repairs."""
type _Part = tuple[str, str, Row]
"""What a machine has told of a project: the machine, the project's ID there, and the row."""


@dataclass
class Project:
    name: str
    repos: set[str]
    until: str
    missing: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    """By machine: the days on which it was there and that it hasn't told yet. They count for nobody."""
    blank: dict[str, set[str]] = field(default_factory=dict[str, set[str]])
    """By number: the days that don't count for it because of that."""
    stopped: dict[str, str] = field(default_factory=dict[str, str])
    """By machine that no longer counts: the last day it has told. What it did has no part in what is compared."""
    days: dict[str, Row] = field(default_factory=dict[str, Row])
    keys: tuple[str, ...] = tuple(KINDS)
    """What is counted of it."""
    began: list[Row] = field(default_factory=list[Row])
    """What each machine knows of the conversations that began in it (`began`)."""
    examples: list[tuple[str, str, Row]] = field(default_factory=list[tuple[str, str, Row]])  # fmt: skip
    """The machine, the day, and what stands for that day."""
    parts: list[_Part] = field(default_factory=list[_Part])
    """The same project can have different names and IDs on different machines."""

    def cases(self, key: str, end: str, many: int) -> list[tuple[str, Case]]:
        """Of so many days up to this one, those on which there was anything."""
        kind = KINDS[key]
        # Before its first tokens nobody knows what a project has cost.
        first = min((day for day, row in self.days.items() if row["tokens"]), default="9")  # fmt: skip
        since = later(end, 1 - many)
        missing = self.blank.get(key, set[str]())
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


def silent(
    config: paths.HarnessPaths, now: float, counts: Said | None = None
) -> list[str]:
    """The machines that were there in the last week and have never counted: a Mac has no timer for it. What was done there is in no number."""
    with neighbours.opened(config.state) as db:
        if not db:
            return []
        rows = db.execute("SELECT id, name FROM machines WHERE heard > ?", (now - WEEK * days.DAY_S,)).fetchall()  # fmt: skip
    if counts is None:
        counts = everywhere(config, now)
    return sorted(name for id_, name in rows if id_ not in counts)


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


def _stopped(days_: set[str]) -> bool:
    return len(days_) > LATE


def _answered(one: Row) -> bool:
    return any(answers or unsorted for answers, _, unsorted, _ in one["days"].values())


def together(said: Said) -> list[Project]:
    """A project on several machines is one, known by its repositories. Answers and tokens add up. What went out is taken from the
    machine that has looked most often in the last week, because the others have seen the same changes later or not at all."""
    if not said:
        return []
    newest, found = max(one.said["until"] for one in said.values()), list[Project]()
    named = dict[str, Project]()
    untold = {id_: _untold(one, newest) for id_, one in said.items()}
    rows = [(id_, own, one) for id_, machine in said.items() for own, one in machine.said["projects"].items()]  # fmt: skip
    for id_, own, one in sorted(rows, key=lambda row: (-len(row[2]["repos"]), row[:2])):
        if repos := {*one["repos"]}:
            its = next((row for row in found if _same(row.repos, repos)), None)
            if not its:
                its = Project(one["name"], repos, newest)
                found.append(its)
            its.repos |= repos
        else:
            # Without Git only the name says on two machines that it is the same project.
            its = named.setdefault(one["name"], Project(one["name"], set(), newest))
        its.parts.append((id_, own, one))
        its.began.append(days.part(said[id_].said, "began", own))
    known = list[Project]()
    for project in (*found, *named.values()):
        # A machine may only report a release. Its evidence belongs to the ticket, but its late days
        # mustn't change the four numbers or the alarms of projects where nobody answered.
        parts = [part for part in project.parts if part[2]["days"] and (part[2]["repos"] or _answered(part[2]))]  # fmt: skip
        if (
            not project.repos
            and not parts
            and not any(
                own in (said[id_].said.get("results") or {})
                for id_, own, _ in project.parts
            )
        ):
            continue
        known.append(project)
        _worked(project, parts, said, untold)
        for repo in sorted(project.repos):
            _out(project, repo, said, untold, newest)
    return known


def _worked(project: Project, parts: Sequence[_Part], said: Said, untold: Mapping[str, set[str]]) -> None:  # fmt: skip
    """Answers and tokens, added up over the machines that count."""
    since = later(project.until, 1 - 2 * WEEK - KINDS["repaired"].lag)
    used = Counter[str]()
    for id_, _, one in parts:
        used[id_] += sum(row[3] for day, row in one["days"].items() if day >= since)
    for id_, own, one in parts:
        name, late = said[id_].name, untold[id_]
        if _stopped(late):
            # Whoever hasn't told anything of these two weeks has no part in them anyway.
            if any(day >= since for day in one["days"]):
                project.stopped[name] = said[id_].said["until"]
            if used[id_] >= MUCH * used.total() > 0:
                # Without it the sum would look small. So it counts as far as it goes, and after that nobody knows it.
                project.blank.setdefault("tokens", set()).update(late)
                for day, row in one["days"].items():
                    _add(project, day, {"tokens": row[3]})
            continue
        project.missing[name] = late
        for key in ("objections", "tokens"):
            project.blank.setdefault(key, set()).update(late)
        for day, (answers, objections, unsorted, tokens) in one["days"].items():
            more = {"answers": answers, "objections": objections, "unsorted": unsorted, "tokens": tokens}  # fmt: skip
            _add(project, day, more)
        project.examples += _examples(said, id_, own)


def _out(project: Project, repo: str, said: Said, untold: Mapping[str, set[str]], newest: str) -> None:  # fmt: skip
    """What went out of one repository. The days that nobody has told yet count for nobody. If they are too many, the repository has no part in it."""
    parts, last = _went_out(said, repo, newest)
    if not parts:
        return
    # As long as one of those who have it still counts, the others can sleep.
    late = {day for id_ in said if repo in said[id_].said["repos"] for day in untold[id_] if day > last}  # fmt: skip
    if _stopped(late):
        for id_, _ in parts:
            project.stopped.setdefault(said[id_].name, said[id_].said["until"])
        project.blank.setdefault("tokens", set()).update(late)
        for _, some in parts:
            for day, row in some.items():
                _add(project, day, {"changes": row[1]})
        return
    lag = KINDS["repaired"].lag
    known, _ = _went_out(said, repo, newest, lag)
    for key, its in (("tokens", late), ("hours", late), ("repaired", {later(day, -lag) for day in late})):  # fmt: skip
        project.blank.setdefault(key, set()).update(its)
    for id_, some in parts:
        if late:
            project.missing.setdefault(said[id_].name, late)
        for day, (_, changes, _, _, hours) in some.items():
            more = {"changes": changes, "counted": changes, "hours": hours}
            _add(project, day, more)
    for _, some in known:
        for day, (_, _, judged, repaired, _) in some.items():
            _add(project, day, {"judged": judged, "repaired": repaired})
    for key, rows in (("hours", parts), ("repaired", known)):
        project.examples += [(id_, day, {key: its[key]}) for id_, some in rows for _, day, its in _examples(said, id_, repo) if day in some and key in its]  # fmt: skip


def _went_out(said: Said, repo: str, newest: str, lag: int = 0) -> tuple[list[tuple[str, Row]], str]:  # fmt: skip
    """The days of a repository, each from one machine, and up to which day anybody knows them. If a project has moved, the days before the
    new place knew it come from the old one, and if a machine has stopped, those after it from another one. What was counted by another
    rule can't be held against ours. What is known only so many days later (`lag`) no machine knows of its own last days, but another one can
    know it by now."""
    has = {id_: days.part(one.said, "repos", repo, "days") for id_, one in said.items() if one.said.get("rule", 1) == days.RULE}  # fmt: skip
    since, found, told = later(newest, 1 - WEEK), list[tuple[str, Row]](), list[tuple[str, str]]()  # fmt: skip

    def looks(id_: str) -> tuple[int, int, str]:
        rows = has[id_].items()
        return sum(row[0] for day, row in rows if day >= since), sum(row[0] for _, row in rows), id_  # fmt: skip

    for id_ in sorted((id_ for id_ in has if has[id_]), key=looks, reverse=True):
        end = later(said[id_].said["until"], -lag)
        if some := {day: row for day, row in has[id_].items() if day <= end and not any(first <= day <= last for first, last in told)}:  # fmt: skip
            found.append((id_, some))
        told.append((min(has[id_]), end))
    return found, max((last for _, last in told), default="")


def all_(projects: Iterable[Project]) -> Project:
    """The answers of a person in all projects. A version of the harness reaches all at once, and a project may be too young to have a
    week before. The other numbers differ too much between projects to be one."""
    rows, answers = [*projects], ("answers", "objections", "unsorted")
    found = Project(ALL, set(), max((one.until for one in rows), default=""), keys=("objections",))  # fmt: skip
    for one in rows:
        found.missing |= one.missing
        found.stopped |= one.stopped
        found.blank.setdefault("objections", set()).update(
            one.blank.get("objections", ())
        )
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


def around(config: paths.HarnessPaths, day: str) -> Number | None:
    """How often people object in all projects together, the week before a day on which something was changed against the last week since.
    The day itself belongs to neither. Nothing if nobody has counted yet."""
    known = together(everywhere(config, time.time()))
    return number(all_(known), "objections", day) if known else None


def number(project: Project, key: str, changed: str = "") -> Number:
    """This week against the week before it, or against the one before the day on which something was changed."""
    kind = KINDS[key]
    end = later(project.until, -kind.lag)
    many, last = WEEK, later(end, -WEEK)
    if changed:
        many, last = days_since(changed, end), later(changed, -1)
    now = tuple(case for _, case in project.cases(key, end, many))
    before = tuple(case for _, case in project.cases(key, last, WEEK))
    new, old = kind.value(now), kind.value(before)
    word = NOTHING if new is None else OPEN
    alike = new is not None and old is not None and kind.alike(new, old)
    if alike and min(kind.many(now), kind.many(before)) >= ENOUGH:
        chance = _chance(key, before, now)
        if chance is not None and abs(chance) <= CHANCE:
            word = WORSE if chance > 0 else BETTER
    sentence = _nothing(project, key, end, many) if new is None else ""
    if new is not None:
        was = f"The week before{' that day' if changed else ''} it was {amount(old)}" if old is not None else "There is no week before to compare it with"  # fmt: skip
        end_ = {BETTER: ", and that is more than chance.", WORSE: ", and that is more than chance."}.get(word, ". Whether that is more than chance can't be told yet." if old is not None else ".")  # fmt: skip
        if old is not None and not alike:
            end_ = f". In one of the two weeks it is less than {kind.least:.0f} million: then others have often done the work from another project, so this can't be compared."  # fmt: skip
        sentence = f"{kind.said.format(now=amount(new))} {was}{end_}"
    return Number(new, old, kind.many(now), kind.many(before), word, end, sentence)


def days_since(changed: str, end: str) -> int:
    """How many days up to this one count as those since a change: the last seven, and none before the day after it."""
    return max(0, min(WEEK, round((days.begins(end) - days.begins(changed)) / days.DAY_S)))  # fmt: skip


def _nothing(project: Project, key: str, end: str, many: int) -> str:
    """Why there is no number for so many days up to this one. Nothing that is missing may look like a good one."""
    if not many:
        return (
            "The days since then aren't counted yet: each night counts the one before."
        )
    week = [row for day, row in project.days.items() if later(end, 1 - many) <= day <= end]  # fmt: skip
    if not any(day not in project.blank.get(key, ()) for day in (later(end, -n) for n in range(many))):  # fmt: skip
        return "Nobody has told these days yet."
    if key == "objections" and any(row["unsorted"] for row in week):
        return "The answers of this week aren't sorted yet."
    if key == "tokens" and any(row["changes"] for row in week):
        return "Changes went out, but no tokens are known for them: only T3 counts tokens, and only in the project in which a thread is."  # fmt: skip
    if key in ("hours", "repaired") and any(row["changes"] for row in week) and not any(row["counted"] for row in week):  # fmt: skip
        return "Changes went out, but the machine that counted them no longer does."
    if key == "hours" and any(row["changes"] for row in week):
        return "Changes went out, but nobody here looked at the server often enough to know when."  # fmt: skip
    if key == "repaired" and any(row["changes"] for row in week):
        return "Changes went out, but nothing after them that could have repaired one."
    return _NO_NUMBER


def amount(value: float | None) -> str:
    if value is None:
        return "none"
    if 0 < value < 0.05:
        return "<0.1"
    return f"{value:.1f}" if 0 < value < 9.95 else f"{value:,.0f}"


def shown(project: Project) -> bool:
    """Whether enough has happened in it. Answers that nobody has sorted yet have happened too."""
    since = later(project.until, -2 * WEEK)
    waiting = sum(row["unsorted"] for day, row in project.days.items() if day > since)
    many = {key: one.cases + one.cases_before for key in project.keys if (one := number(project, key))}  # fmt: skip
    many["objections"] += waiting
    return any(one >= FEW for key, one in many.items() if key != "repaired")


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


def _outcomes(project: Project, said: Said) -> Row:
    """Keep every known token, including work on machines left out of the four numbers.

    A late report can still tell us about a delivery or a withdrawal. It can't tell us the whole week.
    """
    first = later(project.until, 1 - 2 * WEEK)
    reports = list[Row | None]()
    tokens = Counter[str]()
    missing: set[str] = set()
    legacy: set[str] = set()
    for id_, own, one in project.parts:
        host = said[id_]
        machine = host.said
        missing.update(_untold(host, project.until))
        results = cast(Row, machine.get("results") or {})
        report = cast(Row | None, results.get(own))
        if report is None:
            legacy.update(one["days"])
        else:
            reports.append(report)
        for day, row in one["days"].items():
            if first <= day <= project.until:
                tokens[day] += row[3]
    return outcomes.compare(
        reports,
        {day: {"tokens": used} for day, used in tokens.items()},
        project.until,
        missing=missing,
        legacy=legacy,
    )


def data(config: paths.HarnessPaths) -> dict[str, Any]:
    """All of it, for `--json` and for a page: one small record for each project."""
    now = time.time()
    said = everywhere(config, now)
    quiet = silent(config, now, said)
    ends, known = gone(said), together(said)
    until = max((one.said["until"] for one in said.values()), default="")
    keys = [key for key in KINDS if ends.get(key, "9") > until]
    found: list[Row] = []
    little, little_began, little_outcomes = set[str](), list[Row](), list[Row]()
    known.sort(key=lambda one: -sum(row["tokens"] for row in one.days.values()))
    for project in (all_(known), *known) if known else ():
        delivery = _outcomes(project, said) if project.parts else {}
        if not shown(project):
            if project.parts:
                little.add(project.name)
                if row := began.told(project.began, project.until):
                    little_began.append({"project": project.name, **row})
                if delivery:
                    little_outcomes.append(
                        {
                            "project": project.name,
                            "repos": sorted(project.repos),
                            **delivery,
                        }
                    )
            continue
        numbers = {key: number(project, key) for key in keys if key in project.keys}
        found.append(
            {
                **{"project": project.name, "repos": sorted(project.repos)},
                "until": project.until,
                "missing": {
                    name: sorted(some) for name, some in project.missing.items() if some
                },
                "stopped": project.stopped,
                # Seen too late to say when they went out, in this week.
                "no_hours": sum(
                    row["counted"] - sum(row["hours"])
                    for day, row in project.days.items()
                    if later(project.until, -WEEK) < day <= project.until
                ),
                "line": line(numbers),
                "began": began.told(project.began, project.until),
                "outcomes": delivery,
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
    noted = max((one.said.get("noted", until) for one in said.values() if any(p["days"] for p in one.said["projects"].values())), default="")  # fmt: skip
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
        "little": sorted(little),
        "little_began": little_began,
        "little_outcomes": little_outcomes,
        "sorting": sum(tokens for day, tokens in costs if day >= week),
        "sorting_before": sum(tokens for day, tokens in costs if last <= day < week),
        # Before that day nobody noted it when somebody sorted by hand.
        "sorting_since": noted if noted > last else "",
        "silent": quiet,
        "older": sorted(
            one.name
            for one in said.values()
            if one.said.get("rule", 1) != days.RULE and one.said["repos"]
        ),  # fmt: skip
        "machines": {one.name: one.said["until"] for one in said.values()},
    }


def _day(kind: Kind, row: Row) -> float | None:
    case = kind.case(row)
    value = kind.value([case]) if any(case) else None
    return None if value is None else round(value, 2)


def line(numbers: Mapping[str, Number]) -> str:
    """One line about a project, for a person."""
    names = {"objections": "objections", "tokens": "tokens", "hours": "hours until it is out", "repaired": "changes that had to be mended"}  # fmt: skip
    of = {word: [names[key] for key, one in numbers.items() if one.verdict == word] for word in (WORSE, BETTER)}  # fmt: skip
    said = [f"{word} in {' and '.join(some)}" for word, some in of.items() if some]
    if not said:
        return OPEN
    rest = sum(one.verdict == OPEN for one in numbers.values())
    return ", ".join(said) + (f", the other {rest} {OPEN}" if rest > 1 else f", the other one {OPEN}" if rest else "")  # fmt: skip


def _delivery(row: Row, *, detail: bool) -> str:
    """One pair per measure, including partial observations when a total can't be given."""
    if not row:
        return ""
    weeks = row["now"], row["before"]
    states = {
        "via_handin": "verified via desk hand-in",
        "open": "open",
        "unknown": "unconfirmed",
        "failed": "failed",
        "reopened": "reopened",
        "withdrawn": "withdrawn",
        "rolled_back": "rolled back",
        "unlinked": "live revisions without an accepted match",
        "serious": "serious misses",
    }
    if not detail and not any(
        week["verified"] is not None
        or week["accepted"] is not None
        or week["observed_verified"]
        or week["observed_accepted"]
        or any(week[key] for key in states)
        for week in weeks
    ):
        return ""

    def show(week: Row, key: str) -> str:
        value = week[key]
        if value is None or (key in states and not value and "no_work" in week["gaps"]):
            seen = week.get(f"observed_{key}")
            return f"? ({seen:,} seen)" if seen else "?"
        if isinstance(value, int):
            return f"{value:,}"
        return f"{value:,.2f}" if key == "per_day" else amount(value)

    def pair(key: str) -> str:
        return " / ".join(show(week, key) for week in weeks)

    live = f"{pair('verified')} verified live"
    if any(week["per_day"] is not None for week in weeks):
        live += f" ({pair('per_day')} per day)"
    fields = [live, f"{pair('accepted')} technically accepted"]
    if any(week["observed_verified"] for week in weeks):
        fields.append(
            f"median delivery {pair('median_hours')} h ({pair('timed')} timed)"
        )
    fields.append(f"{pair('tokens')} tokens")
    if any(week["tokens_per_verified"] is not None for week in weeks):
        fields[-1] += f" ({pair('tokens_per_verified')} per delivery)"
    if any(week["minimum_tokens_per_verified"] is not None for week in weeks):
        fields[-1] += (
            f" (at least {pair('minimum_tokens_per_verified')} per delivery from recorded usage)"
        )
    notes = [
        f"{pair(key)} {name}"
        for key, name in states.items()
        if any(week[key] for week in weeks)
    ]
    labels = {
        "legacy": "older report",
        "no_work": "no work evidence",
        "live": "live check",
        "proof": "acceptance proof",
    }
    for when, week in zip(("this week", "before"), weeks, strict=True):
        gaps = [
            labels.get(gap, gap)
            for gap in cast(list[str], week["gaps"])
            if gap != "unlinked"
        ]
        if gaps:
            notes.append(f"gaps {when} ({screen.line(', '.join(gaps))})")
        if detail and week["token_gaps"]:
            notes.append(
                f"missing tokens on {screen.line(', '.join(week['token_gaps']))}"
            )
    if not row["comparable"]:
        notes.append("weeks not comparable")
    return ", ".join(fields) + (f"\n    {', '.join(notes)}" if notes else "")


def text(found: Mapping[str, Any], *, detail: bool = False) -> str:
    if not found["until"]:
        return "Nothing has been counted yet. The first night does it, and `harness numbers count` does it now."
    until = found["until"]
    said = [f"The week from {date(later(until, 1 - WEEK))} to {date(until)} against the week before. Lower is better in all four."]  # fmt: skip
    tickets = False
    for one in cast(list[Row], found["projects"]):
        said.append(f"\n{screen.name(one['project'])}: {one['line']}")
        for number_ in one["numbers"].values():
            if number_["value"] is None and number_["before"] is None:
                continue
            before = f"before {amount(number_['before'])}, from {number_['cases_before']:,}" if number_["before"] is not None else "no week before"  # fmt: skip
            said.append(f"  {number_['title']:<48}{amount(number_['value']):>7}  {number_['verdict']:<18}({number_['cases']:,} {number_['of']}; {before})")  # fmt: skip
        if delivery := _delivery(one.get("outcomes", {}), detail=detail):
            tickets = True
            said.append(f"  Tickets  {delivery}")
        said += began.shown(one["began"])
        if one["unsorted"]:
            said.append(f"  {one['unsorted']} answers of this week aren't sorted yet, so they are in no number. A model does it each night: `harness bench label` says why it can't.")  # fmt: skip
        if one["no_hours"] > 0:
            said.append(f"  Of {one['no_hours']:,} changes of this week nobody knows when they went out: they came with a fetch after a long break. They have no hours.")  # fmt: skip
        for key, number_ in one["numbers"].items():
            if number_["value"] is None and number_["sentence"] != _NO_NUMBER:
                said.append(f"  {KINDS[key].title}: {number_['sentence'][0].lower()}{number_['sentence'][1:]}")  # fmt: skip
        late = [f"{name} ({len(some)} {'day' if len(some) == 1 else 'days'})" for name, some in one["missing"].items() if some]  # fmt: skip
        if late:
            said.append(f"  These days don't count yet, because they haven't been told: {screen.line(', '.join(late))}.")  # fmt: skip
        if one["stopped"]:
            stopped = [f"{name} since {date(day)}" for name, day in one["stopped"].items()]  # fmt: skip
            said.append(f"  Left out of both weeks, because it no longer counts: {screen.line(', '.join(stopped))}.")  # fmt: skip
    if stands := outstanding(found):
        said += ["", *stands]
    if found["little"]:
        said.append(
            f"\nToo few cases for the four numbers in {screen.line(', '.join(found['little']))}."
        )
        for one in found.get("little_outcomes", []):
            if delivery := _delivery(one, detail=detail):
                tickets = True
                said.append(f"  {screen.name(one['project'])} tickets  {delivery}")
        for one in found["little_began"]:
            said += [f"{screen.name(one['project'])}:", *began.shown(one)]
    if tickets:
        said.insert(
            1,
            "Tickets show this week / week before. ? means unknown. Only confirmed serious misses count. User acceptance and impact are unmeasured.",
        )
    for key, day in found["goes"].items():
        if day <= until:
            said.append(f"Gone since {date(day)}, because nobody had acted on it for {GOES} days: {KINDS[key].title}.")  # fmt: skip
        elif day <= later(until, 10):
            said.append(f"Goes on {date(day)} unless somebody acts on it (`harness numbers did {key} WHAT`): {KINDS[key].title}.")  # fmt: skip
    said.append(f"\nGit hours end at the main line. Mended ones are those of up to {date(later(until, -2))}, and about half of them had a real fault.")  # fmt: skip
    if found["older"]:
        said.append(f"Counted by an older rule, so what went out isn't shown from there until it has counted anew: {screen.line(', '.join(found['older']))}.")  # fmt: skip
    if found["versions"]:
        week, before = (sum(many for day, many in found["versions"].items() if later(end, -WEEK) < day <= end) for end in (until, later(until, -WEEK)))  # fmt: skip
        said.append(f"{week} versions of the harness went out in this week, {before} in the one before.")  # fmt: skip
    if found["silent"]:
        said.append(f"Nothing is counted on: {screen.line(', '.join(found['silent']))}. What was done there is in no number.")  # fmt: skip
    since = f" Before {date(found['sorting_since'])} nobody noted what was sorted by hand, so it was more." if found["sorting_since"] else ""  # fmt: skip
    said.append(f"Sorting the answers took {found['sorting']:,} tokens in this week, {found['sorting_before']:,} in the one before.{since}")  # fmt: skip
    return "\n".join(said)


def date(day: str) -> str:
    return f"{datetime.date.fromisoformat(day):%-d %b}"


def outstanding(found: Mapping[str, Any]) -> list[str]:
    """At most three lines on what stands out, the worse ones first."""
    rows = [(one["project"], number_) for one in found["projects"] for number_ in one["numbers"].values() if number_["verdict"] in (WORSE, BETTER)]  # fmt: skip
    rows.sort(key=lambda row: (row[1]["verdict"] != WORSE, -abs((row[1]["value"] or 0) - row[1]["before"]) / max(1e-9, row[1]["before"])))  # fmt: skip
    return [f"{screen.name(name)}: {number_['sentence']}" for name, number_ in rows[:3]]
