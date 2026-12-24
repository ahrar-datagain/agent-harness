"""Bind work to its actual source checkouts and project shared readiness facts at close."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NamedTuple, cast

from harness_core import (
    landed_sources,
    landings,
    merge_preview,
    parity,
    paths,
    radar,
    receipts,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines

type Row = dict[str, Any]
type Scope = dict[str, list[dict[str, str]]]


type Doubt = Literal[
    "published",
    "newer",
    "gone",
    "unpublished",
    "local",
    "handed in",
    "not named",
    "not pushed",
    "unknown",
]


class WorkElsewhere(NamedTuple):
    """Work of the item that the judged commit is not shown to have.

    The close goes through and certifies nothing: the work is published, or the item was
    opened again and the line has newer changes of its files, or nobody can say any more
    what it was, or something is not published and can be the item's (local where there is
    no remote to publish it to), or nothing shows that the last hand-in was the same. Or
    it is a submodule's own commit that nobody else gets: the line of the repository above
    does not name it, or no remote branch has it, or nobody here can tell (unknown).
    `repo` is the repository's key. `commit` and `branch` are empty where nobody knows
    them, and `commit` where the work is in none. A folder and the files are not named,
    because this is stored.
    """

    repo: str
    why: Doubt
    commit: str
    branch: str


class Others(NamedTuple):
    """What other items have in one repository.

    `handed_in` has the commits that they handed in, and `from_here` those from a folder or a
    branch that this item has too. `open` says from when to when an item with such a place was
    open.
    """

    handed_in: Sequence[str] = ()
    from_here: Sequence[str] = ()
    open: Sequence[tuple[float, float]] = ()


class Said(NamedTuple):
    """What was said of an item's work since the item was started or last opened again.

    `handed_in` has the trees of the last hand-in, also where one of them is in no commit.
    `named` has the commits that a close was given. The next close means them too where it
    is given none, and asks what was asked then.
    `again` says that the item was closed before. So what landed for it can be of that time,
    and so can the commits in its binding where an older version opened it again (`older`):
    that one left them there. `there` has the commits that were checked out when it was
    opened again, by repository. What they have is not the work of this round. `ended` has
    what each close before that judged there. It is empty where an older version closed it.
    `others` is about the other items there, by repository.
    """

    handed_in: Mapping[str, str] = {}
    named: Mapping[str, str] = {}
    again: bool = False
    older: bool = False
    there: Mapping[str, Sequence[str]] = {}
    ended: Mapping[str, Sequence[str]] = {}
    others: Mapping[str, Others] = {}


NOTHING_SAID = Said()


def decode(raw: str) -> Scope:
    """An old row with no column has no saved binding. Corrupt bindings are never empty scope."""
    try:
        data: object = json.loads(raw)
    except ValueError:
        raise HarnessError("parity_scope_unknown") from None
    if not isinstance(data, dict):
        raise HarnessError("parity_scope_unknown")
    for repo, entries in cast(Row, data).items():
        if not repo or not isinstance(entries, list) or not entries:
            raise HarnessError("parity_scope_unknown")
        for entry in cast(list[object], entries):
            if not isinstance(entry, dict):
                raise HarnessError("parity_scope_unknown")
            source = cast(Row, entry)
            if (
                source.keys() != {"checkout", "branch", "commit"}
                or not all(isinstance(value, str) for value in source.values())
                or not Path(source["checkout"]).is_absolute()
                or ".." in Path(source["checkout"]).parts
                or (
                    source["commit"]
                    and not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", source["commit"])
                )
            ):
                raise HarnessError("parity_scope_unknown")
    return cast(Scope, data)


def normalized(workspace: Path, raw_files: Sequence[str]) -> list[str]:
    """The files an item gets for these paths: where each leads, and every link on the way.

    A link is a file of the repository its own name lies in. Without it that repository
    would be missing from the item, and whatever stands against it would go unseen.
    """
    names: set[str] = set()
    for raw in raw_files:
        given = receipts.paths_given(workspace, raw)
        if not given:
            raise HarnessError("parity_scope_unknown")
        names |= given
    return sorted(names)


@dataclass(frozen=True)
class Part:
    """A repository that holds files of an item, and the commit that is named for it.

    The repository that is landed stands at the top. A submodule is a part of the one
    above it. What is named says nothing about what is checked out there.
    """

    # Its folder below the workspace, and for the one that is landed its key.
    key: str
    repo: Path
    # By the commit that is asked about, or by the index. For the one that is landed the
    # commit that was given, or nothing. Empty where nobody can tell.
    commit: str
    # The item's files that lie in this repository itself.
    files: list[str]
    parts: list[Part]

    @property
    def pointers(self) -> dict[str, Part]:
        """The submodules in it by the path under which its tree names their commit."""
        return {
            part.repo.relative_to(self.repo).as_posix(): part for part in self.parts
        }

    @property
    def paths(self) -> list[str]:
        """Every path in the tree of this repository that is the item's.

        The pointer of a submodule is one of them: with it changes what the item is.
        """
        return sorted({*self.files, *self.pointers})

    @property
    def names(self) -> list[str]:
        """Every file of the item below its folder, those in its submodules too."""
        inside = self.pointers.items()
        return self.files + [f"{at}/{name}" for at, p in inside for name in p.names]


def owners(
    ws: Path, files: Sequence[str], commits: Mapping[str, str] | None = None
) -> dict[str, Part]:
    """Where these files are landed: each repository by its key, with the submodules in it.

    A file in a submodule is landed with the repository whose index names the submodule.
    `commits` says by the same keys which commit is asked about. The index answers where
    none is given. A submodule in a submodule is read from the commit that the one above
    names. A file in no repository is under the key "". One Git call for each repository.
    """
    repos = {receipts.canonical_repo_key(repo, ws): repo for repo in parity.members(ws)}
    return {
        key: _held(ws, key, repos[key], (commits or {}).get(key, ""), names)
        if key
        else Part("", ws, "", sorted(names), [])
        for key, names in _grouped(ws, repos, files).items()
    }


def _held(
    ws: Path,
    key: str,
    repo: Path,
    commit: str,
    names: set[str],
    store: Path | None = None,
) -> Part:
    """`store` is another checkout or store of this repository that is asked for it."""
    folders = {str(up) for name in names for up in PurePosixPath(name).parents} - {"."}
    named = parity.submodules(store or repo, folders, commit)
    return _split(ws, key, repo, commit, names, named)


def _split(
    ws: Path, key: str, repo: Path, commit: str, names: set[str], named: dict[str, str]
) -> Part:
    """`named` are the submodules among the folders of these files, with their commits."""
    own: list[str] = []
    inside: dict[str, set[str]] = {}
    for name in sorted(names):
        # From the top: what is below a submodule is a matter of that one.
        ups = map(str, reversed(PurePosixPath(name).parents))
        if (at := next((up for up in ups if up in named), None)) is None:
            own.append(name)
        else:
            rel = PurePosixPath(name).relative_to(at).as_posix()
            inside.setdefault(at, set()).add(rel)
    parts = [_part(ws, repo / at, named[at], held) for at, held in inside.items()]
    return Part(key, repo, commit, own, parts)


def _part(ws: Path, repo: Path, commit: str, names: set[str]) -> Part:
    key = repo.relative_to(ws).as_posix()
    if not os.path.lexists(repo / ".git"):
        # Git would answer for the repository above.
        return Part(key, repo, commit, sorted(names), [])
    try:
        if commit:
            return _held(ws, key, repo, commit, names)
    except HarnessError:
        pass
    # The commit is not here. What is checked out shows where submodules are, and not
    # which commit is named for them.
    ups = {str(up) for name in names for up in PurePosixPath(name).parents} - {"."}
    seen = {up: "" for up in ups if os.path.lexists(repo / up / ".git")}
    return _split(ws, key, repo, commit, names, seen)


def _grouped(
    ws: Path, repos: Mapping[str, Path], files: Sequence[str]
) -> dict[str, set[str]]:
    """The files by the repository of `repos` that is nearest above them, or by "".

    Whole folder names are compared: a claim for 'api' never includes 'api-old'.
    """
    by_path = {path: name for name, path in repos.items()}
    grouped: dict[str, set[str]] = {}
    for raw in files:
        rel = Path(raw)
        if rel.is_absolute() or ".." in rel.parts or not raw or "\x00" in raw:
            raise HarnessError("parity_scope_unknown")
        full = ws / rel
        owner = next((p for p in (full, *full.parents) if p in by_path), ws)
        grouped.setdefault(by_path.get(owner, ""), set()).add(
            full.relative_to(owner).as_posix()
        )
    return grouped


class Unshared(NamedTuple):
    """A commit of a submodule that others do not get with the line of the repository above."""

    key: str
    # The submodule in the repository that is landed which it is, or in which it is.
    path: str
    commit: str
    why: Literal["not named", "not pushed", "unknown"]
    # What the repository above names for it. Empty where it has no such submodule there.
    named: str
    # Where to ask its remote. None where it has to be brought here first.
    store: Path | None
    # The line of the submodule itself, where that has the commit.
    own_line: str = ""


def _unshared(
    ws: Path,
    name: str,
    files: Sequence[str],
    judged: str,
    line: str,
    given: Mapping[str, str],
    folders: Sequence[Path],
) -> Iterator[Unshared]:
    """What a submodule is judged by is published where the line of the one above names it, or a later one.

    To push it to some branch is not enough, because the root goes on naming another one.
    And a commit that nobody pushed cannot be checked out elsewhere, whoever names it.
    `folders` are checkouts of the repository above. Each has a store of its own for every
    submodule, so one can know what the others do not. No remote is asked.
    """
    from harness_core import land

    above = owners(ws, files, {name: judged}).get(name)
    if above is None:
        # This folder has no checkout of the repository.
        return

    def has(stores: Sequence[Path], head: str, commit: str) -> bool | None:
        for store in stores:
            asked = ("rev-list", "-1", commit, "^" + head, "--")
            try:
                return not parity.read(store, *asked)
            except HarnessError:
                # It lacks one of the two.
                continue
        return None

    def own_line(part: Part, stores: Sequence[Path], commit: str) -> str:
        setting = parity.line_override(parity.policy(ws), part.repo.name)
        for store in stores:
            try:
                refs, _ = parity.ref_inventory(store)
            except HarnessError:
                continue
            line, _ = parity.resolve_line(refs, {}, "", setting)
            if line in refs and has(stores, refs[line], commit):
                return line
        return ""

    def ask(top: str, at: str, part: Part, above: Sequence[Path]) -> Iterator[Unshared]:
        """`at` is its folder in the one above, and `above` where that one can be asked."""
        stores = [*land.stores(above, at)]
        first = next(iter(stores), None)
        commit = given.get(part.key, part.commit)
        if commit != part.commit:
            # Somebody named a commit of the submodule itself.
            there = owners(ws, files, {name: line})[name].pointers.get(at)
            named = there.commit if there else ""
            known = has(stores, named, commit) if there else False
            if not there or not known:
                why, own = "unknown", ""
                if known is not None:
                    why, own = "not named", own_line(part, stores, commit)
                yield Unshared(part.key, top, commit, why, named, first, own)
                return
            part = there
        commit = part.commit
        pushed = land.pushed(stores, commit)
        if pushed is None:
            # Then nobody can say what is in it either.
            yield Unshared(part.key, top, commit, "unknown", commit, None)
            return
        if not pushed:
            yield Unshared(part.key, top, commit, "not pushed", commit, first)
        for store in stores:
            try:
                held = _held(ws, part.key, part.repo, commit, set(part.names), store)
            except HarnessError:
                # It has another state of the submodule.
                continue
            for inside, inner in held.pointers.items():
                yield from ask(top, inside, inner, stores)
            return

    for at, part in above.pointers.items():
        yield from ask(at, at, part, folders)


type StartHeads = dict[str, list[str]]


def _line_now(ws: Path, main: Path, branch: str) -> str:
    """The commit on the line of this repository, as of the last fetch or push. Empty without one."""
    refs, upstreams = parity.ref_inventory(main)
    override = parity.line_override(parity.policy(ws), main.name)
    line, _ = parity.resolve_line(refs, upstreams, branch, override)
    return refs.get(line or "", "")


def bind(
    workspace: Path,
    files: Sequence[str],
    prior: Scope | None = None,
    *,
    starts: StartHeads | None = None,
    lines: dict[str, str] | None = None,
) -> Scope:
    """Retain earlier sources across retries, verification and checkout changes.

    `starts` and `lines` are filled where they are given, by repository: with what is
    checked out now, and with the commit on its line.
    """
    ws = parity.checked_workspace(workspace)
    # A file in a submodule is a source of the repository that names it: that is landed.
    repos = {receipts.canonical_repo_key(repo, ws): repo for repo in parity.members(ws)}
    if not repos:
        return prior or {}
    scope: Scope = {
        name: [dict(source) for source in entries]
        for name, entries in (prior or {}).items()
    }
    bound = _grouped(ws, repos, files) if files else repos
    if "" in bound:
        raise HarnessError("parity_scope_unknown")
    for name in bound:
        repo = repos[name]
        main = radar.canonical_workspace(repo)
        trees = parity.worktrees(main)
        record = next((wt for wt in trees if wt["worktree"] == str(repo)), None)
        if record is None:
            raise HarnessError("parity_scope_unknown", detail={"repo": name})
        if starts is not None:
            # First the starting checkout, then the root if different.
            starts[name] = list(
                dict.fromkeys(
                    t["HEAD"]
                    for t in (record, trees[0])
                    if t.get("HEAD", "").strip("0")
                )
            )
        if lines is not None and (
            line := _line_now(ws, main, trees[0].get("branch", ""))
        ):
            lines[name] = line
        add_source(
            scope, name, str(repo), record.get("branch", "").removeprefix("refs/heads/")
        )
    return scope


def add_source(
    scope: Scope, repo: str, checkout: str, branch: str, commit: str = ""
) -> None:
    sources = scope.setdefault(repo, [])
    source = next(
        (
            item
            for item in sources
            if item["checkout"] == checkout and item["branch"] == branch
        ),
        None,
    )
    if source is None:
        source = {"checkout": checkout, "branch": branch, "commit": ""}
        sources.append(source)
    if commit:
        source["commit"] = commit


def read_scopes(ws: Path, saved: Sequence[Scope]) -> list[tuple[Scope, list[str]]]:
    """What each saved binding means now, and the names in it that nobody can place.

    An older build bound a file in a submodule to the submodule. That is landed with the
    repository above it, so it is read as a source of that one: where the index still
    names the submodule, and the checkout around it is still registered. What is stored
    stays as it is. The number of Git calls does not depend on how many there are.
    """
    ws = radar.canonical_workspace(ws)
    members = {
        receipts.canonical_repo_key(repo, ws): repo for repo in parity.members(ws)
    }
    others = {name for scope in saved for name in scope} - members.keys()
    root = receipts.canonical_repo_key(ws, ws)
    parts = parity.submodules(ws, others) if root in members else {}
    around: dict[str, str] = {}
    if parts:
        around = {
            at["worktree"]: at.get("branch", "").removeprefix("refs/heads/")
            for at in parity.worktrees(ws)
        }
    answer: list[tuple[Scope, list[str]]] = []
    for scope in saved:
        counts: Scope = {
            name: [dict(source) for source in sources]
            for name, sources in scope.items()
            if name in members
        }
        lost: list[str] = []
        # A child with the name of its root had the key of the root until now.
        twin = members.get("./" + root)
        if twin and (
            theirs := [s for s in counts.get(root, ()) if s["checkout"] == str(twin)]
        ):
            counts["./" + root] = [*counts.get("./" + root, ()), *theirs]
            if not (rest := [s for s in counts[root] if s not in theirs]):
                del counts[root]
            else:
                counts[root] = rest
        for name in sorted(scope.keys() - members.keys()):
            for source in scope[name]:
                place = Path(source["checkout"])
                above = str(place.parent)
                if name in parts and place.name == name and above in around:
                    add_source(counts, root, above, around[above])
                elif name not in lost:
                    lost.append(name)
        answer.append((counts, lost))
    return answer


def read_scope(ws: Path, scope: Scope) -> tuple[Scope, list[str]]:
    return read_scopes(ws, [scope])[0]


def extend(previous: str, additions: Scope, *, submitting: bool = False) -> str:
    """Union a precomputed checkout binding with the latest row under its write lock."""
    saved = decode(previous)
    for name, sources in additions.items():
        current = saved.setdefault(name, [])
        if submitting or any(source["commit"] for source in sources):
            # A dirty re-submission invalidates even the preceding landing.
            # Keep all bound folders, with the latest source first.
            latest = {(s["checkout"], s["branch"]) for s in sources}
            saved[name] = [
                *sources,
                *(
                    {**s, "commit": ""}
                    for s in current
                    if (s["checkout"], s["branch"]) not in latest
                ),
            ]
            continue
        known = {(s["checkout"], s["branch"]): s for s in current}
        for source in sources:
            key = source["checkout"], source["branch"]
            if key not in known:
                current.append(source)
                known[key] = source
    return json.dumps(saved, sort_keys=True)


def without_commits(raw: str) -> str:
    """The same places. What was handed in or landed there is of before the item was opened again."""
    scope = decode(raw)
    for source in (s for sources in scope.values() for s in sources):
        source["commit"] = ""
    return json.dumps(scope, sort_keys=True)


def _applied(repo: Path, rows: Sequence[landings.Landing]) -> landings.Landing | None:
    """Ask the same Git question as landing. A branch switch can leave the result elsewhere."""
    if not rows:
        return None
    head = receipts.git_commit_id(repo)
    if head and (held := landings.counting(repo, head, rows, rows[0].work_id)):
        return held
    # Without the root's evidence an older, anonymous attempt cannot stand
    # for the work. An applied row still has to pass publication.
    applied = [r for r in rows if r.applied]
    results = sorted({r.commit for r in applied})
    if len(results) > 1:
        raise landings.SeveralResults(applied[0], results)
    return next(iter(applied), None)


def _fixed(
    repo: Path,
    key: str,
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    item: Mapping[str, Any],
    said: Said,
) -> str:
    """Only a hand-in, its exact replacement or an applied landing for this item."""
    pins = {s["commit"] for s in sources if s["commit"]}
    if len(pins) > 1:
        raise HarnessError("parity_scope_unknown")
    pin = "" if said.older else next(iter(pins), "")
    if pin:
        rows = [r for r in records.landed if r.source_oid == pin]
    elif said.again or key in said.handed_in:
        # A hand-in without a commit supersedes any previous result.
        return ""
    else:
        rows = [r for r in records.landed if r.work_id and r.work_id == item.get("id")]
    try:
        row = _applied(repo, rows)
    except landings.SeveralResults as exc:
        inspect = shlex.join(["git", "-C", str(repo), "log", "--no-walk", *exc.commits])
        key = str(repo.name)
        raise UnclearSource(
            key,
            f"item_source_unclear: {key}. No single landing can be identified for "
            f"{exc.landing.source_oid[:12]}. Review the results with `{inspect}`.",
        ) from exc
    if row:
        return row.commit
    if not pin:
        return ""
    # A combined build need never have reached its recorded ref. This checks
    # whether the pair exists as a release, not which line this item requires.
    pairs = [p for p in records.published if p.source_oid == pin and p.line]
    if pairs:
        refs, _ = parity.ref_inventory(repo)
        destinations = {
            parity.REMOTE + p.line.removeprefix(parity.REMOTE) for p in pairs
        }
        if len(destinations) != 1:
            raise HarnessError("parity_scope_unknown")
        if head := refs.get(destinations.pop()):
            held = parity.reached(repo, head, {p.commit for p in pairs})
            if release := next((p.commit for p in pairs if p.commit in held), None):
                return release
    return pin


def _history(
    config: paths.HarnessPaths,
    root: Path,
    keys: Collection[str],
    item: Mapping[str, Any],
) -> dict[str, landings.Records]:
    """Only what is known to have landed: for this item, or for none that is named.

    A landing that was cut off is among them. Where Git gives no answer about it nothing
    is decided, so this raises.
    """
    with radar.open_db(config, root) as db:
        history = landings.read(db, sorted(keys)) if db is not None else {}
    repos = {receipts.canonical_repo_key(r, root): r for r in parity.members(root)}
    return {
        key: (
            landings.settled(repos[key], records) if key in repos else records
        ).for_item(str(item.get("id", "")))
        for key, records in history.items()
    }


def results(
    config: paths.HarnessPaths,
    ws: Path,
    item: Mapping[str, Any],
    named: Mapping[str, str],
    said: Said = NOTHING_SAID,
) -> dict[str, str]:
    """Supply recorded results only. Every other member is judged where called."""
    chosen = {key: c for key, c in said.named.items() if key not in named}
    if not item.get("files") or not item.get("scope"):
        return chosen
    root = radar.canonical_workspace(ws)
    scope, _ = read_scope(root, item["scope"])
    keys = scope.keys() - named.keys() - chosen.keys()
    if not keys:
        return chosen
    history = _history(config, root, keys, item)
    for key, part in owners(root, item["files"]).items():
        if key in keys:
            records = history.get(key, landings.Records())
            fixed = _fixed(part.repo, key, scope[key], records, item, said)
            if fixed:
                chosen[key] = fixed
    return chosen


@dataclass(frozen=True)
class _Folder:
    checkout: str
    branch: str
    commit: str
    checked_out: bool = True

    def submit(self, wid: str, ws: Path, repo: Path, flags: Sequence[str] = ()) -> str:
        # In a task with siblings, --workspace takes the task, not its member.
        folder = Path(self.checkout) if self.checked_out else repo
        for _ in repo.relative_to(ws).parts:
            folder = folder.parent
        words = ["harness", "work", "submit", wid, "--workspace", str(folder)]
        submit = shlex.join([*words, *flags])
        if self.checked_out or not self.branch:
            return submit
        switch = shlex.join(
            ["git", "-C", str(repo), "switch", "--no-guess", self.branch]
        )
        return f"{switch} && {submit}"


class UnclearSource(HarnessError):
    def __init__(self, key: str, why: str, code: str = "item_source_unclear") -> None:
        super().__init__(code, detail={"repo": key})
        self.why = why


def _places(repo: Row, here: str, sources: Sequence[dict[str, str]]) -> list[_Folder]:
    """The caller, every bound folder as it stands now, and each former branch."""
    live = {
        repo["path"]: _Folder(
            repo["path"], repo["branch"] or "", repo["head_oid"] or ""
        )
    }
    for t in repo["worktrees"]:
        live[t["path"]] = _Folder(t["path"], t["branch"], t["oid"] or "")
    heads = {b["branch"]: b["oid"] for b in repo["branches"]}
    occupied = {f.branch: f for f in live.values() if f.branch}
    result = {live.get(here, _Folder(here, "", "")): None}
    for s in sources:
        name, folder = s["branch"], s["checkout"]
        if folder in live:
            result[live[folder]] = None
        if name:
            result[
                occupied.get(name, _Folder(folder, name, heads.get(name, ""), False))
            ] = None
        elif folder not in live:
            result[_Folder(folder, "", "", False)] = None
    return list(result)


# What Git writes into its log about a move that makes the commit it moves to.
_MADE = re.compile(
    r"(commit( \([\w-]+\))?|revert|am"
    r"|(rebase|pull)\b.* \((pick|reword|edit|squash|fixup|continue|merge)\)): "
    r"|cherry-pick: (?!fast-forward$)|(merge|pull)\b.*: Merge made by "
)
# About a rebase, which makes all that lies above the commit it names.
_REBASED = re.compile(r"(rebase|pull)\b.*\(finish\): \S+ onto ([0-9a-f]+)$")
# And about a move to a commit that was there already, whoever made that.
_MOVED = re.compile(
    r"[Bb]ranch: |reset: |(merge|pull|fetch|cherry-pick)\b.*fast-forward$", re.I
)


class _Around(NamedTuple):
    """Whoever else can have made what was there before the start."""

    items: Others
    # The tips of the other branches and folders, and the names of the item's own branches.
    tips: Sequence[str]
    mine: Collection[str]
    # What this item handed in itself.
    given: Collection[str]
    # The names of the other branches. Their logs say where they were before.
    names: Sequence[str]


def _around(repo: Row, sources: Sequence[dict[str, str]], items: Others) -> _Around:
    """The branch that is named like the line is left out. A clone puts there what it finds."""
    folders = {s["checkout"] for s in sources}
    root = {"path": repo["path"], "branch": repo["branch"], "oid": repo["head_oid"]}
    trees = [root, *repo["worktrees"]]
    mine = {s["branch"] for s in sources}
    mine |= {t["branch"] or "" for t in trees if t["path"] in folders}
    line = (repo["line"] or "").removeprefix(parity.REMOTE).partition("/")[2]
    others = [b for b in repo["branches"] if b["branch"] not in {*mine, line}]
    names, tips = [b["branch"] for b in others], [b["oid"] for b in others]
    tips += [t["oid"] for t in trees if not t["branch"] and t["path"] not in folders]
    given = {s["commit"] for s in sources} - {""}
    return _Around(items, [tip for tip in tips if tip], mine - {""}, given, names)


def _branch(here: Path) -> str:
    branch = parity.read(here, "symbolic-ref", "-q", "HEAD", missing=True)
    return os.fsdecode(branch).strip().removeprefix("refs/heads/")


def _below(parents: Mapping[str, Sequence[str]], *tips: str) -> dict[str, None]:
    """These commits and all that they were made on. The latest come first, here and there."""
    found = set(tips)
    for commit, older in parents.items():
        if commit in found:
            found.update(older)
    return dict.fromkeys(commit for commit in parents if commit in found)


class _History:
    """Reachability between all named commits, in one walk above their common history."""

    def __init__(self, repo: Path, tips: set[str]) -> None:
        names = sorted(tips)
        self.bits = {name: 1 << n for n, name in enumerate(names)}
        self.names = names
        self.reach = dict(self.bits)
        self.parents: dict[str, list[str]] = {}
        self.times: dict[str, int] = {}
        if len(tips) < 2:
            return
        bottom = (
            parity.read(repo, "merge-base", "--all", "--octopus", *names, missing=True)
            .decode("ascii")
            .splitlines()
        )
        data = lines([*names, *("^" + b for b in bottom)])
        raw = parity.read(
            repo,
            "rev-list",
            "--parents",
            "--timestamp",
            "--topo-order",
            "--stdin",
            data=data,
        )
        for row in raw.decode("ascii").splitlines():
            when, commit, *parents = row.split()
            self.times[commit] = int(when)
            mask = self.reach.get(commit, 0)
            if not mask:
                raise HarnessError("parity_scan_failed")
            self.parents[commit] = parents
            for parent in parents:
                self.reach[parent] = self.reach.get(parent, 0) | mask
        for base in bottom:
            self.parents[base] = []

    def holds(self, head: str, other: str) -> bool:
        return bool(self.bits.get(head, 0) & self.reach.get(other, 0))

    def below(self, *tips: str) -> dict[str, None]:
        """These commits and all that they were made on, latest first."""
        return _below(self.parents, *tips)

    def latest(self, known: Collection[str], tip: str) -> tuple[str, ...]:
        """The latest ancestors of the tip among these."""
        both = {commit for commit in self.below(tip) if commit in known}
        older = {up for commit in both for up in self.parents[commit]}
        return tuple(sorted(both - older))

    def bases(self, heads: Sequence[str]) -> dict[str, tuple[str, ...]]:
        """For each name the latest of its ancestors that one of these heads has too."""
        found: dict[str, list[str]] = {name: [] for name in self.names}
        common = 0
        for head in heads:
            common |= self.bits[head]
        below: dict[str, int] = {}
        for commit, parents in self.parents.items():
            mask = self.reach[commit]
            if not (mask & common):
                continue
            fresh = mask & ~below.get(commit, 0)
            while fresh:
                bit = fresh & -fresh
                found[self.names[bit.bit_length() - 1]].append(commit)
                fresh ^= bit
            for parent in parents:
                below[parent] = below.get(parent, 0) | mask
        return {name: tuple(sorted(bases)) for name, bases in found.items()}


_NOTHING = merge_preview.Preview("", (), "")
_UNRELATED = merge_preview.Preview("", (), "unrelated")


def _brings(answer: merge_preview.Preview) -> bool:
    """Whether the target lacks anything. Without a common history nobody can say so."""
    return bool(answer.changes or answer.error)


class _Comparisons:
    """What would merging one commit change in another? One batch for all of them.

    Each pair gets two answers. From where the two parted, it is everything that the
    target does not have. From the start of the work, it is what was done since. Where
    commits from before the start are somebody else's, a third one leaves out those alone.
    """

    def __init__(
        self,
        repo: Path,
        ws: Path,
        files: set[str],
        judged: str,
        line: str,
        tips: set[str],
        starts: Sequence[str],
        there: Sequence[str],
        ended: Sequence[str],
        around: _Around,
    ) -> None:
        self.repo, self.files = repo, files
        self.ended, self.opened = ended, there
        self.trees: dict[str, str] = {}
        targets = {judged, line}
        asked = {*tips, *targets, *starts, *there, *ended} - {""}
        parity.reached(repo, line, asked, trees=self.trees)
        if not targets <= self.trees.keys():
            raise HarnessError("parity_scan_failed")
        self.starts = [start for start in starts if start in self.trees]
        # Work of an earlier round that nobody published still counts since the start.
        self.there = [*self.starts, *(c for c in there if c in self.trees)]
        # The line that an item was opened again on can have the work of its first round.
        self.before = [] if there else self.starts
        self.history = _History(repo, set(self.trees))
        self.line, self.around = line, around
        self.unpublished = {*self.history.parents} - {*self.history.below(line)}
        # What was there before the start and nobody has published, latest first.
        there_then = self.history.below(*self.starts)
        self.older = [commit for commit in there_then if commit in self.unpublished]
        self.theirs = self._theirs()
        theirs = self.history.below(*self.theirs)
        self.own_bases: dict[tuple[str, str], tuple[str, ...]] = {}
        self.bases: dict[tuple[str, str, bool], tuple[str, ...]] = {}
        begun = self.history.bases(self.starts)
        for target in targets:
            left_out = {**self.history.below(target), **theirs}
            parted = self.history.bases([target])
            # A start with no history in common with the target is no way from one to the other.
            known = [target, *(start for start in self.starts if parted[start])]
            since = self.history.bases(known)
            for tip in (tips & self.trees.keys()) - {target}:
                self.bases[target, tip, False] = parted[tip]
                # What the target took back again counts, where it has the commit itself.
                held = begun[tip] if self.history.holds(target, tip) else ()
                self.bases[target, tip, True] = held or since[tip]
                if theirs:
                    self.own_bases[target, tip] = self.history.latest(left_out, tip)
        pairs = [*self.bases.items(), *self.own_bases.items()]
        merges = sorted(
            {
                merge_preview.Merge(target, tip, bases)
                for (target, tip, *_), bases in pairs
                if bases and bases != (tip,)
            }
        )
        found = merge_preview.compare(repo, merges, ws)
        if error := next((one.error for one in found if one.error), ""):
            if why := merge_preview.no_scratch(error):
                raise UnclearSource(repo.name, why, "parity_scan_failed")
            raise HarnessError("parity_scan_failed", detail={"cause": error})
        self.found = dict(zip(merges, found, strict=True))
        self._leave_out_what_was_there()

    @cached_property
    def elsewhere(self) -> tuple[set[str], set[str]]:
        """What other items handed in from a place of this one, and what anybody else has.

        Whoever has work that the item made or handed in since its start got from there what
        lies below it, if no log of a branch says that the branch was at it before. The same
        goes for what it handed in of the older work of its own branch.
        """
        apart = [f"--exclude=*/{name}" for name in sorted(self.around.mine)]
        remotes = parity.read(self.repo, "rev-parse", *apart, "--remotes").decode()
        items = self.around.items
        others = [*items.handed_in, *self.around.tips, *remotes.split()]
        done = self.made[0] | {*self.around.given}
        own = done - self.history.below(*self.starts).keys() | self.claimed
        # Git reads only the branches that have any of what is not published here.
        parents, new = self.history.parents, self.unpublished
        first = [c for c in parents if c in new and not new & {*parents[c]}]
        near = (f"--ancestry-path={c}" for c in first)
        found = self._graph(others, *near) if first else {}
        there = {c: up for c, up in found.items() if c not in own}
        refs = ["refs/heads/" + name for name in self.around.names]
        were = [move[1] for ref in refs for move in parity.ref_moves(self.repo, ref)]
        return {*_below(there, *items.from_here)}, {*_below(there, *others, *were)}

    @property
    def claimed(self) -> set[str]:
        """What the item handed in and its branch made. No other item can take that away."""
        return self.made[0] & {*self.around.given}

    def _graph(self, tips: Collection[str], *how: str) -> dict[str, list[str]]:
        """What these have and the line does not, latest first, each with its parents."""
        asked = lines([*tips, "^" + self.line])
        how = ("--parents", "--topo-order", "--ignore-missing", "--stdin", *how)
        rows = parity.read(self.repo, "rev-list", *how, data=asked).decode("ascii")
        return {c: up for c, *up in map(str.split, rows.splitlines())}

    def _theirs(self) -> set[str]:
        """What was there before the start, is not published, and is somebody else's.

        Never what this item handed in, if its own branch made it. First what other items of
        the same folder or branch say: one handed it in from there, or was open when it was
        made. Then whether the item's own branch made it, and who else has it.
        """
        if not self.older:
            return set()
        (from_here, there), spans = self.elsewhere, self.around.items.open
        there = from_here | there - self.made[0]
        older, theirs, claimed = {*self.older}, set[str](), self.claimed
        for commit in reversed(self.older):
            when, below = self.history.times[commit], self.history.parents[commit]
            open_here = any(a <= when <= b for a, b in spans) and commit not in claimed
            # On top of the item's own work it cannot be left out alone.
            if (commit in there or open_here) and older.intersection(below) <= theirs:
                theirs.add(commit)
        return theirs

    @cached_property
    def made(self) -> tuple[set[str], bool]:
        """What the item's own branches made by Git's logs, and whether those say all of it.

        A move to a commit that was there does not say who made that. A merge makes only its
        own, and a rebase what it put above the commit that it names and had not found there.
        """
        made, whole, rebased = set[str](), True, list[tuple[str, str, str]]()
        for name in self.around.mine:
            moves = parity.ref_moves(self.repo, "refs/heads/" + name)
            whole = whole and bool(moves) and not moves[0][0].strip("0")
            for before, after, _, why in moves:
                if _MADE.match(why):
                    made.add(after)
                elif found := _REBASED.match(why):
                    rebased.append((before, after, found[2]))
                elif before.strip("0") and not _MOVED.match(why):
                    whole = False
        if rebased:
            above = self._graph({c for one in rebased for c in one})
            for before, after, onto in rebased:
                made |= _below(above, after).keys() - _below(above, before, onto).keys()
        return made, whole

    def strange(self) -> list[str]:
        """What nobody has published and can be somebody else's, latest first.

        That is what was there before the start, and what came from another branch since.
        """
        found = {*self.older} | self.elsewhere[1] - self.made[0]
        return [c for c in self.history.parents if c in self.unpublished & found]

    def can_go(self, commit: str, place: _Folder) -> bool:
        """Whether a rebase of this folder can leave out this commit and all below it.

        Somebody else has all of that now, and no log shows any of it as made here. Nor does
        a merge lie above it: a rebase drops those, with what was solved in them.
        """
        made, whole = self.made
        moves = parity.ref_moves(Path(place.checkout), "HEAD")
        made = made | {after for _, after, _, why in moves if _MADE.match(why)}
        below = self.history.below(commit).keys()
        above = self.history.below(place.commit).keys() - below
        merged = any(len(self.history.parents[c]) > 1 for c in above)
        goes = self.unpublished & below
        return whole and not merged and goes <= self.elsewhere[1] - made

    def _leave_out_what_was_there(self) -> None:
        """What the target has had is no difference, also where the same lines changed again after it.

        Git finds a conflict there. One read of the history between them gives each file in
        conflict before and after every commit, latest first, with the names that have it.
        """
        clashed = {
            merge: one
            for merge, one in self.found.items()
            if one.conflicts and not one.base_conflict
        }
        if not clashed:
            return
        states: dict[str, list[tuple[int, bytes, bytes]]] = {
            path: [] for one in clashed.values() for path in one.conflicts
        }
        how = ("-r", "-m", "--raw", "--no-renames", "--no-ext-diff", "-z", "--stdin")
        raw = parity.read(
            *(self.repo, "diff-tree", "--ignore-submodules=none", *how),
            data=lines(list(self.history.parents)),
        )
        has, fields = 0, iter(raw.split(b"\0"))
        for field in fields:
            if not field.startswith(b":"):
                has = self.history.reach.get(field.decode("ascii"), 0)
            elif (path := os.fsdecode(next(fields))) in states:
                mode, new_mode, blob, new_blob, _ = field[1:].split()
                states[path].append((has, mode + blob, new_mode + new_blob))
        for (target, other, bases), one in clashed.items():
            left = {p for p in one.conflicts if not self._had(target, other, states[p])}
            self.found[merge_preview.Merge(target, other, bases)] = one._replace(
                conflicts=tuple(p for p in one.conflicts if p in left),
                changes=tuple(
                    p for p in one.changes if p in left or p not in one.conflicts
                ),
            )

    def _had(
        self, target: str, other: str, states: Sequence[tuple[int, bytes, bytes]]
    ) -> bool:
        """Whether the last that the target got of this file from the other is how it is there now.

        If an older state came after that, it was taken back, in one or in the other. What was
        made of the other elsewhere stands for it.
        """
        holds, bits = self.history.holds, self.history.bits
        held, here = holds(target, other), bits[target]
        for tip in [other] if held else self.history.names:
            if not holds(tip, other):
                continue
            there, began = bits[tip], 0
            if not any(holds(start, tip) for start in self.starts):
                # What was there before the start says nothing about what was made since.
                began = sum(bits[start] for start in set(self.before))
            apart = began if held else here
            own = [(a, b) for has, a, b in states if has & there and not has & apart]
            got = [
                b for has, _, b in states if has & here and not has & (there | began)
            ]
            if own:
                seen, latest = {state for pair in own for state in pair}, own[0][1]
                came = next((b for b in got if b in seen), latest if held else None)
                if came == latest:
                    return True
        return False

    def ask(
        self, target: str, other: str, *, since: bool = False
    ) -> merge_preview.Preview:
        """What the other would change in the target. `changes` is empty where that has it all."""
        if target == other:
            return _NOTHING
        if (bases := self.bases.get((target, other, since))) is None:
            raise HarnessError("parity_scan_failed")
        return self._from(target, other, bases, since=since)

    def of_the_item(self, target: str, other: str) -> merge_preview.Preview:
        """The same, older work too, without what somebody else had there before the start."""
        if target == other or (target, other) not in self.own_bases:
            return self.ask(target, other)
        return self._from(target, other, self.own_bases[target, other], since=True)

    def _from(
        self, target: str, other: str, bases: tuple[str, ...], *, since: bool
    ) -> merge_preview.Preview:
        if not bases:
            return _UNRELATED
        if bases == (other,):
            return _NOTHING
        answer = self.found[merge_preview.Merge(target, other, bases)]
        if since and answer.base_conflict:
            # The start does not go together with what the two have in common.
            return self.ask(target, other)
        return answer

    def beyond(self, judged: str, place: str, *, since: bool) -> merge_preview.Preview:
        """What a place has that what is judged does not have. What that took back is among it."""
        if since or self.history.holds(judged, place):
            return self.ask(judged, place, since=True)
        return self.of_the_item(judged, place)

    def lacks(
        self, line: str, commit: str, *, since: bool = False
    ) -> merge_preview.Preview:
        """What the line does not have of a commit. What it got and took back is published."""
        held = self.history.holds(line, commit)
        return _NOTHING if held else self.ask(line, commit, since=since)

    def own(self, answer: merge_preview.Preview) -> bool:
        """Whether one of the item's files is among it. Where Git cannot say, it can be."""
        return bool(answer.error or answer.base_conflict) or any(
            _matches(self.files, path) for path in answer.changes
        )

    def surely_own(self, answer: merge_preview.Preview) -> bool:
        """The same, and Git says it without a conflict. One can also come from work that is there."""
        clean = set(answer.changes) - set(answer.conflicts)
        return not answer.base_conflict and any(_matches(self.files, p) for p in clean)

    def same(self, left: str, right: str) -> bool:
        """Whether the item's files are the same in both, whatever else is."""
        if not left or not right:
            return False
        if left == right:
            return True
        how = ("--name-only", "--no-renames", "--no-ext-diff", "-z")
        raw = parity.read(
            self.repo, "diff", *how, "--ignore-submodules=none", left, right, "--"
        )
        names = (os.fsdecode(name) for name in raw.split(b"\0") if name)
        return not any(_matches(self.files, name) for name in names)

    def before_the_work(self, commit: str) -> bool:
        """Whether it has the item's files as they were at the start, or is older.

        For an item that was opened again, also as they were then.
        """
        return self._as_in(self.there, commit)

    def _as_in(self, heads: Sequence[str], commit: str) -> bool:
        return any(
            self.history.holds(head, commit) or self.same(head, commit)
            for head in dict.fromkeys(heads)
        )

    def of_an_earlier_round(self, commit: str) -> bool:
        """Whether a close before the item was opened again judged this, or something later.

        What was proved then is about these very files. A fix can be made before the item is
        opened again, and is of the new round all the same. Where nobody wrote down what the
        last close judged, what was there at the opening answers. Without that it can be.
        """
        if self._as_in([end for end in self.ended if end in self.trees], commit):
            return True
        if self.ended and self.ended[-1] in self.trees:
            return False
        return not self.opened or self.before_the_work(commit)

    def nothing_new(self, commit: str, *, again: bool) -> bool:
        """Whether it only has what was there at the start. Then older work counts elsewhere too.

        What was there when the item was opened again can be the fix, unless it closed an
        earlier round.
        """
        old = not again or self.of_an_earlier_round(commit)
        return old and self.before_the_work(commit)


