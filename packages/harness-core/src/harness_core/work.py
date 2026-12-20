"""Unified work-item lifecycle backed by Colophon as single source of truth.

Lifecycle:
  harness work start   — create or bind a Colophon ticket, associate thread/worktree/branch
  harness work status  — show Colophon connectivity, local active work, and remote open issues
  harness work verify  — run Tree-SHA verified checks and attach receipt to active work item
  harness work submit  — run strict land-check, post leak-screened receipt + review ref to ticket
  harness work land    — record landed commit SHA + receipt on ticket, transition state, release claims/locks/migrations
  harness work done    — mark work item done and release Radar claims
  harness work sync    — flush offline-queued items/comments to Colophon and refresh remote statuses
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, cast

from harness_core import (
    colophon_tickets,
    files,
    leak,
    locks,
    paths,
    radar,
    receipts,
    telemetry,
    verify,
)
from harness_core.errors import HarnessError

_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")

_DDL: Final = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS work_items(
  id TEXT PRIMARY KEY,
  colophon_key TEXT NOT NULL DEFAULT '',
  colophon_workspace_id TEXT NOT NULL DEFAULT '',
  project_key TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'in_progress',
  thread_id TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  checkout TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',
  repo TEXT NOT NULL DEFAULT '',
  files_json TEXT NOT NULL DEFAULT '[]',
  last_receipt_id TEXT NOT NULL DEFAULT '',
  last_tree_sha TEXT NOT NULL DEFAULT '',
  last_review_ref TEXT NOT NULL DEFAULT '',
  landed_sha TEXT NOT NULL DEFAULT '',
  synced INTEGER NOT NULL DEFAULT 0,
  pending_sync_json TEXT NOT NULL DEFAULT '[]',
  version INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS work_items_thread ON work_items(thread_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS work_items_colophon ON work_items(colophon_key);
CREATE INDEX IF NOT EXISTS work_items_status ON work_items(status, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS work_items_pending_queue
  ON work_items(updated_at ASC, id ASC)
  WHERE synced = 0 AND pending_sync_json != '[]';
CREATE INDEX IF NOT EXISTS work_items_active_refresh
  ON work_items(updated_at ASC, id ASC)
  WHERE status NOT IN ('done', 'landed') AND colophon_key != '';

CREATE TABLE IF NOT EXISTS work_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  work_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  meta_json TEXT NOT NULL DEFAULT '{}',
  created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS work_events_work ON work_events(work_id, created_at DESC);
"""


def db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "work" / (radar.workspace_id(workspace) + ".sqlite3")


@contextmanager
def open_db(config: paths.HarnessPaths, workspace: Path, *, write: bool = False) -> Any:
    path = db_path(config, workspace)
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    uri = f"file:{path}?mode={'rwc' if write else 'ro'}"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if write:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_DDL)
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(work_items)").fetchall()
            }
            if "version" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
                )
            if "colophon_workspace_id" not in cols:
                conn.execute(
                    "ALTER TABLE work_items ADD COLUMN colophon_workspace_id TEXT NOT NULL DEFAULT ''"
                )
            # Remove legacy non-partial `work_items_synced` index so SQLite always seeks `work_items_pending_queue`.
            conn.execute("DROP INDEX IF EXISTS work_items_synced")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def _read_meta(conn: sqlite3.Connection | None) -> dict[str, str]:
    if conn is None:
        return {}
    try:
        return {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM meta")
        }
    except sqlite3.Error:
        return {}


def configure(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    project_key: str | None = None,
    land_transition: str | None = None,
) -> dict[str, str]:
    """Save workspace-level work settings (project key, default landing transition)."""
    pairs: list[tuple[str, str]] = []
    if project_key is not None:
        clean = project_key.strip().upper()
        if clean and not colophon_tickets.PROJECT_KEY_RE.fullmatch(clean):
            raise HarnessError("invalid_project_key", detail={"project": project_key})
        pairs.append(("project_key", clean))
    if land_transition is not None:
        pairs.append(("land_transition", land_transition.strip()))
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        if pairs:
            conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                pairs,
            )
        return _read_meta(conn)


