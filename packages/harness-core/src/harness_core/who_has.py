"""Who has a commit: what Git and the store say of it, and no word on whose it is.

Each version that concluded that sent somebody to the wrong place on an ordinary day. So a
line here is one fact that is written down somewhere: on which branch Git's log says that a
commit was made, on which it lies, which item handed it in, and which landing brought it.
Those with a time come in that order. Whoever reads them judges.

No line says that something did not happen. Git throws commits away, the store forgets, and
there are other machines. What may have had the commit too, and nobody can look into any
more, is named once, in `unread`.

The number of commands and of reads does not depend on how many commits are asked about.
"""

import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    damaged_names,
    landings,
    neighbours,
    own_changes,
    parity,
    paths,
    radar,
    receipts,
    screen,
    shared,
    work,
)
from harness_core.errors import HarnessError
from harness_core.landed_sources import few
from harness_core.leak.repository import OID, lines

type Row = dict[str, Any]
type When = tuple[int, int]
"""The second in which something was written down, and the number of that entry. Two can have the same second."""

_HEADS: Final = "refs/heads/"
# Every other state of an item is an open one, also one that a later version adds.
_CLOSED: Final = {
    **{"done": "closed", "landed": "closed"},
    "closed_unverified": "closed unverified",
}
# What is printed: so many commits and facts of one block, so many blocks of which the store
# says something, and so many others.
_COMMITS: Final = 5
_FACTS: Final = 8
BLOCKS: Final = 20
_SILENT: Final = 5
# By so much the clocks of two machines can differ.
_CLOCKS: Final = 86_400


@dataclass
class _Item:
    # Its ticket, or its own ID without one.
    name: str
    state: str
    # What the ticket was last seen as.
    ticket: str
    # What was checked out when it was started first, by repository. Empty where nobody wrote it down.
    began: Mapping[str, Sequence[str]] | None = None
    # Each hand-in with its commit in each repository. That is empty where nobody knows it,
    # and without any repository nobody knows where it was.
    given: list[tuple[When, Mapping[str, str]]] = field(
        default_factory=list[tuple[When, Mapping[str, str]]]
    )


def _table(said: object) -> Row:
    return cast(Row, said) if isinstance(said, dict) else {}


def _id(said: object) -> str:
    """The ID of a commit. Empty where an entry holds anything else, or nothing."""
    return said if isinstance(said, str) and OID.fullmatch(said) else ""


def _items(config: paths.HarnessPaths, ws: Path) -> dict[str, _Item]:
    """All items of this workspace with what they handed in, in two reads for any number.

    Only what an entry says itself counts. An older version wrote down less, and one that is
    damaged says nothing at all.
    """
    with work.open_db(config, ws) as db:
        if db is None:
            return {}
        rows = db.execute(
            "SELECT id, colophon_key, status, remote_status FROM work_items"
        ).fetchall()
        history = db.execute(
            "SELECT work_id, kind, meta_json, created_at, id FROM work_events"
            " WHERE kind IN ('start', 'submit') ORDER BY id"
        ).fetchall()
    items = {
        wid: _Item(key or wid, _CLOSED.get(status, "open"), ticket)
        for wid, key, status, ticket in rows
    }
    for wid, kind, raw, at, number in history:
        if not (item := items.get(wid)):
            continue
        entry, when = dict[str, Any](), (at, number)
        with suppress(ValueError):
            entry = _table(json.loads(raw))
        if kind == "submit":
            commits = _table(entry.get("commits"))
            where = _table(entry.get("trees"))
            item.given.append((when, {repo: _id(commits.get(repo)) for repo in where}))
        elif item.began is None:
            # Opened again it begins with its own commits.
            item.began = {
                repo: [_id(one) for one in cast(list[object], some)]
                for repo, some in _table(entry.get("heads")).items()
                if isinstance(some, list)
            }
    return items


class _Range(NamedTuple):
    """What somebody asks about. A single commit has no lower end."""

    word: str
    low: str
    high: str


