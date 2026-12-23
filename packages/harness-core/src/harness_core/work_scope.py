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


def extend(previous: str, additions: Scope) -> str:
    """Union a precomputed checkout binding with the latest row under its write lock."""
    saved = decode(previous)
    for name, sources in additions.items():
        current = saved.setdefault(name, [])
        known = {(s["checkout"], s["branch"]): s for s in current}
        for source in sources:
            key = source["checkout"], source["branch"]
            if key not in known:
                current.append(source)
                known[key] = source
            elif source["commit"]:
                known[key]["commit"] = source["commit"]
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
    own = [
        r for r in records.rows.values() if r.work_id and r.work_id == item.get("id")
    ]
    if own:
        return own[0]
    source = sources[0]
    name = source["branch"] or source["checkout"]
    found = [r for r in records.of([name]) if not r.work_id]
    if len(found) != 1:
        return None
    row = found[0]
    if row.checkout and row.checkout != source["checkout"]:
        return None
    if row.branch and row.identity and row.branch == source["branch"]:
        current = parity.branch_identity(repo, row.branch)
        if current and current != row.identity:
            return None
    return row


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
        return None
    pin = next(iter(pins), "")
    row = records.rows.get(pin) if pin else _landing(repo, sources, records, item)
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
    return _Result(pin) if pin else None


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
                repo, key, scope[key], history.get(key, landings.Records()), item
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