def check_submission(
    config: paths.HarnessPaths,
    ws: Path,
    item: Mapping[str, Any],
    flags: Sequence[str],
    starts: StartHeads,
    said: Said,
) -> Scope:
    """Check the offering folders. Keep their branches for comparison after land-check."""
    checked: Scope = {}
    if not item["files"] or not item.get("scope"):
        return checked
    root = radar.canonical_workspace(ws)
    scope, _ = read_scope(root, item["scope"])
    pending: dict[str, tuple[Part, Path]] = {}
    for key, part in owners(root, item["files"]).items():
        if not key or key not in scope:
            continue
        here = ws / part.repo.relative_to(root)
        if not os.path.lexists(here / ".git"):
            continue
        branch = _branch(here)
        add_source(checked, key, str(here), branch)
        if any((s["checkout"], s["branch"]) != (str(here), branch) for s in scope[key]):
            pending[key] = (part, here)
    if not pending:
        return checked
    snap = parity.unit_snapshot(
        config,
        ws,
        unit=parity.UnitRefs(item={**item, "scope": scope}, checkout=ws),
        only=[part.repo for part, _ in pending.values()],
    )
    if not snap["complete"] or len(snap["repos"]) != len(pending):
        raise HarnessError("parity_scan_failed")
    for repo in snap["repos"]:
        key = repo["repo"]
        part, here = pending[key]
        places = _places(repo, str(here), scope[key])
        offer = places[0]
        if not offer.commit:
            raise HarnessError("parity_scan_failed")
        line = repo["line_oid"] or offer.commit
        pinned = next((s for s in scope[key] if s["commit"]), None)
        pin = pinned["commit"] if pinned else ""
        check = _Comparisons(
            part.repo,
            root,
            set(part.paths),
            offer.commit,
            line,
            {pin, *(p.commit for p in places)},
            starts.get(key, ()),
            said.there.get(key, ()),
            said.ended.get(key, ()),
            _around(repo, [*scope[key], *checked[key]], said.others.get(key, Others())),
        )
        # Its own folder and branch can replace it: that is what an amended fix does.
        if (
            pinned
            and (pinned["checkout"], pinned["branch"]) != (str(here), offer.branch)
            and pin in check.trees
            and _brings(check.of_the_item(offer.commit, pin))
        ):
            show = shlex.join(["git", "-C", str(part.repo), "show", "--stat", pin])
            join = shlex.join(["git", "-C", str(here), "merge", "-s", "ours", pin])
            raise UnclearSource(
                key,
                f"item_source_unclear: {key}. The earlier hand-in at {pin} is missing from this folder. Inspect it with `{show}` and hand in from the folder that has it. If this one replaces it on purpose, record that with `{join}` and submit again.",
            )
        opened = {folder for folder, what in _open(repo, root, part) if what == "own"}
        start = next(iter(check.starts), "")
        unchanged = check.before_the_work(offer.commit)
        since = not check.nothing_new(offer.commit, again=said.again)
        # What it has of its own is unpublished, or without a line newer than the start.
        if str(here) in opened or (
            check.own(check.lacks(line, offer.commit, since=True))
            if repo["line_oid"]
            else start and not unchanged
        ):
            continue

        def competes(f: _Folder) -> bool:
            """Whether this place has work on the item's files that the offer does not have."""
            if f.checked_out and f.checkout in opened:
                return True
            return (
                bool(f.commit)
                and check.own(check.beyond(offer.commit, f.commit, since=since))
                and (unchanged or check.own(check.lacks(line, f.commit, since=True)))
            )

        if conflicts := [f for f in places[1:] if competes(f)]:
            choices = " ".join(
                f"{f.branch or 'detached'} in {f.checkout!r} (`{f.submit(str(item['id']), root, part.repo, flags)}`)."
                for f in conflicts
            )
            raise UnclearSource(
                key,
                f"item_source_unclear: {key}. The offered {offer.commit} in {str(here)!r} would leave work elsewhere. Hand in from the right folder. {choices}",
            )
    return checked


