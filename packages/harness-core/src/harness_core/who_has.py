"""Who has a commit: what Git and the store say of it, and no word on whose it is.

Each version that concluded that sent somebody to the wrong place on an ordinary day. So a
line here is one fact that is written down somewhere: on which branch Git's log says that a
commit was made, on which it lies, which item handed it in, and which landing took it. Those
with a time come in that order. Whoever reads them judges.

What is not known is said as well: a landing whose time nobody stored, a commit that Git no
longer has, an entry that cannot be read. An empty list never stands for "nobody", and what
could not be looked up never stands for "no".

The number of commands and of reads does not depend on how many commits are asked about.
"""

import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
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
_KINDS: Final = {"start": "the start", "submit": "a hand-in", "applied": "a landing"}
# What is printed: so many commits and facts of one block, so many blocks of which the store
# says something, and so many others.
_COMMITS: Final = 5
_FACTS: Final = 8
_BLOCKS: Final = 20
_SILENT: Final = 5


@dataclass
class _Item:
    # Its ticket, or its own ID without one.
    name: str
    state: str
    # What the ticket was last seen as.
    ticket: str
    # The commit on record in each repository. A hand-in or a landing wrote it there.
    pins: Mapping[str, str] = field(default_factory=dict[str, str])
    # Where nobody knows that it is of a hand-in: a landing came after that, or an entry that
    # nobody can read.
    apart: set[str] = field(default_factory=set[str])
    # What was checked out when it was started first, by repository. None before its start.
    began: Mapping[str, Sequence[str]] | None = None
    # Each hand-in with its commit in each repository. That is empty where it is not written down.
    given: list[tuple[When, Mapping[str, str]]] = field(
        default_factory=list[tuple[When, Mapping[str, str]]]
    )
    # When a landing brought it a new commit, by repository and commit.
    landed: dict[str, dict[str, When]] = field(
        default_factory=dict[str, dict[str, When]]
    )

    def read(self, kind: str, raw: str, when: When) -> None:
        """Take in one entry of its history. Raises where nobody can read that."""
        if kind == "start":
            if self.began is not None:
                # Opened again it begins with its own commits.
                return
            self.began = {}
        entry = _table(json.loads(raw or "{}"))
        if kind == "start":
            heads = _table(entry.get("heads", {}))
            self.began = {name: _ids(some) for name, some in heads.items()}
        elif kind == "submit":
            # The version before this one wrote down the trees alone, and an older one neither.
            trees = _table(entry.get("trees", {}))
            commits = _table(entry.get("commits", {}))
            said = dict.fromkeys(trees, "")
            said |= {name: _id(one) for name, one in commits.items()}
            self.given.append((when, said))
            self.apart -= said.keys()
        elif "environment" not in entry:
            # With one it says that the item waits for its deployment, and not when it was landed.
            repo, commit = entry.get("repo"), _id(entry.get("landed_sha"))
            if not isinstance(repo, str):
                raise ValueError
            self.landed.setdefault(repo, {}).setdefault(commit, when)
            self.apart.add(repo)

    def hand_ins(self, repo: str) -> list[tuple[When | None, str]]:
        """When it handed something in there, and which commit. Of an older hand-in only the last is known."""
        found = [(when, said[repo]) for when, said in self.given if repo in said]
        result = list[tuple[When | None, str]](found)
        pin = "" if repo in self.apart else self.pins.get(repo, "")
        if pin and not (found and found[-1][1]):
            result[-1:] = [(found[-1][0] if found else None, pin)]
        return result


def _table(said: object) -> Row:
    if not isinstance(said, dict):
        raise ValueError
    return cast(Row, said)


def _id(said: object) -> str:
    """The ID of a commit. Raises where an entry holds anything else."""
    if not isinstance(said, str) or not OID.fullmatch(said):
        raise ValueError
    return said


def _ids(said: object) -> list[str]:
    if not isinstance(said, list):
        raise ValueError
    return [_id(one) for one in cast(list[object], said)]


def _items(config: paths.HarnessPaths, ws: Path, unread: list[str]) -> dict[str, _Item]:
    """All items of this workspace with what they handed in, in two reads for any number."""
    with work.open_db(config, ws) as db:
        if db is None:
            return {}
        rows = db.execute(
            "SELECT id, colophon_key, status, remote_status, scope_json FROM work_items"
        ).fetchall()
        history = db.execute(
            "SELECT work_id, kind, meta_json, created_at, id FROM work_events"
            " WHERE kind IN ('start', 'submit', 'applied') ORDER BY id"
        ).fetchall()
    items: dict[str, _Item] = {}
    for wid, key, status, ticket, raw in rows:
        items[wid] = item = _Item(key or wid, _CLOSED.get(status, "open"), ticket)
        try:
            item.pins = {
                name: next((one["commit"] for one in sources if one["commit"]), "")
                for name, sources in work_scope.decode(raw).items()
            }
        except HarnessError:
            unread.append(f"where the work of {item.name} lies")
    for wid, kind, raw, at, entry in history:
        if item := items.get(wid):
            try:
                item.read(kind, raw, (at, entry))
            except ValueError, TypeError:
                unread.append(f"{_KINDS[kind]} of {item.name} from {_when(at)}")
                item.apart |= item.pins.keys()
    return items


