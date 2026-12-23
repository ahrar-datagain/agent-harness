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

from harness_core import landings, parity, paths, radar, receipts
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
    why: Literal["published", "gone"]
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


def bind(workspace: Path, files: Sequence[str], prior: Scope | None = None) -> Scope:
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
        record = next(
            (wt for wt in parity.worktrees(main) if wt["worktree"] == str(repo)), None
        )
        if record is None:
            raise HarnessError("parity_scope_unknown", detail={"repo": name})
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


@dataclass(frozen=True)
class _Result:
    commit: str
    source: _Folder | None = None


def _predates_item(repo: Path, row: landings.Landing, item: Mapping[str, Any]) -> bool:
    """A reused branch name cannot give this item another item's earlier result."""
    when = parity.read(
        repo, "show", "-s", "--no-show-signature", "--format=%ct", row.commit, "--"
    )
    return int(when) < int(item.get("created_at", 0))


def _landing(
    repo: Path,
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    item: Mapping[str, Any],
) -> landings.Landing | None:
    """An item ID survives a renamed or removed checkout. A reused name does not."""
    if item.get("status") == "submitted":
        # A submission with no commit cannot revive an earlier landing.
        return None
    own = [r for r in records.landed if r.work_id]
    if own:
        return _applied(repo, own)
    # A name alone cannot settle which of several folders did the work.
    if len(sources) != 1:
        return None
    source = sources[0]
    name = source["branch"] or source["checkout"]
    found = list(records.of([name]))
    if len({r.source_oid for r in found}) != 1:
        return None
    row = _applied(repo, found)
    if not row or _predates_item(repo, row, item):
        return None
    if row.checkout and row.checkout != source["checkout"]:
        return None
    if branch := source["branch"]:
        current = parity.branch_identity(repo, branch) if row.identity else ""
        if current:
            if current != row.identity:
                return None
        else:
            # Git timestamps tie to the second. Without an identity, never
            # let a name alone supersede a different tip still in this clone.
            refs, _ = parity.ref_inventory(repo)
            if refs.get("refs/heads/" + branch, row.source_oid) != row.source_oid:
                return None
    return row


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
) -> _Result | None:
    """Find a recorded result. Certification alone chooses the destination."""
    pins = {s["commit"] for s in sources if s["commit"]}
    if len(pins) > 1:
        raise HarnessError("parity_scope_unknown")
    pin = next(iter(pins), "")
    row = (
        _applied(repo, [r for r in records.landed if r.source_oid == pin])
        if pin
        else _landing(repo, sources, records, item)
    )
    if row:
        return _Result(row.commit)
    if not pin:
        return None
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
                return _Result(release)
    return _Result(pin)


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
    """The commits to judge in addition to those explicitly named.

    A hand-in or landing fixes the result. Otherwise only a folder
    with changes of its own can speak for another checkout.
    """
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
            choice = _choose(
                root,
                part,
                scope[key],
                item,
                here=ws / part.repo.relative_to(root),
                records=history.get(key, landings.Records()),
            )
            if choice and choice.commit:
                chosen[key] = choice.commit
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


def _bases(repo: Path, tips: Sequence[str]) -> list[str]:
    """All best common ancestors of all tips, including independent merges."""
    return (
        parity.read(repo, "merge-base", "--all", "--octopus", *tips, missing=True)
        .decode("ascii")
        .splitlines()
    )


