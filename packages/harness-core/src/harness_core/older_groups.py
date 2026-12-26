"""Keep the faults of one place in one group. A person's choice of group stands over the automatic one."""

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Final

from harness_core import desk, older, older_read, readings
from harness_core.neighbours import Row
from harness_core.neighbours_list import digest
from harness_core.older import CLOSED, NOT, Fault, Group

DONE: Final = (CLOSED, NOT)
MONTH: Final = 30 * 86400
SEPARATE: Final = 12
"""An agent who must read each fault separately has about eight minutes per fault. Only groups explicitly described as separate are divided."""


def same(a: Fault, b: Fault) -> bool:
    if a.repo != b.repo:
        return False
    places = {(a.path, a.place), *((p, f) for p, f in a.names)}
    return any(
        (p, f) in places and (bool(f) or abs(a.line - b.line) <= 40)
        for p, f in [(b.path, b.place), *b.names]
    )


def _projects(world: desk.World) -> dict[str, str]:
    """Overlapping checkouts connect every repository of a project, even through a third checkout."""
    parent: dict[str, str] = {}

    def root(repo: str) -> str:
        parent.setdefault(repo, repo)
        while parent[repo] != repo:
            parent[repo] = parent[parent[repo]]
            repo = parent[repo]
        return repo

    for repos in world.repos.values():
        if repos:
            project = root(min(repos))
            for repo in repos:
                project, other = sorted((project, root(repo)))
                parent[other] = project
    return {repo: root(repo) for repo in parent}


def changes[T: (Fault, Group)](
    before: Mapping[str, T], after: Mapping[str, T]
) -> dict[str, Row]:
    result: dict[str, Row] = {}
    for key, item in after.items():
        if item != before.get(key):
            row = item._asdict()
            # Whoever becomes the home of it has to have the whole, since the others are only asked for what changed later.
            if (old := before.get(key)) and old.home == item.home:
                row = {k: v for k, v in row.items() if v != getattr(old, k)}
                if "who" in row:
                    # Or an older choice by hand would count again on the way to the other machines (`older._combine`).
                    row["manual"] = item.manual
            result[key] = row
    return result


