"""What went out on the published main line of a repository: how long each change had waited, and whether another one had to repair it
within 48 hours.

It is one pass over the changes in the order in which they went out, with the owner of each line kept on the way. No text of a commit
is believed: of 57 repairs in our own history 5 had a word such as "fix" in their first line. That lines were changed again is no proof
either: of 100 changes for which that holds, 28 were really repaired. What tells a repair from the next step is that it is small, and
aimed at the lines of the other one (docs/numbers.md)."""

from __future__ import annotations

import os
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import calm_git

SOON_S: Final = 48 * 3600
FEW: Final = 500
"""So many lines a repair brings at most."""
AIMED: Final = 0.1
"""Of the lines that it takes away at least so many are those of the change that it repairs."""
_AT_ONCE: Final = 60
"""So many changes are read with one question. A day of a busy project has some gigabytes otherwise."""
_BASE: Final = -1
_LINES: Final = re.compile(r"refs/remotes/([^/]+)/(?:main|master)")
_AT: Final = re.compile(r"\{(\d+)")
_HUNK: Final = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NO_CODE: Final = re.compile(
    r"\.(?:md|txt|rst|adoc|lock|svg|csv|tsv|snap|map|ipynb|xml|jsonl?|log|pdf)$"
    r"|(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|CHANGELOG[^/]*)$|(?:^|/)(?:docs?|generated|__snapshots__|fixtures|vendor|node_modules)/",
    re.I,
)
_DULL: Final = re.compile(
    r"[\s\W]*$|\s*(?:#|//|\*|/\*|<!--)|\s*(?:import|from)\b|\s*(?:else|try|pass|return|end|finally)\W*$"
)
"""Lines that say nothing about who has changed whose work: empty ones, brackets, comments, imports."""


class Change(NamedTuple):
    commit: str
    out: float
    """When it was first seen on the published line."""
    waited: float
    """Seconds since it had been made."""
    repaired: str
    """The first one that repaired it within 48 hours, or took it back."""
    followed: bool
    """Whether anything at all went out in these 48 hours. If not, nobody could have repaired it, and that says nothing."""


class Found(NamedTuple):
    landings: list[float]
    """When this machine has seen the line move. Another one may have looked more often, and knows it better."""
    changes: list[Change]


type _Moves = list[tuple[str, float]]


def _moves(repo: Path, ref: str) -> _Moves:
    """Where the line has stood, and since when, the oldest first."""
    raw = calm_git.look(repo, "log", "-g", "--date=unix", "--format=%H %gd", ref, "--")
    rows = [line.partition(" ") for line in raw.decode().splitlines()]
    found = [(commit, float(at[1])) for commit, _, said in rows if (at := _AT.search(said))]  # fmt: skip
    return found[::-1]


def moves(repo: Path) -> _Moves:
    """Those of the published main line, whatever its server is called here. Nothing for a fork: there others decide what goes out."""
    raw = calm_git.look(repo, "for-each-ref", "--format=%(refname)", "refs/remotes")
    named = [found for one in raw.decode(errors="replace").splitlines() if (found := _LINES.fullmatch(one))]  # fmt: skip
    if any(found[1] == "upstream" for found in named):
        return []
    # harness: allow-loop-io the main lines of one repository, hardly ever more than three
    return max([[], *(_moves(repo, found[0]) for found in named)], key=len)


def _asked(repo: Path, first: str, last: str) -> list[str]:
    raw = calm_git.look(repo, "rev-list", "--first-parent", "--reverse", f"{first}..{last}")  # fmt: skip
    return raw.decode().split()


