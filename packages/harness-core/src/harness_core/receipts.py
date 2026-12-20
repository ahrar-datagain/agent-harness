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
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths, radar, sensors

DEFAULT_RECEIPT_MAX_AGE_S: Final = 3600
RETENTION_DAYS: Final = 30
MAX_RECEIPTS: Final = 2_000
MAX_STEP_HISTORY: Final = 10_000
_PRUNE_STRIDE: Final = 100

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
        label = repo.name if repo == ws else repo.relative_to(ws).as_posix()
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
        repo_key = ws.name
        tree_sha = _sha256_bytes(f"empty:{ws.name}".encode())[:40]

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
    return items
