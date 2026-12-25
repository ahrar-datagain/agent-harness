"""Read-only, workspace-scoped view of retained sources and their evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Collection
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness_core import (
    git_version,
    landings,
    merge_preview,
    parity,
    paths,
    radar,
    receipts,
    selection,
    work,
    work_scope,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import lines, oid

type Row = dict[str, Any]
type Inventory = tuple[
    dict[str, str], dict[str, str], list[dict[str, str]], dict[str, parity.Way]
]
_READ_ERRORS = (HarnessError, OSError, ValueError, TypeError, KeyError, sqlite3.Error)


def _utc(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    try:
        return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")
    except ValueError, OSError, OverflowError, TypeError:
        return None


def _opaque(value: str) -> str:
    return hashlib.sha256(os.fsencode(value)).hexdigest()[:16]


@dataclass
class _Unit:
    row: Row
    checkout: str = ""
    owners: set[str] = field(default_factory=set[str])
    claimants: set[str] = field(default_factory=set[str])
    work_links: set[str] = field(default_factory=set[str])
    verifier: str = ""
    history: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    links: dict[str, str] = field(default_factory=dict[str, str])


@dataclass
class _Board:
    now: int
    repos: list[Row] = field(default_factory=list[Row])
    units: list[_Unit] = field(default_factory=list[_Unit])
    issues: list[Row] = field(default_factory=list[Row])
    work_ids: set[str] = field(default_factory=set[str])
    work_read: bool = False
    waiting: list[str] = field(default_factory=list[str])
    line_checkouts: dict[tuple[str, str], set[str]] = field(
        default_factory=dict[tuple[str, str], set[str]]
    )
    line_owners: set[tuple[str, str, str]] = field(
        default_factory=set[tuple[str, str, str]]
    )
    synced: float | None = None
    # Where each repository is. A key alone does not say it.
    places: dict[str, Path] = field(default_factory=dict[str, Path])

    def issue(self, field: str, reason: str, row: Row | None = None) -> None:
        scope = row["id"] if row else "workspace"
        self.issues.append(dict(scope=scope, field=field, reason=reason))

    def add(self, repo: str, kind: str, key: str, **values: Any) -> _Unit:
        unit = _Unit(
            dict(
                id=f"{repo}/{kind}/{key}",
                repo=repo,
                kind=kind,
                work=[],
                receipts=[],
                **values,
            )
        )
        self.units.append(unit)
        return unit

    def result(self) -> Row:
        return dict(
            schema=1,
            observed_at=_utc(self.now),
            repos=self.repos,
            units=[u.row for u in self.units],
            work_count=len(self.work_ids) if self.work_read else None,
            waiting_tickets=self.waiting,
            unknowns=self.issues,
            unknown_count=len(self.issues),
            run_sync_at=_utc(self.synced),
        )


def _pin(repo: Path) -> Inventory:
    broken: dict[str, parity.Way] = {}
    refs, upstreams = parity.ref_inventory(repo, broken=broken)
    return refs, upstreams, parity.worktrees(repo), broken


def _location(path: Path, ws: Path, position: int) -> str | int:
    """Keep external registrations findable without disclosing host paths."""
    if path.is_relative_to(ws):
        relative = path.relative_to(ws)
        if ".." not in relative.parts:
            return relative.as_posix()
    return position


def _graph(repo: Path, base: str, tips: set[str]) -> dict[str, Row]:
    """One union of the histories outside base, including trees but no commit messages."""
    raw = parity.read(
        repo,
        "rev-list",
        "--boundary",
        "--topo-order",
        "--no-commit-header",
        "--format=%m %H %T %P",
        "--stdin",
        data=lines([*sorted(tips), "^" + base]),
    )
    graph: dict[str, Row] = {}
    for record in raw.decode("ascii").splitlines():
        mark, commit, tree, *parents = record.split()
        if mark == "-":
            continue
        if mark != ">":
            raise ValueError
        graph[oid(commit)] = dict(tree=oid(tree), parents=[oid(p) for p in parents])
    above = {commit: node["parents"] for commit, node in graph.items()}
    for commit in parity.overlooked(repo, above, [base]):
        del graph[commit]
    return graph


def _history(
    graph: dict[str, Row], tip: str, base: str
) -> tuple[list[tuple[str, str]], bool]:
    pending = [tip]
    seen: set[str] = set()
    commits: list[tuple[str, str]] = []
    based = False
    while pending:
        commit = pending.pop()
        if commit == base:
            based = True
        if commit in seen or commit not in graph:
            continue
        seen.add(commit)
        node = graph[commit]
        commits.append((commit, node["tree"]))
        pending.extend(reversed(node["parents"]))
    return commits, based


def _comparison(
    board: _Board,
    repo: Path,
    header: Row,
    remote_tip: str | None,
    *,
    configured: bool,
    damaged: bool,
    fallback: bool,
    shallow: bool,
) -> None:
    local = header["head"]
    # A damaged line is named already, and it is no wrong one.
    if not header["remote"] or (configured and not remote_tip and not damaged):
        board.issue(
            "remote",
            "invalid_remote_line" if configured else "tracking_unavailable",
            header,
        )
    if shallow:
        board.issue("history", "shallow_history", header)
        return
    if (configured and not remote_tip) or (not local and not fallback):
        return
    if local and remote_tip:
        try:
            counts = parity.ahead_behind(repo, local, remote_tip)
            header["ahead"], header["behind"] = counts
        except _READ_ERRORS:
            board.issue("remote", "tracking_failed", header)
            return
        if header["ahead"] and header["behind"]:
            header["warnings"].append(
                dict(
                    code="line_diverged",
                    message=(
                        "The fallback line has diverged from its cached remote. "
                        "Reconcile that line before landing on it."
                        if fallback
                        else "Local and cached lines have diverged. "
                        "A preview can still say READY. Landing with --apply, and "
                        "--ff-only --apply, wait until the root is reconciled."
                    ),
                    next_command=f"git rev-list --left-right --abbrev-commit {local}...{remote_tip} --",
                )
            )
    # Even on divergence the cached tip is a valid comparison, independent
    # of whether landing can apply. Applied markers still use the local head.
    cached = not local or bool(header["behind"])
    header["comparison_head"] = remote_tip if cached else local
    if header["comparison_head"]:
        header["comparison_source"] = ("fallback_" if fallback else "") + (
            "cached" if cached else "local"
        )


def _inventory(
    board: _Board, ws: Path, repo: Path, name: str, policy: Row
) -> Inventory:
    parity.checked_checkout(repo, main=repo)
    pinned = _pin(repo)
    refs, upstream, trees, broken = pinned
    heads = {k[11:]: v for k, v in refs.items() if k.startswith("refs/heads/")}
    root_ref = trees[0].get("branch", "")
    root = root_ref.removeprefix("refs/heads/")
    override = parity.line_override(policy, repo.name)
    line, _ = parity.resolve_line(refs, upstream, root_ref, override, broken)
    for ref in broken:
        spelled = ref.removeprefix("refs/heads/").removeprefix(parity.REMOTE)
        board.issue("tip", "name_unreadable", {"id": f"{name}/{spelled}"})
    remote = line.removeprefix(parity.REMOTE) if line else ""
    line_branch = remote.partition("/")[2]
    line_names = parity.PROTECTED_BRANCHES
    if override and line_branch:
        line_names = line_names | {line_branch}
    fallback = root not in line_names
    target = line_branch if fallback else root
    if target not in line_names:
        target = ""
    local = heads.get(target)
    header: Row = dict(
        id="repo/" + name,
        repo=name,
        main=target if local else None,
        head=local,
        remote=remote or None,
        comparison_head=None,
        comparison_source=None,
        warnings=[],
        other_lines=[],
        ahead=None,
        behind=None,
        checkout=None,
    )
    board.repos.append(header)
    controls = merge_preview.GitControls(repo)
    shallow = parity.history_cut(repo)
    if fallback:
        board.issue("checkout", "root_on_topic" if root else "root_detached", header)
    if not local:
        board.issue("main", "main_unavailable", header)
    _comparison(
        board,
        repo,
        header,
        refs.get(line or "") if target else None,
        configured=bool(override),
        damaged=line in broken,
        fallback=fallback,
        shallow=shallow,
    )
    base = header["comparison_head"]

    sources: list[_Unit] = []
    occupied: set[str] = set()
    for position, wt in enumerate(trees, 1):
        path = Path(wt["worktree"])
        branch = wt.get("branch", "").removeprefix("refs/heads/")
        tip = wt.get("HEAD", "").strip()
        first = branch not in occupied
        if branch:
            occupied.add(branch)
        state = "missing" if "prunable" in wt or not os.path.lexists(path) else ""
        if not state:
            try:
                parity.checked_checkout(path, main=repo)
                dirty = parity.read(
                    path,
                    *controls.filters,
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "-unormal",
                    "--no-renames",
                    "--ignore-submodules=none",
                )
                state = "dirty" if dirty else "clean"
            except _READ_ERRORS:
                state = "unavailable"
        row: Row
        if branch in line_names:
            board.line_checkouts.setdefault((name, branch), set()).add(str(path))
            if branch == target and first:
                row = header
            else:
                row = dict(
                    id=f"{name}/line/{position}",
                    branch=branch,
                    tip=tip,
                    locked="locked" in wt,
                )
                header["other_lines"].append(row)
            row["checkout"] = state
        else:
            slot = _opaque(str(path))
            unit = board.add(
                name,
                "branch" if branch else "detached",
                branch if branch and first else slot,
                branch=branch or None,
                tip=tip if tip.strip("0") else None,
                checkout=state,
                locked="locked" in wt,
            )
            unit.checkout = str(path)
            sources.append(unit)
            row = unit.row
        row["location"] = _location(path, ws, position)
        if state in ("missing", "unavailable"):
            board.issue(
                "checkout",
                "folder_missing"
                if state == "missing"
                else "checkout_unsafe_or_unreadable",
                row,
            )
        if branch and tip.strip("0") and heads.get(branch) != tip:
            raise HarnessError("changed_during_scan")
    if local and header["checkout"] is None:
        board.issue("checkout", "main_not_checked_out", header)
    for branch in sorted(heads.keys() - occupied):
        if branch in line_names:
            board.line_checkouts[name, branch] = set()
            if branch != target:
                header["other_lines"].append(
                    dict(branch=branch, tip=heads[branch], checkout=None)
                )
            continue
        sources.append(
            board.add(
                name,
                "branch",
                branch,
                branch=branch,
                tip=heads[branch],
                checkout=None,
                locked=False,
            )
        )

    tips = sorted({u.row["tip"] for u in sources if u.row["tip"]})
    for unit in sources:
        unit.row.update(
            tree=None,
            ahead=None,
            based_on_main=None,
            fast_forward=None,
            patch_equivalent=None,
            merge=None,
            conflicts=[],
        )
        if not unit.row["tip"]:
            board.issue("tip", "unborn", unit.row)
    if not tips:
        return pinned
    tree_ids = (
        parity.read(
            repo,
            "cat-file",
            "--batch-check=%(objectname) %(objecttype)",
            data=lines([t + "^{tree}" for t in tips]),
        )
        .decode("ascii")
        .splitlines()
    )
    by_tip = {
        t: oid(record.split()[0])
        for t, record in zip(tips, tree_ids, strict=True)
        if record.endswith(" tree")
    }
    for unit in sources:
        unit.row["tree"] = by_tip.get(unit.row["tip"])
        if unit.row["tip"] and not unit.row["tree"]:
            board.issue("tree", "object_missing", unit.row)
    if not base:
        return pinned
    graph = _graph(repo, base, set(by_tip))
    histories = {tip: _history(graph, tip, base) for tip in by_tip}
    diverged = {
        tip for tip, (history, based) in histories.items() if history and not based
    }
    matches: set[str] | None = set()
    if diverged:
        try:
            matches = parity.patch_matches(repo, base, diverged)
        except _READ_ERRORS:
            matches = None
            board.issue("patch_equivalent", "patch_comparison_failed", header)
    pairs = list(by_tip)
    outcomes = merge_preview.previews(
        repo, base, pairs, workspace=ws, controls=controls
    )
    previews = dict(zip(pairs, outcomes, strict=True))
    for unit in sources:
        row = unit.row
        tip = row["tip"]
        if tip not in histories:
            continue
        history, based = histories[tip]
        unit.history = history
        row.update(
            ahead=len(history),
            based_on_main=based,
            fast_forward=based and bool(history),
            patch_equivalent=tip in matches if matches is not None else None,
        )
        preview = previews[tip]
        if preview.error:
            board.issue("merge", preview.error, row)
        else:
            row["merge"] = "clean" if preview.tree else "conflict"
            row["conflicts"] = list(preview.conflicts)
            if not preview.tree and not preview.conflicts:
                board.issue("conflicts", "conflict_paths_unknown", row)
    return pinned


def _begin(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("BEGIN")


def _work(
    board: _Board, ws: Path, db: sqlite3.Connection, only: Collection[str] | None = None
) -> None:
    """The open work in this store. `only` are the items about this workspace in the one of the folder around it."""
    _begin(db)
    cols = {r[1] for r in db.execute("PRAGMA table_info(work_items)")}
    events = {r[1] for r in db.execute("PRAGMA table_info(work_events)")}
    if not {"id", "thread_id", "status"} <= cols:
        raise HarnessError("work_schema")
    if (
        only is None
        and {"pending_sync_json", "synced", "updated_at", "colophon_key"} <= cols
    ):
        board.waiting = work.waiting_tickets(db, 25)
    lifecycle = (
        """(SELECT kind FROM work_events e WHERE e.work_id=w.id AND
       kind IN ('verify','submit','land','done','closed_unverified') ORDER BY id DESC LIMIT 1)"""
        if {"work_id", "id", "kind"} <= events
        else "NULL"
    )
    optional = ",".join(
        key if key in cols else "NULL AS " + key
        for key in (
            "repo",
            "branch",
            "checkout",
            "scope_json",
            "last_receipt_id",
            "last_tree_sha",
            "active_contract_gen",
        )
    )
    # Match the partial work_active_summary index. Ordering by id alone
    # walks the primary key of every closed item as history accumulates.
    order = "updated_at DESC,id DESC" if "updated_at" in cols else "id"
    items = db.execute(
        f"""SELECT id,thread_id,status,{optional},{lifecycle} AS lifecycle
        FROM work_items w WHERE status NOT IN ('done','landed','closed_unverified')
        AND (?1 IS NULL OR id IN (SELECT value FROM json_each(?1))) ORDER BY {order}""",
        (None if only is None else json.dumps([*only]),),
    ).fetchall()
    by_branch: dict[tuple[str, str], list[_Unit]] = defaultdict(list)
    by_checkout: dict[tuple[str, str], _Unit] = {}
    for u in board.units:
        if u.row.get("branch"):
            by_branch[u.row["repo"], u.row["branch"]].append(u)
        if u.checkout:
            by_checkout[u.row["repo"], u.checkout] = u
    repos = {r["repo"]: r for r in board.repos}
    saved: list[work_scope.Scope] = []
    for item in items:
        try:
            saved.append(work_scope.decode(item["scope_json"] or "{}"))
        except HarnessError:
            board.issue("work", "invalid_scope")
            saved.append({})
    if only is not None:
        # An item of the folder around can be about other projects as well.
        saved = [{n: s for n, s in scope.items() if n in repos} for scope in saved]
    try:
        read = work_scope.read_scopes(ws, saved)
    except HarnessError:
        # Then a name that nobody can place is reported below, as it was saved.
        read = [(scope, list[str]()) for scope in saved]
    for item, (scope, lost) in zip(items, read, strict=True):
        matched: dict[str, _Unit] = {}
        for _ in lost:
            board.issue("work", "scope_unresolved")
        if (
            not scope
            and len(repos) == 1
            and item["scope_json"] in (None, "", "{}")
            and item["repo"] in repos
            and item["branch"]
        ):
            scope = {
                item["repo"]: [{"branch": item["branch"], "checkout": "", "commit": ""}]
            }
        bound_repos: set[str] = set()
        for repo, entries in scope.items():
            for source in entries:
                branch = source["branch"]
                checkout = source["checkout"]
                registrations = board.line_checkouts.get((repo, branch))
                if registrations is not None and (
                    not checkout or checkout in registrations
                ):
                    bound_repos.add(repo)
                    if item["thread_id"]:
                        board.line_owners.add((repo, branch, item["thread_id"]))
                    continue
                candidates = by_branch.get((repo, branch), [])
                unit = by_checkout.get((repo, checkout))
                if (
                    not unit
                    and len(candidates) == 1
                    and (not checkout or not candidates[0].checkout)
                ):
                    unit = candidates[0]
                if (
                    not unit
                    or unit.row["branch"] != (branch or None)
                    or (
                        source["commit"]
                        and source["commit"] != unit.row["tip"]
                        and not any(c == source["commit"] for c, _ in unit.history)
                    )
                ):
                    board.issue("work", "scope_unresolved")
                    continue
                matched[unit.row["id"]] = unit
        if not matched or bound_repos:
            unit = board.add(
                item["repo"] if item["repo"] in repos else "",
                "work",
                item["id"],
                members=sorted(bound_repos),
            )
            if not matched and not bound_repos:
                board.issue("source", "scope_unknown", unit.row)
            matched[unit.row["id"]] = unit
        board.work_ids.add(item["id"])
        for u in matched.values():
            u.row["work"].append(
                dict(
                    id=item["id"],
                    status=item["status"],
                    generation=item["active_contract_gen"],
                )
            )
            if item["thread_id"]:
                u.owners.add(item["thread_id"])
            if item["last_receipt_id"] and item["lifecycle"] not in (
                "land",
                "done",
                "closed_unverified",
            ):
                u.work_links.add(item["last_receipt_id"])


def _closed_work(board: _Board, db: sqlite3.Connection) -> None:
    # Only an exact tree and a matching participant on the named branch
    # can bind an already-closed item. Branch names alone are reusable.
    candidates = [
        (u.row["repo"], u.row["branch"], u.row["tree"], t, u.row["id"])
        for u in board.units
        if u.row.get("tree") and u.row.get("branch")
        for t in (u.claimants | {u.verifier})
        if t
    ]
    if not candidates:
        return
    by_id = {u.row["id"]: u for u in board.units}
    # Probe work_items_thread once per participant. One verifier can own
    # many branches, so seeking its whole history once *per tip* is quadratic.
    rows = db.execute(
        """WITH requested(repo,branch,tree,who,unit) AS MATERIALIZED (
             SELECT value->>0,value->>1,value->>2,value->>3,value->>4 FROM json_each(?)
           ), closed AS MATERIALIZED (
             SELECT w.id,w.status,w.thread_id,w.repo,w.branch,w.last_tree_sha
             FROM (SELECT DISTINCT who FROM requested) people CROSS JOIN work_items w
             WHERE w.thread_id=people.who AND w.status IN ('done','landed','closed_unverified')
           )
           SELECT DISTINCT w.id,w.status,r.unit FROM requested r
           JOIN closed w ON (w.thread_id,w.repo,w.branch,w.last_tree_sha)=(r.who,r.repo,r.branch,r.tree)
           ORDER BY r.unit,w.id""",
        (json.dumps(candidates),),
    )
    for row in rows:
        by_id[row["unit"]].row["work"].append(
            dict(id=row["id"], status=row["status"], generation=None)
        )
        board.work_ids.add(row["id"])


def _landed(board: _Board, landed: dict[str, landings.Records]) -> None:
    """Mark each source whose tip was landed, while the local line holds that landing."""
    for header in board.repos:
        name, head = header["repo"], header["head"]
        found = [
            (unit, commit)
            for unit in board.units
            if head and unit.row["repo"] == name and unit.row.get("branch")
            for commit in landed[name].became(unit.row.get("tip") or "")
        ]
        try:
            held = parity.reached(
                board.places[name], head, {commit for _, commit in found}
            )
        except _READ_ERRORS:
            # That is no "no": these sources can be landed.
            board.issue("landing", "history_unreadable", header)
            continue
        for unit, commit in found:
            if commit in held:
                unit.row["applied"] = True


def _claims(board: _Board, config: paths.HarnessPaths, ws: Path) -> None:
    held: dict[tuple[str, str], tuple[Any, ...]] = {}
    try:
        for c in radar.claims_from_around(config, ws, now=board.now):
            held[c.thread_id, c.path] = c.thread_id, c.path, c.checkout, c.updated_at
    except _READ_ERRORS:
        board.issue("claims", "claims_around_unavailable")
    with radar.open_db(config, ws) as db:
        if db is None:
            _claimed(board, ws, held.values())
            return
        _begin(db)
        if not any(r[1] == "checkout" for r in db.execute("PRAGMA table_info(claims)")):
            board.issue("claims", "legacy_claims")
            return
        cutoff = board.now - int(radar.effective_settings(db)["lease_minutes"]) * 60
        claims = db.execute(
            """SELECT thread_id,path,checkout,updated_at FROM claims
                             WHERE updated_at>=? ORDER BY thread_id,path""",
            (cutoff,),
        ).fetchall()
        landed = landings.read(db, [r["repo"] for r in board.repos])
    repos = {r["repo"]: r for r in board.repos}
    for name, records in landed.items():
        if records.damaged:
            board.issue("landing", "invalid_marker", repos[name])
    _landed(board, landed)
    held |= {(row[0], row[1]): tuple(row) for row in claims}
    _claimed(board, ws, held.values())


def _claimed(board: _Board, ws: Path, claims: Collection[tuple[Any, ...]]) -> None:
    repos = {r["repo"]: r for r in board.repos}
    line_paths = {
        (member, path): branch
        for (member, branch), registrations in board.line_checkouts.items()
        for path in registrations
    }
    checkouts: dict[tuple[str, str], _Unit] = {}
    for u in board.units:
        name = u.row["repo"]
        if u.checkout:
            checkouts[name, u.checkout] = u
    keys = {place: name for name, place in board.places.items() if name in repos}
    grouped: dict[tuple[str, str], list[int]] = defaultdict(list)
    for thread, path, checkout, stamp in claims:
        if not thread or not checkout:
            board.issue("claims", "claim_without_binding")
            continue
        below = ws / path.partition("/")[0]
        member = keys.get(below) or keys.get(ws)
        if member is None:
            continue
        physical = str(Path(checkout) / board.places[member].relative_to(ws))
        if branch := line_paths.get((member, physical)):
            if (member, branch, thread) not in board.line_owners:
                grouped[member, thread].append(stamp)
        elif (unit := checkouts.get((member, physical))) is not None:
            unit.claimants.add(thread)
    for (name, thread), stamps in grouped.items():
        u = board.add(
            name,
            "claim",
            _opaque(thread),
            claimed_paths=len(stamps),
            age_seconds=max(0, board.now - max(stamps)),
        )
        u.claimants.add(thread)


def _verified(row: sqlite3.Row, now: int) -> Row:
    steps: list[Row] = json.loads(row["steps"])
    for step in steps:
        if not isinstance(step["name"], str) or not re.fullmatch(
            r"[a-zA-Z0-9._-]{1,80}", step["name"]
        ):
            step["name"] = "unknown"
        if step["status"] not in (
            None,
            "passed",
            "failed",
            "timeout",
            "unverified",
            "unavailable_runner",
            "skipped",
        ):
            step["status"] = "unknown"
        step["ok"] = step["ok"] == 1
        if not step["status"]:
            step["status"] = "passed" if step["ok"] else "failed"
    info = dict(run_tests=bool(row["run_tests"]), ok=bool(row["ok"]), steps=steps)
    return dict(
        ok=bool(row["ok"]),
        tests_passed=receipts.receipt_has_executed_tests(info),
        steps=[dict(name=s["name"], status=s["status"]) for s in steps],
        targets=row["targets"],
        expired=not 0 <= now - row["created_at"] <= receipts.DEFAULT_RECEIPT_MAX_AGE_S,
    )


def _receipts(board: _Board, config: paths.HarnessPaths, ws: Path) -> None:
    keys = {(u.row["repo"], u.row["tree"]) for u in board.units if u.row.get("tree")}
    keys.update((u.row["repo"], tree) for u in board.units for _, tree in u.history)
    indices: dict[tuple[str, str], list[Row]] = defaultdict(list)
    linked: dict[str, Row] = {}
    pointers = sorted({key for u in board.units for key in u.work_links})
    with receipts.open_db(config, ws) as db:
        if db is None:
            board.issue("receipts", "receipt_store_missing")
            return
        _begin(db)
        scoped = json.dumps(sorted(keys))
        for kind, table in (
            ("verify", "receipts"),
            ("review", "review_receipts"),
            ("visual", "visual_receipts"),
            ("walkthrough", "walkthrough_receipts"),
        ):
            # harness: allow-loop-io exactly four known tables regardless of unit count
            metadata = db.execute(f"PRAGMA table_info({table})")
            cols = {r[1] for r in metadata}
            if not cols:
                board.issue(kind, "receipt_table_missing")
                continue
            dispatch = "dispatch_id" if "dispatch_id" in cols else "NULL AS dispatch_id"
            group = "repo,tree_sha"
            ordering = "created_at DESC,rowid DESC"
            extra = ""
            if kind == "verify":
                fields = """receipt_id,thread_id,ok,run_tests,
                  CASE WHEN json_valid(targets_json) THEN json_array_length(targets_json) END targets,
                  CASE WHEN json_valid(steps_json) AND json_type(steps_json)='array'
                  THEN (SELECT json_group_array(json_object(
                    'name',json_extract(s.value,'$.name'),'status',json_extract(s.value,'$.status'),
                    'ok',json_extract(s.value,'$.ok'),'plan_hash',json_extract(s.value,'$.plan_hash') IS NOT NULL AND json_extract(s.value,'$.plan_hash')<>''))
                    FROM json_each(steps_json) s WHERE s.type='object') ELSE '[]' END steps"""
                group += ",targets_hash,policy_hash"
                extra = "UNION ALL SELECT rowid,0 FROM receipts WHERE receipt_id IN (SELECT value FROM json_each(?2))"
            elif kind == "review":
                fields = "verdict"
            else:
                fields = "state,ok,review_verdict AS verdict"
                if kind == "walkthrough":
                    fields += ",work_id,contract_gen"
                    group += ",work_id,contract_gen"
                    if "attempt_seq" in cols:
                        ordering = "created_at DESC,attempt_seq DESC,rowid DESC"
            params = (scoped, json.dumps(pointers)) if extra else (scoped,)
            # Rank only the keyed attempts before decoding any steps. Keep an
            # explicit work pointer even when another tip has a newer attempt.
            sql = f"""WITH ranked AS (
                 SELECT rowid rid,row_number() OVER (PARTITION BY {group} ORDER BY {ordering}) AS rank
                 FROM {table}
                 WHERE (repo,tree_sha) IN (SELECT value->>0,value->>1 FROM json_each(?1))),
               candidates(rid,latest) AS (SELECT rid,1 FROM ranked WHERE rank=1 {extra}),
               wanted AS (SELECT rid,max(latest) latest FROM candidates GROUP BY rid)
               SELECT latest,repo,tree_sha,created_at,{dispatch},{fields}
               FROM wanted CROSS JOIN {table} r WHERE r.rowid=wanted.rid
               ORDER BY created_at DESC,r.rowid DESC"""
            try:
                # harness: allow-loop-io exactly one statement per receipt class
                result = db.execute(sql, params)
                for record in result:
                    r = dict(record)
                    if kind == "verify":
                        r.update(_verified(record, board.now))
                        linked[r["receipt_id"]] = r
                    if not r["latest"]:
                        continue
                    r["kind"] = kind
                    indices[r["repo"], r["tree_sha"]].append(r)
            except _READ_ERRORS:
                board.issue(kind, "receipt_shape_unavailable")
    for u in board.units:
        row = u.row
        supplied: set[str] = set()
        candidates = [(row.get("tip"), row.get("tree")), *u.history[1:]]
        walks = {(w["id"], w["generation"]) for w in row["work"]}
        for commit, tree in candidates:
            if not tree:
                continue
            candidates_for_tree = indices.get((row["repo"], tree), [])
            selected: set[str] = set()
            for receipt in candidates_for_tree:
                kind = receipt["kind"]
                if kind in supplied:
                    continue
                if (
                    kind == "walkthrough"
                    and receipt["work_id"]
                    and (receipt["work_id"], receipt["contract_gen"]) not in walks
                ):
                    continue
                selected.add(kind)
                detail = {
                    k: receipt[k]
                    for k in (
                        "kind",
                        "steps",
                        "targets",
                        "tests_passed",
                        "expired",
                        "state",
                        "verdict",
                        "ok",
                    )
                    if k in receipt
                }
                detail.update(
                    match="exact" if tree == row.get("tree") else "older",
                    commit=commit,
                    at=_utc(receipt["created_at"]),
                )
                row["receipts"].append(detail)
                if kind == "verify" and not u.verifier:
                    u.verifier = receipt["thread_id"]
                    u.links["verify"] = receipt["receipt_id"]
                if receipt["dispatch_id"]:
                    u.links.setdefault("dispatch", receipt["dispatch_id"])
            supplied.update(selected)
        for key in sorted(u.work_links):
            if key in linked and "verify" not in supplied:
                r = linked[key]
                row["receipts"].append(
                    dict(
                        kind="verify",
                        match="combined" if "," in r["repo"] else "different",
                        ok=r["ok"],
                        steps=r["steps"],
                        tests_passed=r["tests_passed"],
                        at=_utc(r["created_at"]),
                    )
                )
                board.issue(
                    "receipt_tree",
                    "component_unknown" if "," in r["repo"] else "linked_tree_differs",
                    row,
                )
                supplied.add("verify")
        if "verify" not in supplied and row["kind"] != "claim":
            board.issue("verify", "no_matching_receipt", row)


def _run(row: Row) -> Row:
    status = row["status"]
    stamp = (
        row["completed_at"]
        if status in ("completed", "cancelled", "failed", "interrupted", "rolled_back")
        else (
            row["started_at"] if row["started_at"] is not None else row["requested_at"]
        )
    )
    return dict(
        ref=_opaque(row["thread_id"]),
        line=row["line"],
        instance=row["instance"],
        status=status,
        at=_utc(stamp),
    )


def _threads(board: _Board) -> None:
    ids = {t for u in board.units for t in (u.owners | u.claimants | {u.verifier}) if t}
    links = {(signal, key) for u in board.units for signal, key in u.links.items()}
    links.update(("review", key) for signal, key in list(links) if signal == "dispatch")
    try:
        board.synced, latest, bound, issues = selection.read_unit_runs(ids, links)
    except _READ_ERRORS as exc:
        board.issue(
            "threads",
            exc.code if isinstance(exc, HarnessError) else "ledger_unavailable",
        )
        return
    for reason in issues:
        board.issue("threads", reason)
    for u in board.units:
        row = u.row
        for signal in ("verify", "dispatch", "review"):
            if fact := bound.get(
                (signal, u.links.get("dispatch" if signal == "review" else signal, ""))
            ):
                row[signal + "_run"] = _run(fact)
                if signal == "review":
                    row["review_run"]["verdict"] = fact["verdict"]
                if signal == "verify":
                    u.verifier = fact["thread_id"]
        role, threads = (
            ("owner", u.owners)
            if u.owners
            else ("claimant", u.claimants)
            if u.claimants
            else ("verifier", {u.verifier} if u.verifier else set[str]())
        )
        if len(threads) != 1:
            board.issue("thread", "ambiguous_thread" if threads else "no_binding", row)
            continue
        thread = next(iter(threads))
        if thread not in latest:
            row["thread"] = dict(role=role, ref=_opaque(thread))
            board.issue("run", "run_scope_unproven", row)
            continue
        run = latest[thread]
        row["thread"] = dict(
            _run(run),
            role=role,
            verify_clean=run["verify_clean"],
            applied_land=run["applied_land"],
        )
        if not run["line"]:
            board.issue("line", "executed_line_unknown", row)
        if run["status"] == "unknown":
            board.issue("status", "run_status_unknown", row)
        if not row["thread"]["at"]:
            board.issue("time", "run_time_unknown", row)


def observe(
    config: paths.HarnessPaths, workspace: Path, *, now: int | None = None
) -> Row:
    board = _Board(int(time.time()) if now is None else now)
    try:
        asked, broken = parity.usable(workspace)
        ws = radar.canonical_workspace(asked)
        repos = [
            r for r in parity.members(ws) if asked / r.relative_to(ws) not in broken
        ]
        settings = parity.policy(ws)
    except _READ_ERRORS as exc:
        board.issue(
            "workspace",
            exc.code if isinstance(exc, HarnessError) else "workspace_unavailable",
        )
        return board.result()
    for repo in broken:
        board.issue("inventory", "parity_unsafe_checkout", {"id": f"repo/{repo.name}"})
    if not repos and not broken:
        board.issue("workspace", "no_repositories")
        return board.result()
    pins: dict[Path, tuple[str, Inventory]] = {}
    for repo in repos:
        try:
            name = receipts.canonical_repo_key(repo, ws)
        except _READ_ERRORS:
            board.issue("inventory", "repo_key_unavailable")
            continue
        try:
            board.places[name] = repo
            pins[repo] = name, _inventory(board, ws, repo, name, settings)
        except _READ_ERRORS as exc:
            board.issue(
                "inventory",
                exc.code if isinstance(exc, HarnessError) else "inventory_failed",
                {"id": "repo/" + name},
            )
    with ExitStack() as stack:
        missing = False
        try:
            db = stack.enter_context(work.open_db(config, ws))
            if db is None:
                missing = True
            else:
                _work(board, ws, db)
        except _READ_ERRORS:
            db = None
            board.issue("work", "work_unavailable")
        try:
            folder, kept = work.items_around(config, ws)
            if kept:
                with work.open_db(config, folder) as there:
                    _work(board, ws, there, {row["id"] for row in kept})
                board.work_read = missing
            elif missing:
                board.issue("work", "work_store_missing")
        except _READ_ERRORS:
            board.issue("work", "work_around_unavailable")
        for field_name, read in (("claims", _claims), ("receipts", _receipts)):
            try:
                read(board, config, ws)
            except _READ_ERRORS as exc:
                board.issue(
                    field_name,
                    exc.code
                    if isinstance(exc, HarnessError)
                    else field_name + "_unavailable",
                )
        if db is not None:
            try:
                _closed_work(board, db)
                board.work_read = True
            except _READ_ERRORS:
                board.issue("work", "terminal_work_unavailable")
    _threads(board)
    for repo, (name, pin) in pins.items():
        try:
            if _pin(repo) == pin:
                continue
        except _READ_ERRORS:
            board.issue("inventory", "recheck_failed", {"id": "repo/" + name})
        else:
            board.issue("inventory", "changed_during_scan", {"id": "repo/" + name})
        for header in board.repos:
            if header["repo"] == name:
                header.update(
                    comparison_head=None,
                    comparison_source=None,
                    warnings=[],
                    ahead=None,
                    behind=None,
                )
        for u in board.units:
            if u.row["repo"] == name and "merge" in u.row:
                for key in (
                    "applied",
                    "thread",
                    "verify_run",
                    "review_run",
                    "dispatch_run",
                ):
                    u.row.pop(key, None)
                u.row.update(
                    merge=None,
                    conflicts=[],
                    ahead=None,
                    based_on_main=None,
                    fast_forward=None,
                    patch_equivalent=None,
                    receipts=[],
                )
    return board.result()


def _text(value: object) -> str:
    return json.dumps(str(value), ensure_ascii=True)[1:-1]


def _checkout_text(row: Row) -> str:
    if not row.get("checkout"):
        return "no checkout"
    location = row["location"]
    label = f"worktree #{location}" if isinstance(location, int) else _text(location)
    return f"{row['checkout']} at {label}"


def render(board: Row) -> str:
    out: list[str] = list(board.get("waiting_tickets", []))
    by_repo: dict[str, list[str]] = defaultdict(list)
    for unit in board["units"]:
        row: Row = unit
        label = row.get("branch") or row["id"].partition("/")[2]
        parts = [_text(label)]
        if "tip" in row:
            parts.extend(
                [
                    (row.get("tip") or "?")[:10],
                    f"+{row['ahead'] if row.get('ahead') is not None else '?'}",
                    _checkout_text(row),
                ]
            )
            if row.get("ahead") == 0:
                parts.append("contained")
            elif row.get("based_on_main") is not None:
                parts.append("based on line" if row["based_on_main"] else "behind")
            if row.get("patch_equivalent"):
                parts.append("patch-equivalent (advisory)")
            parts.append(
                "fast-forward"
                if row.get("fast_forward") and row.get("merge") == "clean"
                else "merge " + (row.get("merge") or "?")
            )
            if row.get("conflicts"):
                parts.append(json.dumps(row["conflicts"]))
            if row.get("applied"):
                parts.append("landed, source kept")
            if row.get("locked"):
                parts.append("locked")
        if row["kind"] == "claim":
            parts.append(
                f"{row['claimed_paths']} claimed · newest {row['age_seconds']}s ago"
            )
        for r in row["receipts"]:
            result = ("pass" if r.get("ok") else "fail") if "ok" in r else ""
            steps = ", ".join(
                f"{_text(s['name'])} {_text(s['status'])}" for s in r.get("steps", [])
            )
            parts.append(
                " ".join(
                    filter(
                        None,
                        [
                            r["kind"],
                            "linked to a different tree"
                            if r["match"] == "different"
                            else r["match"],
                            result,
                            _text(r["verdict"]) if r.get("verdict") else "",
                            steps,
                            "expired" if r.get("expired") else "",
                        ],
                    )
                )
            )
        for item in row["work"]:
            parts.append(f"{_text(item['id'])} {_text(item['status'])}")
        if thread := row.get("thread"):
            parts.append(
                f"{thread['role']} {thread['ref']} {_text(thread.get('line') or '?')} {_text(thread.get('status', '?'))} {thread.get('at') or '?'}"
            )
        by_repo[row["repo"]].append("  " + " · ".join(parts))
    for repo in board["repos"]:
        source = repo["comparison_source"]
        comparison = "comparison unavailable"
        if source:
            tip = (
                "cached " + _text(repo["remote"])
                if source.endswith("cached")
                else "local " + _text(repo["main"])
            )
            comparison = "units measured against " + tip
            if source.startswith("fallback_"):
                comparison += " (fallback)"
        out.append(
            f"{_text(repo['repo'])} · {_text(repo['main'] or '?')} · {_text(repo['remote'] or '?')} cached "
            f"+{repo['ahead'] if repo['ahead'] is not None else '?'}/-{repo['behind'] if repo['behind'] is not None else '?'}"
            f" · {_checkout_text(repo)} · {comparison}"
        )
        for warning in repo["warnings"]:
            out.append(f"  ! {warning['code']} · {warning['message']}")
            out.append(f"    {warning['next_command']}")
        for line in repo["other_lines"]:
            out.append(f"  line {_text(line['branch'])} · {_checkout_text(line)}")
        out.extend(by_repo.pop(repo["repo"], []))
    for rows in by_repo.values():
        out.extend(rows)
    if board["run_sync_at"]:
        out.append("Runs last recorded " + board["run_sync_at"])
    work_text = (
        "work items unknown"
        if board["work_count"] is None
        else f"{board['work_count']} work items"
    )
    out.append(f"{work_text} · {board['unknown_count']} unknowns")
    for issue in board["unknowns"]:
        if issue["reason"] == "t3_run_source_missing":
            out.append("Thread details unavailable (no trusted local T3 source).")
        elif issue["reason"] == "scratch_missing":
            out.append(
                f"  ? {_text(issue['scope'])} merge unavailable because the preview scratch directory is missing."
            )
        else:
            out.append(
                f"  ? {_text(issue['scope'])} {issue['field']} {issue['reason']}"
            )
    if any(i["reason"] == "name_unreadable" for i in board["unknowns"]):
        out.append("  How a branch comes back that Git cannot read: harness radar")
    if any(i["reason"] == "merge_failed" for i in board["unknowns"]):
        if old := git_version.too_old():
            out.append("  " + old)
    return "\n".join(out)
