"""Who has a commit: what Git and the store say of it, and no word on whose it is.

Each version that concluded that sent somebody to the wrong place on an ordinary day. So a
line here is one fact that is written down somewhere: on which branch Git's log says that a
commit was made, on which it lies, which item handed it in, and which landing took it. Those
with a time come in that order. Whoever reads them judges.

What is not known is said as well: a landing whose time nobody stored, a commit that Git no
longer has, an entry that cannot be read. An empty list never stands for "nobody".

The number of commands and of reads does not depend on how many commits are asked about.
"""

import json
import os
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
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
    state: str
    ticket: str
    # What was checked out when it was started first, by repository. None before its start.
    began: Mapping[str, Sequence[str]] | None = None
    # Each hand-in with its commit in each repository. None where nobody can read it.
    given: list[tuple[When, Mapping[str, str] | None]] = field(
        default_factory=list[tuple[When, Mapping[str, str] | None]]
    )
    # The commits that were landed for it.
    landed: dict[str, When] = field(default_factory=dict[str, When])
    # The commits on record, by repository. The last hand-in or a landing wrote them.
    pins: Mapping[str, Sequence[str]] = field(default_factory=dict[str, Sequence[str]])

    def read(self, kind: str, raw: str, when: When) -> None:
        """Take in one entry of its history. Raises where nobody can read that."""
        if kind == "start":
            if self.began is not None:
                # Opened again it begins with its own commits.
                return
            self.began = {}
        elif kind == "submit":
            self.given.append((when, None))
        entry = _table(json.loads(raw or "{}"))
        if kind == "submit":
            trees = _ids(entry.get("trees", {}))
            # An older version wrote down the tree alone.
            commits = _ids(entry.get("commits", dict.fromkeys(trees, "")))
            self.given[-1] = when, commits if "trees" in entry else None
        elif kind == "applied":
            self.landed.setdefault(str(entry.get("landed_sha", "")), when)
        else:
            self.began = {
                name: [_id(one) for one in some]
                for name, some in _table(entry.get("heads", {})).items()
            }

    def hand_ins(self, repo: str, brought: Collection[str]) -> list[tuple[When, str]]:
        """When it handed something in there, and which commit. Of an older hand-in only the last is known."""
        found = [
            (when, said[repo] if said else "")
            for when, said in self.given
            if said is None or repo in said
        ]
        pins = [pin for pin in self.pins.get(repo, ()) if pin not in brought]
        if found and pins and not found[-1][1]:
            # An item can have one of each folder that it handed in from.
            last, _ = found.pop()
            found += [(last, pin) for pin in pins]
        return found


def _table(said: object) -> Row:
    if not isinstance(said, dict):
        raise ValueError
    return cast(Row, said)


def _id(said: object) -> str:
    """A commit or a tree, or nothing. Raises where an entry holds anything else."""
    if not isinstance(said, str) or (said and not OID.fullmatch(said)):
        raise ValueError
    return said


def _ids(said: object) -> dict[str, str]:
    return {name: _id(one) for name, one in _table(said).items()}


def _items(config: paths.HarnessPaths, ws: Path, unread: list[str]) -> dict[str, _Item]:
    """All items of this workspace with what they handed in, in two reads for any number."""
    with work.open_db(config, ws) as db:
        if db is None:
            return {}
        rows = db.execute(
            "SELECT id, status, remote_status, scope_json FROM work_items"
        ).fetchall()
        history = db.execute(
            "SELECT work_id, kind, meta_json, created_at, id FROM work_events"
            " WHERE kind IN ('start', 'submit', 'applied') ORDER BY id"
        ).fetchall()
    items: dict[str, _Item] = {}
    for wid, status, ticket, raw in rows:
        items[wid] = _Item(_CLOSED.get(status, "open"), ticket)
        try:
            items[wid].pins = {
                name: [one["commit"] for one in sources if one["commit"]]
                for name, sources in work_scope.decode(raw).items()
            }
        except HarnessError:
            unread.append(f"where the work of {wid} lies")
    for wid, kind, raw, at, entry in history:
        if wid in items:
            try:
                items[wid].read(kind, raw, (at, entry))
            except ValueError, TypeError:
                unread.append(f"{_KINDS[kind]} of {wid} from {_when(at)}")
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


def _shown(repo: Path, commits: Sequence[str]) -> dict[str, Row]:
    """What Git itself says of each commit, in one question for all of them."""
    if not commits:
        # Without a commit Git would answer for the one that is checked out.
        return {}
    how = ("log", "--no-walk=unsorted", "--no-show-signature", "--stdin")
    form = "--format=%H%x00%h%x00%at%x00%ct%x00%an%x00%s"
    raw = parity.read(repo, *how, form, data=lines(commits)).decode(errors="replace")
    found: dict[str, Row] = {}
    for row in raw.split("\n")[:-1]:
        commit, short, at, committed, author, subject = row.split("\0", 5)
        found[commit] = {
            **{"commit": commit, "short": short, "at": int(at)},
            **{"committed": int(committed), "author": author, "subject": subject},
        }
    return found