def commits_of(
    repo: Path, names: Sequence[str], warned: list[str] | None = None
) -> list[str]:
    """The commit that each of these names in this checkout, in one question. For a tag it is the one behind it.

    `warned` gets what Git says of a name that it cannot read."""
    asked = "".join(f"{name}^{{commit}}\n" for name in names)
    how = ("cat-file", "--batch-check=%(objecttype) %(objectname)")
    raw = parity.read(repo, *how, data=os.fsencode(asked), warned=warned)
    said = os.fsdecode(raw).split("\n")
    # Of a name that it does not know, or that can be several, Git says something else.
    return [
        one[7:] if one[:7] == "commit " and OID.fullmatch(one[7:]) else ""
        for one in said[: len(names)]
    ]


def _asked(repo: Path, words: Sequence[str], warned: list[str]) -> list[_Range]:
    """The words that name something in this checkout, in one question."""
    cut = [word.rpartition("..") for word in words]
    # As for Git, an end that is left out is what is checked out.
    ends = [
        end
        for low, dots, high in cut
        for end in ((low or "HEAD", high or "HEAD") if dots else (high, high))
    ]
    ids = commits_of(repo, ends, warned)
    return [
        _Range(word, ids[2 * n] if cut[n][1] else "", ids[2 * n + 1])
        for n, word in enumerate(words)
        if all(ids[2 * n : 2 * n + 2])
    ]


def _shown(repo: Path, commits: Sequence[str]) -> dict[str, Row]:
    """What Git itself says of these commits, in one question for all of them."""
    if not commits:
        # Without a commit Git would answer for the one that is checked out.
        return {}
    how = ("log", "--no-walk=unsorted", "--no-show-signature", "--stdin")
    form = "--format=%H%x00%h%x00%at%x00%an%x00%s"
    raw = parity.read(repo, *how, form, data=lines(commits)).decode(errors="replace")
    found: dict[str, Row] = {}
    for row in raw.split("\n")[:-1]:
        commit, short, at, author, subject = row.split("\0", 4)
        found[commit] = {
            **{"commit": commit, "short": short, "at": int(at)},
            **{"author": author, "subject": subject},
        }
    return found


class _Git:
    """Which branches, and which commits that somebody names, have a commit in their history.

    That is one bit for each of them. So commits with the same bits are alike in all that is
    said here, and whatever is asked about them is asked with their bits.
    """

    def __init__(
        self,
        repo: Path,
        setting: str,
        others: Collection[str],
        meant: Collection[str] | None,
    ) -> None:
        self.repo, self.cut, self.meant = repo, parity.history_cut(repo), meant
        # People decide by this list. So it also looks for what Git leaves out without a word.
        self.broken: dict[str, parity.Way] = {}
        refs, upstreams = parity.ref_inventory(repo, broken=self.broken, decides=True)
        self.branches = {
            ref: tip
            for ref, tip in refs.items()
            if ref.startswith((_HEADS, parity.REMOTE)) and self.may(ref)
        }
        self.folders = parity.worktrees(repo)
        self.root = self.folders[0].get("branch", "")
        self.line = (
            parity.resolve_line(refs, upstreams, self.root, setting, self.broken)[0]
            or ""
        )
        # A folder whose own HEAD is damaged stands on nothing that anybody can read.
        self.broken |= damaged_names.headless(self.folders)
        tips = own_changes.here(repo, {*self.branches.values(), *others})
        self.bit = {tip: 1 << n for n, tip in enumerate(tips)}
        self.parents, self.times = parity.history(repo, tips)
        self.has = dict(self.bit)
        for commit, parents in self.parents.items():
            for parent in parents:
                self.has[parent] = self.has.get(parent, 0) | self.has[commit]
        # First the published line and the root, then the branch that went on the least.
        depth = {commit: n for n, commit in enumerate(reversed(self.parents))}
        self.order = sorted(
            (ref for ref, tip in self.branches.items() if tip in self.bit),
            key=lambda ref: (
                *(ref != self.line, ref != self.root),
                depth[self.branches[ref]],
            ),
        )

    def may(self, ref: str) -> bool:
        """Whether whoever reads the list may hear of this name."""
        return self.meant is None or ref in self.meant

    def holds(self, tip: str, bits: int) -> bool:
        """Whether it has a commit with these bits. It has none that anybody knows of if Git does not have it."""
        return bool(self.bit.get(tip, 0) & bits)

    def on(self, bits: int) -> list[str]:
        return [
            self.name(ref) for ref in self.order if self.holds(self.branches[ref], bits)
        ]

    def name(self, ref: str) -> str:
        """What people call it. One here that is called like one at the server keeps its whole name."""
        short = ref.removeprefix(_HEADS).removeprefix(parity.REMOTE)
        taken = ref.startswith(_HEADS) and parity.REMOTE + short in self.branches
        return ref if taken else short


