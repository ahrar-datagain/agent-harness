"""Lightweight Beads-style structured task graph for multi-agent execution state.

Replaces prose handoff archaeology with fast, constant-query SQLite state:
- Explicit dependencies (with cycle detection) and `ready` frontier queries.
- Atomic CAS claiming with optional automatic Radar path claims.
- Built-in verification proof (`verify-changed` + optional `verify_cmd`).
- Automatic telemetry logging (throughput, cycle time, review/reopen rounds).
- Portable JSONL export/import for git-backed or cross-machine sharing.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths, radar, read_budget, telemetry, verify
from harness_core.errors import HarnessError

_VALID_STATUSES: Final[frozenset[str]] = frozenset(
    {"open", "in_progress", "done", "blocked"}
)
_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")

_DDL: Final = """
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  priority INTEGER NOT NULL DEFAULT 2,
  owner_thread TEXT NOT NULL DEFAULT '',
  owner_provider TEXT NOT NULL DEFAULT '',
  files_json TEXT NOT NULL DEFAULT '[]',
  verify_cmd TEXT NOT NULL DEFAULT '',
  acceptance TEXT NOT NULL DEFAULT '',
  rounds INTEGER NOT NULL DEFAULT 0,
  last_verify_ok INTEGER,
  last_verify_at INTEGER,
  verify_summary TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  claimed_at INTEGER,
  done_at INTEGER
) STRICT;
CREATE TABLE IF NOT EXISTS task_deps(
  task_id TEXT NOT NULL,
  depends_on TEXT NOT NULL,
  PRIMARY KEY(task_id, depends_on)
) STRICT;
CREATE INDEX IF NOT EXISTS tasks_status_prio ON tasks(status, priority, created_at);
CREATE INDEX IF NOT EXISTS deps_by_target ON task_deps(depends_on);
"""


def db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return (
        config.state / "tasks" / (radar.workspace_id(workspace.resolve()) + ".sqlite3")
    )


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


def _slug_id(title: str, conn: sqlite3.Connection) -> str:
    base = _SLUG_RE.sub("-", title.lower()).strip("-")[:32] or "task"
    existing = {
        str(r[0])
        for r in conn.execute(
            "SELECT id FROM tasks WHERE id = ? OR id LIKE ?", (base, base + "-%")
        )
    }
    if base not in existing:
        return base
    n = 2
    while f"{base}-{n}" in existing:
        n += 1
    return f"{base}-{n}"


def _row_to_dict(
    row: sqlite3.Row,
    deps_map: dict[str, list[str]],
) -> dict[str, Any]:
    tid = str(row["id"])
    try:
        flist = json.loads(str(row["files_json"]))
        norm_files = (
            [str(p) for p in cast(list[Any], flist) if isinstance(p, str)]
            if isinstance(flist, list)
            else []
        )
    except ValueError:
        norm_files = []
    return {
        "id": tid,
        "title": str(row["title"]),
        "status": str(row["status"]),
        "priority": int(row["priority"]),
        "owner_thread": str(row["owner_thread"]),
        "owner_provider": str(row["owner_provider"]),
        "files": norm_files,
        "depends_on": deps_map.get(tid, []),
        "verify_cmd": str(row["verify_cmd"]),
        "acceptance": str(row["acceptance"]),
        "rounds": int(row["rounds"]),
        "last_verify_ok": None
        if row["last_verify_ok"] is None
        else bool(row["last_verify_ok"]),
        "last_verify_at": row["last_verify_at"],
        "verify_summary": str(row["verify_summary"]),
        "note": str(row["note"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
        "claimed_at": row["claimed_at"],
        "done_at": row["done_at"],
    }


def _load_deps_map(conn: sqlite3.Connection) -> dict[str, list[str]]:
    deps: dict[str, list[str]] = {}
    for r in conn.execute(
        "SELECT task_id, depends_on FROM task_deps ORDER BY depends_on"
    ):
        deps.setdefault(str(r["task_id"]), []).append(str(r["depends_on"]))
    return deps


def _has_cycle(
    conn: sqlite3.Connection, new_task_id: str, new_deps: Sequence[str]
) -> bool:
    adj = _load_deps_map(conn)
    adj[new_task_id] = sorted(set(adj.get(new_task_id, [])) | set(new_deps))
    # Check if new_task_id is reachable from any of its dependencies.
    stack = list(adj[new_task_id])
    visited: set[str] = set()
    while stack:
        cur = stack.pop()
        if cur == new_task_id:
            return True
        if cur in visited:
            continue
        visited.add(cur)
        stack.extend(adj.get(cur, ()))
    return False


def add_task(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    title: str,
    task_id: str | None = None,
    priority: int = 2,
    depends_on: Sequence[str] = (),
    raw_files: Sequence[str] = (),
    verify_cmd: str = "",
    acceptance: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    clean_title = " ".join(title.split()).strip()
    if not clean_title:
        raise HarnessError("task_title_required")
    if priority < 0 or priority > 3:
        raise HarnessError("task_priority_invalid")
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    norm_files = sorted(
        {
            p
            for raw in raw_files
            if (p := radar.normalize_claim_path(ws, raw)) is not None
        }
    )
    deps = sorted({d.strip() for d in depends_on if d.strip()})

    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        tid = (task_id or "").strip() or _slug_id(clean_title, conn)
        if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$", tid):
            raise HarnessError("task_id_invalid")
        if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (tid,)).fetchone():
            raise HarnessError("task_already_exists")
        if tid in deps or _has_cycle(conn, tid, deps):
            raise HarnessError("task_dependency_cycle")
        conn.execute(
            """INSERT INTO tasks(
                 id, title, status, priority, files_json, verify_cmd, acceptance,
                 created_at, updated_at
               ) VALUES(?, ?, 'open', ?, ?, ?, ?, ?, ?)""",
            (
                tid,
                clean_title,
                priority,
                json.dumps(norm_files),
                verify_cmd.strip(),
                acceptance.strip(),
                ts,
                ts,
            ),
        )
        if deps:
            conn.executemany(
                "INSERT OR IGNORE INTO task_deps(task_id, depends_on) VALUES(?, ?)",
                [(tid, d) for d in deps],
            )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        item = _row_to_dict(row, _load_deps_map(conn))

    telemetry.record(
        config,
        ws,
        actor,
        "task_created",
        ok=True,
        meta={"task_id": tid, "priority": priority},
        now=ts,
    )
    return item


def get_task(
    config: paths.HarnessPaths, workspace: Path, task_id: str
) -> dict[str, Any] | None:
    ws = workspace.resolve()
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            return None
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        return _row_to_dict(row, _load_deps_map(conn))


def open_tasks(columns: str) -> str:
    """All non-done words, including future states. Seek both sides of the
    done range so a status aggregate need not walk completed history.
    Columns are fixed projections supplied only by the readers below.
    """
    return (
        f"SELECT {columns} FROM tasks WHERE status < 'done' UNION ALL "
        f"SELECT {columns} FROM tasks WHERE status > 'done'"
    )


def list_tasks(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    include_done: bool = False,
    status: str | None = None,
) -> list[dict[str, Any]]:
    ws = workspace.resolve()
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            return []
        if status is not None:
            if status not in _VALID_STATUSES:
                raise HarnessError("task_status_invalid")
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY priority ASC, created_at ASC",
                (status,),
            ).fetchall()
        elif include_done:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY CASE status "
                "WHEN 'in_progress' THEN 0 WHEN 'open' THEN 1 WHEN 'blocked' THEN 2 ELSE 3 END, "
                "priority ASC, created_at ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT * FROM ({open_tasks('*')}) "
                "ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'open' THEN 1 ELSE 2 END, "
                "priority ASC, created_at ASC"
            ).fetchall()
        deps = _load_deps_map(conn)
        return [_row_to_dict(r, deps) for r in rows]


def ready_tasks(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    self_thread: str | None = None,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Return open tasks whose dependencies are all done, annotated with live Radar peer overlaps."""
    ws = workspace.resolve()
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            return []
        rows = conn.execute(
            """SELECT t.* FROM tasks t
               WHERE t.status = 'open'
                 AND NOT EXISTS (
                   SELECT 1 FROM task_deps d
                   LEFT JOIN tasks dep ON dep.id = d.depends_on
                   WHERE d.task_id = t.id AND COALESCE(dep.status, 'missing') != 'done'
                 )
               ORDER BY t.priority ASC, t.created_at ASC"""
        ).fetchall()
        deps = _load_deps_map(conn)
        items = [_row_to_dict(r, deps) for r in rows]

    claims, _ = radar.active_claims(config, ws, now=now)
    peer_by_path: dict[str, list[str]] = {}
    own_ids = (
        radar.owner_ids(self_thread) if self_thread is not None else frozenset[str]()
    )
    for c in claims:
        if c.thread_id in own_ids:
            continue
        peer_by_path.setdefault(c.path, []).append(c.thread_id)

    for item in items:
        overlaps: list[dict[str, Any]] = []
        for f in cast(list[str], item["files"]):
            if f in peer_by_path:
                overlaps.append({"path": f, "peers": sorted(set(peer_by_path[f]))})
        item["radar_overlaps"] = overlaps
    return items