class Book:
    def __init__(self, state: Path, world: desk.World, now: float):
        self.state, self.world, self.now = state, world, now
        self.before = older.known(state, world, now)
        self.was = older.groups(state, world, now)
        self.faults = dict(self.before)
        self.groups = dict(self.was)
        self.automatic = set[str]()

    def save(self) -> None:
        older.say_many(
            self.state,
            changes(self.before, self.faults),
            self.now,
            groups=changes(self.was, self.groups),
        )

    def begin(
        self,
        one: Fault,
        identity: object,
        head: older_read.Heading | None = None,
        *,
        rest: bool = False,
    ) -> str:
        key = digest(identity if rest else [one.repo, identity])[:8]
        if key not in self.groups:
            if not head:
                self.automatic.add(key)
            lead = older.owner(self.state, self.world, None, one)
            name, cause, under, ticket = head[:4] if head else (one.what, "", "", "")
            self.groups[key] = Group(
                key,
                self.world.here,
                one.repo,
                name,
                cause,
                rest,
                lead,
                None,
                0,
                0,
                0,
                under,
                ticket,
                one.at,
                0,
            )
        return key

    def move(self, keys: Collection[str], target: str) -> None:
        for key in keys:
            one = self.faults[key]
            if one.group == target:
                continue
            old = self.groups.get(one.group)
            if old and old.who and one.who == old.who and one.state == older.OPEN:
                one = one._replace(
                    who=None, since=0, due=0, told=0, asked=0, why="", manual=False
                )
            self.faults[key] = one._replace(group=target, ticket="")

    def manual(self, keys: list[str], head: older_read.Heading) -> str:
        if not keys:
            raise desk.No("older_empty_group", "A group needs a fault.")
        first = self.faults[keys[0]]
        target = self.begin(first, ["named", sorted(keys)], head)
        self.move(keys, target)
        return target

    def place(self, keys: Iterable[str], exclude: str = "") -> None:
        """Reuse a function, never just a file. Everything else waits together under the project."""
        todo = list(keys)
        if not todo:
            return
        projects = _projects(self.world)
        rest = {
            projects.get(g.repo, g.repo): g.id
            for g in sorted(
                self.groups.values(), key=lambda g: (g.at, g.id), reverse=True
            )
            if g.rest and not g.over and g.id != exclude
        }
        places: dict[tuple[str, str, str, int], Fault] = {}

        def rank(one: Fault) -> tuple[bool, float, str]:
            return not self.groups[one.group].rest, one.at, one.id

        def index(f: Fault) -> None:
            g = self.groups.get(f.group)
            if not g or g.id == exclude or g.over and g.over <= self.now - MONTH:
                return
            for path, place in [(f.path, f.place), *f.names]:
                at = (f.repo, path, place, 0 if place else f.line)
                if at not in places or rank(f) > rank(places[at]):
                    places[at] = f

        for f in self.faults.values():
            index(f)
        for key in todo:
            one = self.faults[key]
            project = projects.get(one.repo, one.repo)
            nearest = [
                f
                for path, place in [(one.path, one.place), *one.names]
                for line in ((0,) if place else range(one.line - 40, one.line + 41))
                if (f := places.get((one.repo, path, place, line)))
            ]
            if nearest:
                target = max(nearest, key=rank).group
            elif project in rest:
                target = rest[project]
            else:
                target = self.begin(one, ["rest", project, exclude], rest=True)
                rest[project] = target
            self.move([key], target)
            index(self.faults[key])

    def settle(self) -> None:
        """Keep a group open until all its lines are live or judged not to be faults."""
        grouped = defaultdict[str, list[Fault]](list)
        for f in self.faults.values():
            if f.group and f.state not in DONE:
                grouped[f.group].append(f)
        for group in list(self.groups.values()):
            if (
                group.rest
                or not group.cause.lower().startswith("none:")
                or group.home != self.world.here
            ):
                continue
            pending = sorted(
                grouped[group.id],
                key=lambda x: (readings.ALL_WEIGHTS.index(x.weight), x.at, x.id),
            )
            for i in range(SEPARATE, len(pending), SEPARATE):
                batch = pending[i : i + SEPARATE]
                self.move(
                    [f.id for f in batch], self.begin(batch[0], ["more", batch[0].id])
                )
        grouped.clear()
        for f in self.faults.values():
            if f.group and f.state not in DONE:
                grouped[f.group].append(f)
        for key, g in self.groups.items():
            if g.home != self.world.here:
                continue
            active = grouped[key]
            if not active:
                if not g.over:
                    self.groups[key] = g._replace(over=self.now)
                continue
            if g.over:
                g = g._replace(
                    over=0,
                    reopened=self.now,
                    manual=False,
                    who=None,
                    since=0,
                    due=0,
                    asked=0,
                    why="",
                )
            first = min(
                active, key=lambda x: (readings.ALL_WEIGHTS.index(x.weight), x.at, x.id)
            )
            if g.rest or not g.lead:
                g = g._replace(lead=older.owner(self.state, self.world, g, first))
            if key in self.automatic or (
                not g.cause and not g.under and g.name in {f.what for f in active}
            ):
                g = g._replace(name=first.what)
            self.groups[key] = g

    def explain(self, key: str, explains: list[str], **fields: str) -> list[str]:
        if key not in self.groups:
            raise desk.No("older_missing_group", "There is no such group.")
        group = self.groups[key]
        self.groups[key] = group._replace(**fields)
        if not explains:
            return []
        own = [x.id for x in self.faults.values() if x.group == key]
        if set(explains) - set(own):
            raise desk.No("older_wrong_member", "Name only faults of this group.")
        leaving = [
            i for i in own if i not in explains and self.faults[i].state not in DONE
        ]
        self.place(leaving, exclude=key)
        return [f"{i} now belongs to {self.faults[i].group}." for i in leaving]
