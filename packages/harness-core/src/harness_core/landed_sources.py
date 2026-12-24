"""What is still there of a landed source, and the command that removes it.

Nobody can take a removal back. So a command is given only where all of this is certain:
the landing was applied, the root holds its commit and still has all of its change, and
there is nothing in the checkout but what was landed. In every other case a sentence says
what is there, and why no command follows. Whoever prints such a command gets it here.

Who uses a source is never known, so the command is for a person who does know.
"""

from __future__ import annotations

import os
import shlex
import time
from bisect import bisect_left
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from itertools import accumulate
from pathlib import Path
from typing import NamedTuple

from harness_core import git_version, landings, merge_preview, parity
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines
from harness_core.parity import Row

_UNSAID = "Git could not say whether the root has all of it."
_UNASKED = {
    "external_merge_driver": "This repository has a merge driver of its own. It is not run"
    " for a list, so nobody can tell from here whether the root still has all of it.",
}
# For all branches of a repository together, from the reading of its history on. One merge
# in a large one takes 0.15 seconds on a busy machine.
_SECONDS = 30
_FIRST = 16
_LATE = (
    f"Git is asked for at most {_SECONDS} seconds, about the newest landings first, and that"
    " was not enough for this one. So nobody can tell from here whether the root still has"
    " all of it."
)
_OLDER = (
    "An older version landed it and did not write down where that began, so nobody can"
    " tell from here whether the root still has all of it."
)


def few(shown: Sequence[str]) -> str:
    more = f" and {len(shown) - 5} more" if len(shown) > 5 else ""
    return ", ".join(shown[:5]) + more


def named(names: Sequence[str]) -> str:
    return few([repr(name) for name in names])


class Left(NamedTuple):
    """One branch that is still there. Either `command` or `why` is empty."""

    branch: Row
    # What the root holds of it. Empty where Git could not say.
    landed_as: list[str]
    command: str
    why: str
    # The build folders in the checkout that go with it.
    ignored: list[str]


def look(
    repo: Row,
    branches: Sequence[Row],
    records: landings.Records,
    regenerable: Sequence[str],
    workspace: Path,
) -> list[Left]:
    """Those of these branches whose very tip was landed, while the root holds it.

    `repo` is this repository as an inventory describes it. The questions to Git are a few
    for all of them together, and three in each checkout that nothing else keeps.
    """
    root, head = Path(repo["path"]), repo["head_oid"]
    made = defaultdict[str, list[landings.Landing | landings.Published]](list)
    for row in records.made:
        made[row.source_oid].append(row)
    branches = [b for b in branches if b["oid"] in made]
    if not branches:
        return []
    trees: dict[str, str] = {}
    try:
        moves = _moves(repo, branches)
        ids = {i for x in records.made for i in (x.source_oid, x.commit, x.onto)}
        ids |= {i for x in moves.values() for after, had in x for i in (after, *had)}
        held = parity.reached(root, head, ids - {""}, trees=trees)
    except HarnessError, OSError, ValueError:
        # That is no "no", so what is known to have landed is named all the same.
        done = {x.source_oid for x in (*records.landed, *records.published)}
        return [Left(b, [], "", _UNSAID, []) for b in branches if b["oid"] in done]
    rows = [x for x in records.made if x.commit in held]
    # The newest landing first: there is not always the time for all of them.
    applied = [
        x.source_oid
        for x in records.landed
        if x.applied and x.onto and x.commit in held
    ]
    newest = {oid: n for n, oid in enumerate(dict.fromkeys(applied))}
    asked = [b for b in branches if b["oid"] in newest]
    asked.sort(key=lambda b: newest[b["oid"]])
    sure = {b["branch"]: (b["oid"], moves[b["branch"]]) for b in asked}
    try:
        lost = _lost(root, head, trees, rows, sure, workspace)
    except HarnessError, ValueError:
        lost = dict.fromkeys(sure, _UNSAID)
    found: list[Left] = []
    for b in branches:
        mine = [x for x in made[b["oid"]] if x.commit in held]
        if not mine:
            continue
        why = lost[b["branch"]] if b["branch"] in lost else _unproven(mine)
        ignored: list[str] = []
        if b["protected"]:
            why = "It is a protected branch."
        elif not why and b["path"]:
            why, ignored = _in_checkout(repo, b, regenerable)
        command = "" if why else _removal(root, b["branch"], b["oid"], b["path"])
        as_what = sorted({x.commit for x in mine})
        found.append(Left(b, as_what, command, why, ignored))
    return found