def _made(
    repo: Path,
    branches: Sequence[str],
    found: Mapping[str, own_changes.Commit],
    shown: Mapping[str, Row],
    unread: list[str],
) -> dict[str, str]:
    """On which branch each of the shown commits was made first by Git's logs.

    A copy that a rebase or a landing made of a commit was made where that one was. What
    was made later than the commit is a copy itself, and says nothing of where it comes from.
    """
    logs: dict[str, own_changes.Log] = {}
    for branch in branches:
        try:
            moves = parity.ref_moves(repo, _HEADS + branch)
        except OSError, ValueError:
            unread.append(f"Git's log of {branch!r} in {repo.name}")
        else:
            logs[branch] = own_changes.read_log(moves)
    gone = {commit for log in logs.values() for commit in log.made} - found.keys()
    first = own_changes.made_first({**own_changes.left(repo, gone), **found}, logs)
    # Two can make one each with the same words in the same second.
    itself = {
        (commit, when): branch
        for branch, log in reversed(logs.items())
        for commit, when in log.made.items()
    }
    made = dict[str, str]()
    for commit, one in shown.items():
        when, where = first.get(found[commit].key, (0, ""))
        if when <= one["committed"]:
            made[commit] = itself.get((commit, when), where)
    return made


@dataclass
class _Store:
    """What the store says of one repository."""

    items: Mapping[str, _Item]
    landed: Sequence[landings.Landing]
    given: Mapping[str, Sequence[tuple[When, str]]]
    began: Mapping[str, Sequence[str]]

    def tips(self) -> set[str]:
        found = {commit for some in self.given.values() for _, commit in some}
        found |= {c for x in self.landed for c in (x.commit, x.source_oid, x.onto)}
        return found.union(*self.began.values()) - {""}

    def near(self, found: Collection[str]) -> _Store:
        """Only what can have one of these commits. Nothing else is asked again for each block."""
        given = {
            wid: some
            for wid, some in self.given.items()
            if any(commit in found for _, commit in some)
        }
        landed = [x for x in self.landed if x.commit in found or x.source_oid in found]
        return _Store(self.items, landed, given, self.began)

    def said(self, holds: Callable[[str], bool]) -> list[Row]:
        """What it says of a commit: the oldest first, and last what has no time.

        `holds` tells whether another commit has that one in its history.
        """
        found = list[tuple[When | None, Row]]()
        for one in self.landed:
            # What was there before it, no landing has brought.
            if (holds(one.commit) or holds(one.source_oid)) and not holds(one.onto):
                item = self.items.get(one.work_id)
                row = {"kind": "landing", "item": one.work_id, "branch": one.branch}
                row |= {"commit": one.commit, "source": one.source_oid}
                row |= {"onto": one.onto}
                found.append((item.landed.get(one.commit) if item else None, row))
        for wid, given in self.given.items():
            if had := [when for when, commit in given if holds(commit)]:
                item, (last, commit) = self.items[wid], given[-1]
                row = {"kind": "hand-in", "item": wid, "state": item.state}
                row |= {"ticket": item.ticket}
                row |= {"there_at_its_start": any(map(holds, self.began[wid]))}
                # Handed in again since, and that does not have it.
                row |= {"gone_since": last[0] if commit and had[-1] != last else None}
                found.append((had[0], row))
        found.sort(key=lambda one: (one[0] is None, one[0] or (0, 0)))
        return [{"at": when[0] if when else None, **row} for when, row in found]


def _blocks(
    repo: Path,
    store: _Store,
    asked: Sequence[_Range],
    setting: str,
    unread: list[str],
) -> Row:
    """What is known of these commits. Those of which the same is known are one block."""
    refs, upstreams = parity.ref_inventory(repo)
    root = parity.worktrees(repo)[0].get("branch", "")
    line = parity.resolve_line(refs, upstreams, root, setting)[0] or ""
    branches = {
        ref.removeprefix(_HEADS).removeprefix(parity.REMOTE): tip
        for ref, tip in refs.items()
        if ref.startswith((_HEADS, parity.REMOTE))
    }
    ranges = [one for one in asked if one.low]
    single = {one.high for one in asked if not one.low}
    ends = single.union(*((one.low, one.high) for one in ranges))
    tips = own_changes.here(repo, {*ends, *branches.values(), *store.tips()})
    bit = {tip: n for n, tip in enumerate(tips)}
    # What lies below everything that is asked about says nothing of it.
    common = ("merge-base", "--octopus", *sorted(ends))
    floor = parity.read(repo, *common, missing=True).decode("ascii").strip()
    found = own_changes.commits(repo, tips, [floor + "^@"] if floor else [])
    has = own_changes.holders(found, tips)

    def held(commit: str) -> Callable[[str], bool]:
        mask = has.get(commit, 0)
        return lambda tip: tip in bit and bool(mask >> bit[tip] & 1)

    def on(commit: str) -> list[str]:
        holds = held(commit)
        return [name for name in order if holds(branches[name])]

    # First the published line and the root, then the branch that went on the least.
    first = line.removeprefix(parity.REMOTE), root.removeprefix(_HEADS)
    depth = {commit: n for n, commit in enumerate(reversed(found))}
    order = sorted(
        (name for name, tip in branches.items() if tip in depth),
        key=lambda one: (one != first[0], one != first[1], depth[branches[one]]),
    )

    def wanted(commit: str) -> bool:
        holds = held(commit)
        between = any(holds(one.high) and not holds(one.low) for one in ranges)
        return between or commit in single

    shown = _shown(repo, [commit for commit in reversed(found) if wanted(commit)])
    local = [name for name in branches if _HEADS + name in refs]
    made = _made(repo, local, found, shown, unread)
    alike: dict[tuple[int, str], list[str]] = defaultdict(list)
    for commit in shown:
        alike[has.get(commit, 0), made.get(commit, "")].append(commit)
    store, blocks = store.near(found), list[Row]()
    for (_, where), some in alike.items():
        said = store.said(held(some[0]))
        for one in said:
            if one["kind"] == "landing":
                one |= {"there": one["commit"] in bit, "on": on(one["commit"])}
        commits = [shown[commit] for commit in some]
        blocks.append(
            {"commits": commits, "made_on": where, "on": on(some[0]), "said": said}
        )
    empty = [one.word for one in ranges if held(one.high)(one.low)]
    return {"line": first[0], "empty": empty, "blocks": blocks}