class _Range(NamedTuple):
    """What somebody asks about. A single commit has no lower end."""

    word: str
    low: str
    high: str


def _asked(repo: Path, words: Sequence[str]) -> list[_Range]:
    """The words that name something in this checkout, in one question."""
    cut = [word.rpartition("..") for word in words]
    # As for Git, an end that is left out is what is checked out.
    ends = [
        end
        for low, dots, high in cut
        for end in ((low or "HEAD", high or "HEAD") if dots else (high, high))
    ]
    names = "".join(f"{end}^{{commit}}\n" for end in ends)
    how = ("cat-file", "--batch-check=%(objecttype) %(objectname)")
    said = os.fsdecode(parity.read(repo, *how, data=os.fsencode(names))).split("\n")
    # Of a name that it does not know, or that can be several, Git says something else.
    ids = [
        one[7:] if one[:7] == "commit " and OID.fullmatch(one[7:]) else ""
        for one in said
    ]
    return [
        _Range(word, ids[2 * n] if cut[n][1] else "", ids[2 * n + 1])
        for n, word in enumerate(words)
        if all(ids[2 * n : 2 * n + 2])
    ]


def _shown(repo: Path, commits: Sequence[str], made: Collection[str]) -> dict[str, Row]:
    """What Git itself says of these commits and of those that its logs name, in one question for all of them."""
    if not commits:
        # Without a commit Git would answer for the one that is checked out.
        return {}
    # A log can name a commit that Git no longer has.
    how = ("log", "--no-walk=unsorted", "--ignore-missing", "--no-show-signature")
    form = "--format=%H%x00%h%x00%at%x00%an%x00%s"
    data = lines([*commits, *made])
    raw = parity.read(repo, *how, form, "--stdin", data=data).decode(errors="replace")
    found: dict[str, Row] = {}
    for row in raw.split("\n")[:-1]:
        commit, short, at, author, subject = row.split("\0", 4)
        found[commit] = {
            **{"commit": commit, "short": short, "at": int(at)},
            **{"author": author, "subject": subject},
        }
    return found


def _history(repo: Path, tips: Sequence[str]) -> dict[str, list[str]]:
    """The parents of each commit that these have. A commit comes before its parents.

    That is all of the history. When Git leaves some of it out, as for `low..high`, it goes by
    the dates of the commits, and after one clock that was behind it names wrong ones.
    """
    how = ("rev-list", "--topo-order", "--parents", "--stdin")
    rows = parity.read(repo, *how, data=lines(tips)).decode("ascii").splitlines()
    return {commit: parents for commit, *parents in map(str.split, rows)}


class _Git:
    """Which branches, and which commits that somebody names, have a commit in their history.

    That is one bit for each of them. So commits with the same bits are alike in all that is
    said here, and whatever is asked about them is asked with their bits.
    """

    def __init__(self, repo: Path, setting: str, others: Collection[str]) -> None:
        self.repo = repo
        refs, upstreams = parity.ref_inventory(repo)
        self.branches = {
            ref: tip
            for ref, tip in refs.items()
            if ref.startswith((_HEADS, parity.REMOTE))
        }
        self.root = parity.worktrees(repo)[0].get("branch", "")
        self.line = parity.resolve_line(refs, upstreams, self.root, setting)[0] or ""
        tips = own_changes.here(repo, {*self.branches.values(), *others})
        self.bit = {tip: 1 << n for n, tip in enumerate(tips)}
        self.parents = _history(repo, tips)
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