def _work_since(
    repo: Path, tips: set[str], files: set[str], since: int
) -> tuple[set[str], set[str]]:
    """Tips with work on these paths, and those whose only changes look too old.

    Stop at shared ancestors. A date cutoff in Git can hide a newer parent
    behind a backdated child. Even a child we don't credit must pass on all
    the bits naming the tips that reach it.
    """
    starts = sorted(tips)
    bases = _bases(repo, starts)
    raw = parity.read(
        repo,
        "log",
        "--stdin",
        "--topo-order",
        "--no-show-signature",
        "--format=%x00%H %ct %P",
        "--name-only",
        "--no-renames",
        "--no-ext-diff",
        "--ignore-submodules=none",
        "--diff-merges=first-parent",
        "-z",
        data=lines([*starts, *("^" + base for base in bases)]),
    )
    bits = {tip: 1 << n for n, tip in enumerate(starts)}
    reaches = dict(bits)
    recent = earlier = 0
    for entry in raw.removeprefix(b"\0").split(b"\0\0"):
        if not entry:
            continue
        header, _, changed = entry.partition(b"\0")
        commit, stamp, *parents = header.decode("ascii").split()
        mask = reaches.pop(commit, 0)
        if not mask:
            raise HarnessError("parity_scan_failed")
        for parent in parents:
            reaches[parent] = reaches.get(parent, 0) | mask
        if any(
            _matches(files, os.fsdecode(p))
            for p in changed.removeprefix(b"\n").split(b"\0")
            if p
        ):
            if int(stamp) >= since:
                recent |= mask
            else:
                earlier |= mask
    return (
        {tip for tip, bit in bits.items() if recent & bit},
        {tip for tip, bit in bits.items() if (earlier & ~recent) & bit},
    )


def _branch(here: Path) -> str:
    branch = parity.read(here, "symbolic-ref", "-q", "HEAD", missing=True)
    return os.fsdecode(branch).strip().removeprefix("refs/heads/")


def _choose(
    root: Path,
    member: Part,
    sources: Sequence[dict[str, str]],
    item: Mapping[str, Any],
    *,
    here: Path,
    records: landings.Records | None = None,
    initial: parity.RefState | None = None,
    offering: tuple[str, str] | None = None,
    flags: Sequence[str] = (),
    dirty: Collection[str] = (),
) -> _Result | None:
    """One answer for proof, review, landing and the final publication check.

    An explicit new submission chooses a folder. Check it against the others
    before it is allowed to supersede the previous submission.
    """
    repo, key = member.repo, member.key
    if records is not None:
        try:
            result = _fixed(repo, sources, records, item)
        except landings.SeveralResults as exc:
            inspect = shlex.join(
                ["git", "-C", str(repo), "log", "--no-walk", *exc.commits]
            )
            raise UnclearSource(
                key,
                f"item_source_unclear: {key}. No single landing can be identified for "
                f"{exc.landing.source_oid[:12]}. Review the results with `{inspect}`.",
            ) from exc
        if result:
            return result
    locations = {(s["checkout"], s["branch"]) for s in sources}
    if offering:
        locations.add(offering)
        if len(locations) == 1:
            return None
    elif len(locations) == 1:
        folder, branch = next(iter(locations))
        if folder == str(here) and branch == _branch(here):
            # The live checkout includes uncommitted changes too.
            return None

    first = initial or parity.read_refs(repo)
    refs = first.refs
    live = {t["worktree"]: t for t in first.trees}
    # An item opened at the root can be closed directly in a linked folder
    # without a verify there. Include the caller's work in that case too.
    if (
        not offering
        and here != repo
        and str(here) in live
        and any(path == str(repo) for path, _ in locations)
    ):
        locations.add(
            (str(here), live[str(here)].get("branch", "").removeprefix("refs/heads/"))
        )
    occupied = {t["branch"]: t["worktree"] for t in live.values() if t.get("branch")}
    folders: list[_Folder] = []
    missing: list[_Folder] = []
    for folder, branch in sorted(locations):
        place = live.get(folder)
        tip = (
            refs.get("refs/heads/" + branch)
            if branch
            else place.get("HEAD")
            if place and not place.get("branch")
            else None
        )
        if tip:
            actual = occupied.get("refs/heads/" + branch)
            folders.append(
                _Folder(actual or folder, branch, tip, not branch or bool(actual))
            )
        else:
            missing.append(_Folder(folder, branch, ""))
    # A missing source never becomes the root just because somebody verified there.
    if missing and not offering:
        return _Result("", source=missing[0])
    tips = {f.commit for f in folders}
    # A hand-in can outlive the folder and branch it came from. Include
    # that commit in the same walk before letting a retry replace it.
    lost = {(f.checkout, f.branch) for f in missing}
    prior = next(
        (
            s["commit"]
            for s in sources
            if s["commit"] and (s["checkout"], s["branch"]) in lost
        ),
        "",
    )
    if prior:
        tips.add(prior)
    # With one distinct tip there is no competing commit to choose between.
    # A hand-in can still be in the wrong folder if the other one is dirty.
    earlier: set[str] = set()
    own: set[str] = set() if offering else tips
    if len(tips) > 1:
        own, earlier = _work_since(
            repo, tips, set(member.paths), int(item.get("created_at", 0))
        )
    active = [
        f for f in folders if f.commit in own or (f.checked_out and f.checkout in dirty)
    ]
    # A clock behind on a whole branch requires a hand-in. An old edit
    # alone cannot replace another folder's work made since the item began.
    if not active and prior not in own:
        active = [f for f in folders if f.commit in earlier]
    if offering and not active and (prior in own or prior in earlier):
        show = shlex.join(["git", "-C", str(repo), "show", "--stat", prior])
        raise UnclearSource(
            key,
            f"item_source_unclear: {key}. The earlier hand-in at {prior} is missing "
            f"from this folder and its branch is gone. Inspect it with `{show}` "
            "and restore the source before submitting again.",
        )
    if offering and (
        not active or any((f.checkout, f.branch) == offering for f in active)
    ):
        return None
    if not active:
        return _Result("")
    if offering or earlier or len(own) > 1:
        choices = " ".join(
            f"{f.branch or 'detached'} in {f.checkout!r} (`{f.submit(str(item['id']), root, repo, flags)}`)."
            for f in active
        )
        why = (
            "This folder has no change of its own to the item's files dated since it began."
            if offering
            else "Some changes to the item's files are dated before it began. Check the commit dates and the work."
            if earlier
            else "Several folders have their own changes to the item's files."
        )
        raise UnclearSource(
            key,
            f"item_source_unclear: {key}. {why} Hand in from the right one. {choices}",
        )
    found = active[0]
    return _Result(found.commit, source=found)