def _left_out(
    repo: Path, broken: Mapping[str, parity.Way], meant: Collection[str] | None
) -> dict[str, None]:
    """What Git leaves out of its lists. It can have any commit. Each way out names what is damaged, so nobody else reads it."""
    ways = broken.values() if meant is None else ()
    return {f"a name in {repo.name} ({way})": None for way in ways}


def _names(
    git: _Git, commits: Sequence[str], unread: dict[str, None]
) -> dict[str, str]:
    """Another name by which Git has each of these commits here, where it has one.

    The first choice is a folder without a branch, then a tag or what a lead keeps, and last
    what T3 keeps for itself. There can be tens of thousands. So this is asked only of commits
    that are on no branch. Whatever a branch has need not be looked through for that.

    Git can have lost a commit below one of them. That hides nothing else, and goes to `unread`.
    """
    if not commits:
        return {}
    form, warned = "--format=%(objectname) %(refname)", list[str]()
    raw = parity.read(git.repo, "for-each-ref", form, warned=warned)
    rows = (row.partition(" ") for row in os.fsdecode(raw).split("\n")[:-1])
    listed = damaged_names.standing({ref: tip for tip, _, ref in rows}, warned)
    broken = damaged_names.ways(git.repo, warned, listed)
    unread |= _left_out(git.repo, broken, git.meant)
    rows = [
        (1 + ref.startswith("refs/t3/"), ref, tip)
        for ref, tip in listed.items()
        if not ref.startswith((_HEADS, parity.REMOTE)) and git.may(ref)
    ]
    rows += [
        (0, f"HEAD in {one['worktree']}", one["HEAD"])
        for one in (git.folders if git.meant is None else ())
        if "detached" in one and one["worktree"] not in git.broken
    ]
    rows.sort()
    behind = tips = [tip for *_, tip in rows]
    without = [f"^{tip}" for tip in git.branches.values() if tip in git.bit]
    how = ("rev-list", "--topo-order", "--parents", "--missing=print", "--stdin")
    try:
        behind = commits_of(git.repo, tips)
        raw = parity.read(git.repo, *how, data=lines([*tips, *without]))
        below = raw.decode("ascii").splitlines()
    except HarnessError:
        # Git goes on past a commit that is gone, and stops at one that is damaged.
        below = [*filter(None, behind), "?"]
    names = dict[str, tuple[int, str]]()
    for (kind, name, _), commit in zip(rows, behind, strict=True):
        names.setdefault(commit, (kind, name))
    found = dict[str, tuple[int, int, str]]()
    # The best of all that have it, and among equal ones the first on the way down.
    for n, (commit, *parents) in enumerate(map(str.split, below)):
        if commit[0] == "?":
            what = f"a part of the history of tags and other names in {git.repo.name}"
            why = "`git fsck --connectivity-only` names what is lost or damaged"
            unread[f"{what} (Git can't read it, and {why})"] = None
        if commit in names:
            own = names[commit][0], n, names[commit][1]
            found[commit] = min(own, found.get(commit, own))
        if best := found.get(commit):
            for parent in parents:
                found[parent] = min(best, found.get(parent, best))
    return {commit: found[commit][2] for commit in commits if commit in found}


def _made(git: _Git, unread: dict[str, None]) -> dict[str, str]:
    """Each commit that Git's logs say was made on a branch, with that branch.

    A rebase, a pick or a landing makes a commit of its own, however much it looks like another one.
    """
    made: dict[str, str] = {}
    # The log of a branch that Git cannot read is still there.
    for ref in (*git.branches, *filter(damaged_names.shown, git.broken)):
        if not ref.startswith(_HEADS) or not git.may(ref):
            continue
        try:
            moves = parity.ref_moves(git.repo, ref)
        except OSError, ValueError:
            unread[f"Git's log of {git.name(ref)!r} in {git.repo.name}"] = None
            continue
        here = set[str]()
        for _, commit, _, why in moves:
            if why.startswith("Branch: copied "):
                # A copy takes the log along. What that says so far was made on the other branch.
                here.clear()
            elif parity.makes(why):
                here.add(commit)
        for commit in here:
            made.setdefault(commit, git.name(ref))
    return made


