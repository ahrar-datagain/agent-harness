from __future__ import annotations

import json
import sqlite3
from collections.abc import Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import colophon_tickets, files, leak, paths, radar, work_scope
from harness_core.errors import HarnessError


def db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "work" / (radar.workspace_id(workspace) + ".sqlite3")


def open_db(config: paths.HarnessPaths, workspace: Path) -> AbstractContextManager[Any]:
    return _reading(db_path(config, workspace))


@contextmanager
def _reading(path: Path) -> Generator[Any]:
    if not path.is_file():
        yield None
        return
    conn = files.open_sqlite(path, write=False, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def items_around(config: paths.HarnessPaths, workspace: Path, limit: int = -1) -> tuple[Path, list[sqlite3.Row]]:
    there = radar.around(workspace)
    if there is None or not there.shared:
        return workspace, []
    with _reading(there.store(config, "work")) as conn:
        if conn is None:
            return there.folder, []
        rows = conn.execute(
            """SELECT * FROM work_items WHERE status NOT IN ('done', 'landed', 'closed_unverified')
               AND (files_json = '[]' OR EXISTS (
                     SELECT 1 FROM json_each(files_json) WHERE substr(value || '/', 1, length(?1)) = ?1))
               ORDER BY updated_at DESC, id DESC LIMIT ?2""",
            (there.below, limit),
        )
        return there.folder, rows.fetchall()


def _read_meta(conn: sqlite3.Connection | None) -> dict[str, str]:
    if conn is None:
        return {}
    try:
        return {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key, value FROM meta")}
    except sqlite3.Error:
        return {}


def saved_project(config: paths.HarnessPaths, workspace: Path, *, strict: bool = False) -> str:
    try:
        if strict:
            with suppress(FileNotFoundError):
                db_path(config, workspace).stat()
        with open_db(config, workspace) as db:
            if strict and db is not None:
                ask = "SELECT value FROM meta WHERE key = 'project_key'"
                return str((db.execute(ask).fetchone() or ("",))[0])
            return _read_meta(db).get("project_key", "")
    except OSError, sqlite3.Error, HarnessError:
        if strict:
            raise
        return ""


ASSIGNEE_SHOWN: Final = "(set, not shown)"


def _shown(op: Mapping[str, Any]) -> dict[str, Any]:
    if op.get("op") in ("land", "land_v2"):
        return {"op": op["op"], "ticket_delivery": "never reached the ticket"}
    return {**op, "assignee": ASSIGNEE_SHOWN} if op.get("assignee") else dict(op)


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:

    def _load_list(val: object) -> list[Any]:
        try:
            parsed = json.loads(str(val))
            return cast(list[Any], parsed) if isinstance(parsed, list) else []
        except ValueError:
            return []

    keys = set(row.keys())
    return {
        "id": str(row["id"]),
        "colophon_key": str(row["colophon_key"]),
        "colophon_workspace_id": (str(row["colophon_workspace_id"]) if "colophon_workspace_id" in keys else ""),
        "project_key": str(row["project_key"]),
        "title": str(row["title"]),
        "status": str(row["status"]),
        "remote_status": str(row["remote_status"]) if "remote_status" in keys else "",
        "certified_cached": bool(row["certified"]) if "certified" in keys else False,
        "certification_revalidated": False,
        "thread_id": str(row["thread_id"]),
        "provider": str(row["provider"]),
        "checkout": str(row["checkout"]),
        "branch": str(row["branch"]),
        "repo": str(row["repo"]),
        "files": [str(f) for f in _load_list(row["files_json"])],
        "scope": work_scope.decode(str(row["scope_json"])) if "scope_json" in keys else {},
        "landed_on": json.loads(row["landed_on_json"]) if "landed_on_json" in keys else {},
        "last_receipt_id": str(row["last_receipt_id"]),
        "last_tree_sha": str(row["last_tree_sha"]),
        "last_review_ref": str(row["last_review_ref"]),
        "landed_sha": str(row["landed_sha"]),
        "synced": bool(row["synced"]),
        "pending_sync": [_shown(cast(dict[str, Any], op)) if isinstance(op, dict) else op for op in _load_list(row["pending_sync_json"])],
        "version": int(row["version"]) if "version" in row.keys() else 1,
        "verify_start_digest": row["verify_start_digest"] if "verify_start_digest" in keys else None,
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _ticket_failure(call: str, exc: HarnessError, ruleset: leak.Ruleset | None = None, **scope: str) -> dict[str, str]:
    reason = colophon_tickets.ticket_reason(exc.uncut, ruleset) if isinstance(exc, colophon_tickets.TicketCallError) else ""
    return {"call": call, **scope, "code": exc.code, "reason": reason}


def status_work(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    project_key: str = "",
    include_remote: bool = True,
    limit: int | None = 25,
    ruleset: leak.Ruleset | None = None,
    colophon_bin: str | None = None,
) -> dict[str, Any]:
    if limit is not None and not 1 <= limit <= 2**63 - 1:
        raise HarnessError("invalid_issue_limit")
    local_limit = 25 if limit is None else limit
    ws = workspace.resolve()
    local_items: list[dict[str, Any]] = []
    closed_unverified: list[dict[str, Any]] = []
    saved_proj = ""
    with open_db(config, ws) as conn:
        if conn is not None:
            meta = _read_meta(conn)
            saved_proj = meta.get("project_key", "").strip()
            rows = conn.execute(
                "SELECT * FROM work_items WHERE status NOT IN ('done', 'landed', 'closed_unverified') ORDER BY updated_at DESC, id DESC LIMIT ?",
                (local_limit,),
            ).fetchall()
            local_items = [_row_to_item(r) for r in rows]
            closed_unverified = [
                dict(row)
                for row in conn.execute(
                    """WITH recent AS (
                         SELECT id, updated_at FROM work_items
                         WHERE status='closed_unverified'
                         ORDER BY updated_at DESC, id DESC LIMIT ?
                       ), last_event AS (
                         SELECT e.work_id, MAX(e.id) AS event_id
                         FROM recent r JOIN work_events e ON e.work_id=r.id
                         WHERE e.kind='closed_unverified' GROUP BY e.work_id
                       )
                       SELECT r.id, r.updated_at, COALESCE(json_extract(e.meta_json, '$.unverified_reason'), '') AS reason
                         FROM recent r
                         LEFT JOIN last_event x ON x.work_id=r.id
                         LEFT JOIN work_events e ON e.id=x.event_id
                         ORDER BY r.updated_at DESC, r.id DESC""",
                    (local_limit,),
                )
            ]

    folder, kept = items_around(config, ws, local_limit)
    local_items += [{**_row_to_item(row), "kept_for": str(folder)} for row in kept]

    status = colophon_tickets.whoami(binary=colophon_bin)
    online = status.authenticated and status.tickets_enabled
    ticket_warnings: list[dict[str, str]] = []
    projects: list[dict[str, str]] = []
    if online:
        try:
            projects = colophon_tickets.list_projects(binary=colophon_bin)
        except HarnessError as exc:
            ticket_warnings.append(_ticket_failure("project_list", exc, ruleset))
    resolved_proj, proj_source = colophon_tickets.discover_project(ws, explicit=project_key, projects=() if saved_proj else projects)
    history = {"saved_project_key": saved_proj, "project_association": "unverified"}

    remote_issues: list[dict[str, Any]] = []
    if not include_remote:
        read = "skipped"
    elif not online:
        read = "unavailable"
    elif not resolved_proj:
        read = "failed" if ticket_warnings else "unconfigured"
    else:
        one_page = limit is not None and limit <= 200
        pagination: dict[str, bool] = {}
        try:
            if not colophon_tickets.PROJECT_KEY_RE.fullmatch(resolved_proj):
                raise HarnessError("invalid_project_key")
            raw_issues = colophon_tickets.list_issues(
                resolved_proj,
                tql=f"project = {resolved_proj} AND statusCategory != done",
                limit=limit,
                exclude_done=True,
                binary=colophon_bin,
                timeout=15 if one_page else 90,
                pagination=pagination,
            )
        except HarnessError as exc:
            read = "incomplete" if exc.code == "colophon_issue_list_incomplete" else "failed"
            ticket_warnings.append(_ticket_failure("issue_list", exc, ruleset, project=resolved_proj))
        else:
            read = "complete"
            for iss in raw_issues:
                key = iss.get("key")
                cat = iss.get("status_category")
                if not isinstance(key, str) or not key.strip() or not isinstance(cat, str) or not cat.strip():
                    read = "incomplete"
                    continue
                remote_issues.append(
                    {
                        "key": key,
                        "summary": str(iss.get("summary", "")),
                        "status": str(iss.get("status", "")),
                        "status_category": cat.lower(),
                        "priority": str(iss.get("priority", "")),
                        "updated_at": str(iss.get("updated_at", "")),
                    }
                )
            if read == "complete" and pagination["more"]:
                read = "limited" if len(remote_issues) == limit else "incomplete"
            if read == "incomplete":
                ticket_warnings.append(_ticket_failure("issue_list", HarnessError("colophon_issue_list_incomplete"), ruleset, project=resolved_proj))

    return {
        "ok": read not in ("failed", "incomplete") and (limit is not None or read == "complete"),
        "workspace": str(ws),
        "canonical_workspace": str(radar.canonical_workspace(ws)),
        "actor": actor.thread_id,
        "colophon": status.to_dict(),
        "project_key": resolved_proj,
        "project_source": proj_source,
        "available_projects": projects,
        **({"local_history": history} if saved_proj or local_items or closed_unverified else {}),
        "local_items": local_items,
        "closed_unverified": closed_unverified,
        "remote_open_issues": remote_issues,
        "remote_open_issues_status": read,
        "ticket_warnings": ticket_warnings,
    }


class LocalRefusal(HarnessError):
    def __init__(self, code: str, said: str, *, detail: Mapping[str, object] | None = None) -> None:
        super().__init__(code, detail=detail)
        self.said = said
