"""Atomic singleton resource locks and monotonic Alembic migration slot allocator.

Shared across all linked git worktrees of the same repository via `radar.workspace_id`
(which resolves worktrees and multi-repo T3 Task Folders to their canonical repo root).
Uses SQLite WAL + `BEGIN IMMEDIATE` for race-free atomic CAS allocation.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

from harness_core import files, parity, paths, radar, sensors
from harness_core.errors import HarnessError
from harness_core.leak.git import object_batch
from harness_core.leak.repository import offline

DEFAULT_LOCK_TTL_SECONDS: Final = 1200  # 20 minutes
_LOCK_NAME_RE: Final = re.compile(r"^[a-zA-Z0-9._:/-]{1,80}$")
_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")

_DDL: Final = """
CREATE TABLE IF NOT EXISTS resource_locks(
  name TEXT PRIMARY KEY,
  owner_thread TEXT NOT NULL,
  provider TEXT NOT NULL,
  checkout TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  acquired_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS resource_locks_owner ON resource_locks(owner_thread);
CREATE TABLE IF NOT EXISTS migration_slots(
  repo TEXT NOT NULL,
  revision TEXT NOT NULL,
  parent_revision TEXT NOT NULL,
  owner_thread TEXT NOT NULL,
  provider TEXT NOT NULL,
  checkout TEXT NOT NULL DEFAULT '',
  slug TEXT NOT NULL DEFAULT '',
  base_ref TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'reserved',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY(repo, revision)
) STRICT;
CREATE INDEX IF NOT EXISTS migration_slots_status ON migration_slots(repo, status, created_at);
CREATE INDEX IF NOT EXISTS migration_slots_owner ON migration_slots(owner_thread, status);
"""


def db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "locks" / (radar.workspace_id(workspace) + ".sqlite3")


@contextmanager
def open_db(config: paths.HarnessPaths, workspace: Path, *, write: bool = False) -> Any:
    path = db_path(config, workspace)
    if not write and not path.is_file():
        yield None
        return
    if write:
        files.ensure_private_dir(path.parent, base=config.state)
    conn = files.open_sqlite(path, write=write, timeout=5.0, isolation_level=None)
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


def parse_ttl_seconds(raw: str | int) -> int:
    """Parse a TTL string like '20m', '1h', '90s', or raw integer seconds (30s..24h)."""
    if isinstance(raw, int):
        return max(30, min(86_400, raw))
    text = raw.strip().lower()
    if text.isdigit():
        return max(30, min(86_400, int(text)))
    m = re.match(r"^(\d+)([smhd])$", text)
    if not m:
        raise HarnessError(
            "invalid_ttl",
            detail={"ttl": raw, "hint": "Use e.g. 20m, 1h, 300s."},
        )
    val = int(m.group(1))
    unit = m.group(2)
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86_400}[unit]
    return max(30, min(86_400, val * mult))


def _lock_row(row: sqlite3.Row, ts: int) -> dict[str, Any]:
    return {
        "name": str(row["name"]),
        "owner_thread": str(row["owner_thread"]),
        "provider": str(row["provider"]),
        "checkout": str(row["checkout"]),
        "note": str(row["note"]),
        "acquired_at": int(row["acquired_at"]),
        "expires_at": int(row["expires_at"]),
        "remaining_s": max(0, int(row["expires_at"]) - ts),
    }


def acquire_lock(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    name: str,
    *,
    ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
    note: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Atomically acquire or renew a named singleton resource lock (e.g. 'qa-deploy')."""
    clean_name = name.strip()
    if not _LOCK_NAME_RE.match(clean_name):
        raise HarnessError(
            "invalid_lock_name",
            detail={"reason": "Lock name must be 1-80 characters of [a-zA-Z0-9._:/-]."},
        )
    ts = int(time.time()) if now is None else now
    ttl = max(30, min(86_400, int(ttl_seconds)))
    expires = ts + ttl
    clean_note = " ".join(note.split())[:200]
    checkout = radar.checkout_label(workspace)
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        conn.execute("DELETE FROM resource_locks WHERE expires_at <= ?", (ts,))
        existing = conn.execute(
            "SELECT * FROM resource_locks WHERE name = ?", (clean_name,)
        ).fetchone()
        if existing is not None and not radar.owns_thread(
            actor, str(existing["owner_thread"])
        ):
            holder = _lock_row(existing, ts)
            return {
                "ok": False,
                "name": clean_name,
                "holder": holder,
                "remaining_s": holder["remaining_s"],
            }
        renewed = existing is not None
        conn.execute(
            """INSERT INTO resource_locks(name, owner_thread, provider, checkout, note, acquired_at, expires_at)
               VALUES(?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET
                 provider=excluded.provider,
                 checkout=excluded.checkout,
                 note=CASE WHEN excluded.note != '' THEN excluded.note ELSE resource_locks.note END,
                 expires_at=excluded.expires_at""",
            (
                clean_name,
                actor.thread_id,
                actor.provider,
                checkout,
                clean_note,
                ts,
                expires,
            ),
        )
        row = conn.execute(
            "SELECT * FROM resource_locks WHERE name = ?", (clean_name,)
        ).fetchone()
        assert row is not None
        return {
            "ok": True,
            "renewed": renewed,
            "lock": _lock_row(row, ts),
        }


def release_lock(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    name: str,
    *,
    force: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Release a held resource lock if owned by actor (or with force=True)."""
    clean_name = name.strip()
    ts = int(time.time()) if now is None else now
    if not db_path(config, workspace).is_file():
        return {"ok": True, "released": False, "name": clean_name}
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        conn.execute("DELETE FROM resource_locks WHERE expires_at <= ?", (ts,))
        existing = conn.execute(
            "SELECT * FROM resource_locks WHERE name = ?", (clean_name,)
        ).fetchone()
        if existing is None:
            return {"ok": True, "released": False, "name": clean_name}
        if not force and not radar.owns_thread(actor, str(existing["owner_thread"])):
            return {
                "ok": False,
                "released": False,
                "name": clean_name,
                "holder": _lock_row(existing, ts),
            }
        conn.execute("DELETE FROM resource_locks WHERE name = ?", (clean_name,))
        return {"ok": True, "released": True, "name": clean_name}


def list_locks(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Return all active (unexpired) resource locks for the canonical workspace."""
    ts = int(time.time()) if now is None else now
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT * FROM resource_locks WHERE expires_at > ? ORDER BY acquired_at ASC",
                (ts,),
            ).fetchall()
        except sqlite3.Error:
            if strict:
                raise
            return []
    return [_lock_row(r, ts) for r in rows]


def prune_expired_locks(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
) -> int:
    """Remove expired resource locks (safe background maintenance)."""
    if not db_path(config, workspace).is_file():
        return 0
    ts = int(time.time()) if now is None else now
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        cur = conn.execute("DELETE FROM resource_locks WHERE expires_at <= ?", (ts,))
        return cur.rowcount


def git_alembic_sources(
    repo: Path, rel_dirs: Sequence[str], ref: str
) -> dict[str, str]:
    """One tree listing and one batch reader for all selected versions directories."""
    if not rel_dirs:
        return {}
    raw = parity.read(
        repo, "--literal-pathspecs", "ls-tree", "-r", "-z", ref, "--", *rel_dirs
    )
    dirs = set(rel_dirs)
    blobs: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        path = Path(os.fsdecode(name))
        if (
            path.suffix != ".py"
            or path.name == "__init__.py"
            or path.parent.as_posix() not in dirs
        ):
            continue
        mode, kind, oid = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise HarnessError("invalid_migration_source", paths=[path])
        blobs[path.as_posix()] = oid.decode("ascii")
    sources: dict[str, str] = {}
    if blobs:
        with object_batch(repo) as batch:
            for path_name, ident in blobs.items():
                answer = batch.request(ident)
                if answer is None or answer[0] != "blob":
                    raise HarnessError(
                        "missing_migration_source", paths=[Path(path_name)]
                    )
                try:
                    sources[path_name] = batch.whole(answer[1]).decode("utf-8")
                except UnicodeDecodeError:
                    raise HarnessError(
                        "invalid_migration_source",
                        paths=[Path(path_name)],
                        detail={"reason": "invalid_utf8"},
                    ) from None
    return sources


def git_alembic_graphs(
    repo: Path, rel_dirs: Sequence[str], ref: str
) -> dict[str, tuple[dict[str, tuple[str, ...]], tuple[str, ...]]]:
    revisions: dict[str, dict[str, tuple[str, ...]]] = {name: {} for name in rel_dirs}
    for path, text in git_alembic_sources(repo, rel_dirs, ref).items():
        revision, downs = sensors.parse_alembic_source(text, filename=Path(path).name)
        if revision:
            graph = revisions[str(Path(path).parent)]
            if revision in graph:
                raise HarnessError("duplicate_migration_revision", paths=[Path(path)])
            graph[revision] = downs
    return {
        name: (graph, tuple(sorted(set(graph).difference(*graph.values()))))
        for name, graph in revisions.items()
    }


def git_alembic_graph_at_ref(
    repo: Path, rel_dir: str, ref: str
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    return git_alembic_graphs(repo, [rel_dir], ref)[rel_dir]


def _resolve_migration_repo(
    workspace: Path, repo_rel: str, versions_dir: str
) -> tuple[Path, str, Path]:
    ws = workspace.resolve()
    repos = radar.discover_repos(ws)
    if repo_rel:
        for r in repos:
            rel = "" if r == ws else r.relative_to(ws).as_posix()
            canon_name = radar.canonical_workspace(r).name
            if repo_rel in (r.name, rel, canon_name):
                vdir = r / versions_dir
                return r, radar.repo_key(r, ws), vdir
        cand = (ws / repo_rel).resolve()
        if cand.is_dir():
            return cand, radar.repo_key(cand, ws), cand / versions_dir
        raise HarnessError(
            "repo_not_found", detail={"repo": repo_rel, "workspace": str(ws)}
        )
    for r in repos:
        vdir = r / versions_dir
        if vdir.is_dir():
            return r, radar.repo_key(r, ws), vdir
    raise HarnessError(
        "migrations_dir_not_found",
        detail={"versions_dir": versions_dir, "workspace": str(ws)},
    )


def resolve_default_base_ref(repo: Path, explicit: str = "") -> str:
    if explicit:
        return explicit
    for cand in ("origin/qa", "origin/main", "origin/master", "HEAD"):
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", cand],
            capture_output=True,
            text=True,
            timeout=2,
            env=offline(),
            check=False,
        )
        if proc.returncode == 0:
            return cand
    return "HEAD"


def allocate_migration(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    repo_rel: str = "",
    versions_dir: str = "alembic/versions",
    base_ref: str = "",
    slug: str = "",
    chain_reserved: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Atomically reserve the next free number, the one that `migration status` names, and its parent.

    What lies on branches and in worktrees is read before the transaction. Who asks at the same moment is told apart in
    it, by the reservations."""
    from harness_core import migration_map, migration_view

    repo, repo_key, _ = _resolve_migration_repo(workspace, repo_rel, versions_dir)
    versions_dir = Path(versions_dir).as_posix()
    # It decides by the settings, so where nobody knows which ones hold it is refused.
    settings = migration_map.settings_of(workspace)
    main = radar.canonical_workspace(repo)
    maps = migration_map.read(
        config, radar.canonical_workspace(workspace), main, also=versions_dir
    )
    found = next(m for m in maps if m["folder"] == versions_dir)
    about = {"repo": repo_key, "versions_dir": versions_dir}
    if not found["next"].isdecimal():
        return {"ok": False, **about, "reason": "no_number", "next": found["next"]}
    line = found["lines"][-1]
    resolved_base = base_ref or line["ref"]
    ref_heads = tuple(line["heads"])
    if base_ref:
        _, ref_heads = git_alembic_graph_at_ref(repo, versions_dir, base_ref)
    own = migration_view.last_of(found, migration_view.place_of(found, str(repo)))

    ts = int(time.time()) if now is None else now
    checkout = radar.checkout_label(workspace)
    clean_slug = _SLUG_RE.sub("_", slug.strip().lower()).strip("_")[:60]

    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        active = conn.execute(
            "SELECT * FROM migration_slots WHERE repo = ? AND status = 'reserved' ORDER BY created_at ASC",
            (repo_key,),
        ).fetchall()
        # Include ALL historical slots for `repo_key` (including released/landed whose files may be absent)
        # so the allocated revision never collides with PRIMARY KEY(repo, revision).
        all_repo_slots = conn.execute(
            "SELECT revision FROM migration_slots WHERE repo = ?",
            (repo_key,),
        ).fetchall()
        taken = [str(row["revision"]) for row in all_repo_slots]
        next_rev = migration_map.free(settings, found, taken)
        if chain_reserved and active:
            parent_rev = str(active[-1]["revision"])
        elif own and not base_ref:
            # One's own branch already has some, and the new one follows them.
            parent_rev = own
        else:
            parent_rev = ref_heads[-1] if ref_heads else ""

        conn.execute(
            """INSERT INTO migration_slots(
                 repo, revision, parent_revision, owner_thread, provider, checkout,
                 slug, base_ref, status, created_at, updated_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?)""",
            (
                repo_key,
                next_rev,
                parent_rev,
                actor.thread_id,
                actor.provider,
                checkout,
                clean_slug,
                resolved_base,
                ts,
                ts,
            ),
        )
        other_active = [
            {
                "revision": str(r["revision"]),
                "parent_revision": str(r["parent_revision"]),
                "owner_thread": str(r["owner_thread"]),
                "slug": str(r["slug"]),
            }
            for r in active
        ]

    after = migration_map.free(settings, found, [*taken, next_rev])
    migration_view.moved_on(
        migration_view.store(config.state, parity.store(main)), versions_dir, after
    )
    filename = (
        f"{next_rev}_{clean_slug}.py" if clean_slug else f"{next_rev}_migration.py"
    )
    return {
        "ok": True,
        **about,
        "base_ref": resolved_base,
        "base_heads": list(ref_heads),
        "revision": next_rev,
        "down_revision": parent_rev,
        "filename": filename,
        "owner_thread": actor.thread_id,
        "checkout": checkout,
        "other_active_reservations": other_active,
    }


def list_migrations(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo_rel: str = "",
    include_closed: bool = False,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """List reserved (or all) migration slots for the canonical workspace."""
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return []
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if not include_closed:
                clauses.append("status = 'reserved'")
            if repo_rel:
                clauses.append("repo = ?")
                params.append(repo_rel)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM migration_slots {where} ORDER BY created_at ASC",
                params,
            ).fetchall()
        except sqlite3.Error:
            if strict:
                raise
            return []
    return [
        {
            "repo": str(r["repo"]),
            "revision": str(r["revision"]),
            "parent_revision": str(r["parent_revision"]),
            "owner_thread": str(r["owner_thread"]),
            "provider": str(r["provider"]),
            "checkout": str(r["checkout"]),
            "slug": str(r["slug"]),
            "base_ref": str(r["base_ref"]),
            "status": str(r["status"]),
            "created_at": int(r["created_at"]),
        }
        for r in rows
    ]


def close_migration_slot(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    revision: str,
    *,
    repo_rel: str = "",
    status: str = "released",
    force: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    result = close_migration_slots(
        config,
        workspace,
        actor,
        [revision],
        repo_rel=repo_rel,
        status=status,
        force=force,
        now=now,
    )
    return {**result, "revision": revision}


def close_migration_slots(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    revisions: Sequence[str],
    *,
    repo_rel: str = "",
    status: str = "released",
    force: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Check all owners in the same transaction that closes the reservation set."""
    if status not in ("released", "landed"):
        raise HarnessError("invalid_migration_status", detail={"status": status})
    if not revisions or not db_path(config, workspace).is_file():
        return {"ok": True, "updated": 0}
    ts = int(time.time()) if now is None else now
    where = "revision IN (SELECT value FROM json_each(?)) AND status = 'reserved'"
    params = [json.dumps(sorted(set(revisions)))]
    if repo_rel:
        where += " AND repo = ?"
        params.append(repo_rel)
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        if not force:
            foreign = conn.execute(
                f"SELECT owner_thread FROM migration_slots WHERE {where} AND owner_thread NOT IN (SELECT value FROM json_each(?)) LIMIT 1",
                (*params, json.dumps(sorted(radar.actor_ids(actor)))),
            ).fetchone()
            if foreign:
                return {"ok": False, "updated": 0, "owner_thread": str(foreign[0])}
        cur = conn.execute(
            f"UPDATE migration_slots SET status = ?, updated_at = ? WHERE {where}",
            (status, ts, *params),
        )
        return {
            "ok": True,
            "updated": cur.rowcount,
            **({"status": status} if cur.rowcount else {}),
        }


def release_thread_resources_batch(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str,
    *,
    repo: str = "",
    repos: Sequence[str] = (),
    migration_status: str = "landed",
    release_migrations: bool = True,
    now: int | None = None,
) -> dict[str, int]:
    """Set-based O(1) release of resource locks and reserved migration slots owned by `thread_id`.

    Executes at most 2 SQL DML statements inside a single transaction regardless of whether
    the thread owns 1 or 1,000 locks/migrations. When `repo` or `repos` is provided, migration
    slot updates are scoped strictly to those repository key(s).
    """
    if migration_status not in ("released", "landed"):
        raise HarnessError(
            "invalid_migration_status", detail={"status": migration_status}
        )
    if not thread_id.strip() or not db_path(config, workspace).is_file():
        return {"locks": 0, "migrations": 0}
    ts = int(time.time()) if now is None else now
    target_repos = sorted(
        {
            part.strip()
            for raw in (repo, *repos)
            for part in raw.split(",")
            if part.strip()
        }
    )
    owners = json.dumps(sorted(radar.owner_ids(thread_id)))
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        lock_cur = conn.execute(
            "DELETE FROM resource_locks WHERE owner_thread IN (SELECT value FROM json_each(?))",
            (owners,),
        )
        migs_updated = 0
        if release_migrations:
            query = (
                "UPDATE migration_slots SET status = ?, updated_at = ? "
                "WHERE owner_thread IN (SELECT value FROM json_each(?)) AND status = 'reserved'"
            )
            params: list[str | int] = [migration_status, ts, owners]
            if target_repos:
                query += " AND repo IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(target_repos))
            migs_updated = conn.execute(query, params).rowcount
        return {"locks": lock_cur.rowcount, "migrations": migs_updated}
