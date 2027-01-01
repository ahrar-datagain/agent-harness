import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path, PureWindowsPath
from typing import Any, cast

_PROJECTS = """
    SELECT project_id, title, workspace_root, tracked_folders_json
      FROM projection_projects WHERE archived_at IS NULL AND deleted_at IS NULL
"""
_COLUMNS = {
    "projection_projects": "project_id title workspace_root tracked_folders_json archived_at deleted_at",
    "orchestration_v2_projection_threads": "thread_id project_id title updated_at archived_at deleted_at payload_json",
    "orchestration_v2_projection_runs": "thread_id ordinal requested_at completed_at status payload_json",
    "orchestration_v2_projection_runtime_requests": "thread_id status kind created_at payload_json",
    "json_each": "value",
}


def _allow(action: int, table: str | None, column: str | None, schema: str | None, origin: str | None) -> int:
    if schema in (None, "main") and origin in (None, "open"):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and table and column in _COLUMNS.get(table, "").split():
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and column in ("json_extract", "json_valid", "coalesce", "max"):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def tracked_paths(raw: str) -> set[str]:
    folders = json.loads(raw)
    if type(folders) is not list:
        raise ValueError
    return {entry["path"] for entry in cast(list[dict[str, Any]], folders) if entry.get("discovered") is not True}


def _projects(db: sqlite3.Connection, workspace: str, repos: list[str], child: str) -> tuple[bool, dict[str, tuple[str, str]]]:
    root = PureWindowsPath(workspace)
    inside = {root, *map(PureWindowsPath, repos)}
    found: dict[str, tuple[str, str]] = {}
    owners: dict[PureWindowsPath, str] = {}
    shared = len(inside) != len(repos) + 1
    for key, title, folder, tracked in db.execute(_PROJECTS):
        path = PureWindowsPath(folder)
        if workspace:
            explicit = inside.intersection(map(PureWindowsPath, tracked_paths(tracked)))
            if path not in inside and not explicit:
                continue
            shared |= path == root or path in owners or bool(explicit - {path})
            owners[path] = key
        found[key] = (title, folder)
    if child and not shared and len(owners) > 1 and (own := owners.get(PureWindowsPath(child))):
        return True, {own: found[own]}
    return False, found


def report(query: str, workspace: str, repos: list[str], child: str, seconds: float, limit: int) -> None:
    end = time.monotonic() + seconds
    stop = threading.Timer(seconds, os._exit, (1,))
    stop.daemon = True
    stop.start()
    data = Path.home() / ".t3/userdata"
    marker, store = data / "environment-id", data / "statev2.sqlite"
    if not data.is_absolute() or any(p.is_symlink() or p.is_junction() for p in (data.parent, data, marker, store)):
        raise ValueError
    if not store.is_file() or store.stat().st_nlink != 1 or not marker.is_file() or marker.stat().st_size > 128:
        raise ValueError
    environment = marker.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[\w-]{1,64}", environment):
        raise ValueError
    with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        db.set_progress_handler(lambda: int(time.monotonic() >= end), 10000)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, limit)
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        db.execute("PRAGMA main.table_info(json_each)")
        db.set_authorizer(_allow)
        narrow, projects = _projects(db, workspace, repos, child)
        rows: list[tuple[Any, ...]] = []
        size = len(json.dumps(projects))
        for row in db.execute(query, (json.dumps(list(projects)),)):
            size += len(json.dumps(row)) + 2
            if size > limit:
                raise ValueError
            rows.append(row)
    if marker.read_text(encoding="ascii").strip() != environment:
        raise ValueError
    result = json.dumps([environment, narrow, projects, rows])
    if len(result) > limit:
        raise ValueError
    print(result)
