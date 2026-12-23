"""Bind work to its actual source checkouts and project shared readiness facts at close."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NamedTuple, cast

from harness_core import landings, merge_preview, parity, paths, radar, receipts
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines

type Row = dict[str, Any]
type Scope = dict[str, list[dict[str, str]]]


class WorkElsewhere(NamedTuple):
    """Work of the item that the judged commit is not shown to have.

    The close goes through and certifies nothing: the work is published, or nobody can
    say any more what it was. `repo` is the repository's key. `commit` and `branch` are
    empty where nobody knows them. A folder is not named, because this is stored.
    """

    repo: str
    why: Literal["published", "gone", "unpublished"]
    commit: str
    branch: str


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


def _held(ws: Path, key: str, repo: Path, commit: str, names: set[str]) -> Part:
    folders = {str(up) for name in names for up in PurePosixPath(name).parents} - {"."}
    return _split(
        ws, key, repo, commit, names, parity.submodules(repo, folders, commit)
    )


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


type StartHeads = dict[str, list[str]]


def bind(
    workspace: Path,
    files: Sequence[str],
    prior: Scope | None = None,
    *,
    starts: StartHeads | None = None,
) -> Scope:
    """Retain earlier sources across retries, verification and checkout changes."""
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
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    item: Mapping[str, Any],
) -> str:
    """Only a hand-in, its exact replacement or an applied landing for this item."""
    pins = {s["commit"] for s in sources if s["commit"]}
    if len(pins) > 1:
        raise HarnessError("parity_scope_unknown")
    pin = next(iter(pins), "")
    if pin:
        rows = [r for r in records.landed if r.source_oid == pin]
    elif item.get("status") == "submitted":
        # A dirty re-submission supersedes any previous result.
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
) -> dict[str, str]:
    """Supply recorded results only. Every other member is judged where called."""
    if not item.get("files") or not item.get("scope"):
        return {}
    root = radar.canonical_workspace(ws)
    scope, _ = read_scope(root, item["scope"])
    keys = scope.keys() - named.keys()
    if not keys:
        return {}
    history = _history(config, root, keys, item)
    chosen: dict[str, str] = {}
    for key, part in owners(root, item["files"]).items():
        if key in keys:
            fixed = _fixed(
                part.repo, scope[key], history.get(key, landings.Records()), item
            )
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
    def __init__(self, key: str, why: str) -> None:
        super().__init__("item_source_unclear", detail={"repo": key})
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


def _branch(here: Path) -> str:
    branch = parity.read(here, "symbolic-ref", "-q", "HEAD", missing=True)
    return os.fsdecode(branch).strip().removeprefix("refs/heads/")


def has_other_places(ws: Path, scope: Scope, live: Collection[str]) -> bool:
    root = radar.canonical_workspace(ws)
    for repo in parity.members(root):
        key = receipts.canonical_repo_key(repo, root)
        if key in live:
            here = ws / repo.relative_to(root)
            first = scope[key][0]
            if (
                len(scope[key]) > 1
                or first["checkout"] != str(here)
                or first["branch"] != _branch(here)
            ):
                return True
    return False


class _History:
    """Reachability between all named commits, in one walk above their common history."""

    def __init__(self, repo: Path, tips: set[str]) -> None:
        names = sorted(tips)
        self.bits = {name: 1 << n for n, name in enumerate(names)}
        self.names = names
        self.reach = dict(self.bits)
        self.parents: dict[str, list[str]] = {}
        if len(tips) < 2:
            return
        bottom = (
            parity.read(repo, "merge-base", "--all", "--octopus", *names, missing=True)
            .decode("ascii")
            .splitlines()
        )
        data = lines([*names, *("^" + b for b in bottom)])
        raw = parity.read(
            repo, "rev-list", "--parents", "--topo-order", "--stdin", data=data
        )
        for row in raw.decode("ascii").splitlines():
            commit, *parents = row.split()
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

    def bases(self, target: str, start: str) -> dict[str, list[str]]:
        """Maximal ancestors shared with the target or inherited at the start.

        For each source a common ancestor counts only when no child was
        already common. The start can replace an older base or join
        incomparable bases. Keep it alone for an already merged source,
        so we see a later revert in the target.
        """
        found: dict[str, list[str]] = {name: [] for name in self.names}
        common = self.bits[target] | self.bits.get(start, 0)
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
        if start:
            for other in self.names:
                if self.holds(target, other) and self.holds(other, start):
                    found[other] = [start]
        return found


@dataclass(frozen=True)
class _Answer:
    brings: bool = False
    conflict: bool = False
    unrelated: bool = False


class _Comparisons:
    """Would merging another place add anything to this tree? One isolated batch."""

    def __init__(
        self,
        repo: Path,
        ws: Path,
        files: set[str],
        targets: set[str],
        tips: set[str],
        starts: Sequence[str],
    ) -> None:
        self.trees: dict[str, str] = {}
        head = next(iter(targets))
        parity.reached(repo, head, tips | targets | set(starts), trees=self.trees)
        if not (targets | tips) <= self.trees.keys():
            raise HarnessError("parity_scan_failed")
        self.start = starts[0] if starts and starts[0] in self.trees else ""
        self.history = _History(repo, set(self.trees))
        self.files = files
        self.previews: dict[tuple[str, str], merge_preview.Preview] = {}
        queries: list[merge_preview.Merge] = []
        for target in sorted(targets):
            bases = self.history.bases(target, self.start)
            if self.start and self.start != target:
                # The start itself can be unpublished. It cannot be its own comparison base.
                bases[self.start] = self.history.bases(target, "")[self.start]
            for tip in sorted(tips - {target}):
                if not bases[tip]:
                    continue
                queries.append(
                    merge_preview.Merge(target, tip, tuple(sorted(bases[tip])))
                )
        for q, preview in zip(
            queries, merge_preview.compare(repo, queries, ws), strict=True
        ):
            if preview.error:
                raise HarnessError(
                    "parity_scan_failed", detail={"cause": preview.error}
                )
            self.previews[q.target, q.other] = preview

    def ask(self, target: str, other: str, *, whole: bool = False) -> _Answer:
        if target == other:
            return _Answer()
        preview = self.previews.get((target, other))
        if not preview:
            return _Answer(True, unrelated=True)
        if (
            not whole
            and not preview.base_conflict
            and not any(_matches(self.files, path) for path in preview.changes)
        ):
            return _Answer()
        return _Answer(
            preview.tree != self.trees[target],
            preview.base_conflict or bool(preview.conflicts),
        )

    def published(self, line: str, source: str, *, whole: bool) -> bool:
        return bool(line) and (
            self.history.holds(line, source)
            or not self.ask(line, source, whole=whole).brings
        )


def _same_entries(repo: Path, left: str, right: str, files: set[str]) -> bool:
    """Compare only listed paths for the untouched-start notice and pre-work guard."""
    if not left or not right:
        return False
    if left == right:
        return True
    raw = parity.read(
        repo,
        "diff",
        "--name-only",
        "--no-renames",
        "--no-ext-diff",
        "--ignore-submodules=none",
        "-z",
        left,
        right,
        "--",
    )
    return not any(_matches(files, os.fsdecode(p)) for p in raw.split(b"\0") if p)


def check_submission(
    config: paths.HarnessPaths,
    ws: Path,
    item: Mapping[str, Any],
    flags: Sequence[str],
    starts: StartHeads,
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
        start = starts.get(key, [])
        files = set(part.paths)
        if start and not _same_entries(part.repo, start[0], offer.commit, files):
            continue
        prefix = (
            "" if root == part.repo else part.repo.relative_to(root).as_posix() + "/"
        )
        dirty = {
            e["checkout"]
            for e in repo["dirty"]
            if _matches(files, e["path"].removeprefix(prefix))
        }
        if str(here) in dirty:
            continue
        pin = next((s["commit"] for s in scope[key] if s["commit"]), "")
        tips = {p.commit for p in places if p.commit}
        if pin:
            tips.add(pin)
        check = _Comparisons(part.repo, root, files, {offer.commit}, tips, start)
        conflicts = [
            f
            for f in places[1:]
            if (f.checked_out and f.checkout in dirty)
            or (f.commit and check.ask(offer.commit, f.commit).brings)
        ]
        if conflicts:
            choices = " ".join(
                f"{f.branch or 'detached'} in {f.checkout!r} (`{f.submit(str(item['id']), root, part.repo, flags)}`)."
                for f in conflicts
            )
            raise UnclearSource(
                key,
                f"item_source_unclear: {key}. The offered {offer.commit} in {str(here)!r} would leave work elsewhere. Hand in from the right folder. {choices}",
            )
        if pin and check.ask(offer.commit, pin, whole=True).brings:
            show = shlex.join(["git", "-C", str(part.repo), "show", "--stat", pin])
            raise UnclearSource(
                key,
                f"item_source_unclear: {key}. The earlier hand-in at {pin} is missing from this folder. Inspect it with `{show}` and restore the source before submitting again.",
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


def scan_changed(repo: str, retry: str) -> Row:
    return {
        **_issue("parity_changed_during_scan", repo, [], retry),
        "message": "The work in another folder changed. Check again.",
    }


def _edited(checkout: Path, pointer: str, part: Part) -> bool:
    """Whether a submodule is changed for this item, and not only by somebody else's edit.

    Git shows both alike in the repository above.
    """
    ways = ("diff-files", "--raw", "-z", "--ignore-submodules=dirty", "--", pointer)
    if parity.read(checkout, "--literal-pathspecs", *ways):
        return True
    inside = checkout / pointer
    for path, code in parity.dirty_entries(inside):
        below = part.pointers.get(path)
        if below and code == " M" and not _edited(inside, path, below):
            continue
        if _matches(set(part.paths), path):
            return True
    return False


def _dirty(repo: Row, prefix: str, owner: Part | None, folders: set[str]) -> list[Row]:
    files = set(owner.paths if owner else ())
    pointers = owner.pointers if owner else {}
    dirty: dict[str, list[str]] = {}
    for entry in repo["dirty"]:
        path = entry["path"].removeprefix(prefix)
        if entry["checkout"] not in folders or not _matches(files, path):
            continue
        part = pointers.get(path)
        if (
            part
            and entry["code"] == " M"
            and not _edited(Path(entry["checkout"]), path, part)
        ):
            continue
        dirty.setdefault(entry["checkout"], []).append(entry["path"])
    return [
        {
            **_issue(
                "parity_item_dirty",
                repo["repo"],
                changed,
                shlex.join(
                    ["git", "-C", folder, "status", "--short", "--untracked-files=all"]
                ),
            ),
            "checkout": folder,
        }
        for folder, changed in dirty.items()
    ]


def _member_issues(
    snap: Row,
    repo: Row,
    owner: Part | None,
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    *,
    fixed: str,
    starts: Sequence[str],
    selected: str,
    named: bool,
    saved_tree: str,
    can_publish: bool,
    escape: str,
    by_commit: str,
    issues: list[Row],
    warnings: list[Row],
    elsewhere: list[WorkElsewhere],
) -> None:
    name = repo["repo"]
    root = Path(repo["path"])
    here = parity.own_checkout(snap, repo)
    places = _places(repo, here, sources)
    current = places[0]
    line = repo["line_oid"] or ""
    label = repo["line"] or "the unpublished line"
    files = set(owner.paths if owner else ())
    judged = selected or fixed or current.commit
    retry = parity.topic_retry(snap["workspace"])

    def report(
        code: str, message: str, command: str = "", *, warn: bool = False
    ) -> None:
        row = {**_issue(code, name, [], command or retry), "message": message}
        (warnings if warn else issues).append(row)

    def close_at(commit: str) -> str:
        if not by_commit:
            return retry
        return (
            by_commit.replace("--sha <commit>", f"--sha {commit}", 1)
            + " "
            + shlex.quote("--repo=" + name)
        )

    if not judged.strip("0") or (
        not line and repo["line_source"] not in {"no_remote", "line_unpublished"}
    ):
        report("parity_line_missing", "The checkout or its destination is unreadable.")
        return
    if not fixed and not named and selected and selected != current.commit:
        report("parity_changed_during_scan", "The checkout moved. Check again.")
        return

    tips = {p.commit for p in places if p.commit.strip("0")}
    if fixed:
        tips.add(fixed)
    tips.add(judged)
    if named and fixed and saved_tree:
        trees: dict[str, str] = {}
        parity.reached(root, judged, [fixed], trees=trees)
        if fixed not in trees and trees.get(judged) == saved_tree:
            tips.discard(fixed)
            fixed = judged
    checks = _Comparisons(
        root,
        Path(snap["canonical_workspace"]),
        files,
        {judged, line} - {""},
        tips,
        starts,
    )
    start = checks.start
    as_at_start = _same_entries(root, start, judged, files)
    chosen = bool(fixed or named)
    about = f"Judging {judged} for {name}."
    if not chosen:
        about = f"Judging {current.branch or 'detached HEAD'} {judged} in {here!r}."
    inside = root.relative_to(snap["canonical_workspace"]).as_posix()
    prefix = "" if inside == "." else inside + "/"
    dirty = _dirty(repo, prefix, owner, {p.checkout for p in places if p.checked_out})
    if as_at_start and (chosen or all(e["checkout"] != here for e in dirty)):
        report(
            "parity_item_unchanged",
            f"{name} has the same item files as at the start ({start}).",
            warn=True,
        )

    def conflict(left: str, right: str, answer: _Answer) -> str:
        if answer.unrelated:
            return f" Git found no common ancestor here for {left} and {right}."
        if answer.conflict:
            return f" Git could not merge {left} and {right} or their bases."
        return ""

    def on_line(commit: str) -> bool:
        return bool(line) and (
            checks.published(line, commit, whole=True)
            or any(checks.history.holds(line, c) for c in records.became(commit))
        )

    def advice(commit: str) -> tuple[str, str]:
        if not line and repo["line_source"] == "no_remote":
            return "Name that local commit.", close_at(commit)
        if checks.history.holds(line, commit):
            return "Name that published commit.", close_at(commit)
        return f"Have the lead publish {commit} on {label}, then name it.", close_at(
            commit
        )

    for entry in dirty:
        folder = entry.pop("checkout")
        entry["message"] = (
            f"{about} Uncommitted edits in {folder!r} may belong to another writer."
        )
        if chosen:
            entry["code"] = "parity_work_elsewhere"
            entry["message"] += " They are outside this close."
            warnings.append(entry)
        else:
            if folder != here:
                how, command = advice(judged)
                entry["message"] += " " + how
                entry["next_command"] = command
            issues.append(entry)

    for place in places:
        other = place.commit
        if place == current and not chosen:
            continue
        location = f"{place.branch or 'detached HEAD'} in {place.checkout!r}"
        if not other:
            if not chosen:
                elsewhere.append(WorkElsewhere(name, "gone", "", place.branch))
            else:
                report(
                    "parity_source_retained",
                    f"{about} The former source {location} is gone.",
                    warn=True,
                )
            continue
        if (
            other == judged
            or other == fixed
            or (
                starts
                and other == starts[-1]
                and not checks.history.holds(other, judged)
            )
        ):
            continue
        answer = checks.ask(judged, other)
        if not answer.brings:
            continue
        message = (
            f"{about} {location} at {other} brings changes outside this result."
            + conflict(judged, other, answer)
        )
        if fixed or (
            named and not as_at_start and not checks.history.holds(start, judged)
        ):
            report("parity_work_elsewhere", message, warn=True)
        elif not named and on_line(other):
            elsewhere.append(WorkElsewhere(name, "published", other, place.branch))
        else:
            if not named and not as_at_start and checks.history.holds(line, judged):
                report(
                    "parity_item_unpublished",
                    message + " To close only the published commit, name it.",
                    close_at(judged),
                )
                continue
            how, command = advice(other)
            if named:
                if (
                    line
                    and line != judged
                    and not checks.history.holds(start, line)
                    and not _same_entries(root, start, line, files)
                ):
                    how += f" If those changes belong to someone else, name the current line with `{close_at(line)}`."
                elif escape:
                    how += f" If the work was abandoned, close unverified with a reason using `{escape}`."
            report("parity_item_unpublished", message + " " + how, command)

    if fixed and named and fixed != judged and judged not in records.became(fixed):
        answer = checks.ask(judged, fixed, whole=True)
        if answer.brings or checks.history.holds(fixed, judged):
            how, command = advice(fixed)
            if answer.conflict and escape:
                how, command = (
                    "Resolve and hand in the result, or close unverified with a reason.",
                    escape,
                )
            report(
                "parity_item_unpublished",
                f"{about} It does not carry the hand-in {fixed}."
                + conflict(judged, fixed, answer)
                + " "
                + how,
                command,
            )
            return
    if repo["line_source"] == "no_remote":
        return
    held = checks.history.holds(line, judged)
    if held:
        if not _same_entries(root, judged, line, files):
            report(
                "parity_item_changed_since",
                f"{judged} was published. The item's files changed again on {label}.",
                warn=True,
            )
        return
    publication = checks.ask(line, judged, whole=bool(fixed)) if line else _Answer(True)
    if publication.unrelated:
        report(
            "parity_base_unknown",
            about
            + conflict(judged, line, publication)
            + " Restore the missing history and retry. If the histories are unrelated, close unverified with a reason.",
            escape,
        )
    elif not named and (not publication.brings or on_line(judged)):
        return
    elif (
        judged == repo["head_oid"]
        and repo["ahead"]
        and not repo["behind"]
        and repo.get("push_command")
    ):
        identified = repo["ahead"] == 1 and (
            bool(fixed) or (named and repo["line_source"] == "landed_on")
        )
        command = (
            repo["push_command"]
            if can_publish and identified
            else shlex.join(["git", "-C", str(root), "show", "--stat", judged])
        )
        ask = (
            ""
            if can_publish and identified
            else " Ask the lead to publish this result."
        )
        report(
            "parity_ahead",
            f"{about} As of the last fetch or push, {label} does not contain it."
            + conflict(line, judged, publication)
            + ask,
            command,
        )
        issues[-1]["commit"] = judged
    else:
        text = (
            f"{about} As of the last fetch or push, {label} does not contain it."
            + conflict(line, judged, publication)
        )
        if not named and by_commit:
            report(
                "parity_item_unpublished",
                text
                + " If it was squashed, name the published commit. Otherwise have the lead publish the result first.",
                by_commit + " " + shlex.quote("--repo=" + name),
            )
        else:
            report(
                "parity_item_unpublished",
                text + " Have the lead publish this result first.",
                close_at(judged),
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
    handed_in: Mapping[str, str] | None = None,
    can_publish: bool = False,
    escape: str = "",
    by_commit: str = "",
) -> Row:
    """Current item paths and reachability on the cached line. Never remove a source."""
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
    keys = {*held, *scope, *lost} if files else set(landed)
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
            result = _fixed(
                repo_path, scope[name], history.get(name, landings.Records()), item
            )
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
        if name in changed or any(
            issue["code"] == "parity_line_missing" for issue in repo["issues"]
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
            and name not in landed
            and (
                (name in chosen) != (name in fixed)
                or (name in fixed and (commits or {}).get(name) != fixed[name])
            )
        ):
            issues.append(scan_changed(name, parity.topic_retry(root)))
            continue
        try:
            _member_issues(
                snap,
                repo,
                held.get(name),
                sources,
                history.get(name, landings.Records()),
                selected=(commits or {}).get(name, ""),
                named=name in landed,
                fixed=fixed.get(name, ""),
                starts=(starts or {}).get(name, ()),
                elsewhere=elsewhere,
                saved_tree=(handed_in or {}).get(name, ""),
                can_publish=can_publish and repo["line_source"] != "approved",
                escape=escape,
                by_commit=by_commit,
                issues=issues,
                warnings=warnings,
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
            **dict(commits or {}),
            **{k: r for k, r in fixed.items() if k not in landed},
        },
        "repos": sorted(keys),
        "mandatory": mandatory,
        "work_elsewhere": elsewhere,
    }
