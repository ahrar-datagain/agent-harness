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

import functools
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import struct
import subprocess
import time
import warnings
import zlib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, NoReturn, cast
from urllib.parse import unquote, urlparse

from harness_core import (
    files,
    fs,
    paths,
    radar,
    sensors,
    t3_runs,
    workspace_policy,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import offline

if TYPE_CHECKING:
    from harness_core.verify_plan import Plan

DEFAULT_RECEIPT_MAX_AGE_S: Final = 3600
RETENTION_DAYS: Final = 30
MAX_RECEIPTS: Final = 2_000
MAX_STEP_HISTORY: Final = 10_000
MAX_VISUAL_RECEIPTS: Final = 500
MAX_WALKTHROUGH_RECEIPTS: Final = 200
MAX_WALKTHROUGH_STORE_BYTES: Final = 128 * 1024 * 1024  # 128 MiB per workspace
_PRUNE_STRIDE: Final = 100
_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
_UNKNOWN_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"", "unknown", "none", "null", "local", "default"}
)

HIGH_CONFIDENCE_SENSOR_RULES: Final[frozenset[str]] = frozenset(
    {
        "arch.alembic_multi_head",
        "arch.alembic_untracked_parent",
        "arch.silent_except",
        "arch.n_plus_one_loop",
        "arch.hardcoded_customer_branch",
        "arch.broad_git_stage",
        "arch.conflict_marks",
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
  unselected_importers INTEGER,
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
CREATE INDEX IF NOT EXISTS receipts_latest_attempt
  ON receipts(repo, tree_sha, targets_hash, files_digest, policy_hash, created_at DESC);
CREATE INDEX IF NOT EXISTS receipts_source_attempt
  ON receipts(repo, tree_sha, targets_hash) WHERE ok=0 OR run_tests=1;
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
CREATE INDEX IF NOT EXISTS review_verdicts
  ON review_receipts(repo, tree_sha, verdict, cross_provider);
CREATE INDEX IF NOT EXISTS review_receipts_time
  ON review_receipts(created_at);

-- A review is a verdict on each repository it was given, at that repository's tree. Its
-- row in `review_receipts` names them together, which is all an older build writes and reads.
CREATE TABLE IF NOT EXISTS review_trees(
  seq INTEGER PRIMARY KEY,
  review_id TEXT NOT NULL,
  repo TEXT NOT NULL,
  tree_sha TEXT NOT NULL,
  verdict TEXT NOT NULL,
  cross_provider INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  UNIQUE(review_id, repo)
) STRICT;
CREATE INDEX IF NOT EXISTS review_trees_verdicts
  ON review_trees(repo, tree_sha, verdict, cross_provider, seq);
CREATE INDEX IF NOT EXISTS review_trees_newest
  ON review_trees(repo, tree_sha, seq);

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
  state TEXT NOT NULL DEFAULT 'captured',
  manifest_sha TEXT NOT NULL DEFAULT '',
  review_verdict TEXT NOT NULL DEFAULT 'pending',
  author_provider TEXT NOT NULL DEFAULT '',
  author_thread TEXT NOT NULL DEFAULT '',
  reviewer_provider TEXT NOT NULL DEFAULT '',
  reviewer_model TEXT NOT NULL DEFAULT '',
  reviewer_thread TEXT NOT NULL DEFAULT '',
  reviewer_run_id TEXT NOT NULL DEFAULT '',
  dispatch_id TEXT NOT NULL DEFAULT '',
  cross_provider INTEGER NOT NULL DEFAULT 0,
  review_summary TEXT NOT NULL DEFAULT '',
  thread_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS visual_receipts_lookup
  ON visual_receipts(repo, tree_sha, created_at DESC);
CREATE INDEX IF NOT EXISTS visual_verdicts
  ON visual_receipts(repo, tree_sha, review_verdict, cross_provider, updated_at, created_at);
CREATE INDEX IF NOT EXISTS visual_receipts_tree
  ON visual_receipts(tree_sha, created_at DESC);
CREATE INDEX IF NOT EXISTS visual_receipts_time
  ON visual_receipts(created_at);

CREATE TABLE IF NOT EXISTS review_dispatches(
  dispatch_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'review',
  receipt_id TEXT NOT NULL DEFAULT '',
  work_id TEXT NOT NULL DEFAULT '',
  contract_gen INTEGER NOT NULL DEFAULT 0,
  repo TEXT NOT NULL,
  tree_sha TEXT NOT NULL,
  manifest_sha TEXT NOT NULL DEFAULT '',
  author_provider TEXT NOT NULL,
  author_model TEXT NOT NULL DEFAULT '',
  author_thread TEXT NOT NULL DEFAULT '',
  target_provider TEXT NOT NULL,
  target_model TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'dispatched',
  reviewer_provider TEXT NOT NULL DEFAULT '',
  reviewer_model TEXT NOT NULL DEFAULT '',
  reviewer_thread TEXT NOT NULL DEFAULT '',
  reviewer_run_id TEXT NOT NULL DEFAULT '',
  verdict TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  completed_at INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS review_dispatches_lookup
  ON review_dispatches(repo, tree_sha, created_at DESC);
CREATE INDEX IF NOT EXISTS review_dispatches_work
  ON review_dispatches(work_id, contract_gen, created_at DESC);
CREATE INDEX IF NOT EXISTS review_dispatches_created ON review_dispatches(created_at);

CREATE TABLE IF NOT EXISTS walkthrough_receipts(
  walkthrough_id TEXT PRIMARY KEY,
  attempt_seq INTEGER NOT NULL DEFAULT 0,
  work_id TEXT NOT NULL DEFAULT '',
  contract_gen INTEGER NOT NULL DEFAULT 0,
  repo TEXT NOT NULL,
  tree_sha TEXT NOT NULL,
  targets_hash TEXT NOT NULL,
  policy_hash TEXT NOT NULL,
  environment TEXT NOT NULL DEFAULT 'local',
  base_url TEXT NOT NULL DEFAULT '',
  deployed_frontend_sha TEXT NOT NULL DEFAULT '',
  deployed_backend_sha TEXT NOT NULL DEFAULT '',
  deployment_id TEXT NOT NULL DEFAULT '',
  effective_role TEXT NOT NULL DEFAULT '',
  certified_eligible INTEGER NOT NULL DEFAULT 1,
  routes_json TEXT NOT NULL DEFAULT '[]',
  steps_json TEXT NOT NULL DEFAULT '[]',
  observations_json TEXT NOT NULL DEFAULT '[]',
  assertions_json TEXT NOT NULL DEFAULT '[]',
  manifest_sha TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'started',
  ok INTEGER NOT NULL DEFAULT 0,
  review_verdict TEXT NOT NULL DEFAULT 'pending',
  author_provider TEXT NOT NULL DEFAULT '',
  author_thread TEXT NOT NULL DEFAULT '',
  reviewer_provider TEXT NOT NULL DEFAULT '',
  reviewer_model TEXT NOT NULL DEFAULT '',
  reviewer_thread TEXT NOT NULL DEFAULT '',
  reviewer_run_id TEXT NOT NULL DEFAULT '',
  dispatch_id TEXT NOT NULL DEFAULT '',
  cross_provider INTEGER NOT NULL DEFAULT 0,
  review_summary TEXT NOT NULL DEFAULT '',
  thread_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS walkthrough_receipts_lookup
  ON walkthrough_receipts(repo, tree_sha, created_at DESC, attempt_seq DESC);
CREATE INDEX IF NOT EXISTS walkthrough_receipts_work
  ON walkthrough_receipts(work_id, contract_gen, created_at DESC, attempt_seq DESC);
CREATE INDEX IF NOT EXISTS walkthrough_scope
  ON walkthrough_receipts(repo, tree_sha, work_id, contract_gen, created_at, attempt_seq);
CREATE INDEX IF NOT EXISTS walkthrough_rejected
  ON walkthrough_receipts(repo, tree_sha, created_at, attempt_seq) WHERE review_verdict='fail';
CREATE INDEX IF NOT EXISTS walkthrough_verdicts
  ON walkthrough_receipts(repo, tree_sha, review_verdict, cross_provider, updated_at, created_at, attempt_seq);
CREATE INDEX IF NOT EXISTS visual_rejected
  ON visual_receipts(repo, tree_sha, created_at) WHERE review_verdict='fail';
CREATE INDEX IF NOT EXISTS walkthrough_receipts_time
  ON walkthrough_receipts(created_at);

CREATE TABLE IF NOT EXISTS walks(
  id INTEGER PRIMARY KEY,
  subject TEXT NOT NULL,
  walk_json TEXT NOT NULL,
  updated_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS walks_subject ON walks(subject, id DESC);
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


# What every program that writes to this store keeps to, whatever version it is: SQLite
# runs these for each of them. A run and a review go only when nothing recorded before
# them is left. An older build removes by the clock, and after that has stepped back it
# would take a rejection and leave the pass before it, which would then count again. Its
# statement passes over such a row, and ends as before.
RULES: Final = {
    f"{table}_go_in_order": f"""BEFORE DELETE ON {table}
      WHEN EXISTS (SELECT 1 FROM {table} WHERE rowid < OLD.rowid)
      BEGIN SELECT RAISE(IGNORE); END"""
    for table in ("receipts", "review_receipts")
}


def put_rules_in(conn: sqlite3.Connection, rules: Mapping[str, str]) -> None:
    """Give a store its rules, in the caller's transaction."""
    for name, rule in rules.items():
        # harness: allow-loop-io a fixed, short list of schema statements
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {rule}")


def take_rules_out(conn: sqlite3.Connection, rules: Collection[str]) -> list[str]:
    """Remove a store's rules, in the caller's transaction. The next write puts them in again."""
    for name in rules:
        # harness: allow-loop-io a fixed, short list of schema statements
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    return sorted(rules)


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
            files.share_sqlite(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_DDL)
            # Serialize column checks with the ALTERs on concurrent first use.
            conn.execute("BEGIN IMMEDIATE")
            disp_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(review_dispatches)").fetchall()
            }
            if "receipt_id" not in disp_cols:
                conn.execute(
                    "ALTER TABLE review_dispatches ADD COLUMN receipt_id TEXT NOT NULL DEFAULT ''"
                )
            if "author_model" not in disp_cols:
                conn.execute(
                    "ALTER TABLE review_dispatches ADD COLUMN author_model TEXT NOT NULL DEFAULT ''"
                )
            for name in (
                "issuer_thread",
                "issuer_provider",
                "issuer_model",
                "evaluator_identity_source",
            ):
                if name not in disp_cols:
                    # harness: allow-loop-io bounded one-time DDL migration
                    conn.execute(
                        f"ALTER TABLE review_dispatches ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
                    )
            wt_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(walkthrough_receipts)")
            }
            if "evaluator_identity_source" not in wt_cols:
                conn.execute(
                    "ALTER TABLE walkthrough_receipts ADD COLUMN evaluator_identity_source TEXT NOT NULL DEFAULT ''"
                )
            if "version_url" not in wt_cols:
                # Empty in a row that an older build made: it did not say where it read.
                conn.execute(
                    "ALTER TABLE walkthrough_receipts ADD COLUMN version_url TEXT"
                )
            vis_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(visual_receipts)").fetchall()
            }
            verification_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(receipts)")
            }
            if "unselected_importers" not in verification_cols:
                conn.execute(
                    "ALTER TABLE receipts ADD COLUMN unselected_importers INTEGER"
                )
            if "proof_plan_json" not in verification_cols:
                conn.execute("ALTER TABLE receipts ADD COLUMN proof_plan_json TEXT")
            if "trees_json" not in verification_cols:
                # The tree of each repository, for a run of several. `tree_sha` is then
                # one name for all of them, which is all an older build writes.
                conn.execute("ALTER TABLE receipts ADD COLUMN trees_json TEXT")
            for table, columns in (
                ("receipts", verification_cols),
                ("visual_receipts", vis_cols),
                ("walkthrough_receipts", wt_cols),
            ):
                if "author_model" not in columns:
                    # harness: allow-loop-io bounded one-time DDL migration
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN author_model TEXT")
                if "author_ids_json" not in columns:
                    # harness: allow-loop-io bounded one-time DDL migration
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN author_ids_json TEXT NOT NULL DEFAULT '[]'"
                    )
            # What the host's own record showed of a capture's model when its verdict was
            # given, and when that was. An older build leaves both empty.
            for table, columns in (
                ("visual_receipts", vis_cols),
                ("walkthrough_receipts", wt_cols),
            ):
                for column, kind in (
                    ("host_model", "TEXT"),
                    ("host_model_at", "INTEGER"),
                ):
                    if column not in columns:
                        # harness: allow-loop-io bounded one-time DDL migration
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            for column in ("issuer_ids_json", "reviewer_ids_json"):
                if column not in disp_cols:
                    # harness: allow-loop-io bounded one-time DDL migration
                    conn.execute(
                        f"ALTER TABLE review_dispatches ADD COLUMN {column} TEXT NOT NULL DEFAULT '[]'"
                    )
            # Additive migrations for pre-V3.3 visual_receipts / review_receipts schemas.
            for col_name, col_ddl in (
                ("state", "TEXT NOT NULL DEFAULT 'captured'"),
                ("manifest_sha", "TEXT NOT NULL DEFAULT ''"),
                ("author_thread", "TEXT NOT NULL DEFAULT ''"),
                ("reviewer_thread", "TEXT NOT NULL DEFAULT ''"),
                ("reviewer_run_id", "TEXT NOT NULL DEFAULT ''"),
                ("dispatch_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in vis_cols:
                    # harness: allow-loop-io bounded one-time DDL schema migration
                    conn.execute(
                        f"ALTER TABLE visual_receipts ADD COLUMN {col_name} {col_ddl}"
                    )
            rev_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(review_receipts)").fetchall()
            }
            for col_name, col_ddl in (
                ("author_thread", "TEXT NOT NULL DEFAULT ''"),
                ("reviewer_thread", "TEXT NOT NULL DEFAULT ''"),
                ("reviewer_run_id", "TEXT NOT NULL DEFAULT ''"),
                ("dispatch_id", "TEXT NOT NULL DEFAULT ''"),
                ("authenticated", "INTEGER NOT NULL DEFAULT 0"),
                # The paths a review was given. Empty for a row that does not say.
                ("targets_json", "TEXT"),
                # 1 where `review_trees` has the row's repositories one by one.
                ("by_repository", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in rev_cols:
                    # harness: allow-loop-io bounded one-time DDL schema migration
                    conn.execute(
                        f"ALTER TABLE review_receipts ADD COLUMN {col_name} {col_ddl}"
                    )
            # The rows that are read by their joined name, without a step over the others.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS review_verdicts_joined ON review_receipts("
                "repo, tree_sha, verdict, cross_provider) WHERE by_repository=0"
            )
            _number_capture_verdicts(conn)
            put_rules_in(conn, RULES)
            _listen(conn)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        yield conn
        if write:
            _commit(config, workspace, conn)
    except BaseException:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def drop_store_rules(config: paths.HarnessPaths, workspace: Path) -> list[str]:
    """Take the rules out of this workspace's runs and reviews. Returns their names, none without a store."""
    if not db_path(config, workspace).is_file():
        return []
    with open_db(config, workspace, write=True) as conn:
        return take_rules_out(conn, RULES)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _policy_hash(workspace: Path) -> str:
    ws = workspace.resolve()
    h = hashlib.sha256()
    # Older readers predate plan signatures. Separate their lookup keys too.
    h.update(b"mapped-inputs-v2\n")
    h.update(("rules:" + ",".join(sensors.ALL_RULES) + "\n").encode("utf-8"))
    for root in (ws, radar.canonical_workspace(ws)):
        if os.path.lexists(root / sensors.CONFIG):
            # One that is refused is another state than none, so what was proven with either is not taken for the other.
            said = workspace_policy.beside(root, sensors.CONFIG)
            h.update(b"refused\n" if said is None else b"sensors:" + said + b"\n")
            break
    return h.hexdigest()[:32]


def _files_digest(workspace: Path, sorted_targets: Sequence[str]) -> str:
    ws = workspace.resolve()
    h = hashlib.sha256()
    for rel in sorted_targets:
        full = ws / rel
        h.update(os.fsencode(rel))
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
    with fs.temporary_area("harness-idx-", recursive=True) as scratch:
        return _tree_with_index(repo, repo_paths, scratch.path / "index")


def _tree_with_index(repo: Path, repo_paths: Sequence[str], index: Path) -> str | None:
    env = offline()
    env["GIT_INDEX_FILE"] = str(index)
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
            # Apply removals BEFORE additions with `--replace` so replacing a tracked directory
            # with a regular file OR a symlink (including a symlink to a directory!) succeeds cleanly
            # without D/F index collisions or "beyond a symbolic link" errors.
            def _has_symlink_parent(rel_p: str) -> bool:
                cur = repo
                for part in Path(rel_p).parts[:-1]:
                    cur = cur / part
                    if cur.is_symlink():
                        return True
                return False

            removals: list[str] = []
            additions: list[str] = []
            for p in repo_paths:
                if _has_symlink_parent(p):
                    removals.append(p)
                    continue
                fp_abs = repo / p
                if fp_abs.is_symlink() or fp_abs.is_file():
                    additions.append(p)
                else:
                    removals.append(p)
            if removals:
                rem_payload = (
                    b"\0".join(
                        p.encode("utf-8", errors="surrogateescape") for p in removals
                    )
                    + b"\0"
                )
                upd_rem = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "update-index",
                        "--force-remove",
                        "-z",
                        "--stdin",
                    ],
                    input=rem_payload,
                    capture_output=True,
                    timeout=30,
                    env=env,
                    check=False,
                )
                if upd_rem.returncode != 0:
                    return None
            if additions:
                add_payload = (
                    b"\0".join(
                        p.encode("utf-8", errors="surrogateescape") for p in additions
                    )
                    + b"\0"
                )
                upd_add = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "update-index",
                        "--add",
                        "--replace",
                        "-z",
                        "--stdin",
                    ],
                    input=add_payload,
                    capture_output=True,
                    timeout=30,
                    env=env,
                    check=False,
                )
                if upd_add.returncode != 0:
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


def _git_object_id(
    repo: Path, ref: str, kind: str, *, must_answer: bool = False
) -> str | None:
    """The ID of the commit or tree a ref names here. A ref is never read as an option.

    None is Git's answer that the ref names no such object. Where Git gives no answer,
    because it ran out of time or could not be started, that is not the same thing:
    with `must_answer` it is `live_tree_resolution_failed`, so nothing is decided on a
    guess. Without it the caller reads None, as it did.
    """
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{ref}^{{{kind}}}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            env=offline(),
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        if must_answer:
            raise HarnessError(
                "live_tree_resolution_failed",
                detail={"repo": repo.name, "reason": "git_did_not_answer"},
            ) from None
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def git_tree_sha_for_commit(
    repo: Path, ref: str = "HEAD", *, must_answer: bool = False
) -> str | None:
    """Read the exact git tree SHA of a committed ref (e.g. a branch or worktree HEAD)."""
    return _git_object_id(repo, ref, "tree", must_answer=must_answer)


def git_commit_id(repo: Path, ref: str = "HEAD") -> str | None:
    """The full ID of the commit that a ref or a shortened ID names in this repository.

    None means the repository has no such commit. A Git that does not answer is never
    read as that: it raises `live_tree_resolution_failed`.
    """
    return _git_object_id(repo, ref, "commit", must_answer=True)


def git_commit_by_id(repo: Path, typed: str) -> str | None:
    """The one commit here whose ID is this or begins with this. No ref is looked at.

    Git reads fewer than four characters as a name only, although it lists the objects
    that begin with them. None means no such commit, or more than one. A Git that does
    not answer raises, as for `git_commit_id`.
    """
    if not re.fullmatch(r"[0-9A-Fa-f]{4,64}", typed):
        return None
    out = ""
    for args in (
        ["rev-parse", f"--disambiguate={typed}"],
        ["cat-file", "--batch-check=%(objecttype) %(objectname)"],
    ):
        try:
            out = subprocess.run(
                ["git", "-C", str(repo), *args],
                input=out,
                capture_output=True,
                text=True,
                timeout=5,
                env=offline(),
                check=True,
            ).stdout
        except OSError, subprocess.SubprocessError:
            raise HarnessError(
                "live_tree_resolution_failed",
                detail={"repo": repo.name, "reason": "git_did_not_answer"},
            ) from None
    commits = [
        line.removeprefix("commit ")
        for line in out.splitlines()
        if line.startswith("commit ")
    ]
    return commits[0] if len(commits) == 1 else None


def targets_hash_for(targets: Sequence[str]) -> str:
    """Deterministic target-selection digest shared by verification receipts and landing checks."""
    sorted_targets = sorted(set(targets))
    return _sha256_bytes(
        json.dumps(sorted_targets, separators=(",", ":")).encode("utf-8")
    )[:32]


def canonical_repo_key(repo: Path, workspace: Path) -> str:
    """Return a stable repository identifier shared across root checkouts and linked worktrees."""
    return radar.repo_key(repo, workspace)