@dataclass
class _Store:
    """What the store says of one repository."""

    items: Mapping[str, _Item]
    # The oldest first.
    landed: Sequence[landings.Landing]
    given: Mapping[str, Sequence[tuple[When, str]]]
    began: Mapping[str, Sequence[str]]

    def tips(self) -> set[str]:
        found = {commit for some in self.given.values() for _, commit in some}
        found |= {c for x in self.landed for c in (x.commit, x.source_oid, x.onto)}
        return found.union(*self.began.values()) - {""}

    def said(
        self, git: _Git, bits: int, made: int, unread: dict[str, None]
    ) -> list[Row]:
        """What it says of a commit with these bits that was made then: the oldest first, and last what has no time.

        What may have had it too, and nobody can look into any more, goes to `unread`.
        """
        found = list[tuple[When | None, Row]]()
        for one in self.landed:
            ends = {one.commit, one.source_oid}
            has = any(git.holds(end, bits) for end in ends)
            if git.holds(one.onto, bits) or not has and ends <= git.bit.keys():
                # It was there before this landing, or is in none of its commits.
                continue
            item = self.items.get(one.work_id)
            row = {"kind": "landing", "item": item.name if item else one.work_id}
            row |= {"branch": one.branch, "commit": one.commit, "onto": one.onto}
            row |= {"source": one.source_oid, "on": git.on(git.has.get(one.commit, 0))}
            row |= {"sure": one.onto in git.bit and not git.cut}
            if has:
                # In the same second it comes after what was handed in.
                found.append(((one.at, sys.maxsize) if one.at else None, row))
                if one.onto not in git.bit:
                    # An older version did not write that down, or Git has thrown it away.
                    unread[f"where the landing {_landing(row)} began"] = None
                continue
            # An older version wrote down no time. Then a copy that is still there is as old as its landing.
            if (one.at or git.times.get(one.commit, made)) >= made:
                name = _landing(row) + (f" from {clock(one.at)}" if one.at else "")
                why = "(may have brought it: some of it is not in Git here)"
                unread[f"the landing {name} {why}"] = None
        for wid, given in self.given.items():
            item = self.items[wid]
            for (at, _), commit in given:
                if commit not in git.bit and at >= made:
                    why = (
                        "its commit is not in Git here" if commit else "names no commit"
                    )
                    unread[f"a hand-in of {item.name} from {clock(at)} ({why})"] = None
            if had := [when for when, commit in given if git.holds(commit, bits)]:
                begun = any(git.holds(head, bits) for head in self.began[wid])
                last, now = given[-1]
                row = {"kind": "hand-in", "item": item.name, "state": item.state}
                row |= {"ticket": item.ticket, "there_at_its_start": begun or None}
                # Handed in again since, and nobody knows that it still has it.
                row |= {"again": None if git.holds(now, bits) else last[0]}
                found.append((had[0], row))
        found.sort(key=lambda one: (one[0] is None, one[0] or (0, 0)))
        return [{"at": when[0] if when else None, **row} for when, row in found]


def published(repo: Path) -> str:
    """The published line of this repository, by its short name. Empty where none is known."""
    broken: dict[str, parity.Way] = {}
    refs, upstreams = parity.ref_inventory(repo, broken=broken)
    root = parity.worktrees(repo)[0].get("branch", "")
    setting = parity.line_override(
        parity.policy(radar.canonical_workspace(repo)), repo.name
    )
    line = parity.resolve_line(refs, upstreams, root, setting, broken)[0]
    return (line or "").removeprefix(_HEADS).removeprefix(parity.REMOTE)