type _Move = tuple[str, list[str]]


def _moves(repo: Row, branches: Sequence[Row]) -> dict[str, list[_Move]]:
    """Each move of these branches, with where the root and its line stood before it.

    The oldest first. Empty where Git's logs do not say any more how a branch began, or
    where any of the two was then. Where they say it of one alone, what only the other had
    counts as the branch's own, and more is asked for. Git writes no less than the second,
    so what happened in the same second counts as later. The first line of a branch does not
    help there: it names the commit, and not who had it first.
    """
    root, here = Path(repo["path"]), repo["branch"]
    stood: list[tuple[list[int], list[str]]] = []
    for ref in ("refs/heads/" + here if here else "", repo["line"]):
        if ref and (log := parity.ref_moves(root, ref)):
            # A clock that was put back makes no move an earlier one.
            times = list(accumulate((when for _, _, when, _ in log), max))
            stood.append((times, [after for _, after, *_ in log]))

    def before(when: int) -> list[str]:
        return [at[n - 1] for times, at in stood if (n := bisect_left(times, when))]

    found: dict[str, list[_Move]] = {}
    for b in branches:
        log = parity.ref_moves(root, "refs/heads/" + b["branch"])
        known = log and not log[0][0].strip("0") and before(log[0][2])
        found[b["branch"]] = [
            (after, before(when)) for _, after, when, _ in (log if known else ())
        ]
    return found


def _unproven(rows: Sequence[landings.Landing | landings.Published]) -> str:
    """Why these rows do not say that the source was landed here and is finished with."""
    if any(isinstance(x, landings.Published) for x in rows):
        return "It was published together with others, and not landed here."
    if any(isinstance(x, landings.Landing) and (x.applied or x.older) for x in rows):
        return _OLDER
    return (
        "That landing was cut off. To land it again finishes it, and removes nothing."
    )