def _current_git_context(workspace: Path) -> tuple[str, str]:
    repos = radar.discover_repos(workspace)
    if not repos:
        return "", ""
    st = radar.git_repo_status(repos[0], workspace)
    return st.name, st.branch


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    def _load_list(val: object) -> list[Any]:
        try:
            parsed = json.loads(str(val))
            return cast(list[Any], parsed) if isinstance(parsed, list) else []
        except ValueError:
            return []

    return {
        "id": str(row["id"]),
        "colophon_key": str(row["colophon_key"]),
        "colophon_workspace_id": (
            str(row["colophon_workspace_id"])
            if "colophon_workspace_id" in row.keys()
            else ""
        ),
        "project_key": str(row["project_key"]),
        "title": str(row["title"]),
        "status": str(row["status"]),
        "thread_id": str(row["thread_id"]),
        "provider": str(row["provider"]),
        "checkout": str(row["checkout"]),
        "branch": str(row["branch"]),
        "repo": str(row["repo"]),
        "files": [str(f) for f in _load_list(row["files_json"])],
        "last_receipt_id": str(row["last_receipt_id"]),
        "last_tree_sha": str(row["last_tree_sha"]),
        "last_review_ref": str(row["last_review_ref"]),
        "landed_sha": str(row["landed_sha"]),
        "synced": bool(row["synced"]),
        "pending_sync": _load_list(row["pending_sync_json"]),
        "version": int(row["version"]) if "version" in row.keys() else 1,
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _slug_local_id(title: str, ts: int, *, thread_id: str = "") -> str:
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")[:24] or "item"
    nonce = os.urandom(4).hex()
    suffix = hashlib.sha256(f"{title}:{thread_id}:{ts}:{nonce}".encode()).hexdigest()[
        :8
    ]
    return f"LOCAL-{slug}-{suffix}"


def _assert_colophon_workspace_match(
    expected_ws_id: str,
    live_ws_id: str,
    *,
    work_id: str,
) -> None:
    """Fail-closed: reject cross-workspace delivery if bound workspace differs OR live workspace is unverified."""
    exp = expected_ws_id.strip()
    live = live_ws_id.strip()
    if exp and (not live or exp != live):
        raise HarnessError(
            "colophon_workspace_mismatch",
            detail={
                "work_id": work_id,
                "expected_workspace_id": exp,
                "authenticated_workspace_id": live or "(unverified)",
            },
        )


def _idempotency_key(seed: str) -> str:
    return "harness-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _conversation_ref(actor: radar.Actor) -> dict[str, str] | None:
    if actor.steerable:
        return {"kind": "t3", "thread_id": actor.thread_id}
    if actor.provider in ("codex", "claude", "antigravity"):
        return {
            "kind": "native",
            "provider": actor.provider,
            "session_id": actor.thread_id,
        }
    return None


def _resolve_active_item(
    conn: sqlite3.Connection,
    actor: radar.Actor,
    work_id: str = "",
) -> dict[str, Any]:
    if work_id.strip():
        key = work_id.strip()
        row = conn.execute(
            "SELECT * FROM work_items WHERE id = ? OR colophon_key = ? LIMIT 1",
            (key, key.upper()),
        ).fetchone()
    else:
        # Never silently hijack another thread's work item; require explicit `work_id` cross-thread!
        row = conn.execute(
            "SELECT * FROM work_items "
            "WHERE thread_id = ? AND status NOT IN ('done', 'landed') "
            "ORDER BY updated_at DESC LIMIT 1",
            (actor.thread_id,),
        ).fetchone()
    if row is None:
        raise HarnessError(
            "work_item_not_found",
            detail={
                "work_id": work_id
                or f"(no active work for thread {actor.thread_id}; pass an explicit work_id to target another thread's item)"
            },
        )
    return _row_to_item(row)


def _match_transition(
    issue: dict[str, Any] | None, requested: str
) -> tuple[str | None, int | None]:
    """Match a requested transition id/name/target-state against live issue transitions."""
    if not issue or not requested.strip():
        return None, None
    want = requested.strip().lower()
    raw_ver = issue.get("version")
    ver = int(raw_ver) if isinstance(raw_ver, int) else None
    transitions = cast(list[Any], issue.get("transitions") or [])
    for tr in transitions:
        if not isinstance(tr, dict):
            continue
        tr_dict = cast(dict[str, Any], tr)
        tid = str(tr_dict.get("id", "")).strip()
        name = str(tr_dict.get("name", "")).strip().lower()
        to_state = str(tr_dict.get("to", "")).strip().lower()
        to_cat = str(tr_dict.get("to_category", "")).strip().lower()
        if want in (tid.lower(), name, to_state, to_cat):
            return tid or str(tr_dict.get("name", "")), ver
    return None, ver


def start_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    title: str = "",
    ticket_key: str = "",
    project_key: str = "",
    raw_files: Sequence[str] = (),
    issue_type: str = "",
    priority: str = "",
    description: str = "",
    offline: bool = False,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Start a work item by binding an existing Colophon ticket or creating one (with offline fallback)."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    clean_ticket = ticket_key.strip().upper()
    clean_title = " ".join(title.split()).strip()
    if not clean_ticket and not clean_title:
        raise HarnessError("work_title_or_ticket_required")

    norm_files = sorted(
        {
            p
            for raw in raw_files
            if (p := radar.normalize_claim_path(ws, raw)) is not None
        }
    )
    repo_name, branch_name = _current_git_context(ws)
    checkout = radar.checkout_label(ws)

    with open_db(config, ws, write=False) as ro_conn:
        meta = _read_meta(ro_conn)
    saved_proj = meta.get("project_key", "")
    saved_col_ws = meta.get("colophon_workspace_id", "")

    status = (
        colophon_tickets.ColophonStatus(False, False, False, reason="offline requested")
        if offline
        else colophon_tickets.whoami(binary=colophon_bin)
    )
    online = status.authenticated and status.tickets_enabled
    item_col_ws = status.workspace_id.strip() if online else saved_col_ws
    projects = (
        colophon_tickets.list_projects(binary=colophon_bin)
        if online and not clean_ticket
        else []
    )
    resolved_proj, proj_source = colophon_tickets.discover_project(
        ws, explicit=project_key, saved=saved_proj, projects=projects
    )

    colophon_key = clean_ticket
    synced = False
    pending_sync: list[dict[str, Any]] = []
    remote_status = "in_progress"
    warning = ""

    if clean_ticket:
        if not resolved_proj and "-" in clean_ticket:
            resolved_proj = clean_ticket.split("-", 1)[0]
        if online:
            viewed = colophon_tickets.view_issue(clean_ticket, binary=colophon_bin)
            if viewed is not None:
                clean_title = clean_title or str(viewed.get("summary", clean_ticket))
                remote_status = str(viewed.get("status", "in_progress"))
                resolved_proj = str(viewed.get("project", resolved_proj))
                synced = True
            else:
                clean_title = clean_title or clean_ticket
                warning = f"Could not fetch {clean_ticket} from Colophon; bound locally for later sync."
        else:
            clean_title = clean_title or clean_ticket
            # Offline bind has no outbound create/comment mutation yet; mark synced=True with empty queue
            # so empty-queue bound items never starve real outbound ops in `sync_work`!
            synced = True
            warning = (
                f"Colophon unavailable ({status.reason}); bound {clean_ticket} locally."
            )
    else:
        # Creating a new ticket: always leak-scan outbound title/description even in offline mode.
        colophon_tickets.ensure_no_leaks(
            [("summary", clean_title), ("description", description)],
            ruleset=ruleset,
        )
        if online and resolved_proj:
            idem = _idempotency_key(f"create:{resolved_proj}:{clean_title}:{ts // 60}")
            created = colophon_tickets.create_issue(
                resolved_proj,
                clean_title,
                issue_type=issue_type,
                priority=priority,
                description=description,
                conversation=_conversation_ref(actor),
                idempotency_key=idem,
                ruleset=ruleset,
                binary=colophon_bin,
            )
            colophon_key = str(created["key"]).upper()
            synced = True
        else:
            reason = (
                status.reason
                if not online
                else "no Colophon project key configured (.harness.toml or --project)"
            )
            warning = f"Created local work item (pending Colophon sync: {reason})."
            pending_sync.append(
                {
                    "op_id": _idempotency_key(
                        f"op-create:{resolved_proj}:{clean_title}:{actor.thread_id}:{ts}"
                    ),
                    "op": "create",
                    "project_key": resolved_proj,
                    "colophon_workspace_id": item_col_ws,
                    "summary": clean_title,
                    "issue_type": issue_type,
                    "priority": priority,
                    "description": description,
                    "ts": ts,
                }
            )

    work_id = colophon_key or _slug_local_id(clean_title, ts, thread_id=actor.thread_id)
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        if item_col_ws:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('colophon_workspace_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=CASE WHEN meta.value='' THEN excluded.value ELSE meta.value END",
                (item_col_ws,),
            )
        existing = conn.execute(
            "SELECT * FROM work_items WHERE id = ? OR (colophon_key != '' AND colophon_key = ?) LIMIT 1",
            (work_id, colophon_key),
        ).fetchone()
        if existing is not None:
            work_id = str(existing["id"])
            existing_ws = (
                str(existing["colophon_workspace_id"]).strip()
                if "colophon_workspace_id" in existing.keys()
                else ""
            )
            if existing_ws and item_col_ws and existing_ws != item_col_ws:
                raise HarnessError(
                    "colophon_workspace_mismatch",
                    detail={
                        "work_id": work_id,
                        "expected_workspace_id": existing_ws,
                        "authenticated_workspace_id": item_col_ws,
                    },
                )
            old_files = json.loads(str(existing["files_json"]))
            merged_files = sorted(
                set(
                    [str(f) for f in cast(list[Any], old_files)]
                    if isinstance(old_files, list)
                    else []
                )
                | set(norm_files)
            )
            conn.execute(
                """UPDATE work_items
                   SET title=?, status='in_progress', thread_id=?, provider=?,
                       checkout=?, branch=?, repo=?, files_json=?,
                       colophon_workspace_id=CASE WHEN colophon_workspace_id='' THEN ? ELSE colophon_workspace_id END,
                       synced=CASE WHEN ? = 1 AND pending_sync_json = '[]' THEN 1 ELSE synced END,
                       version=version + 1,
                       updated_at=?
                   WHERE id=?""",
                (
                    clean_title or str(existing["title"]),
                    actor.thread_id,
                    actor.provider,
                    checkout,
                    branch_name,
                    repo_name,
                    json.dumps(merged_files),
                    item_col_ws,
                    1 if synced else 0,
                    ts,
                    work_id,
                ),
            )
        else:
            conn.execute(
                """INSERT INTO work_items(
                     id, colophon_key, colophon_workspace_id, project_key, title, status, thread_id, provider,
                     checkout, branch, repo, files_json, synced, pending_sync_json,
                     created_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    work_id,
                    colophon_key,
                    item_col_ws,
                    resolved_proj,
                    clean_title,
                    remote_status or "in_progress",
                    actor.thread_id,
                    actor.provider,
                    checkout,
                    branch_name,
                    repo_name,
                    json.dumps(norm_files),
                    1 if synced else 0,
                    json.dumps(pending_sync),
                    ts,
                    ts,
                ),
            )
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) VALUES(?, ?, ?, ?, ?)",
            (
                work_id,
                "start",
                f"Started {work_id} on {checkout} ({branch_name or 'no-branch'})",
                json.dumps({"synced": synced, "project_source": proj_source}),
                ts,
            ),
        )
        row = conn.execute(
            "SELECT * FROM work_items WHERE id = ?", (work_id,)
        ).fetchone()
        assert row is not None
        item = _row_to_item(row)

    collisions: list[dict[str, Any]] = []
    if norm_files:
        _, cols = radar.claim_paths(
            config,
            ws,
            actor,
            norm_files,
            goal=f"work:{work_id} {item['title']}",
            source="manual",
            now=ts,
        )
        collisions = [
            {"path": c.path, "thread_id": c.thread_id, "provider": c.provider}
            for c in cols
        ]

    telemetry.record(
        config,
        ws,
        actor,
        "work_started",
        ok=True,
        meta={
            "work_id": work_id,
            "colophon_key": colophon_key,
            "colophon_synced": synced,
        },
        now=ts,
    )
    return {
        "ok": True,
        "item": item,
        "project_key": resolved_proj,
        "project_source": proj_source,
        "colophon_connected": online,
        "warning": warning,
        "radar_collisions": collisions,
    }


def status_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    project_key: str = "",
    include_remote: bool = True,
    limit: int = 25,
    colophon_bin: str | None = None,
) -> dict[str, Any]:
    """Read-only unified status: Colophon connectivity, local active work items, and remote issues."""
    ws = workspace.resolve()
    local_items: list[dict[str, Any]] = []
    saved_proj = ""
    with open_db(config, ws, write=False) as conn:
        if conn is not None:
            meta = _read_meta(conn)
            saved_proj = meta.get("project_key", "")
            rows = conn.execute(
                "SELECT * FROM work_items WHERE status NOT IN ('done', 'landed') "
                "ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            local_items = [_row_to_item(r) for r in rows]

    status = colophon_tickets.whoami(binary=colophon_bin)
    online = status.authenticated and status.tickets_enabled
    projects = colophon_tickets.list_projects(binary=colophon_bin) if online else []
    resolved_proj, proj_source = colophon_tickets.discover_project(
        ws, explicit=project_key, saved=saved_proj, projects=projects
    )

    remote_issues: list[dict[str, Any]] = []
    if include_remote and online and resolved_proj:
        raw_issues = colophon_tickets.list_issues(
            resolved_proj, limit=limit, binary=colophon_bin
        )
        for iss in raw_issues:
            cat = str(iss.get("status_category", "")).lower()
            if cat == "done":
                continue
            remote_issues.append(
                {
                    "key": str(iss.get("key", "")),
                    "summary": str(iss.get("summary", "")),
                    "status": str(iss.get("status", "")),
                    "status_category": cat,
                    "priority": str(iss.get("priority", "")),
                    "updated_at": str(iss.get("updated_at", "")),
                }
            )

    return {
        "ok": True,
        "workspace": str(ws),
        "canonical_workspace": str(radar.canonical_workspace(ws)),
        "actor": actor.thread_id,
        "colophon": status.to_dict(),
        "project_key": resolved_proj,
        "project_source": proj_source,
        "available_projects": projects,
        "local_items": local_items,
        "remote_open_issues": remote_issues,
    }


def verify_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    raw_paths: Sequence[str] = (),
    run_tests: bool = True,
    fix_format: bool = False,
    use_cache: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Run Tree-SHA verified checks and attach the verification receipt to the active work item."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    item: dict[str, Any] | None = None
    with open_db(config, ws, write=False) as conn:
        if conn is not None:
            try:
                item = _resolve_active_item(conn, actor, work_id)
            except HarnessError:
                if work_id.strip():
                    raise
                item = None

    target_paths: list[str] = list(raw_paths)
    if not target_paths and item is not None:
        target_paths = list(cast(list[str], item["files"]))
    rep = verify.verify_changed(
        config,
        ws,
        actor,
        target_paths,
        run_tests=run_tests,
        fix_format=fix_format,
        use_cache=use_cache,
    )
    if item is not None and rep.get("receipt_id"):
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            conn.execute(
                "UPDATE work_items SET last_receipt_id=?, last_tree_sha=?, updated_at=? WHERE id=?",
                (
                    str(rep["receipt_id"]),
                    str(rep.get("tree_sha") or ""),
                    ts,
                    item["id"],
                ),
            )
            conn.execute(
                "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) VALUES(?, ?, ?, ?, ?)",
                (
                    item["id"],
                    "verify",
                    f"verify={'OK' if rep['ok'] else 'FAIL'} receipt={rep['receipt_id']} cached={rep['cached']}",
                    json.dumps(
                        {
                            "ok": rep["ok"],
                            "receipt_id": rep["receipt_id"],
                            "tree_sha": rep.get("tree_sha"),
                            "cached": rep["cached"],
                        }
                    ),
                    ts,
                ),
            )
    return {
        "ok": bool(rep["ok"]),
        "work_id": item["id"] if item else "",
        "colophon_key": item["colophon_key"] if item else "",
        "verify": rep,
    }


def _format_receipt_comment(
    *,
    action: str,
    item: dict[str, Any],
    receipt: dict[str, Any] | None,
    visual_receipt: dict[str, Any] | None = None,
    review_ref: str = "",
    landed_sha: str = "",
    note: str = "",
) -> str:
    lines: list[str] = [f"**Harness {action}** (`{item['id']}`)"]
    if landed_sha:
        lines.append(f"- Landed commit: `{landed_sha}`")
    if item.get("branch"):
        lines.append(
            f"- Branch/checkout: `{item['branch']}` ({item.get('checkout', 'root')})"
        )
    if receipt:
        lines.append(
            f"- Verification receipt: `{receipt.get('receipt_id', '')}` "
            f"(tree `{str(receipt.get('tree_sha', ''))[:12]}`, "
            f"tests={'yes' if receipt.get('run_tests') else 'no'}, "
            f"cached={'yes' if receipt.get('cached') else 'no'})"
        )
    if visual_receipt:
        v_routes = ", ".join(cast(list[str], visual_receipt.get("routes", []))[:6])
        v_rev = str(visual_receipt.get("review_verdict", "pending"))
        if visual_receipt.get("reviewer_provider"):
            v_rev = f"{v_rev} by {visual_receipt['reviewer_provider']}"
        lines.append(
            f"- Visual proof receipt: `{visual_receipt.get('visual_id', '')}` "
            f"(routes: {v_routes or 'none'}, capture={'OK' if visual_receipt.get('ok') else 'FAIL'}, "
            f"review={v_rev})"
        )
    if review_ref.strip():
        lines.append(f"- Review packet/ref: {review_ref.strip()}")
    if note.strip():
        lines.append(f"- Note: {note.strip()}")
    return "\n".join(lines)


def submit_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    raw_paths: Sequence[str] = (),
    review_ref: str = "",
    reviewer_provider: str = "",
    reviewer_model: str = "",
    note: str = "",
    strict: bool = False,
    publish_comment: bool = True,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Run pre-landing check with Tree-SHA receipt reuse and attach receipt/review ref to Colophon."""
    from harness_core import consult as consult_mod

    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            raise HarnessError("work_item_not_found")
        item = _resolve_active_item(conn, actor, work_id)

    target_paths = list(raw_paths) or list(cast(list[str], item["files"]))
    review_record: dict[str, Any] | None = None
    if reviewer_provider.strip():
        review_record = consult_mod.record_review_outcome(
            config,
            ws,
            actor,
            raw_paths=target_paths,
            reviewer_provider=reviewer_provider,
            reviewer_model=reviewer_model,
            verdict="pass",
            summary=review_ref or note,
            now=ts,
        )
    lc = radar.land_check(
        config,
        ws,
        actor,
        target_paths,
        ruleset=ruleset,
        include_sensors=True,
        strict=strict,
        use_receipt=True,
        now=ts,
    )
    if not lc["ok"]:
        return {
            "ok": False,
            "work_id": item["id"],
            "colophon_key": item["colophon_key"],
            "land_check": lc,
            "review_receipt": review_record or lc.get("review_receipt"),
            "consult_target": lc.get("consult_target"),
            "comment_posted": False,
        }

    rcpt = cast(dict[str, Any] | None, lc.get("receipt"))
    vis_gate = cast(dict[str, Any] | None, lc.get("visual_proof"))
    vis_rcpt = (
        cast(dict[str, Any] | None, vis_gate.get("visual_receipt"))
        if vis_gate is not None
        else None
    )
    if vis_rcpt is None and rcpt and rcpt.get("tree_sha"):
        vis_rcpt = receipts.latest_visual_receipt(
            config, ws, tree_sha=str(rcpt.get("tree_sha", ""))
        )
    comment_body = _format_receipt_comment(
        action="submit",
        item=item,
        receipt=rcpt,
        visual_receipt=vis_rcpt,
        review_ref=review_ref,
        note=note,
    )
    # Always run outbound leak check before posting or queueing.
    colophon_tickets.ensure_no_leaks(
        [("submit_comment", comment_body)], ruleset=ruleset
    )

    comment_posted = False
    queued_sync = False
    new_pending_op: dict[str, Any] | None = None
    expected_col_ws = str(item.get("colophon_workspace_id") or "")
    if publish_comment:
        if item["colophon_key"]:
            status = colophon_tickets.whoami(binary=colophon_bin)
            if status.authenticated and status.tickets_enabled:
                _assert_colophon_workspace_match(
                    expected_col_ws, status.workspace_id, work_id=str(item["id"])
                )
                idem = _idempotency_key(
                    f"submit:{item['colophon_key']}:{rcpt['receipt_id'] if rcpt else ''}:{review_ref}:{ts // 60}"
                )
                colophon_tickets.comment_issue(
                    item["colophon_key"],
                    comment_body,
                    idempotency_key=idem,
                    ruleset=ruleset,
                    binary=colophon_bin,
                )
                comment_posted = True
            else:
                new_pending_op = {
                    "op_id": _idempotency_key(
                        f"op-comment:{item['id']}:{rcpt['receipt_id'] if rcpt else ''}:{review_ref}:{ts}"
                    ),
                    "op": "comment",
                    "colophon_workspace_id": expected_col_ws,
                    "body": comment_body,
                    "ts": ts,
                }
                queued_sync = True
        else:
            # Offline-created local work item without a remote key yet: ALWAYS queue outbound comment
            # against the stable local work ID so `work sync` replays it right after creating the issue!
            new_pending_op = {
                "op_id": _idempotency_key(
                    f"op-comment:{item['id']}:{rcpt['receipt_id'] if rcpt else ''}:{review_ref}:{ts}"
                ),
                "op": "comment",
                "colophon_workspace_id": expected_col_ws,
                "body": comment_body,
                "ts": ts,
            }
            queued_sync = True

    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        cur_row = conn.execute(
            "SELECT pending_sync_json FROM work_items WHERE id = ?", (item["id"],)
        ).fetchone()
        cur_pending = (
            _row_to_item(
                conn.execute(
                    "SELECT * FROM work_items WHERE id = ?", (item["id"],)
                ).fetchone()
            )["pending_sync"]
            if cur_row is not None
            else list(cast(list[dict[str, Any]], item["pending_sync"]))
        )
        if new_pending_op is not None:
            cur_pending.append(new_pending_op)
        conn.execute(
            """UPDATE work_items
               SET status='submitted',
                   last_receipt_id=CASE WHEN ? != '' THEN ? ELSE last_receipt_id END,
                   last_tree_sha=CASE WHEN ? != '' THEN ? ELSE last_tree_sha END,
                   last_review_ref=CASE WHEN ? != '' THEN ? ELSE last_review_ref END,
                   pending_sync_json=?,
                   synced=CASE WHEN ? = 1 THEN 0 ELSE synced END,
                   version=version + 1,
                   updated_at=?
               WHERE id=?""",
            (
                str(rcpt["receipt_id"]) if rcpt else "",
                str(rcpt["receipt_id"]) if rcpt else "",
                str(rcpt["tree_sha"]) if rcpt else "",
                str(rcpt["tree_sha"]) if rcpt else "",
                review_ref.strip(),
                review_ref.strip(),
                json.dumps(cur_pending),
                1 if queued_sync else 0,
                ts,
                item["id"],
            ),
        )
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) VALUES(?, ?, ?, ?, ?)",
            (
                item["id"],
                "submit",
                f"Submitted {item['id']} (posted={comment_posted}, queued={queued_sync})",
                json.dumps(
                    {
                        "receipt_id": rcpt["receipt_id"] if rcpt else "",
                        "review_ref": review_ref.strip(),
                    }
                ),
                ts,
            ),
        )

    telemetry.record(
        config,
        ws,
        actor,
        "work_submitted",
        ok=True,
        meta={
            "work_id": item["id"],
            "colophon_synced": comment_posted,
            "receipt_hit": bool(rcpt and rcpt.get("cached")),
        },
        now=ts,
    )
    return {
        "ok": True,
        "work_id": item["id"],
        "colophon_key": item["colophon_key"],
        "land_check": lc,
        "review_receipt": review_record or lc.get("review_receipt"),
        "consult_target": lc.get("consult_target"),
        "high_risk_paths": lc.get("high_risk_paths", []),
        "same_provider_review_warning": lc.get("same_provider_review_warning", ""),
        "comment_posted": comment_posted,
        "queued_sync": queued_sync,
    }


