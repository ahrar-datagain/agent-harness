import os
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from harness_core import (
    damaged_names,
    neighbours,
    own_changes,
    parity,
    radar,
    receipts,
    screen,
    shared,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, lines

type Row = dict[str, Any]
_HEADS: Final = "refs/heads/"
_COMMITS: Final = 5
BLOCKS: Final = 20
_LOCAL_BLOCKS: Final = 5


class _Range(NamedTuple):
    """What somebody asks about. A single commit has no lower end."""

    word: str
    low: str
    high: str


def commits_of(
    repo: Path, names: Sequence[str], warned: list[str] | None = None
) -> list[str]:
    """The commit that each of these names in this checkout, in one question. For a tag it is the one behind it.

    `warned` gets what Git says of a name that it cannot read. Of a name that it doesn't know, or that can be several, Git says
    something else, and then it is empty here."""
    asked = "".join(f"{name}^{{commit}}\n" for name in names)
    how = ("cat-file", "--batch-check=%(objecttype) %(objectname)")
    raw = parity.read(repo, *how, data=os.fsencode(asked), warned=warned)
    said = os.fsdecode(raw).split("\n")
    return [
        one[7:] if one[:7] == "commit " and OID.fullmatch(one[7:]) else ""
        for one in said[: len(names)]
    ]


def _asked(repo: Path, words: Sequence[str], warned: list[str]) -> list[_Range]:
    """The words that name something in this checkout, in one question. As for Git, an end that is left out is what is checked
    out."""
    cut = [word.rpartition("..") for word in words]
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
    """What Git itself says of these commits, in one question for all of them. Without a commit Git would answer for the one
    that is checked out."""
    if not commits:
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
        """People decide by this list. So it also looks for what Git leaves out without a word. A folder whose own HEAD is
        damaged stands on nothing that anybody can read. In `order` the published line and the root are first, then the branch
        that went on the least."""
        self.repo, self.cut, self.meant = repo, parity.history_cut(repo), meant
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
        self.broken |= damaged_names.headless(self.folders)
        tips = own_changes.here(repo, {*self.branches.values(), *others})
        self.bit = {tip: 1 << n for n, tip in enumerate(tips)}
        self.parents, _ = parity.history(repo, tips)
        self.has = dict(self.bit)
        for commit, parents in self.parents.items():
            for parent in parents:
                self.has[parent] = self.has.get(parent, 0) | self.has[commit]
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
    Git goes on past a commit that is gone, and stops at one that is damaged. Of several names the best one counts, and among
    equal ones the first on the way down.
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
        below = [*filter(None, behind), "?"]
    names = dict[str, tuple[int, str]]()
    for (kind, name, _), commit in zip(rows, behind, strict=True):
        names.setdefault(commit, (kind, name))
    found = dict[str, tuple[int, int, str]]()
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

    A rebase or a pick makes a commit of its own, however much it looks like another one.
    The log of a branch that Git can't read is still there. A copied branch takes the log along, and what that says so far was
    made on the other one.
    """
    made: dict[str, str] = {}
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
                here.clear()
            elif parity.makes(why):
                here.add(commit)
        for commit in here:
            made.setdefault(commit, git.name(ref))
    return made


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


def _blocks(git: _Git, asked: Sequence[_Range], unread: dict[str, None]) -> Row:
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
            }
            for (bits, where, name), some in blocks.items()
        ],
    }


def _unanswered(name: str, repo: Path, exc: Exception) -> str:
    why = exc.code if isinstance(exc, HarnessError) else type(exc).__name__
    return f"{name} ({why}): {parity.unreadable(repo)}"


def listing(
    ws: Path,
    words: Sequence[str],
    only: Mapping[str, Collection[str]] | None = None,
) -> Row:
    words = [
        one
        for word in words
        for one in [one for one in word.splitlines() if one.strip()] or [word]
    ]
    root = radar.canonical_workspace(ws)
    repos = {receipts.canonical_repo_key(r, root): r for r in parity.members(root)}
    repos = {n: repo for n, repo in repos.items() if only is None or n in only}
    typed = {receipts.canonical_repo_key(r, ws): r for r in parity.members(ws)}
    unread, shut = dict[str, None](), list[str]()
    policy = parity.policy(root)
    found, known = list[Row](), set[str]()
    for name, repo in repos.items():
        meant = None if only is None else only[name]
        try:
            warned = list[str]()
            asked = _asked(typed.get(name, repo), words, warned)
            broken = damaged_names.ways(repo, warned, ())
            broken.pop(damaged_names.REST, None)
            unread |= _left_out(repo, broken, meant)
            if not asked:
                continue
            known |= {one.word for one in asked}
            ends = {end for one in asked for end in (one.low, one.high) if end}
            setting = parity.line_override(policy, repo.name)
            git = _Git(repo, setting, ends, meant)
            if git.cut:
                unread[f"the older history of {name} (a shallow clone)"] = None
            unread |= _left_out(repo, git.broken, meant)
            unread |= {
                f"the commit of {git.name(ref)!r} in {name}": None
                for ref, tip in git.branches.items()
                if tip not in git.bit
            }
            found.append({"repo": name, **_blocks(git, asked, unread)})
        except (HarnessError, OSError, ValueError) as exc:
            known |= {*words}
            shut.append(_unanswered(name, repo, exc))
    unknown = [word for word in words if word not in known]
    for name, repo in repos.items() if unknown else ():
        broken = dict[str, parity.Way]()
        try:
            parity.ref_inventory(repo, broken=broken, decides=True)
        except HarnessError as exc:
            shut.append(_unanswered(name, repo, exc))
        unread |= _left_out(repo, broken, None if only is None else only[name])
    return {
        "repos": found,
        "unread": [*unread],
        "shut": shut,
        "unknown": unknown,
    }


def _name(ref: str) -> str:
    """The name of a branch or a folder, as it is. Somebody else has chosen it."""
    said = screen.name(ref)
    return said if said == screen.HIDDEN else f"'{said}'"


def _named(names: Sequence[str]) -> str:
    return screen.few([_name(one) for one in names])


def clock(at: int) -> str:
    then = time.localtime(at)
    this_year = then.tm_year == time.localtime().tm_year
    return time.strftime("%d %b %H:%M" if this_year else "%d %b %Y", then)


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


def block_lines(block: Row, *, alone: bool, more_below: bool = False) -> list[str]:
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
    told = block.get("sent") and shared.named(name)
    where += [f"Git has {it} under {_name(name)}."] * bool(name and not told)
    if where:
        out.append(f"    {' '.join(where)}")
    sent = block.get("sent", ())
    out += [f"    {_sent(one)}" for one in sent]
    if more := block.get("more_sent"):
        out.append(f"    And {more} more names there that have it.")
    if not sent and not more_below:
        where = "the branches and " if on else "that name and " if name else ""
        more = ", and run this on the other machines" if alone else ""
        out.append(
            f"    This list knows no more of {it}. Look at {where}the author{more}."
        )
    return out


def lines_of(found: Row) -> list[str]:
    """The list for whoever reads it in a terminal. What it leaves out, it counts. If the shared place was asked too, it has the
    commits of all machines, and nobody is sent to the others."""
    out, left = list[str](), 0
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
        for block in repo["blocks"][:_LOCAL_BLOCKS]:
            below = told.issuperset(one["commit"] for one in block["commits"])
            out += block_lines(block, alone=alone, more_below=below)
        if repo["empty"]:
            out.append(f"There is no commit in {_named(repo['empty'])}.")
        left += sum(len(one["commits"]) for one in repo["blocks"][_LOCAL_BLOCKS:])
    if left:
        out.append(f"Commits left out here: {left}. `--json` has them all.")
    if found["unread"]:
        out.append(
            f"Nobody can look into this, so something can be missing above: {screen.few(found['unread'])}."
        )
    out += found["shut"]
    if found["unknown"]:
        names = _named(found["unknown"])
        out.append(
            f"Git knows no commit {names} here, or more than one that begins so."
        )
    return out
