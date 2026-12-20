"""Deterministic Tree-SHA Verification Receipts and flake history.

Keys verification receipts by `(canonical_workspace, repo, git_tree_sha, targets_hash,
files_digest, policy_hash)` in SQLite WAL so `harness verify`, `harness land-check`,
`harness land`, and `harness work submit` can:
- Reuse a fresh passing receipt in milliseconds when the exact verified tree and
  policy have not changed.
- Track flaky steps (same tree SHA both passing and failing) and repeated failures.
- Emit machine-actionable remediation entries for high-confidence AST sensor blocks,
  leak hits, and peer collisions.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time
import zlib
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import urlparse

from harness_core import files, paths, radar, sensors
from harness_core.errors import HarnessError

DEFAULT_RECEIPT_MAX_AGE_S: Final = 3600
RETENTION_DAYS: Final = 30
MAX_RECEIPTS: Final = 2_000
MAX_STEP_HISTORY: Final = 10_000
MAX_VISUAL_RECEIPTS: Final = 500
_PRUNE_STRIDE: Final = 100
_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"

HIGH_CONFIDENCE_SENSOR_RULES: Final[frozenset[str]] = frozenset(
    {
        "arch.alembic_multi_head",
        "arch.alembic_untracked_parent",
        "arch.silent_except",
        "arch.n_plus_one_loop",
        "arch.hardcoded_customer_branch",
        "arch.broad_git_stage",
    }
)

_DDL: Final = """
CREATE TABLE IF NOT EXISTS receipts(
  receipt_id TEXT PRIMARY KEY,
  repo TEXT NOT NULL,
  tree_sha TEXT NOT NULL,
  targets_hash TEXT NOT NULL,
  files_digest TEXT NOT NULL,
  policy_hash TEXT NOT NULL,
  run_tests INTEGER NOT NULL DEFAULT 1,
  ok INTEGER NOT NULL DEFAULT 0,
  targets_json TEXT NOT NULL DEFAULT '[]',
  sensor_findings_json TEXT NOT NULL DEFAULT '[]',
  steps_json TEXT NOT NULL DEFAULT '[]',
  duration_ms REAL NOT NULL DEFAULT 0,
  thread_id TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS receipts_lookup
  ON receipts(repo, tree_sha, targets_hash, files_digest, policy_hash, ok, created_at DESC);
CREATE INDEX IF NOT EXISTS receipts_by_thread
  ON receipts(thread_id, ok, created_at DESC);
CREATE INDEX IF NOT EXISTS receipts_by_time
  ON receipts(created_at);

CREATE TABLE IF NOT EXISTS step_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL,
  step_name TEXT NOT NULL,
  targets_hash TEXT NOT NULL,
  tree_sha TEXT NOT NULL,
  ok INTEGER NOT NULL,
  duration_ms REAL NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS step_history_flake
  ON step_history(repo, step_name, tree_sha, created_at);
CREATE INDEX IF NOT EXISTS step_history_time
  ON step_history(created_at);

CREATE TABLE IF NOT EXISTS review_receipts(
  review_id TEXT PRIMARY KEY,
  repo TEXT NOT NULL,
  tree_sha TEXT NOT NULL,
  targets_hash TEXT NOT NULL,
  author_provider TEXT NOT NULL,
  reviewer_provider TEXT NOT NULL,
  reviewer_model TEXT NOT NULL DEFAULT '',
  cross_provider INTEGER NOT NULL DEFAULT 0,
  verdict TEXT NOT NULL DEFAULT 'pass',
  summary TEXT NOT NULL DEFAULT '',
  thread_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS review_receipts_lookup
  ON review_receipts(repo, tree_sha, created_at DESC);
CREATE INDEX IF NOT EXISTS review_receipts_time
  ON review_receipts(created_at);

CREATE TABLE IF NOT EXISTS visual_receipts(
  visual_id TEXT PRIMARY KEY,
  repo TEXT NOT NULL,
  tree_sha TEXT NOT NULL,
  targets_hash TEXT NOT NULL,
  policy_hash TEXT NOT NULL,
  base_url TEXT NOT NULL DEFAULT '',
  routes_json TEXT NOT NULL DEFAULT '[]',
  captures_json TEXT NOT NULL DEFAULT '[]',
  spec_refs_json TEXT NOT NULL DEFAULT '[]',
  ok INTEGER NOT NULL DEFAULT 0,
  review_verdict TEXT NOT NULL DEFAULT 'pending',
  author_provider TEXT NOT NULL DEFAULT '',
  reviewer_provider TEXT NOT NULL DEFAULT '',
  reviewer_model TEXT NOT NULL DEFAULT '',
  cross_provider INTEGER NOT NULL DEFAULT 0,
  review_summary TEXT NOT NULL DEFAULT '',
  thread_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS visual_receipts_lookup
  ON visual_receipts(repo, tree_sha, created_at DESC);
CREATE INDEX IF NOT EXISTS visual_receipts_tree
  ON visual_receipts(tree_sha, created_at DESC);
CREATE INDEX IF NOT EXISTS visual_receipts_time
  ON visual_receipts(created_at);
"""


@dataclass(frozen=True)
class TreeFingerprint:
    repo: str
    tree_sha: str
    targets_hash: str
    files_digest: str
    policy_hash: str
    repo_trees: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "receipts" / (radar.workspace_id(workspace) + ".sqlite3")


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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _policy_hash(workspace: Path) -> str:
    ws = workspace.resolve()
    h = hashlib.sha256()
    h.update(("rules:" + ",".join(sensors.ALL_RULES) + "\n").encode("utf-8"))
    for candidate in (
        ws / ".harness-sensors.json",
        radar.canonical_workspace(ws) / ".harness-sensors.json",
    ):
        if candidate.is_file():
            try:
                h.update(b"sensors:")
                h.update(candidate.read_bytes())
                h.update(b"\n")
                break
            except OSError:
                continue
    return h.hexdigest()[:32]


def _files_digest(workspace: Path, sorted_targets: Sequence[str]) -> str:
    ws = workspace.resolve()
    h = hashlib.sha256()
    for rel in sorted_targets:
        full = ws / rel
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        try:
            if full.is_file() and not full.is_symlink():
                h.update(b"F:")
                h.update(_sha256_bytes(full.read_bytes()).encode("ascii"))
            elif full.is_symlink():
                h.update(b"L:")
                h.update(os.readlink(full).encode("utf-8", errors="replace"))
            else:
                h.update(b"M")
        except OSError:
            h.update(b"E")
        h.update(b"\n")
    return h.hexdigest()[:32]


def _git_tree_sha_for_paths(repo: Path, repo_paths: Sequence[str]) -> str | None:
    """Compute a deterministic git tree SHA for HEAD + working-tree target paths without touching .git/index."""
    if not (repo / ".git").exists():
        return None
    tmp_fd, tmp_name = tempfile.mkstemp(prefix="harness-idx-", suffix=".idx")
    os.close(tmp_fd)
    # Remove the empty placeholder so git creates a valid index file.
    try:
        os.unlink(tmp_name)
    except OSError:
        pass
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = tmp_name
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            check=False,
        )
        if head.returncode == 0:
            rt = subprocess.run(
                ["git", "-C", str(repo), "read-tree", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
                check=False,
            )
            if rt.returncode != 0:
                return None
        if repo_paths:
            upd = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "update-index",
                    "--add",
                    "--remove",
                    "--",
                    *repo_paths,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
                check=False,
            )
            if upd.returncode != 0:
                return None
        wt = subprocess.run(
            ["git", "-C", str(repo), "write-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
            check=False,
        )
        if wt.returncode == 0:
            sha = wt.stdout.strip()
            if len(sha) >= 40:
                return sha
        return None
    except OSError, subprocess.SubprocessError:
        return None
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def git_tree_sha_for_commit(repo: Path, ref: str = "HEAD") -> str | None:
    """Read the exact git tree SHA of a committed ref (e.g. a branch or worktree HEAD)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{tree}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError, subprocess.SubprocessError:
        return None
    return None


def targets_hash_for(targets: Sequence[str]) -> str:
    """Deterministic target-selection digest shared by verification receipts and landing checks."""
    sorted_targets = sorted(set(targets))
    return _sha256_bytes(
        json.dumps(sorted_targets, separators=(",", ":")).encode("utf-8")
    )[:32]


def canonical_repo_key(repo: Path, workspace: Path) -> str:
    """Return a stable repository identifier shared across root checkouts and linked worktrees."""
    r = repo.resolve()
    ws = workspace.resolve()
    if r == ws:
        return radar.canonical_workspace(r).name
    try:
        return r.relative_to(ws).as_posix()
    except ValueError:
        return radar.canonical_workspace(r).name


def compute_tree_fingerprint(
    workspace: Path,
    targets: Sequence[str],
) -> TreeFingerprint:
    """Compute the deterministic git-tree + files-digest + policy fingerprint for target paths."""
    ws = workspace.resolve()
    sorted_targets = sorted(set(targets))
    targets_hash = targets_hash_for(sorted_targets)
    fdigest = _files_digest(ws, sorted_targets)
    phash = _policy_hash(ws)

    repos = sorted(radar.discover_repos(ws), key=lambda p: len(p.parts), reverse=True)
    grouped: dict[Path, list[str]] = {}
    for rel in sorted_targets:
        full = (ws / rel).resolve(strict=False)
        owner = ws
        for repo in repos:
            try:
                full.relative_to(repo)
                owner = repo
                break
            except ValueError:
                continue
        grouped.setdefault(owner, []).append(full.relative_to(owner).as_posix())

    repo_trees: dict[str, str] = {}
    for repo, rpaths in sorted(grouped.items(), key=lambda kv: str(kv[0])):
        label = canonical_repo_key(repo, ws)
        tsha = _git_tree_sha_for_paths(repo, rpaths)
        if tsha is None:
            tsha = _sha256_bytes(f"{label}:{fdigest}".encode())[:40]
        repo_trees[label] = tsha

    if len(repo_trees) == 1:
        repo_key, tree_sha = next(iter(repo_trees.items()))
    elif repo_trees:
        repo_key = ",".join(sorted(repo_trees))
        tree_sha = _sha256_bytes(
            json.dumps(sorted(repo_trees.items()), separators=(",", ":")).encode()
        )[:40]
    else:
        repo_key = canonical_repo_key(ws, ws)
        tree_sha = _sha256_bytes(f"empty:{repo_key}".encode())[:40]

    return TreeFingerprint(
        repo=repo_key,
        tree_sha=tree_sha,
        targets_hash=targets_hash,
        files_digest=fdigest,
        policy_hash=phash,
        repo_trees=repo_trees,
    )


def _prune_conn(conn: sqlite3.Connection, *, now: int) -> None:
    cutoff = now - RETENTION_DAYS * 86_400
    conn.execute("DELETE FROM receipts WHERE created_at < ?", (cutoff,))
    conn.execute("DELETE FROM step_history WHERE created_at < ?", (cutoff,))
    conn.execute("DELETE FROM review_receipts WHERE created_at < ?", (cutoff,))
    r_cnt = int(conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
    if r_cnt > MAX_RECEIPTS:
        conn.execute(
            "DELETE FROM receipts WHERE receipt_id IN "
            "(SELECT receipt_id FROM receipts ORDER BY created_at ASC LIMIT ?)",
            (r_cnt - MAX_RECEIPTS,),
        )
    s_cnt = int(conn.execute("SELECT COUNT(*) FROM step_history").fetchone()[0])
    if s_cnt > MAX_STEP_HISTORY:
        conn.execute(
            "DELETE FROM step_history WHERE id IN "
            "(SELECT id FROM step_history ORDER BY id ASC LIMIT ?)",
            (s_cnt - MAX_STEP_HISTORY,),
        )


def _row_to_receipt(row: sqlite3.Row) -> dict[str, Any]:
    def _loads_list(raw: object) -> list[Any]:
        try:
            val = json.loads(str(raw))
            return cast(list[Any], val) if isinstance(val, list) else []
        except ValueError:
            return []

    steps_list = _loads_list(row["steps_json"])
    flaky_warnings: list[str] = []
    for st in steps_list:
        if isinstance(st, dict):
            sd = cast(dict[str, Any], st)
            out_txt = str(sd.get("output", ""))
            if out_txt.startswith("[flaky-retry-recovered]"):
                flaky_warnings.append(
                    f"FLAKY TEST RECOVERED ON RETRY: {sd.get('repo', '')}/{sd.get('name', '')} "
                    "failed first attempt and passed on 1x quarantine retry — fix or stabilize this test."
                )

    return {
        "receipt_id": str(row["receipt_id"]),
        "repo": str(row["repo"]),
        "tree_sha": str(row["tree_sha"]),
        "targets_hash": str(row["targets_hash"]),
        "files_digest": str(row["files_digest"]),
        "policy_hash": str(row["policy_hash"]),
        "run_tests": bool(row["run_tests"]),
        "ok": bool(row["ok"]),
        "targets": _loads_list(row["targets_json"]),
        "sensor_findings": _loads_list(row["sensor_findings_json"]),
        "steps": steps_list,
        "flaky_warnings": flaky_warnings,
        "duration_ms": float(row["duration_ms"]),
        "thread_id": str(row["thread_id"]),
        "provider": str(row["provider"]),
        "created_at": int(row["created_at"]),
    }


def save_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    fingerprint: TreeFingerprint,
    targets: Sequence[str],
    sensor_findings: Sequence[dict[str, Any]],
    steps: Sequence[dict[str, Any]],
    ok: bool,
    duration_ms: float,
    run_tests: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Persist a deterministic verification receipt and step history in one SQLite transaction."""
    ts = int(time.time()) if now is None else now
    rid_seed = (
        f"{fingerprint.repo}:{fingerprint.tree_sha}:{fingerprint.targets_hash}:"
        f"{fingerprint.files_digest}:{fingerprint.policy_hash}:{int(run_tests)}:{int(ok)}:{ts}"
    )
    receipt_id = "rcpt-" + _sha256_bytes(rid_seed.encode("utf-8"))[:16]
    targets_json = json.dumps(list(targets), separators=(",", ":"))
    sensors_json = json.dumps(list(sensor_findings), separators=(",", ":"))
    steps_json = json.dumps(list(steps), separators=(",", ":"))

    step_rows = [
        (
            str(s.get("repo", fingerprint.repo)),
            str(s.get("name", "step")),
            fingerprint.targets_hash,
            fingerprint.tree_sha,
            1 if s.get("ok") else 0,
            float(s.get("duration_ms", 0.0)),
            ts,
        )
        for s in steps
    ]

    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        conn.execute(
            """INSERT OR REPLACE INTO receipts(
                 receipt_id, repo, tree_sha, targets_hash, files_digest, policy_hash,
                 run_tests, ok, targets_json, sensor_findings_json, steps_json,
                 duration_ms, thread_id, provider, created_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                receipt_id,
                fingerprint.repo,
                fingerprint.tree_sha,
                fingerprint.targets_hash,
                fingerprint.files_digest,
                fingerprint.policy_hash,
                1 if run_tests else 0,
                1 if ok else 0,
                targets_json,
                sensors_json,
                steps_json,
                float(duration_ms),
                actor.thread_id,
                actor.provider,
                ts,
            ),
        )
        pruned = False
        if step_rows:
            conn.executemany(
                """INSERT INTO step_history(
                     repo, step_name, targets_hash, tree_sha, ok, duration_ms, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?)""",
                step_rows,
            )
            max_row = conn.execute("SELECT MAX(id) FROM step_history").fetchone()
            max_id = int(max_row[0]) if (max_row and max_row[0] is not None) else 0
            if max_id > 0 and (max_id % _PRUNE_STRIDE) < len(step_rows):
                _prune_conn(conn, now=ts)
                pruned = True
        if not pruned:
            # Also prune zero-step receipts unconditionally on receipt rowid stride so receipts never grow unbounded!
            rc_row = conn.execute("SELECT MAX(rowid) FROM receipts").fetchone()
            rc_id = int(rc_row[0]) if (rc_row and rc_row[0] is not None) else 0
            if rc_id > 0 and (rc_id % _PRUNE_STRIDE == 0):
                _prune_conn(conn, now=ts)
        row = conn.execute(
            "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        assert row is not None
        return _row_to_receipt(row)


def receipt_has_executed_tests(rec: dict[str, Any]) -> bool:
    """Return True iff the receipt recorded at least one executed passing test step."""
    if not rec.get("run_tests"):
        return False
    steps = cast(list[Any], rec.get("steps") or [])
    if not steps:
        return False
    return any(
        isinstance(s, dict)
        and bool(cast(dict[str, Any], s).get("ok"))
        and "test" in str(cast(dict[str, Any], s).get("name", "")).lower()
        for s in steps
    )


_receipt_has_executed_tests = receipt_has_executed_tests


def lookup_fresh_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    fingerprint: TreeFingerprint,
    require_tests: bool = False,
    max_age_s: int = DEFAULT_RECEIPT_MAX_AGE_S,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Return the latest receipt for this exact fingerprint iff it is fresh, passing, and satisfies `require_tests`.

    Always selects the latest attempt across ALL modes first (never filtering on `ok = 1` or `run_tests = 1`
    in SQL) so a newer failure — even from a `--no-tests` run — strictly invalidates any earlier passing receipt.
    """
    ts = int(time.time()) if now is None else now
    cutoff = ts - max(0, max_age_s)
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(
                """SELECT * FROM receipts
                   WHERE repo = ?
                     AND tree_sha = ?
                     AND targets_hash = ?
                     AND files_digest = ?
                     AND policy_hash = ?
                   ORDER BY created_at DESC, rowid DESC
                   LIMIT 1""",
                (
                    fingerprint.repo,
                    fingerprint.tree_sha,
                    fingerprint.targets_hash,
                    fingerprint.files_digest,
                    fingerprint.policy_hash,
                ),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None or int(row["ok"]) != 1 or int(row["created_at"]) < cutoff:
            return None
        rec = _row_to_receipt(row)
        if require_tests and not _receipt_has_executed_tests(rec):
            return None
        return rec


def lookup_latest_receipt_by_tree(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    tree_sha: str,
    targets_hash: str = "",
    require_tests: bool = False,
    max_age_s: int = DEFAULT_RECEIPT_MAX_AGE_S,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Look up the latest receipt for a committed `(repo, tree_sha)`, validating policy, target selection, and latest-attempt truth."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    cutoff = ts - max(0, max_age_s)
    phash = _policy_hash(ws)
    with open_db(config, ws, write=False) as conn:
        if conn is None:
            return None
        try:
            if targets_hash:
                row = conn.execute(
                    """SELECT * FROM receipts
                       WHERE repo = ?
                         AND tree_sha = ?
                         AND targets_hash = ?
                         AND policy_hash = ?
                       ORDER BY created_at DESC, rowid DESC
                       LIMIT 1""",
                    (repo, tree_sha, targets_hash, phash),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT * FROM receipts
                       WHERE repo = ?
                         AND tree_sha = ?
                         AND policy_hash = ?
                       ORDER BY created_at DESC, rowid DESC
                       LIMIT 1""",
                    (repo, tree_sha, phash),
                ).fetchone()
        except sqlite3.Error:
            return None
        if row is None or int(row["ok"]) != 1 or int(row["created_at"]) < cutoff:
            return None
        rec = _row_to_receipt(row)
        if require_tests and not _receipt_has_executed_tests(rec):
            return None
        return rec


def get_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    receipt_id: str,
) -> dict[str, Any] | None:
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()
        except sqlite3.Error:
            return None
        return _row_to_receipt(row) if row is not None else None


def latest_passing_ts(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str,
) -> int:
    """Return the most recent passing receipt timestamp for this thread (or 0 if none)."""
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return 0
        try:
            row = conn.execute(
                "SELECT MAX(created_at) AS ts FROM receipts WHERE thread_id = ? AND ok = 1",
                (thread_id,),
            ).fetchone()
        except sqlite3.Error:
            return 0
        if row is None or row["ts"] is None:
            return 0
        return int(row["ts"])


def record_step_attempt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    step_name: str,
    targets_hash: str,
    tree_sha: str,
    ok: bool,
    duration_ms: float = 0.0,
    now: int | None = None,
) -> None:
    """Append a single step execution attempt to `step_history` (e.g. initial failure before flaky retry)."""
    ts = int(time.time()) if now is None else now
    try:
        with open_db(config, workspace, write=True) as conn:
            assert conn is not None
            conn.execute(
                """INSERT INTO step_history(
                     repo, step_name, targets_hash, tree_sha, ok, duration_ms, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (
                    repo,
                    step_name,
                    targets_hash,
                    tree_sha,
                    1 if ok else 0,
                    float(duration_ms),
                    ts,
                ),
            )
    except OSError, sqlite3.Error:
        pass


def flaky_summary(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    days: int = 14,
    now: int | None = None,
) -> dict[str, Any]:
    """Detect flaky steps (same tree SHA pass+fail OR alternating consecutive pass/fail) and repeated failures."""
    ts = int(time.time()) if now is None else now
    cutoff = ts - max(1, days) * 86_400
    empty: dict[str, Any] = {"flaky_steps": [], "repeated_failures": []}
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return empty
        try:
            flaky_rows = conn.execute(
                """WITH per_tree AS (
                     SELECT repo, step_name, targets_hash, tree_sha,
                            SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS passes,
                            SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS fails
                     FROM step_history
                     WHERE created_at >= ?
                     GROUP BY repo, step_name, targets_hash, tree_sha
                   ),
                   same_tree_flaky AS (
                     SELECT repo, step_name, targets_hash,
                            COUNT(*) AS flaky_trees,
                            SUM(passes) AS passes,
                            SUM(fails) AS fails
                     FROM per_tree
                     WHERE passes > 0 AND fails > 0
                     GROUP BY repo, step_name, targets_hash
                   ),
                   ordered AS (
                     SELECT repo, step_name, targets_hash, ok,
                            LAG(ok) OVER (
                              PARTITION BY repo, step_name, targets_hash
                              ORDER BY created_at ASC, id ASC
                            ) AS prev_ok
                     FROM step_history
                     WHERE created_at >= ?
                   ),
                   alternating AS (
                     SELECT repo, step_name, targets_hash,
                            SUM(CASE WHEN prev_ok IS NOT NULL AND ok != prev_ok THEN 1 ELSE 0 END) AS flips,
                            SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS passes,
                            SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS fails
                     FROM ordered
                     GROUP BY repo, step_name, targets_hash
                     HAVING flips >= 2
                   ),
                   combined AS (
                     SELECT repo, step_name, targets_hash, passes, fails, 'same_tree' AS reason, flaky_trees AS score
                     FROM same_tree_flaky
                     UNION ALL
                     SELECT a.repo, a.step_name, a.targets_hash, a.passes, a.fails, 'alternating' AS reason, a.flips AS score
                     FROM alternating a
                     WHERE NOT EXISTS (
                       SELECT 1 FROM same_tree_flaky s
                       WHERE s.repo = a.repo
                         AND s.step_name = a.step_name
                         AND s.targets_hash = a.targets_hash
                     )
                   )
                   SELECT repo, step_name, targets_hash, passes, fails, reason, score
                   FROM combined
                   ORDER BY fails DESC, score DESC, step_name ASC
                   LIMIT 12""",
                (cutoff, cutoff),
            ).fetchall()
            fail_rows = conn.execute(
                """SELECT repo, step_name, COUNT(*) AS failures
                   FROM step_history
                   WHERE created_at >= ? AND ok = 0
                   GROUP BY repo, step_name
                   HAVING COUNT(*) >= 2
                   ORDER BY failures DESC, step_name ASC
                   LIMIT 8""",
                (cutoff,),
            ).fetchall()
        except sqlite3.Error:
            return empty
    return {
        "flaky_steps": [
            {
                "repo": str(r["repo"]),
                "step": str(r["step_name"]),
                "targets_hash": str(r["targets_hash"]),
                "passes": int(r["passes"]),
                "fails": int(r["fails"]),
                "reason": str(r["reason"]),
            }
            for r in flaky_rows
        ],
        "repeated_failures": [
            {
                "repo": str(r["repo"]),
                "step": str(r["step_name"]),
                "failures": int(r["failures"]),
            }
            for r in fail_rows
        ],
    }


def known_flaky_steps(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    days: int = 14,
    now: int | None = None,
) -> set[tuple[str, str, str]]:
    """Return `(repo, step_name, targets_hash)` keys currently identified as flaky in recent history."""
    summary = flaky_summary(config, workspace, days=days, now=now)
    return {
        (str(item["repo"]), str(item["step"]), str(item.get("targets_hash", "")))
        for item in cast(list[dict[str, Any]], summary.get("flaky_steps", []))
    }


def save_review_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    fingerprint: TreeFingerprint,
    author_provider: str,
    reviewer_provider: str,
    reviewer_model: str = "",
    verdict: str = "pass",
    summary: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Persist a blind review receipt recording author_provider vs reviewer_provider."""
    ts = int(time.time()) if now is None else now
    clean_author = author_provider.strip() or "unknown"
    clean_reviewer = reviewer_provider.strip() or "unknown"
    cross = (
        clean_author != "unknown"
        and clean_reviewer != "unknown"
        and clean_author.lower() != clean_reviewer.lower()
    )
    seed = f"rev:{fingerprint.repo}:{fingerprint.tree_sha}:{clean_author}:{clean_reviewer}:{ts}"
    review_id = "rev-" + _sha256_bytes(seed.encode("utf-8"))[:16]
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        conn.execute(
            """INSERT OR REPLACE INTO review_receipts(
                 review_id, repo, tree_sha, targets_hash, author_provider,
                 reviewer_provider, reviewer_model, cross_provider,
                 verdict, summary, thread_id, created_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                review_id,
                fingerprint.repo,
                fingerprint.tree_sha,
                fingerprint.targets_hash,
                clean_author,
                clean_reviewer,
                reviewer_model.strip(),
                1 if cross else 0,
                verdict.strip() or "pass",
                " ".join(summary.split())[:300],
                actor.thread_id,
                ts,
            ),
        )
    return {
        "review_id": review_id,
        "repo": fingerprint.repo,
        "tree_sha": fingerprint.tree_sha,
        "targets_hash": fingerprint.targets_hash,
        "author_provider": clean_author,
        "reviewer_provider": clean_reviewer,
        "reviewer_model": reviewer_model.strip(),
        "cross_provider": cross,
        "verdict": verdict.strip() or "pass",
        "summary": " ".join(summary.split())[:300],
        "thread_id": actor.thread_id,
        "created_at": ts,
    }


def latest_review_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    tree_sha: str,
) -> dict[str, Any] | None:
    """Look up the most recent blind review receipt for a `(repo, tree_sha)`."""
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(
                """SELECT * FROM review_receipts
                   WHERE repo = ? AND tree_sha = ?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (repo, tree_sha),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        return {
            "review_id": str(row["review_id"]),
            "repo": str(row["repo"]),
            "tree_sha": str(row["tree_sha"]),
            "targets_hash": str(row["targets_hash"]),
            "author_provider": str(row["author_provider"]),
            "reviewer_provider": str(row["reviewer_provider"]),
            "reviewer_model": str(row["reviewer_model"]),
            "cross_provider": bool(row["cross_provider"]),
            "verdict": str(row["verdict"]),
            "summary": str(row["summary"]),
            "thread_id": str(row["thread_id"]),
            "created_at": int(row["created_at"]),
        }


def format_actionable_failures(
    *,
    collisions: Sequence[dict[str, Any]] = (),
    leak_hits: Sequence[dict[str, Any]] = (),
    sensor_findings: Sequence[dict[str, Any]] = (),
    failed_steps: Sequence[dict[str, Any]] = (),
    conflicts: Sequence[str] = (),
    visual_issues: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Build structured, machine-actionable remediation entries with exact file:line and fix commands."""
    items: list[dict[str, Any]] = []
    for col in collisions:
        peers = [
            str(p.get("thread_id", ""))
            for p in cast(list[dict[str, Any]], col.get("peers", []))
            if p.get("thread_id")
        ]
        items.append(
            {
                "category": "collision",
                "rule": "radar.peer_collision",
                "path": str(col.get("path", "")),
                "line": 1,
                "message": f"Active peer thread(s) own this path: {', '.join(peers) or 'unknown'}.",
                "fix": "Steer the owning thread directly to coordinate shared edits before landing.",
                "command": f"harness radar who {col.get('path', '')}",
            }
        )
    for hit in leak_hits:
        items.append(
            {
                "category": "leak",
                "rule": str(hit.get("pattern", "leak.secret")),
                "path": str(hit.get("path", "")),
                "line": int(hit.get("line", 1)),
                "message": f"Secret or private denylist match ({hit.get('pattern', 'secret')}) at column {hit.get('col', 1)}.",
                "fix": "Remove or externalize the secret/private name before staging, committing, or publishing.",
                "command": f"harness leak scan --paths {hit.get('path', '')}",
            }
        )
    for sf in sensor_findings:
        items.append(
            {
                "category": "sensor",
                "rule": str(sf.get("rule", "arch.sensor")),
                "path": str(sf.get("path", "")),
                "line": int(sf.get("line", 1)),
                "message": str(sf.get("message", "")),
                "fix": str(sf.get("fix", "")),
                "command": f"harness sensors {sf.get('path', '')}",
            }
        )
    for step in failed_steps:
        if step.get("ok"):
            continue
        items.append(
            {
                "category": "verify",
                "rule": f"verify.{step.get('name', 'step')}",
                "path": str(step.get("repo", "")),
                "line": 1,
                "message": f"Verification step '{step.get('name', 'step')}' failed in {step.get('repo', '')}.",
                "fix": "Inspect the failing step output below, fix the defect, and re-run `harness verify`.",
                "command": " ".join(cast(list[str], step.get("command", [])))[:200],
            }
        )
    for cpath in conflicts:
        items.append(
            {
                "category": "conflict",
                "rule": "git.merge_conflict",
                "path": cpath,
                "line": 1,
                "message": f"Merge conflict against integration target on {cpath}.",
                "fix": "Rebase or merge the target ref into the feature worktree, resolve conflicts, and re-verify.",
                "command": "git status -sb",
            }
        )
    for vis in visual_issues:
        items.append(
            {
                "category": "visual",
                "rule": str(vis.get("rule", "ui.visual_proof")),
                "path": str(vis.get("path", "")),
                "line": int(vis.get("line", 1)),
                "message": str(vis.get("message", "")),
                "fix": str(
                    vis.get(
                        "fix",
                        "Capture fresh default-route screenshots with `harness ui capture` and review visually via `harness consult --visual`.",
                    )
                ),
                "command": str(vis.get("command", "harness ui routes")),
            }
        )
    return items


def visual_proof_dir(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "visual-proof" / radar.workspace_id(workspace)


def _normalize_visual_route(route: str) -> str:
    cleaned = route.strip()
    if not cleaned:
        return "/"
    base = cleaned.split("?", 1)[0].split("#", 1)[0].strip()
    if not base.startswith("/"):
        base = "/" + base
    if len(base) > 1:
        base = base.rstrip("/")
    return base or "/"


def _row_to_visual_receipt(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "visual_id": str(row["visual_id"]),
        "repo": str(row["repo"]),
        "tree_sha": str(row["tree_sha"]),
        "targets_hash": str(row["targets_hash"]),
        "policy_hash": str(row["policy_hash"]),
        "base_url": str(row["base_url"]),
        "routes": cast(list[str], json.loads(str(row["routes_json"]))),
        "captures": cast(list[dict[str, Any]], json.loads(str(row["captures_json"]))),
        "spec_refs": cast(list[dict[str, Any]], json.loads(str(row["spec_refs_json"]))),
        "ok": bool(row["ok"]),
        "review_verdict": str(row["review_verdict"]),
        "author_provider": str(row["author_provider"]),
        "reviewer_provider": str(row["reviewer_provider"]),
        "reviewer_model": str(row["reviewer_model"]),
        "cross_provider": bool(row["cross_provider"]),
        "review_summary": str(row["review_summary"]),
        "thread_id": str(row["thread_id"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


_PNG_CHANNELS: Final[dict[int, int]] = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_PNG_VALID_DEPTHS: Final[dict[int, tuple[int, ...]]] = {
    0: (1, 2, 4, 8, 16),
    2: (8, 16),
    3: (1, 2, 4, 8),
    4: (8, 16),
    6: (8, 16),
}
_ADAM7_PASSES: Final[tuple[tuple[int, int, int, int], ...]] = (
    (0, 0, 8, 8),
    (4, 0, 8, 8),
    (0, 4, 4, 8),
    (2, 0, 4, 4),
    (0, 2, 2, 4),
    (1, 0, 2, 2),
    (0, 1, 1, 2),
)
_VIEWPORT_DIM_RE: Final = re.compile(r"^(\d{3,4})x(\d{3,4})$")


def _expected_png_raw_size(
    width: int, height: int, bit_depth: int, color_type: int, interlace: int
) -> int:
    channels = _PNG_CHANNELS[color_type]
    if interlace == 0:
        row_bytes = (width * channels * bit_depth + 7) // 8
        return height * (1 + row_bytes)
    total = 0
    for x0, y0, dx, dy in _ADAM7_PASSES:
        pw = (width - x0 + dx - 1) // dx
        ph = (height - y0 + dy - 1) // dy
        if pw > 0 and ph > 0:
            row_bytes = (pw * channels * bit_depth + 7) // 8
            total += ph * (1 + row_bytes)
    return total


_MAX_PNG_RAW_BYTES: Final = 128 * 1024 * 1024  # 128 MiB decompression ceiling


def _validate_png_scanline_filters(
    raw: bytes, width: int, height: int, bit_depth: int, color_type: int, interlace: int
) -> bool:
    channels = _PNG_CHANNELS[color_type]
    if interlace == 0:
        row_stride = 1 + (width * channels * bit_depth + 7) // 8
        for y in range(height):
            if raw[y * row_stride] > 4:
                return False
        return True
    pos = 0
    for x0, y0, dx, dy in _ADAM7_PASSES:
        pw = (width - x0 + dx - 1) // dx
        ph = (height - y0 + dy - 1) // dy
        if pw > 0 and ph > 0:
            row_stride = 1 + (pw * channels * bit_depth + 7) // 8
            for _ in range(ph):
                if raw[pos] > 4:
                    return False
                pos += row_stride
    return pos == len(raw)


def is_valid_png_bytes(data: bytes) -> tuple[bool, int, int]:
    """Verify full RFC-2083 PNG integrity: signature, chunk CRCs, unique IHDR, PLTE, bounded IDAT scanline filters, and IEND."""
    n = len(data)
    if n < 45 or not data.startswith(_PNG_SIGNATURE):
        return (False, 0, 0)
    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    interlace = 0
    saw_ihdr = False
    saw_plte = False
    saw_idat = False
    idat_ended = False
    saw_iend = False
    idat_chunks: list[bytes] = []

    while pos + 12 <= n:
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        crc_end = data_end + 4
        if crc_end > n:
            return (False, 0, 0)
        cdata = data[data_start:data_end]
        expected_crc = struct.unpack(">I", data[data_end:crc_end])[0]
        if (zlib.crc32(ctype + cdata) & 0xFFFFFFFF) != expected_crc:
            return (False, 0, 0)

        if not saw_ihdr:
            if ctype != b"IHDR" or length != 13:
                return (False, 0, 0)
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", cdata
            )
            if (
                width <= 0
                or height <= 0
                or width > 16384
                or height > 32768
                or color_type not in _PNG_CHANNELS
                or bit_depth not in _PNG_VALID_DEPTHS[color_type]
                or comp != 0
                or filt != 0
                or interlace not in (0, 1)
            ):
                return (False, 0, 0)
            saw_ihdr = True
        elif ctype == b"IHDR":
            # Duplicate IHDR chunk is invalid per RFC-2083.
            return (False, 0, 0)
        elif ctype == b"PLTE":
            # Per RFC-2083: PLTE must precede IDAT, appear at most once, and is forbidden for grayscale (0, 4).
            if (
                saw_plte
                or saw_idat
                or color_type in (0, 4)
                or length == 0
                or length % 3 != 0
                or length // 3 > (1 << bit_depth if color_type == 3 else 256)
            ):
                return (False, 0, 0)
            saw_plte = True
        elif ctype == b"IDAT":
            if idat_ended:
                return (False, 0, 0)
            saw_idat = True
            idat_chunks.append(cdata)
        elif ctype == b"IEND":
            if length != 0 or crc_end != n:
                return (False, 0, 0)
            saw_iend = True
            pos = crc_end
            break
        else:
            # Unknown critical chunks (bit 5 of first byte == 0) MUST be rejected per RFC-2083.
            if (ctype[0] & 0x20) == 0:
                return (False, 0, 0)
            if saw_idat:
                idat_ended = True
        pos = crc_end

    if not saw_ihdr or not saw_iend or not idat_chunks or pos != n:
        return (False, 0, 0)
    if color_type == 3 and not saw_plte:
        return (False, 0, 0)
    expected_raw = _expected_png_raw_size(
        width, height, bit_depth, color_type, interlace
    )
    if expected_raw <= 0 or expected_raw > _MAX_PNG_RAW_BYTES:
        return (False, 0, 0)
    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(b"".join(idat_chunks), expected_raw + 1)
        if not decomp.eof or decomp.unconsumed_tail or decomp.unused_data:
            return (False, 0, 0)
    except zlib.error:
        return (False, 0, 0)
    if len(raw) != expected_raw:
        return (False, 0, 0)
    if not _validate_png_scanline_filters(
        raw, width, height, bit_depth, color_type, interlace
    ):
        return (False, 0, 0)
    return (True, int(width), int(height))


def fold_dims_match_viewport(width: int, height: int, viewport: str) -> bool:
    m = _VIEWPORT_DIM_RE.match(viewport.strip().lower())
    if not m:
        return width > 0 and height > 0
    vw, vh = int(m.group(1)), int(m.group(2))
    return any(width == vw * dpr and height == vh * dpr for dpr in (1, 2, 3))


_fold_dims_match_viewport = fold_dims_match_viewport


def verify_capture_artifacts_on_disk(
    captures: Sequence[Mapping[str, Any]],
) -> tuple[bool, list[str]]:
    """Verify every recorded PNG exists on disk, is decodable, matches SHA256, and matches viewport dims."""
    errors: list[str] = []
    artifact_count = 0
    for cap in captures:
        route = str(cap.get("route", ""))
        cap_vp = str(cap.get("viewport", "")).strip().lower()
        shots = cap.get("screenshots")
        if not isinstance(shots, list) or not shots:
            errors.append(f"Route {route or '?'} has no screenshot artifacts recorded.")
            continue
        for item in cast(list[Any], shots):
            if not isinstance(item, Mapping):
                errors.append(f"Malformed screenshot record for route {route or '?'}.")
                continue
            item_map = cast(Mapping[str, Any], item)
            raw_path = str(item_map.get("path", "")).strip()
            expected_sha = str(item_map.get("sha256", "")).strip().lower()
            kind = str(item_map.get("kind", "")).strip().lower()
            shot_vp = str(item_map.get("viewport", "")).strip().lower()
            if not raw_path or not expected_sha:
                errors.append(
                    f"Missing screenshot path or sha256 for route {route or '?'}."
                )
                continue
            p = Path(raw_path)
            if p.is_symlink() or not p.is_file():
                errors.append(
                    f"Screenshot artifact missing or non-regular file: {raw_path}"
                )
                continue
            try:
                data = p.read_bytes()
            except OSError:
                errors.append(f"Screenshot artifact unreadable: {raw_path}")
                continue
            valid_png, w, h = is_valid_png_bytes(data)
            if not valid_png:
                errors.append(
                    f"Artifact is not a valid decodable PNG ({w}x{h}): {raw_path}"
                )
                continue
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha != expected_sha:
                errors.append(
                    f"Screenshot artifact digest mismatch (tampered/modified): {raw_path}"
                )
                continue
            if kind in ("fold", "spec"):
                if cap_vp and shot_vp and shot_vp != cap_vp:
                    errors.append(
                        f"Conflicting viewport metadata on {kind} screenshot "
                        f"(capture={cap_vp}, artifact={shot_vp}): {raw_path}"
                    )
                    continue
                eff_vp = cap_vp or shot_vp
                if eff_vp and not _fold_dims_match_viewport(w, h, eff_vp):
                    errors.append(
                        f"Screenshot {kind} dimensions {w}x{h} do not match viewport {eff_vp}: {raw_path}"
                    )
                    continue
            artifact_count += 1
    if artifact_count == 0 and not errors:
        errors.append("Visual receipt contains zero verified screenshot artifacts.")
    return (len(errors) == 0, errors)


def _prune_visual_receipts(
    conn: sqlite3.Connection,
    config: paths.HarnessPaths,
    workspace: Path,
    now: int,
) -> None:
    cutoff = now - RETENTION_DAYS * 86400
    expired_rows = conn.execute(
        "SELECT visual_id FROM visual_receipts WHERE created_at < ?", (cutoff,)
    ).fetchall()
    conn.execute("DELETE FROM visual_receipts WHERE created_at < ?", (cutoff,))
    # Retain up to MAX_VISUAL_RECEIPTS per repository so unrelated repo activity never evicts active evidence.
    overflow_rows = conn.execute(
        """SELECT visual_id FROM (
             SELECT visual_id,
                    ROW_NUMBER() OVER (PARTITION BY repo ORDER BY created_at DESC, rowid DESC) AS rn
             FROM visual_receipts
           ) WHERE rn > ?""",
        (MAX_VISUAL_RECEIPTS,),
    ).fetchall()
    if overflow_rows:
        conn.execute(
            """DELETE FROM visual_receipts WHERE visual_id IN (
                 SELECT visual_id FROM (
                   SELECT visual_id,
                          ROW_NUMBER() OVER (PARTITION BY repo ORDER BY created_at DESC, rowid DESC) AS rn
                   FROM visual_receipts
                 ) WHERE rn > ?
               )""",
            (MAX_VISUAL_RECEIPTS,),
        )
    stale_ids = {str(r["visual_id"]) for r in expired_rows} | {
        str(r["visual_id"]) for r in overflow_rows
    }
    if stale_ids:
        root = visual_proof_dir(config, workspace).resolve()
        for vid in stale_ids:
            if not vid.startswith("vis-") or "/" in vid or "\\" in vid or ".." in vid:
                continue
            raw_cand = root / vid
            # Reject symlinks BEFORE resolving so an expired symlink can never delete an active sibling dir!
            if raw_cand.is_symlink() or not raw_cand.is_dir():
                continue
            cand = raw_cand.resolve()
            if cand != root and cand.parent == root and cand.is_dir():
                shutil.rmtree(raw_cand, ignore_errors=True)


def save_visual_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    fingerprint: TreeFingerprint,
    base_url: str,
    routes: Sequence[str],
    captures: Sequence[Mapping[str, Any]],
    spec_refs: Sequence[Mapping[str, Any]] = (),
    ok: bool,
    author_provider: str = "",
    visual_id: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Persist a deterministic Tree-SHA visual proof receipt."""
    ts = int(time.time()) if now is None else now
    norm_routes = sorted({_normalize_visual_route(r) for r in routes if r.strip()})
    vid = visual_id.strip()
    if not vid:
        seed = (
            f"vis:{fingerprint.repo}:{fingerprint.tree_sha}:"
            f"{','.join(norm_routes)}:{ts}:{secrets.token_hex(4)}"
        )
        vid = "vis-" + _sha256_bytes(seed.encode("utf-8"))[:16]
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        # Strict INSERT for new attempts: preserves immutable original `rowid` & `created_at`
        # ordering; finalization must call `finalize_visual_receipt` (UPDATE-only) so an evicted
        # older attempt can NEVER insert a fresh row ahead of a newer failure!
        conn.execute(
            """INSERT INTO visual_receipts(
                 visual_id, repo, tree_sha, targets_hash, policy_hash,
                 base_url, routes_json, captures_json, spec_refs_json,
                 ok, review_verdict, author_provider, reviewer_provider,
                 reviewer_model, cross_provider, review_summary,
                 thread_id, created_at, updated_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, '', '', 0, '', ?, ?, ?)""",
            (
                vid,
                fingerprint.repo,
                fingerprint.tree_sha,
                fingerprint.targets_hash,
                fingerprint.policy_hash,
                base_url.strip(),
                json.dumps(norm_routes, separators=(",", ":")),
                json.dumps(list(captures), separators=(",", ":")),
                json.dumps(list(spec_refs), separators=(",", ":")),
                1 if ok else 0,
                author_provider.strip() or actor.provider or "unknown",
                actor.thread_id,
                ts,
                ts,
            ),
        )
        max_row = conn.execute("SELECT MAX(rowid) FROM visual_receipts").fetchone()
        if max_row is not None and max_row[0] is not None:
            if int(max_row[0]) % _PRUNE_STRIDE == 0:
                _prune_visual_receipts(conn, config, workspace, ts)
        row = conn.execute(
            "SELECT * FROM visual_receipts WHERE visual_id = ?", (vid,)
        ).fetchone()
        assert row is not None
        return _row_to_visual_receipt(row)


def finalize_visual_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    visual_id: str,
    captures: Sequence[Mapping[str, Any]],
    ok: bool,
    spec_refs: Sequence[Mapping[str, Any]] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Finalize an existing visual receipt attempt in-place without altering its `rowid` or `created_at`.

    Raises `visual_receipt_not_found` if the initial attempt row was evicted or does not exist,
    preventing a stale attempt from inserting a newer row ahead of a concurrent failure.
    """
    ts = int(time.time()) if now is None else now
    vid = visual_id.strip()
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        if spec_refs is not None:
            cur = conn.execute(
                """UPDATE visual_receipts
                   SET captures_json = ?, spec_refs_json = ?, ok = ?,
                       review_verdict = 'pending', reviewer_provider = '',
                       reviewer_model = '', cross_provider = 0,
                       review_summary = '', updated_at = ?
                   WHERE visual_id = ?""",
                (
                    json.dumps(list(captures), separators=(",", ":")),
                    json.dumps(list(spec_refs), separators=(",", ":")),
                    1 if ok else 0,
                    ts,
                    vid,
                ),
            )
        else:
            cur = conn.execute(
                """UPDATE visual_receipts
                   SET captures_json = ?, ok = ?,
                       review_verdict = 'pending', reviewer_provider = '',
                       reviewer_model = '', cross_provider = 0,
                       review_summary = '', updated_at = ?
                   WHERE visual_id = ?""",
                (
                    json.dumps(list(captures), separators=(",", ":")),
                    1 if ok else 0,
                    ts,
                    vid,
                ),
            )
        if cur.rowcount == 0:
            raise HarnessError("visual_receipt_not_found", detail={"visual_id": vid})
        row = conn.execute(
            "SELECT * FROM visual_receipts WHERE visual_id = ?", (vid,)
        ).fetchone()
        assert row is not None
        return _row_to_visual_receipt(row)


def record_visual_review(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    visual_id: str,
    verdict: str,
    reviewer_provider: str,
    reviewer_model: str = "",
    author_provider: str = "",
    summary: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Record a multimodal visual review outcome (`pass` | `fail`) on an existing visual receipt."""
    clean_verdict = verdict.strip().lower()
    if clean_verdict not in ("pass", "fail"):
        raise HarnessError(
            "invalid_visual_verdict",
            detail={"verdict": verdict, "expected": ["pass", "fail"]},
        )
    ts = int(time.time()) if now is None else now
    clean_reviewer = reviewer_provider.strip() or "unknown"
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        row = conn.execute(
            "SELECT * FROM visual_receipts WHERE visual_id = ?",
            (visual_id.strip(),),
        ).fetchone()
        if row is None:
            raise HarnessError(
                "visual_receipt_not_found", detail={"visual_id": visual_id}
            )
        if clean_verdict == "pass":
            row_caps = cast(list[dict[str, Any]], json.loads(str(row["captures_json"])))
            if not bool(row["ok"]) or not row_caps:
                raise HarnessError(
                    "visual_receipt_incomplete",
                    detail={
                        "visual_id": visual_id,
                        "hint": "Cannot record a passing review on an incomplete or failed capture.",
                    },
                )
            arts_ok, art_errs = verify_capture_artifacts_on_disk(row_caps)
            if not arts_ok:
                raise HarnessError(
                    "visual_receipt_incomplete",
                    detail={"visual_id": visual_id, "errors": art_errs[:3]},
                )
        eff_author = (
            author_provider.strip() or str(row["author_provider"]).strip() or "unknown"
        )
        cross = (
            eff_author != "unknown"
            and clean_reviewer != "unknown"
            and eff_author.lower() != clean_reviewer.lower()
        )
        conn.execute(
            """UPDATE visual_receipts
               SET review_verdict = ?,
                   author_provider = ?,
                   reviewer_provider = ?,
                   reviewer_model = ?,
                   cross_provider = ?,
                   review_summary = ?,
                   updated_at = ?
               WHERE visual_id = ?""",
            (
                clean_verdict,
                eff_author,
                clean_reviewer,
                reviewer_model.strip(),
                1 if cross else 0,
                " ".join(summary.split())[:400],
                ts,
                visual_id.strip(),
            ),
        )
        updated = conn.execute(
            "SELECT * FROM visual_receipts WHERE visual_id = ?",
            (visual_id.strip(),),
        ).fetchone()
        assert updated is not None
        return _row_to_visual_receipt(updated)


def latest_visual_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str = "",
    tree_sha: str = "",
    visual_id: str = "",
) -> dict[str, Any] | None:
    """Return the most recent visual receipt matching `visual_id`, `(repo, tree_sha)`, or workspace."""
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        try:
            if visual_id.strip():
                row = conn.execute(
                    "SELECT * FROM visual_receipts WHERE visual_id = ?",
                    (visual_id.strip(),),
                ).fetchone()
            elif repo and tree_sha:
                row = conn.execute(
                    """SELECT * FROM visual_receipts
                       WHERE repo = ? AND tree_sha = ?
                       ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                    (repo, tree_sha),
                ).fetchone()
            elif tree_sha:
                row = conn.execute(
                    """SELECT * FROM visual_receipts
                       WHERE tree_sha = ?
                       ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                    (tree_sha,),
                ).fetchone()
            elif repo:
                row = conn.execute(
                    """SELECT * FROM visual_receipts
                       WHERE repo = ?
                       ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                    (repo,),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT * FROM visual_receipts
                       ORDER BY created_at DESC, rowid DESC LIMIT 1"""
                ).fetchone()
        except sqlite3.Error:
            return None
        return None if row is None else _row_to_visual_receipt(row)


def lookup_fresh_visual_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    tree_sha: str,
    required_routes: Sequence[str] = (),
    required_viewports: Sequence[str] = (),
    required_spec_routes: Sequence[str] = (),
    require_review: bool = False,
    require_cross_provider: bool = False,
    max_age_s: int = DEFAULT_RECEIPT_MAX_AGE_S,
    now: int | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate whether the latest visual receipt for `(repo, tree_sha)` satisfies all proof invariants.

    Returns `(receipt_if_valid, reasons)`. A newer failed capture or a `fail` visual review
    verdict always invalidates earlier passing visual proof.
    """
    ts = int(time.time()) if now is None else now
    rec = latest_visual_receipt(config, workspace, repo=repo, tree_sha=tree_sha)
    if rec is None:
        return None, [
            f"No visual proof receipt found for {repo} @ tree {tree_sha[:12]}."
        ]

    reasons: list[str] = []
    if ts - int(rec["created_at"]) > max_age_s:
        reasons.append(
            f"Visual receipt {rec['visual_id']} is stale (older than {max_age_s}s)."
        )
    if not rec["ok"]:
        reasons.append(
            f"Latest visual receipt {rec['visual_id']} failed capture checks (HTTP/console/page/auth/redirect/spec error)."
        )
    if rec["review_verdict"] == "fail":
        reasons.append(
            f"Visual receipt {rec['visual_id']} was rejected by reviewer "
            f"({rec['reviewer_provider'] or 'unknown'}): {rec['review_summary'] or 'VISUAL_CHANGES_REQUESTED'}."
        )
    if require_review and rec["review_verdict"] != "pass":
        reasons.append(
            f"Visual receipt {rec['visual_id']} has review_verdict={rec['review_verdict']!r} "
            "(expected 'pass' from multimodal visual review)."
        )
    if (
        require_cross_provider
        and rec["review_verdict"] == "pass"
        and not rec["cross_provider"]
    ):
        reasons.append(
            f"Visual review on {rec['visual_id']} came from the same provider "
            f"({rec['reviewer_provider']}) as author ({rec['author_provider']})."
        )

    captures = cast(list[dict[str, Any]], rec.get("captures", []))
    artifacts_ok, art_errors = verify_capture_artifacts_on_disk(captures)
    if not artifacts_ok:
        reasons.extend(art_errors)

    # Check every required bare default route (and required viewport / per-viewport configured spec matrix).
    def _capture_url_destination_valid(cap: Mapping[str, Any]) -> bool:
        if (
            not cap.get("ok")
            or cap.get("auth_redirected")
            or cap.get("query_bypass")
            or cap.get("unexpected_redirect")
            or cap.get("redirected")
            or cap.get("navigated_during_capture")
        ):
            return False
        req_u = str(cap.get("requested_url", "")).strip()
        fin_u = str(cap.get("final_url", "")).strip()
        c_route = _normalize_visual_route(str(cap.get("route", "")))
        source = str(cap.get("source", "")).strip().lower()
        if source == "attached":
            if not req_u and not fin_u:
                return True
            if not req_u.startswith(("http://", "https://")) and not fin_u.startswith(
                ("http://", "https://")
            ):
                return (
                    req_u == fin_u
                    and _normalize_visual_route(req_u) == c_route
                    and "?" not in req_u
                    and "#" not in req_u
                    and ";" not in req_u
                )
        # For browser captures and legacy/untyped receipts, BOTH requested_url and final_url
        # MUST be valid HTTP(S) URLs with symmetric origin/default-port/path validation and zero ?, #, ; delimiters!
        if not req_u.startswith(("http://", "https://")) or not fin_u.startswith(
            ("http://", "https://")
        ):
            return False
        if any(ch in req_u or ch in fin_u for ch in ("?", "#", ";")):
            return False
        try:
            pr = urlparse(req_u)
            pf = urlparse(fin_u)
            pr_scheme = pr.scheme.lower()
            pf_scheme = pf.scheme.lower()
            pr_host = (pr.hostname or "").lower()
            pf_host = (pf.hostname or "").lower()
            pr_port = (
                pr.port
                if pr.port is not None
                else (443 if pr_scheme == "https" else 80)
            )
            pf_port = (
                pf.port
                if pf.port is not None
                else (443 if pf_scheme == "https" else 80)
            )
        except ValueError:
            return False
        if not pr_host or not pf_host or not pr.netloc or not pf.netloc:
            return False
        if (pr_scheme, pr_host, pr_port) != (pf_scheme, pf_host, pf_port):
            return False
        if (
            _normalize_visual_route(pr.path) != _normalize_visual_route(pf.path)
            or _normalize_visual_route(pf.path) != c_route
        ):
            return False
        return True

    req_norm = sorted(
        {_normalize_visual_route(r) for r in required_routes if r.strip()}
    )
    req_vps = sorted({v.strip().lower() for v in required_viewports if v.strip()})
    req_specs = {_normalize_visual_route(r) for r in required_spec_routes if r.strip()}
    if req_norm:
        valid_caps_by_route: dict[str, list[dict[str, Any]]] = {}
        for cap in captures:
            c_route = _normalize_visual_route(str(cap.get("route", "")))
            if _capture_url_destination_valid(cap):
                shots = cast(list[dict[str, Any]], cap.get("screenshots", []))
                kinds = {str(s.get("kind", "")) for s in shots}
                if "fold" in kinds:
                    valid_caps_by_route.setdefault(c_route, []).append(cap)

        missing_routes: list[str] = []
        missing_vps: list[str] = []
        missing_specs: list[str] = []
        for r in req_norm:
            caps_for_r = valid_caps_by_route.get(r, [])
            if not caps_for_r:
                missing_routes.append(r)
                continue
            caps_by_vp = {
                str(c.get("viewport", "")).strip().lower(): c for c in caps_for_r
            }
            if req_vps:
                for vp in req_vps:
                    if vp not in caps_by_vp:
                        missing_vps.append(f"{r}@{vp}")
            if r in req_specs:
                vps_to_check = req_vps if req_vps else sorted(caps_by_vp)
                for vp in vps_to_check:
                    c = caps_by_vp.get(vp)
                    if c is None:
                        continue
                    c_kinds = {
                        str(s.get("kind", ""))
                        for s in cast(list[dict[str, Any]], c.get("screenshots", []))
                    }
                    if not (
                        "spec" in c_kinds
                        and c.get("spec_status") in ("captured", "attached")
                    ):
                        missing_specs.append(f"{r}@{vp}" if vp else r)
        if missing_routes:
            reasons.append(
                f"Visual receipt {rec['visual_id']} does not cover bare default route(s): "
                + ", ".join(missing_routes)
            )
        if missing_vps:
            reasons.append(
                f"Visual receipt {rec['visual_id']} is missing required viewport capture(s): "
                + ", ".join(missing_vps)
            )
        if missing_specs:
            reasons.append(
                f"Visual receipt {rec['visual_id']} is missing configured Colophon design-spec comparison for route(s): "
                + ", ".join(missing_specs)
            )

    if reasons:
        return None, reasons
    return rec, []