def _matches(names: set[str], path: str) -> bool:
    return (
        not names
        or path in names
        or any(str(parent) in names for parent in Path(path).parents)
    )


def _issue(code: str, repo: str, paths: Sequence[str], command: str) -> Row:
    return {
        "code": code,
        "repo": repo,
        "paths": sorted(set(paths)),
        "count": len(set(paths)),
        "next_command": command,
        "message": "",
    }


type Open = Literal["own", "behind", "in the way", "other"]


def _submodule(inside: Path, named: str, part: Part) -> tuple[Open, list[str]]:
    """What it means that Git calls a submodule modified. It looks the same for all of these.

    It is changed for this item. Or nobody changed it, and only the repository above names
    another commit by now: a landing and a pull leave its files as they are. An update
    brings it there, but not while files are open that it changes (in the way, with these
    files). Or somebody else has an open file in it.
    """
    found: Open = "other"
    stuck: list[str] = []
    changed: set[str] = set()
    head = parity.read(inside, "rev-parse", "HEAD").decode("ascii").strip()
    if head != named:
        found, ways = "behind", ("--name-only", "--no-renames", "--no-ext-diff", "-z")
        try:
            more = parity.read(inside, "rev-list", "-1", head, "^" + named, "--")
            files = parity.read(
                *(inside, "diff", "--ignore-submodules=none", *ways),
                *(head, named, "--"),
            )
            changed = {*os.fsdecode(files).split("\0")}
        except HarnessError:
            # What is named is not here yet. What a remote branch has is nobody's own.
            has = ("for-each-ref", "--count=1", "--contains", head, "refs/remotes")
            more, named = not parity.read(inside, *has), ""
        if more:
            return "own", []
    below = part.pointers
    pointers = parity.submodules(inside, below, named)
    for path, code in parity.dirty_entries(inside):
        state: Open = "own" if _matches(set(part.paths), path) else "other"
        if path in pointers and code == " M":
            state, files = _submodule(inside / path, pointers[path], below[path])
            stuck += [f"{path}/{name}" for name in files]
        elif path in changed:
            stuck.append(path)
        if state == "own":
            return state, []
        found = "behind" if state == "behind" else found
    return ("in the way", stuck) if stuck else (found, [])