def _shut(what: str, at: Path, error: Exception) -> str:
    why = getattr(error, "sqlite_errorname", "") or type(error).__name__
    return (
        f"The {what} of this workspace can't be read ({why}), so what they say is missing"
        f" here. Run the command again. If it says the same, look at {at}."
    )


def listing(
    config: paths.HarnessPaths, ws: Path, words: Sequence[str], asks: str = ""
) -> Row:
    """What Git and the store say of these commits, by repository.

    A word is a commit, or a range as `git log` takes it. `asks` is the item for which
    somebody wants to know. Its own lines are marked, so nobody is sent back to it.
    """
    # A quoted list of commits is one word with a line for each.
    words = [one for word in words for one in word.split("\n")]
    root = radar.canonical_workspace(ws)
    repos = {receipts.canonical_repo_key(r, root): r for r in parity.members(root)}
    # In a worktree HEAD is what is checked out there.
    typed = {receipts.canonical_repo_key(r, ws): r for r in parity.members(ws)}
    unread, shut = list[str](), list[str]()
    items, history = dict[str, _Item](), dict[str, landings.Records]()
    try:
        items = _items(config, root, unread)
        if asks and asks not in items:
            raise HarnessError("work_item_not_found")
    except (sqlite3.Error, OSError) as exc:
        shut.append(_shut("work items", work.db_path(config, root), exc))
    try:
        with radar.open_db(config, root) as db:
            history = landings.read(db, [*repos]) if db is not None else history
    except (sqlite3.Error, OSError) as exc:
        shut.append(_shut("landings", config.state / "radar", exc))
    policy = parity.policy(root)
    rows, known = list[Row](), set[str]()
    for name, repo in repos.items():
        try:
            if not (asked := _asked(typed.get(name, repo), words)):
                continue
            known |= {one.word for one in asked}
            records = history.get(name, landings.Records())
            if records.damaged:
                unread.append(f"a landing in {name}")
            landed = landings.settled(repo, records).landed[::-1]
            brought = {one.commit for one in landed}
            given = {wid: one.hand_ins(name, brought) for wid, one in items.items()}
            began = {wid: (one.began or {}).get(name, ()) for wid, one in items.items()}
            store = _Store(items, landed, given, began)
            setting = parity.line_override(policy, repo.name)
            rows.append({"repo": name, **_blocks(repo, store, asked, setting, unread)})
        except (HarnessError, OSError, ValueError) as exc:
            # It can be the one that has them.
            known |= {*words}
            why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
            shut.append(f"{name} ({why}): {parity.unreadable(repo)}")
    return {
        **{"repos": rows, "asks": asks, "unread": unread, "shut": shut},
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
        if not one["onto"]:
            # An older version did not write down where it began.
            there += f". {they} can have been there before"
        return f"Landing {one['commit'][:7]}{of}. {there}."
    said = f"{who}{',' * (who != one['item'])} handed {it} in, {one['state']}"
    said += f", ticket last seen as {one['ticket']!r}." if one["ticket"] else "."
    if one["there_at_its_start"]:
        said += f" {they} {were} already there when {one['item']} started."
    if one["gone_since"] is not None:
        since = _when(one["gone_since"])
        said += f" Its hand-in of {since} {do} not have {it} any more."
    return said


def _after(one: Row) -> bool:
    """Whether it is about an item that was started on top of the commit."""
    return one["kind"] == "hand-in" and one["there_at_its_start"]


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
            f"    No{other} item handed {it} in and no{other} landing has {it}, as far as this machine knows."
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