def _git_all_dirty_paths(repo: Path) -> tuple[bool, list[str]]:
    """Return `(ok, dirty_paths)` for every modified, staged, deleted, renamed, or untracked file (`-z -uall`).

    Returns `(False, [])` on git errors or timeouts so callers fail closed instead of silently
    falling back to `HEAD`. Preserves exact filenames including leading/trailing spaces.
    """
    if not (repo / ".git").exists():
        return (True, [])
    try:
        proc = subprocess.run(
            [
                *("git", "-C", str(repo), "status", "--porcelain=v1", "-z", "-uall"),
                "--ignore-submodules=none",
            ],
            capture_output=True,
            timeout=30,
            env=offline(),
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return (False, [])
    if proc.returncode != 0:
        return (False, [])
    if not proc.stdout:
        return (True, [])
    entries = proc.stdout.split(b"\0")
    out: list[str] = []
    i = 0
    while i < len(entries):
        rec = entries[i]
        i += 1
        if len(rec) < 4:
            continue
        status = rec[:2]
        path = rec[3:].decode("utf-8", errors="surrogateescape")
        if path:
            out.append(path)
        if b"R" in status or b"C" in status:
            if i < len(entries):
                old_p = entries[i].decode("utf-8", errors="surrogateescape")
                if old_p:
                    out.append(old_p)
                i += 1
    return (True, sorted(set(out)))


def uncommitted_paths(repo: Path) -> list[str] | None:
    """Every path of a repository that is modified, staged, deleted or untracked. None when Git cannot say."""
    known, names = _git_all_dirty_paths(repo)
    return names if known else None


# How much of a command line the folders asked about may take. Beyond it Git lists the
# whole repository, and the folders are looked for in that.
_FOLDERS_ON_A_LINE: Final = 100_000


def _tracked_under(repo: Path, folders: Collection[str]) -> list[str]:
    """The tracked files in these folders of a repository, by one command. None where Git does not say."""
    if not (repo / ".git").exists():
        return []
    fits = sum(len(os.fsencode(name)) + 1 for name in folders) <= _FOLDERS_ON_A_LINE
    asked = sorted(folders) if fits else ["."]
    try:
        # A folder's name is a name: `[id]` is no pattern.
        listed = subprocess.run(
            ["git", "-C", str(repo), "--literal-pathspecs", "ls-files", "-z", "--"]
            + asked,
            capture_output=True,
            timeout=10,
            env=offline(),
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return []
    if listed.returncode != 0:
        return []
    names = [os.fsdecode(name) for name in listed.stdout.split(b"\0") if name]
    if fits:
        return names
    under = set(folders)

    def inside(name: str) -> bool:
        parts = name.split("/")
        return any("/".join(parts[:n]) in under for n in range(1, len(parts)))

    return [name for name in names if "." in under or inside(name)]


def _expand_target_paths(
    workspace: Path,
    raw_targets: Sequence[str],
    repos: Sequence[Path],
) -> list[str]:
    """Expand any directory target into its regular files (+ tracked git files) so git update-index never fails.

    Git runs once for each repository that has a folder among them, however many folders
    there are. The repositories are different stores, so that part grows with them.
    """
    ws = workspace.resolve()
    expanded: set[str] = set()
    folders: dict[Path, set[str]] = {}
    for raw in raw_targets:
        clean = raw.strip().rstrip("/")
        if not clean:
            continue
        full = (ws / clean).resolve(strict=False)
        if full.is_dir() and not full.is_symlink():
            # The files are those of the folder it leads to. The links are entries too.
            expanded.update(
                link.relative_to(ws).as_posix()
                for link in _places(ws, clean)[:-1]
                if link.is_relative_to(ws)
            )
            for root_dir, dirnames, filenames in os.walk(full):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d != ".git" and not (Path(root_dir) / d).is_symlink()
                ]
                for fname in filenames:
                    fp = Path(root_dir) / fname
                    if fp.is_symlink():
                        continue
                    try:
                        expanded.add(fp.resolve().relative_to(ws).as_posix())
                    except ValueError:
                        continue
            # Also include tracked git files under this directory so deletions inside it are reflected.
            for repo in repos:
                if full.is_relative_to(repo):
                    folders.setdefault(repo, set()).add(
                        full.relative_to(repo).as_posix()
                    )
        else:
            expanded.add(clean)
    for repo, under in folders.items():
        # harness: allow-loop-io one command per repository, however many folders
        prefix = "" if repo == ws else repo.relative_to(ws).as_posix() + "/"
        expanded.update(f"{prefix}{name}" for name in _tracked_under(repo, under))
    return sorted(expanded)


def tree_subject(repo_trees: dict[str, str]) -> tuple[str, str]:
    """Canonical identity of a nonempty member vector."""
    if len(repo_trees) == 1:
        return next(iter(repo_trees.items()))
    return ",".join(sorted(repo_trees)), _sha256_bytes(
        json.dumps(sorted(repo_trees.items()), separators=(",", ":")).encode()
    )[:40]


def compute_tree_fingerprint(
    workspace: Path,
    targets: Sequence[str],
) -> TreeFingerprint:
    """Compute the deterministic git-tree + files-digest + policy fingerprint for target paths."""
    ws = workspace.resolve()
    repos = _by_depth(radar.discover_repos(ws))
    sorted_targets = _expand_target_paths(ws, targets, repos)
    targets_hash = targets_hash_for(sorted_targets)
    fdigest = _files_digest(ws, sorted_targets)
    phash = _policy_hash(ws)

    grouped: dict[Path, list[str]] = {}
    for rel in sorted_targets:
        placed = [(_owner(full, repos), full) for full in _places(ws, rel)]
        for owner, full in placed:
            if owner is not None:
                grouped.setdefault(owner, []).append(full.relative_to(owner).as_posix())
        if all(owner is None for owner, _ in placed):
            grouped.setdefault(ws, []).append(rel)

    repo_trees: dict[str, str] = {}
    for repo, rpaths in sorted(grouped.items(), key=lambda kv: str(kv[0])):
        label = canonical_repo_key(repo, ws)
        tsha = _git_tree_sha_for_paths(repo, rpaths)
        if tsha is None:
            tsha = _sha256_bytes(f"{label}:{fdigest}".encode())[:40]
        repo_trees[label] = tsha

    if repo_trees:
        repo_key, tree_sha = tree_subject(repo_trees)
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


def _owner(full: Path, repos_by_depth: Sequence[Path]) -> Path | None:
    """The repository this path lies in: the deepest one above it."""
    return next((repo for repo in repos_by_depth if full.is_relative_to(repo)), None)


def _by_depth(repos: Iterable[Path]) -> list[Path]:
    return sorted(repos, key=lambda p: len(p.parts), reverse=True)


def _places(ws: Path, rel: str) -> list[Path]:
    """Where a path of the workspace lies: every link on the way to it, and where it leads.

    A link is an entry of the repository its own name lies in, wherever it leads. A
    commit there can replace it, and no tree of the other repository has it.
    """
    at = Path(os.path.normpath(ws / rel))
    found: list[Path] = []
    while True:
        link = next((p for p in (*reversed(at.parents), at) if p.is_symlink()), None)
        if link is None or link in found:
            return [*found, (ws / rel).resolve(strict=False)]
        found.append(link)
        leads_to = link.parent / os.readlink(link) / at.relative_to(link)
        at = Path(os.path.normpath(leads_to))


def paths_given(workspace: Path, raw: str) -> set[str]:
    """One path as a review records it: where it leads, and every link on the way to it.

    Empty for a path outside the workspace.
    """
    ws = workspace.resolve()
    leads_to = radar.normalize_claim_path(ws, raw)
    if leads_to is None:
        return set()
    links = _places(ws, raw.strip())[:-1]
    return {
        leads_to,
        *(p.relative_to(ws).as_posix() for p in links if p.is_relative_to(ws)),
    }


def _touched(ws: Path, raw_paths: Sequence[str]) -> dict[Path, set[str]]:
    """Each repository these paths lie in, with its own paths. Every repository, with none, when they lie in none."""
    repos = _by_depth(radar.discover_repos(ws))
    grouped: dict[Path, set[str]] = {}
    for rel in _expand_target_paths(ws, raw_paths, repos):
        for full in _places(ws, rel):
            owner = _owner(full, repos)
            if owner is not None:
                grouped.setdefault(owner, set()).add(full.relative_to(owner).as_posix())
    return grouped or {repo: set() for repo in repos}


def touched_repos(workspace: Path, raw_paths: Sequence[str] = ()) -> dict[str, Path]:
    """The repositories `workspace_live_repo_trees` reads for these paths, by key."""
    ws = workspace.resolve()
    return {canonical_repo_key(repo, ws): repo for repo in _touched(ws, raw_paths)}


class Lying(NamedTuple):
    """How the files of an item lie in what is judged.

    `by_repo` has them by the key of the repository each lies in, as they were given. A
    file in no repository is under "", and so is a folder that holds a repository: no
    single tree has it. One with a link in its path lies in the repository of each link
    and where it leads. `leads_to` is that place, for every file inside the workspace.
    `folders` are those that are a folder there.
    """

    by_repo: dict[str, list[str]] = {}
    leads_to: dict[str, str] = {}
    folders: frozenset[str] = frozenset()


def how_files_lie(
    workspace: Path, files: Sequence[str], trees: Mapping[str, str] | None = None
) -> Lying:
    """Where each of these files lies, and what it is there.

    `trees` has the tree of each repository that is judged by a commit. There a path is
    what that tree says, whatever lies in the checkout: a link, a folder, a file, or
    nothing. In every other repository it is what lies on the disk. It looks for the
    repositories once. Git is asked twice for a repository in `trees`, and twice more
    for each link on the way to a file, however many files there are.
    """
    ws = workspace.resolve()
    # Names, not path objects: every folder above a thousand files is looked up here.
    root, by_commit = str(ws), trees or {}
    repos = {str(repo): repo for repo in radar.discover_repos(ws)}
    keys = {at: canonical_repo_key(repo, ws) for at, repo in repos.items()}
    judged = {
        at: _TreeEntries(repos[at], by_commit[key])
        for at, key in keys.items()
        if key in by_commit
    }
    above_a_repository = {str(up) for repo in repos.values() for up in repo.parents}

    @functools.cache
    def owner_of(at: str) -> str:
        """The repository this path lies in: the nearest one above it. Empty for none."""
        if at in repos:
            return at
        up = os.path.dirname(at)
        return "" if up == at else owner_of(up)

    @functools.cache
    def on_the_way(at: str) -> tuple[tuple[str, _TreeEntries | None, str], ...]:
        """Each folder down to a path and the path, with the tree that says what it is and its name there."""
        up, owner = os.path.dirname(at), owner_of(at)
        before = () if at == root or up == at else on_the_way(up)
        entries = judged.get(owner) if at != owner else None
        return (*before, (at, entries, at[len(owner) + 1 :] if entries else ""))

    @functools.cache
    def on_disk(at: str) -> str | None:
        return os.readlink(at) if os.path.islink(at) else None

    lies: dict[str, set[str]] = {file: set() for file in files}
    seen: dict[str, set[str]] = {file: set() for file in files}
    ends: dict[str, str] = {}
    going = {file: os.path.normpath(f"{root}/{file}") for file in files}
    while going:
        asked: dict[_TreeEntries, set[str]] = {}
        for at in going.values():
            for _, entries, name in on_the_way(at):
                if entries is not None:
                    asked.setdefault(entries, set()).add(name)
        for entries, names in asked.items():
            # harness: allow-loop-io one read for each judged repository, however many files
            entries.read(names)
        further: dict[str, str] = {}
        for file, at in going.items():
            place, leads = at, None
            for up, entries, name in on_the_way(at):
                held = on_disk(up) if entries is None else entries.link(name)
                if held is not None and up not in seen[file]:
                    place, leads = up, held
                    break
            owner = "" if place in above_a_repository else owner_of(place)
            lies[file].add(keys[owner] if owner else "")
            if leads is None:
                ends[file] = at
                continue
            seen[file].add(place)
            to = os.path.join(os.path.dirname(place), leads)
            further[file] = os.path.normpath(to + at[len(place) :])
        going = further

    by_repo: dict[str, list[str]] = {}
    for file, held_by in lies.items():
        for key in held_by:
            by_repo.setdefault(key, []).append(file)

    def is_folder(at: str) -> bool:
        _, entries, name = on_the_way(at)[-1]
        return os.path.isdir(at) if entries is None else entries.is_folder(name)

    return Lying(
        by_repo,
        {
            file: at[len(root) + 1 :]
            for file, at in ends.items()
            if at.startswith(f"{root}/")
        },
        frozenset(file for file, at in ends.items() if is_folder(at)),
    )


class _TreeEntries:
    """What some paths are in one tree. Each round of paths is one read."""

    def __init__(self, repo: Path, tree: str) -> None:
        self._repo, self._tree = repo, tree
        self._modes: dict[str, str] = {}
        self._links: dict[str, str] = {}
        self._asked: set[str] = set()

    def link(self, name: str) -> str | None:
        return self._links.get(name)

    def is_folder(self, name: str) -> bool:
        """A folder, or a submodule: neither is a file of this tree."""
        return self._modes.get(name) in ("040000", "160000")

    def read(self, names: Collection[str]) -> None:
        new = sorted(set(names) - self._asked)
        self._asked.update(new)
        if not new:
            return
        fits = sum(len(os.fsencode(name)) + 1 for name in new) <= _FOLDERS_ON_A_LINE
        # Beyond a command line the whole tree is listed, and the paths are found in it.
        which = [self._tree, "--", *new] if fits else ["-r", self._tree]
        found: dict[str, tuple[str, str]] = {}
        # Of a folder that something is asked in, `-t` shows the folder too.
        listed = self._git(["ls-tree", "-z", "-t", "--full-tree", *which])
        for entry in filter(None, listed.split(b"\0")):
            about, _, name = entry.partition(b"\t")
            mode, _, oid = about.decode().split(" ")
            found[os.fsdecode(name)] = (mode, oid)
        here = {name: found[name] for name in new if name in found}
        self._modes.update((name, mode) for name, (mode, _) in here.items())
        links = {name: oid for name, (mode, oid) in here.items() if mode == "120000"}
        if links:
            held = self._git(["cat-file", "--batch"], "\n".join(links.values()) + "\n")
            for name in links:
                told = held.partition(b"\n")[0].rsplit(b" ", 1)[1]
                if told == b"missing":
                    # A partial clone has not fetched it. Where the link leads is not known.
                    raise HarnessError(
                        "live_tree_resolution_failed",
                        paths=(name,),
                        detail={"repo": self._repo.name, "reason": "object_missing"},
                    )
                size = int(told)
                body = held.partition(b"\n")[2]
                self._links[name], held = os.fsdecode(body[:size]), body[size + 1 :]

    def _git(self, args: Sequence[str], given: str = "") -> bytes:
        try:
            return subprocess.run(
                ["git", "-C", str(self._repo), "--literal-pathspecs", *args],
                input=given.encode(),
                capture_output=True,
                timeout=20,
                env=offline(),
                check=True,
            ).stdout
        except OSError, subprocess.SubprocessError:
            raise HarnessError(
                "live_tree_resolution_failed",
                detail={"repo": self._repo.name, "reason": "git_did_not_answer"},
            ) from None


def files_by_repository(workspace: Path, files: Sequence[str]) -> dict[str, list[str]]:
    """These files by the repository each lies in now (`Lying.by_repo`). Git is asked nothing."""
    return how_files_lie(workspace, files).by_repo


def repositories_not_here(
    workspace: Path, files: Sequence[str]
) -> dict[str, list[str]]:
    """The repositories these files lie in that this folder has no checkout of, each with its files.

    A task folder can hold some of the workspace's repositories. Which one a file lies
    in is then read from the workspace's main folder, by the file's name.
    """
    ws = workspace.resolve()
    home = radar.canonical_workspace(ws)
    if home == ws:
        return {}
    there = _by_depth(radar.discover_repos(home))
    present = {canonical_repo_key(repo, ws) for repo in radar.discover_repos(ws)}
    absent: dict[str, list[str]] = {}
    for file in files:
        for full in _places(ws, file):
            if not full.is_relative_to(ws):
                continue
            owner = _owner(home / full.relative_to(ws), there)
            key = canonical_repo_key(owner, home) if owner is not None else ""
            if key and key not in present and file not in absent.get(key, ()):
                absent.setdefault(key, []).append(file)
    return dict(sorted(absent.items()))


def workspace_live_repo_trees(
    workspace: Path,
    raw_paths: Sequence[str] = (),
    *,
    skip: Collection[str] = (),
    uncommitted: set[str] | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Return live `(repo_key, tree_sha, repo_trees)` bound to full live working-tree state.

    Expands directory targets and always overlays ALL dirty/untracked files (`git status -uall`)
    in every scoped repository so edits outside declared `item.files` and new untracked
    directories immediately invalidate stale proofs.

    A repository whose key is in `skip` is not read at all and is not in the answer:
    a caller that judges it by a commit takes nothing from its checkout. `uncommitted`
    is given the key of each one where Git's own status is not empty. Its tree does not
    tell: a change that is staged and then undone in the file is in no tree here.
    """
    ws = workspace.resolve()
    grouped = _touched(ws, raw_paths)
    repo_trees: dict[str, str] = {}
    for repo in sorted(grouped, key=lambda p: str(p)):
        label = canonical_repo_key(repo, ws)
        if label in skip:
            continue
        ok_dirty, dirty_paths = _git_all_dirty_paths(repo)
        if not ok_dirty:
            raise HarnessError(
                "live_tree_resolution_failed",
                detail={"repo": label, "reason": "git_status_failed"},
            )
        if dirty_paths and uncommitted is not None:
            uncommitted.add(label)
        merged_paths = sorted(grouped[repo] | set(dirty_paths))
        tsha = _git_tree_sha_for_paths(repo, merged_paths)
        if not tsha and (repo / ".git").exists():
            # Never silently fall back to committed HEAD when live tree resolution fails!
            # A repository without a commit has no tree. One whose Git is silent has one.
            head_tree = git_tree_sha_for_commit(repo, "HEAD", must_answer=True)
            if head_tree or merged_paths:
                raise HarnessError(
                    "live_tree_resolution_failed",
                    detail={"repo": label, "reason": "git_write_tree_failed"},
                )
        if tsha:
            repo_trees[label] = tsha
    if repo_trees:
        return (*tree_subject(repo_trees), repo_trees)
    r_key = canonical_repo_key(ws, ws)
    return r_key, _sha256_bytes(f"empty:{r_key}".encode())[:40], {}


# Everything recorded before the first row that still has days left, or everything.
_PAST_ITS_DAYS: Final = """DELETE FROM {0} WHERE rowid < COALESCE(
  (SELECT rowid FROM {0} WHERE created_at >= ? ORDER BY rowid LIMIT 1),
  9223372036854775807)"""


def _prune_conn(conn: sqlite3.Connection, *, now: int) -> None:
    """Remove the runs and reviews that are past their days, oldest recorded first.

    A run and a review are judged in the order they were recorded, so they go in that
    order too: none goes while one recorded before it stays. After the clock has stepped
    back, a failure or a rejection carries an earlier time than the pass before it.
    Removed by its time it would go first, and that pass would count again. A row whose
    time does not fit its place is therefore kept longer, never less long.
    """
    cutoff = now - RETENTION_DAYS * 86_400
    conn.execute(_PAST_ITS_DAYS.format("receipts"), (cutoff,))
    conn.execute(_PAST_ITS_DAYS.format("review_receipts"), (cutoff,))
    # A review's repositories go with it, and so do those of a review that an older
    # build removed.
    conn.execute(
        """DELETE FROM review_trees WHERE NOT EXISTS (
             SELECT 1 FROM review_receipts r WHERE r.review_id=review_trees.review_id)"""
    )
    conn.execute("DELETE FROM step_history WHERE created_at < ?", (cutoff,))
    r_cnt = int(conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
    if r_cnt > MAX_RECEIPTS:
        conn.execute(
            "DELETE FROM receipts WHERE rowid IN "
            "(SELECT rowid FROM receipts ORDER BY rowid LIMIT ?)",
            (r_cnt - MAX_RECEIPTS,),
        )
    s_cnt = int(conn.execute("SELECT COUNT(*) FROM step_history").fetchone()[0])
    if s_cnt > MAX_STEP_HISTORY:
        conn.execute(
            "DELETE FROM step_history WHERE id IN "
            "(SELECT id FROM step_history ORDER BY id ASC LIMIT ?)",
            (s_cnt - MAX_STEP_HISTORY,),
        )


def _source_actor(actor: radar.Actor) -> tuple[str, str]:
    from harness_core import consult

    return consult.detect_author_model(), json.dumps(sorted(radar.actor_ids(actor)))


def _source_fields(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "author_model": row["author_model"] if "author_model" in row.keys() else None,
        "author_ids": json.loads(row["author_ids_json"])
        if "author_ids_json" in row.keys()
        else [],
    }


def _host_showed(row: sqlite3.Row) -> dict[str, Any]:
    """The model the host showed for a capture when its verdict was given, and when that was.

    Empty text: it was asked and could not show one. None: it was not asked, because the
    capture saved its model, has no assigned verdict, or got one from an older build.
    """
    known = "host_model" in row.keys()
    return {
        "host_model": row["host_model"] if known else None,
        "host_model_at": row["host_model_at"] if known else None,
    }


def _proof_fields(row: sqlite3.Row) -> dict[str, Any]:
    # Older clients omit the column even if an upgrade has already added it.
    if "proof_plan_json" not in row.keys() or row["proof_plan_json"] is None:
        return {"proof_plan": None}
    try:
        plan = json.loads(row["proof_plan_json"])
    except ValueError, RecursionError:
        plan = None
    if not isinstance(plan, dict):
        plan = {"reason": "invalid"}
    return {"proof_plan": _stored_plan(cast(dict[str, Any], plan))}


def _stored_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Only live diagnostics may name unrelated files. Also hide pre-upgrade samples."""
    if plan.get("scope") in ("local", "moved", "unknown") and "reason" not in plan:
        return plan | {"paths": [".harness.toml"] if plan.get("settings_issue") else []}
    return plan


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
        **_source_fields(row),
        **_proof_fields(row),
        "receipt_id": str(row["receipt_id"]),
        "repo": str(row["repo"]),
        "tree_sha": str(row["tree_sha"]),
        "targets_hash": str(row["targets_hash"]),
        "files_digest": str(row["files_digest"]),
        "policy_hash": str(row["policy_hash"]),
        "run_tests": bool(row["run_tests"]),
        "unselected_importers": row["unselected_importers"]
        if "unselected_importers" in row.keys()
        else None,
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
    unselected_importers: int | None = None,
    proof_plan: dict[str, Any] | None = None,
    failed_in: Collection[str] = (),
    now: int | None = None,
) -> dict[str, Any]:
    """Persist a verification attempt and step history in one SQLite transaction."""
    ts = int(time.time()) if now is None else now
    # The fingerprint is reusable. An actual execution is always a new attempt.
    receipt_id = "rcpt-" + secrets.token_hex(8)
    targets_json = json.dumps(list(targets), separators=(",", ":"))
    sensors_json = json.dumps(list(sensor_findings), separators=(",", ":"))
    steps_json = json.dumps(list(steps), separators=(",", ":"))
    if not proof_plan or proof_plan.get("version") != 1:
        proof_plan = (
            {"version": 1, "scope": "untested"}
            if ok and not run_tests
            else {"version": 1, "reason": "unknown"}
        )
    if failed_in:
        proof_plan = proof_plan | {"failed_in": sorted(failed_in)}
    plan_json = json.dumps(_stored_plan(proof_plan), separators=(",", ":"))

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
        # Keep inconclusive attempts on the receipt without training a flaky
        # test retry from a timeout or an unavailable runner.
        if s.get("status", "failed") in ("passed", "failed")
    ]

    model, author_ids = _source_actor(actor)
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        try:
            conn.execute(
                """INSERT INTO receipts(author_model, author_ids_json,
                     receipt_id, repo, tree_sha, targets_hash, files_digest, policy_hash,
                     run_tests, ok, targets_json, sensor_findings_json, steps_json,
                     duration_ms, thread_id, provider, created_at, unselected_importers, proof_plan_json,
                     trees_json
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    model,
                    author_ids,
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
                    unselected_importers,
                    plan_json,
                    json.dumps(fingerprint.repo_trees)
                    if len(fingerprint.repo_trees) > 1
                    else None,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                raise
            raise HarnessError("verification_receipt_conflict") from exc
        pruned = False
        if step_rows:
            conn.execute(
                """INSERT INTO step_history(
                     repo, step_name, targets_hash, tree_sha, ok, duration_ms, created_at
                   ) SELECT value ->> 0, value ->> 1, value ->> 2, value ->> 3,
                            value ->> 4, value ->> 5, value ->> 6 FROM json_each(?)""",
                (json.dumps(step_rows),),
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


# The steps that run tests.
_TESTERS: Final = frozenset({"pytest-mapped", "node-test"})


def receipt_has_executed_tests(rec: dict[str, Any]) -> bool:
    """Return True iff the receipt recorded at least one executed passing test step."""
    if rec.get("ok") is False or not rec.get("run_tests"):
        return False
    steps = cast(list[Any], rec.get("steps") or [])
    if not steps:
        return False
    tested = False
    for value in steps:
        if not isinstance(value, dict):
            return False
        step = cast(dict[str, Any], value)
        name = str(step.get("name", ""))
        if "test" not in name.lower():
            continue
        if step.get("ok") is not True:
            return False
        if name in _TESTERS and (
            step.get("status") != "passed" or not step.get("plan_hash")
        ):
            return False
        tested = True
    return tested


def tests_given(rec: Mapping[str, Any], repo: str = "") -> set[str]:
    """The test files that a run was given, as each step names them from its repository. If it passed, all of them ran.

    With them the name of each step that runs tests: an older build has not always recorded which.
    """
    found: set[str] = set()
    for step in cast(list[dict[str, Any]], rec.get("steps") or []):
        if step.get("name") in _TESTERS and repo in ("", step.get("repo")):
            found.add(step["name"])
            did = cast(dict[str, Any], step.get("execution") or {})
            if count := did.get("selected_count"):
                found.update(did.get("selected") or step["command"][-count:])
    return found


def failed_on(
    config: paths.HarnessPaths,
    places: Mapping[Path, str],
    tree: str,
    changed: Collection[str],
) -> dict[str, Any] | None:
    """The newest failed run on this content that was given one of these files, and that no later one has made good.

    A later one has if it passed, and was given all that the failed one was: its files and its tests. Where nobody can
    name these files, it needs all of `changed`. What failed in whole files, only a run that reads whole files makes good.

    `places` are the folders that keep runs of this repository, each with the path that the repository has there. A run
    in a folder around several can have failed for another of them alone. In one store the later row is the later run.
    Between two only the clock can say, and in the same second the failure counts.

    The answer has in `again` what a run needs to make it good, and in `whole` whether it has to read whole files.
    """
    failed: list[dict[str, Any]] = []
    passed: list[dict[str, Any]] = []
    for place, member in places.items():
        with open_db(config, place) as conn:
            if conn is None:
                continue
            columns = [
                row["name"] for row in conn.execute("PRAGMA table_info(receipts)")
            ]
            several = "instr(trees_json, :tree)" if "trees_json" in columns else "0"
            rows = conn.execute(
                f"SELECT rowid AS n, * FROM receipts WHERE tree_sha=:tree OR {several}",
                {"tree": tree},
            ).fetchall()
        inside, over = f"{member}/" if member else "", ("", member, *_above(member))
        for row in rows:
            run = _row_to_receipt(row)
            named = {str(one) for one in run["targets"]}
            given = {
                "" if one in over else one.removeprefix(inside)
                for one in named
                if one in over or one.startswith(inside)
            }
            tests = tests_given(run, member)
            whole = not run["policy_hash"].startswith("quick-")
            run |= {"at": (place, row["n"]), "whole": whole}
            if run["ok"]:
                passed.append(run | {"given": given, "tests": tests})
                continue
            plan: dict[str, Any] = run["proof_plan"] or {}
            blamed = plan.get("failed_in")
            if member and blamed is not None and {"", member}.isdisjoint(blamed):
                continue
            # It was given one of them by its name, or a folder above it.
            if named and all(given.isdisjoint(("", x, *_above(x))) for x in changed):
                continue
            named_all = bool(given) and "" not in given
            bad = {
                one.get("name")
                for one in run["steps"]
                if one.get("ok") is not True and member in ("", one.get("repo"))
            }
            # These two compare lines in a run that is not whole. All other steps are the same in both.
            compared = run["sensor_findings"] or bad & {"ruff-format", "ruff-check"}
            failed.append(
                run
                | {
                    "whole": whole and bool(compared or not bad),
                    "files": given if named_all else {*changed},
                    "named": named_all,
                    "tests": tests,
                }
            )

    def good(bad: dict[str, Any], run: dict[str, Any]) -> bool:
        (place, n), (there, m) = bad["at"], run["at"]
        had = run["given"] if bad["named"] else run["given"] | run["tests"]
        return (
            (m > n if place == there else run["created_at"] > bad["created_at"])
            and (run["whole"] or not bad["whole"])
            and bad["tests"] <= run["tests"]
            and bad["files"] <= had
        )

    left = [bad for bad in failed if not any(good(bad, run) for run in passed)]
    if not left:
        return None
    newest = max(left, key=lambda run: run["created_at"])
    return newest | {"again": sorted((newest["files"] | newest["tests"]) - _TESTERS)}


def receipt_refusal(
    workspace: Path,
    rec: dict[str, Any],
    *,
    require_tests: bool,
    expected: list[Plan] | None = None,
    tree_only: bool = False,
    local_steps: TreeFingerprint | None = None,
) -> str:
    """Why a passing verification receipt does not count under today's settings. Empty when it counts.

    A run with tests must have executed them, and the tests and the runner that today's
    settings require for its paths must be the ones it ran. A run without tests counts
    only where tests are not asked for. The strict lookups ask here: they decide which
    run a new one may reuse. Whether a receipt is proof at a close is the proof
    matcher's answer (`verify.proof_refusals`), which also reads what the run recorded
    of its tree.
    """
    if not rec["run_tests"]:
        return "no_executed_tests" if require_tests else ""
    if not receipt_has_executed_tests(rec):
        return "no_executed_tests"
    from harness_core import proof_plan, verify, verify_plan

    plan: dict[str, Any] = rec.get("proof_plan") or {}
    if plan.get("reason") == proof_plan.GIT_UNAVAILABLE:
        # By now Git can be able to read the tree, so a new run can be worth more.
        return proof_plan.GIT_UNAVAILABLE
    if plan.get("scope") == "unbound" and (tree_only or local_steps is None):
        return proof_plan.UNBOUND
    if tree_only and not verify_plan.tree_bound(rec):
        return "test_plan_changed"
    if expected is None:
        expected = verify.receipt_plans(workspace, rec)
    if not verify_plan.matches(rec["steps"], expected):
        return "test_plan_changed"
    if plan.get("scope") == "unbound":
        if (
            expected
            and local_steps
            and proof_plan.local_steps_match(workspace, rec, expected, local_steps)
        ):
            return ""
        return proof_plan.UNBOUND
    if plan.get("members"):
        # A file outside the run may lower the grade, but must never
        # disable the check against the currently required tests.
        answer = verify.proof_refusals(workspace, [(rec, True)])[
            rec["receipt_id"], True
        ]
        return "" if answer == proof_plan.LOCAL else answer

    return ""


def lookup_fresh_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    fingerprint: TreeFingerprint,
    expected: list[Plan] | None = None,
    allow_local_steps: bool = True,
    require_tests: bool = False,
    max_age_s: int = DEFAULT_RECEIPT_MAX_AGE_S,
    now: int | None = None,
    by: Collection[str] = (),
) -> dict[str, Any] | None:
    """Return the latest receipt for this exact fingerprint iff it is fresh, passing, and satisfies `require_tests`.

    Always selects the latest attempt across ALL modes first (never filtering on `ok = 1` or `run_tests = 1`
    in SQL) so a newer failure — even from a `--no-tests` run — strictly invalidates any earlier passing receipt.
    Local steps can answer what ran in this checkout. They cannot establish proof of the tree.
    `by` asks for the latest one that a thread with one of these IDs made. A failure of
    anybody after it still counts.
    """
    ts = int(time.time()) if now is None else now
    cutoff = ts - max(0, max_age_s)
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(
                """SELECT rowid AS n, * FROM receipts
                   WHERE repo = ?
                     AND tree_sha = ?
                     AND targets_hash = ?
                     AND files_digest = ?
                     AND policy_hash = ?
                     AND (NOT ? OR thread_id IN (SELECT value FROM json_each(?)))
                   ORDER BY created_at DESC, rowid DESC
                   LIMIT 1""",
                (
                    fingerprint.repo,
                    fingerprint.tree_sha,
                    fingerprint.targets_hash,
                    fingerprint.files_digest,
                    fingerprint.policy_hash,
                    bool(by),
                    json.dumps(sorted(by)),
                ),
            ).fetchone()
            if row is None or int(row["ok"]) != 1 or int(row["created_at"]) < cutoff:
                return None
            if _failed_later(conn, workspace, [row]):
                return None
        except sqlite3.Error:
            return None
        rec = _row_to_receipt(row)
    # Do not keep a SQLite snapshot open while resolving the current tools and files.
    refused = receipt_refusal(
        workspace,
        rec,
        require_tests=require_tests,
        expected=expected,
        local_steps=fingerprint if allow_local_steps else None,
    )
    return None if refused else rec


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
                    """SELECT rowid AS n, * FROM receipts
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
                    """SELECT rowid AS n, * FROM receipts
                       WHERE repo = ?
                         AND tree_sha = ?
                         AND policy_hash = ?
                       ORDER BY created_at DESC, rowid DESC
                       LIMIT 1""",
                    (repo, tree_sha, phash),
                ).fetchone()
            if row is None or int(row["ok"]) != 1 or int(row["created_at"]) < cutoff:
                return None
            if _failed_later(conn, workspace, [row]):
                return None
        except sqlite3.Error:
            return None
        rec = _row_to_receipt(row)
    # Do not keep a SQLite snapshot open while resolving the current tools and files.
    refused = receipt_refusal(
        workspace, rec, require_tests=require_tests, tree_only=True
    )
    return None if refused else rec


