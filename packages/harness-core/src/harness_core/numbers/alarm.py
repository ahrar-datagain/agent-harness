"""A version that has made something worse is found by itself: whoever leads the harness gets one line, and nobody hears of a good one.

It rings if a number was worse on its two newest days than in the two weeks before, by more than chance, and versions went out from the
day before on. Only the machine that keeps the commits of all looks, because it has the numbers and the versions of all."""

from __future__ import annotations

from typing import Any, Final, NamedTuple, cast

from harness_core import (
    calm_git,
    desk,
    files,
    move_t3,
    paths,
    screen,
    shared,
    who_hears,
)
from harness_core.bench import sure
from harness_core.errors import HarnessError
from harness_core.numbers import days, table
from harness_core.numbers.days import later

_BEFORE: Final = 14
_ENOUGH: Final = 8
"""With fewer cases a day says nothing."""
_OLD: Final = 3
"""Two days that are older than that are no news."""
_LISTED: Final = 30
_PART: Final = "numbers"


class Ring(NamedTuple):
    project: table.Project
    key: str
    first: str
    last: str
    before: float
    now: float

    @property
    def name(self) -> str:
        return f"{self.project.name}/{self.key}"


def worse(project: table.Project, key: str, until: str = "") -> Ring | None:
    """Whether the two newest days are worse than those before, as it was known at the end of a day."""
    kind = table.KINDS[key]
    end = later(until or project.until, -kind.lag)
    rows = [row for row in project.cases(key, end, _BEFORE + 2) if kind.many([row[1]]) >= _ENOUGH]  # fmt: skip
    before, two = [case for _, case in rows[:-2]], [case for _, case in rows[-2:]]
    if len(two) < 2 or rows[-2][0] <= later(end, -_OLD):
        return None
    was, now = kind.value(before), kind.value(two)
    if was is None or now is None or not kind.alike(was, now) or not all((kind.value([case]) or 0) > was for case in two):  # fmt: skip
        return None
    chance = sure.shuffled(before, two, kind.value)
    if chance is None or not 0 < chance <= table.CHANCE:
        return None
    if kind.share and sure.share(round(sum(case[0] for case in two)), kind.many(two))[0] * kind.times <= was:  # fmt: skip
        return None
    return Ring(project, key, rows[-2][0], rows[-1][0], was, now)


def rings(said: table.Said) -> list[Ring]:
    """What has got worse now, without what somebody has seen to since."""
    ends, found, known = table.gone(said), list[Ring](), table.together(said)
    # A version reaches all projects at once, and in all of them together it shows sooner in what a person says.
    for project in (table.all_(known), *known) if known else ():
        for key in project.keys:
            if key == "objections" and project.name != table.ALL:
                continue
            one = worse(project, key) if ends[key] > project.until else None
            acted = max((days.part(m.said, "acted").get(key, [0])[0] for m in said.values()), default=0)  # fmt: skip
            # What was done has to have had both days to show.
            if one and days.day_of(acted) < one.first:
                found.append(one)
    return sorted(found, key=lambda one: -(one.now / max(one.before, 1e-9)))


# ---- What it can have been ----------------------------------------------------------------------------------------------


def versions(config: paths.HarnessPaths, one: Ring) -> list[tuple[float, str, str]]:
    """The versions of the harness from the day before the first of the two on, until its end: when, which, and what was in it."""
    at, moved = table.versions(config)
    if not at:
        return []
    try:
        since, end = days.begins(later(one.first, -1)), days.begins(later(one.first, 1))
        out = [(when, commit) for commit, when in moved if since <= when < end]
        before = [commit for commit, when in moved if when < since]
        if not out:
            return []
        range_ = f"{before[-1]}..{out[-1][1]}" if before else out[-1][1]
        raw = calm_git.look(at, "log", "--first-parent", "--format=%H %s", range_)
    except HarnessError:
        return []
    said = dict(row.split(" ", 1) for row in raw.decode(errors="replace").splitlines() if " " in row)  # fmt: skip
    return [(when, commit, said.get(commit, "")) for when, commit in out]


def look(config: paths.HarnessPaths, now: float) -> list[Ring]:
    """Put it on the desk of whoever leads the harness, or take it away again. It is the same line until something new gets worse."""
    if (place := shared.place(config)) and not place.here:
        return []
    said, developed = table.everywhere(config, now), table.versions(config)[0]
    found = [one for one in rings(said) if not developed or versions(config, one)]
    note = days.file(config.state).with_name("rung.json")
    rung = cast(dict[str, Any], files.read_state(note, default={}))
    names = sorted(one.name for one in found)
    if not found or not {*names} <= {*rung.get("of", ())}:
        rung = {"of": names, "text": _text(config, found) if found else ""}
    # Said again each night: if nobody led the harness yesterday, somebody hears it today.
    who_hears.matter(config.state, _PART, "THE NUMBERS", str(rung["text"]))
    who_hears.matter(config.state, f"{_PART}-go", "THE NUMBERS", _goes(said, days.day_of(now)))  # fmt: skip
    who_hears.matter(config.state, f"{_PART}-stopped", "THE NUMBERS", _stopped(said))
    files.update_state(note, lambda _: cast(Any, rung))
    return found