def check_submission(
    config: paths.HarnessPaths, ws: Path, item: Mapping[str, Any], flags: Sequence[str]
) -> Scope:
    """Check the offering folders. Keep their branches for comparison after land-check."""
    checked: Scope = {}
    if not item["files"] or not item.get("scope"):
        return checked
    root = radar.canonical_workspace(ws)
    scope, _ = read_scope(root, item["scope"])
    pending: dict[str, tuple[Part, Path, str]] = {}
    for key, part in owners(root, item["files"]).items():
        if not key or key not in scope:
            continue
        here = ws / part.repo.relative_to(root)
        if not os.path.lexists(here / ".git"):
            continue
        branch = _branch(here)
        add_source(checked, key, str(here), branch)
        if any((s["checkout"], s["branch"]) != (str(here), branch) for s in scope[key]):
            pending[key] = (part, here, branch)
    if not pending:
        return checked
    snap = parity.unit_snapshot(
        config,
        ws,
        unit=parity.UnitRefs(item={**item, "scope": scope}, checkout=ws),
        only=[part.repo for part, _, _ in pending.values()],
    )
    if not snap["complete"] or len(snap["repos"]) != len(pending):
        raise HarnessError("parity_scan_failed")
    for repo in snap["repos"]:
        key = repo["repo"]
        part, here, branch = pending[key]
        inside = part.repo.relative_to(root).as_posix()
        prefix = "" if inside == "." else inside + "/"
        files = set(part.paths)
        dirty = {
            e["checkout"]
            for e in repo["dirty"]
            if _matches(files, e["path"].removeprefix(prefix))
        }
        _choose(
            root,
            part,
            scope[key],
            item,
            here=here,
            offering=(str(here), branch),
            flags=flags,
            dirty=dirty,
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


def _changed(repo: Path, bases: Sequence[str], tip: str) -> set[str]:
    """Union the changed Git entries against every base in one diff-tree call.

    Each input line names a commit and the parent to compare it to. With
    renames off, the names include both sides, in either direction.
    """
    pairs = [f"{base} {tip}" for base in bases if base != tip]
    if not pairs:
        return set()
    changed = parity.read(
        repo,
        "diff-tree",
        "--stdin",
        "-r",
        "--no-commit-id",
        "--no-ext-diff",
        "--no-renames",
        "--ignore-submodules=none",
        "--name-only",
        "-z",
        data=lines(pairs),
    )
    return {os.fsdecode(f) for f in changed.split(b"\0") if f}


def _different(repo: Path, left: str, right: str, files: set[str]) -> bool:
    return any(_matches(files, f) for f in _changed(repo, [left], right))


def _source(
    repo: Row, here: str, sources: Sequence[dict[str, str]]
) -> tuple[str, str, str]:
    """Display location for a fixed result, or the live checkout if none was chosen."""
    root = repo["path"]
    source = sources[0] if sources else {}
    branch, folder = source.get("branch", ""), source.get("checkout", here)
    if branch and branch != repo["branch"]:
        row = next((b for b in repo["branches"] if b["branch"] == branch), None)
        return branch, (row and row["path"]) or folder, (row and row["oid"]) or ""
    if folder == root and here != root:
        folder = here
    if folder == root or not folder:
        return branch or "HEAD", root, repo["head_oid"] or ""
    linked = next((t for t in repo["worktrees"] if t["path"] == folder), None)
    return branch or "detached source", folder, (linked and linked["oid"]) or ""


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
            "message": "Commit the item's own edits or hand in from the folder with your work.",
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
    fixed: _Result | None,
    origin: _Folder | None,
    wid: str,
    selected: str,
    named: bool,
    saved_tree: str,
    can_publish: bool,
    escape: str,
    by_commit: str,
    issues: list[Row],
    warnings: list[Row],
) -> None:
    name = repo["repo"]
    root = Path(repo["path"])
    line, head = repo["line_oid"], repo["head_oid"]
    label = repo["line"] or "the unpublished line"
    files = set(owner.paths if owner else ())
    here = parity.own_checkout(snap, repo)
    if origin:
        branch, folder, live = origin.branch, origin.checkout, origin.commit
    else:
        branch, folder, live = _source(repo, here, sources)
    look = shlex.join(
        [
            "git",
            "-C",
            str(root),
            "log",
            "-1",
            "--format=%H",
            line or "HEAD",
            "--",
            *sorted(files),
        ]
    )

    def issue(code: str, message: str, command: str = look) -> Row:
        if (
            code in {"parity_ahead", "parity_item_unpublished"}
            and origin
            and origin.commit
        ):
            message += (
                f" Hand in from the folder with the work, {branch} in {folder!r}."
            )
            command = origin.submit(wid, Path(snap["canonical_workspace"]), root)
        return {**_issue(code, name, [], command), "message": message}

    if (
        not head
        or not head.strip("0")
        or (not line and repo["line_source"] != "line_unpublished")
    ):
        issues.append(
            issue(
                "parity_line_missing",
                "The checkout or its destination is unreadable.",
                parity.topic_retry(snap["workspace"]),
            )
        )
        return
    if origin and origin.commit:
        if branch:
            observed = next(
                (b["oid"] for b in repo["branches"] if b["branch"] == branch), None
            )
        elif folder == str(root):
            observed = head
        else:
            observed = next(
                (t["oid"] for t in repo["worktrees"] if t["path"] == folder), None
            )
        if observed != origin.commit:
            issues.append(
                issue(
                    "parity_changed_during_scan",
                    "The source moved. Check again.",
                    parity.topic_retry(snap["workspace"]),
                )
            )
            return
    if not fixed:
        inside = root.relative_to(snap["canonical_workspace"]).as_posix()
        prefix = "" if inside == "." else inside + "/"
        issues.extend(
            _dirty(
                repo,
                prefix,
                owner,
                {str(root), here, folder, *(s["checkout"] for s in sources)},
            )
        )
    if live and (folder != str(root) or branch not in (repo["branch"], "HEAD")):
        warnings.append(
            {
                **issue(
                    "parity_source_retained",
                    "Source retained. Review with checkout-audit.",
                ),
                "paths": [branch],
                "count": 1,
            }
        )
    source = fixed.commit if fixed else live
    requested = selected or source
    alternatives = records.became(source) if source else []
    trees: dict[str, str] = {}
    held = parity.reached(
        root,
        line or head,
        {ref for ref in (source, requested, *alternatives) if ref},
        trees=trees,
    )
    if not line:
        held.clear()
    if not source or source not in trees:
        if saved_tree and trees.get(selected) == saved_tree:
            source = selected
        else:
            issues.append(
                issue(
                    "parity_source_unknown",
                    f"Could not recover {branch!r}, its landing or a matching hand-in tree. Restore the source or close unverified with a reason.",
                    escape or look,
                )
            )
            return

    # A hand-in can include a helper, a renamed file or a later test that
    # was never listed on the item. Use the same scope for both comparisons.
    carried = source in held or not held.isdisjoint(alternatives)
    untouched = False
    if line and not carried and files:
        bases = _bases(root, [line, source])
        if not bases:
            issues.append(
                issue(
                    "parity_base_unknown",
                    f"Git found no common ancestor here for {source} and {label} ({line}). "
                    "Restore the missing history and retry. If the histories are unrelated, "
                    "the item can only be closed without verification and with a reason.",
                    escape
                    or shlex.join(
                        ["git", "-C", str(root), "rev-parse", "--is-shallow-repository"]
                    ),
                )
            )
            return
        brought = _changed(root, bases, source)
        untouched = not fixed and not any(_matches(files, path) for path in brought)
        if not untouched:
            files |= brought
    if (
        named
        and selected != source
        and selected not in alternatives
        and not (untouched and selected in held)
    ):
        # A passing run on an older tree does not show that the commit
        # includes this work. A rewrite must carry all the paths above.
        if source not in parity.reached(root, selected, [source]) and (
            selected in parity.reached(root, source, [selected])
            or _different(root, source, selected, files)
        ):
            issues.append(
                issue(
                    "parity_item_unpublished",
                    f"{selected} does not carry {branch} {source}.",
                    shlex.join(
                        [
                            "git",
                            "-C",
                            str(root),
                            "diff",
                            selected,
                            source,
                            "--",
                            *sorted(files),
                        ]
                    ),
                )
            )
            return
    if (
        not named
        and not fixed
        and selected
        and here == folder
        and live
        and selected != live
        and branch == cast(Row, repo["here"] or {}).get("branch")
    ):
        issues.append(
            issue(
                "parity_changed_during_scan",
                "The checkout moved. Check again.",
                parity.topic_retry(snap["workspace"]),
            )
        )
        return
    commit = selected if named else source
    published = commit in held or not held.isdisjoint(records.became(commit))
    if line and published:
        if _different(root, commit, line, files):
            warnings.append(
                issue(
                    "parity_item_changed_since",
                    f"{commit} was published. The item's files changed again on {label}.",
                )
            )
    elif untouched and not named:
        warnings.append(
            issue(
                "parity_item_unchanged",
                f"The local commits in {branch} have no change of their own to the item's files.",
            )
        )
    elif not line or _different(root, commit, line, files):
        if (
            commit == head
            and repo["ahead"]
            and not repo["behind"]
            and repo.get("push_command")
        ):
            # Owning the item is not evidence that a later HEAD is ours.
            # Only recommend pushing a result identified by the hand-in or landing.
            identified = repo["ahead"] == 1 and (
                (fixed and fixed.commit == commit)
                or (named and repo["line_source"] == "landed_on")
            )
            follow = (
                repo["push_command"]
                if can_publish and identified
                else shlex.join(["git", "-C", str(root), "show", "--stat", commit])
            )
            ask = (
                ""
                if can_publish and identified
                else " Ask the lead to publish this result."
            )
            issues.append(
                {
                    **issue(
                        "parity_ahead",
                        f"{branch} {commit} landed here, not pushed yet. As of the last fetch or push, {label} does not contain it."
                        + ask,
                        follow,
                    ),
                    "commit": commit,
                }
            )
        else:
            recovery = ""
            if fixed and not named and by_commit:
                recovery = by_commit + " " + shlex.quote("--repo=" + name)
            issues.append(
                issue(
                    "parity_item_unpublished",
                    f"As of the last fetch or push, {label} does not contain {branch} {commit}. "
                    + (
                        "If it was squashed, name the published commit. If a later fix was replayed, hand in the fixed source again. Otherwise ask the lead to publish the result."
                        if recovery
                        else "Ask the lead to publish this result."
                    ),
                    recovery
                    or shlex.join(["git", "-C", str(root), "show", "--stat", commit]),
                )
            )
    refs = ["HEAD"] + ([repo["line"]] if line else [])
    if parity.read(root, "rev-parse", *refs).decode().splitlines() != [head] + (
        [line] if line else []
    ):
        issues.append(
            issue(
                "parity_changed_during_scan",
                "The root or cached line moved. Check again.",
                parity.topic_retry(snap["workspace"]),
            )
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
    # With no files, the initial binding lists every checkout. It says
    # nothing about ownership. An explicit landing still names its result.
    keys = {*held, *scope, *lost} if files else set(landed)
    for name in sorted(keys - members.keys()):
        issues.append(_issue("parity_scope_unknown", name, files, inspect_item))
    history = _history(config, root, keys, item)
    fixed: dict[str, _Result] = {}
    unresolved: dict[str, _Folder] = {}
    initial: dict[Path, parity.RefState] = {}
    for name in scope.keys() & held.keys():
        try:
            part = held[name]
            parity.checked_checkout(part.repo, main=part.repo)
            initial[part.repo] = parity.read_refs(part.repo)
            result = _choose(
                root,
                part,
                scope[name],
                item,
                here=workspace / part.repo.relative_to(root),
                records=history.get(name, landings.Records()),
                initial=initial[part.repo],
            )
        except UnclearSource as exc:
            issues.append(
                {**_issue(exc.code, name, [], inspect_item), "message": exc.why}
            )
            continue
        except HarnessError, OSError, ValueError:
            issues.append(scan_failure(name))
            continue
        if result:
            if result.commit:
                fixed[name] = result
            elif result.source:
                unresolved[name] = result.source
            else:
                warnings.append(
                    {
                        **_issue("parity_item_unchanged", name, [], ""),
                        "message": "No bound folder has its own change to the item's files since it started.",
                    }
                )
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
        if (
            name in changed
            or repo.get("line_source") == "no_remote"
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
            and name not in landed
            and (
                (name in chosen) != (name in fixed)
                or (name in fixed and (commits or {}).get(name) != fixed[name].commit)
            )
        ):
            issues.append(
                _issue("parity_changed_during_scan", name, [], parity.topic_retry(root))
            )
            continue
        choice = fixed.get(name)
        try:
            _member_issues(
                snap,
                repo,
                held.get(name),
                sources,
                history.get(name, landings.Records()),
                selected=(commits or {}).get(name, ""),
                named=name in landed,
                fixed=choice if choice and not choice.source else None,
                origin=choice.source if choice else unresolved.get(name),
                wid=str(item.get("id", "")),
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
            **{k: r.commit for k, r in fixed.items() if k not in landed},
        },
        "repos": sorted(keys),
        "mandatory": mandatory,
    }