def _lost(
    root: Path,
    head: str,
    trees: Mapping[str, str],
    rows: Sequence[landings.Landing | landings.Published],
    sources: Mapping[str, tuple[str, list[_Move]]],
    workspace: Path,
) -> dict[str, str]:
    """For each of these branches why the root may not have all of it any more, or nothing.

    A later commit can take a change back without saying so. So Git is asked what it would
    change to bring in once more all that the branch has of its own, however it came to the
    root. Where that changes nothing, all of it is there. Nothing less is enough: a landing
    says only what it brought itself. The same is asked from each commit of its own on,
    because one that undoes an earlier one leaves nothing to see in the whole. `sources`
    has the tip of each branch and its moves, the newest landing first.
    """
    said = {
        name: "Git's logs do not say any more where the root stood when it was made, so"
        " nobody can tell from here what of it is its own."
        for name, (_, moves) in sources.items()
        if not moves or trees.keys().isdisjoint(moves[0][1])
    }
    asked = {name: x for name, x in sources.items() if name not in said}
    if not asked:
        return said
    end = time.monotonic() + _SECONDS
    began = {x.onto or x.source_oid for x in rows} & trees.keys()
    began |= {i for _, moves in asked.values() for i in moves[0][1]} & trees.keys()
    first, *more = sorted(began)
    if more:
        base = parity.read(root, "merge-base", "--octopus", first, *more, missing=True)
        first = base.decode("ascii").strip()
    starts = began | {tip for tip, _ in asked.values()}
    for _, moves in asked.values():
        starts |= {i for after, had in moves for i in (after, *had)} & trees.keys()
    # With the first one itself: it can be what an older version landed.
    raw = parity.read(
        root,
        *("rev-list", "--parents", "--topo-order", "--stdin"),
        # Histories that began apart have no such place, and then all of it is read.
        data=lines(
            [*sorted(starts), head, *(["--not", first + "^@"] if first else [])]
        ),
    )
    parents: dict[str, list[str]] = {}
    for commit, *above in map(str.split, raw.decode("ascii").splitlines()):
        parents[commit] = above
    # Which of these places hold a commit, one bit for each, in one pass for all branches.
    # Few combinations occur, however long the history is, and each is judged once.
    named = (starts | {x.source_oid for x in rows}) & parents.keys()
    bit = {at: 1 << n for n, at in enumerate(sorted(named))}
    holders = {commit: bit.get(commit, 0) for commit in parents}
    for commit, above in parents.items():
        for one in above:
            if one in holders:
                holders[one] |= holders[commit]
    alike = defaultdict[int, set[str]](set)
    for commit, by in holders.items():
        alike[by].add(commit)

    def places(ids: Iterable[str]) -> int:
        return sum(bit.get(i, 0) for i in set(ids))

    merges: dict[str, list[merge_preview.Merge]] = {}
    for name, (tip, moves) in asked.items():
        if time.monotonic() >= end:
            said[name] = _LATE
            continue
        # A commit is its own if the root and its line had it not yet when the branch first
        # got it. A move to a commit that Git has dropped was before the next one.
        here = places([tip])
        got: list[tuple[int, int]] = []
        since: list[str] | None = None
        for after, had in [*moves, (tip, moves[0][1])]:
            since = had if since is None else since
            if after in trees:
                got.append((places([after]), places(since)))
                since = None
        # So is what one of its landings brought, also for a branch that was made again.
        mine = [x for x in rows if holders.get(x.source_oid, 0) & here]
        brought = [(places([x.source_oid]), places([x.onto])) for x in mine if x.onto]
        own: set[str] = set()
        for by, commits in alike.items():
            had_it = next((had for after, had in got if by & after), by)
            if by & here and (
                not by & had_it
                or any(by & source and not by & onto for source, onto in brought)
            ):
                own |= commits
        if any(not x.onto and x.source_oid not in own for x in mine):
            said[name] = _OLDER
            continue
        starts_at = _starts(own, tip, parents)
        if not all(starts_at):
            said[name] = _UNSAID
            continue
        merges[name] = [merge_preview.Merge(head, tip, at) for at in starts_at]
    return said | _ask(root, trees[head], merges, workspace, end)


def _ask(
    root: Path,
    tree: str,
    merges: Mapping[str, Sequence[merge_preview.Merge]],
    workspace: Path,
    end: float,
) -> dict[str, str]:
    """Why the root may not have all of these branches any more, or nothing for each.

    The first merge of a branch is all that it has of its own. The others go from its
    single commits on, and are asked for only where the first one changes nothing. The
    first branches are finished first. When the time is over, the rest was not asked about.
    """
    todo = deque((name, ways[0]) for name, ways in merges.items())
    open_ways = {name: len(ways) for name, ways in merges.items()}
    said: dict[str, str] = {}
    size = _FIRST
    while todo and (left := end - (began := time.monotonic())) > 0:
        batch = [todo.popleft() for _ in range(min(size, len(todo)))]
        # This runs no program that the repository names, and writes nothing into it.
        answers = merge_preview.compare(
            root, [way for _, way in batch], workspace, timeout=left
        )
        single: list[tuple[str, merge_preview.Merge]] = []
        for (name, way), answer in zip(batch, answers, strict=True):
            if answer.tree == tree:
                open_ways[name] -= 1
                if way == merges[name][0]:
                    single += [(name, x) for x in merges[name][1:]]
                if not open_ways[name]:
                    said[name] = ""
            elif answer.error != "merge_timeout":
                said.setdefault(name, _missing(answer))
        todo = deque(x for x in (*single, *todo) if x[0] not in said)
        # Twice as many, as far as they fit into half of the time that is left. A batch that
        # is cut off answers for none of its branches, and a list of any length takes few.
        now = time.monotonic()
        size *= 2
        if took := now - began:
            size = max(1, min(size, int((end - now) / took * len(batch) / 2)))
    return {name: said.get(name, _LATE) for name in merges}


