"""Bind work to its actual source checkouts and project shared readiness facts at close."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

from harness_core import landings, parity, paths, radar, receipts
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Scope = dict[str, list[dict[str, str]]]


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
    line: str = ""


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
    source = sources[0]
    name = source["branch"] or source["checkout"]
    found = list(records.of([name]))
    if len({r.source_oid for r in found}) != 1:
        return None
    row = _applied(repo, found) or found[0]
    if row.checkout and row.checkout != source["checkout"]:
        return None
    if row.branch and row.identity and row.branch == source["branch"]:
        current = parity.branch_identity(repo, row.branch)
        if current and current != row.identity:
            return None
    return row


def _applied(repo: Path, rows: Sequence[landings.Landing]) -> landings.Landing | None:
    """The first of these that the root holds, or the first where it holds none."""
    head = receipts.git_commit_id(repo)
    held = parity.reached(repo, head, {r.commit for r in rows}) if head else set[str]()
    return next((r for r in rows if r.commit in held), rows[0] if rows else None)


def _fixed(
    repo: Path,
    key: str,
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    item: Mapping[str, Any],
) -> _Result | None:
    """Find the result of the latest hand-in, including a replay on another base."""
    pins = {s["commit"] for s in sources if s["commit"]}
    if len(pins) > 1:
        raise HarnessError("parity_scope_unknown")
    pin = next(iter(pins), "")
    row = (
        _applied(repo, [r for r in records.landed if r.source_oid == pin])
        if pin
        else _landing(repo, sources, records, item)
    )
    if not pin and not row:
        return None
    source = row.source_oid if row else pin
    replacements = records.became(source)
    if replacements:
        # A landing is written before the root moves. A combined release
        # can count only on the line it was actually published on.
        pairs = [p for p in records.known if p.source_oid == source]
        target = item.get("landed_on", {}).get(key) or next(
            (p.line for p in pairs if p.line), ""
        )
        line = parity.REMOTE + target.removeprefix(parity.REMOTE) if target else ""
        if line:
            refs, _ = parity.ref_inventory(repo)
            if line in refs:
                held = parity.reached(repo, refs[line], replacements)
                for commit in replacements:
                    if commit in held:
                        return _Result(commit, line)
        if row:
            head = receipts.git_commit_id(repo)
            if head and row.commit in parity.reached(repo, head, [row.commit]):
                return _Result(row.commit, line)
    if not pin:
        return None
    own_line = next(
        (r.line for r in records.landed if r.commit == pin and r.work_id and r.line),
        "",
    )
    return _Result(pin, own_line)


def results(
    config: paths.HarnessPaths,
    ws: Path,
    item: Mapping[str, Any],
    named: Mapping[str, str],
) -> dict[str, str]:
    """The commits to judge in addition to those explicitly named.

    A member with no fixed result is judged as it lies. In particular,
    verification alone never identifies the commit that was handed in.
    """
    if not item.get("files") or not item.get("scope"):
        return {}
    root = radar.canonical_workspace(ws)
    scope, _ = read_scope(root, item["scope"])
    keys = scope.keys() - named.keys()
    if not keys:
        return {}
    with radar.open_db(config, root) as db:
        history = landings.read(db, sorted(keys)) if db is not None else {}
    chosen: dict[str, str] = {}
    for repo in parity.members(root):
        key = receipts.canonical_repo_key(repo, root)
        if key in keys:
            fixed = _fixed(
                repo,
                key,
                scope[key],
                history.get(key, landings.Records()).for_item(str(item.get("id", ""))),
                item,
            )
            if fixed:
                chosen[key] = fixed.commit
    return chosen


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


def _different(repo: Path, left: str, right: str, files: set[str]) -> bool:
    """Compare Git entries, including mode, deleted names and submodule pointers."""
    if left == right:
        return False
    changed = parity.read(
        repo,
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "--ignore-submodules=none",
        "--name-only",
        "-z",
        left,
        right,
        "--",
    )
    return any(_matches(files, os.fsdecode(f)) for f in changed.split(b"\0") if f)


def _source(
    repo: Row, here: str, sources: Sequence[dict[str, str]]
) -> tuple[str, str, str]:
    """The first binding is the source. Verification in a different folder only adds evidence."""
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
            "message": "Commit the item's changes before closing.",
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
    selected: str,
    named: bool,
    saved_tree: str,
    can_publish: bool,
    escape: str,
    issues: list[Row],
    warnings: list[Row],
) -> None:
    name = repo["repo"]
    root = Path(repo["path"])
    line, head = repo["line_oid"], repo["head_oid"]
    label = repo["line"] or "the unpublished line"
    files = set(owner.paths if owner else ())
    here = parity.own_checkout(snap, repo)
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

    if named and selected != source and selected not in alternatives:
        # A passing run on an older tree does not show that the commit
        # includes this work. For a rewrite compare only the item's files.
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
    elif not line or _different(root, commit, line, files):
        if (
            commit == head
            and repo["ahead"]
            and not repo["behind"]
            and repo.get("push_command")
        ):
            # Owning the item is not evidence that a later HEAD is ours.
            # Only recommend pushing a result identified by the hand-in or landing.
            identified = (fixed and fixed.commit == commit) or (
                named and repo["line_source"] == "landed_on"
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
            issues.append(
                issue(
                    "parity_item_unpublished",
                    f"As of the last fetch or push, {label} does not contain {branch} {commit}. Ask the lead to publish this result.",
                    shlex.join(["git", "-C", str(root), "show", "--stat", commit]),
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
) -> Row:
    """Current item paths and reachability on the cached line. Never remove a source."""
    root = radar.canonical_workspace(workspace)
    files: list[str] = item["files"]
    scope: Scope = item.get("scope", {})
    issues: list[Row] = []
    warnings: list[Row] = []
    doctor = shlex.join(["harness", "doctor", "--workspace", str(root)])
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
        issues.append(_issue("parity_scope_unknown", root.name, files, doctor))
    # With no files, the initial binding lists every checkout. It says
    # nothing about ownership. An explicit landing still names its result.
    keys = {*held, *scope, *lost} if files else set(landed)
    for name in sorted(keys - members.keys()):
        issues.append(_issue("parity_scope_unknown", name, files, doctor))
    with radar.open_db(config, root) as db:
        history = landings.read(db, sorted(keys)) if db is not None else {}
    # Another item's landing says nothing about this one, not even its line.
    history = {
        name: records.for_item(str(item.get("id", "")))
        for name, records in history.items()
    }
    fixed: dict[str, _Result] = {}
    lines: dict[str, str] = dict(item.get("landed_on", {}))
    for name in scope.keys() & members.keys() & keys:
        try:
            result = _fixed(
                members[name],
                name,
                scope[name],
                history.get(name, landings.Records()),
                item,
            )
        except HarnessError, OSError, ValueError:
            issues.append(_issue("parity_scan_failed", name, [], doctor))
            continue
        if result:
            fixed[name] = result
            if result.line:
                lines.setdefault(name, result.line)
    snap = parity.unit_snapshot(
        config,
        workspace,
        now=now,
        unit=parity.UnitRefs(
            item={**item, "scope": scope, "landed_on": lines}, checkout=workspace
        ),
        only=[members[k] for k in sorted(keys & members.keys())],
    )
    for issue in snap["issues"]:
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
        if repo.get("line_source") == "no_remote" or any(
            issue["code"] == "parity_line_missing" for issue in repo["issues"]
        ):
            continue
        sources = scope.get(name, [])
        if not sources and (
            item.get("checkout", "root") != "root" or item.get("branch")
        ):
            if not item.get("branch") or len(keys) != 1:
                issues.append(_issue("parity_scope_unknown", name, files, doctor))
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
        try:
            _member_issues(
                snap,
                repo,
                held.get(name),
                sources,
                history.get(name, landings.Records()),
                selected=(commits or {}).get(name, ""),
                named=name in landed,
                fixed=fixed.get(name),
                saved_tree=(handed_in or {}).get(name, ""),
                can_publish=can_publish and repo["line_source"] != "approved",
                escape=escape,
                issues=issues,
                warnings=warnings,
            )
        except HarnessError, OSError, UnicodeError, ValueError:
            issues.append(_issue("parity_scan_failed", name, [], doctor))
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