def _release_thread_resources(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    item_files: Sequence[str],
) -> dict[str, int]:
    """Automatically release Radar claims, owned singleton locks, and owned migration slots on land."""
    released_claims = radar.release_paths(
        config, workspace, actor.thread_id, item_files or None
    )
    released_locks = 0
    for lk in locks.list_locks(config, workspace):
        if lk["owner_thread"] == actor.thread_id:
            res = locks.release_lock(config, workspace, actor, str(lk["name"]))
            if res.get("released"):
                released_locks += 1
    landed_migrations = 0
    for mig in locks.list_migrations(config, workspace):
        if mig["owner_thread"] == actor.thread_id:
            res = locks.close_migration_slot(
                config,
                workspace,
                actor,
                str(mig["revision"]),
                repo_rel=str(mig["repo"]),
                status="landed",
            )
            landed_migrations += int(res.get("updated", 0))
    return {
        "radar_claims": released_claims,
        "locks": released_locks,
        "migrations": landed_migrations,
    }


def land_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    landed_sha: str = "",
    note: str = "",
    transition: str = "",
    release_resources: bool = True,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Record landed commit + receipt on Colophon ticket, transition state, and release claims/locks/migrations."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            raise HarnessError("work_item_not_found")
        meta = _read_meta(conn)
        item = _resolve_active_item(conn, actor, work_id)

    ws_cfg = colophon_tickets.read_workspace_config(ws)
    target_transition = (
        transition.strip()
        or str(ws_cfg.get("land_transition", "")).strip()
        or meta.get("land_transition", "").strip()
    )
    receipt_summary: dict[str, Any] | None = None
    if item["last_receipt_id"]:
        stored_rcpt = receipts.get_receipt(config, ws, str(item["last_receipt_id"]))
        if stored_rcpt is not None:
            receipt_summary = {
                "receipt_id": stored_rcpt["receipt_id"],
                "tree_sha": stored_rcpt["tree_sha"],
                "run_tests": bool(stored_rcpt["run_tests"]),
                "cached": False,
            }
        else:
            receipt_summary = {
                "receipt_id": item["last_receipt_id"],
                "tree_sha": item["last_tree_sha"],
                "run_tests": False,
                "cached": False,
            }
    vis_rcpt: dict[str, Any] | None = None
    if landed_sha.strip():
        for r in radar.discover_repos(ws):
            l_tree = receipts.git_tree_sha_for_commit(r, landed_sha.strip())
            if l_tree:
                r_key = receipts.canonical_repo_key(r, ws)
                cand = receipts.latest_visual_receipt(
                    config, ws, repo=r_key, tree_sha=l_tree
                )
                if cand is not None:
                    vis_rcpt = cand
                    break
    elif receipt_summary and receipt_summary.get("tree_sha"):
        vis_rcpt = receipts.latest_visual_receipt(
            config, ws, tree_sha=str(receipt_summary.get("tree_sha", ""))
        )
    comment_body = _format_receipt_comment(
        action="land",
        item=item,
        receipt=receipt_summary,
        visual_receipt=vis_rcpt,
        review_ref=item["last_review_ref"],
        landed_sha=landed_sha,
        note=note,
    )
    colophon_tickets.ensure_no_leaks([("land_comment", comment_body)], ruleset=ruleset)

    comment_posted = False
    transitioned_to = ""
    queued_sync = False
    new_pending_op: dict[str, Any] | None = None
    expected_col_ws = str(item.get("colophon_workspace_id") or "")

    if item["colophon_key"]:
        status = colophon_tickets.whoami(binary=colophon_bin)
        if status.authenticated and status.tickets_enabled:
            _assert_colophon_workspace_match(
                expected_col_ws, status.workspace_id, work_id=str(item["id"])
            )
            idem = _idempotency_key(
                f"land:{item['colophon_key']}:{landed_sha}:{item['last_receipt_id']}:{ts // 60}"
            )
            moved = False
            if target_transition:
                live = colophon_tickets.view_issue(
                    item["colophon_key"], binary=colophon_bin
                )
                matched_id, ver = _match_transition(live, target_transition)
                if matched_id:
                    colophon_tickets.move_issue(
                        item["colophon_key"],
                        matched_id,
                        comment=comment_body,
                        if_version=ver,
                        idempotency_key=idem,
                        ruleset=ruleset,
                        binary=colophon_bin,
                    )
                    moved = True
                    comment_posted = True
                    transitioned_to = matched_id
            if not moved:
                colophon_tickets.comment_issue(
                    item["colophon_key"],
                    comment_body,
                    idempotency_key=idem,
                    ruleset=ruleset,
                    binary=colophon_bin,
                )
                comment_posted = True
        else:
            new_pending_op = {
                "op_id": _idempotency_key(
                    f"op-land:{item['id']}:{landed_sha}:{target_transition}:{ts}"
                ),
                "op": "land",
                "colophon_workspace_id": expected_col_ws,
                "body": comment_body,
                "transition": target_transition,
                "ts": ts,
            }
            queued_sync = True
    else:
        # Offline-created work item without remote key yet: queue land comment + transition in order!
        new_pending_op = {
            "op_id": _idempotency_key(
                f"op-land:{item['id']}:{landed_sha}:{target_transition}:{ts}"
            ),
            "op": "land",
            "colophon_workspace_id": expected_col_ws,
            "body": comment_body,
            "transition": target_transition,
            "ts": ts,
        }
        queued_sync = True

    released = (
        _release_thread_resources(config, ws, actor, cast(list[str], item["files"]))
        if release_resources
        else {"radar_claims": 0, "locks": 0, "migrations": 0}
    )

    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        live_row = conn.execute(
            "SELECT * FROM work_items WHERE id = ?", (item["id"],)
        ).fetchone()
        cur_pending = (
            _row_to_item(live_row)["pending_sync"]
            if live_row is not None
            else list(cast(list[dict[str, Any]], item["pending_sync"]))
        )
        if new_pending_op is not None:
            cur_pending.append(new_pending_op)
        conn.execute(
            """UPDATE work_items
               SET status='landed',
                   landed_sha=CASE WHEN ? != '' THEN ? ELSE landed_sha END,
                   pending_sync_json=?,
                   synced=CASE WHEN ? = 1 THEN 0 ELSE synced END,
                   version=version + 1,
                   updated_at=?
               WHERE id=?""",
            (
                landed_sha.strip(),
                landed_sha.strip(),
                json.dumps(cur_pending),
                1 if queued_sync else 0,
                ts,
                item["id"],
            ),
        )
        conn.execute(
            "INSERT INTO work_events(work_id, kind, summary, meta_json, created_at) VALUES(?, ?, ?, ?, ?)",
            (
                item["id"],
                "land",
                f"Landed {item['id']} sha={landed_sha or 'n/a'} transition={transitioned_to or 'none'}",
                json.dumps({"released": released, "posted": comment_posted}),
                ts,
            ),
        )

    telemetry.record(
        config,
        ws,
        actor,
        "work_landed",
        ok=True,
        meta={
            "work_id": item["id"],
            "colophon_synced": comment_posted,
            "transitioned": bool(transitioned_to),
        },
        now=ts,
    )
    return {
        "ok": True,
        "work_id": item["id"],
        "colophon_key": item["colophon_key"],
        "landed_sha": landed_sha,
        "comment_posted": comment_posted,
        "transitioned_to": transitioned_to,
        "queued_sync": queued_sync,
        "released": released,
    }