def _made(git: _Git, unread: list[str]) -> dict[str, str]:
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
            unread.append(f"Git's log of {git.name(ref)!r} in {git.repo.name}")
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
    given: Mapping[str, Sequence[tuple[When | None, str]]]
    began: Mapping[str, Sequence[str]]

    def tips(self) -> set[str]:
        found = {commit for some in self.given.values() for _, commit in some}
        found |= {c for _, x in self.landed for c in (x.commit, x.source_oid, x.onto)}
        return found.union(*self.began.values()) - {""}

    def said(self, git: _Git, bits: int) -> list[Row]:
        """What it says of a commit with these bits: the oldest first, and last what has no time."""
        found = list[tuple[When | None, Row]]()
        for when, one in self.landed:
            has = git.holds(one.commit, bits) or git.holds(one.source_oid, bits)
            # What was there before it, no landing has brought.
            if has and not git.holds(one.onto, bits):
                item, there = self.items.get(one.work_id), one.commit in git.bit
                row = {"kind": "landing", "item": item.name if item else one.work_id}
                row |= {"branch": one.branch, "commit": one.commit, "there": there}
                row |= {"source": one.source_oid, "onto": one.onto}
                # An older version did not write down where it began, or Git has thrown that away.
                row |= {"maybe_there_before": one.onto not in git.bit}
                row |= {"on": git.on(git.has[one.commit]) if there else []}
                found.append((when, row))
        for wid, given in self.given.items():
            if had := [when for when, commit in given if git.holds(commit, bits)]:
                item, (last, now) = self.items[wid], given[-1]
                row = {"kind": "hand-in", "item": item.name, "state": item.state}
                row |= {"ticket": item.ticket}
                heads = self.began[wid]
                begun = any(git.holds(head, bits) for head in heads)
                if not begun and not (heads and git.bit.keys() >= {*heads}):
                    # An older version did not write them down, or Git has thrown one away.
                    begun = None
                # Handed in again since, and without it. Of a commit that Git has thrown away
                # nobody can say what it had.
                since = last[0] if last and now and not git.holds(now, bits) else None
                gone, unknown = (since, None) if now in git.bit else (None, since)
                row |= {"there_at_its_start": begun}
                row |= {"gone_since": gone, "unknown_since": unknown}
                found.append((had[0], row))
        found.sort(key=lambda one: (one[0] is None, one[0] or (0, 0)))
        return [{"at": when[0] if when else None, **row} for when, row in found]


