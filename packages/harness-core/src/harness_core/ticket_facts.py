"""What is known of the work on each ticket, out of what all machines have told: who works on it, what they have said and handed in,
what a reader found, and whether it is live.

What a machine forgets, because a thread is closed or an agent has said something else since, is remembered here. So a hand-in stays
known until it is live, whatever becomes of the one who wrote it."""

import re
import time
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

from harness_core import (
    desk,
    goes_on,
    live,
    migration_map,
    neighbours,
    neighbours_list,
    older,
    older_git,
    parity,
    readings,
    threads,
    who_has,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.threads import Address
from harness_core.ticket_shows import ELSEWHERE, Facts, Who

_LINK: Final = re.compile(r"https?://[^\s<>()\"'`]+[^\s<>()\"'`.,;:!?]")
KEPT_S: Final = 60 * 86_400
_MOST: Final = 0.9
"""Of the lines that a piece has added so many have to stand in a version that has taken it in. Counted on 41 pieces: right after it came
it was 95 % and more, days later 66 % at the least, and 26 % at the most of those that never came."""
_ENOUGH, _SHORT, _FILES = 10, 11, 150
_EARLY_S: Final = 120
"""Clocks differ, and an order arrives some seconds before anybody can note it."""
_LINE: Final = ("sender", "unit", "lead", "ready", "text", "unchecked", "branch", "tip", "file", "at", "when", "asked", "seen", "different")  # fmt: skip


def remembers(world: desk.World, of: Row) -> Row:
    """Which thread worked on which ticket, and since when. `of` is what was known, and it is brought up to date."""
    for machine, (shift, said) in world.tickets.items():
        for id_, one in said.get("threads", {}).items():
            title = world.titles.get((machine, id_), ("", 0))[0]
            if one["helps"] or goes_on.reads(title):
                # Whoever helps or reads is no reason to say who builds it.
                continue
            its: Row = of.setdefault(neighbours_list.join((machine, id_)), {"on": []})
            if not its["on"] or its["on"][-1][0] != one["ticket"]:
                its["on"].append([one["ticket"], one["since"] + shift])
            # `EXPECTED DATES (ABC-7, second part) · …` is EXPECTED DATES.
            its |= {
                "name": re.sub(r"\s*\([^)]*$", "", desk.unit_of(title)),
                "steps": one["steps"],
                "at": world.at,
            }
    for name in list(of):
        if world.at - of[name].get("at", world.at) > KEPT_S:
            del of[name]
    return of


def gather(state: Path, world: desk.World, of: Row, kept: Mapping[str, Row], now: float) -> dict[str, Facts]:  # fmt: skip
    """The facts of each ticket on which somebody works or has worked. What a hand-in said is noted in `kept`."""
    on: defaultdict[str, list[tuple[Address, float, float, Row]]] = defaultdict(list)
    for name, its in of.items():
        turns: list[tuple[str, float]] = [(key, float(at)) for key, at in its["on"]]
        for (key, since), after in zip(turns, [*turns[1:], ("", 0.0)], strict=True):
            on[key].append((neighbours.address(name), since, after[1], its))
    lines: defaultdict[Address, list[desk.Line]] = defaultdict(list)
    asks: defaultdict[Address, list[desk.Ask]] = defaultdict(list)
    read: defaultdict[Address, list[readings.Reading]] = defaultdict(list)
    for line in world.lines:
        lines[threads.follow(world.moves, line.sender)].append(line)
    for ask in world.asks:
        if world.open(ask):
            sender = threads.follow(world.moves, ask.sender)
            asks[sender].append(ask._replace(sender=sender))
    with suppress(*readings.broken()):
        for one in sorted(readings.known(state, world, now).readings, key=lambda one: one.when):  # fmt: skip
            if one.state != readings.VOID:
                read[threads.follow(world.moves, one.writer)].append(one)
    machines = {name for name, _ in world.told.values()}
    units = {desk.unit_of(title) for title, _ in world.titles.values()} | {line.unit for line in world.lines}  # fmt: skip
    # A name in capitals is one of ours. A word with which a sentence begins is not.
    units = {name for name in units if name.isupper() and len(name) > 2}
    pages: defaultdict[str, dict[str, float]] = defaultdict(dict)
    for shift, told in world.tickets.values():
        for key, some in told.get("pages", {}).items():
            pages[key] |= {link: at + shift for link, at in some}
    found: dict[str, Facts] = {}
    versions = _Lines(state)
    for key, its in on.items():
        who: list[Who] = []
        said: list[desk.Line] = []
        held: list[desk.Ask] = []
        seen: list[readings.Reading] = []
        steps: list[tuple[str, bool]] = []
        for address_, since, until, about in sorted(its, key=lambda one: one[1]):
            now_ = threads.follow(world.moves, address_)
            state_ = ELSEWHERE if until else world.states.get(now_, "")
            last = until or world.last.get(now_) or world.titles.get(now_, ("", 0))[1] or about["at"]  # fmt: skip
            who.append(Who(now_, about["name"], since, state_, last))
            upto = until or world.at + _EARLY_S
            said += [line for line in lines[now_] if since - _EARLY_S <= line.when < upto]  # fmt: skip
            seen += [one for one in read[now_] if since - _EARLY_S <= one.when < upto]
            held += () if until else asks[now_]
            steps += () if until else [(text, done) for text, done in about["steps"]]
        # Somebody who went on to another ticket has left this one to whoever is still there.
        who = [one for one in who if one.state != ELSEWHERE] or who[-1:]
        memory = kept.get(key, {})
        ready = max((line for line in said if line.ready), key=lambda line: line.when, default=None)  # fmt: skip
        before = _line(memory.get("handed"))
        handed = max(filter(None, (ready, before)), key=lambda line: line.when, default=None)  # fmt: skip
        other = max((line for line in said if not line.ready), key=lambda line: line.when, default=None)  # fmt: skip
        if handed:
            # What somebody shows to say how it was tried has come out of this work as well.
            pages[key] = {**dict.fromkeys(_LINK.findall(handed.seen), handed.when), **pages[key]}  # fmt: skip
        at, version = versions.of(world, handed, memory) if handed else (0.0, "")
        found[key] = Facts(
            key=key,
            who=who,
            said=other,
            handed=handed,
            asks=held,
            read=seen,
            live=at,
            version=version,
            steps=steps,
            pages=[*pages[key].items()],
            hide=machines | units - {one.name for one in who},
        )
    return found


def noted(line: desk.Line | None) -> Row | None:
    """A hand-in in the form in which it is kept."""
    return {name: getattr(line, name) for name in _LINE} if line else None


def _line(said: Row | None) -> desk.Line | None:
    if not said:
        return None
    with suppress(TypeError, KeyError):
        both: Any = {name: tuple(said[name]) for name in ("sender", "lead")}
        return desk.Line(**{**said, **both})
    return None


class _Lines:
    """The live line of each repository that is here, asked once for all tickets."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.tips: dict[str, tuple[Path, str]] = {}
        self.places: dict[str, Path] | None = None

    def tip(self, repo: str) -> tuple[Path, str] | None:
        if self.places is None:
            self.places = older.repositories(self.state)
        if repo not in self.tips and repo in self.places:
            self.tips[repo] = self.places[repo], older_git.version(self.places[repo]).tip  # fmt: skip
        return self.tips.get(repo)

    def of(self, world: desk.World, handed: desk.Line, memory: Row) -> tuple[float, str]:  # fmt: skip
        """Since when a hand-in is live and as which version. This is the one place that says so for a ticket. Where a project says
        how to see what runs, only a version that was seen counts. Elsewhere it is live as soon as it stands on the live line."""
        if memory.get("live") and memory.get("handed", {}).get("tip") == handed.tip:
            return memory["live"][0], memory["live"][1]
        mark = world.mark(handed.key)
        if mark.said == desk.LIVE and mark.over >= handed.at:
            return mark.over, ""
        if not handed.tip:
            return 0.0, ""
        repos: Sequence[str] = [*world.repos.get(threads.follow(world.moves, handed.sender), ())]  # fmt: skip
        repos = repos or memory.get("repos", ())
        # harness: allow-loop-io the one or two repositories in which its agent works
        for repo in repos:
            with suppress(HarnessError, OSError, ValueError):
                if (there := self.tip(repo)) and there[1]:
                    seen = live.seen_running(self.state, there[0])
                    # What was there before the first version that was seen has only the line to say so.
                    at, version = _seen(there[0], seen, handed.tip) or _since(*there, handed.tip)  # fmt: skip
                    if at:
                        return at, version[:9]
        return 0.0, ""


@lru_cache(maxsize=1024)
def _seen(repo: Path, versions: Sequence[tuple[str, float]], tip: str) -> tuple[float, str] | None:  # fmt: skip
    """The first version seen running that has this work. None if nobody has seen any, or if it was live before the first."""
    if not versions:
        return None
    [full] = who_has.commits_of(repo, [tip])
    if not full or not _in(repo, full, versions[-1][0]):
        return 0.0, ""
    first = bisect_left(versions, True, key=lambda one: _in(repo, full, one[0]))
    return (versions[first][1], versions[first][0]) if first else None


@lru_cache(maxsize=1024)
def _since(repo: Path, live: str, tip: str) -> tuple[float, str]:
    """When this work came onto the live line and with which version, by the log that Git keeps of it here. 0 if it isn't on it."""
    [full] = who_has.commits_of(repo, [tip])
    if not full or not _in(repo, full, live):
        return 0.0, ""
    line_ = migration_map.settings_of(repo).get("live") or "origin/main"
    log = parity.read(repo, "log", "-g", "-n", "60", "--date=unix", "--format=%H%x00%gd", f"{parity.REMOTE}{line_}", "--")  # fmt: skip
    rows = [line.split("\0") for line in log.decode().splitlines() if "\0" in line]
    there = [(oid, float(when.rpartition("@{")[2].rstrip("}"))) for oid, when in rows]
    # The newest stands first. What once came onto the line stays there, so the first with it is found in six questions.
    first = bisect_left(there, True, key=lambda one: not _in(repo, full, one[0]))
    return (there[first - 1][1], there[first - 1][0]) if first else (time.time(), live)


def _in(repo: Path, tip: str, line: str) -> bool:
    """Whether work is in a version: as the same commit, or, if a lead has put it together anew, with nearly all the lines it has added."""
    if not parity.outside(repo, {tip}, [line]):
        return True
    base = parity.read(repo, "merge-base", line, tip, missing=True).decode().strip()
    if not base:
        return False
    changed = parity.read(repo, "diff", "--name-only", "--no-renames", "-z", base, tip)
    names = [name for name in changed.split(b"\0") if name]
    if len(names) > _FILES:
        return False
    there = parity.read(repo, "cat-file", "--batch", data=b"".join(line.encode() + b":" + name + b"\n" for name in names if b"\n" not in name))  # fmt: skip
    # Which file a line stands in now says nothing: a part can have been moved while it was put together.
    now = {one.strip() for one in there.splitlines()}
    diff = parity.read(repo, "diff", "-U0", "--no-renames", "--no-ext-diff", "--no-color", base, tip)  # fmt: skip
    added = [one[1:].strip() for one in diff.splitlines() if one[:1] == b"+" and one[:4] != b"+++ "]  # fmt: skip
    # A short line stands everywhere, and a few are no proof.
    added = [one for one in added if len(one) > _SHORT]
    return len(added) >= _ENOUGH and sum(one in now for one in added) >= _MOST * len(added)  # fmt: skip


def places(world: desk.World, facts: Facts) -> Collection[str]:
    """The repositories in which somebody works on this ticket."""
    return sorted({repo for one in facts.who for repo in world.repos.get(one.address, ())})  # fmt: skip