def _goes(said: table.Said, today: str) -> str:
    """A number on which nobody acts says so itself, a week before it goes."""
    ends = {key: day for key, day in table.gone(said).items() if today < day <= later(today, 7)}  # fmt: skip
    if not ends:
        return ""
    when = table.date(min(ends.values()))
    return f"Nobody has acted on {', '.join(ends)} (harness numbers), so it goes on {when}. To keep one: harness numbers did {min(ends)} WHAT"


def _stopped(said: table.Said) -> str:
    """A machine that is there and no longer counts is left out of the numbers. That is only right for as long as nobody can repair it."""
    out = dict[str, str]()
    for project in table.together(said):
        out |= project.stopped
    if not out:
        return ""
    named = ", ".join(f"{screen.name(name)} (since {table.date(day)})" for name, day in sorted(out.items()))  # fmt: skip
    return f"Counts no longer although it is there, so its work is in no number: {named}. There: harness numbers count"[: desk.LETTERS]  # fmt: skip


def _text(config: paths.HarnessPaths, found: list[Ring]) -> str:
    one, *rest = found
    out = versions(config, one)
    said = (
        f"Worse on {table.date(one.first)} and {table.date(one.last)} than in the two weeks before, {screen.name(one.project.name)}: "
        f"{table.KINDS[one.key].title}, {table.amount(one.now)} instead of {table.amount(one.before)}."
    )
    also = f" And {len(rest)} more." if rest else ""
    many, what = "", ""
    if out:
        _, commit, what = out[-1]
        many = f" {len(out)} versions can be the cause, the last {commit[:9]}" if len(out) > 1 else f" Since version {commit[:9]}"  # fmt: skip
    end = " What was in them, and three examples: harness numbers why"
    room = desk.LETTERS - len(said) - len(also) - len(many) - len(end) - 4
    title = f' "{screen.line(what)[:room]}"' if what and room > 20 else ""
    return f"{said}{also}{many}{title}{'.' if many else ''}{end}"[: desk.LETTERS]


def why(config: paths.HarnessPaths, one: Ring) -> str:
    """All of it: the two days, the versions that can have done it, and three examples to read."""
    kind = table.KINDS[one.key]
    said = [f"{screen.name(one.project.name)}: {kind.title}, {table.amount(one.now)} on {table.date(one.first)} and {table.date(one.last)} instead of {table.amount(one.before)} in the two weeks before."]  # fmt: skip
    said.append("\nThree examples:")
    said += [f"  {line}" for line in examples(one)[:3]] or ["  none left"]
    if out := versions(config, one):
        said.append(f"\n{len(out)} versions went out from {table.date(later(one.first, -1))} until the end of {table.date(one.first)} (UTC), the newest first:")  # fmt: skip
        said += [f"  {commit[:9]}  {screen.line(what)}" for _, commit, what in out[: -_LISTED - 1 : -1]]  # fmt: skip
        if len(out) > _LISTED:
            said.append(f"  and {len(out) - _LISTED} more, down to {out[0][1][:9]}")
    else:
        said.append("\nNo version of the harness is known here that went out shortly before.")  # fmt: skip
    said.append(f"\nWhen something was done about it: harness numbers did {one.key} WHAT")  # fmt: skip
    return "\n".join(said)


def examples(one: Ring) -> list[str]:
    """The newest first, and nothing twice."""
    found = dict[str, tuple[str, str, str]]()
    for machine, day, some in one.project.examples:
        for first, second in some.get(one.key, ()) if day in (one.first, one.last) else ():  # fmt: skip
            match one.key:
                case "objections":
                    text = f"the answer at {days.clock(float(second))} in {move_t3.link(machine, first)}"  # fmt: skip
                case "tokens":
                    text = f"one of those that used most: {move_t3.link(machine, first)}"  # fmt: skip
                case "repaired":
                    text = f"`git show {first[:12]}` was mended by `git show {second[:12]}`"  # fmt: skip
                case _:
                    text = f"one of those that waited longest: `git show {first[:12]}`"  # fmt: skip
            found[first] = max(found.get(first, ("", "", "")), (day, second, text))
    return [f"{table.date(day)}, {text}" for day, _, text in sorted(found.values(), reverse=True)]  # fmt: skip