def claim_task(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    task_id: str,
    *,
    claim_radar: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Atomically claim an open, unblocked task via CAS and optionally claim its files in Radar."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise HarnessError("task_not_found")
        if str(row["status"]) != "open":
            raise HarnessError("task_not_open", detail={"status": str(row["status"])})
        unmet = [
            str(r["depends_on"])
            for r in conn.execute(
                """SELECT d.depends_on FROM task_deps d
                   LEFT JOIN tasks dep ON dep.id = d.depends_on
                   WHERE d.task_id = ? AND COALESCE(dep.status, 'missing') != 'done'""",
                (task_id,),
            )
        ]
        if unmet:
            raise HarnessError("task_blocked_by_dependencies")
        cur = conn.execute(
            """UPDATE tasks
               SET status='in_progress', owner_thread=?, owner_provider=?,
                   claimed_at=?, updated_at=?
               WHERE id=? AND status='open'""",
            (actor.thread_id, actor.provider, ts, ts, task_id),
        )
        if cur.rowcount != 1:
            raise HarnessError("task_claim_conflict")
        updated = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        item = _row_to_dict(updated, _load_deps_map(conn))

    collisions: list[dict[str, Any]] = []
    if claim_radar and item["files"]:
        _, cols = radar.claim_paths(
            config,
            ws,
            actor,
            cast(list[str], item["files"]),
            goal=f"task:{item['id']} {item['title']}",
            source="manual",
            now=ts,
        )
        collisions = [
            {"path": c.path, "thread_id": c.thread_id, "provider": c.provider}
            for c in cols
        ]
    item["radar_collisions"] = collisions
    return item


def verify_task(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    task_id: str,
    *,
    run_tests: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Run verify-changed on task files plus optional verify_cmd, persisting structured proof."""
    ws = workspace.resolve()
    item = get_task(config, ws, task_id)
    if item is None:
        raise HarnessError("task_not_found")
    ts = int(time.time()) if now is None else now

    parts: list[str] = []
    all_ok = True
    vc_report: dict[str, Any] | None = None
    cmd_result: dict[str, Any] | None = None

    task_files = cast(list[str], item["files"])
    if task_files:
        vc_report = verify.verify_changed(
            config, ws, actor, task_files, run_tests=run_tests
        )
        all_ok &= bool(vc_report["ok"])
        parts.append(
            f"verify-changed={'OK' if vc_report['ok'] else 'FAIL'} "
            f"({len(task_files)} files, {len(vc_report['sensor_findings'])} sensors)"
        )

    vcmd = str(item["verify_cmd"]).strip()
    if vcmd:
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", vcmd],
                cwd=ws,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            dt = round((time.monotonic() - t0) * 1000.0, 1)
            ok_cmd = proc.returncode == 0
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[:2000]
            cmd_result = {
                "command": vcmd,
                "ok": ok_cmd,
                "returncode": proc.returncode,
                "duration_ms": dt,
                "output": out,
            }
        except subprocess.TimeoutExpired:
            ok_cmd = False
            cmd_result = {
                "command": vcmd,
                "ok": False,
                "returncode": 124,
                "duration_ms": 120_000.0,
                "output": "verify_cmd timed out after 120s",
            }
        all_ok &= ok_cmd
        parts.append(f"verify_cmd={'OK' if ok_cmd else 'FAIL'}")

    summary = "; ".join(parts) if parts else "no files or verify_cmd configured"
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        conn.execute(
            """UPDATE tasks
               SET last_verify_ok=?, last_verify_at=?, verify_summary=?, updated_at=?
               WHERE id=?""",
            (1 if all_ok else 0, ts, summary, ts, task_id),
        )
    return {
        "ok": all_ok,
        "task_id": task_id,
        "summary": summary,
        "verify_changed": vc_report,
        "verify_cmd": cmd_result,
    }


def done_task(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    task_id: str,
    *,
    note: str = "",
    release_radar: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Mark a task done, record cycle time, release its Radar claims, and list newly unblocked tasks."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise HarnessError("task_not_found")
        started = int(row["claimed_at"] or row["created_at"])
        cycle_ms = max(0.0, float(ts - started) * 1000.0)
        conn.execute(
            """UPDATE tasks
               SET status='done', done_at=?, updated_at=?,
                   note=CASE WHEN ? != '' THEN ? ELSE note END
               WHERE id=?""",
            (ts, ts, note.strip(), note.strip(), task_id),
        )
        updated = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        deps = _load_deps_map(conn)
        item = _row_to_dict(updated, deps)
        # Find downstream open tasks that depended on this task and now have all deps done.
        unblocked_rows = conn.execute(
            """SELECT t.id, t.title, t.priority FROM tasks t
               JOIN task_deps d ON d.task_id = t.id AND d.depends_on = ?
               WHERE t.status = 'open'
                 AND NOT EXISTS (
                   SELECT 1 FROM task_deps d2
                   LEFT JOIN tasks dep ON dep.id = d2.depends_on
                   WHERE d2.task_id = t.id AND COALESCE(dep.status, 'missing') != 'done'
                 )
               ORDER BY t.priority ASC, t.created_at ASC""",
            (task_id,),
        ).fetchall()
        unblocked = [
            {
                "id": str(r["id"]),
                "title": str(r["title"]),
                "priority": int(r["priority"]),
            }
            for r in unblocked_rows
        ]

    if release_radar and item["files"]:
        radar.release_paths(config, ws, actor.thread_id, cast(list[str], item["files"]))
    telemetry.record(
        config,
        ws,
        actor,
        "task_done",
        ok=True,
        duration_ms=cycle_ms,
        meta={"task_id": task_id, "rounds": item["rounds"]},
        now=ts,
    )
    item["newly_unblocked"] = unblocked
    return item


def reopen_task(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    task_id: str,
    *,
    reason: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Reopen a task (e.g. after review finding), incrementing its rework rounds counter."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise HarnessError("task_not_found")
        conn.execute(
            """UPDATE tasks
               SET status='open', owner_thread='', owner_provider='',
                   rounds=rounds + 1, done_at=NULL, updated_at=?,
                   note=CASE WHEN ? != '' THEN ? ELSE note END
               WHERE id=?""",
            (ts, reason.strip(), reason.strip(), task_id),
        )
        updated = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        item = _row_to_dict(updated, _load_deps_map(conn))

    telemetry.record(
        config,
        ws,
        actor,
        "task_reopened",
        ok=False,
        meta={"task_id": task_id, "rounds": item["rounds"]},
        now=ts,
    )
    return item


def export_jsonl(config: paths.HarnessPaths, workspace: Path, dest: Path) -> int:
    items = list_tasks(config, workspace, include_done=True)
    lines = [json.dumps(item, sort_keys=True) for item in items]
    dest.parent.mkdir(parents=True, exist_ok=True)
    files.atomic_write(
        dest, ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    )
    return len(items)


def _graph_has_cycle(adj: dict[str, list[str]]) -> bool:
    """Detect any cycle in a directed graph in O(V + E) using 3-color DFS."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    for node in list(adj):
        if state.get(node, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(node, 0)]
        state[node] = 1
        while stack:
            cur, idx = stack[-1]
            nbrs = adj.get(cur, ())
            if idx < len(nbrs):
                stack[-1] = (cur, idx + 1)
                nxt = nbrs[idx]
                st = state.get(nxt, 0)
                if st == 1:
                    return True
                if st == 0:
                    state[nxt] = 1
                    stack.append((nxt, 0))
            else:
                state[cur] = 2
                stack.pop()
    return False


def import_jsonl(
    config: paths.HarnessPaths,
    workspace: Path,
    src: Path,
    *,
    now: int | None = None,
) -> int:
    """Import tasks from JSONL in O(1) batched SQL statements (constant queries at 1 vs 1,000 rows)."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    raw_lines = [
        ln.strip() for ln in src.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    records = [cast(dict[str, Any], json.loads(ln)) for ln in raw_lines]
    if not records:
        return 0

    task_rows: list[tuple[Any, ...]] = []
    dep_edges: list[tuple[str, str]] = []
    for rec in records:
        tid = str(rec["id"])
        status = str(rec.get("status", "open"))
        if status not in _VALID_STATUSES:
            status = "open"
        task_rows.append(
            (
                tid,
                str(rec["title"]),
                status,
                int(rec.get("priority", 2)),
                str(rec.get("owner_thread", "")),
                str(rec.get("owner_provider", "")),
                json.dumps(rec.get("files", [])),
                str(rec.get("verify_cmd", "")),
                str(rec.get("acceptance", "")),
                int(rec.get("rounds", 0)),
                str(rec.get("note", "")),
                int(rec.get("created_at", ts)),
                int(rec.get("updated_at", ts)),
                rec.get("claimed_at"),
                rec.get("done_at"),
            )
        )
        for d in cast(list[Any], rec.get("depends_on", [])):
            if isinstance(d, str) and d.strip():
                dep_edges.append((tid, d.strip()))

    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        if dep_edges:
            adj = _load_deps_map(conn)
            for tid, dep in dep_edges:
                if tid == dep:
                    raise HarnessError("task_dependency_cycle")
                adj.setdefault(tid, []).append(dep)
            if _graph_has_cycle(adj):
                raise HarnessError("task_dependency_cycle")
        conn.executemany(
            """INSERT INTO tasks(
                 id, title, status, priority, owner_thread, owner_provider,
                 files_json, verify_cmd, acceptance, rounds, note,
                 created_at, updated_at, claimed_at, done_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 title=excluded.title,
                 status=excluded.status,
                 priority=excluded.priority,
                 files_json=excluded.files_json,
                 verify_cmd=excluded.verify_cmd,
                 acceptance=excluded.acceptance,
                 note=excluded.note,
                 updated_at=excluded.updated_at""",
            task_rows,
        )
        if dep_edges:
            conn.executemany(
                "INSERT OR IGNORE INTO task_deps(task_id, depends_on) VALUES(?, ?)",
                dep_edges,
            )
    return len(records)


def read_summary(config: paths.HarnessPaths, workspace: Path) -> dict[str, Any] | None:
    """Fast read-only peek for harness brief / SessionStart (0ms if tasks DB doesn't exist)."""
    path = db_path(config, workspace)
    if not path.is_file():
        return None
    try:
        with (
            closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.0)
            ) as conn,
            read_budget.watch(conn),
        ):
            conn.row_factory = sqlite3.Row
            return _summary(conn)
    except sqlite3.Error:
        if (budget := read_budget.current()) and budget.counting:
            raise
        return None


def _summary(conn: sqlite3.Connection) -> dict[str, Any] | None:
    automatic = read_budget.current() is not None
    done = (
        ""
        if automatic
        else ", (SELECT count(*) FROM tasks WHERE status='done') AS done"
    )
    counts = conn.execute(
        f"SELECT count(*) AS total, count(*) FILTER(WHERE status='in_progress') AS ongoing "
        f"{done} FROM ({open_tasks('status')})"
    ).fetchone()
    if not counts["total"]:
        return None
    next_rows = conn.execute(
        """SELECT t.id, t.title, t.priority FROM tasks t
               WHERE t.status = 'open'
                 AND NOT EXISTS (
                   SELECT 1 FROM task_deps d
                   LEFT JOIN tasks dep ON dep.id = d.depends_on
                   WHERE d.task_id = t.id AND COALESCE(dep.status, 'missing') != 'done'
                 )
               ORDER BY t.priority ASC, t.created_at ASC
               LIMIT 3"""
    ).fetchall()
    ready_count_row = conn.execute(
        """SELECT COUNT(*) FROM tasks t
               WHERE t.status = 'open'
                 AND NOT EXISTS (
                   SELECT 1 FROM task_deps d
                   LEFT JOIN tasks dep ON dep.id = d.depends_on
                   WHERE d.task_id = t.id AND COALESCE(dep.status, 'missing') != 'done'
                 )"""
    ).fetchone()
    ready_count = int(ready_count_row[0]) if ready_count_row else 0
    return {
        "in_progress": counts["ongoing"],
        "open": counts["total"],
        "ready": ready_count,
        **({} if automatic else {"done": counts["done"]}),
        "next_ready": [
            {
                "id": str(r["id"]),
                "title": str(r["title"]),
                "priority": int(r["priority"]),
            }
            for r in next_rows
        ],
    }
