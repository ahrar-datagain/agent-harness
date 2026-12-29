from __future__ import annotations

import os
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterator
from itertools import groupby
from pathlib import Path
from statistics import median
from typing import Final, NamedTuple

from harness_core import calm_git

SOON_S: Final = 48 * 3600
FEW: Final = 500
AIMED: Final = 0.1
NEAR_S: Final = 3600
NEAR: Final = 0.25
_SAME_S: Final = 10
_AT_ONCE: Final = 60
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


class Change(NamedTuple):
    commit: str
    out: float
    waited: float | None
    repaired: str
    followed: bool


class Found(NamedTuple):
    landings: list[float]
    changes: list[Change]


class _Move(NamedTuple):
    commit: str
    at: float
    how: str

    @property
    def pushed(self) -> bool:
        return self.how == "update by push"


def _noted(repo: Path, *what: str) -> list[_Move]:
    raw = calm_git.look(repo, "log", "-g", "--date=unix", "--format=%H %gd %gs", *what, "--")  # fmt: skip
    rows = [line.partition(" ") for line in raw.decode(errors="replace").splitlines()]
    found = [_Move(commit, float(at[1]), said.partition("} ")[2]) for commit, _, said in rows if (at := _AT.search(said))]  # fmt: skip
    return sorted(found[::-1], key=lambda one: one.at) if len(what) > 1 else found[::-1]


def _line(repo: Path) -> tuple[str, list[_Move]]:
    raw = calm_git.look(repo, "for-each-ref", "--format=%(refname)", "refs/remotes")
    named = [found for one in raw.decode(errors="replace").splitlines() if (found := _LINES.fullmatch(one))]  # fmt: skip
    if any(found[1] == "upstream" for found in named):
        return "", []
    return max([("", list[_Move]()), *((found[0], _noted(repo, found[0])) for found in named)], key=lambda one: len(one[1]))  # fmt: skip


def moves(repo: Path) -> list[tuple[str, float]]:
    return [(one.commit, one.at) for one in _line(repo)[1]]


def _looks(repo: Path, ref: str) -> list[float]:
    server, _, name = ref.removeprefix("refs/remotes/").partition("/")
    found = list[float]()
    for one in _noted(repo, f"--glob=refs/remotes/{server}/*"):
        program, *words = one.how.rpartition(": ")[0].split() or [""]
        asked = [word for word in words if not word.startswith("-")][1:]
        if program in ("fetch", "pull") and (not asked or any(re.split(r"[/:+]", word)[-1] in (name, "*") for word in asked)):  # fmt: skip
            found.append(one.at)
    return found


def _asked(repo: Path, first: str, last: str) -> list[str]:
    raw = calm_git.look(repo, "rev-list", "--first-parent", "--reverse", f"{first}..{last}")  # fmt: skip
    return raw.decode().split()


def changes(repo: Path, since: float) -> Found:
    ref, all_ = _line(repo)
    known = [n for n, one in enumerate(all_) if one.at <= since - SOON_S]
    seen = all_[known[-1] if known else 0 :]
    if len(seen) < 2:
        return Found([], [])
    order = _asked(repo, seen[0].commit, seen[-1].commit)
    place, by, at = {one: n for n, one in enumerate(order)}, list[_Move](), 0
    for one in seen[1:]:
        if (end := place.get(one.commit, -1) + 1) > at:
            by += [one] * (end - at)
            at = end
    walk = _Walk()
    before = seen[0].commit
    for n in range(0, len(by), _AT_ONCE):
        last = order[min(n + _AT_ONCE, len(by)) - 1]
        raw = calm_git.look(
            repo,
            *("-c", "core.quotePath=false", "log", "--first-parent", "-m", "--reverse"),
            *("-p", "-U0", "-w", "-M", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"),
            *("--format=%x01%at %ct", f"{before}..{last}", "--"),
        )  # fmt: skip
        walk.read(raw.decode(errors="replace").split("\n"))
        before = last
    walk.close()
    waited = [max(0.0, one.at - made) for one, made in zip(by, walk.made, strict=True)]
    looks = [seen[0].at] if all(one.pushed for one in seen[1:]) else sorted({one.at for one in seen} | {*_looks(repo, ref)})  # fmt: skip
    found, sure = list[Change](), dict[float, bool]()
    for out, some in groupby(range(len(by)), key=lambda n: by[n].at):
        first, *_ = its = [*some]
        n = bisect_left(looks, out - _SAME_S)
        early = max([walk.put[first], *looks[max(0, n - 1) : n]])
        near = max(NEAR_S, NEAR * median(waited[n] for n in its))
        sure[out] = by[first].pushed or out - early <= near
    for n in walk.counted:
        out, followed = by[n].at, n + 1 < len(by) and by[n + 1].at <= by[n].at + SOON_S
        found.append(Change(order[n], out, waited[n] if sure[out] else None, order[walk.by[n]] if n in walk.by else "", followed))  # fmt: skip
    return Found([one.at for one in seen[1:] if one.at >= since], [one for one in found if one.out >= since])  # fmt: skip


class _Walk:
    def __init__(self) -> None:
        self.me = -1
        self.made, self.put = list[float](), list[float]()
        self.counted = list[int]()
        self.by = dict[int, int]()
        self.owners = dict[str, list[int]]()
        self.taken = list[tuple[int, str]]()
        self.brought = Counter[str]()

    def read(self, text: list[str]) -> None:
        rows, old, path, shift = iter(text), "", "", 0
        for row in rows:
            if row.startswith("\x01"):
                self.close()
                self.me += 1
                made, put = map(float, row[1:].split())
                self.made.append(made)
                self.put.append(max([put, *self.put[-1:]]))
            elif row.startswith("diff --git "):
                old = path = ""
                shift = 0
            elif row.startswith("rename from "):
                old = row[12:]
            elif row.startswith("rename to "):
                if old in self.owners:
                    self.owners[row[10:]] = self.owners.pop(old)
            elif row.startswith(("--- ", "+++ ")):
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
        many = self.brought.total()
        if many or self.taken:
            whose = Counter[int]()
            for owner, line in self.taken:
                if self.brought[line]:
                    self.brought[line] -= 1
                elif owner >= 0:
                    whose[owner] += 1
            self.counted.append(self.me)
            for one, its in whose.items() if many <= FEW else ():
                if its >= AIMED * len(self.taken) and self.made[self.me] <= self.made[one] + SOON_S:  # fmt: skip
                    self.by.setdefault(one, self.me)
        self.taken.clear()
        self.brought.clear()


def _part(rows: Iterator[str], many: int) -> list[str]:
    found = list[str]()
    while len(found) < many:
        if not (row := next(rows)).startswith("\\"):
            found.append(row[1:])
    return found