# harness: commands-about run
def source_proof(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    tree_sha: str,
    targets_hash: str,
    diagnostic: dict[str, Any] | None = None,
    targets: Sequence[str] = (),
    now: int | None = None,
) -> dict[str, Any] | None:
    """Evidence for a branch, never permission to cache a run in this checkout."""
    from harness_core import proof_plan, verify

    record: dict[str, Any] | None = None
    reason = "proof_missing"
    with open_db(config, workspace) as conn:
        if conn is not None:
            # A later failure under any policy supersedes a passing attempt.
            row = conn.execute(
                """SELECT rowid AS n, * FROM receipts
                   WHERE repo=? AND tree_sha=? AND targets_hash=?
                     AND (ok=0 OR run_tests=1)
                   ORDER BY rowid DESC LIMIT 1""",
                (repo, tree_sha, targets_hash),
            ).fetchone()
            if row is not None:
                failed = _failed_later(conn, workspace, [row] if row["ok"] else [])
                record = {
                    **_row_to_receipt(row),
                    "failed_later": failed.get(row["receipt_id"], ""),
                }
            elif (
                diagnostic is not None
                and conn.execute(
                    """SELECT 1 FROM receipts WHERE repo=? AND tree_sha=?
                   AND (ok=0 OR run_tests=1) LIMIT 1""",
                    (repo, tree_sha),
                ).fetchone()
            ):
                reason = "proof_other_targets"

    if record:
        ts = int(time.time()) if now is None else now
        if not record["ok"] or record["failed_later"]:
            reason = "failed_later"
        elif not 0 <= ts - record["created_at"] <= DEFAULT_RECEIPT_MAX_AGE_S:
            reason = "proof_stale"
        else:
            reason = verify.proof_refusals(workspace, [(record, True)])[
                (record["receipt_id"], True)
            ]
    if diagnostic is not None:
        diagnostic.update(
            proof_plan.describe(
                reason, record, targets=targets, command="harness verify --no-cache"
            )
        )
    if record is None or reason not in ("", proof_plan.LOCAL, proof_plan.LEGACY):
        return None
    return {
        **record,
        "portable_proof": True,
        "local_surroundings": reason == proof_plan.LOCAL,
        "legacy_proof": reason == proof_plan.LEGACY,
    }


def _above(path: str) -> list[str]:
    """Every folder above this path, in the workspace's own form for a path."""
    parts = path.split("/")
    return ["/".join(parts[:depth]) for depth in range(1, len(parts))]


def _stored(row: sqlite3.Row, column: str, kind: type[Any]) -> Any:
    """What a run's row holds as JSON of this kind. None where it is absent or cannot be read."""
    try:
        found = json.loads(row[column] or "null") if column in row.keys() else None
    except ValueError, RecursionError:
        return None
    return found if isinstance(found, kind) else None


def _trees_of(row: sqlite3.Row) -> dict[str, str]:
    """The tree of each repository a run was given files of, and the one name for all of them.

    An older build kept those of several repositories in the plan of the run alone.
    """
    trees = _stored(row, "trees_json", dict)
    if trees is None:
        plan: dict[str, Any] = _stored(row, "proof_plan_json", dict) or {}
        members: Any = plan.get("members")
        read = cast("list[Any]", members if isinstance(members, list) else [])
        kept = [cast("dict[str, Any]", one) for one in read if isinstance(one, dict)]
        trees = {
            str(one["repo"]): str(one["tree"])
            for one in kept
            if {"repo", "tree"} <= one.keys()
        }
    return {row["repo"]: row["tree_sha"], **trees}


def _failed_later(
    conn: sqlite3.Connection, workspace: Path, rows: Sequence[sqlite3.Row]
) -> dict[str, str]:
    """For each of these runs, the newest failed run that cancels it. A run that none cancels is absent.

    A failure cancels every run recorded before it on the same tree of a repository
    that was given one of the same files there, whatever the settings were when it ran.
    A folder is every file under it. From then on the earlier run is no proof, whatever
    was recorded after the failure: only a newer run can be. "Before" is the order the
    store recorded the runs in, never the clock. A failure whose paths cannot be read
    can have been given any of them, so it cancels every earlier run on its tree. One of
    several repositories whose trees an older build did not keep can have been on any
    tree, so it cancels every earlier run that shares a path with it.

    `rows` are whole rows with their `rowid` as `n`. One statement, however many runs,
    failures or files there are.
    """
    if not rows:
        return {}
    # A store that no build with this column has written to is read as it is.
    trees = "f.trees_json" if "trees_json" in rows[0].keys() else "NULL"
    plans = "f.proof_plan_json" if "proof_plan_json" in rows[0].keys() else "NULL"
    older = f"({trees} IS NULL AND instr(f.repo, ',') > 0)"
    ours: list[tuple[int, str, dict[str, str], list[str]]] = [
        (r["n"], r["receipt_id"], _trees_of(r), _stored(r, "targets_json", list) or [])
        for r in rows
    ]
    asked = {pair for _, _, held, _ in ours for pair in held.items()}
    failures = conn.execute(
        f"""SELECT f.rowid AS n, f.receipt_id, f.repo, f.tree_sha, f.targets_json,
                   {trees} AS trees_json,
                   CASE WHEN {older} THEN {plans} END AS proof_plan_json
              FROM receipts f
             WHERE f.ok=0 AND f.rowid > ?
               AND (f.tree_sha IN (SELECT value FROM json_each(?))
                    OR {trees} IS NOT NULL OR {older})
             ORDER BY f.rowid""",
        (min(n for n, *_ in ours), json.dumps(sorted({tree for _, tree in asked}))),
    )
    named = {path for *_, given in ours for path in given}
    below: dict[str, list[str]] = {}
    for path in named:
        for folder in _above(path):
            below.setdefault(folder, []).append(path)

    @functools.cache
    def shared(path: str) -> list[str]:
        """Our paths that are this one, lie under it, or are a folder above it."""
        return [*named.intersection((path, *_above(path))), *below.get(path, ())]

    @functools.cache
    def one_repository(name: str) -> bool:
        """Whether this is the name of one repository. A comma in it does not say."""
        repos = radar.discover_repos(workspace)
        return name in {canonical_repo_key(repo, workspace) for repo in repos}

    # The newest failure at each of our paths, by the tree it failed on.
    newest: dict[tuple[str, str, str], tuple[int, str]] = {}
    for failed in failures:
        said = (int(failed["n"]), str(failed["receipt_id"]))
        held = _trees_of(failed)
        unknown = "," in failed["repo"] and len(held) == 1
        pairs = asked & held.items()
        if unknown and not one_repository(failed["repo"]):
            pairs = asked
        if not pairs:
            continue
        paths_given = _stored(failed, "targets_json", list)
        for mine in (
            named
            if paths_given is None
            else {mine for path in paths_given for mine in shared(path)}
        ):
            newest.update(((repo, tree, mine), said) for repo, tree in pairs)
    if not newest:
        return {}
    lies_in = (
        files_by_repository(workspace, sorted(named))
        if any(len(held) > 1 for _, _, held, _ in ours)
        else {}
    )
    cancelled: dict[str, str] = {}
    for n, receipt_id, held, given in ours:
        # Under the one name for all of its repositories every file counts.
        whole = next(iter(held))
        last, failed_id = max(
            (
                newest.get((repo, tree, path), (0, ""))
                for repo, tree in held.items()
                for path in (
                    given
                    if repo == whole
                    else set(given).intersection(lies_in.get(repo, ()))
                )
            ),
            default=(0, ""),
        )
        if last > n:
            cancelled[receipt_id] = failed_id
    return cancelled


def get_receipts(
    config: paths.HarnessPaths, workspace: Path, receipt_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """One indexed lookup batch. Missing references are absent from the result.

    `failed_later` names the later failed run that cancels the receipt (`_failed_later`),
    if there is one.
    """
    if not receipt_ids:
        return {}
    with open_db(config, workspace) as conn:
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                """SELECT r.rowid AS n, r.* FROM json_each(?) ids JOIN receipts r
                   ON r.receipt_id = ids.value""",
                (json.dumps(list(dict.fromkeys(receipt_ids))),),
            ).fetchall()
            failed = _failed_later(conn, workspace, rows)
            return {
                r["receipt_id"]: {
                    **_row_to_receipt(r),
                    "failed_later": failed.get(r["receipt_id"], ""),
                }
                for r in rows
            }
        except sqlite3.Error as exc:
            raise HarnessError("receipt_read_failed") from exc


def get_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    receipt_id: str,
) -> dict[str, Any] | None:
    return get_receipts(config, workspace, [receipt_id]).get(receipt_id)


def latest_passing_ts(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str | radar.Actor,
) -> int:
    """Latest passing timestamp across co-present IDs. Accept legacy string callers."""
    owners = (
        radar.actor_ids(thread_id)
        if isinstance(thread_id, radar.Actor)
        else radar.owner_ids(thread_id)
    )
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return 0
        try:
            row = conn.execute(
                """SELECT MAX((SELECT created_at FROM receipts
                               WHERE thread_id=j.value AND ok=1
                               ORDER BY created_at DESC LIMIT 1)) AS ts
                   FROM json_each(?) j""",
                (json.dumps(sorted(owners)),),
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


_SINGLE_FAMILY_PROVIDERS: Final[dict[str, str]] = {
    "antigravity": "google",
    "agy": "google",
    "gemini": "google",
    "google": "google",
    "codex": "openai",
    "openai": "openai",
    "claudeagent": "anthropic",
    "claude": "anthropic",
    "claude-code": "anthropic",
    "claude_code": "anthropic",
    "anthropic": "anthropic",
}
_MULTI_MODEL_HOST_TOKENS: Final[tuple[str, ...]] = (
    "copilot",
    "fusion",
    "openrouter",
    "router",
    "aggregator",
)
_MODEL_FAMILY_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (
        re.compile(
            r"(?:claude|anthropic|mythos)|(?:^|[^a-z])(opus|sonnet|haiku|fable)(?:$|[^a-z])"
        ),
        "anthropic",
    ),
    (
        re.compile(
            r"(?:chatgpt|openai|codex)|(?:^|[^a-z])(gpt|astra)(?:$|[^a-z])|(?:^|[^a-z0-9])(o1|o3|o4|o5)(?:$|[^a-z0-9])"
        ),
        "openai",
    ),
    (
        re.compile(
            r"(?:gemini)|(?:^|[^a-z])(google|neon|carbon|helium|hydrogen)(?:$|[^a-z])"
        ),
        "google",
    ),
)
# A host that serves the models of two vendors. Only a recognised model of a vendor
# it offers says which family a record there has. Without one the family is unknown.
_TWO_VENDOR_HOSTS: Final[dict[str, frozenset[str]]] = {
    "antigravity": frozenset({"google", "anthropic"}),
    "agy": frozenset({"google", "anthropic"}),
}


def _infer_families_from_model(model: str) -> frozenset[str]:
    """Return all recognizable model families present in `model` (handles concatenated, digits, and `/` prefixes)."""
    low = model.strip().lower()
    if not low:
        return frozenset()
    matched: set[str] = set()
    for pat, fam in _MODEL_FAMILY_PATTERNS:
        if pat.search(low):
            matched.add(fam)
    return frozenset(matched)


def _host_vendors(provider: str) -> frozenset[str] | None:
    """The vendors a recognised host offers. None for a blank, unlisted or routing host."""
    p = provider.strip().lower()
    if p in _UNKNOWN_PROVIDERS or any(tok in p for tok in _MULTI_MODEL_HOST_TOKENS):
        return None
    family = _SINGLE_FAMILY_PROVIDERS.get(p)
    if family is None:
        return None
    return _TWO_VENDOR_HOSTS.get(p, frozenset({family}))


def resolve_model_families(
    provider: str,
    *,
    model: str = "",
    observed_families: Sequence[str] = (),
) -> frozenset[str] | None:
    """Resolve verified underlying model family set for independence checks.

    Separates execution host from underlying model family:
    - A host of one vendor (`gemini`/`google` -> `google`, `codex`/`openai` -> `openai`,
      `claudeAgent`/`claude` -> `anthropic`) resolves to that family unless `model`
      names a different or ambiguous one.
    - A host of two vendors (`antigravity`/`agy`: Google and Anthropic) resolves only from
      the model: a recognised model of a vendor it offers gives that vendor's family. An
      empty, unknown or unrecognised model, or a model of a vendor it does not offer
      (`gpt-*`), is `None`. The family is never taken from the host's name there.
    - Multi-model routers (`acpRegistry_github_copilot`, Copilot `default` / Fusion) and unlisted
      or unknown providers return `None` (advisory only) unless trusted run provenance explicitly
      supplies `observed_families` containing only verified families.
    """
    if observed_families:
        resolved: set[str] = set()
        for raw_f in observed_families:
            key = str(raw_f).strip().lower()
            fam = _SINGLE_FAMILY_PROVIDERS.get(key)
            if fam is None:
                return None
            resolved.add(fam)
        return frozenset(resolved) if resolved else None

    offered = _host_vendors(provider)
    if offered is None:
        return None
    m = model.strip().lower()
    if m in {"default", "auto"} or any(tok in m for tok in _MULTI_MODEL_HOST_TOKENS):
        return None
    named = _infer_families_from_model(m)
    if len(offered) > 1:
        return named if len(named) == 1 and named <= offered else None
    return offered if named <= offered else None


def possible_families(provider: str, *, model: str = "") -> frozenset[str] | None:
    """Every model family that whoever left this record can be of. None when it can be any.

    Where the host and the saved model settle it, that is the one family. Otherwise it is
    each vendor the host offers, and the one the model names: a judge of none of them is
    of another family, whatever ran. A host that is not recognised, or a model that
    routes to others, can have run anything.
    """
    offered = _host_vendors(provider)
    if offered is None or any(t in model.lower() for t in _MULTI_MODEL_HOST_TOKENS):
        return None
    settled = resolve_model_families(provider, model=model)
    return settled or offered | _infer_families_from_model(model)


def is_known_provider(name: str) -> bool:
    """Return True iff `name` is a recognised host (never blank/unknown/unlisted/multi-model router).

    Its family can still depend on the model: see `resolve_model_families`.
    """
    return _host_vendors(name) is not None


def same_host(left: str, right: str) -> bool:
    """Whether two provider names are one recognised host. The model plays no part."""
    vendors = _host_vendors(left)
    return vendors is not None and vendors == _host_vendors(right)


def is_cross_provider_pair(
    author_provider: str,
    reviewer_provider: str,
    *,
    author_model: str = "",
    reviewer_model: str = "",
    author_families: Sequence[str] = (),
    reviewer_families: Sequence[str] = (),
) -> bool:
    """True strictly when BOTH sides resolve to verified, disjoint model families.

    Rejects unknown/blank providers, unlisted providers, same-family aliases (e.g. `claude` vs
    `claudeAgent`), and multi-model hosts (`acpRegistry_github_copilot`, Copilot `default`/Fusion)
    unless trusted provenance proves strictly disjoint underlying model families.
    """
    af = resolve_model_families(
        author_provider, model=author_model, observed_families=author_families
    )
    rf = resolve_model_families(
        reviewer_provider, model=reviewer_model, observed_families=reviewer_families
    )
    if af is None or rf is None or not af or not rf:
        return False
    return af.isdisjoint(rf)


def is_independent_reviewer_actor(
    *,
    author_provider: str,
    reviewer_provider: str,
    author_thread: str = "",
    reviewer_thread: str = "",
    reviewer_run_id: str = "",
    caller_thread: str = "",
    author_model: str = "",
    reviewer_model: str = "",
    author_families: Sequence[str] = (),
    reviewer_families: Sequence[str] = (),
    require_distinct_thread: bool = True,
) -> bool:
    """True when model families are verified & disjoint AND reviewer identity is strictly distinct from author.

    A manually supplied `reviewer_run_id` NEVER overrides a same-thread check or substitutes for a
    distinct reviewer thread.
    """
    _ = reviewer_run_id  # Explicitly never trusted alone to override thread separation.
    if not is_cross_provider_pair(
        author_provider,
        reviewer_provider,
        author_model=author_model,
        reviewer_model=reviewer_model,
        author_families=author_families,
        reviewer_families=reviewer_families,
    ):
        return False
    at = author_thread.strip()
    rt = reviewer_thread.strip()
    ct = caller_thread.strip()
    if require_distinct_thread and (not at or not rt):
        return False
    reviewer_ids = radar.owner_ids(rt)
    if at and at in reviewer_ids:
        return False
    return not ct or ct in reviewer_ids


def review_manifest_sha(fingerprint: TreeFingerprint) -> str:
    """Bind the paths, file contents and policy as well as the tree for a code review."""
    return _sha256_bytes(
        json.dumps(
            fingerprint.to_dict(), sort_keys=True, separators=(",", ":")
        ).encode()
    )


@dataclass(frozen=True)
class _ReviewSubject:
    kind: str
    repo: str
    tree_sha: str
    manifest_sha: str
    receipt_id: str = ""
    work_id: str = ""
    contract_gen: int = 0

    @classmethod
    def capture(cls, rec: Mapping[str, Any]) -> _ReviewSubject:
        return cls(
            kind="evaluate" if "walkthrough_id" in rec else "visual",
            repo=rec["repo"],
            tree_sha=rec["tree_sha"],
            manifest_sha=rec["manifest_sha"],
            receipt_id=rec.get("walkthrough_id") or rec["visual_id"],
            work_id=rec.get("work_id", ""),
            contract_gen=rec.get("contract_gen", 0),
        )

    def matches(self, dispatch: Mapping[str, Any]) -> bool:
        return bool(self.manifest_sha) and all(
            dispatch.get(key) == value for key, value in asdict(self).items()
        )


@dataclass(frozen=True)
class EvaluationProducers:
    """Who produced an item, and so who is not independent of it.

    Two levels, each stated here and nowhere else. No hand in the item: none of a
    thread's IDs is in `threads`, the IDs recorded for anyone who acted on it in any
    role. An independent judge of the item: no hand in it, and a model family that is
    known and is none of `families`, every family that its owner, whoever handed it in,
    and the author of the evidence being judged can be of.

    `unknown` names a producer that can be of any family. Then nobody can be shown to be
    an independent judge of the item, and `families` is empty.
    """

    threads: frozenset[str]
    families: frozenset[str]
    exclusions: dict[str, str]
    # The capture's model: the one it saved, or the one the host recorded for it.
    capture_model: str = ""
    unknown: str = ""

    def conflict(
        self, reviewer_ids: frozenset[str], family: frozenset[str] | None
    ) -> str:
        """Why a reviewer with these IDs and this family is no independent judge. Empty when it is."""
        if not reviewer_ids.isdisjoint(self.threads):
            return "self_review_rejected"
        return _lineage_conflict(self.families, family)


RunModels = Mapping[tuple[str, float], t3_runs.ModelAt | None]


@dataclass(frozen=True, order=True)
class _Note:
    """What one author saved about itself at one time: where it ran, and on what model."""

    role: str
    thread: str
    provider: str
    model: str
    seen_at: int

    def read(self) -> tuple[str, int] | None:
        """Its own thread at its own time, when the host must say what the record does not.

        A record with a model, with no thread or time, or on a host whose name settles
        or cannot settle the family needs no read.
        """
        if (
            not self.thread
            or self.seen_at <= 0
            or self.model.strip().lower() not in ("", "unknown")
            or not is_known_provider(self.provider)
            or resolve_model_families(self.provider) is not None
        ):
            return None
        return self.thread, self.seen_at

    def resolve(self, runs: RunModels) -> tuple[str, frozenset[str] | None]:
        """The model this record proves, and every family it can be of (`possible_families`).

        The host is believed only for a run on the record's own host.
        """
        asked = self.read()
        run = runs.get(asked) if asked is not None else None
        proved = run is not None and same_host(self.provider, run.instance)
        model = run.model if run is not None and proved else self.model
        return model, possible_families(self.provider, model=model)


def _capture_note(capture: Mapping[str, Any]) -> _Note:
    """What a capture's author left. A verdict keeps what the host showed of it then.

    From then on the host is not asked about this capture again (`_host_showed`): what
    was known when the verdict was given belongs to it, and a host that forgets a run
    later takes nothing away.
    """
    shown = capture.get("host_model")
    return _Note(
        "capture",
        str(capture["author_thread"]),
        str(capture["author_provider"]),
        str(shown or capture["author_model"] or ""),
        int(capture.get("created_at") or 0) if shown is None else 0,
    )


def _producer_notes(rows: Sequence[sqlite3.Row]) -> list[_Note]:
    """An owner or submitter note is one row per ID the author had. Read it back as one.

    A row that saved no model carries every time its thread acted, and each is its own
    question to the host. A row from a store that an older build last wrote names neither
    the thread that acted nor a time: its saved model is all it proves.
    """
    notes: set[_Note] = set()
    for r in rows:
        if r["role"] not in ("owner", "submitter"):
            continue
        keys = r.keys()
        thread = str(r["actor_thread"]) if "actor_thread" in keys else ""
        try:
            seen: object = json.loads(r["seen_json"]) if "seen_json" in keys else []
        except ValueError as exc:
            raise HarnessError("work_provenance_incomplete") from exc
        if not isinstance(seen, list) or not all(
            isinstance(v, int) for v in cast(list[object], seen)
        ):
            raise HarnessError("work_provenance_incomplete")
        for instant in (cast(list[int], seen) if thread else []) or [0]:
            notes.add(
                _Note(
                    str(r["role"]), thread, str(r["provider"]), str(r["model"]), instant
                )
            )
    return sorted(notes)


def _read_runs(notes: Iterable[_Note]) -> RunModels:
    """One read for every record that saved no model, however many there are."""
    pairs = sorted({pair for note in notes if (pair := note.read())})
    return t3_runs.models_at(pairs) if pairs else {}


def lineage_runs(
    captures: Iterable[Mapping[str, Any]], rows: Sequence[sqlite3.Row]
) -> RunModels:
    """What the host recorded for every model these captures and producers did not save.

    The model behind a saved record is asked for by that record's own thread and time,
    never by the caller's. A caller with many captures reads once and passes the answer on.

    A capture is asked about until its assigned verdict is recorded, which keeps the
    answer (`_capture_note`). A producer is asked about each time: a host that no longer
    has its run leaves every family that host offers barred.
    """
    try:
        produced = _producer_notes(rows)
    except HarnessError as exc:
        if exc.code != "work_provenance_incomplete":
            raise
        # A producer row that cannot be read is `item_producers`' answer, not a read.
        produced = []
    return _read_runs(
        [
            *(_capture_note(c) for c in captures if c.get("author_model") is not None),
            *produced,
        ]
    )


def evaluation_producers(
    config: paths.HarnessPaths,
    workspace: Path,
    capture: Mapping[str, Any],
    history: Sequence[sqlite3.Row] | None = None,
    *,
    work_id: str | None = None,
    generation: int | None = None,
    _runs: RunModels | None = None,
) -> EvaluationProducers:
    """Every contributor excludes its aliases. Writers, submitters and this capture also exclude families.

    A visual capture carries no item. The item that uses it names itself with `work_id`.
    `_runs` is the `lineage_runs` answer of a caller that reads once for many captures.
    """
    from harness_core import work

    wid = str(capture["work_id"]) if work_id is None else work_id
    gen = int(capture["contract_gen"]) if generation is None else generation
    rows = (
        history
        if history is not None
        else work.producer_history(config, workspace, wid, gen)
        if wid
        else []
    )
    threads = {str(r["thread_id"]).strip() for r in rows}
    threads.update(cast(list[str], capture.get("author_ids", [])))
    if (
        capture.get("author_model") is None
        or not capture["author_thread"]
        or capture["author_thread"] not in threads
    ):
        # A new capture by a recorded producer can be judged. This one cannot.
        raise HarnessError(
            "work_provenance_incomplete", detail={"family_unknown": "capture"}
        )
    producers = item_producers(rows, _runs, capture=capture)
    if producers.unknown:
        raise HarnessError(
            "work_provenance_incomplete", detail={"family_unknown": producers.unknown}
        )
    return producers


