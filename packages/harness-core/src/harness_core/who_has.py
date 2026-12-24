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
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    landings,
    own_changes,
    parity,
    paths,
    radar,
    receipts,
    work,
    work_scope,
)
from harness_core.errors import HarnessError
from harness_core.landed_sources import few, named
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
_BLOCKS: Final = 20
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
    # When a landing brought it a new commit, by repository and commit.
    landed: dict[tuple[str, str], When] = field(
        default_factory=dict[tuple[str, str], When]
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
            " WHERE kind IN ('start', 'submit', 'applied') ORDER BY id"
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
        elif kind == "applied":
            # One that waits for its deployment names no repository.
            made = str(entry.get("repo")), _id(entry.get("landed_sha"))
            item.landed.setdefault(made, when)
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


def _commits(repo: Path, names: Sequence[str]) -> list[str]:
    """The commit that each of these names in this checkout, in one question. For a tag it is the one behind it."""
    asked = "".join(f"{name}^{{commit}}\n" for name in names)
    how = ("cat-file", "--batch-check=%(objecttype) %(objectname)")
    said = os.fsdecode(parity.read(repo, *how, data=os.fsencode(asked))).split("\n")
    # Of a name that it does not know, or that can be several, Git says something else.
    return [
        one[7:] if one[:7] == "commit " and OID.fullmatch(one[7:]) else ""
        for one in said[: len(names)]
    ]


def _asked(repo: Path, words: Sequence[str]) -> list[_Range]:
    """The words that name something in this checkout, in one question."""
    cut = [word.rpartition("..") for word in words]
    # As for Git, an end that is left out is what is checked out.
    ends = [
        end
        for low, dots, high in cut
        for end in ((low or "HEAD", high or "HEAD") if dots else (high, high))
    ]
    ids = _commits(repo, ends)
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


def _history(
    repo: Path, tips: Sequence[str]
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """The parents of each commit that these have, a commit before its parents, and when each was made.

    That is all of the history. When Git leaves some of it out, as for `low..high`, it goes by
    the dates of the commits, and after one clock that was behind it names wrong ones.
    """
    how = ("rev-list", "--topo-order", "--parents", "--timestamp", "--stdin")
    raw = parity.read(repo, *how, data=lines(tips)).decode("ascii")
    rows = [row.split() for row in raw.splitlines()]
    return (
        {commit: parents for _, commit, *parents in rows},
        {commit: int(at) for at, commit, *_ in rows},
    )


class _Git:
    """Which branches, and which commits that somebody names, have a commit in their history.

    That is one bit for each of them. So commits with the same bits are alike in all that is
    said here, and whatever is asked about them is asked with their bits.
    """

    def __init__(self, repo: Path, setting: str, others: Collection[str]) -> None:
        self.repo, self.cut = repo, parity.history_cut(repo)
        refs, upstreams = parity.ref_inventory(repo)
        self.branches = {
            ref: tip
            for ref, tip in refs.items()
            if ref.startswith((_HEADS, parity.REMOTE))
        }
        self.folders = parity.worktrees(repo)
        self.root = self.folders[0].get("branch", "")
        self.line = parity.resolve_line(refs, upstreams, self.root, setting)[0] or ""
        tips = own_changes.here(repo, {*self.branches.values(), *others})
        self.bit = {tip: 1 << n for n, tip in enumerate(tips)}
        self.parents, self.times = _history(repo, tips)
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


def _names(git: _Git, commits: Sequence[str]) -> dict[str, str]:
    """Another name by which Git has each of these commits here, where it has one.

    The first choice is a folder without a branch, then a tag or what a lead keeps, and last
    what T3 keeps for itself. There can be tens of thousands. So this is asked only of commits
    that are on no branch. Whatever a branch has need not be looked through for that.
    """
    if not commits:
        return {}
    form = "--format=%(objectname) %(refname)"
    listed = os.fsdecode(parity.read(git.repo, "for-each-ref", form)).splitlines()
    rows = [
        (1 + ref.startswith("refs/t3/"), ref, tip)
        for tip, _, ref in (row.partition(" ") for row in listed)
        if not ref.startswith((_HEADS, parity.REMOTE))
    ]
    rows += [
        (0, f"HEAD in {one['worktree']}", one["HEAD"])
        for one in git.folders
        if "detached" in one
    ]
    rows.sort()
    names = dict[str, tuple[int, str]]()
    behind = _commits(git.repo, [tip for *_, tip in rows])
    for (kind, name, _), commit in zip(rows, behind, strict=True):
        if commit:
            names.setdefault(commit, (kind, name))
    without = [f"^{tip}" for tip in git.branches.values() if tip in git.bit]
    found = dict[str, tuple[int, int, str]]()
    # The best of all that have it, and among equal ones the first on the way down.
    for n, (commit, parents) in enumerate(
        _history(git.repo, [*names, *without])[0].items()
    ):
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
    for ref in git.branches:
        if not ref.startswith(_HEADS):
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
            elif work_scope.makes(why):
                here.add(commit)
        for commit in here:
            made.setdefault(commit, git.name(ref))
    return made


@dataclass
class _Store:
    """What the store says of one repository."""

    items: Mapping[str, _Item]
    # Each landing with its time, the oldest first.
    landed: Sequence[tuple[When | None, landings.Landing]]
    given: Mapping[str, Sequence[tuple[When, str]]]
    began: Mapping[str, Sequence[str]]

    def tips(self) -> set[str]:
        found = {commit for some in self.given.values() for _, commit in some}
        found |= {c for _, x in self.landed for c in (x.commit, x.source_oid, x.onto)}
        return found.union(*self.began.values()) - {""}

    def said(
        self, git: _Git, bits: int, made: int, unread: dict[str, None]
    ) -> list[Row]:
        """What it says of a commit with these bits that was made then: the oldest first, and last what has no time.

        What may have had it too, and nobody can look into any more, goes to `unread`.
        """
        found = list[tuple[When | None, Row]]()
        for when, one in self.landed:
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
                found.append((when, row))
                if one.onto not in git.bit:
                    # An older version did not write that down, or Git has thrown it away.
                    unread[f"where the landing {_landing(row)} began"] = None
                continue
            # A copy is as old as its landing. When it is gone too, only the item can have the time.
            at = when[0] if when else git.times.get(one.commit, made)
            if at >= made:
                name = _landing(row) + (f" from {_when(at)}" if when else "")
                why = "(may have brought it: some of it is not in Git here)"
                unread[f"the landing {name} {why}"] = None
        for wid, given in self.given.items():
            item = self.items[wid]
            for (at, _), commit in given:
                if commit not in git.bit and at >= made:
                    why = (
                        "its commit is not in Git here" if commit else "names no commit"
                    )
                    unread[f"a hand-in of {item.name} from {_when(at)} ({why})"] = None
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
    under = _names(git, [one for one in commits if not git.has[one] & branched])
    blocks: dict[tuple[int, str, str], list[str]] = defaultdict(list)
    for commit in commits:
        where = made.get(commit, ""), under.get(commit, "")
        blocks[git.has[commit], *where].append(commit)
    return {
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


def _store(
    name: str, items: Mapping[str, _Item], landed: Sequence[landings.Landing]
) -> _Store:
    # Of two landings of the same commit for the same item nobody knows which one the time is of.
    often = Counter((one.work_id, one.commit) for one in landed)
    times = {
        (wid, commit): when
        for wid, item in items.items()
        for (repo, commit), when in item.landed.items()
        if repo == name and often[wid, commit] == 1
    }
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
        [(times.get((one.work_id, one.commit)), one) for one in landed],
        given,
        {wid: (one.began or {}).get(name, ()) for wid, one in items.items()},
    )


def listing(
    config: paths.HarnessPaths, ws: Path, words: Sequence[str], asks: str = ""
) -> Row:
    """What Git and the store say of these commits, by repository.

    A word is a commit, or a range as `git log` takes it. `asks` is the item for which
    somebody wants to know. Its own lines are marked, so nobody is sent back to it.
    """
    # A quoted list of commits is one word with a line for each.
    words = [
        one
        for word in words
        for one in [one for one in word.splitlines() if one.strip()] or [word]
    ]
    root = radar.canonical_workspace(ws)
    repos = {receipts.canonical_repo_key(r, root): r for r in parity.members(root)}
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
        try:
            if not (asked := _asked(typed.get(name, repo), words)):
                continue
            known |= {one.word for one in asked}
            records = history.get(name, landings.Records())
            if records.damaged:
                unread[f"a landing in {name}"] = None
            store = _store(name, items, landings.settled(repo, records).landed[::-1])
            ends = {end for one in asked for end in (one.low, one.high) if end}
            setting = parity.line_override(policy, repo.name)
            git = _Git(repo, setting, ends | store.tips())
            if git.cut:
                unread[f"the older history of {name} (a shallow clone)"] = None
            unread |= {
                f"the commit of {git.name(ref)!r} in {name}": None
                for ref, tip in git.branches.items()
                if tip not in git.bit
            }
            found.append({"repo": name, **_blocks(git, store, asked, unread)})
        except (HarnessError, OSError, ValueError) as exc:
            # It can be the one that has them.
            known |= {*words}
            why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            shut.append(f"{name} ({why}): {parity.unreadable(repo)}")
    return {
        **{"repos": found, "asks": asks, "unread": [*unread], "shut": shut},
        "unknown": [word for word in words if word not in known],
    }


def _when(at: int) -> str:
    then = time.localtime(at)
    this_year = then.tm_year == time.localtime().tm_year
    return time.strftime("%d %b %H:%M" if this_year else "%d %b %Y", then)


def _plain(text: str) -> str:
    """A name or a title for a terminal. Somebody else wrote it."""
    return "".join(letter if letter.isprintable() else "?" for letter in text)


def _landing(one: Row) -> str:
    of = f" of {one['branch']!r}" if one["branch"] else ""
    return one["commit"][:7] + of + (f" for {one['item']}" if one["item"] else "")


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
        return said + "." + (f" On {one['on'][0]!r}." if one["on"] else "")
    said = f"{one['item']}{who}{',' * bool(who)} handed {it} in, {one['state']}"
    said += f", ticket last seen as {one['ticket']!r}." if one["ticket"] else "."
    if one["there_at_its_start"]:
        said += f" {were} already there when {one['item']} started."
    if one["again"] is not None:
        since = _when(one["again"])
        said += f" Its last hand-in, from {since}, is not known to have {it}."
    return said


def _after(one: Row) -> bool:
    """Whether it is about an item that was started on top of the commit."""
    return one["kind"] == "hand-in" and bool(one["there_at_its_start"])


def _others(block: Row, asks: str) -> list[Row]:
    """What the store says of anybody but the item that asks."""
    return [one for one in block["said"] if not asks or one["item"] != asks]


def _block(block: Row, asks: str) -> list[str]:
    some, made, on = block["commits"], block["made_on"], block["on"]
    name = block["under"]
    it = "them" if len(some) > 1 else "it"
    out = [
        f"{one['short']}  {_when(one['at'])}  {_plain(one['author'])}  {_plain(one['subject'])}"
        for one in some[:_COMMITS]
    ]
    if more := some[_COMMITS:]:
        out.append(f"and {len(more)} more, up to {more[-1]['short']}")
    where = [f"Made on {made!r}."] * bool(made) + [f"On {named(on)}."] * bool(on)
    where += [f"Git has {it} under {name!r}."] * bool(name)
    if where:
        out.append(f"    {' '.join(where)}")
    said, over = block["said"], max(0, len(block["said"]) - _FACTS)
    # On an unpublished root every later item has what is below. Those go first, the newest of
    # them before the others.
    last = sorted(range(len(said)), key=lambda n: (not _after(said[n]), -n))[:over]
    for n, one in enumerate(said):
        if n not in last:
            when = "time not stored" if one["at"] is None else _when(one["at"])
            fact = _sentence(one, asks, len(some) > 1)
            out.append(f"    {when:<15}  {fact}")
    if over:
        out.append(f"    and {over} more from the store. `--json` has them all.")
    if not _others(block, asks):
        where = "the branches and " if on else "that name and " if name else ""
        out.append(
            f"    This list knows no more of {it}. Look at {where}the author, and run this on the other machines."
        )
    return out


def lines_of(found: Row) -> list[str]:
    """The list for whoever reads it in a terminal. What it leaves out, it counts."""
    out, left = list[str](), [0, 0]
    for repo in found["repos"]:
        if len(found["repos"]) > 1:
            out.append(f"{repo['repo']}:")
        asks = found["asks"]
        said = [one for one in repo["blocks"] if _others(one, asks)]
        rest = [one for one in repo["blocks"] if not _others(one, asks)]
        for block in (*said[:_BLOCKS], *rest[:_SILENT]):
            out += _block(block, asks)
        if repo["empty"]:
            out.append(f"There is no commit in {named(repo['empty'])}.")
        for n, some in enumerate((said[_BLOCKS:], rest[_SILENT:])):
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
        names = named(found["unknown"])
        out.append(
            f"Git knows no commit {names} here, or more than one that begins so."
        )
    return out
