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
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from harness_core import landings, merge_preview, parity
from harness_core.errors import HarnessError
from harness_core.parity import Row

_UNSAID = "Git could not say whether the root has all of it."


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
) -> list[Left]:
    """Those of these branches whose very tip was landed, while the root holds it.

    `repo` is this repository as an inventory describes it. Five questions to Git for all
    of them, and three more in each checkout that nothing else keeps.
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
        every = {row.commit for row in records.made}
        held = parity.reached(root, head, every, trees=trees)
    except HarnessError:
        # That is no "no", so what is known to have landed is named all the same.
        done = {x.source_oid for x in (*records.landed, *records.published)}
        return [Left(b, [], "", _UNSAID, []) for b in branches if b["oid"] in done]
    sure = [x for x in records.landed if x.applied and x.onto and x.commit in held]
    tips = {b["oid"] for b in branches} & {x.source_oid for x in sure}
    try:
        lost = _lost(root, head, trees[head], sure, sorted(tips))
    except HarnessError, ValueError:
        lost = dict.fromkeys(tips, _UNSAID)
    found: list[Left] = []
    for b in branches:
        rows = [x for x in made[b["oid"]] if x.commit in held]
        if not rows:
            continue
        why = lost[b["oid"]] if b["oid"] in lost else _unproven(rows)
        ignored: list[str] = []
        if b["protected"]:
            why = "It is a protected branch."
        elif not why and b["path"]:
            why, ignored = _in_checkout(repo, b, regenerable)
        command = "" if why else _removal(root, b["branch"], b["oid"], b["path"])
        as_what = sorted({x.commit for x in rows})
        found.append(Left(b, as_what, command, why, ignored))
    return found


def _unproven(rows: Sequence[landings.Landing | landings.Published]) -> str:
    """Why these rows do not say that the source was landed here and is finished with."""
    if any(isinstance(x, landings.Published) for x in rows):
        return "It was published together with others, and not landed here."
    if any(isinstance(x, landings.Landing) and (x.applied or x.older) for x in rows):
        return (
            "An older version landed it and did not write down where that began, so"
            " nobody can tell from here whether the root still has all of it."
        )
    return (
        "That landing was cut off. To land it again finishes it, and removes nothing."
    )


def _lost(
    root: Path,
    head: str,
    tree: str,
    rows: Sequence[landings.Landing],
    tips: Sequence[str],
) -> dict[str, str]:
    """For each of these tips why the root may not have all of it any more, or nothing.

    A later commit can take a change back without saying so. So Git is asked what it would
    change to bring everything in once more: the branch as a whole, or else each landing
    of its commits. Where that changes nothing, all of it is there.
    """
    if not tips:
        return {}
    began = sorted({x.onto for x in rows})
    since = began[0]
    if began[1:]:
        asked = ("merge-base", "--octopus", *began)
        since = parity.read(root, *asked).decode("ascii").strip()
    raw = parity.read(root, "rev-list", "--parents", *tips, head, "--not", since, "--")
    parents = {c: above for c, *above in map(str.split, raw.decode().splitlines())}
    known: dict[str, set[str]] = {}

    def reach(start: str) -> set[str]:
        if start not in known:
            known[start], ahead = set(), [start]
            while ahead:
                if (at := ahead.pop()) in parents and at not in known[start]:
                    known[start].add(at)
                    ahead += parents[at]
        return known[start]

    # Each merge by its base and by what comes in. The first is of the whole branch.
    whole: dict[str, list[tuple[str, str]]] = {}
    parts: dict[str, list[tuple[str, str]]] = {}
    for tip in tips:
        mine = [x for x in rows if x.source_oid in reach(tip)]
        parts[tip] = [(x.onto, x.commit) for x in mine]
        own = {c for c in reach(tip) if any(c not in reach(x.onto) for x in mine)}
        below = {above for commit in own for above in parents[commit]} - own
        # Several, where it merged something in the meantime. Then only its landings say it.
        whole[tip] = [(fork, tip) for fork in below] if len(below) == 1 else []
    pairs = sorted({x for by in (whole, parts) for one in by.values() for x in one})
    raw = parity.read(
        root,
        *("merge-tree", "--stdin", "--write-tree", "--name-only"),
        *("--no-messages", "-z"),
        data="".join(f"{base} -- {head} {x}\n" for base, x in pairs).encode("ascii"),
    )
    left = dict(zip(pairs, merge_preview.parse_previews(raw, len(pairs)), strict=True))
    said: dict[str, str] = {}
    for tip in tips:
        asked = [one for one in (whole[tip], parts[tip]) if one]
        if any(all(left[x].tree == tree for x in one) for one in asked):
            said[tip] = ""
        elif clash := sorted({p for x in asked[0] for p in left[x].conflicts}):
            said[tip] = (
                f"The root has changed the same places in {named(clash)} since, so"
                " nobody can tell from here whether it still has all of it."
            )
        else:
            said[tip] = (
                "The root does not have all of it any more: a later commit took back or"
                " moved a part of it."
            )
    return said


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