def _blocks(
    git: _Git, store: _Store, asked: Sequence[_Range], unread: dict[str, None]
) -> Row:
    """What is known of these commits. Those of which the same is known are one block."""
    ranges = [one for one in asked if one.low]
    single = {one.high for one in asked if not one.low}

    def wanted(commit: str) -> bool:
        bits = git.has[commit]
        between = any(
            git.holds(one.high, bits) and not git.holds(one.low, bits) for one in ranges
        )
        return between or commit in single

    commits = [commit for commit in reversed(git.parents) if wanted(commit)]
    made, shown = _made(git, unread), _shown(git.repo, commits)
    branched = 0
    for tip in git.branches.values():
        branched |= git.bit.get(tip, 0)
    alone = [one for one in commits if not git.has[one] & branched]
    under = _names(git, alone, unread)
    blocks: dict[tuple[int, str, str], list[str]] = defaultdict(list)
    for commit in commits:
        where = made.get(commit, ""), under.get(commit, "")
        blocks[git.has[commit], *where].append(commit)
    return {
        "line": git.name(git.line) if git.line else "",
        "ends": {one.word: one.high for one in asked},
        "empty": [one.word for one in ranges if git.holds(one.low, git.has[one.high])],
        "blocks": [
            {
                "commits": [shown[commit] for commit in some],
                "made_on": where,
                "on": git.on(bits),
                "under": name,
                "said": store.said(
                    git, bits, min(git.times[one] for one in some) - _CLOCKS, unread
                ),
            }
            for (bits, where, name), some in blocks.items()
        ],
    }


def _shut(what: str, at: Path, error: Exception) -> str:
    why = getattr(error, "sqlite_errorname", "") or type(error).__name__
    return (
        f"The {what} of this workspace can't be read ({why}), so what they say is missing"
        f" here. Run the command again. If it says the same, look at {at}."
    )


def _unanswered(name: str, repo: Path, exc: Exception) -> str:
    why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    return f"{name} ({why}): {parity.unreadable(repo)}"


def _store(
    name: str, items: Mapping[str, _Item], landed: Sequence[landings.Landing]
) -> _Store:
    given = {
        wid: [
            (when, said.get(name, ""))
            for when, said in item.given
            if name in said or not said
        ]
        for wid, item in items.items()
    }
    return _Store(
        items,
        landed,
        given,
        {wid: (one.began or {}).get(name, ()) for wid, one in items.items()},
    )


def listing(
    config: paths.HarnessPaths,
    ws: Path,
    words: Sequence[str],
    asks: str = "",
    only: Mapping[str, Collection[str]] | None = None,
) -> Row:
    """What Git and the store say of these commits, by repository.

    A word is a commit, or a range as `git log` takes it. `asks` is the item for which
    somebody wants to know. Its own lines are marked, so nobody is sent back to it.

    A list for another machine is made with `only`: the repositories that it may hear of, each with the names that are meant
    for it. Nothing else is looked into, or named. That Git can't read a name is then for the caller to say.
    """
    # A quoted list of commits is one word with a line for each.
    words = [
        one
        for word in words
        for one in [one for one in word.splitlines() if one.strip()] or [word]
    ]
    root = radar.canonical_workspace(ws)
    repos = {receipts.canonical_repo_key(r, root): r for r in parity.members(root)}
    repos = {n: repo for n, repo in repos.items() if only is None or n in only}
    # In a worktree HEAD is what is checked out there.
    typed = {receipts.canonical_repo_key(r, ws): r for r in parity.members(ws)}
    unread, shut = dict[str, None](), list[str]()
    items, history = dict[str, _Item](), dict[str, landings.Records]()
    try:
        items = _items(config, root)
        if asks:
            names = {wid: item.name for wid, item in items.items()}
            names |= {name: name for name in names.values()}
            asks = names.get(asks) or names.get(asks.upper(), "")
            if not asks:
                raise HarnessError("work_item_not_found")
    except (sqlite3.Error, OSError) as exc:
        shut.append(_shut("work items", work.db_path(config, root), exc))
    try:
        with radar.open_db(config, root) as db:
            history = landings.read(db, [*repos]) if db is not None else history
    except (sqlite3.Error, OSError) as exc:
        shut.append(_shut("landings", config.state / "radar", exc))
    policy = parity.policy(root)
    found, known = list[Row](), set[str]()
    for name, repo in repos.items():
        meant = None if only is None else only[name]
        try:
            warned = list[str]()
            asked = _asked(typed.get(name, repo), words, warned)
            broken = damaged_names.ways(repo, warned, ())
            # Beside that it says here for example that a word can be two names.
            broken.pop(damaged_names.REST, None)
            unread |= _left_out(repo, broken, meant)
            if not asked:
                continue
            known |= {one.word for one in asked}
            records = history.get(name, landings.Records())
            if records.damaged:
                unread[f"a landing in {name}"] = None
            store = _store(name, items, landings.settled(repo, records).landed[::-1])
            ends = {end for one in asked for end in (one.low, one.high) if end}
            setting = parity.line_override(policy, repo.name)
            git = _Git(repo, setting, ends | store.tips(), meant)
            if git.cut:
                unread[f"the older history of {name} (a shallow clone)"] = None
            unread |= _left_out(repo, git.broken, meant)
            unread |= {
                f"the commit of {git.name(ref)!r} in {name}": None
                for ref, tip in git.branches.items()
                if tip not in git.bit
            }
            found.append({"repo": name, **_blocks(git, store, asked, unread)})
        except (HarnessError, OSError, ValueError) as exc:
            # It can be the one that has them.
            known |= {*words}
            shut.append(_unanswered(name, repo, exc))
    unknown = [word for word in words if word not in known]
    for name, repo in repos.items() if unknown else ():
        # It can be the name of a branch that Git leaves out without a word.
        broken = dict[str, parity.Way]()
        try:
            parity.ref_inventory(repo, broken=broken, decides=True)
        except HarnessError as exc:
            shut.append(_unanswered(name, repo, exc))
        unread |= _left_out(repo, broken, None if only is None else only[name])
    return {
        **{"repos": found, "asks": asks, "unread": [*unread], "shut": shut},
        "unknown": unknown,
    }