def _open(
    repo: Row, workspace: Path, owner: Part | None
) -> dict[tuple[str, Open], list[str]]:
    """What is uncommitted in each folder, by what it is for the item."""
    files = set(owner.paths if owner else ())
    pointers = owner.pointers if owner else {}
    inside = Path(repo["path"]).relative_to(workspace).as_posix()
    prefix = "" if inside == "." else inside + "/"
    found: dict[tuple[str, Open], list[str]] = {}
    for entry in repo["dirty"]:
        path, folder = entry["path"].removeprefix(prefix), entry["checkout"]
        part, stuck = pointers.get(path), list[str]()
        state: Open = "own" if _matches(files, path) else "other"
        if part and entry["code"] == " M":
            # Each checkout has an index of its own.
            if named := parity.submodules(Path(folder), [path]).get(path):
                state, stuck = _submodule(Path(folder, path), named, part)
        paths = [f"{entry['path']}/{name}" for name in stuck] or [entry["path"]]
        found.setdefault((folder, state), []).extend(paths)
    return found


def _member_issues(
    snap: Row,
    repo: Row,
    owner: Part | None,
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    *,
    fixed: str,
    starts: Sequence[str],
    there: Sequence[str],
    ended: Sequence[str],
    other_items: Others,
    files: Sequence[str],
    given: Mapping[str, str],
    named: bool,
    saved_tree: str | None,
    again: bool,
    can_publish: bool,
    escape: str,
    by_commit: str,
    issues: list[Row],
    warnings: list[Row],
    elsewhere: list[WorkElsewhere],
) -> None:
    """Ask two things of what is judged and of every place where the item was worked on.

    Does the line lack anything of it? That is always said. Does it lack a change of the
    item's own files since the start? That is certainly the item's, and holds the close.
    """
    name, root = repo["repo"], Path(repo["path"])
    here = parity.own_checkout(snap, repo)
    places = _places(repo, here, sources)
    current = places[0]
    line = repo["line_oid"] or ""
    label = repo["line"] or (
        "this commit" if repo["line_source"] == "no_remote" else "the unpublished line"
    )
    selected = given.get(name, "")
    judged = selected or fixed or current.commit
    retry = parity.topic_retry(snap["workspace"])
    told: list[Row] = []

    def report(
        code: str,
        message: str,
        command: str = "",
        *,
        warn: bool = False,
        paths: Sequence[str] = (),
    ) -> None:
        row = {**_issue(code, name, paths, command or retry), "message": message}
        (warnings if warn else issues).append(row)

    def tell(message: str, why: Doubt | None, commit: str, branch: str) -> None:
        """Say what stays outside. With `why` it can be the item's, and nothing is certified."""
        report("parity_work_elsewhere", f"{about} {message}", warn=True)
        told.append(warnings[-1])
        if why == "unpublished" and repo["line_source"] == "no_remote":
            why = "local"
        if why and not fixed:
            elsewhere.append(WorkElsewhere(name, why, commit, branch))

    def close_at(commit: str = "") -> str:
        if not by_commit:
            return retry
        at = f"--sha {commit}" if commit else "--sha <commit>"
        again = by_commit.replace("--sha <commit>", at, 1)
        return again + " " + shlex.quote("--repo=" + name)

    if not judged.strip("0") or (
        not line and repo["line_source"] not in {"no_remote", "line_unpublished"}
    ):
        report("parity_line_missing", "The checkout or its destination is unreadable.")
        return
    if not fixed and not named and selected and selected != current.commit:
        report("parity_changed_during_scan", "The checkout moved. Check again.")
        return

    # Without a line every place is compared with what is judged.
    target = line or judged
    workspace = Path(snap["canonical_workspace"])
    checks = _Comparisons(
        root,
        workspace,
        set(owner.paths if owner else ()),
        judged,
        target,
        {judged, fixed, *(p.commit for p in places if p.commit.strip("0"))}
        | ({line} if again else set()),
        starts,
        there,
        ended,
        _around(repo, sources, other_items),
    )
    if named and saved_tree == checks.trees[judged] and fixed not in checks.trees:
        # This is what was handed in, and Git has that commit no more.
        fixed = judged
    holds = checks.history.holds
    held = holds(line, judged)
    start = next(iter(checks.starts), "")
    chosen = bool(fixed or named)
    before_the_work = cache(checks.before_the_work)
    about = f"Judging {judged} for {name}."
    if not chosen:
        about = f"Judging {current.branch or 'detached HEAD'} {judged} in {here!r}."

    def lacking(commit: str, *, since: bool = False) -> merge_preview.Preview:
        """What the line does not have of it. Nothing where the line is known to have it."""
        if any(holds(line, c) for c in records.became(commit)) or (
            # The line can have changed the same places again since it got what is judged.
            held
            and not _brings(checks.ask(judged, commit))
            and not checks.own(checks.ask(judged, commit, since=True))
        ):
            return _NOTHING
        return checks.lacks(target, commit, since=since)

    def not_as_handed_in() -> str:
        """Why the last hand-in is not known to be this. Somebody else's open file is no reason."""
        if saved_tree is None or fixed:
            return ""
        if not saved_tree:
            # What still lies in the item's folders is asked about below.
            if all(os.path.lexists(s["checkout"]) for s in sources):
                return ""
            return (
                "An older version took the last hand-in and did not write down its commit."
                " A folder of the item is gone, so nobody can say whether something in it"
                " was never committed."
            )
        try:
            if checks.same(saved_tree, judged):
                return ""
        except HarnessError:
            # Git keeps a tree that is in no commit for some time only.
            pass
        return (
            "The last hand-in names no commit, and nothing shows that the item's files in"
            " it were the same as these."
        )

    def apart(left: str, right: str, answer: merge_preview.Preview) -> str:
        if answer.error:
            return f" Git found no common ancestor here for {left} and {right}."
        if answer.changes and holds(left, right):
            return (
                f" {left} has had {right}, and took it back or changed the same lines"
                " since."
            )
        if answer.conflicts:
            return f" Git could not merge {left} and {right} or their bases."
        return ""

    @cache
    def strange() -> dict[str, str]:
        """The title of each commit that can be somebody else's, for all places at once."""
        if not line or not (found := checks.strange()):
            return {}
        how = ("log", "--no-walk=unsorted", "--format=%H %h %s", "--stdin")
        raw = os.fsdecode(parity.read(root, *how, data=lines(found)))
        rows = raw.removesuffix("\n").split("\n")
        return {commit: title for commit, _, title in (r.partition(" ") for r in rows)}

    def with_it(commit: str) -> str:
        """What else is published with a commit, and the way without what is not the item's."""
        under = checks.history.below(commit)
        along = [other for other in strange() if other in under]
        own = [c for c in along if c in checks.made[0] and c not in checks.theirs]
        others = [c for c in along if c not in own]
        unverified = escape and f"close unverified with a reason using `{escape}`"
        said = ""
        if others:
            without, stops = without_them(commit, others)
            without += f", or {unverified}" if unverified else ""
            said = (
                " With it come commits from before the start or from another branch that"
                f" {label} does not have: {titles(others)}."
                f" If they are somebody else's, {without}.{stops}"
            )
        if own:
            said += (
                " The item's own branch made these before the start, so they have to be"
                f" published too: {titles(own)}."
            )
            if unverified and not others:
                said += f" If they are not its work, {unverified}."
        return said

    def titles(commits: Sequence[str]) -> str:
        return landed_sources.named([strange()[commit][:60] for commit in commits])

    def without_them(commit: str, others: Sequence[str]) -> tuple[str, str]:
        """How to leave these out, and what to do where Git stops at a conflict.

        No command takes a commit out of a branch that can have been made for the item, and
        none goes into a branch that is not the item's.
        """
        heads = checks.history.latest(others, commit)
        own = (p for p in places if p.branch in checks.around.mine and may_merge(p))
        folder = next((p for p in own if holds(p.commit, commit)), None)
        if (
            not folder
            or len(heads) != 1
            or heads[0] == commit
            or not checks.can_go(heads[0], folder)
        ):
            too = " What is the item's own among them has to be published too."
            return "hand in a commit without them", too
        there = ["git", "-C", folder.checkout]
        cut = shlex.join([*there, "rebase", "--onto", label, heads[0]])
        goes_on = shlex.join([*there, "-c", "core.editor=true", "rebase", "--continue"])
        first, inside = "", root.relative_to(workspace)
        # Git lets new files be, and submodules.
        if changed := [
            d["path"]
            for d in repo["dirty"]
            if d["checkout"] == folder.checkout and d["code"] != "??"
            if not Path(folder.checkout, Path(d["path"]).relative_to(inside)).is_dir()
        ]:
            what = landed_sources.named(changed)
            first = f"commit what is open there first ({what}), then "
        return (
            f"{first}leave them out with `{cut}` and hand in the result",
            " If Git stops at a conflict there, keep the line's text with the item's"
            f" change alone, `git add` the file and go on with `{goes_on}`.",
        )

    def advice(commit: str) -> tuple[str, str]:
        how = f" Have the lead publish {commit} on {label}, then name it."
        if holds(line, commit):
            how = " Name that published commit."
        elif repo["line_source"] == "no_remote":
            how = " Name that local commit."
        else:
            how += with_it(commit)
        return how, close_at(commit)

    def may_merge(place: _Folder) -> bool:
        """Whether to send somebody there for a merge. Never into the shared root.

        Git stops at the conflict, and other people's commits lie in the root.
        """
        ahead = place.checked_out and not holds(place.commit, target)
        return ahead and Path(place.checkout) != root

    def merge_there(place: _Folder) -> tuple[str, str]:
        """The way on where Git cannot merge: only somebody who knows both can say what belongs there."""
        how = f" Merge {label} in {place.checkout!r} and hand in the result."
        then = "close with `harness work done`."
        if line:
            then = "have the lead publish the result, and " + then
        if line and not before_the_work(line):
            # By the line's commit: that can be deployed, and the merge is in no line.
            how += f" If {label} had the work already, close with `{close_at(line)}`."
            how += " Otherwise " + then
        else:
            how += " Then " + then
        how += with_it(place.commit)
        return how, shlex.join(["git", "-C", place.checkout, "merge", target])

    def otherwise() -> str:
        """The way on where it is somebody else's. Never by a commit from before the work."""
        if line and not before_the_work(line):
            return f" If these changes are somebody else's, name the current line with `{close_at(line)}`."
        if escape:
            return f" If the work was abandoned, close unverified with a reason using `{escape}`."
        return ""

    opened = _open(repo, workspace, owner)
    if (chosen or (here, "own") not in opened) and checks.same(start, judged):
        report(
            "parity_item_unchanged",
            f"{name} has the same item files as at the start ({start}).",
            warn=True,
        )

    # What is judged itself. A named commit has to be on the line, a hand-in with all its files.
    left = lacking(judged)
    stopped = (
        not held
        and repo["line_source"] != "no_remote"
        and (
            named
            or not line
            or (_brings if fixed else checks.own)(lacking(judged, since=True))
            # What was handed in can have been finished before the item was started.
            or (
                fixed
                and checks.surely_own(left)
                and checks.surely_own(checks.of_the_item(target, judged))
            )
        )
    )
    text = f"{about} As of the last fetch or push, {label} does not contain it."
    text += apart(line, judged, left)
    if (
        again
        and line
        and checks.of_an_earlier_round(judged)
        and checks.own(newer := checks.ask(judged, line, since=True))
    ):
        # What was proved of an earlier round is about these very files, whoever chose them.
        what = landed_sources.named(newer.changes)
        way = f"Bring them into {here!r}."
        if holds(current.commit, line):
            way = f"Name that commit: `{close_at(line)}`."
        elif holds(line, current.commit):
            merge = shlex.join(["git", "-C", here, "merge", "--ff-only", label])
            way = f"Update this folder with `{merge}`."
        report(
            "parity_work_elsewhere",
            f"{about} The item was opened again, and {label} has newer changes of its"
            f" files at {line}: {what}.{apart(judged, line, newer)} {way}",
            warn=True,
        )
        elsewhere.append(WorkElsewhere(name, "newer", line, label))
    elif held and not checks.same(judged, line):
        report(
            "parity_item_changed_since",
            f"{judged} was published. The item's files changed again on {label}.",
            warn=True,
        )
    if stopped and left.error:
        report(
            "parity_base_unknown",
            f"{about}{apart(judged, line, left)} Restore the missing history and retry."
            " If the histories are unrelated, close unverified with a reason.",
            escape,
        )
    elif (
        stopped
        and judged == repo["head_oid"]
        and repo["ahead"]
        and not repo["behind"]
        and repo.get("push_command")
    ):
        identified = repo["ahead"] == 1 and (
            bool(fixed) or (named and repo["line_source"] == "landed_on")
        )
        push = can_publish and identified
        report(
            "parity_ahead",
            text
            + ("" if push else " Ask the lead to publish this result.")
            + with_it(judged),
            repo["push_command"]
            if push
            else shlex.join(["git", "-C", str(root), "show", "--stat", judged]),
        )
        issues[-1]["commit"] = judged
    elif stopped:
        how, commit = " Have the lead publish this result first.", judged
        if line and not _brings(left):
            how = " Its changes are there under another commit. Name that one."
            commit = next((c for c in records.became(judged) if holds(line, c)), "")
        else:
            if not named:
                how = " If it was squashed, name the published commit. Otherwise have the lead publish the result first."
                commit = ""
            how += with_it(judged)
        report("parity_item_unpublished", text + how, close_at(commit))
    elif _brings(left):
        what = landed_sources.named(left.changes)
        tell(
            f"{label} does not have these changes of it: {what}.",
            "unpublished",
            judged,
            current.branch,
        )

    if owner and owner.parts:
        ws, first = Path(snap["workspace"]), [s["checkout"] for s in sources[:1]]
        folders = [*dict.fromkeys(map(Path, [here, root, *first]))]
        for sub in _unshared(ws, name, files, judged, target, given, folders):
            how = ("submodule", "update", "--init", "--recursive", "--", sub.path)
            ways = [*how] if sub.store is None else ["fetch"]
            asks = shlex.join(["git", "-C", str(sub.store or here), *ways])
            if sub.why == "not pushed":
                how = (
                    " No remote branch of it that is known here has that commit, so nobody"
                    f" else can check {name} out. Have the lead push it. Where somebody"
                    f" pushed it from another folder, `{asks}` makes that known here."
                )
            elif sub.why == "unknown":
                how = (
                    f" No checkout here has the commit that is named for it, {sub.named},"
                    f" so nobody here can tell whether others get this. `{asks}` asks its"
                    " remote."
                )
            else:
                how = f" {label} has no such submodule."
                if sub.named:
                    how = (
                        f" {label} names {sub.named} for it, which does not have that."
                    )
                if sub.own_line:
                    how += f" It is on {sub.own_line} there, so only {name} is behind."
                elif line:
                    how += " Have the lead publish it in the submodule first."
                then = "Have the lead publish" if line else "Make"
                how += (
                    f" {then} a commit of {name} that names it, and close by that one:"
                    f" `{close_at()}`."
                )
            said = f"{about} The submodule {sub.key!r} counts by {sub.commit}.{how}"
            report("parity_work_elsewhere", said, warn=True, paths=[sub.key])
            elsewhere.append(WorkElsewhere(sub.key, sub.why, sub.commit, sub.own_line))

    if named and (why := not_as_handed_in()):
        tell(why, "handed in", "", next((s["branch"] for s in sources), ""))
    if not chosen and (behind := opened.get((here, "behind"))):
        from harness_core import land

        inside = root.relative_to(workspace)
        moved = [Path(path).relative_to(inside).as_posix() for path in behind]
        update = land.submodule_update(Path(here), moved)
        asks = " What is named is not here yet, so this asks the remote for it."
        report(
            "parity_item_dirty",
            f"{about} The submodule {landed_sources.named(moved)} in {here!r} does not"
            " stand at the commit that is named there. Nobody changed it: a landing and a"
            f" pull leave its files as they are.{'' if '--no-fetch' in update else asks}",
            update,
            paths=behind,
        )
    if not chosen and (stuck := opened.get((here, "in the way"))):
        report(
            "parity_item_dirty",
            f"{about} A submodule in {here!r} does not stand at the commit that is named"
            f" there. An update cannot bring it there: {landed_sources.named(stuck)} is"
            " open, and the update would change it. Leave that to whoever has it open, and"
            " close by the commit.",
            close_at(judged),
            paths=stuck,
        )
    for folder, branch in {
        p.checkout: p.branch for p in places if p.checked_out
    }.items():
        own, others = opened.get((folder, "own"), []), opened.get((folder, "other"), [])
        if own and not fixed and (not named or before_the_work(judged)):
            look = ["git", "-C", folder, "status", "--short", "--untracked-files=all"]
            how, command = "", shlex.join(look)
            if named:
                how = " Commit what belongs to the item and name that commit."
                how += otherwise()
            elif folder != here and start and not before_the_work(judged):
                how, command = advice(judged)
            elif folder != here:
                how = " If they do, name the commit that has this item's work."
                command = close_at()
            report(
                "parity_item_dirty",
                f"{about} Uncommitted edits in {folder!r} may belong to another writer.{how}",
                command,
                paths=own,
            )
        # In the shared root somebody else's open file is an ordinary day.
        elif seen := [*own, *(others if folder != str(root) else ())]:
            tell(
                f"Uncommitted in {folder!r}: {landed_sources.named(seen)}.",
                "unpublished" if own or not named else None,
                "",
                branch,
            )

    since = not checks.nothing_new(judged, again=again)
    for place in places:
        other = place.commit
        if (place == current and not chosen) or (other and other in (judged, fixed)):
            continue
        if other and not other.strip("0"):
            # A new branch without a commit. What lies open there is said already.
            continue
        where = f"{place.branch or 'detached HEAD'} in {place.checkout!r}"
        if not other and chosen:
            gone = f"{about} The former source {where} is gone."
            report("parity_source_retained", gone, warn=True)
            continue
        if not other:
            elsewhere.append(WorkElsewhere(name, "gone", "", place.branch))
            continue
        # Whoever publishes what is judged brings this one along.
        if stopped and not _brings(checks.ask(judged, other)):
            continue
        left, later = lacking(other), checks.beyond(judged, other, since=since)
        more = checks.own(later) and not fixed
        message = f"{where} at {other} brings changes outside this result"
        if more and (
            before_the_work(judged) if named else checks.own(lacking(other, since=True))
        ):
            code, (how, command) = "parity_item_unpublished", advice(other)
            if left.error:
                code, how, command = "parity_base_unknown", "", escape
            elif later.conflicts and may_merge(place):
                how, command = merge_there(place)
                how += otherwise()
            elif not named and held and not before_the_work(judged):
                how = " To close only the published commit, name it."
                command = close_at(judged)
            else:
                how += otherwise()
            clash = apart(judged, other, later)
            report(code, f"{about} {message}.{clash}{how}", command)
        elif _brings(left):
            what = landed_sources.named(left.changes)
            tell(
                f"{where} at {other} has changes that {label} does not have: {what}."
                + apart(target, other, left),
                "unpublished" if not named or checks.own(left) else None,
                other,
                place.branch,
            )
        elif checks.own(later) and chosen:
            # Whoever names a commit means it, where it is known to be from after the start.
            tell(
                f"{message}: {landed_sources.named(later.changes)}.",
                None if start else "published",
                other,
                place.branch,
            )
        elif more:
            elsewhere.append(WorkElsewhere(name, "published", other, place.branch))

    if fixed and fixed != judged and judged not in records.became(fixed):
        answer = checks.ask(judged, fixed, since=True)
        whole = checks.of_the_item(judged, fixed)
        # As above, what was handed in counts from before the start too. And a merge of the
        # line that adds nothing to it is there. Nobody publishes that.
        if not _brings(answer) and (holds(fixed, judged) or checks.surely_own(whole)):
            answer = whole
        if _brings(answer):
            how, command = advice(fixed)
            source = [p for p in places if may_merge(p) and holds(p.commit, fixed)]
            if answer.conflicts and holds(line, fixed):
                if source:
                    # Git takes the line's version there, and asks nobody.
                    how += (
                        f" To close by a later one instead, `{merge_there(source[0])[1]}`"
                        f" puts the version of {label} in place of the work, without a"
                        " conflict. Hand in the result and close with"
                        f" `{close_at(line)}`."
                    )
            elif answer.conflicts and source:
                how, command = merge_there(source[0])
            elif answer.conflicts and escape:
                how = " Resolve and hand in the result, or close unverified with a reason."
                how += with_it(fixed)
                command = escape
            message = f"{about} It does not carry the hand-in {fixed}."
            message += apart(judged, fixed, answer) + how
            report("parity_item_unpublished", message, command)
        elif _brings(left := lacking(fixed)):
            what = landed_sources.named(left.changes)
            message = f"The hand-in {fixed} has changes that {label} does not have"
            tell(f"{message}: {what}.", None, fixed, "")
    if told and line and not chosen:
        # The latest commit on the line that has the item's work as it is judged here.
        commit = judged
        if not held:
            bases = checks.bases[line, judged, False]
            same = len(bases) == 1 and checks.same(bases[0], judged)
            commit = bases[0] if same else line
        if not before_the_work(commit):
            told[0]["message"] += (
                " Publish what belongs to the item. To close without it, name the"
                f" published commit: `{close_at(commit)}`."
            )