def _missing(answer: merge_preview.Preview) -> str:
    """Why the root may not have it any more, where this merge changes the root."""
    if answer.error:
        why = _UNASKED.get(answer.error) or merge_preview.no_scratch(answer.error)
        return why or f"{_UNSAID} {git_version.too_old()}".rstrip()
    if answer.tree:
        return (
            "The root does not have all of it any more: a later commit took back or"
            " moved a part of it."
        )
    if answer.base_conflict:
        return _UNSAID
    return (
        f"The root has changed the same places in {named(sorted(answer.conflicts))}"
        " since, so nobody can tell from here whether it still has all of it."
    )


def _starts(
    own: set[str], tip: str, parents: dict[str, list[str]]
) -> list[tuple[str, ...]]:
    """Where the branch began, and each of its own commits before the tip, as merge bases.

    Each comes with what the branch took over from others, as far as that holds nothing of
    its own that came later. So from there to the tip only its own changes are left. The
    commits of `parents` are in Git's order, a commit before its parents.
    """
    below = {above for commit in own for above in parents[commit]} - own
    bit = {commit: 1 << n for n, commit in enumerate([*own, *below])}
    mine = (1 << len(own)) - 1
    holds = dict(bit)
    for commit, above in reversed(parents.items()):
        has = holds.get(commit, 0)
        for one in above:
            has |= holds.get(one, 0)
        if has:
            holds[commit] = has
    found: list[tuple[str, ...]] = []
    for point in ["", *sorted(own - {tip})]:
        inside = holds[point] if point else 0
        at = [b for b in below if not holds[b] & mine & ~inside]
        at += [point] if point else []
        top = [c for c in at if not any(holds[o] & bit[c] for o in at if o != c)]
        found.append(tuple(sorted(top)))
    return found


def _in_checkout(
    repo: Row, branch: Row, regenerable: Sequence[str]
) -> tuple[str, list[str]]:
    """Why the checkout of this branch is kept, or what Git ignores in there."""
    path = Path(branch["path"])
    row = next((t for t in repo["worktrees"] if t["path"] == str(path)), None)
    if row is None or not os.path.lexists(path):
        return f"Its checkout {str(path)!r} is registered here and not there.", []
    if row["locked"]:
        return f"{str(path)!r} is locked.", []
    if row["owners"]:
        return f"{str(path)!r} is claimed by {', '.join(row['owners'])}.", []
    try:
        parity.checked_checkout(path, main=Path(repo["path"]))
        if parity.holds_submodules(path):
            return (
                f"{str(path)!r} has submodules with stores of their own, and commits can"
                " be there that are nowhere else."
            ), []
        ignored, other = parity.cleanup_contents(path, regenerable)
        if other:
            return f"{str(path)!r} has files that are in no commit: {named(other)}.", []
        if not parity.checkout_idle(path):
            return (
                f"{str(path)!r} has a Git operation in progress, or files whose changes"
                " Git was told not to show."
            ), []
    except (HarnessError, OSError) as exc:
        reason = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
        return f"{str(path)!r} cannot be judged ({reason}).", []
    return "", ignored


def _removal(repo: Path, branch: str, tip: str, checkout: str | None) -> str:
    """The command that removes this one branch with its checkout, for whoever is sure.

    It looks again when it is run: another branch or commit by then stops it, and Git gives
    up no edit, no lock and no branch that has moved.
    """
    ref = "refs/heads/" + branch
    steps: list[str] = []
    if checkout:
        at = ["git", "-C", checkout]
        head = shlex.join([*at, "rev-parse", "HEAD"])
        name = shlex.join([*at, "symbolic-ref", "HEAD"])
        steps.append(f'test "$({head}) $({name})" = {shlex.quote(f"{tip} {ref}")}')
        steps.append(
            shlex.join(["git", "-C", str(repo), "worktree", "remove", checkout])
        )
    steps.append(shlex.join(["git", "-C", str(repo), "update-ref", "-d", ref, tip]))
    return " && ".join(steps)