def _name(ref: str) -> str:
    """The name of a branch or a folder, as it is. Somebody else has chosen it."""
    said = screen.name(ref)
    return said if said == screen.HIDDEN else f"'{said}'"


def _named(names: Sequence[str]) -> str:
    return few([_name(one) for one in names])


def clock(at: int) -> str:
    then = time.localtime(at)
    this_year = then.tm_year == time.localtime().tm_year
    return time.strftime("%d %b %H:%M" if this_year else "%d %b %Y", then)


def _landing(one: Row) -> str:
    of = f" of {_name(one['branch'])}" if one["branch"] else ""
    item = f" for {screen.line(one['item'])}" if one["item"] else ""
    return one["commit"][:7] + of + item


def _sentence(one: Row, asks: str, several: bool) -> str:
    """One fact of the store in words."""
    who = ", which asks" if one["item"] == asks != "" else ""
    it, were = ("them", "They were") if several else ("it", "It was")
    if one["kind"] == "landing":
        said = f"Landing {_landing(one)}{who}"
        if one["source"] != one["commit"]:
            said += f", made from {one['source'][:7]}"
        if not one["sure"]:
            said += (
                f", may have brought {it}: nobody knows if {were.lower()} there before"
            )
        # The first one is the published line, or else the root.
        return said + "." + (f" On {_name(one['on'][0])}." if one["on"] else "")
    item, state = screen.line(one["item"]), screen.line(one["state"])
    said = f"{item}{who}{',' * bool(who)} handed {it} in, {state}"
    seen = one["ticket"] and screen.line(one["ticket"])
    said += f", ticket last seen as '{seen}'." if seen else "."
    if one["there_at_its_start"]:
        said += f" {were} already there when {item} started."
    if one["again"] is not None:
        since = clock(one["again"])
        said += f" Its last hand-in, from {since}, is not known to have {it}."
    return said


def _after(one: Row) -> bool:
    """Whether it is about an item that was started on top of the commit."""
    return one["kind"] == "hand-in" and bool(one["there_at_its_start"])


def _others(block: Row, asks: str) -> list[Row]:
    """What the store says of anybody but the item that asks."""
    return [one for one in block["said"] if not asks or one["item"] != asks]