def close_projection(
    config: paths.HarnessPaths,
    workspace: Path,
    item: Row,
    *,
    now: int | None = None,
    commits: Mapping[str, str] | None = None,
    landed: Collection[str] = (),
    chosen: Collection[str] | None = None,
    starts: StartHeads | None = None,
    said: Said = NOTHING_SAID,
    can_publish: bool = False,
    escape: str = "",
    by_commit: str = "",
) -> Row:
    """Current item paths and reachability on the cached line. Never remove a source."""
    given = commits or {}
    # What an earlier close was given is asked about as if it was named again.
    named = {*landed, *(k for k, c in said.named.items() if given.get(k) == c)}
    root = radar.canonical_workspace(workspace)
    files: list[str] = item["files"]
    scope: Scope = item.get("scope", {})
    issues: list[Row] = []
    warnings: list[Row] = []
    inspect_item = shlex.join(
        [
            "harness",
            "work",
            "spec",
            *([str(item["id"])] if item.get("id") else []),
            "--json",
            "--workspace",
            str(workspace),
        ]
    )

    def scan_failure(name: str) -> Row:
        inspect = shlex.join(
            ["git", "-C", str(members[name]), "fsck", "--connectivity-only"]
        )
        return {
            **_issue("parity_scan_failed", name, [], inspect),
            "message": "Could not read the item's Git history or checkouts. Check the repository and retry.",
        }

    members: dict[str, Path] = {}
    held: dict[str, Part] = {}
    lost: list[str] = []
    try:
        members = {
            receipts.canonical_repo_key(repo, root): repo
            for repo in parity.members(root)
        }
        held = owners(root, files) if members else {}
        scope, lost = read_scope(root, scope)
        if held.pop("", None):
            raise HarnessError("parity_scope_unknown")
    except HarnessError:
        held = {}
        issues.append(_issue("parity_scope_unknown", root.name, files, inspect_item))
    if not files:
        warnings.append(
            {
                **_issue("parity_item_unchanged", root.name, [], ""),
                "message": "The item lists no files. No paths were compared.",
            }
        )
    # With no files, the initial binding lists every checkout. It says
    # nothing about ownership. An explicit landing still names its result.
    keys = {*held, *scope, *lost} if files else named
    for name in sorted(keys - members.keys()):
        issues.append(_issue("parity_scope_unknown", name, files, inspect_item))
    history = _history(config, root, keys, item)
    fixed: dict[str, str] = {}
    elsewhere: list[WorkElsewhere] = []
    initial: dict[Path, parity.RefState] = {}
    for name in scope.keys() & held.keys():
        try:
            repo_path = held[name].repo
            parity.checked_checkout(repo_path, main=repo_path)
            initial[repo_path] = parity.read_refs(repo_path)
            records = history.get(name, landings.Records())
            result = _fixed(repo_path, name, scope[name], records, item, said)
            if result:
                fixed[name] = result
        except UnclearSource as exc:
            issues.append(
                {**_issue(exc.code, name, [], inspect_item), "message": exc.why}
            )
        except HarnessError, OSError, ValueError:
            issues.append(scan_failure(name))
    snap = parity.unit_snapshot(
        config,
        workspace,
        now=now,
        unit=parity.UnitRefs(
            item={**item, "scope": scope}, checkout=workspace, initial=initial
        ),
        only=[members[k] for k in sorted(keys & members.keys())],
    )
    changed: set[str] = set()
    for issue in snap["issues"]:
        if issue["code"] == "parity_changed_during_scan":
            changed.add(issue["repo"])
        if issue["code"] == "parity_no_repositories" and not keys:
            continue
        # Only known, unrelated physical state is advisory. New or
        # unreadable states must never silently admit a close.
        if issue["code"] in {
            "parity_ahead",
            "parity_behind",
            "parity_stash",
            "parity_unowned_dirty",
            "parity_branch_leftover",
            "parity_worktree_leftover",
            "parity_patch_unavailable",
        }:
            warnings.append(issue)
        else:
            issues.append(issue)
    for repo in snap["repos"]:
        name = repo["repo"]
        # What kept the scan from finding the line is an issue already.
        if (
            name in changed
            or repo["line_source"] == "unknown"
            or any(issue["code"] == "parity_line_missing" for issue in repo["issues"])
        ):
            continue
        sources = scope.get(name, [])
        if not sources and (
            item.get("checkout", "root") != "root" or item.get("branch")
        ):
            if not item.get("branch") or len(keys) != 1:
                issues.append(_issue("parity_scope_unknown", name, files, inspect_item))
                continue
            checkout = repo["path"] if item.get("checkout") == "root" else ""
            sources = [
                {"checkout": checkout, "branch": str(item["branch"]), "commit": ""}
            ]
        # Proof and publication must refer to the same selection, even if a
        # landing was recorded or retired between the two observations.
        if (
            chosen is not None
            and name in held
            and name not in named
            and (
                (name in chosen) != (name in fixed)
                or (name in fixed and given.get(name) != fixed[name])
            )
        ):
            moved = "The work in another folder changed. Check again."
            retry = parity.topic_retry(root)
            row = _issue("parity_changed_during_scan", name, [], retry)
            issues.append({**row, "message": moved})
            continue
        try:
            _member_issues(
                snap,
                repo,
                held.get(name),
                sources,
                history.get(name, landings.Records()),
                files=files,
                given=given,
                named=name in named,
                fixed=fixed.get(name, ""),
                starts=(starts or {}).get(name, ()),
                there=said.there.get(name, ()),
                ended=said.ended.get(name, ()),
                other_items=said.others.get(name, Others()),
                elsewhere=elsewhere,
                saved_tree=said.handed_in.get(name),
                again=said.again,
                can_publish=can_publish and repo["line_source"] != "approved",
                escape=escape,
                by_commit=by_commit,
                issues=issues,
                warnings=warnings,
            )
        except UnclearSource as exc:
            issues.append(
                {**_issue(exc.code, name, [], inspect_item), "message": exc.why}
            )
        except HarnessError, OSError, UnicodeError, ValueError:
            issues.append(scan_failure(name))
    mandatory = any(parity.is_config_error(i["code"]) for i in issues)
    uncertain = any(
        i["code"]
        not in {"parity_item_dirty", "parity_item_unpublished", "parity_ahead"}
        for i in issues
    )
    return {
        "ok": not issues or (not snap["enforce"] and not uncertain),
        "enforce": snap["enforce"],
        "issues": issues,
        "warnings": warnings,
        "commits": {
            **given,
            **{k: r for k, r in fixed.items() if k not in named},
        },
        "repos": sorted(keys),
        "mandatory": mandatory,
        "work_elsewhere": list(dict.fromkeys(elsewhere)),
    }