def _blocks(
    git: _Git, store: _Store, asked: Sequence[_Range], unread: list[str]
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
    made, alike = _made(git, unread), defaultdict[tuple[str, ...], set[str]](set)
    shown = _shown(git.repo, commits, made)
    looks = {
        commit: (one["author"], str(one["at"]), one["subject"])
        for commit, one in shown.items()
    }
    for commit in made.keys() & looks.keys():
        alike[looks[commit]].add(made[commit])
    blocks: dict[tuple[int, str, tuple[str, ...]], list[str]] = defaultdict(list)
    for commit in commits:
        where = made.get(commit, "")
        others = alike.get(looks[commit], set[str]()) - {where}
        blocks[git.has[commit], where, tuple(sorted(others))].append(commit)
    return {
        "empty": [one.word for one in ranges if git.holds(one.low, git.has[one.high])],
        "blocks": [
            {
                "commits": [shown[commit] for commit in some],
                "made_on": where,
                "alike_made_on": [*others],
                "on": git.on(bits),
                "said": store.said(git, bits),
            }
            for (bits, where, others), some in blocks.items()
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
        for commit, when in item.landed.get(name, {}).items()
        if often[wid, commit] == 1
    }
    return _Store(
        items,
        [(times.get((one.work_id, one.commit)), one) for one in landed],
        {wid: given for wid, one in items.items() if (given := one.hand_ins(name))},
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
    unread, shut = list[str](), list[str]()
    items, history = dict[str, _Item](), dict[str, landings.Records]()
    try:
        items = _items(config, root, unread)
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
                unread.append(f"a landing in {name}")
            if cut := parity.history_cut(repo):
                unread.append(f"the older history of {name} (a shallow clone)")
            store = _store(name, items, landings.settled(repo, records).landed[::-1])
            ends = {end for one in asked for end in (one.low, one.high) if end}
            setting = parity.line_override(policy, repo.name)
            git = _Git(repo, setting, ends | store.tips())
            unread += [
                f"the commit of {git.name(ref)!r} in {name}"
                for ref, tip in git.branches.items()
                if tip not in git.bit
            ]
            # Of a line that was never fetched nobody can say what is not on it.
            line = "" if cut or git.line not in git.branches else git.name(git.line)
            blocks = _blocks(git, store, asked, unread)
            found.append({"repo": name, "line": line, **blocks})
        except (HarnessError, OSError, ValueError) as exc:
            # It can be the one that has them.
            known |= {*words}
            why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            shut.append(f"{name} ({why}): {parity.unreadable(repo)}")
    return {
        **{"repos": found, "asks": asks, "unread": unread, "shut": shut},
        "unknown": [word for word in words if word not in known],
    }


def _when(at: int) -> str:
    then = time.localtime(at)
    this_year = then.tm_year == time.localtime().tm_year
    return time.strftime("%d %b %H:%M" if this_year else "%d %b %Y", then)


def _plain(text: str) -> str:
    """A name or a title for a terminal. Somebody else wrote it."""
    return "".join(letter if letter.isprintable() else "?" for letter in text)


def _sentence(one: Row, line: str, asks: str, several: bool) -> str:
    """One fact of the store in words."""
    who = one["item"] + (", which asks" if one["item"] == asks != "" else "")
    it, they, were, do = (
        ("them", "They", "were", "do") if several else ("it", "It", "was", "does")
    )
    if one["kind"] == "landing":
        of = f" of {one['branch']!r}" if one["branch"] else ""
        of += f" for {who}" if who else ""
        if one["source"] != one["commit"]:
            of += f", made from {one['source'][:7]}"
        # The first is the published line, or else the root.
        there = f"On {one['on'][0]!r}" if one["on"] else "On no branch any more"
        if one["on"] and line and line != one["on"][0]:
            there += f", not on {line!r}"
        if not one["there"]:
            there = "Git doesn't have this commit any more"
        if one["maybe_there_before"]:
            there += f". {they} can have been there before"
        return f"Landing {one['commit'][:7]}{of}. {there}."
    said = f"{who}{',' * (who != one['item'])} handed {it} in, {one['state']}"
    said += f", ticket last seen as {one['ticket']!r}." if one["ticket"] else "."
    if one["there_at_its_start"]:
        said += f" {they} {were} already there when {one['item']} started."
    elif one["there_at_its_start"] is None:
        said += (
            f" Nobody knows if {they.lower()} {were} there when {one['item']} started."
        )
    if one["gone_since"] is not None:
        since = _when(one["gone_since"])
        said += f" Its hand-in of {since} {do} not have {it} any more."
    if one["unknown_since"] is not None:
        since = _when(one["unknown_since"])
        said += f" Git doesn't have the commit of its hand-in of {since} any more."
    return said


def _after(one: Row) -> bool:
    """Whether it is about an item that was started on top of the commit."""
    return one["kind"] == "hand-in" and one["there_at_its_start"] is True


def _others(block: Row, asks: str) -> list[Row]:
    """What the store says of anybody but the item that asks."""
    return [one for one in block["said"] if not asks or one["item"] != asks]


def _block(block: Row, line: str, asks: str, whole: bool) -> list[str]:
    some, made, on = block["commits"], block["made_on"], block["on"]
    it = "them" if len(some) > 1 else "it"
    out = [
        f"{one['short']}  {_when(one['at'])}  {_plain(one['author'])}  {_plain(one['subject'])}"
        for one in some[:_COMMITS]
    ]
    if more := some[_COMMITS:]:
        out.append(f"and {len(more)} more, up to {more[-1]['short']}")
    where = f"On {named(on)}." if on else "On no branch here."
    alike = block["alike_made_on"]
    if not {*alike} <= {*on}:
        has = "Each has" if len(some) > 1 else "It has"
        where = (
            f"{has} the author, time and title of one made on {named(alike)}. {where}"
        )
    if made:
        lost = "" if made in on else f", which does not have {it}"
        where = f"Made on {made!r}{lost}. {where}"
    out.append(f"    {where}")
    said, over = block["said"], max(0, len(block["said"]) - _FACTS)
    # On an unpublished root every later item has what is below. Those go first, the newest of
    # them before the others.
    last = sorted(range(len(said)), key=lambda n: (not _after(said[n]), -n))[:over]
    for n, one in enumerate(said):
        if n not in last:
            when = "time not stored" if one["at"] is None else _when(one["at"])
            out.append(f"    {when:<15}  {_sentence(one, line, asks, len(some) > 1)}")
    if over:
        out.append(f"    and {over} more from the store. `--json` has them all.")
    if whole and not _others(block, asks):
        other = " other" if block["said"] else ""
        out.append(
            f"    No{other} item handed {it} in and no{other} landing brought {it}, as far as this machine knows."
        )
    return out


def lines_of(found: Row) -> list[str]:
    """The list for whoever reads it in a terminal. What it leaves out, it counts."""
    out, left = list[str](), [0, 0]
    # Only then does a line that is missing say that there is nobody.
    whole = not found["shut"] and not found["unread"]
    for repo in found["repos"]:
        if len(found["repos"]) > 1:
            out.append(f"{repo['repo']}:")
        asks = found["asks"]
        said = [one for one in repo["blocks"] if _others(one, asks)]
        rest = [one for one in repo["blocks"] if not _others(one, asks)]
        for block in (*said[:_BLOCKS], *rest[:_SILENT]):
            out += _block(block, repo["line"], asks, whole)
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
            f"Can't be read, so something can be missing above: {few(found['unread'])}."
        )
    out += found["shut"]
    if found["unknown"]:
        names = named(found["unknown"])
        out.append(
            f"Git knows no commit {names} here, or more than one that begins so."
        )
    return out