def _sent(one: Row) -> str:
    """One name at the shared place in words: from whom the commit has come, and which thread works there."""
    what = {shared.HEADS: "branch", shared.OPEN: "open work of the folder"}
    said = (
        f"From {screen.name(one['machine'])}: {what[one['kind']]} {_name(one['rest'])}"
    )
    if one["over"]:
        said += f", as it was until {clock(int(one['since']))}"
    if one["on_top"]:
        said += f", {one['on_top']} commit(s) after it"
    for who in one["who"]:
        title, state = screen.line(who["title"], 80), screen.line(who["state"], 40)
        way = neighbours.send(who["machine"], who["thread"], who["state"])
        said += f". Thread “{title}”, {state}: {way}" if title else f". {way}"
    return f"{said}."


def block_lines(
    block: Row, asks: str, *, alone: bool, more_below: bool = False
) -> list[str]:
    """Commits of which the same is known. `alone`: the shared place was not asked. `more_below`: it says more of them."""
    some, made, on = block["commits"], block["made_on"], block["on"]
    name = block["under"]
    it = "them" if len(some) > 1 else "it"
    out = [
        f"{one['short']}  {clock(one['at'])}  {screen.line(one['author'])}  {screen.line(one['subject'])}"
        for one in some[:_COMMITS]
    ]
    if more := some[_COMMITS:]:
        out.append(f"and {len(more)} more, up to {more[-1]['short']}")
    where = [f"Made on {_name(made)}."] * bool(made) + [f"On {_named(on)}."] * bool(on)
    # Of a name at the shared place the line below says more.
    told = block.get("sent") and shared.named(name)
    where += [f"Git has {it} under {_name(name)}."] * bool(name and not told)
    if where:
        out.append(f"    {' '.join(where)}")
    said, over = block["said"], max(0, len(block["said"]) - _FACTS)
    # On an unpublished root every later item has what is below. Those go first, the newest of
    # them before the others.
    last = sorted(range(len(said)), key=lambda n: (not _after(said[n]), -n))[:over]
    for n, one in enumerate(said):
        if n not in last:
            when = "time not stored" if one["at"] is None else clock(one["at"])
            fact = _sentence(one, asks, len(some) > 1)
            out.append(f"    {when:<15}  {fact}")
    if over:
        out.append(f"    and {over} more from the store. `--json` has them all.")
    sent = block.get("sent", ())
    out += [f"    {_sent(one)}" for one in sent]
    if more := block.get("more_sent"):
        out.append(f"    And {more} more names there that have it.")
    if not sent and not more_below and not _others(block, asks):
        where = "the branches and " if on else "that name and " if name else ""
        more = ", and run this on the other machines" if alone else ""
        out.append(
            f"    This list knows no more of {it}. Look at {where}the author{more}."
        )
    return out


def lines_of(found: Row) -> list[str]:
    """The list for whoever reads it in a terminal. What it leaves out, it counts."""
    out, left = list[str](), [0, 0]
    # The shared place was asked too, and has the commits of all machines.
    there: Row | None = found.get("there")
    alone = not there or not there["name"] or bool(there["why"])
    told = {
        row["commit"]
        for repo in (there["repos"] if there else ())
        for block in repo["blocks"]
        for row in block["commits"]
    }
    for repo in found["repos"]:
        if len(found["repos"]) > 1:
            out.append(f"{screen.name(repo['repo'])}:")
        asks = found["asks"]
        said = [one for one in repo["blocks"] if _others(one, asks)]
        rest = [one for one in repo["blocks"] if not _others(one, asks)]
        for block in (*said[:BLOCKS], *rest[:_SILENT]):
            below = told.issuperset(one["commit"] for one in block["commits"])
            out += block_lines(block, asks, alone=alone, more_below=below)
        if repo["empty"]:
            out.append(f"There is no commit in {_named(repo['empty'])}.")
        for n, some in enumerate((said[BLOCKS:], rest[_SILENT:])):
            left[n] += sum(len(one["commits"]) for one in some)
    if any(left):
        out.append(
            f"Commits left out here: {left[0]} of which the store says more, and {left[1]}"
            " others. `--json` has them all."
        )
    if found["unread"]:
        out.append(
            f"Nobody can look into this, so something can be missing above: {few(found['unread'])}."
        )
    out += found["shut"]
    if found["unknown"]:
        names = _named(found["unknown"])
        out.append(
            f"Git knows no commit {names} here, or more than one that begins so."
        )
    return out