# harness: commands-about item
def _member_issues(
    snap: Row,
    repo: Row,
    owner: Part | None,
    sources: Sequence[dict[str, str]],
    records: landings.Records,
    *,
    selected: str,
    named: bool,
    proved: bool,
    wid: str,
    issues: list[Row],
    warnings: list[Row],
) -> None:
    name = repo["repo"]
    path = repo["path"]
    files = set(owner.paths if owner else ())
    pointers = owner.pointers if owner else {}
    line, head = repo["line_oid"], repo["head_oid"]
    label = repo["line"] or "the unpublished line"
    status = shlex.join(
        ["git", "-C", path, "status", "--short", "--untracked-files=all"]
    )
    inspect = shlex.join(
        ["git", "-C", path, "log", "--all", "--reflog", "--oneline", "--decorate"]
    )
    unknown = f"Find the commit and name it with --sha, or abandon {wid} with --unverified-close and a reason."

    def refuse(
        code: str, message: str, command: str, paths: Sequence[str] = ()
    ) -> None:
        issues.append({**_issue(code, name, paths, command), "message": message})

    branches: dict[str, Row] = {b["branch"]: b for b in repo["branches"]}
    checkouts: dict[str, Row] = {t["path"]: t for t in repo["worktrees"]}
    here = parity.own_checkout(snap, repo)
    owned = {path, here, *(s["checkout"] for s in sources)}
    # An unrelated edit leaves the live tree without a commit. Its checkout
    # still has a tip, which need not be the root's.
    live = head if here == path else checkouts.get(here, {}).get("oid")
    if not head or not head.strip("0") or not live or not live.strip("0"):
        refuse(
            "parity_source_unknown",
            "The checkout commit is unreadable. " + unknown,
            inspect,
        )
        return
    if not named and selected and selected != live:
        refuse("parity_changed_during_scan", "The checkout moved. Check again.", status)
        return
    selected = selected or live
    if not line and repo["line_source"] != "line_unpublished":
        refuse(
            "parity_line_missing",
            "The cached target cannot be read. " + unknown,
            inspect,
        )
        return

    # A submission can outlive its branch. Check both the saved and current
    # source. A record for X -> Y can answer only for X, never for a later tip.
    candidates: dict[str, set[str]] = {selected: {selected}}
    labels = {selected: "selected commit"}
    for source in sources:
        branch, checkout, pin = source["branch"], source["checkout"], source["commit"]
        row = branches.get(branch) if branch else checkouts.get(checkout)
        linked = row.get("path") if row else None
        if linked:
            owned.add(linked)
        current = row.get("oid") if row else None
        if checkout == path and branch == (repo["branch"] or ""):
            current = head
        description = branch or "detached source"
        known = list(records.of([branch or checkout]))
        # The name can have been given out again. The item's own landing says whose it is.
        known = [r for r in known if r.work_id == wid] or known
        tips = {x for x in (current, pin) if x and x.strip("0")}
        if not tips:
            if len(known) == 1 and (
                checkout in ("", path) or checkout in known[0].names
            ):
                tips.add(known[0].source_oid)
            elif named and proved:
                continue
            else:
                refuse(
                    "parity_source_unknown",
                    f"No known tip for {description!r}. " + unknown,
                    inspect,
                )
                continue
        if current and (linked or branch != (repo["branch"] or "")):
            warnings.append(
                {
                    **_issue("parity_source_retained", name, [description], inspect),
                    "message": "Source retained. Review with checkout-audit.",
                }
            )
        for tip in sorted(tips):
            alternatives = candidates.setdefault(tip, {tip})
            labels[tip] = description
            # It is about this very commit, so it does not matter who has it checked out.
            alternatives.update(records.became(tip))

    inside = Path(path).relative_to(snap["canonical_workspace"]).as_posix()
    prefix = "" if inside == "." else inside + "/"
    dirty: dict[str, list[str]] = {}
    for entry in repo["dirty"]:
        changed_path = entry["path"].removeprefix(prefix)
        if entry["checkout"] in owned and _matches(files, changed_path):
            part = pointers.get(changed_path)
            if (
                part
                and entry["code"] == " M"
                and not _edited(Path(entry["checkout"]), changed_path, part)
            ):
                continue
            dirty.setdefault(entry["checkout"], []).append(entry["path"])
    for folder, changed in dirty.items():
        refuse(
            "parity_item_dirty",
            "Commit or set aside these item edits before closing.",
            shlex.join(
                ["git", "-C", folder, "status", "--short", "--untracked-files=all"]
            ),
            changed,
        )

    trees: dict[str, str] = {}
    tips_to_read = {
        value for alternatives in candidates.values() for value in alternatives
    }
    published = parity.reached(Path(path), line or head, tips_to_read, trees=trees)
    if not line:
        published.clear()
    # A named close judges the published commit. An ordinary close judges
    # HEAD, even when the only local changes are somebody else's.
    if (
        line
        and head in candidates
        and head not in published
        and ((named and selected in published) or (not named and selected == head))
    ):
        changed = parity.read(
            Path(path), "diff", "--name-only", "--no-renames", "-z", line, head, "--"
        )
        if not any(_matches(files, os.fsdecode(f)) for f in changed.split(b"\0") if f):
            del candidates[head]
            if not named:
                pins = {s["commit"] for s in sources} & published
                commit = pins.pop() if len(pins) == 1 else "<commit>"
                command = ["harness", "work", "land", wid, "--sha", commit]
                if len(snap["repos"]) > 1:
                    command.append(f"--repo={name}")
                command += ["--workspace", snap["workspace"]]
                refuse(
                    "parity_item_unpublished",
                    f"As of the last fetch or push, {label} does not contain HEAD {head}."
                    " The local changes do not touch this item's files. Close by its published commit.",
                    shlex.join(command),
                )
    can_push = repo["ahead"] and not repo["behind"] and repo.get("push_command")
    carried = {head}
    if (
        can_push
        and selected != head
        and selected in trees
        and selected not in published
    ):
        base = parity.read(Path(path), "merge-base", head, selected, missing=True)
        if base.strip() == selected.encode("ascii"):
            carried.add(selected)
    for tip, alternatives in candidates.items():
        if not alternatives.isdisjoint(published):
            continue
        # A squash or an external rebase must be named explicitly. An
        # unrelated ancestor alone is no evidence for the original source.
        if (
            named
            and selected in published
            and (proved or trees.get(tip) == trees[selected])
        ):
            continue
        if tip not in trees:
            refuse(
                "parity_source_unknown",
                f"Cannot read {labels[tip]} {tip}. " + unknown,
                inspect,
            )
            continue
        if can_push and not carried.isdisjoint(alternatives):
            refuse(
                "parity_ahead",
                f"{labels[tip]} {tip} landed here, not pushed yet. As of the last fetch or push, {label} does not contain it.",
                repo["push_command"],
            )
            issues[-1]["commit"] = tip
        else:
            refuse(
                "parity_item_unpublished",
                f"As of the last fetch or push, {label} does not contain {labels[tip]} {tip}.",
                inspect,
            )
    refs = ["HEAD"] + ([repo["line"]] if line else [])
    if parity.read(Path(path), "rev-parse", *refs).decode().splitlines() != [head] + (
        [line] if line else []
    ):
        refuse(
            "parity_changed_during_scan",
            "The root or cached line moved. Check again.",
            status,
        )


def close_projection(
    config: paths.HarnessPaths,
    workspace: Path,
    item: Row,
    *,
    now: int | None = None,
    commits: Mapping[str, str] | None = None,
    landed: Collection[str] = (),
    proved: bool = False,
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
    snap = parity.unit_snapshot(
        config,
        workspace,
        now=now,
        unit=parity.UnitRefs(item={**item, "scope": scope}, checkout=workspace),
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
    with radar.open_db(config, root) as db:
        history = landings.read(db, sorted(keys)) if db is not None else {}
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
        try:
            _member_issues(
                snap,
                repo,
                held.get(name),
                sources,
                history.get(name, landings.Records()),
                selected=(commits or {}).get(name, ""),
                named=name in landed,
                proved=proved,
                wid=item.get("id", "this item"),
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
        "commits": dict(commits or {}),
        "repos": sorted(keys),
        "mandatory": mandatory,
    }