def changes(repo: Path, since: float) -> Found:
    """What has gone out since then."""
    all_ = moves(repo)
    known = [n for n, (_, at) in enumerate(all_) if at <= since - SOON_S]
    seen = all_[known[-1] if known else 0 :]
    if len(seen) < 2:
        return Found([], [])
    order = _asked(repo, seen[0][0], seen[-1][0])
    place, out, at = {one: n for n, one in enumerate(order)}, list[float](), 0
    for commit, when in seen[1:]:
        # One that is no longer in the line was taken back or written anew.
        if (end := place.get(commit, -1) + 1) > at:
            out += [when] * (end - at)
            at = end
    times = [when for _, when in seen[1:]]
    walk = _Walk(out)
    before = seen[0][0]
    for n in range(0, len(out), _AT_ONCE):
        last = order[min(n + _AT_ONCE, len(out)) - 1]
        # harness: allow-loop-io 60 changes with one question, so that no answer gets too large
        raw = calm_git.look(
            repo,
            *("-c", "core.quotePath=false", "log", "--first-parent", "-m", "--reverse"),
            *("-p", "-U0", "-w", "-M", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"),
            *("--format=%x01%at", f"{before}..{last}", "--"),
        )  # fmt: skip
        walk.read(raw.decode(errors="replace").split("\n"))
        before = last
    walk.close()
    found = list[Change]()
    for n, waited in walk.waited.items():
        next_ = bisect_right(times, out[n])
        followed = next_ < len(times) and times[next_] <= out[n] + SOON_S
        found.append(Change(order[n], out[n], waited, order[walk.by[n]] if n in walk.by else "", followed))  # fmt: skip
    return Found([at for at in times if at >= since], [one for one in found if one.out >= since])  # fmt: skip


class _Walk:
    """Goes through what Git shows and keeps the owner of each line, by the number of the change that brought it."""

    def __init__(self, out: Sequence[float]) -> None:
        self.out, self.me, self.made = out, -1, 0.0
        self.waited = dict[int, float]()
        """Those that have changed a program at all."""
        self.by = dict[int, int]()
        """What was repaired, and by which one first."""
        self.owners = dict[str, list[int]]()
        self.taken = list[tuple[int, str]]()
        self.brought = Counter[str]()

    def read(self, text: list[str]) -> None:
        rows, old, path, shift = iter(text), "", "", 0
        for row in rows:
            if row.startswith("\x01"):
                self.close()
                self.me += 1
                self.made = float(row[1:])
            elif row.startswith("diff --git "):
                old = path = ""
                shift = 0
            elif row.startswith("rename from "):
                old = row[12:]
            elif row.startswith("rename to "):
                if old in self.owners:
                    self.owners[row[10:]] = self.owners.pop(old)
            elif row.startswith(("--- ", "+++ ")):
                # A file that is gone has only its old name.
                name = row[4:].rstrip("\t")
                path = path if name == os.devnull else name[2:]
            elif found := _HUNK.match(row):
                first, took, _, brought = (int(one or 1) for one in found.groups())
                gone, new = _part(rows, took), _part(rows, brought)
                if not _NO_CODE.search(path):
                    self._put(path, first - bool(took) + shift, gone, new)
                    shift += brought - took

    def _put(self, path: str, at: int, gone: list[str], new: list[str]) -> None:
        its = self.owners.setdefault(path, [])
        its += [_BASE] * (at + len(gone) - len(its))
        self.taken += [(owner, line.strip()) for owner, line in zip(its[at : at + len(gone)], gone, strict=True) if not _DULL.match(line)]  # fmt: skip
        real = [not _DULL.match(line) for line in new]
        its[at : at + len(gone)] = [self.me if one else _BASE for one in real]
        self.brought.update(line.strip() for line, one in zip(new, real, strict=True) if one)  # fmt: skip

    def close(self) -> None:
        """The change is whole. What it takes away here and brings there has only moved."""
        many = self.brought.total()
        if many or self.taken:
            whose = Counter[int]()
            for owner, line in self.taken:
                if self.brought[line]:
                    self.brought[line] -= 1
                elif owner >= 0:
                    whose[owner] += 1
            now = self.out[self.me]
            self.waited[self.me] = max(0.0, now - self.made)
            for one, its in whose.items() if many <= FEW else ():
                if its >= AIMED * len(self.taken) and self.out[one] < now <= self.out[one] + SOON_S:  # fmt: skip
                    self.by.setdefault(one, self.me)
        self.taken.clear()
        self.brought.clear()


def _part(rows: Iterator[str], many: int) -> list[str]:
    """So many lines without their sign. Between them Git can say that a file ends without a line break."""
    found = list[str]()
    while len(found) < many:
        if not (row := next(rows)).startswith("\\"):
            found.append(row[1:])
    return found