def item_producers(
    rows: Sequence[sqlite3.Row],
    runs: RunModels | None = None,
    *,
    capture: Mapping[str, Any] | None = None,
) -> EvaluationProducers:
    """Who produced the item these rows are about, as the one object every verdict is judged against.

    `rows` are the item's parties (`work.producer_history`). With `capture` its author
    is a producer too. A producer that can be of any family is an answer, not an error:
    `unknown` names it. `runs` is the `lineage_runs` answer of a caller that
    read the host once.
    """
    threads = {str(r["thread_id"]).strip() for r in rows} - {""}
    if capture is not None:
        threads.update(cast(list[str], capture.get("author_ids", [])))
    try:
        notes = [
            *([_capture_note(capture)] if capture is not None else []),
            *_producer_notes(rows),
        ]
    except HarnessError as exc:
        if exc.code != "work_provenance_incomplete":
            raise
        return EvaluationProducers(
            frozenset(threads), frozenset(), {}, unknown="producer"
        )
    if runs is None:
        runs = _read_runs(notes)
    by_role: dict[str, set[str]] = {}
    models: dict[str, str] = {}
    unknown = ""
    for note in notes:
        model, resolved = note.resolve(runs)
        if not resolved:
            unknown = unknown or note.role
            continue
        models.setdefault(note.role, model)
        by_role.setdefault(note.role, set()).update(resolved)
    return EvaluationProducers(
        frozenset(threads),
        frozenset()
        if unknown
        else frozenset(f for group in by_role.values() for f in group),
        {k: ".".join(sorted(v)) for k, v in by_role.items()},
        models.get("capture", ""),
        unknown,
    )


# The way on where a producer can be of any family: the item keeps its producers.
FRESH_ITEM: Final = (
    "start a fresh item from a thread on a recognised host, such as codex or claude"
)


def unknown_producer(role: str) -> str:
    """Who can be of any model family, as a person reads it."""
    who = {
        "owner": "this item's owner",
        "submitter": "whoever handed this item in",
        "capture": "the author of its capture",
    }.get(role, "one of this item's producers")
    return f"nothing recorded for {who} says which vendors' models it can have run on"


def provenance_remedy(error: HarnessError) -> str:
    """What to do about incomplete provenance, by what could not be shown."""
    role = error.detail.get("family_unknown")
    if role == "capture":
        return (
            "This capture does not say enough about who made it: record a new capture and"
            " request a new evaluation."
        )
    if role:
        said = unknown_producer(str(role))
        return f"{said[0].upper()}{said[1:]}: {FRESH_ITEM}."
    return "Start a fresh item with complete producer history."


def _actor_aliases(raw: object) -> frozenset[str]:
    if not isinstance(raw, str) or not raw:
        return frozenset()
    try:
        values = json.loads(raw)
    except ValueError as exc:
        raise HarnessError("review_dispatch_mismatch") from exc
    if not isinstance(values, list) or not all(
        isinstance(v, str) and v.strip() for v in cast(list[Any], values)
    ):
        raise HarnessError("review_dispatch_mismatch")
    return frozenset(cast(list[str], values))


LEGACY_VERDICT: Final = "verdict_recorded_before_independence_checks"
# What to do about a refusal, as a token: error text carries no free prose.
VERDICT_NEXT_STEP: Final[dict[str, str]] = {
    "lineage_unknown": "name_the_model_explicitly_or_record_from_a_thread_the_host_knows",
    "review_dispatch_outdated": "issue_a_new_dispatch_with_this_build",
    "reviewer_run_id_required": "pass_--reviewer-run-id_with_the_id_of_your_own_run",
    "reviewer_run_id_invalid": "the_run_id_is_your_run_not_a_thread_or_the_placeholder",
}


def _lineage_conflict(
    author: frozenset[str] | None, reviewer: frozenset[str] | None
) -> str:
    """Unknown lineage is its own answer. Only known, overlapping families are a self review."""
    if not author or not reviewer:
        return "lineage_unknown"
    return "" if author.isdisjoint(reviewer) else "self_review_rejected"


def _refusal(code: str, **detail: Any) -> HarnessError:
    hint = VERDICT_NEXT_STEP.get(code)
    return HarnessError(code, detail={**detail, **({"hint": hint} if hint else {})})


def _verdict_error(
    dispatch: Mapping[str, Any],
    reviewer_thread: str,
    run_id: str,
    reviewer_ids: frozenset[str],
    producers: EvaluationProducers | None = None,
) -> str:
    """The one independence check, for a code review, a visual review and an evaluation.

    A local assignment binds declarations to each other. It authenticates nobody.
    Whoever only dispatches is excluded by its IDs. A family is excluded because
    of who produced the work: the item's producers, or the author when no item is known.
    """
    issuer = str(dispatch.get("issuer_thread") or "").strip()
    issuer_ids = _actor_aliases(dispatch.get("issuer_ids_json"))
    if not issuer or issuer not in issuer_ids:
        # Issued by a build that did not record who issued it.
        return "review_dispatch_outdated"
    if reviewer_thread not in reviewer_ids:
        return "review_dispatch_mismatch"
    excluded = issuer_ids | {str(dispatch.get("author_thread") or "").strip()}
    excluded -= {""}
    target = resolve_model_families(
        dispatch["target_provider"], model=dispatch["target_model"]
    )
    if not reviewer_ids.isdisjoint(excluded):
        return "self_review_rejected"
    conflict = (
        producers.conflict(reviewer_ids, target)
        if producers is not None
        else _lineage_conflict(
            resolve_model_families(
                dispatch["author_provider"],
                model=str(dispatch.get("author_model") or ""),
            ),
            target,
        )
    )
    if conflict:
        return conflict
    if producers is not None:
        excluded |= producers.threads
    run = run_id.strip()
    if not run:
        return "reviewer_run_id_required"
    if run == "RUN_ID" or run in excluded or run in reviewer_ids:
        return "reviewer_run_id_invalid"
    return ""


def _complete_dispatch(
    conn: sqlite3.Connection,
    dispatch_id: str,
    subject: _ReviewSubject,
    *,
    author_provider: str,
    author_thread: str,
    caller_provider: str,
    caller_thread: str,
    reviewer_provider: str,
    reviewer_model: str,
    reviewer_thread: str,
    reviewer_run_id: str,
    verdict: str,
    now: int,
    producers: EvaluationProducers | None = None,
) -> sqlite3.Row:
    """Consume one assignment inside the transaction that records its outcome."""
    if not dispatch_id:
        raise HarnessError("review_dispatch_required")
    row = conn.execute(
        "SELECT * FROM review_dispatches WHERE dispatch_id = ?", (dispatch_id,)
    ).fetchone()
    detail = {"dispatch_id": dispatch_id}
    if row is None:
        raise HarnessError("review_dispatch_not_found", detail=detail)
    if row["state"] != "dispatched":
        raise HarnessError("review_dispatch_already_used", detail=detail)
    from harness_core import work

    # Nor of a reviewer's. What they reject stays rejected all the same.
    if verdict == "pass" and not all(
        map(work.usable_id, (caller_thread, reviewer_thread))
    ):
        raise HarnessError("review_caller_unidentified", detail=detail)
    if (
        not caller_thread.strip()
        or not same_host(caller_provider, reviewer_provider)
        or not is_independent_reviewer_actor(
            author_provider=row["author_provider"],
            author_model=str(row["author_model"] or "")
            if "author_model" in row.keys()
            else "",
            # An evaluation's author can have saved no model. Its producers' families
            # were read for it, and they are what the reviewer must differ from.
            author_families=sorted(producers.families) if producers else (),
            reviewer_provider=reviewer_provider,
            author_thread=row["author_thread"],
            reviewer_thread=reviewer_thread,
            caller_thread=caller_thread,
            reviewer_model=reviewer_model,
        )
    ):
        raise HarnessError("self_review_rejected", detail=detail)
    if (
        not subject.matches(dict(row))
        or not same_host(row["target_provider"], reviewer_provider)
        or not row["target_model"]
        or row["target_model"] != reviewer_model
        or (author_provider and not same_host(row["author_provider"], author_provider))
        or (author_thread and row["author_thread"] != author_thread)
    ):
        raise HarnessError("review_dispatch_mismatch", detail=detail)
    reviewer_ids = radar.owner_ids(reviewer_thread)
    if subject.kind == "evaluate" and producers is None:
        raise HarnessError("work_provenance_incomplete")
    error = _verdict_error(
        dict(row), reviewer_thread, reviewer_run_id, reviewer_ids, producers
    )
    if error:
        raise _refusal(error, **detail)
    updated = conn.execute(
        """UPDATE review_dispatches SET state='completed', reviewer_provider=?,
               reviewer_model=?, reviewer_thread=?, reviewer_run_id=?, verdict=?, completed_at=?, reviewer_ids_json=?,
               evaluator_identity_source='self_declared'
           WHERE dispatch_id=? AND state='dispatched'""",
        (
            reviewer_provider,
            reviewer_model,
            reviewer_thread,
            reviewer_run_id,
            verdict,
            now,
            json.dumps(sorted(reviewer_ids)),
            dispatch_id,
        ),
    )
    if updated.rowcount != 1:
        raise HarnessError("review_dispatch_already_used", detail=detail)
    return row


def _review_targets(
    workspace: Path, targets: Sequence[str] | None, fingerprint: TreeFingerprint
) -> list[str] | None:
    """The paths a review was given, as they are stored.

    Each is already in the one form the workspace uses for a path, the form an item's
    files are kept in, or is a link by its own name (`paths_given`), so the two compare
    as text. Anything else is refused, not rewritten: an absolute path, one that leaves
    the workspace, one with `.` or `..`.

    They are the paths the reviewed tree was made from: expanded the way a fingerprint
    expands its own, they name the same files. A review therefore records no file,
    of its own repository or another, that the tree it judged does not hold.
    """
    if targets is None:
        return None
    if any(path not in paths_given(workspace, path) for path in targets):
        raise HarnessError(
            "review_targets_invalid",
            detail={"hint": "give_paths_relative_to_the_workspace"},
        )
    given = sorted(set(targets))
    ws = workspace.resolve()
    repos = sorted(radar.discover_repos(ws), key=lambda p: len(p.parts), reverse=True)
    if targets_hash_for(_expand_target_paths(ws, given, repos)) != (
        fingerprint.targets_hash
    ):
        raise HarnessError(
            "review_targets_mismatch",
            detail={"hint": "record_the_paths_the_reviewed_tree_was_made_from"},
        )
    return given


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
    author_thread: str = "",
    reviewer_thread: str = "",
    reviewer_run_id: str = "",
    dispatch_id: str = "",
    require_independent: bool = False,
    targets: Sequence[str] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Record a code review. Unassigned notes retain provider attribution only.

    `targets` are the paths the review was given, relative to the workspace, and they
    are the paths `fingerprint` was made from. A pass counts as the evaluation of an
    item only when they cover the item's files, so a review recorded without them
    evaluates no item.
    """
    ts = int(time.time()) if now is None else now
    verdict = verdict.strip().lower()
    if verdict not in {"pass", "changes_requested", "fail"}:
        raise HarnessError("invalid_review_verdict")
    given = _review_targets(workspace, targets, fingerprint)
    subject = (fingerprint.repo, fingerprint.tree_sha)
    # One that lists no repository is about the one it names.
    trees = fingerprint.repo_trees or dict([subject])
    if tree_subject(trees) != subject:
        raise HarnessError("review_tree_mismatch")
    clean_author = author_provider.strip() or "unknown"
    clean_reviewer = reviewer_provider.strip() or "unknown"
    eff_author_thread = author_thread.strip()
    eff_reviewer_thread = reviewer_thread.strip() or actor.thread_id.strip()
    eff_run_id = reviewer_run_id.strip()
    clean_dispatch = dispatch_id.strip()
    authenticated = False
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        if clean_dispatch or require_independent:
            assignment = _complete_dispatch(
                conn,
                clean_dispatch,
                _ReviewSubject(
                    "review",
                    fingerprint.repo,
                    fingerprint.tree_sha,
                    review_manifest_sha(fingerprint),
                ),
                author_provider=author_provider.strip(),
                author_thread=eff_author_thread,
                caller_provider=actor.provider,
                caller_thread=actor.thread_id,
                reviewer_provider=clean_reviewer,
                reviewer_model=reviewer_model.strip(),
                reviewer_thread=eff_reviewer_thread,
                reviewer_run_id=eff_run_id,
                verdict=verdict,
                now=ts,
            )
            clean_author = assignment["author_provider"]
            eff_author_thread = assignment["author_thread"]
            authenticated = True
        cross = authenticated
        seed = (
            f"rev:{fingerprint.repo}:{fingerprint.tree_sha}:{clean_author}:"
            f"{clean_reviewer}:{clean_dispatch}:{ts}:{secrets.token_hex(4)}"
        )
        review_id = "rev-" + _sha256_bytes(seed.encode("utf-8"))[:16]
        conn.execute(
            """INSERT INTO review_receipts(
                 review_id, repo, tree_sha, targets_hash, author_provider,
                 reviewer_provider, reviewer_model, cross_provider,
                 verdict, summary, thread_id, created_at,
                 author_thread, reviewer_thread, reviewer_run_id, dispatch_id, authenticated,
                 targets_json, by_repository
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (
                review_id,
                fingerprint.repo,
                fingerprint.tree_sha,
                fingerprint.targets_hash,
                clean_author,
                clean_reviewer,
                reviewer_model.strip(),
                1 if cross else 0,
                verdict,
                " ".join(summary.split())[:300],
                actor.thread_id,
                ts,
                eff_author_thread,
                eff_reviewer_thread,
                eff_run_id,
                clean_dispatch,
                1 if authenticated else 0,
                None if given is None else json.dumps(given, separators=(",", ":")),
            ),
        )
        conn.execute(
            """INSERT INTO review_trees(
                 review_id, repo, tree_sha, verdict, cross_provider, created_at)
               SELECT ?, json_extract(value,'$[0]'), json_extract(value,'$[1]'), ?, ?, ?
                 FROM json_each(?)""",
            (
                review_id,
                verdict,
                1 if cross else 0,
                ts,
                json.dumps(sorted(trees.items())),
            ),
        )
    return {
        "review_id": review_id,
        "repo": fingerprint.repo,
        "tree_sha": fingerprint.tree_sha,
        "targets_hash": fingerprint.targets_hash,
        "targets": given,
        "author_provider": clean_author,
        "author_thread": eff_author_thread,
        "reviewer_provider": clean_reviewer,
        "reviewer_model": reviewer_model.strip(),
        "reviewer_thread": eff_reviewer_thread,
        "reviewer_run_id": eff_run_id,
        "dispatch_id": clean_dispatch,
        "cross_provider": cross,
        "authenticated": authenticated,
        "verdict": verdict,
        "summary": " ".join(summary.split())[:300],
        "thread_id": actor.thread_id,
        "created_at": ts,
    }


def _by_repository(conn: sqlite3.Connection) -> bool:
    """Whether this store keeps the repositories of a review one by one. An older one does not."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_trees'"
        ).fetchone()
        is not None
    )


def latest_review_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    tree_sha: str,
    producers: EvaluationProducers | None = None,
) -> dict[str, Any] | None:
    """The most recent review of this tree, given alone or with other repositories.

    `producers` are those of the item the tree is landed for: a review by one of them, or
    by their model family, is then no independent one.
    """
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        found = """SELECT * FROM (SELECT rowid AS n, * FROM review_receipts
                     WHERE repo=?1 AND tree_sha=?2
                     ORDER BY created_at DESC, rowid DESC LIMIT 1)"""
        try:
            if _by_repository(conn):
                found = f"""SELECT * FROM ({found} UNION ALL
                    SELECT * FROM (SELECT r.rowid AS n, r.* FROM review_trees x
                      JOIN review_receipts r ON r.review_id=x.review_id
                     WHERE x.repo=?1 AND x.tree_sha=?2 ORDER BY x.seq DESC LIMIT 1))
                    ORDER BY created_at DESC, n DESC LIMIT 1"""
            row = conn.execute(found, (repo, tree_sha)).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        keys = set(row.keys())
        problem = ""
        if "authenticated" in keys and row["authenticated"]:
            try:
                assignment = conn.execute(
                    "SELECT * FROM review_dispatches WHERE dispatch_id=?",
                    (row["dispatch_id"],),
                ).fetchone()
            except sqlite3.Error:
                assignment = None
            issued = dict(assignment) if assignment else None
            problem = _assignment_problem(
                issued, {key: row[key] for key in keys}, producers
            )
            if (
                issued
                and not problem
                and (
                    issued["kind"] != "review"
                    or issued["verdict"] != row["verdict"]
                    or (issued["repo"], issued["tree_sha"])
                    != (row["repo"], row["tree_sha"])
                )
            ):
                problem = "review_dispatch_mismatch"
        return {
            "review_id": str(row["review_id"]),
            "repo": str(row["repo"]),
            "tree_sha": str(row["tree_sha"]),
            "targets_hash": str(row["targets_hash"]),
            "author_provider": str(row["author_provider"]),
            "author_thread": str(row["author_thread"])
            if "author_thread" in keys
            else "",
            "reviewer_provider": str(row["reviewer_provider"]),
            "reviewer_model": str(row["reviewer_model"]),
            "reviewer_thread": str(row["reviewer_thread"])
            if "reviewer_thread" in keys
            else "",
            "reviewer_run_id": str(row["reviewer_run_id"])
            if "reviewer_run_id" in keys
            else "",
            "dispatch_id": str(row["dispatch_id"]) if "dispatch_id" in keys else "",
            # Derived on every read: the stored bits say only what was recorded.
            "cross_provider": bool(row["cross_provider"]) and not problem,
            "authenticated": bool(row["authenticated"]) and not problem
            if "authenticated" in keys
            else False,
            "independence_problem": problem,
            "verdict": str(row["verdict"]),
            "summary": str(row["summary"]),
            "thread_id": str(row["thread_id"]),
            "created_at": int(row["created_at"]),
        }


def review_standing_note(review: Mapping[str, Any]) -> str:
    """Why the latest code review on a tree is not an independent one, with the next step."""
    problem = str(review.get("independence_problem") or "")
    if problem == LEGACY_VERDICT:
        why = "was recorded before independence checks"
    elif problem in ("self_review_rejected", "lineage_unknown"):
        why = f"cannot be shown to be independent of this work ({problem})"
    elif problem:
        why = f"no longer matches its assignment ({problem})"
    elif same_host(review["reviewer_provider"], review["author_provider"]):
        return (
            f"Review {review['review_id']} came from the same provider "
            f"({review['reviewer_provider']}) as the author ({review['author_provider']}); "
            "request an opposite-provider review via `harness consult`."
        )
    else:
        why = "is a note that was not recorded against an assignment"
    return f"Review {review['review_id']} {why}: request a new review via `harness consult`."


def create_review_dispatch(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    repo: str,
    tree_sha: str,
    author_provider: str,
    author_model: str = "",
    target_provider: str,
    target_model: str = "",
    kind: str = "review",
    receipt_id: str = "",
    work_id: str = "",
    contract_gen: int = 0,
    manifest_sha: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Persist an immutable evaluator/reviewer dispatch record before delegating review."""
    ts = int(time.time()) if now is None else now
    clean_author = author_provider.strip() or "unknown"
    clean_target = target_provider.strip() or "unknown"
    kind = kind.strip()
    receipt_id = receipt_id.strip()
    if (
        kind not in {"review", "visual", "evaluate"}
        or not repo.strip()
        or not tree_sha.strip()
        or not manifest_sha.strip()
        or not actor.thread_id.strip()
        or not target_model.strip()
        or (kind == "review") != (not receipt_id)
        or (kind != "evaluate" and (work_id.strip() or contract_gen))
    ):
        raise HarnessError("review_dispatch_incomplete")
    from harness_core import work

    # Whether the reviewer is somebody else could not be told of an ID nobody can read.
    actor = work.identified(actor)
    target_families = resolve_model_families(clean_target, model=target_model)
    if kind != "evaluate":
        # The caller is the author and declares its own host. Its family is what its
        # decision found for this run: a flag, the environment or the host's record.
        conflict = _lineage_conflict(
            resolve_model_families(clean_author, model=author_model), target_families
        )
        if conflict == "lineage_unknown" or not is_known_provider(actor.provider):
            raise _refusal("lineage_unknown")
        if conflict or not same_host(actor.provider, clean_author):
            raise HarnessError("self_review_rejected")
    # Whoever dispatches an evaluation is excluded by its IDs, on any host. The
    # families excluded are those of the capture's author and the item's producers.
    issuer_model = author_model.strip()
    author_thread = actor.thread_id
    issuer_ids = radar.actor_ids(actor)
    capture = None
    if kind == "evaluate":
        capture = latest_walkthrough_receipt(
            config, workspace, walkthrough_id=receipt_id
        )
        subject = _ReviewSubject(
            kind,
            repo.strip(),
            tree_sha.strip(),
            manifest_sha.strip(),
            receipt_id,
            work_id.strip(),
            int(contract_gen),
        )
        if (
            not capture
            or _ReviewSubject.capture(capture) != subject
            or capture["state"] != "captured"
            or not capture["ok"]
            or capture["review_verdict"] != "pending"
        ):
            raise HarnessError("review_dispatch_mismatch")
        conflict = _lineage_conflict(
            evaluation_producers(config, workspace, capture).families, target_families
        )
        if conflict:
            raise _refusal(conflict)
        clean_author = capture["author_provider"]
        author_thread = capture["author_thread"]
        author_model = str(capture.get("author_model") or "")
        if not author_thread:
            raise HarnessError("self_review_rejected")
    seed = (
        f"disp:{kind}:{repo}:{tree_sha}:{work_id}:{contract_gen}:"
        f"{manifest_sha}:{clean_author}:{clean_target}:{ts}:{secrets.token_hex(4)}"
    )
    dispatch_id = "disp-" + _sha256_bytes(seed.encode("utf-8"))[:16]
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        if capture:
            current = conn.execute(
                "SELECT * FROM walkthrough_receipts WHERE walkthrough_id=?",
                (receipt_id,),
            ).fetchone()
            if current is None or _row_to_walkthrough_receipt(current) != capture:
                raise HarnessError("review_receipt_changed")
        elif kind == "visual":
            # The issuer may use another co-present ID. Keep the receipt's
            # original author for exact matching after the issuer exits.
            visual = conn.execute(
                """SELECT author_thread, author_provider, author_ids_json, state, ok, review_verdict
                   FROM visual_receipts WHERE visual_id=?""",
                (receipt_id,),
            ).fetchone()
            if (
                visual is None
                or visual["author_thread"] not in issuer_ids
                or not same_host(visual["author_provider"], clean_author)
                or visual["state"] != "captured"
                or not visual["ok"]
                or visual["review_verdict"] != "pending"
            ):
                raise HarnessError("review_dispatch_mismatch")
            author_thread = visual["author_thread"]
            issuer_ids = issuer_ids | _actor_aliases(visual["author_ids_json"])
        # Bound cleanup even if a workspace has accumulated a long dispatch history.
        conn.execute(
            """DELETE FROM review_dispatches WHERE rowid IN (
                 SELECT rowid FROM review_dispatches WHERE created_at < ?
                   AND NOT EXISTS (SELECT 1 FROM capture_verdicts v
                                    WHERE v.dispatch_id=review_dispatches.dispatch_id)
                 ORDER BY created_at LIMIT ?)""",
            (ts - RETENTION_DAYS * 86_400, _PRUNE_STRIDE),
        )
        conn.execute(
            """INSERT INTO review_dispatches(
                 dispatch_id, kind, receipt_id, work_id, contract_gen, repo, tree_sha,
                 manifest_sha, author_provider, author_model, author_thread,
                 issuer_thread, issuer_provider, issuer_model, issuer_ids_json, target_provider, target_model, state, created_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'dispatched', ?)""",
            (
                dispatch_id,
                kind,
                receipt_id,
                work_id.strip(),
                int(contract_gen),
                repo.strip(),
                tree_sha.strip(),
                manifest_sha.strip(),
                clean_author,
                author_model.strip(),
                author_thread,
                actor.thread_id,
                actor.provider,
                issuer_model,
                json.dumps(sorted(issuer_ids)),
                clean_target,
                target_model.strip(),
                ts,
            ),
        )
    return {
        "dispatch_id": dispatch_id,
        "kind": kind,
        "receipt_id": receipt_id,
        "work_id": work_id.strip(),
        "contract_gen": int(contract_gen),
        "repo": repo.strip(),
        "tree_sha": tree_sha.strip(),
        "manifest_sha": manifest_sha.strip(),
        "author_provider": clean_author,
        "author_model": author_model.strip(),
        "author_thread": author_thread,
        "issuer_thread": actor.thread_id,
        "issuer_provider": actor.provider,
        "issuer_model": issuer_model,
        "target_provider": clean_target,
        "target_model": target_model.strip(),
        "state": "dispatched",
        "created_at": ts,
    }


def get_review_dispatch(
    config: paths.HarnessPaths,
    workspace: Path,
    dispatch_id: str,
) -> dict[str, Any] | None:
    if not dispatch_id.strip():
        return None
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT * FROM review_dispatches WHERE dispatch_id = ?",
                (dispatch_id.strip(),),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        return {k: row[k] for k in row.keys()}