def done_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    work_id: str = "",
    note: str = "",
    transition: str = "",
    release_resources: bool = True,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Complete a work item cleanly, releasing Radar claims/locks and optionally updating Colophon."""
    res = land_work(
        config,
        workspace,
        actor,
        work_id=work_id,
        landed_sha="",
        note=note,
        transition=transition,
        release_resources=release_resources,
        ruleset=ruleset,
        colophon_bin=colophon_bin,
        now=now,
    )
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        conn.execute(
            "UPDATE work_items SET status='done', version=version + 1, updated_at=? WHERE id=?",
            (ts, res["work_id"]),
        )
    res["status"] = "done"
    return res


def _op_identity(op: dict[str, Any]) -> str:
    """Stable identity for acknowledging a single queued outbox operation."""
    oid = str(op.get("op_id", "")).strip()
    if oid:
        return oid
    return _idempotency_key(json.dumps(op, sort_keys=True, separators=(",", ":")))


def sync_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    project_key: str = "",
    limit: int = 50,
    refresh_remote: bool = True,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Flush bounded offline-queued Colophon ops with versioned acknowledgements and batched remote refresh."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    page_limit = max(1, min(200, limit))
    status = colophon_tickets.whoami(binary=colophon_bin)
    if not (status.authenticated and status.tickets_enabled):
        return {
            "ok": False,
            "connected": False,
            "reason": status.reason or "colophon not authenticated",
            "synced_items": 0,
            "refreshed": 0,
        }
    live_col_ws = status.workspace_id.strip()
    projects = colophon_tickets.list_projects(binary=colophon_bin)
    with open_db(config, ws, write=False) as ro_conn:
        if ro_conn is None:
            return {
                "ok": True,
                "connected": True,
                "synced_items": 0,
                "refreshed": 0,
            }
        meta = _read_meta(ro_conn)
        # Fair keyed-seek page over partial index `work_items_pending_queue` using SQLite row-value seek `(updated_at, id) > (?, ?)`:
        # guarantees O(1) seek cost regardless of history AND prevents a single failing item from starving items behind it!
        p_cur_ts = int(meta.get("pending_cursor_ts", "0") or "0")
        p_cur_id = meta.get("pending_cursor_id", "")
        if p_cur_ts > 0 or p_cur_id:
            pending_rows = [
                _row_to_item(r)
                for r in ro_conn.execute(
                    "SELECT * FROM work_items "
                    "WHERE synced = 0 AND pending_sync_json != '[]' "
                    "AND (updated_at, id) > (?, ?) "
                    "ORDER BY updated_at ASC, id ASC LIMIT ?",
                    (p_cur_ts, p_cur_id, page_limit),
                ).fetchall()
            ]
            if not pending_rows:
                pending_rows = [
                    _row_to_item(r)
                    for r in ro_conn.execute(
                        "SELECT * FROM work_items "
                        "WHERE synced = 0 AND pending_sync_json != '[]' "
                        "ORDER BY updated_at ASC, id ASC LIMIT ?",
                        (page_limit,),
                    ).fetchall()
                ]
        else:
            pending_rows = [
                _row_to_item(r)
                for r in ro_conn.execute(
                    "SELECT * FROM work_items "
                    "WHERE synced = 0 AND pending_sync_json != '[]' "
                    "ORDER BY updated_at ASC, id ASC LIMIT ?",
                    (page_limit,),
                ).fetchall()
            ]
        # Partial-index keyed row-value seek `(updated_at, id) > (?, ?)` over ONLY active items (constant O(1) VM steps!).
        cursor_ts = int(meta.get("refresh_cursor_ts", "0") or "0")
        cursor_id = meta.get("refresh_cursor_id", "")
        active_synced_rows: list[dict[str, Any]] = []
        if refresh_remote:
            if cursor_ts > 0 or cursor_id:
                active_synced_rows = [
                    _row_to_item(r)
                    for r in ro_conn.execute(
                        "SELECT * FROM work_items "
                        "WHERE status NOT IN ('done', 'landed') AND colophon_key != '' "
                        "AND (updated_at, id) > (?, ?) "
                        "ORDER BY updated_at ASC, id ASC LIMIT ?",
                        (cursor_ts, cursor_id, page_limit),
                    ).fetchall()
                ]
            if not active_synced_rows:
                active_synced_rows = [
                    _row_to_item(r)
                    for r in ro_conn.execute(
                        "SELECT * FROM work_items "
                        "WHERE status NOT IN ('done', 'landed') AND colophon_key != '' "
                        "ORDER BY updated_at ASC, id ASC LIMIT ?",
                        (page_limit,),
                    ).fetchall()
                ]

    default_proj, _ = colophon_tickets.discover_project(
        ws, explicit=project_key, saved=meta.get("project_key", ""), projects=projects
    )
    bound_ws_meta = meta.get("colophon_workspace_id", "").strip()

    synced_items = 0
    refreshed = 0
    errors: list[str] = []
    # Collect per-item delivery acknowledgements across the page, then commit in ONE O(1) SQL batch!
    delivered: list[tuple[str, str, str, str, set[str]]] = []

    # 1. Deliver bounded pending operations in FIFO order.
    for item in pending_rows:
        ckey = item["colophon_key"]
        pkey = item["project_key"] or default_proj
        item_col_ws = str(item.get("colophon_workspace_id") or bound_ws_meta).strip()
        if item_col_ws and (not live_col_ws or item_col_ws != live_col_ws):
            errors.append(f"{item['id']}: colophon_workspace_mismatch")
            continue
        pending = list(cast(list[dict[str, Any]], item["pending_sync"]))
        acked_ids: set[str] = set()
        changed = False

        for op in pending:
            kind = str(op.get("op", ""))
            op_id = _op_identity(op)
            op_col_ws = str(op.get("colophon_workspace_id") or item_col_ws).strip()
            if op_col_ws and (not live_col_ws or op_col_ws != live_col_ws):
                errors.append(f"{item['id']}: colophon_workspace_mismatch")
                break
            try:
                if kind == "create":
                    if ckey:
                        acked_ids.add(op_id)
                        changed = True
                        continue
                    target_proj = str(op.get("project_key") or pkey).upper()
                    if not target_proj:
                        errors.append(f"{item['id']}: missing_project_key")
                        break
                    created = colophon_tickets.create_issue(
                        target_proj,
                        str(op.get("summary") or item["title"]),
                        issue_type=str(op.get("issue_type", "")),
                        priority=str(op.get("priority", "")),
                        description=str(op.get("description", "")),
                        idempotency_key=_idempotency_key(
                            f"sync-create:{item['id']}:{op_id}"
                        ),
                        ruleset=ruleset,
                        binary=colophon_bin,
                    )
                    ckey = str(created["key"]).upper()
                    pkey = target_proj
                    item_col_ws = item_col_ws or live_col_ws
                    acked_ids.add(op_id)
                    changed = True
                elif kind == "comment" and ckey:
                    colophon_tickets.comment_issue(
                        ckey,
                        str(op.get("body", "")),
                        idempotency_key=_idempotency_key(
                            f"sync-comment:{ckey}:{op_id}"
                        ),
                        ruleset=ruleset,
                        binary=colophon_bin,
                    )
                    acked_ids.add(op_id)
                    changed = True
                elif kind == "land" and ckey:
                    body = str(op.get("body", ""))
                    tr = str(op.get("transition", "")).strip()
                    idem = _idempotency_key(f"sync-land:{ckey}:{op_id}")
                    if tr:
                        live = colophon_tickets.view_issue(ckey, binary=colophon_bin)
                        matched, ver = _match_transition(live, tr)
                        if not matched:
                            # Never silently acknowledge a requested transition that failed lookup!
                            errors.append(f"{item['id']}: transition_not_found:{tr}")
                            break
                        colophon_tickets.move_issue(
                            ckey,
                            matched,
                            comment=body,
                            if_version=ver,
                            idempotency_key=idem,
                            ruleset=ruleset,
                            binary=colophon_bin,
                        )
                    elif body:
                        colophon_tickets.comment_issue(
                            ckey,
                            body,
                            idempotency_key=idem,
                            ruleset=ruleset,
                            binary=colophon_bin,
                        )
                    acked_ids.add(op_id)
                    changed = True
                else:
                    # Dependent operation cannot run until remote key exists; stop FIFO replay for this item.
                    break
            except HarnessError as exc:
                errors.append(f"{item['id']}: {exc.code}")
                break

        if changed:
            delivered.append(
                (str(item["id"]), ckey, pkey, item_col_ws or live_col_ws, acked_ids)
            )

    if delivered or pending_rows:
        # Advance pending cursor past the last inspected row so a failing item can NEVER starve subsequent items!
        p_last = pending_rows[-1] if pending_rows else None
        p_next_ts = str(int(p_last["updated_at"])) if p_last is not None else "0"
        p_next_id = str(p_last["id"]) if p_last is not None else ""
        # Single batched optimistic version-safe merge: never clobbers concurrent `land`/`submit` or newly queued ops!
        delivered_ids = [d[0] for d in delivered]
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            if delivered_ids:
                live_rows = {
                    str(r["id"]): _row_to_item(r)
                    for r in conn.execute(
                        "SELECT * FROM work_items WHERE id IN (SELECT value FROM json_each(?))",
                        (json.dumps(delivered_ids),),
                    ).fetchall()
                }
                batch_updates: list[tuple[str, str, str, int, str, int, str, int]] = []
                for item_id, ckey, pkey, col_ws, acked_ids in delivered:
                    live_item = live_rows.get(item_id)
                    if live_item is None:
                        continue
                    live_pending = cast(list[dict[str, Any]], live_item["pending_sync"])
                    still_pending = [
                        op for op in live_pending if _op_identity(op) not in acked_ids
                    ]
                    final_ckey = live_item["colophon_key"] or ckey
                    final_pkey = live_item["project_key"] or pkey
                    final_col_ws = live_item["colophon_workspace_id"] or col_ws
                    final_synced = 1 if (final_ckey and not still_pending) else 0
                    batch_updates.append(
                        (
                            final_ckey,
                            final_pkey,
                            final_col_ws,
                            final_synced,
                            json.dumps(still_pending),
                            ts,
                            item_id,
                            int(live_item["version"]),
                        )
                    )
                if batch_updates:
                    conn.executemany(
                        """UPDATE work_items
                           SET colophon_key=?,
                               project_key=?,
                               colophon_workspace_id=?,
                               synced=?,
                               pending_sync_json=?,
                               version=version + 1,
                               updated_at=MAX(updated_at, ?)
                           WHERE id=? AND version=?""",
                        batch_updates,
                    )
                    synced_items = len(batch_updates)
            conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [
                    ("pending_cursor_ts", p_next_ts),
                    ("pending_cursor_id", p_next_id),
                ],
            )

    # 2. Batched remote status refresh with deterministic keyed pagination across active items only!
    if refresh_remote and active_synced_rows:
        by_project: dict[str, list[dict[str, Any]]] = {}
        for item in active_synced_rows:
            item_ws = str(item.get("colophon_workspace_id") or bound_ws_meta).strip()
            if item_ws and (not live_col_ws or item_ws != live_col_ws):
                continue
            pkey = str(item["project_key"] or default_proj).upper()
            if pkey:
                by_project.setdefault(pkey, []).append(item)
        status_updates: list[tuple[str, int, str, int]] = []
        for pkey, items in by_project.items():
            try:
                remote_issues = colophon_tickets.list_issues(
                    pkey, limit=100, binary=colophon_bin
                )
            except HarnessError as exc:
                errors.append(f"project:{pkey}: {exc.code}")
                continue
            by_key = {
                str(iss.get("key", "")).upper(): str(iss.get("status", ""))
                for iss in remote_issues
                if iss.get("key")
            }
            for item in items:
                live_st = by_key.get(str(item["colophon_key"]).upper())
                if live_st:
                    refreshed += 1
                    if live_st != item["status"]:
                        status_updates.append(
                            (live_st, ts, item["id"], int(item["version"]))
                        )
        last_seen = active_synced_rows[-1]
        next_cursor_ts = str(int(last_seen["updated_at"]))
        next_cursor_id = str(last_seen["id"])
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            if status_updates:
                conn.executemany(
                    """UPDATE work_items
                       SET status=?, version=version + 1, updated_at=MAX(updated_at, ?)
                       WHERE id=? AND version=? AND status NOT IN ('done', 'landed')""",
                    status_updates,
                )
            conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [
                    ("refresh_cursor_ts", next_cursor_ts),
                    ("refresh_cursor_id", next_cursor_id),
                ],
            )

    telemetry.record(
        config,
        ws,
        actor,
        "work_synced",
        ok=not errors,
        count=synced_items,
        meta={"refreshed": refreshed, "errors": len(errors)},
        now=ts,
    )
    return {
        "ok": not errors,
        "connected": True,
        "synced_items": synced_items,
        "refreshed": refreshed,
        "errors": errors,
    }


def read_summary(config: paths.HarnessPaths, workspace: Path) -> dict[str, Any] | None:
    """Fast read-only peek for `harness brief` (0ms when work DB does not exist)."""
    path = db_path(config, workspace)
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            "SELECT id, colophon_key, title, status, synced FROM work_items "
            "WHERE status NOT IN ('done', 'landed') ORDER BY updated_at DESC LIMIT 5"
        ).fetchall()
        if not rows:
            return None
        unsynced = sum(1 for r in rows if int(r["synced"]) == 0)
        top = rows[0]
        return {
            "active_count": len(rows),
            "unsynced": unsynced,
            "top_id": str(top["colophon_key"] or top["id"]),
            "top_title": str(top["title"])[:80],
            "top_status": str(top["status"]),
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def read_active_for_thread(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str = "",
) -> dict[str, Any] | None:
    """Fast read-only peek of the active work item belonging to `thread_id` (no silent cross-thread fallback)."""
    path = db_path(config, workspace)
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        if thread_id:
            row = conn.execute(
                "SELECT * FROM work_items WHERE status NOT IN ('done', 'landed') "
                "AND thread_id = ? ORDER BY updated_at DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM work_items WHERE status NOT IN ('done', 'landed') "
                "ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return _row_to_item(row)
    except sqlite3.Error:
        return None
    finally:
        conn.close()