# harness: commands-about run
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
        status = step.get("status", "failed")
        problem = {
            "timeout": "stopped after the progress deadline",
            "unverified": "could not be verified",
            "unavailable_runner": "could not start",
        }.get(status, "failed")
        current = step.get("active_file") or step.get("phase")
        where = f" ({current})" if current else ""
        items.append(
            {
                "category": "verify",
                "rule": f"verify.{step.get('name', 'step')}",
                "path": str(step.get("repo", "")),
                "line": 1,
                "message": f"Verification step '{step.get('name', 'step')}' {problem} in {step.get('repo', '')}{where}.",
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


def walkthrough_proof_dir(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "walkthrough-proof" / radar.workspace_id(workspace)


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
    keys = set(row.keys())
    return {
        **_source_fields(row),
        **_host_showed(row),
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
        "state": str(row["state"])
        if "state" in keys
        else ("captured" if row["ok"] else "failed"),
        "manifest_sha": str(row["manifest_sha"]) if "manifest_sha" in keys else "",
        "review_verdict": str(row["review_verdict"]),
        "author_provider": str(row["author_provider"]),
        "author_thread": str(row["author_thread"])
        if "author_thread" in keys
        else str(row["thread_id"]),
        "reviewer_provider": str(row["reviewer_provider"]),
        "reviewer_model": str(row["reviewer_model"]),
        "reviewer_thread": str(row["reviewer_thread"])
        if "reviewer_thread" in keys
        else "",
        "reviewer_run_id": str(row["reviewer_run_id"])
        if "reviewer_run_id" in keys
        else "",
        "dispatch_id": str(row["dispatch_id"]) if "dispatch_id" in keys else "",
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


def verify_file_descriptor_safe(
    raw_path: str,
    expected_sha: str,
    *,
    check_png: bool = False,
    expected_viewport: str = "",
) -> tuple[bool, str, tuple[int, int]]:
    """Descriptor-relative TOCTOU-safe artifact verifier (modeled on `ux/evaluate.py:artifacts`).

    Opens parent directory and file with `O_NOFOLLOW`, checks regular file, single hard link
    (`st_nlink == 1`), current-user ownership (`st_uid == os.getuid()`), non-zero size, exact
    SHA-256 digest, and optional RFC-2083 PNG + viewport dimension match.
    """
    p = Path(raw_path)
    if not p.name or p.name in (".", "..") or "/" in p.name or "\\" in p.name:
        return (False, f"Invalid artifact filename: {raw_path}", (0, 0))
    parent = p.parent
    dir_fd = -1
    file_fd = -1
    try:
        dir_fd = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        d_stat = os.fstat(dir_fd)
        if not stat.S_ISDIR(d_stat.st_mode):
            return (False, f"Artifact parent is not a directory: {raw_path}", (0, 0))
        if hasattr(os, "getuid") and d_stat.st_uid != os.getuid():
            return (
                False,
                f"Artifact parent directory ownership mismatch: {raw_path}",
                (0, 0),
            )
        file_fd = os.open(
            p.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
        f_stat = os.fstat(file_fd)
        if not stat.S_ISREG(f_stat.st_mode) or f_stat.st_size <= 0:
            return (
                False,
                f"Artifact missing or non-regular/empty file: {raw_path}",
                (0, 0),
            )
        if f_stat.st_nlink != 1:
            return (
                False,
                f"Artifact has unexpected hard-link count ({f_stat.st_nlink}): {raw_path}",
                (0, 0),
            )
        if hasattr(os, "getuid") and f_stat.st_uid != os.getuid():
            return (False, f"Artifact file ownership mismatch: {raw_path}", (0, 0))
        if f_stat.st_size > 64 * 1024 * 1024:
            return (
                False,
                f"Artifact exceeds 64 MiB safety ceiling: {raw_path}",
                (0, 0),
            )
        with os.fdopen(file_fd, "rb") as stream:
            file_fd = -1
            data = stream.read()
    except OSError:
        return (False, f"Artifact missing, symlink, or unreadable: {raw_path}", (0, 0))
    finally:
        if file_fd >= 0:
            try:
                os.close(file_fd)
            except OSError:
                pass
        if dir_fd >= 0:
            try:
                os.close(dir_fd)
            except OSError:
                pass

    actual_sha = hashlib.sha256(data).hexdigest()
    sha_ok = actual_sha == expected_sha.strip().lower()
    if check_png:
        valid_png, w, h = is_valid_png_bytes(data)
        if not valid_png:
            suffix = "" if sha_ok else " (and digest mismatch)"
            return (
                False,
                f"Artifact is not a valid decodable PNG ({w}x{h}){suffix}: {raw_path}",
                (0, 0),
            )
        if not sha_ok:
            return (
                False,
                f"Artifact digest mismatch (tampered/modified): {raw_path}",
                (w, h),
            )
        if expected_viewport and not _fold_dims_match_viewport(w, h, expected_viewport):
            return (
                False,
                f"Screenshot dimensions {w}x{h} do not match viewport {expected_viewport}: {raw_path}",
                (w, h),
            )
        return (True, "", (w, h))
    if not sha_ok:
        return (
            False,
            f"Artifact digest mismatch (tampered/modified): {raw_path}",
            (0, 0),
        )
    return (True, "", (0, 0))


def verify_capture_artifacts_on_disk(
    captures: Sequence[Mapping[str, Any]],
) -> tuple[bool, list[str]]:
    """Verify every recorded PNG exists on disk (descriptor-relative), is decodable, matches SHA256, and matches viewport dims."""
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
            eff_vp = ""
            if kind in ("fold", "spec"):
                if cap_vp and shot_vp and shot_vp != cap_vp:
                    errors.append(
                        f"Conflicting viewport metadata on {kind} screenshot "
                        f"(capture={cap_vp}, artifact={shot_vp}): {raw_path}"
                    )
                    continue
                eff_vp = cap_vp or shot_vp
            ok_file, err_msg, _dims = verify_file_descriptor_safe(
                raw_path,
                expected_sha,
                check_png=True,
                expected_viewport=eff_vp,
            )
            if not ok_file:
                errors.append(err_msg)
                continue
            artifact_count += 1
    if artifact_count == 0 and not errors:
        errors.append("Visual receipt contains zero verified screenshot artifacts.")
    return (len(errors) == 0, errors)


def _active_protected_receipt_ids(
    config: paths.HarnessPaths, workspace: Path
) -> set[str]:
    """Read receipt IDs referenced by active work contracts so retention never evicts required evidence."""
    work_db = config.state / "work" / (radar.workspace_id(workspace) + ".sqlite3")
    if not work_db.is_file():
        return set()
    try:
        conn = files.open_sqlite(work_db, timeout=0.5)
    except sqlite3.Error as exc:
        raise HarnessError("receipt_protection_unknown", paths=[work_db]) from exc
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        protected: set[str] = set()
        if "proof_attempts" in tables and "work_items" in tables:
            rows = conn.execute(
                """SELECT DISTINCT pa.evidence_ref
                   FROM proof_attempts pa
                   JOIN work_items wi ON wi.id = pa.work_id
                   WHERE wi.status NOT IN ('done', 'landed', 'closed_unverified')
                     AND pa.evidence_ref != ''"""
            ).fetchall()
            protected.update(str(r[0]) for r in rows if r[0])
        return protected
    except sqlite3.Error as exc:
        raise HarnessError("receipt_protection_unknown", paths=[work_db]) from exc
    finally:
        conn.close()


def _delete_captures(conn: sqlite3.Connection, kind: str, stale: Iterable[str]) -> None:
    """The store keeps verdicts independently of these rows, including for older callers."""
    v = _VERDICT_TABLES[kind]
    conn.execute(
        f"DELETE FROM {v.table} WHERE {v.key} IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(stale)),),
    )


def _prune_visual_receipts(
    conn: sqlite3.Connection,
    config: paths.HarnessPaths,
    workspace: Path,
    now: int,
) -> None:
    protected = _active_protected_receipt_ids(config, workspace)
    cutoff = now - RETENTION_DAYS * 86400
    expired_rows = conn.execute(
        "SELECT visual_id FROM visual_receipts WHERE created_at < ? AND state != 'started'",
        (cutoff,),
    ).fetchall()
    overflow_rows = conn.execute(
        """SELECT visual_id FROM (
             SELECT visual_id,
                    ROW_NUMBER() OVER (PARTITION BY repo ORDER BY created_at DESC, rowid DESC) AS rn
             FROM visual_receipts
             WHERE state != 'started'
           ) WHERE rn > ?""",
        (MAX_VISUAL_RECEIPTS,),
    ).fetchall()
    stale_ids = (
        {str(r["visual_id"]) for r in expired_rows}
        | {str(r["visual_id"]) for r in overflow_rows}
    ) - protected
    if stale_ids:
        _remove_artifacts(
            config, visual_proof_dir(config, workspace), stale_ids, "vis-"
        )
        _delete_captures(conn, "visual", stale_ids)


def _compute_visual_manifest_sha(
    *,
    repo: str,
    tree_sha: str,
    base_url: str,
    routes: Sequence[str],
    captures: Sequence[Mapping[str, Any]],
) -> str:
    payload = {
        "repo": repo,
        "tree_sha": tree_sha,
        "base_url": base_url,
        "routes": list(routes),
        "captures": [
            {
                "route": str(c.get("route", "")),
                "viewport": str(c.get("viewport", "")),
                "ok": bool(c.get("ok")),
                "requested_url": str(c.get("requested_url", "")),
                "final_url": str(c.get("final_url", "")),
                "query_bypass": bool(c.get("query_bypass", False)),
                "shots": [
                    {
                        "kind": str(s.get("kind", "")),
                        "sha256": str(s.get("sha256", "")),
                    }
                    for s in cast(list[dict[str, Any]], c.get("screenshots", []))
                ],
            }
            for c in captures
        ],
    }
    return _sha256_bytes(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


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
    state: str = "",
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
    eff_state = state.strip().lower()
    if not eff_state:
        eff_state = (
            "started" if (not ok and not captures) else ("captured" if ok else "failed")
        )
    manifest = (
        _compute_visual_manifest_sha(
            repo=fingerprint.repo,
            tree_sha=fingerprint.tree_sha,
            base_url=base_url.strip(),
            routes=norm_routes,
            captures=captures,
        )
        if captures
        else ""
    )
    eff_author = author_provider.strip() or actor.provider or "unknown"
    model, author_ids = _source_actor(actor)
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        # Strict INSERT for new attempts: preserves immutable original `rowid` & `created_at`
        # ordering; finalization must call `finalize_visual_receipt` (conditional UPDATE-only).
        conn.execute(
            """INSERT INTO visual_receipts(author_model, author_ids_json,
                 visual_id, repo, tree_sha, targets_hash, policy_hash,
                 base_url, routes_json, captures_json, spec_refs_json,
                 ok, state, manifest_sha, review_verdict, author_provider,
                 author_thread, reviewer_provider, reviewer_model,
                 reviewer_thread, reviewer_run_id, dispatch_id,
                 cross_provider, review_summary, thread_id, created_at, updated_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, '', '', '', '', '', 0, '', ?, ?, ?)""",
            (
                model,
                author_ids,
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
                eff_state,
                manifest,
                eff_author,
                actor.thread_id,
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
    """Conditionally finalize a `started` visual receipt in-place without altering `rowid` or `created_at`.

    Strictly enforces `state = 'started'`: a rejected (`review_verdict='fail'`) or already-finalized
    receipt can NEVER be re-finalized back to `pending`! Raises `visual_receipt_not_found` if evicted
    or `visual_receipt_already_finalized` if already transitioned out of `started`.
    """
    ts = int(time.time()) if now is None else now
    vid = visual_id.strip()
    new_state = "captured" if ok else "failed"
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        existing = conn.execute(
            "SELECT * FROM visual_receipts WHERE visual_id = ?", (vid,)
        ).fetchone()
        if existing is None:
            raise HarnessError("visual_receipt_not_found", detail={"visual_id": vid})
        cur_state = (
            str(existing["state"])
            if "state" in existing.keys()
            else ("captured" if existing["ok"] else "failed")
        )
        if cur_state != "started":
            raise HarnessError(
                "visual_receipt_already_finalized",
                detail={
                    "visual_id": vid,
                    "state": cur_state,
                    "review_verdict": str(existing["review_verdict"]),
                },
            )
        manifest = _compute_visual_manifest_sha(
            repo=str(existing["repo"]),
            tree_sha=str(existing["tree_sha"]),
            base_url=str(existing["base_url"]),
            routes=cast(list[str], json.loads(str(existing["routes_json"]))),
            captures=captures,
        )
        if spec_refs is not None:
            cur = conn.execute(
                """UPDATE visual_receipts
                   SET captures_json = ?, spec_refs_json = ?, ok = ?,
                       state = ?, manifest_sha = ?,
                       review_verdict = 'pending', reviewer_provider = '',
                       reviewer_model = '', reviewer_thread = '',
                       reviewer_run_id = '', dispatch_id = '',
                       cross_provider = 0, review_summary = '', updated_at = ?
                   WHERE visual_id = ? AND state = 'started'""",
                (
                    json.dumps(list(captures), separators=(",", ":")),
                    json.dumps(list(spec_refs), separators=(",", ":")),
                    1 if ok else 0,
                    new_state,
                    manifest,
                    ts,
                    vid,
                ),
            )
        else:
            cur = conn.execute(
                """UPDATE visual_receipts
                   SET captures_json = ?, ok = ?, state = ?, manifest_sha = ?,
                       review_verdict = 'pending', reviewer_provider = '',
                       reviewer_model = '', reviewer_thread = '',
                       reviewer_run_id = '', dispatch_id = '',
                       cross_provider = 0, review_summary = '', updated_at = ?
                   WHERE visual_id = ? AND state = 'started'""",
                (
                    json.dumps(list(captures), separators=(",", ":")),
                    1 if ok else 0,
                    new_state,
                    manifest,
                    ts,
                    vid,
                ),
            )
        if cur.rowcount == 0:
            raise HarnessError(
                "visual_receipt_already_finalized", detail={"visual_id": vid}
            )
        row = conn.execute(
            "SELECT * FROM visual_receipts WHERE visual_id = ?", (vid,)
        ).fetchone()
        assert row is not None
        return _row_to_visual_receipt(row)


def _visual_manifest_matches(rec: Mapping[str, Any]) -> bool:
    return rec["manifest_sha"] == _compute_visual_manifest_sha(
        repo=rec["repo"],
        tree_sha=rec["tree_sha"],
        base_url=rec["base_url"],
        routes=rec["routes"],
        captures=rec["captures"],
    )


_REVIEWER_FIELDS: Final = (
    "reviewer_thread",
    "reviewer_provider",
    "reviewer_model",
    "reviewer_run_id",
)


def _assignment_problem(
    dispatch: Mapping[str, Any] | None,
    rec: Mapping[str, Any],
    producers: EvaluationProducers | None,
) -> str:
    """Checks shared by every kind when a recorded verdict is used."""
    if not dispatch:
        return "review_dispatch_required"
    if dispatch.get("evaluator_identity_source") != "self_declared":
        return LEGACY_VERDICT
    if dispatch["state"] != "completed" or any(
        dispatch[key] != rec[key] for key in _REVIEWER_FIELDS
    ):
        return "review_dispatch_mismatch"
    try:
        return _verdict_error(
            dispatch,
            rec["reviewer_thread"],
            rec["reviewer_run_id"],
            _actor_aliases(dispatch.get("reviewer_ids_json")),
            producers,
        )
    except HarnessError as exc:
        return exc.code


def _verdict_problem(
    rec: Mapping[str, Any],
    dispatch: Mapping[str, Any] | None,
    producers: EvaluationProducers | None = None,
) -> str:
    """Why a capture's recorded pass does not count now. Empty when it does."""
    if not rec["cross_provider"] or rec["review_verdict"] != "pass":
        return "review_dispatch_required"
    subject = _ReviewSubject.capture(rec)
    if subject.kind == "evaluate" and dispatch:
        if rec.get("evaluator_identity_source") != "self_declared":
            return LEGACY_VERDICT
        if producers is None or dispatch.get("author_model") != rec.get("author_model"):
            return "work_provenance_incomplete"
    problem = _assignment_problem(dispatch, rec, producers)
    if problem or not dispatch:
        return problem
    if not (
        subject.matches(dispatch)
        and dispatch["verdict"] == "pass"
        and dispatch["author_thread"] == (rec["author_thread"] or rec["thread_id"])
        and same_host(dispatch["author_provider"], rec["author_provider"])
        and same_host(dispatch["target_provider"], rec["reviewer_provider"])
        and dispatch["target_model"] == rec["reviewer_model"]
        and is_independent_reviewer_actor(
            author_provider=rec["author_provider"],
            author_model=str(dispatch.get("author_model", "")),
            author_families=sorted(producers.families) if producers else (),
            reviewer_provider=rec["reviewer_provider"],
            reviewer_model=rec["reviewer_model"],
            author_thread=dispatch["author_thread"],
            reviewer_thread=rec["reviewer_thread"],
        )
    ):
        return "review_dispatch_mismatch"
    return ""


def _problem_note(problem: str, what: str) -> str:
    """The code of a verdict that does not count, and the next step where there is one."""
    if problem == LEGACY_VERDICT:
        return f"{problem}: request a new {what} of a fresh capture"
    if problem == "lineage_unknown":
        return f"{problem}: a model family could not be established, name the model explicitly and request a new {what}"
    return problem


def _review_matches_capture(
    rec: Mapping[str, Any],
    dispatch: Mapping[str, Any] | None,
    producers: EvaluationProducers | None = None,
) -> bool:
    """Check the persisted assignment again at the point of use."""
    return not _verdict_problem(rec, dispatch, producers)


def _record_capture_review(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    walkthrough: bool,
    receipt_id: str,
    verdict: str,
    reviewer_provider: str,
    reviewer_model: str,
    author_provider: str,
    reviewer_thread: str,
    reviewer_run_id: str,
    caller_thread: str,
    caller_provider: str,
    dispatch_id: str,
    summary: str,
    require_independent: bool,
    now: int | None,
) -> dict[str, Any]:
    kind = "walkthrough" if walkthrough else "visual"
    key = f"{kind}_id"
    receipt_id = receipt_id.strip()
    detail = {key: receipt_id}
    verdict = verdict.strip().lower()
    if verdict not in ("pass", "fail"):
        raise HarnessError(f"invalid_{kind}_verdict", detail={"verdict": verdict})
    if not receipt_id:
        raise HarnessError(f"{kind}_receipt_not_found", detail=detail)
    ts = int(time.time()) if now is None else now
    reviewer_provider = reviewer_provider.strip() or "unknown"
    reviewer_model = reviewer_model.strip()
    reviewer_thread = reviewer_thread.strip() or caller_thread.strip()
    reviewer_run_id = reviewer_run_id.strip()
    dispatch_id = dispatch_id.strip()
    # Read and hash PNGs without holding the SQLite writer lock. Recheck the
    # snapshot inside the transaction before committing either change.
    rec = (
        latest_walkthrough_receipt(config, workspace, walkthrough_id=receipt_id)
        if walkthrough
        else latest_visual_receipt(config, workspace, visual_id=receipt_id)
    )
    if rec is None:
        raise HarnessError(f"{kind}_receipt_not_found", detail=detail)
    if walkthrough and verdict == "fail":
        if require_independent and not dispatch_id:
            raise HarnessError("review_dispatch_required", detail=detail)
        if not require_independent and dispatch_id:
            raise HarnessError("review_dispatch_conflict", detail=detail)
    if verdict == "pass":
        if rec["state"] == "captured" and rec["review_verdict"] == "fail":
            raise HarnessError(
                "review_shopping_rejected",
                detail={
                    **detail,
                    "hint": "A rejected capture cannot be overridden to pass; fix the defect and record a fresh capture.",
                },
            )
        if (
            rec["state"] != "captured"
            or not rec["ok"]
            or not rec["steps" if walkthrough else "captures"]
        ):
            raise HarnessError(f"{kind}_receipt_incomplete", detail=detail)
        if walkthrough:
            if any(not a.get("ok") for a in rec["assertions"]):
                raise HarnessError("walkthrough_assertions_failed", detail=detail)
            valid, errors = verify_walkthrough_artifacts_on_disk(rec)
        else:
            valid, errors = verify_capture_artifacts_on_disk(rec["captures"])
            if rec["manifest_sha"] and not _visual_manifest_matches(rec):
                valid = False
                errors.append("Visual manifest digest mismatch.")
        if not valid:
            raise HarnessError(
                f"{kind}_receipt_incomplete", detail={**detail, "errors": errors[:3]}
            )
        if require_independent and not dispatch_id:
            raise HarnessError("review_dispatch_required", detail=detail)
        if walkthrough and not require_independent and dispatch_id:
            raise HarnessError("review_dispatch_conflict", detail=detail)
        if not dispatch_id and rec["dispatch_id"]:
            raise HarnessError("review_dispatch_required", detail=detail)
    if author_provider.strip() and not same_host(
        author_provider, rec["author_provider"]
    ):
        raise HarnessError("review_author_mismatch", detail=detail)
    decode = _row_to_walkthrough_receipt if walkthrough else _row_to_visual_receipt
    select = f"SELECT * FROM {kind}_receipts WHERE {key} = ?"
    # Read the item's producers and the host's run record before this store is locked.
    producers = (
        evaluation_producers(config, workspace, rec)
        if walkthrough and dispatch_id
        else None
    )
    shown: str | None = None
    if dispatch_id and rec["author_model"] is not None:
        note = _capture_note(rec)
        if note.read():
            model = (
                producers.capture_model
                if producers
                else note.resolve(_read_runs([note]))[0]
            )
            # Without a run that proves one, the answer is what the capture saved.
            shown = model if model != note.model else ""
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        if dispatch_id:
            _complete_dispatch(
                conn,
                dispatch_id,
                _ReviewSubject.capture(rec),
                producers=producers,
                author_provider=rec["author_provider"],
                author_thread=rec["author_thread"] or rec["thread_id"],
                caller_provider=caller_provider,
                caller_thread=caller_thread,
                reviewer_provider=reviewer_provider,
                reviewer_model=reviewer_model,
                reviewer_thread=reviewer_thread,
                reviewer_run_id=reviewer_run_id,
                verdict=verdict,
                now=ts,
            )
        current = conn.execute(select, (receipt_id,)).fetchone()
        if current is None or decode(current) != rec:
            raise HarnessError("review_receipt_changed", detail=detail)
        # A capture takes one verdict. A different conclusion needs a fresh capture.
        if rec["review_verdict"] != "pending":
            raise HarnessError("review_dispatch_already_used", detail=detail)
        if walkthrough:
            conn.execute(
                "UPDATE walkthrough_receipts SET evaluator_identity_source='self_declared' WHERE walkthrough_id=?",
                (receipt_id,),
            )
        conn.execute(
            f"""UPDATE {kind}_receipts
                SET review_verdict=?, reviewer_provider=?, reviewer_model=?,
                    reviewer_thread=?, reviewer_run_id=?, dispatch_id=?,
                    cross_provider=?, review_summary=?, updated_at=?,
                    host_model=?, host_model_at=?
                WHERE {key}=?""",
            (
                verdict,
                reviewer_provider,
                reviewer_model,
                reviewer_thread,
                reviewer_run_id,
                dispatch_id,
                int(bool(dispatch_id)),
                " ".join(summary.split())[:400],
                ts,
                shown,
                None if shown is None else ts,
                receipt_id,
            ),
        )
        if not conn.execute(
            """SELECT 1 FROM capture_verdicts
               WHERE kind=? AND receipt_id=? AND review_verdict=?""",
            ("evaluate" if walkthrough else "visual", receipt_id, verdict),
        ).fetchone():
            raise HarnessError("review_verdict_not_recorded", detail=detail)
        return decode(conn.execute(select, (receipt_id,)).fetchone())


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
    reviewer_thread: str = "",
    reviewer_run_id: str = "",
    caller_thread: str = "",
    caller_provider: str = "",
    dispatch_id: str = "",
    require_independent: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Record a visual verdict. Only a scoped dispatch can prove independence."""
    return _record_capture_review(
        config,
        workspace,
        walkthrough=False,
        receipt_id=visual_id,
        verdict=verdict,
        reviewer_provider=reviewer_provider,
        reviewer_model=reviewer_model,
        author_provider=author_provider,
        reviewer_thread=reviewer_thread,
        reviewer_run_id=reviewer_run_id,
        caller_thread=caller_thread,
        caller_provider=caller_provider,
        dispatch_id=dispatch_id,
        summary=summary,
        require_independent=require_independent,
        now=now,
    )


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


def dynamic_template_matches(template: str, concrete: str) -> bool:
    """True if concrete path `concrete` matches a Next.js dynamic route template like `/orders/[id]` or `/docs/[...slug]`."""
    t_norm = _normalize_visual_route(template)
    # Decode up to 2 rounds of percent-encoding so `/accounts/%5Bid%5D` or `%255Bid%255D` cannot sneak past!
    decoded = concrete
    for _ in range(2):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    c_norm = _normalize_visual_route(decoded)
    t_segs = [s for s in t_norm.strip("/").split("/") if s]
    c_segs = [s for s in c_norm.strip("/").split("/") if s]
    # Concrete captures must never contain literal or percent-encoded dynamic template brackets like `[id]`.
    if any("[" in s or "]" in s for s in c_segs) or "[" in concrete or "]" in concrete:
        return False
    i = 0
    j = 0
    while i < len(t_segs):
        seg = t_segs[i]
        if seg.startswith("[[...") and seg.endswith("]]"):
            return True  # Optional catch-all matches 0+ concrete remaining segments
        if seg.startswith("[...") and seg.endswith("]"):
            return j < len(c_segs)  # Catch-all requires >=1 concrete remaining segment
        if j >= len(c_segs):
            return False
        if seg.startswith("[") and seg.endswith("]"):
            if not c_segs[j]:
                return False
        elif seg != c_segs[j]:
            return False
        i += 1
        j += 1
    return j == len(c_segs)


_dynamic_template_matches = dynamic_template_matches


def _normalized_http_origin(raw_url: str) -> tuple[str, str, int] | None:
    """Parse an HTTP(S) URL into normalized `(scheme, hostname, port)` or None if invalid/non-HTTP(S)."""
    s = raw_url.strip()
    if not s:
        return None
    try:
        parsed = urlparse(s)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        port = parsed.port
    except ValueError:
        return None
    eff_port = port if port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, eff_port)


def verified_step_route(
    entry: Mapping[str, Any],
    *,
    base_url: str = "",
    require_bare: bool = False,
    allow_attached_relative: bool = False,
) -> str:
    """Return the verified normalized route path for a walkthrough step or visual capture, or `""` if invalid.

    Single source of truth shared by assertion route filters (`ui_proof.py`) and criterion matchers
    (`work.py`):
    - Requires a valid HTTP(S) `final_url` (never falls back to declared `route` on `chrome-error://`,
      `about:blank`, empty string, or non-HTTP(S) schemes), except when `allow_attached_relative=True`
      and `entry` is a strict manually attached relative capture (`source == "attach"`, empty `base_url`,
      `requested_url == final_url == route` starting with `/`).
    - When `base_url` is provided, requires `final_url`'s normalized origin to equal `base_url`'s origin.
    - Rejects any entry whose declared `route` disagrees with `final_url`'s pathname.
    - When `require_bare=True`, rejects `query_bypass=True` and any `?`, `#`, or `;` in `final_url` or
      `requested_url`.
    """
    fin_url = str(entry.get("final_url", "")).strip()
    req_url = str(entry.get("requested_url", "")).strip()
    declared = str(entry.get("route", "")).strip()
    if (
        allow_attached_relative
        and not base_url.strip()
        and str(entry.get("source", "")).strip().lower() == "attach"
        and fin_url.startswith("/")
        and not fin_url.startswith("//")
        and req_url == fin_url
    ):
        fin_path = _normalize_visual_route(fin_url)
        if declared and _normalize_visual_route(declared) != fin_path:
            return ""
        if require_bare:
            if bool(entry.get("query_bypass")):
                return ""
            if any(ch in fin_url for ch in ("?", "#", ";")):
                return ""
        return fin_path

    fin_origin = _normalized_http_origin(fin_url)
    if fin_origin is None:
        return ""
    if base_url.strip():
        base_origin = _normalized_http_origin(base_url)
        if base_origin is None or fin_origin != base_origin:
            return ""
    try:
        fin_path = _normalize_visual_route(urlparse(fin_url).path or "/")
    except ValueError:
        return ""
    if declared and _normalize_visual_route(declared) != fin_path:
        return ""
    if require_bare:
        if bool(entry.get("query_bypass")):
            return ""
        for u_val in (fin_url, req_url):
            if any(ch in u_val for ch in ("?", "#", ";")):
                return ""
    return fin_path


def is_authenticated_capture_pass(
    config: paths.HarnessPaths,
    workspace: Path,
    rec: Mapping[str, Any] | None,
    producers: EvaluationProducers | None = None,
) -> bool:
    """Return True iff `rec` carries an authenticated independent passing review dispatch.

    A walkthrough names its item, so its producers are read here. Screenshots name none:
    `producers` are those of the item they are used for, if they are used for one.
    """
    if rec is None or str(rec.get("review_verdict", "")).strip().lower() != "pass":
        return False
    disp_id = str(rec.get("dispatch_id", "")).strip()
    if not disp_id:
        return False
    try:
        producers = (
            evaluation_producers(config, workspace, rec)
            if "walkthrough_id" in rec
            else producers
        )
        return _review_matches_capture(
            rec, get_review_dispatch(config, workspace, disp_id), producers
        )
    except HarnessError as exc:
        if exc.code in (
            "work_contract_changed",
            "work_provenance_incomplete",
            "review_dispatch_mismatch",
        ):
            return False
        raise


VERDICT_NAMES: Final = {
    "evaluate": "walkthrough evaluation",
    "visual": "visual review",
    "review": "code review",
}


@dataclass(frozen=True)
class TreeVerdict:
    """The newest rejection of one kind on one tree, and the newest assigned pass there.

    `evaluated_id` is the newest assigned code review, newer than any rejection, that
    was given paths covering every file asked about. `passed_scoped` says whether the
    newest pass records its paths at all. `unreadable_id` is the newest assigned pass,
    newer than any that covers those files, whose stored paths cannot be read: it
    covers nothing, and nothing else on the tree is read differently because of it.

    `no_judge` names the producer of the item asked about whose family cannot be
    known. Then no pass counts for that item, whoever gave it.

    `rejected_paths` and `rejected_for` are the paths the rejected code review was given
    and the thread that asked for it. They can be another item's, so they are for the
    screen only. `rejected_elsewhere` says that none of the paths is a file asked about.
    """

    kind: str
    repo: str
    tree_sha: str
    rejected_id: str
    rejected_by: str
    rejected_summary: str
    passed_id: str
    stands: bool
    evaluated_id: str = ""
    passed_scoped: bool = False
    unreadable_id: str = ""
    no_judge: str = ""
    rejected_for: str = ""
    rejected_paths: tuple[str, ...] = ()
    rejected_elsewhere: bool = False

    def reason(self, of: str = "") -> str:
        """The rejection by kind, ID and repository, and every way it clears.

        `of` says what a pass has to be of, where one of the tree is not enough.
        """
        said = VERDICT_NAMES[self.kind]
        rejected = (
            f"{said} {self.rejected_id} on {self.repo} was rejected by"
            f" {self.rejected_by or 'unknown'}."
        )
        if self.no_judge:
            # Another review could not help, so it is not offered.
            return (
                f"{rejected} No pass can clear it for this item:"
                f" {unknown_producer(self.no_judge)}. It stands until that tree"
                f" changes. Or {FRESH_ITEM}."
            )
        return (
            f"{rejected} It stands until that tree changes or a newer independent"
            f" {said} passes {of or 'it'}."
        )


class _VerdictTable(NamedTuple):
    table: str
    key: str
    verdict: str
    summary: str
    rejecting: tuple[str, ...]
    # Oldest first. For captures this is the fallback before the store numbered verdicts.
    order: tuple[str, ...]
    # What ties a recorded pass to the assignment it was given under.
    assigned: str


_VERDICT_TABLES: Final = {
    "evaluate": _VerdictTable(
        "walkthrough_receipts",
        "walkthrough_id",
        "review_verdict",
        "review_summary",
        ("fail",),
        ("updated_at", "created_at", "attempt_seq", "rowid"),
        "d.kind='evaluate' AND d.receipt_id=w.walkthrough_id"
        " AND d.manifest_sha=w.manifest_sha",
    ),
    "visual": _VerdictTable(
        "visual_receipts",
        "visual_id",
        "review_verdict",
        "review_summary",
        ("fail",),
        ("updated_at", "created_at", "rowid"),
        "d.kind='visual' AND d.receipt_id=w.visual_id AND d.manifest_sha=w.manifest_sha",
    ),
    "review": _VerdictTable(
        "review_receipts",
        "review_id",
        "verdict",
        "summary",
        ("changes_requested", "fail"),
        # A review row is written when its verdict is recorded: its own order is exact.
        ("rowid",),
        "d.kind='review' AND d.repo=w.repo AND d.tree_sha=w.tree_sha AND w.authenticated=1",
    ),
}
_ON_TREE: Final = (
    "repo=json_extract(t.value,'$[0]') AND tree_sha=json_extract(t.value,'$[1]')"
)
_TREES: Final = ":trees"
_COVERS: Final = "covers_item_files"
_JUDGES: Final = "independent_of_item"

_CAPTURE_FIELDS: Final = (
    "repo, tree_sha, review_verdict, cross_provider, dispatch_id, manifest_sha, "
    "reviewer_provider, review_summary"
)


def _capture_rules() -> dict[str, str]:
    """An old writer updates the same column, and an old cleaner deletes the same row."""
    rules = {
        "keep_capture_assignment": """BEFORE DELETE ON review_dispatches
            WHEN EXISTS (SELECT 1 FROM capture_verdicts WHERE dispatch_id=OLD.dispatch_id)
            BEGIN SELECT RAISE(IGNORE); END"""
    }
    for kind in ("visual", "evaluate"):
        v = _VERDICT_TABLES[kind]
        fields = ", ".join("NEW." + f for f in _CAPTURE_FIELDS.split(", "))
        for action, event in (
            ("insert", "INSERT"),
            ("update", "UPDATE OF review_verdict"),
        ):
            rules[f"{kind}_verdict_{action}"] = f"""AFTER {event} ON {v.table}
                WHEN NEW.review_verdict IN ('pass','fail')
                BEGIN
                  INSERT INTO capture_verdicts(kind, receipt_id, {_CAPTURE_FIELDS})
                  VALUES ('{kind}', NEW.{v.key}, {fields});
                END"""
        # A remaining pass needs the last rejection and the passes after it.
        # Which of those passes can clear it depends on the item's producers.
        same = f"kind='{kind}' AND repo=OLD.repo AND tree_sha=OLD.tree_sha"
        rules[f"{kind}_verdict_prune"] = f"""AFTER DELETE ON {v.table}
            WHEN OLD.review_verdict IN ('pass','fail')
            BEGIN
              UPDATE capture_verdicts SET detached=1
                WHERE kind='{kind}' AND receipt_id=OLD.{v.key};
              DELETE FROM capture_verdicts WHERE {same} AND detached=1 AND seq < COALESCE(
                CASE WHEN EXISTS (SELECT 1 FROM capture_verdicts WHERE {same}
                                  AND review_verdict='pass' AND detached=0)
                     THEN (SELECT seq FROM capture_verdicts WHERE {same}
                            AND review_verdict='fail' ORDER BY seq DESC LIMIT 1)
                END, 9223372036854775807);
            END"""
    return rules


RULES.update(_capture_rules())


class Against(NamedTuple):
    """Something that was recorded and speaks against work that may be closed and certified.

    It is about the files in `paths` on these `trees`, by repository. Where it does not
    say its files, they are those of the item it was recorded for (`work_id`), and where
    it names none, any. `alone` says that it is about that item and no other.
    """

    said: str
    work_id: str
    trees: Mapping[str, str]
    paths: Sequence[str] | None
    alone: bool


class _Speaks(NamedTuple):
    """When a row of a table speaks against somebody's work, and what it says, as SQL about the row `r`."""

    key: str
    when: str
    said: str
    event: str = "INSERT"
    work_id: str = "''"
    trees_json: str = "NULL"
    targets_json: str = "NULL"
    alone: str = "0"


# Every kind of record in this store that a close is refused for, by the table it is written to. Whoever writes
# one takes the certificate of the items it is about, in the same step (`_commit`).
AGAINST: Final = {
    "receipts": _Speaks(
        "receipt_id",
        "r.ok=0",
        "'failed run'",
        trees_json="r.trees_json",
        targets_json="r.targets_json",
    ),
    "review_receipts": _Speaks(
        "review_id",
        "r.verdict IN ('changes_requested','fail')",
        "'rejected code review'",
        trees_json="(SELECT json_group_object(repo, tree_sha) FROM review_trees"
        " WHERE review_id=r.review_id)",
        targets_json="r.targets_json",
    ),
    "capture_verdicts": _Speaks(
        "receipt_id",
        "r.review_verdict='fail' AND r.kind IN ('visual','evaluate')",
        "'rejected ' || iif(r.kind='visual', 'visual review', 'walkthrough evaluation')",
        work_id="COALESCE((SELECT work_id FROM walkthrough_receipts"
        " WHERE r.kind='evaluate' AND walkthrough_id=r.receipt_id),"
        " (SELECT work_id FROM review_dispatches WHERE dispatch_id=r.dispatch_id), '')",
    ),
    # A close asks only for those of its own item. Each is finished after it was begun.
    "walkthrough_receipts": _Speaks(
        "walkthrough_id",
        "r.state='failed' AND r.work_id != ''",
        "'failed walkthrough'",
        event="UPDATE OF state",
        work_id="r.work_id",
        alone="1",
    ),
}


def _listen(conn: sqlite3.Connection) -> None:
    """Have this connection note the ID of whatever it writes that speaks against somebody's work.

    SQLite notes it, so no function that records something can forget to.
    """
    conn.execute("CREATE TEMP TABLE against(id TEXT)")
    for table, speaks in AGAINST.items():
        # harness: allow-loop-io a fixed, short list of schema statements
        conn.execute(
            f"CREATE TEMP TRIGGER {table}_against AFTER {speaks.event} ON main.{table}"
            f" WHEN {speaks.when.replace('r.', 'NEW.')}"
            f" BEGIN INSERT INTO against VALUES(NEW.{speaks.key}); END"
        )


def _against(conn: sqlite3.Connection, ids: Collection[str]) -> list[Against]:
    """What these records speak against."""
    if not ids:
        return []
    rows = conn.execute(
        " UNION ALL ".join(
            f"""SELECT {of.said} || ' ' || r.{of.key} AS said, {of.work_id} AS work_id,
                       r.repo, r.tree_sha, {of.trees_json} AS trees_json,
                       {of.targets_json} AS targets_json, {of.alone} AS alone
                  FROM {table} r
                 WHERE {of.when} AND r.{of.key} IN (SELECT value FROM json_each(:ids))"""
            for table, of in AGAINST.items()
        ),
        {"ids": json.dumps(sorted(ids))},
    )
    return [
        Against(
            row["said"],
            row["work_id"],
            _trees_of(row),
            _stored(row, "targets_json", list),
            bool(row["alone"]),
        )
        for row in rows
    ]


def _commit(
    config: paths.HarnessPaths, workspace: Path, conn: sqlite3.Connection
) -> None:
    """Commit what was recorded, and with it take the certificates that it speaks against.

    The items are in a store of their own, and SQLite has no commit for two. So both are
    held until both are written: first this one, then the items, and nobody takes them
    the other way round. Where this one cannot be written, no certificate is gone. A
    process that ends between the two leaves a certificate, which the next close of the
    item takes.
    """
    against = _against(
        conn, {row["id"] for row in conn.execute("SELECT id FROM against")}
    )
    if not against:
        conn.execute("COMMIT")
        return
    from harness_core import work

    with work.without_certificates(config, workspace, against):
        conn.execute("COMMIT")


def recorded_against(
    config: paths.HarnessPaths, workspace: Path, ids: Collection[str]
) -> list[Against]:
    """What these records from before speak against."""
    # To write, so the store of an older version has every table.
    with open_db(config, workspace, write=True) as conn:
        return _against(conn, ids)


def _number_capture_verdicts(conn: sqlite3.Connection) -> None:
    """Install under BEGIN IMMEDIATE. Only the original order is known for legacy rows."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='keep_capture_assignment'"
    ).fetchone():
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS capture_verdicts(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, receipt_id TEXT NOT NULL,
        repo TEXT NOT NULL, tree_sha TEXT NOT NULL, review_verdict TEXT NOT NULL,
        cross_provider INTEGER NOT NULL, dispatch_id TEXT NOT NULL, manifest_sha TEXT NOT NULL,
        reviewer_provider TEXT NOT NULL, review_summary TEXT NOT NULL,
        detached INTEGER NOT NULL DEFAULT 0, UNIQUE(kind, receipt_id)
    ) STRICT""")
    conn.execute("""CREATE INDEX IF NOT EXISTS capture_verdict_order
        ON capture_verdicts(kind,repo,tree_sha,review_verdict,cross_provider,seq)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS capture_assignment
        ON capture_verdicts(dispatch_id)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS capture_detached
        ON capture_verdicts(kind,repo,tree_sha,detached,seq)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS capture_rejected
        ON capture_verdicts(kind,repo,tree_sha,seq) WHERE review_verdict='fail'""")
    conn.execute("""CREATE INDEX IF NOT EXISTS capture_live_pass
        ON capture_verdicts(kind,repo,tree_sha) WHERE review_verdict='pass' AND detached=0""")
    for kind in ("visual", "evaluate"):
        v = _VERDICT_TABLES[kind]
        # harness: allow-loop-io One migration per capture table, including reinstallation.
        conn.execute(f"""INSERT INTO capture_verdicts(kind, receipt_id, {_CAPTURE_FIELDS})
            SELECT '{kind}', {v.key}, {_CAPTURE_FIELDS} FROM {v.table} c
            WHERE review_verdict IN ('pass','fail') AND NOT EXISTS (
              SELECT 1 FROM capture_verdicts WHERE kind='{kind}' AND receipt_id=c.{v.key})
            ORDER BY {", ".join(v.order)}""")


def _judging(
    producers: EvaluationProducers,
) -> Callable[[str | None, str | None, str | None, str | None], int]:
    """Whether the reviewer of one completed assignment is an independent judge of the item.

    It is `EvaluationProducers.conflict`, asked once for each pass looked at. A family
    is worked out once for each host and model, so the work does not grow with the
    item's parties.
    """
    families: dict[tuple[str, str], frozenset[str] | None] = {}

    def judges(
        thread: str | None, ids_json: str | None, host: str | None, model: str | None
    ) -> int:
        try:
            reviewer = _actor_aliases(ids_json) | {thread or ""}
        except HarnessError:
            # An assignment whose reviewer cannot be read shows no independence.
            return 0
        named = (host or "", model or "")
        if named not in families:
            families[named] = resolve_model_families(named[0], model=named[1])
        return int(not producers.conflict(reviewer - {""}, families[named]))

    return judges


def covers_files(
    files: Sequence[str], *, every: bool = True
) -> Callable[[Iterable[str]], bool]:
    """Whether some paths cover every one of these files, or with `every=False` any of them.

    A path covers a file when it is that file or a folder above it. No paths cover
    nothing, and nothing covers an empty list of files. The work is the paths plus
    the files times their depth, not their product.
    """
    enough = all if every else any
    # Each file with every folder above it, in the workspace's own form for a path.
    chains = [
        ["/".join(parts[:depth]) for depth in range(len(parts), 0, -1)]
        for parts in (file.split("/") for file in files)
    ]

    def covered(paths_given: Iterable[str]) -> bool:
        given = set(paths_given)
        return bool(chains) and enough(not given.isdisjoint(c) for c in chains)

    return covered


def touching(paths: Iterable[str]) -> Callable[[Iterable[str]], bool]:
    """Whether some files have one in common with these paths. Either can be a folder above the other."""
    given = {str(path) for path in paths}
    above = {folder for path in given for folder in _above(path)}

    @functools.cache
    def one(file: str) -> bool:
        return file in given or file in above or not given.isdisjoint(_above(file))

    return lambda files: any(map(one, files))


def _covering(
    files: Mapping[str, Sequence[str]],
    members: Collection[str],
    unreadable: dict[str, tuple[int, str]],
) -> Callable[[int, str, str, str | None], int]:
    """Whether the paths one review recorded cover every one of these files (`covers_files`).

    Asked for one of several repositories, it is about the files in that one. Asked for
    any other name, it is about all of them.

    Stored paths that are not a list of text cover nothing. The newest such review of
    each repository is left in `unreadable`, by its row and ID, for the caller to name.
    """
    covered = {
        member: covers_files(files.get(member, ()))
        for member in (members if len(members) > 1 else ())
    }
    every = covers_files([file for own in files.values() for file in own])

    def covers(row: int, review_id: str, repo: str, targets_json: str | None) -> int:
        if targets_json is None or not files:
            return 0
        try:
            given = json.loads(targets_json)
        except ValueError, RecursionError:
            given = None
        if not isinstance(given, list) or not all(
            isinstance(path, str) for path in cast(list[object], given)
        ):
            if row > unreadable.get(repo, (0, ""))[0]:
                unreadable[repo] = (row, review_id)
            return 0
        return int(covered.get(repo, every)(cast(list[str], given)))

    return covers


def _tree_verdicts_sql(
    kind: str,
    passes: bool,
    scoped: bool = False,
    judged: bool = False,
    by_repository: bool = False,
    of_files: bool = False,
    numbered: bool = False,
) -> str:
    """One kind's newest rejection and newest assigned pass for every tree asked about.

    Each is a seek on (repository, tree, verdict, assigned or not) in verdict order, so
    neither grows with a tree's history. No index is named: a store an older build wrote
    has none, and there the same statement scans.

    `of_files` says that the verdict is wanted for an item's files. A code review then
    counts only as a pass of those files: the newest assigned one whose recorded paths
    cover them, by the function `tree_verdicts` registers on its connection. That one
    seek decides both what clears a rejection and what evaluates the item. It steps over
    the newer passes on the same tree that do not cover them, and `covering_row` says
    where it stopped. `scoped` says that this store records paths at all. In one that
    does not, no pass is a pass of any files.

    `judged` says an item is being decided: a pass then counts only when its reviewer
    is an independent judge of that item, by the other function registered there.

    `by_repository` says that this store keeps a review's repositories one by one
    (`review_trees`). A rejection is then found on each of them. A pass is found where
    the one review holds every tree listed with the tree asked about. The rows an older
    build wrote are read as they are: under the name of all their repositories together.
    """
    v = _VERDICT_TABLES[kind]
    each = by_repository and kind == "review"
    joined = " AND w.by_repository=0" if each else ""
    if numbered and kind != "review":
        joined = f" AND w.kind='{kind}'"
        v = v._replace(
            table="capture_verdicts",
            key="receipt_id",
            order=("seq",),
            assigned=v.assigned.replace(f"w.{v.key}", "w.receipt_id"),
        )
    newest = ", ".join(f"{column} DESC" for column in v.order)
    # One seek per rejecting verdict, assigned and not, then the newest of those.
    seeks = " UNION ALL ".join(
        f"""SELECT * FROM (SELECT {", ".join(v.order)} FROM {v.table} w
              WHERE {_ON_TREE} AND {v.verdict}='{said}' AND cross_provider={flag}{joined}
              ORDER BY {newest} LIMIT 1)"""
        + (
            f""" UNION ALL SELECT * FROM (SELECT r.rowid FROM review_trees x
              JOIN review_receipts r ON r.review_id=x.review_id
             WHERE x.{_ON_TREE.replace(" tree_sha=", " x.tree_sha=")}
               AND x.verdict='{said}' AND x.cross_provider={flag}
             ORDER BY x.seq DESC LIMIT 1)"""
            if each
            else ""
        )
        for said in v.rejecting
        for flag in (0, 1)
    )

    independent = (
        f" AND {_JUDGES}(d.reviewer_thread, d.reviewer_ids_json,"
        " d.target_provider, d.target_model)"
        if judged
        else ""
    )

    def counted(also: str = "") -> str:
        """The newest pass given under a completed assignment by an independent judge."""
        if not passes:
            return "SELECT NULL"
        given = f"""d.state='completed' AND d.verdict='pass'
               AND d.evaluator_identity_source='self_declared' AND {v.assigned}{independent}{also}"""
        found = f"""SELECT w.rowid FROM {v.table} w
              JOIN review_dispatches d ON d.dispatch_id=w.dispatch_id
             WHERE w.{_ON_TREE.replace(" tree_sha=", " w.tree_sha=")} AND w.{v.verdict}='pass'
               AND w.cross_provider=1 AND {given}{joined}
             ORDER BY {", ".join(f"w.{column} DESC" for column in v.order)} LIMIT 1"""
        if not each:
            return found
        # A seek on the first of the trees asked about, and the others looked up by the
        # review. It steps over a newer review that does not hold them all.
        return f"""SELECT rowid FROM (SELECT * FROM ({found}) UNION ALL
            SELECT * FROM (SELECT w.rowid FROM review_trees x
              JOIN {v.table} w ON w.review_id=x.review_id
              JOIN review_dispatches d ON d.dispatch_id=w.dispatch_id
             WHERE x.repo=json_extract(t.value,'$[2][0][0]')
               AND x.tree_sha=json_extract(t.value,'$[2][0][1]')
               AND x.verdict='pass' AND x.cross_provider=1 AND {given}
               AND NOT EXISTS (SELECT 1 FROM json_each(t.value,'$[2]') o WHERE NOT EXISTS (
                     SELECT 1 FROM review_trees y WHERE y.review_id=x.review_id
                        AND y.repo=json_extract(o.value,'$[0]')
                        AND y.tree_sha=json_extract(o.value,'$[1]')))
             ORDER BY x.seq DESC LIMIT 1)) ORDER BY rowid DESC LIMIT 1"""

    def order_of(row: str) -> str:
        return ", ".join(f"{row}.{column}" for column in v.order)

    covering = passes and scoped and of_files and kind == "review"
    # The pass a rejection is compared with. An item's files are cleared by a pass of
    # those files, and by nothing where this store cannot say what a pass was given.
    clears = "e" if covering else "NULL" if of_files and kind == "review" else "p"
    evaluated = (
        f"""COALESCE(CASE WHEN f.rowid IS NULL OR ({order_of("e")}) > ({order_of("f")})
                               THEN e.{v.key} END,'') AS evaluated_id,
                 p.targets_json IS NOT NULL AS passed_scoped,
                 COALESCE(e.rowid,0) AS covering_row"""
        if covering
        else "'' AS evaluated_id, 0 AS passed_scoped, 0 AS covering_row"
    )
    covered_by = (
        f"""
            LEFT JOIN {v.table} e ON e.rowid=({
            counted(
                " AND w.targets_json IS NOT NULL"
                f" AND {_COVERS}(w.rowid, w.{v.key}, json_extract(t.value,'$[0]'),"
                " w.targets_json)"
            )
        })"""
        if covering
        else ""
    )
    return f"""SELECT '{kind}' AS kind, json_extract(t.value,'$[0]') AS repo,
                 json_extract(t.value,'$[1]') AS tree_sha,
                 COALESCE(f.{v.key},'') AS rejected_id,
                 COALESCE(f.rowid,0) AS rejected_row,
                 COALESCE(f.reviewer_provider,'') AS rejected_by,
                 COALESCE(f.{v.summary},'') AS rejected_summary,
                 {
        "f.targets_json" if scoped and kind == "review" else "NULL"
    } AS rejected_paths,
                 {
        "COALESCE(f.author_thread,'')" if scoped and kind == "review" else "''"
    } AS rejected_for,
                 COALESCE(p.{v.key},'') AS passed_id,
                 f.rowid IS NOT NULL{
        ""
        if clears == "NULL"
        else f" AND ({clears}.rowid IS NULL OR ({order_of('f')}) > ({order_of(clears)}))"
    } AS stands,
                 {evaluated}
            FROM json_each({_TREES}) t
            LEFT JOIN {v.table} f ON f.rowid=(
                 SELECT {v.order[-1]} FROM ({seeks}) ORDER BY {newest} LIMIT 1)
            LEFT JOIN {v.table} p ON p.rowid=({counted()}){covered_by}
           WHERE f.rowid IS NOT NULL OR p.rowid IS NOT NULL"""


def tree_verdicts(
    config: paths.HarnessPaths,
    workspace: Path,
    repo_trees: Mapping[str, str],
    *,
    producers: EvaluationProducers | None = None,
    files: Mapping[str, Sequence[str]] | None = None,
) -> dict[tuple[str, str], TreeVerdict]:
    """By kind and repository: the newest rejection on each tree, and whether it stands.

    A rejection stands until a newer pass of the same kind is recorded on the same tree
    against a completed assignment under this build's checks. The store numbers verdicts
    when they are given. Captures predating numbering keep their former order.
    It is evidence about the tree: whose item it was recorded for plays no part.

    `producers` are the producers of the item being decided. A pass counts for that
    item, to clear a rejection or to evaluate it, only when its reviewer is an
    independent judge of it (`EvaluationProducers.conflict`), whatever item the pass
    was recorded for. Where a producer's family cannot be known no pass counts, and
    every verdict says so in `no_judge`. Without `producers` no item is being decided
    and every assigned pass counts.

    `files` are the files of the item being decided (`files_by_repository`). A code
    review is a pass of them only when the paths it was given cover every one of them.
    Only such a pass evaluates the item, and only such a pass clears a rejection for it:
    in each repository, one that covers the item's files there. An item that names no
    files has nothing that a pass could cover, so none does either. A review that
    records no paths, and any review in a store from before they were recorded, covers
    nothing. So does one whose stored paths cannot be read: it is named in
    `unreadable_id` and every other verdict on the tree reads as it would without it.
    A rejection is about the tree, whatever its paths were. Without `files` no item is
    being decided, and any pass of the tree clears one.

    One statement, however many repositories, verdicts, IDs, files or paths.
    """
    pairs = sorted((repo, tree) for repo, tree in repo_trees.items() if repo and tree)
    if not pairs:
        return {}
    # Each tree with the trees one pass has to hold for it: itself alone, or, for the
    # name of all the repositories together, every one of them. That name is the one the
    # others make together. A comma in it says nothing: a repository can have one.
    whole = max(pairs, key=lambda pair: len(pair[0]))
    alone = [pair for pair in pairs if pair != whole]
    if len(alone) < 2 or tree_subject(dict(alone)) != whole:
        alone = pairs
    asked = [
        (repo, tree, [(repo, tree)] if (repo, tree) in alone else alone)
        for repo, tree in pairs
    ]
    named = {f for own in (files or {}).values() for f in own}
    unreadable: dict[str, tuple[int, str]] = {}
    with open_db(config, workspace) as conn:
        if conn is None:
            return {}
        try:
            conn.execute("BEGIN")
            # A store that an older build wrote does not say how a reviewer was
            # identified. Its rejections are found. No pass of it can clear one.
            identified = {"evaluator_identity_source", "reviewer_ids_json"} <= {
                r["name"] for r in conn.execute("PRAGMA table_info(review_dispatches)")
            }
            review_columns = {
                r["name"] for r in conn.execute("PRAGMA table_info(review_receipts)")
            }
            assigned = {"dispatch_id", "authenticated"} <= review_columns
            # A store from before a kind of evidence existed holds no verdict of that kind.
            tables = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            kinds = [k for k, v in _VERDICT_TABLES.items() if v.table in tables]
            if not kinds:
                return {}
            conn.create_function(
                _COVERS,
                4,
                _covering(files or {}, {repo for repo, _ in alone}, unreadable),
            )
            if producers is not None:
                conn.create_function(_JUDGES, 4, _judging(producers))
            rows = conn.execute(
                " UNION ALL ".join(
                    _tree_verdicts_sql(
                        kind,
                        identified and (kind != "review" or assigned),
                        "targets_json" in review_columns,
                        producers is not None,
                        "review_trees" in tables and "by_repository" in review_columns,
                        files is not None,
                        "capture_verdicts" in tables,
                    )
                    for kind in kinds
                ),
                {_TREES[1:]: json.dumps(asked)},
            ).fetchall()
        except sqlite3.Error as exc:
            raise HarnessError("receipt_read_failed") from exc

    def unread(r: sqlite3.Row) -> str:
        """The damaged review the covering seek passed over. An older one says nothing."""
        row, review_id = unreadable.get(r["repo"], (0, ""))
        return review_id if r["kind"] == "review" and row > r["covering_row"] else ""

    # A pass of all the repositories together evaluates the item only while it is newer
    # than the newest rejection on each of them.
    rejected = {r["repo"]: r["rejected_row"] for r in rows if r["kind"] == "review"}
    together = {repo: held for repo, _, held in asked if len(held) > 1}

    def evaluated(r: sqlite3.Row) -> str:
        held = together.get(r["repo"], ()) if r["kind"] == "review" else ()
        newest = max((rejected.get(member, 0) for member, _ in held), default=0)
        return "" if held and newest > r["covering_row"] else r["evaluated_id"]

    def given(r: sqlite3.Row) -> tuple[tuple[str, ...], bool]:
        try:
            stored = json.loads(r["rejected_paths"] or "null")
        except ValueError, RecursionError:
            stored = None
        if not isinstance(stored, list) or not named:
            return (), False
        paths = tuple(str(path) for path in cast(list[object], stored))
        return paths, not touching(paths)(named)

    return {
        (r["kind"], r["repo"]): TreeVerdict(
            r["kind"],
            r["repo"],
            r["tree_sha"],
            r["rejected_id"],
            r["rejected_by"],
            r["rejected_summary"],
            r["passed_id"],
            bool(r["stands"]),
            evaluated(r),
            bool(r["passed_scoped"]),
            unread(r),
            producers.unknown if producers is not None else "",
            r["rejected_for"],
            *given(r),
        )
        for r in rows
    }


def standing_rejection(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    kind: str,
    repo: str,
    tree_sha: str,
    capture: Mapping[str, Any] | None = None,
    holds: bool = False,
    work_id: str = "",
    _verdicts: Mapping[tuple[str, str], TreeVerdict] | None = None,
) -> TreeVerdict | None:
    """The rejection of this kind that stands on the tree, if one does.

    `capture` is the caller's own evidence and `holds` says whether its pass satisfies
    the full independence check. When that pass is the one that would clear the
    rejection and it does not hold, the rejection stands: a pass that has stopped
    counting clears nothing.

    `work_id` names the item being decided: only a pass by an independent judge of
    it clears anything for it. A caller that already read the verdicts passes
    `_verdicts`. For a code review that is not enough: what clears it is a pass of the
    item's files, which only `tree_verdicts` is told, so none is answered for here.
    """
    if kind == "review" and work_id.strip():
        raise HarnessError("review_needs_the_items_files")
    if _verdicts is None:
        from harness_core import work

        verdicts: Mapping[tuple[str, str], TreeVerdict] = tree_verdicts(
            config,
            workspace,
            {repo: tree_sha},
            producers=work.item_producers(config, workspace, work_id)
            if work_id.strip()
            else None,
        )
    else:
        verdicts = _verdicts
    verdict = verdicts.get((kind, repo))
    if verdict is None or not verdict.rejected_id or verdict.tree_sha != tree_sha:
        return None
    key = _VERDICT_TABLES[kind].key
    own = capture is not None and verdict.passed_id == capture.get(key)
    return verdict if verdict.stands or (own and not holds) else None


def invariant_spec_digest(
    *,
    kind: str,
    unit: str = "",
    route: str = "",
    observation_key: str = "",
    spec: Mapping[str, Any] | None = None,
) -> str:
    """Canonical SHA-256 digest binding a contract invariant definition to its evaluated walkthrough result."""
    clean_route = _normalize_visual_route(route) if route.strip() else ""
    payload = {
        "kind": kind.strip().lower(),
        "unit": unit.strip().lower(),
        "route": clean_route,
        "observation_key": observation_key.strip(),
        "spec": dict(spec or {}),
    }
    return _sha256_bytes(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )[:24]


@dataclass(frozen=True)
class CaptureSnapshot:
    record: dict[str, Any]
    latest_id: str
    dispatch: dict[str, Any] | None


def get_capture_snapshots(
    config: paths.HarnessPaths,
    workspace: Path,
    ids: Sequence[str],
    *,
    walkthrough: bool,
) -> dict[str, CaptureSnapshot]:
    """Load referenced captures and their current scope and assignment in one read transaction."""
    if not ids:
        return {}
    kind = "walkthrough" if walkthrough else "visual"
    key = f"{kind}_id"
    table = f"{kind}_receipts"
    order = (
        "created_at DESC, attempt_seq DESC, rowid DESC"
        if walkthrough
        else "created_at DESC, rowid DESC"
    )
    scope = (
        "AND work_id=r.work_id AND contract_gen=r.contract_gen" if walkthrough else ""
    )
    decode = _row_to_walkthrough_receipt if walkthrough else _row_to_visual_receipt
    with open_db(config, workspace) as conn:
        if conn is None:
            return {}
        try:
            conn.execute("BEGIN")
            rows = conn.execute(
                f"""SELECT r.*, (
                       SELECT {key} FROM {table}
                       WHERE repo=r.repo AND tree_sha=r.tree_sha {scope}
                       ORDER BY {order} LIMIT 1
                   ) AS latest_id
                   FROM json_each(?) ids JOIN {table} r ON r.{key}=ids.value""",
                (json.dumps(list(dict.fromkeys(ids))),),
            ).fetchall()
            assignments = {
                row["dispatch_id"]: dict(row)
                for row in conn.execute(
                    """SELECT d.* FROM json_each(?) ids JOIN review_dispatches d
                       ON d.dispatch_id=ids.value""",
                    (
                        json.dumps(
                            sorted({r["dispatch_id"] for r in rows if r["dispatch_id"]})
                        ),
                    ),
                )
            }
            return {
                r[key]: CaptureSnapshot(
                    decode(r), r["latest_id"], assignments.get(r["dispatch_id"])
                )
                for r in rows
            }
        except sqlite3.Error as exc:
            raise HarnessError("receipt_read_failed") from exc


def lookup_fresh_visual_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    tree_sha: str,
    required_routes: Sequence[str] = (),
    required_dynamic_routes: Sequence[str] = (),
    required_viewports: Sequence[str] = (),
    required_spec_routes: Sequence[str] = (),
    require_review: bool = False,
    require_cross_provider: bool = False,
    max_age_s: int = DEFAULT_RECEIPT_MAX_AGE_S,
    now: int | None = None,
    _snapshot: CaptureSnapshot | None = None,
    _producers: EvaluationProducers | None = None,
    _verdicts: Mapping[tuple[str, str], TreeVerdict] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate whether the latest visual receipt for `(repo, tree_sha)` satisfies all proof invariants.

    Returns `(receipt_if_valid, reasons)`. A newer failed capture or a `fail` visual review
    verdict always invalidates earlier passing visual proof, and a `fail` verdict on the same
    `(repo, tree_sha)` stands across re-captures until a newer independent pass (`tree_verdicts`).
    """
    ts = int(time.time()) if now is None else now
    if _snapshot and _snapshot.latest_id != _snapshot.record["visual_id"]:
        return None, [
            f"Visual receipt was superseded by newer visual {_snapshot.latest_id}."
        ]
    rec = (
        _snapshot.record
        if _snapshot
        else latest_visual_receipt(config, workspace, repo=repo, tree_sha=tree_sha)
    )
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
    problem = "review_dispatch_mismatch"
    if rec["review_verdict"] == "pass" and _visual_manifest_matches(rec):
        problem = _verdict_problem(
            rec,
            _snapshot.dispatch
            if _snapshot
            else get_review_dispatch(config, workspace, rec["dispatch_id"]),
            _producers,
        )
    if rec["review_verdict"] == "fail":
        reasons.append(
            f"Visual receipt {rec['visual_id']} was rejected by reviewer "
            f"({rec['reviewer_provider'] or 'unknown'}): {rec['review_summary'] or 'VISUAL_CHANGES_REQUESTED'}."
        )
    else:
        # Re-capturing the exact same `(repo, tree_sha)` MUST NOT erase an earlier `fail` verdict.
        standing = standing_rejection(
            config,
            workspace,
            kind="visual",
            repo=repo,
            tree_sha=tree_sha,
            capture=rec,
            holds=not problem,
            _verdicts=_verdicts,
        )
        if standing is not None:
            reasons.append(f"Earlier {standing.reason()}")
    if require_review and rec["review_verdict"] != "pass":
        reasons.append(
            f"Visual receipt {rec['visual_id']} has review_verdict={rec['review_verdict']!r} "
            "(expected 'pass' from multimodal visual review)."
        )
    if require_cross_provider and problem:
        reasons.append(
            f"Visual receipt {rec['visual_id']} lacks a matching independent review"
            f" ({_problem_note(problem, 'review')})."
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
    req_dyn = sorted(
        {_normalize_visual_route(r) for r in required_dynamic_routes if r.strip()}
    )
    req_vps = sorted({v.strip().lower() for v in required_viewports if v.strip()})
    req_specs = {_normalize_visual_route(r) for r in required_spec_routes if r.strip()}
    if req_norm or req_dyn:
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
        for dyn_tmpl in req_dyn:
            matched_caps = [
                c
                for c_route, caps_list in valid_caps_by_route.items()
                if _dynamic_template_matches(dyn_tmpl, c_route)
                for c in caps_list
            ]
            if not matched_caps:
                missing_routes.append(dyn_tmpl)
                continue
            if req_vps:
                matched_vps = {
                    str(c.get("viewport", "")).strip().lower() for c in matched_caps
                }
                for vp in req_vps:
                    if vp not in matched_vps:
                        missing_vps.append(f"{dyn_tmpl}@{vp}")
        if missing_routes:
            reasons.append(
                f"Visual receipt {rec['visual_id']} does not cover required route(s): "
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


# ---------------------------------------------------------------------------
# Live QA Walkthrough Receipts (`wt-...`) — Deployment-Bound & Typed Evidence
# ---------------------------------------------------------------------------


def identity_source(row: sqlite3.Row) -> str:
    """How the evaluator of a walkthrough was identified: none, self_declared or legacy_unknown."""
    if row["review_verdict"] == "pending":
        return "none"
    if (
        "evaluator_identity_source" in row.keys()
        and row["evaluator_identity_source"] == "self_declared"
    ):
        return "self_declared"
    return "legacy_unknown"


def latest_evaluator_source(
    config: paths.HarnessPaths, workspace: Path, work_id: str, generation: int
) -> str:
    """Read only attribution for the current spec, never a certification decision."""
    with open_db(config, workspace) as conn:
        if conn is None:
            return "none"
        columns = {
            r["name"] for r in conn.execute("PRAGMA table_info(walkthrough_receipts)")
        }
        if not columns:
            return "none"
        source = (
            "evaluator_identity_source"
            if "evaluator_identity_source" in columns
            else "''"
        )
        row = conn.execute(
            f"""SELECT review_verdict, {source} AS evaluator_identity_source
            FROM walkthrough_receipts WHERE work_id=? AND contract_gen=?
            ORDER BY created_at DESC, attempt_seq DESC, rowid DESC LIMIT 1""",
            (work_id, generation),
        ).fetchone()
        return identity_source(row) if row else "none"


def _row_to_walkthrough_receipt(row: sqlite3.Row) -> dict[str, Any]:
    return {
        **_source_fields(row),
        **_host_showed(row),
        "walkthrough_id": str(row["walkthrough_id"]),
        "attempt_seq": int(row["attempt_seq"]),
        "work_id": str(row["work_id"]),
        "contract_gen": int(row["contract_gen"]),
        "repo": str(row["repo"]),
        "tree_sha": str(row["tree_sha"]),
        "targets_hash": str(row["targets_hash"]),
        "policy_hash": str(row["policy_hash"]),
        "environment": str(row["environment"]),
        "base_url": str(row["base_url"]),
        "version_url": row["version_url"] if "version_url" in row.keys() else None,
        "deployed_frontend_sha": str(row["deployed_frontend_sha"]),
        "deployed_backend_sha": str(row["deployed_backend_sha"]),
        "deployment_id": str(row["deployment_id"]),
        "effective_role": str(row["effective_role"]),
        "certified_eligible": bool(row["certified_eligible"]),
        "routes": cast(list[str], json.loads(str(row["routes_json"]))),
        "steps": cast(list[dict[str, Any]], json.loads(str(row["steps_json"]))),
        "observations": cast(
            list[dict[str, Any]], json.loads(str(row["observations_json"]))
        ),
        "assertions": cast(
            list[dict[str, Any]], json.loads(str(row["assertions_json"]))
        ),
        "manifest_sha": str(row["manifest_sha"]),
        "state": str(row["state"]),
        "ok": bool(row["ok"]),
        "evaluator_identity_source": identity_source(row),
        "review_verdict": str(row["review_verdict"]),
        "author_provider": str(row["author_provider"]),
        "author_thread": str(row["author_thread"]),
        "reviewer_provider": str(row["reviewer_provider"]),
        "reviewer_model": str(row["reviewer_model"]),
        "reviewer_thread": str(row["reviewer_thread"]),
        "reviewer_run_id": str(row["reviewer_run_id"]),
        "dispatch_id": str(row["dispatch_id"]),
        "cross_provider": bool(row["cross_provider"]),
        "review_summary": str(row["review_summary"]),
        "thread_id": str(row["thread_id"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def compute_walkthrough_manifest_sha(
    *,
    repo: str,
    tree_sha: str,
    work_id: str,
    contract_gen: int,
    environment: str,
    base_url: str,
    version_url: str | None,
    deployed_frontend_sha: str,
    deployed_backend_sha: str,
    deployment_id: str,
    effective_role: str,
    routes: Sequence[str],
    steps: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    assertions: Sequence[Mapping[str, Any]],
) -> str:
    """Canonical SHA-256 over deployment identity, steps, artifact digests, typed observations, and assertions.

    An address the revision was read from is a part of it where there was one. Without
    one the digest is what an older build works out for the same walkthrough.
    """
    payload = {
        "repo": repo,
        "tree_sha": tree_sha,
        "work_id": work_id,
        "contract_gen": int(contract_gen),
        "environment": environment,
        "base_url": base_url,
        **({"version_url": version_url} if version_url else {}),
        "deployed_frontend_sha": deployed_frontend_sha,
        "deployed_backend_sha": deployed_backend_sha,
        "deployment_id": deployment_id,
        "effective_role": effective_role,
        "routes": list(routes),
        "steps": [
            {
                "index": int(s.get("index", 0)),
                "action": str(s.get("action", "")),
                "route": str(s.get("route", "")),
                "ok": bool(s.get("ok")),
                "requested_url": str(s.get("requested_url", "")),
                "final_url": str(s.get("final_url", "")),
                "query_bypass": bool(s.get("query_bypass", False)),
                "status_code": int(s.get("status_code", 0)),
                "shots": [
                    {
                        "kind": str(sh.get("kind", "")),
                        "viewport": str(sh.get("viewport", "")),
                        "sha256": str(sh.get("sha256", "")),
                    }
                    for sh in cast(list[dict[str, Any]], s.get("screenshots", []))
                ],
            }
            for s in steps
        ],
        "observations": list(observations),
        "assertions": [
            {
                "id": str(a.get("id", "")),
                "kind": str(a.get("kind", "")),
                "ok": bool(a.get("ok")),
                "unit": str(a.get("unit", "")),
                **(
                    {"contract_invariant_digest": str(a["contract_invariant_digest"])}
                    if a.get("contract_invariant_digest")
                    else {}
                ),
            }
            for a in assertions
        ],
    }
    return _sha256_bytes(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def verify_walkthrough_artifacts_on_disk(
    receipt: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    """Verify walkthrough manifest digest and every step screenshot via descriptor-relative safe IO."""
    errors: list[str] = []
    steps = cast(list[dict[str, Any]], receipt.get("steps", []))
    if not steps:
        return (False, ["Walkthrough receipt contains zero steps."])
    expected_manifest = str(receipt.get("manifest_sha", "")).strip().lower()
    recomputed = compute_walkthrough_manifest_sha(
        repo=str(receipt.get("repo", "")),
        tree_sha=str(receipt.get("tree_sha", "")),
        work_id=str(receipt.get("work_id", "")),
        contract_gen=int(receipt.get("contract_gen", 0)),
        environment=str(receipt.get("environment", "")),
        base_url=str(receipt.get("base_url", "")),
        version_url=receipt.get("version_url"),
        deployed_frontend_sha=str(receipt.get("deployed_frontend_sha", "")),
        deployed_backend_sha=str(receipt.get("deployed_backend_sha", "")),
        deployment_id=str(receipt.get("deployment_id", "")),
        effective_role=str(receipt.get("effective_role", "")),
        routes=cast(list[str], receipt.get("routes", [])),
        steps=steps,
        observations=cast(list[dict[str, Any]], receipt.get("observations", [])),
        assertions=cast(list[dict[str, Any]], receipt.get("assertions", [])),
    )
    if not expected_manifest or recomputed != expected_manifest:
        errors.append(
            f"Walkthrough manifest digest mismatch (expected={expected_manifest[:12]}, actual={recomputed[:12]})."
        )
    shot_count = 0
    for st in steps:
        step_vp = str(st.get("viewport", "")).strip().lower()
        shots = st.get("screenshots")
        if not isinstance(shots, list):
            continue
        for item in cast(list[Any], shots):
            if not isinstance(item, Mapping):
                errors.append("Malformed screenshot entry in walkthrough step.")
                continue
            item_m = cast(Mapping[str, Any], item)
            raw_path = str(item_m.get("path", "")).strip()
            expected_sha = str(item_m.get("sha256", "")).strip().lower()
            kind = str(item_m.get("kind", "")).strip().lower()
            shot_vp = str(item_m.get("viewport", "")).strip().lower()
            if not raw_path or not expected_sha:
                errors.append("Walkthrough screenshot missing path or sha256.")
                continue
            eff_vp = ""
            if kind == "fold":
                if step_vp and shot_vp and step_vp != shot_vp:
                    errors.append(
                        f"Conflicting viewport metadata on walkthrough fold screenshot: {raw_path}"
                    )
                    continue
                eff_vp = step_vp or shot_vp
            ok_file, err_msg, _dims = verify_file_descriptor_safe(
                raw_path,
                expected_sha,
                check_png=True,
                expected_viewport=eff_vp,
            )
            if not ok_file:
                errors.append(err_msg)
                continue
            shot_count += 1
    if shot_count == 0 and not errors:
        errors.append(
            "Walkthrough receipt contains zero verified screenshot artifacts."
        )
    return (len(errors) == 0, errors)


def _artifact_info(area: fs.SafeDir, name: str, prefix: str) -> os.stat_result | None:
    if not name.startswith(prefix) or "/" in name or "\\" in name or ".." in name:
        raise HarnessError("receipt_artifact_invalid")
    try:
        return area.info(name, directory=True)
    except HarnessError as exc:
        # Some old receipts point at a link. Preserve the link and its
        # destination while allowing the expired metadata to be retired.
        warnings.warn(
            f"Protected receipt directory {name!r} ({exc.code})", stacklevel=2
        )
        return None


def _remove_artifacts(
    config: paths.HarnessPaths, root: Path, stale_ids: set[str], prefix: str
) -> None:
    if not os.path.lexists(root):
        return
    with fs.SafeDir.open(root, root=config.state) as area:
        for name in stale_ids:
            if info := _artifact_info(area, name, prefix):
                area.remove_tree(name, info)


def _dir_size_bytes(area: fs.SafeDir, name: str) -> int:
    if not _artifact_info(area, name, "wt-"):
        return 0

    def fail(error: OSError) -> NoReturn:
        raise error

    total = 0
    for _, _, names, fd in os.fwalk(name, dir_fd=area.fd, onerror=fail):
        for child in names:
            info = os.stat(child, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _prune_walkthrough_receipts(
    conn: sqlite3.Connection,
    config: paths.HarnessPaths,
    workspace: Path,
    now: int,
) -> None:
    protected = _active_protected_receipt_ids(config, workspace)
    cutoff = now - RETENTION_DAYS * 86400
    expired_rows = conn.execute(
        "SELECT walkthrough_id FROM walkthrough_receipts WHERE created_at < ? AND state != 'started'",
        (cutoff,),
    ).fetchall()
    overflow_rows = conn.execute(
        """SELECT walkthrough_id FROM (
             SELECT walkthrough_id,
                    ROW_NUMBER() OVER (PARTITION BY repo ORDER BY created_at DESC, attempt_seq DESC, rowid DESC) AS rn
             FROM walkthrough_receipts
             WHERE state != 'started'
           ) WHERE rn > ?""",
        (MAX_WALKTHROUGH_RECEIPTS,),
    ).fetchall()
    stale_ids = (
        {str(r["walkthrough_id"]) for r in expired_rows}
        | {str(r["walkthrough_id"]) for r in overflow_rows}
    ) - protected

    # Enforce aggregate byte budget across unprotected finished walkthrough artifact directories.
    root = walkthrough_proof_dir(config, workspace)
    if os.path.lexists(root):
        kept_rows = conn.execute(
            """SELECT walkthrough_id FROM walkthrough_receipts
               WHERE state != 'started'
               ORDER BY created_at DESC, attempt_seq DESC, rowid DESC"""
        ).fetchall()
        with fs.SafeDir.open(root, root=config.state) as area:
            running_bytes = 0
            for row in kept_rows:
                wid = str(row["walkthrough_id"])
                if wid in stale_ids:
                    continue
                running_bytes += _dir_size_bytes(area, wid)
                if running_bytes > MAX_WALKTHROUGH_STORE_BYTES and wid not in protected:
                    stale_ids.add(wid)

    if stale_ids:
        _remove_artifacts(config, root, stale_ids, "wt-")
        _delete_captures(conn, "evaluate", stale_ids)


def walkthrough_author(actor: radar.Actor, provider: str) -> str:
    author = provider.strip() or actor.provider or "unknown"
    if not same_host(author, actor.provider) and author != actor.provider:
        raise HarnessError("review_author_mismatch")
    return author


def save_walkthrough_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    fingerprint: TreeFingerprint,
    base_url: str,
    routes: Sequence[str],
    work_id: str = "",
    contract_gen: int = 0,
    environment: str = "local",
    version_url: str = "",
    deployed_frontend_sha: str = "",
    deployed_backend_sha: str = "",
    deployment_id: str = "",
    effective_role: str = "",
    certified_eligible: bool = True,
    author_provider: str = "",
    walkthrough_id: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Strictly INSERT a new `started` walkthrough attempt with an immutable monotonic `attempt_seq`.

    `version_url` is the address asked for the revision, beside the pages themselves.
    """
    ts = int(time.time()) if now is None else now
    norm_routes = sorted({_normalize_visual_route(r) for r in routes if r.strip()})
    wid = walkthrough_id.strip()
    if not wid:
        seed = (
            f"wt:{fingerprint.repo}:{fingerprint.tree_sha}:{work_id}:{contract_gen}:"
            f"{','.join(norm_routes)}:{ts}:{secrets.token_hex(4)}"
        )
        wid = "wt-" + _sha256_bytes(seed.encode("utf-8"))[:16]
    eff_author = walkthrough_author(actor, author_provider)
    model, author_ids = _source_actor(actor)
    if work_id.strip():
        from harness_core import work

        work.note_evidence_producer(
            config,
            workspace,
            work_id.strip(),
            {
                "author_model": model,
                "author_ids": json.loads(author_ids),
                "author_provider": eff_author,
            },
            role="capture",
        )
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        seq_row = conn.execute(
            "SELECT COALESCE(MAX(attempt_seq), 0) FROM walkthrough_receipts"
        ).fetchone()
        next_seq = (int(seq_row[0]) if seq_row is not None else 0) + 1
        conn.execute(
            """INSERT INTO walkthrough_receipts(author_model, author_ids_json,
                 walkthrough_id, attempt_seq, work_id, contract_gen,
                 repo, tree_sha, targets_hash, policy_hash,
                 environment, base_url, version_url, deployed_frontend_sha,
                 deployed_backend_sha, deployment_id, effective_role,
                 certified_eligible, routes_json, steps_json,
                 observations_json, assertions_json, manifest_sha,
                 state, ok, review_verdict, author_provider, author_thread,
                 reviewer_provider, reviewer_model, reviewer_thread,
                 reviewer_run_id, dispatch_id, cross_provider,
                 review_summary, thread_id, created_at, updated_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '',
                        'started', 0, 'pending', ?, ?, '', '', '', '', '', 0, '', ?, ?, ?)""",
            (
                model,
                author_ids,
                wid,
                next_seq,
                work_id.strip(),
                int(contract_gen),
                fingerprint.repo,
                fingerprint.tree_sha,
                fingerprint.targets_hash,
                fingerprint.policy_hash,
                environment.strip() or "local",
                base_url.strip(),
                version_url.strip(),
                deployed_frontend_sha.strip(),
                deployed_backend_sha.strip(),
                deployment_id.strip(),
                effective_role.strip(),
                1 if certified_eligible else 0,
                json.dumps(norm_routes, separators=(",", ":")),
                eff_author,
                actor.thread_id,
                actor.thread_id,
                ts,
                ts,
            ),
        )
        if next_seq % _PRUNE_STRIDE == 0:
            _prune_walkthrough_receipts(conn, config, workspace, ts)
        row = conn.execute(
            "SELECT * FROM walkthrough_receipts WHERE walkthrough_id = ?", (wid,)
        ).fetchone()
        assert row is not None
        return _row_to_walkthrough_receipt(row)


def finalize_walkthrough_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    walkthrough_id: str,
    steps: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    assertions: Sequence[Mapping[str, Any]],
    ok: bool,
    deployed_frontend_sha: str | None = None,
    deployed_backend_sha: str | None = None,
    deployment_id: str | None = None,
    certified_eligible: bool | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Conditionally finalize a `started` walkthrough receipt in-place without altering `attempt_seq` or `created_at`."""
    ts = int(time.time()) if now is None else now
    wid = walkthrough_id.strip()
    new_state = "captured" if ok else "failed"
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        existing = conn.execute(
            "SELECT * FROM walkthrough_receipts WHERE walkthrough_id = ?", (wid,)
        ).fetchone()
        if existing is None:
            raise HarnessError(
                "walkthrough_receipt_not_found", detail={"walkthrough_id": wid}
            )
        if str(existing["state"]) != "started":
            raise HarnessError(
                "walkthrough_receipt_already_finalized",
                detail={"walkthrough_id": wid, "state": str(existing["state"])},
            )
        fe_sha = (
            deployed_frontend_sha.strip()
            if deployed_frontend_sha is not None
            else str(existing["deployed_frontend_sha"])
        )
        be_sha = (
            deployed_backend_sha.strip()
            if deployed_backend_sha is not None
            else str(existing["deployed_backend_sha"])
        )
        dep_id = (
            deployment_id.strip()
            if deployment_id is not None
            else str(existing["deployment_id"])
        )
        cert_ok = (
            bool(certified_eligible)
            if certified_eligible is not None
            else bool(existing["certified_eligible"])
        )
        routes_val = cast(list[str], json.loads(str(existing["routes_json"])))
        manifest = compute_walkthrough_manifest_sha(
            repo=str(existing["repo"]),
            tree_sha=str(existing["tree_sha"]),
            work_id=str(existing["work_id"]),
            contract_gen=int(existing["contract_gen"]),
            environment=str(existing["environment"]),
            base_url=str(existing["base_url"]),
            version_url=existing["version_url"],
            deployed_frontend_sha=fe_sha,
            deployed_backend_sha=be_sha,
            deployment_id=dep_id,
            effective_role=str(existing["effective_role"]),
            routes=routes_val,
            steps=steps,
            observations=observations,
            assertions=assertions,
        )
        cur = conn.execute(
            """UPDATE walkthrough_receipts
               SET deployed_frontend_sha = ?,
                   deployed_backend_sha = ?,
                   deployment_id = ?,
                   certified_eligible = ?,
                   steps_json = ?,
                   observations_json = ?,
                   assertions_json = ?,
                   manifest_sha = ?,
                   state = ?,
                   ok = ?,
                   review_verdict = 'pending',
                   reviewer_provider = '',
                   reviewer_model = '',
                   reviewer_thread = '',
                   reviewer_run_id = '',
                   dispatch_id = '',
                   cross_provider = 0,
                   review_summary = '',
                   updated_at = ?
               WHERE walkthrough_id = ? AND state = 'started'""",
            (
                fe_sha,
                be_sha,
                dep_id,
                1 if cert_ok else 0,
                json.dumps(list(steps), separators=(",", ":")),
                json.dumps(list(observations), separators=(",", ":")),
                json.dumps(list(assertions), separators=(",", ":")),
                manifest,
                new_state,
                1 if ok else 0,
                ts,
                wid,
            ),
        )
        if cur.rowcount == 0:
            raise HarnessError(
                "walkthrough_receipt_already_finalized", detail={"walkthrough_id": wid}
            )
        row = conn.execute(
            "SELECT * FROM walkthrough_receipts WHERE walkthrough_id = ?", (wid,)
        ).fetchone()
        assert row is not None
        return _row_to_walkthrough_receipt(row)


def record_walkthrough_review(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    walkthrough_id: str,
    verdict: str,
    reviewer_provider: str,
    reviewer_model: str = "",
    author_provider: str = "",
    reviewer_thread: str = "",
    reviewer_run_id: str = "",
    caller_thread: str = "",
    caller_provider: str = "",
    dispatch_id: str = "",
    summary: str = "",
    require_independent: bool = True,
    now: int | None = None,
) -> dict[str, Any]:
    """Record an evaluator verdict on one complete walkthrough."""
    return _record_capture_review(
        config,
        workspace,
        walkthrough=True,
        receipt_id=walkthrough_id,
        verdict=verdict,
        reviewer_provider=reviewer_provider,
        reviewer_model=reviewer_model,
        author_provider=author_provider,
        reviewer_thread=reviewer_thread,
        reviewer_run_id=reviewer_run_id,
        caller_thread=caller_thread,
        caller_provider=caller_provider,
        dispatch_id=dispatch_id,
        summary=summary,
        require_independent=require_independent,
        now=now,
    )


def valid_revision(value: str) -> bool:
    return re.fullmatch(r"[a-fA-F0-9]{7,64}", value.strip()) is not None


def sha_matches(observed: str, expected: str) -> bool:
    """Compare two valid commit IDs or abbreviations sharing at least seven hex digits."""
    obs, exp = observed.strip().lower(), expected.strip().lower()
    return bool(
        valid_revision(obs)
        and valid_revision(exp)
        and (obs.startswith(exp) or exp.startswith(obs))
    )


def _deployment_base(url: str) -> tuple[tuple[str, str, int], str] | None:
    origin = _normalized_http_origin(url)
    if origin is None:
        return None
    parsed = urlparse(url.strip())
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        return None
    return origin, parsed.path.rstrip("/")


def deployment_matches(
    record: Mapping[str, Any],
    expected_repo_commits: Mapping[str, str],
    *,
    frontend_repo: str = "",
    backend_repo: str = "",
    addresses: str = "[ui]",
    only: Collection[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Bind each affected repository to an actual observation on this one manifest.

    Only the full ID of the commit shows it: a shortened one can begin another commit's.
    `addresses` is the table of the settings that gives the application's addresses.
    `only` asks about these repositories: what is missing for another one is not said.
    """
    matches: dict[str, dict[str, Any]] = {}
    where = (
        f"{addresses}.version_url has to report it: beside that address no page counts."
        if record.get("version_url")
        else f"For a separate API, list its trusted origin in {addresses}.allowed_origins."
    )
    if not expected_repo_commits or record["repo"] not in expected_repo_commits:
        return {}, [
            f"deployment_commit_missing: no commit names the tree of {record['repo']}"
            " being closed, so its walkthrough cannot be shown to run it."
        ]
    observed = {
        role: str(record.get(f"deployed_{role}_sha") or "").strip().lower()
        for role in ("frontend", "backend")
    }
    roles = {"frontend": frontend_repo, "backend": backend_repo}
    if not any(roles.values()):
        revisions = {v for v in observed.values() if v}
        if len(expected_repo_commits) != 1 or (
            len(revisions) > 1
            and not sha_matches(observed["frontend"], observed["backend"])
        ):
            return {}, [
                "deployment_repo_mapping_required: set frontend_repo and backend_repo for the affected services."
            ]
        if not revisions:
            return {}, [f"deployment_revision_missing: no revision observed. {where}"]
        roles = {role: record["repo"] for role, value in observed.items() if value}
    errors: list[str] = []
    for repo, commit in expected_repo_commits.items():
        if only is not None and repo not in only:
            continue
        if not repo.strip() or not re.fullmatch(
            r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", commit
        ):
            errors.append(
                f"deployment_revision_invalid: {repo} requires a full landed commit."
            )
            continue
        if repo not in roles.values():
            errors.append(
                f"deployment_repo_mapping_required: no service mapped to {repo}."
            )
            continue
        for role, mapped in roles.items():
            if mapped != repo:
                continue
            obs = observed[role]
            if not obs:
                errors.append(
                    f"deployment_revision_missing: no observed {role} revision for {repo}. {where}"
                )
            elif len(obs) > len(commit) or not sha_matches(obs, commit):
                errors.append(
                    f"deployment_revision_mismatch: deployed {role} revision mismatch for {repo} against landed commit {commit}."
                )
            elif len(obs) < len(commit):
                errors.append(
                    f"deployment_revision_short: the deployed {role} of {repo} reports {obs}, the first {len(obs)} characters of a commit ID. Another commit can begin with them."
                )
            else:
                matches[role] = {
                    "repo": repo,
                    "landed_commit": commit,
                    "match": "full",
                    "length": len(obs),
                }
    return matches, errors


def _deployment_base_reasons(
    policy_base_url: str, captured_at: object, addresses: str
) -> list[str]:
    """Why a capture cannot be tied to the workspace's application address. Empty when it can."""
    base = _deployment_base(policy_base_url)
    if base is None:
        return [
            f"deployment_base_missing: set {addresses}.base_url to the application address before certifying a deployment."
        ]
    if _deployment_base(str(captured_at or "")) != base:
        return [
            f"deployment_base_mismatch: capture the application at {addresses}.base_url to certify this deployment."
        ]
    return []


def _deployment_source_reasons(
    policy_version_url: str, record: Mapping[str, Any], addresses: str
) -> list[str]:
    """Why the revision of a capture cannot be tied to the address the settings name for it. Empty when it can.

    Two deployments can have the application's address and differ in this one alone. So
    it decides which of them the revision is of.
    """
    if not (record.get("deployed_frontend_sha") or record.get("deployed_backend_sha")):
        # No revision was observed at all, which `deployment_matches` says.
        return []

    def place(url: str) -> tuple[object, ...]:
        parsed = urlparse(url.strip())
        path = parsed.path or "/"
        return _normalized_http_origin(url), path, parsed.params, parsed.query

    read = cast(str | None, record.get("version_url"))
    if read is None:
        return [
            "deployment_source_unrecorded: this walkthrough was recorded by an older"
            " build, which did not say where it read the revision. Capture it again."
        ]
    if place(read) == place(policy_version_url):
        return []
    if not policy_version_url.strip():
        return [
            "deployment_source_unnamed: this walkthrough read the revision at an"
            f" address the settings do not name. If that is the one to ask, set it as"
            f" {addresses}.version_url."
        ]
    return [
        f"deployment_source_mismatch: {addresses}.version_url is the address that says"
        " which revision runs, and this walkthrough did not read it there. Capture it"
        " again without another `--version-url`."
    ]


def deployment_shown(
    record: Mapping[str, Any],
    commits: Mapping[str, str],
    *,
    policy_base_url: str,
    policy_version_url: str,
    frontend_repo: str = "",
    backend_repo: str = "",
    addresses: str = "[ui]",
    only: Collection[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Whether this walkthrough shows these commits running at the workspace's application address.

    The same checks a required deployment is refused on, asked as a fact: the matches,
    and every reason the deployment is not shown. It reads nothing and refuses nothing.
    """
    matches, errors = deployment_matches(
        record,
        commits,
        frontend_repo=frontend_repo,
        backend_repo=backend_repo,
        addresses=addresses,
        only=only,
    )
    reasons = [
        *_deployment_base_reasons(policy_base_url, record.get("base_url"), addresses),
        *_deployment_source_reasons(policy_version_url, record, addresses),
        *errors,
    ]
    return matches, reasons


def save_walk(
    config: paths.HarnessPaths,
    workspace: Path,
    subject: str,
    walk: Mapping[str, Any],
    *,
    row: int | None = None,
) -> int:
    """Record one walk sent to Colophon, before it is sent, and again in the same ``row`` once proven."""
    with open_db(config, workspace, write=True) as conn:
        return conn.execute(
            "INSERT INTO walks VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE"
            " SET walk_json = excluded.walk_json, updated_at = excluded.updated_at"
            " RETURNING id",
            (row, subject, json.dumps(walk), int(time.time())),
        ).fetchone()[0]


def forget_walk(config: paths.HarnessPaths, workspace: Path, row: int) -> None:
    """Drop the record of a walk that was never sent."""
    with open_db(config, workspace, write=True) as conn:
        conn.execute("DELETE FROM walks WHERE id = ?", (row,))


def latest_walk(
    config: paths.HarnessPaths, workspace: Path, subject: str
) -> dict[str, Any] | None:
    with open_db(config, workspace) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT walk_json FROM walks WHERE subject = ? ORDER BY id DESC LIMIT 1",
                (subject,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None  # A store from before walks were recorded.
        return json.loads(row["walk_json"]) if row else None


def walks(
    config: paths.HarnessPaths, workspace: Path
) -> dict[str, list[dict[str, Any]]]:
    """Every run of this project's walks that is recorded here, by subject, the oldest first."""
    found: dict[str, list[dict[str, Any]]] = {}
    with open_db(config, workspace) as conn:
        if conn is None:
            return found
        try:
            rows = conn.execute(
                "SELECT subject, walk_json FROM walks ORDER BY id"
            ).fetchall()
        except sqlite3.OperationalError:
            return found  # A store from before walks were recorded.
        for row in rows:
            found.setdefault(row["subject"], []).append(json.loads(row["walk_json"]))
        return found


def latest_walkthrough_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str = "",
    tree_sha: str = "",
    work_id: str = "",
    contract_gen: int | None = None,
    walkthrough_id: str = "",
    trees: Collection[tuple[str, str]] = (),
) -> dict[str, Any] | None:
    """Return the most recent walkthrough receipt matching all provided scope filters.

    `trees` are repositories with a tree of each: a receipt of any of them matches.
    """
    with open_db(config, workspace, write=False) as conn:
        if conn is None:
            return None
        try:
            if walkthrough_id.strip():
                row = conn.execute(
                    "SELECT * FROM walkthrough_receipts WHERE walkthrough_id = ?",
                    (walkthrough_id.strip(),),
                ).fetchone()
            else:
                clauses: list[str] = []
                params: list[Any] = []
                if repo.strip():
                    clauses.append("repo = ?")
                    params.append(repo.strip())
                if tree_sha.strip():
                    clauses.append("tree_sha = ?")
                    params.append(tree_sha.strip())
                if work_id.strip():
                    clauses.append("work_id = ?")
                    params.append(work_id.strip())
                if contract_gen is not None:
                    clauses.append("contract_gen = ?")
                    params.append(int(contract_gen))
                if trees:
                    clauses.append(
                        "(repo, tree_sha) IN (SELECT json_extract(value, '$[0]'),"
                        " json_extract(value, '$[1]') FROM json_each(?))"
                    )
                    params.append(json.dumps(sorted(trees)))
                where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                row = conn.execute(
                    f"""SELECT * FROM walkthrough_receipts
                        {where_sql}
                        ORDER BY created_at DESC, attempt_seq DESC, rowid DESC LIMIT 1""",
                    tuple(params),
                ).fetchone()
        except sqlite3.Error:
            return None
        return None if row is None else _row_to_walkthrough_receipt(row)


# harness: commands-about item
def lookup_fresh_walkthrough_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    repo: str,
    tree_sha: str,
    work_id: str = "",
    contract_gen: int | None = None,
    tree_commits: Mapping[str, str] | None = None,
    require_deployed: Collection[str] = (),
    policy_base_url: str = "",
    policy_version_url: str = "",
    frontend_repo: str = "",
    backend_repo: str = "",
    addresses: str = "[ui]",
    expected_environment: str = "",
    expected_frontend_sha: str = "",
    expected_backend_sha: str = "",
    expected_deployment_id: str = "",
    require_assertions: bool = True,
    require_certified_sandbox: bool = True,
    require_evaluator: bool = False,
    max_age_s: int = DEFAULT_RECEIPT_MAX_AGE_S,
    now: int | None = None,
    _history: Sequence[sqlite3.Row] | None = None,
    _snapshot: CaptureSnapshot | None = None,
    _runs: RunModels | None = None,
    _verdicts: Mapping[tuple[str, str], TreeVerdict] | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate whether the latest walkthrough receipt satisfies deployment, assertion, artifact, and evaluator invariants.

    The receipt that comes back says in `evaluation_counts` whether it carries the
    pass of an independent judge of its item, and in `evaluation_note` why a recorded
    pass does not count. A pass that does not count is nobody's evaluation and takes
    nothing from what the walkthrough shows: it blocks only with `require_evaluator`.

    `require_deployed` are the repositories whose commit in `tree_commits` it has to show
    running at the application's address. Without them no deployment is asked for.
    """
    ts = int(time.time()) if now is None else now
    if _snapshot and _snapshot.latest_id != _snapshot.record["walkthrough_id"]:
        return None, [
            f"Walkthrough receipt was superseded by newer walkthrough {_snapshot.latest_id}."
        ]
    rec = (
        _snapshot.record
        if _snapshot
        else latest_walkthrough_receipt(
            config,
            workspace,
            repo=repo,
            tree_sha=tree_sha,
            work_id=work_id,
            contract_gen=contract_gen,
        )
    )
    if rec is None:
        return None, [
            f"No walkthrough proof receipt found for {repo or work_id} @ tree {tree_sha[:12]}."
        ]

    reasons: list[str] = []
    if ts - int(rec["created_at"]) > max_age_s:
        reasons.append(
            f"Walkthrough receipt {rec['walkthrough_id']} is stale (older than {max_age_s}s)."
        )
    if rec["state"] != "captured" or not rec["ok"]:
        reasons.append(
            f"Latest walkthrough receipt {rec['walkthrough_id']} did not pass (state={rec['state']!r})."
        )
    if require_certified_sandbox and not rec["certified_eligible"]:
        reasons.append(
            f"Walkthrough receipt {rec['walkthrough_id']} ran without Chromium sandboxing (not eligible for certification)."
        )
    if work_id.strip() and rec["work_id"] != work_id.strip():
        reasons.append(
            f"Walkthrough receipt {rec['walkthrough_id']} belongs to work item {rec['work_id']!r} (expected {work_id.strip()!r})."
        )
    if contract_gen is not None and int(rec["contract_gen"]) != int(contract_gen):
        reasons.append(
            f"Walkthrough receipt {rec['walkthrough_id']} belongs to contract generation v{rec['contract_gen']} (expected v{contract_gen})."
        )
    if (
        expected_environment
        and rec["environment"].lower() != expected_environment.strip().lower()
    ):
        reasons.append(
            f"Walkthrough environment mismatch: got {rec['environment']!r}, expected {expected_environment!r}."
        )
    # The address refuses only where a deployment must be shown. A revision or a
    # deployment ID the caller names is compared, below, with what was recorded.
    if require_deployed:
        _, lacking = deployment_shown(
            rec,
            tree_commits or {},
            policy_base_url=policy_base_url,
            policy_version_url=policy_version_url,
            frontend_repo=frontend_repo,
            backend_repo=backend_repo,
            addresses=addresses,
            only=require_deployed,
        )
        # Every service the settings map to one of them has to run its commit. One that
        # does says nothing about another.
        reasons.extend(lacking)
    if expected_frontend_sha and not sha_matches(
        rec["deployed_frontend_sha"], expected_frontend_sha
    ):
        reasons.append(
            f"Walkthrough deployed frontend revision mismatch: got {rec['deployed_frontend_sha'] or '(unbound)'}, expected {expected_frontend_sha}."
        )
    if expected_backend_sha and not sha_matches(
        rec["deployed_backend_sha"], expected_backend_sha
    ):
        reasons.append(
            f"Walkthrough deployed backend revision mismatch: got {rec['deployed_backend_sha'] or '(unbound)'}, expected {expected_backend_sha}."
        )
    if (
        expected_deployment_id
        and rec["deployment_id"] != expected_deployment_id.strip()
    ):
        reasons.append(
            f"Walkthrough deployment_id mismatch: got {rec['deployment_id'] or '(unbound)'}, expected {expected_deployment_id}."
        )
    assertions = cast(list[dict[str, Any]], rec.get("assertions", []))
    if require_assertions and not assertions:
        reasons.append(
            f"Walkthrough receipt {rec['walkthrough_id']} has zero evaluated assertions (empty assertion set cannot establish success)."
        )
    failed_a = [a for a in assertions if not a.get("ok")]
    if failed_a:
        reasons.append(
            f"Walkthrough receipt {rec['walkthrough_id']} has {len(failed_a)} failed assertion(s): "
            + ", ".join(str(a.get("id") or a.get("kind")) for a in failed_a[:4])
        )
    # A recorded pass that does not count is nobody's evaluation. The walkthrough still
    # shows what it shows: why the pass does not count blocks only a caller that
    # requires the evaluator.
    independent = False
    uncounted: list[str] = []
    if (
        rec["review_verdict"] == "pass"
        and rec["dispatch_id"]
        and rec.get("evaluator_identity_source") != "self_declared"
    ):
        uncounted.append(
            f"evaluation_not_counted: walkthrough {rec['walkthrough_id']} was passed"
            " before a reviewer's identity was recorded, so its pass does not count."
            " Capture a new walkthrough of this item (`harness ui walkthrough --work"
            f" {rec['work_id'] or '<ID>'} --url <url> --flow <flow.json>`) and ask for"
            " its evaluation (`harness consult --mode evaluate --work-id"
            f" {rec['work_id'] or '<ID>'} --walkthrough-receipt <its id>`)."
        )
    elif rec["review_verdict"] == "pass" and rec["dispatch_id"]:
        try:
            producers = evaluation_producers(
                config, workspace, rec, _history, _runs=_runs
            )
            assignment = (
                _snapshot.dispatch
                if _snapshot
                else get_review_dispatch(config, workspace, rec["dispatch_id"])
            )
            problem = _verdict_problem(rec, assignment, producers)
            independent = not problem
            if problem:
                uncounted.append(
                    f"evaluator_not_independent: {_problem_note(problem, 'evaluation')}."
                )
        except HarnessError as exc:
            if exc.code not in (
                "work_contract_changed",
                "work_provenance_incomplete",
                "review_dispatch_mismatch",
            ):
                raise
            uncounted.append(
                f"{exc.code}: cannot establish evaluator independence. {provenance_remedy(exc)}"
            )
        if not independent:
            uncounted.append(
                "evaluator_not_independent: walkthrough lacks a matching independent evaluator assignment and run."
            )
    if rec["review_verdict"] == "fail":
        reasons.append(
            f"Walkthrough receipt {rec['walkthrough_id']} was rejected by evaluator ({rec['reviewer_provider']}): {rec['review_summary'] or 'CHANGES_REQUESTED'}."
        )
    else:
        standing = standing_rejection(
            config,
            workspace,
            kind="evaluate",
            repo=rec["repo"],
            tree_sha=rec["tree_sha"],
            capture=rec,
            holds=independent,
            work_id=work_id.strip() or rec["work_id"],
            _verdicts=_verdicts,
        )
        if standing is not None:
            reasons.append(f"Earlier {standing.reason()}")
    if rec["review_verdict"] == "pass" and not rec["dispatch_id"]:
        uncounted.append(
            "Advisory walkthrough verdict cannot establish evaluator approval."
        )
    if require_evaluator:
        reasons.extend(uncounted)
        if rec["review_verdict"] != "pass":
            reasons.append(
                f"Walkthrough receipt {rec['walkthrough_id']} lacks independent evaluator approval (review_verdict={rec['review_verdict']!r})."
            )
    arts_ok, art_errs = verify_walkthrough_artifacts_on_disk(rec)
    if not arts_ok:
        reasons.extend(art_errs)
    if reasons:
        return None, reasons
    return {
        **rec,
        "evaluation_counts": independent,
        "evaluation_note": uncounted[0] if uncounted else "",
    }, []
