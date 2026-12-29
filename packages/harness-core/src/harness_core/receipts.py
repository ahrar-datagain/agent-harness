"""Deterministic Tree-SHA Verification Receipts and flake history.

Keys verification receipts by `(canonical_workspace, repo, git_tree_sha, targets_hash,
files_digest, policy_hash)` in SQLite WAL so `harness verify-changed` and `harness land-check` can:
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
import subprocess
import time
import warnings
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast
from urllib.parse import unquote

from harness_core import (
    files,
    fs,
    paths,
    radar,
    sensors,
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
_PRUNE_STRIDE: Final = 100
_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
_UNKNOWN_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"", "unknown", "none", "null", "local", "default"}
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

CREATE INDEX IF NOT EXISTS visual_rejected
  ON visual_receipts(repo, tree_sha, created_at) WHERE review_verdict='fail';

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


RULES: Final = {
    "receipts_go_in_order": """BEFORE DELETE ON receipts
      WHEN EXISTS (SELECT 1 FROM receipts WHERE rowid < OLD.rowid)
      BEGIN SELECT RAISE(IGNORE); END"""
}


def put_rules_in(conn: sqlite3.Connection, rules: Mapping[str, str]) -> None:
    """Give a store its rules, in the caller's transaction."""
    for name, rule in rules.items():
        # harness: allow-loop-io a fixed, short list of schema statements
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {rule}")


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
            conn.execute("BEGIN IMMEDIATE")
            has = {r["name"] for r in conn.execute("PRAGMA table_info(receipts)")}
            for column, kind in (
                ("unselected_importers", "INTEGER"),
                ("proof_plan_json", "TEXT"),
                ("trees_json", "TEXT"),
            ):
                if column not in has:
                    # harness: allow-loop-io a fixed, short list of schema statements
                    conn.execute(f"ALTER TABLE receipts ADD COLUMN {column} {kind}")
            put_rules_in(conn, RULES)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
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
    """The first line keeps these keys apart from those of older readers, which know no signed plans. A file that is refused is
    another state than none, so what was proven with either isn't taken for the other."""
    ws = workspace.resolve()
    h = hashlib.sha256()
    h.update(b"mapped-inputs-v2\n")
    h.update(("rules:" + ",".join(sensors.ALL_RULES) + "\n").encode("utf-8"))
    for root in (ws, radar.canonical_workspace(ws)):
        if os.path.lexists(root / sensors.CONFIG):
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
    """What is gone is taken out before the rest goes in with `--replace`. So a tracked folder can become a file or a link, also
    one to a folder, without a clash in the index or "beyond a symbolic link" errors."""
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


def _git_object_id(repo: Path, ref: str, kind: str) -> str | None:
    """The ID of the commit or tree a ref names here. A ref is never read as an option."""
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
        return None
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def git_tree_sha_for_commit(repo: Path, ref: str = "HEAD") -> str | None:
    """Read the exact git tree SHA of a committed ref (e.g. a branch or worktree HEAD)."""
    return _git_object_id(repo, ref, "tree")


def targets_hash_for(targets: Sequence[str]) -> str:
    """Deterministic target-selection digest shared by verification receipts and landing checks."""
    sorted_targets = sorted(set(targets))
    return _sha256_bytes(
        json.dumps(sorted_targets, separators=(",", ":")).encode("utf-8")
    )[:32]


def canonical_repo_key(repo: Path, workspace: Path) -> str:
    """Return a stable repository identifier shared across root checkouts and linked worktrees."""
    return radar.repo_key(repo, workspace)


_FOLDERS_ON_A_LINE: Final = 100_000
"""So much of a command line the folders may take. Beyond it Git lists the whole repository instead."""


def _tracked_under(repo: Path, folders: Collection[str]) -> list[str]:
    """The tracked files in these folders of a repository, by one command. None where Git does not say. A folder's name is a
    name: `[id]` is no pattern."""
    if not (repo / ".git").exists():
        return []
    fits = sum(len(os.fsencode(name)) + 1 for name in folders) <= _FOLDERS_ON_A_LINE
    asked = sorted(folders) if fits else ["."]
    try:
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
    Behind a link the files are those of the folder that it leads to, and the links are entries too. Tracked files count also if
    they are gone, so that a deletion in the folder shows.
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
            for repo in repos:
                if full.is_relative_to(repo):
                    folders.setdefault(repo, set()).add(
                        full.relative_to(repo).as_posix()
                    )
        else:
            expanded.add(clean)
    for repo, under in folders.items():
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


def files_by_repository(workspace: Path, files: Sequence[str]) -> dict[str, list[str]]:
    """These files by the key of the repository each lies in now. Git is asked nothing.

    A file in no repository is under "", and so is a folder that holds one. A file with a link in its path lies in the repository of
    each link and where it leads."""
    ws = workspace.resolve()
    root = str(ws)
    keys = {
        str(repo): canonical_repo_key(repo, ws) for repo in radar.discover_repos(ws)
    }
    above_a_repository = {str(up) for repo in keys for up in Path(repo).parents}

    @functools.cache
    def owner_of(at: str) -> str:
        """The repository this path lies in: the nearest one above it. Empty for none."""
        if at in keys:
            return at
        up = os.path.dirname(at)
        return "" if up == at else owner_of(up)

    @functools.cache
    def links_to(at: str) -> tuple[str, ...]:
        """Each link among the folders down to a path and the path itself."""
        up = os.path.dirname(at)
        before = () if at == root or up == at else links_to(up)
        return (*before, at) if os.path.islink(at) else before

    by_repo: dict[str, list[str]] = {}
    for file in files:
        at, seen, lies = os.path.normpath(f"{root}/{file}"), set[str](), set[str]()
        while True:
            link = next((one for one in links_to(at) if one not in seen), None)
            place = at if link is None else link
            owner = "" if place in above_a_repository else owner_of(place)
            lies.add(keys[owner] if owner else "")
            if link is None:
                break
            seen.add(link)
            to = os.path.join(os.path.dirname(link), os.readlink(link))
            at = os.path.normpath(to + at[len(link) :])
        for key in lies:
            by_repo.setdefault(key, []).append(file)
    return by_repo


# Everything recorded before the first row that still has days left, or everything.
_PAST_ITS_DAYS: Final = """DELETE FROM {0} WHERE rowid < COALESCE(
  (SELECT rowid FROM {0} WHERE created_at >= ? ORDER BY rowid LIMIT 1),
  9223372036854775807)"""


def _prune_conn(conn: sqlite3.Connection, *, now: int) -> None:
    """Remove the runs that are past their days, oldest recorded first.

    A run is judged in the order it was recorded, so it goes in that
    order too: none goes while one recorded before it stays. After the clock has stepped
    back, a failure carries an earlier time than the pass before it.
    Removed by its time it would go first, and that pass would count again. A row whose
    time does not fit its place is therefore kept longer, never less long.
    """
    cutoff = now - RETENTION_DAYS * 86_400
    conn.execute(_PAST_ITS_DAYS.format("receipts"), (cutoff,))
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


def _proof_fields(row: sqlite3.Row) -> dict[str, Any]:
    """Older versions leave the column out, even if an upgrade has added it already."""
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
    """Persist a verification attempt and step history in one SQLite transaction. The fingerprint can come again, but each run
    is a new attempt. One that came to no end, by a timeout or a missing runner, stays on the receipt and teaches nothing about
    flaky tests. Receipts without steps are cleared by their own number, or they would grow for ever."""
    ts = int(time.time()) if now is None else now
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
        if s.get("status", "failed") in ("passed", "failed")
    ]

    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        try:
            conn.execute(
                """INSERT INTO receipts(receipt_id, repo, tree_sha, targets_hash, files_digest, policy_hash,
                     run_tests, ok, targets_json, sensor_findings_json, steps_json,
                     duration_ms, thread_id, provider, created_at, unselected_importers, proof_plan_json,
                     trees_json
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
    By now Git may be able to read a tree that it couldn't read then, so a new run can be worth more. A file outside the run may
    lower the grade, but never turns off the check against the tests that are required now.
    """
    if not rec["run_tests"]:
        return "no_executed_tests" if require_tests else ""
    if not receipt_has_executed_tests(rec):
        return "no_executed_tests"
    from harness_core import proof_plan, verify, verify_plan

    plan: dict[str, Any] = rec.get("proof_plan") or {}
    if plan.get("reason") == proof_plan.GIT_UNAVAILABLE:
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
) -> dict[str, Any] | None:
    """Return the latest receipt for this exact fingerprint iff it is fresh, passing, and satisfies `require_tests`.

    Always selects the latest attempt across ALL modes first (never filtering on `ok = 1` or `run_tests = 1`
    in SQL) so a newer failure — even from a `--no-tests` run — strictly invalidates any earlier passing receipt.
    Local steps can answer what ran in this checkout. They cannot establish proof of the tree.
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
            if row is None or int(row["ok"]) != 1 or int(row["created_at"]) < cutoff:
                return None
            if _failed_later(conn, workspace, [row]):
                return None
        except sqlite3.Error:
            return None
        rec = _row_to_receipt(row)
    refused = receipt_refusal(
        workspace,
        rec,
        require_tests=require_tests,
        expected=expected,
        local_steps=fingerprint if allow_local_steps else None,
    )
    return None if refused else rec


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
    A store that no version with the newer columns has written to is read as it is. A run of several repositories has one name
    for all of them, and under that one every file counts.
    """
    if not rows:
        return {}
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
_TWO_VENDOR_HOSTS: Final[dict[str, frozenset[str]]] = {
    "antigravity": frozenset({"google", "anthropic"}),
    "agy": frozenset({"google", "anthropic"}),
}
"""Only a known model of a vendor says which family a record there has. Without one it is unknown."""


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


def is_known_provider(name: str) -> bool:
    """Return True iff `name` is a recognised host (never blank/unknown/unlisted/multi-model router).

    Its family can still depend on the model: see `resolve_model_families`.
    """
    return _host_vendors(name) is not None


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
                "fix": "Inspect the failing step output below, fix the defect, and re-run `harness verify-changed`.",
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
                        "Hand in fresh pictures of the default routes with `harness ui attach` and have them read with `harness consult --visual`.",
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
        "base_url": str(row["base_url"]),
        "routes": cast(list[str], json.loads(str(row["routes_json"]))),
        "captures": cast(list[dict[str, Any]], json.loads(str(row["captures_json"]))),
        "spec_refs": cast(list[dict[str, Any]], json.loads(str(row["spec_refs_json"]))),
        "thread_id": str(row["thread_id"]),
        "created_at": int(row["created_at"]),
    }


_VIEWPORT_DIM_RE: Final = re.compile(r"^(\d{3,4})x(\d{3,4})$")


def png_size(data: bytes) -> tuple[int, int] | None:
    """Width and height out of the head of a PNG, or None for any other file."""
    if data[:8] != _PNG_SIGNATURE or data[12:16] != b"IHDR" or len(data) < 24:
        return None
    return int.from_bytes(data[16:20]), int.from_bytes(data[20:24])


def fold_dims_match_viewport(width: int, height: int, viewport: str) -> bool:
    m = _VIEWPORT_DIM_RE.match(viewport.strip().lower())
    if not m:
        return width > 0 and height > 0
    vw, vh = int(m.group(1)), int(m.group(2))
    return any(width == vw * dpr and height == vh * dpr for dpr in (1, 2, 3))


def pictures_gone(captures: Sequence[Mapping[str, Any]]) -> list[str]:
    """Which pictures of a receipt aren't on this disk any more, in words."""
    shots = [(c["route"], str(s["path"])) for c in captures for s in c["screenshots"]]
    return [
        f"The picture of {route} isn't there any more: {path}."
        for route, path in shots
        if not Path(path).is_file()
    ]


def _prune_visual_receipts(
    conn: sqlite3.Connection,
    config: paths.HarnessPaths,
    workspace: Path,
    now: int,
) -> None:
    stale_ids = {
        str(r["visual_id"])
        for r in conn.execute(
            """SELECT visual_id FROM (
                 SELECT visual_id, created_at,
                        ROW_NUMBER() OVER (PARTITION BY repo ORDER BY created_at DESC, rowid DESC) AS rn
                 FROM visual_receipts
               ) WHERE created_at < ? OR rn > ?""",
            (now - RETENTION_DAYS * 86400, MAX_VISUAL_RECEIPTS),
        )
    }
    if stale_ids:
        _remove_artifacts(
            config, visual_proof_dir(config, workspace), stale_ids, "vis-"
        )
        conn.execute(
            "DELETE FROM visual_receipts WHERE visual_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(stale_ids)),),
        )


def save_visual_receipt(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: radar.Actor,
    *,
    visual_id: str,
    fingerprint: TreeFingerprint,
    base_url: str,
    routes: Sequence[str],
    captures: Sequence[Mapping[str, Any]],
    spec_refs: Sequence[Mapping[str, Any]],
    author_provider: str,
    now: int,
) -> dict[str, Any]:
    """Keep the pictures of the changed pages for this tree. The table still has the columns for a verdict on them, because an
    older release that somebody goes back to makes an index of them."""
    with open_db(config, workspace, write=True) as conn:
        assert conn is not None
        added = conn.execute(
            """INSERT INTO visual_receipts(
                 visual_id, repo, tree_sha, targets_hash, policy_hash,
                 base_url, routes_json, captures_json, spec_refs_json,
                 ok, author_provider, thread_id, created_at, updated_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?) RETURNING *, rowid AS number""",
            (
                visual_id,
                fingerprint.repo,
                fingerprint.tree_sha,
                fingerprint.targets_hash,
                fingerprint.policy_hash,
                base_url,
                json.dumps(
                    sorted({_normalize_visual_route(r) for r in routes}),
                    separators=(",", ":"),
                ),
                json.dumps(list(captures), separators=(",", ":")),
                json.dumps(list(spec_refs), separators=(",", ":")),
                author_provider,
                actor.thread_id,
                now,
                now,
            ),
        ).fetchone()
        if added["number"] % _PRUNE_STRIDE == 0:
            _prune_visual_receipts(conn, config, workspace, now)
        return _row_to_visual_receipt(added)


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
    """True if concrete path `concrete` matches a Next.js dynamic route template like `/orders/[id]` or `/docs/[...slug]`. Up to
    two rounds of percent-encoding are taken off, so neither `/accounts/%5Bid%5D` nor `%255Bid%255D` gets past: a real route
    never has such brackets. `[[...slug]]` also fits nothing at all, and `[...slug]` needs one part at least."""
    t_norm = _normalize_visual_route(template)
    decoded = concrete
    for _ in range(2):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    c_norm = _normalize_visual_route(decoded)
    t_segs = [s for s in t_norm.strip("/").split("/") if s]
    c_segs = [s for s in c_norm.strip("/").split("/") if s]
    if any("[" in s or "]" in s for s in c_segs) or "[" in concrete or "]" in concrete:
        return False
    i = 0
    j = 0
    while i < len(t_segs):
        seg = t_segs[i]
        if seg.startswith("[[...") and seg.endswith("]]"):
            return True
        if seg.startswith("[...") and seg.endswith("]"):
            return j < len(c_segs)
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
    max_age_s: int = DEFAULT_RECEIPT_MAX_AGE_S,
    now: int | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """The newest pictures of this tree if they show every page that is asked for, and else what is missing."""
    ts = int(time.time()) if now is None else now
    rec = latest_visual_receipt(config, workspace, repo=repo, tree_sha=tree_sha)
    if rec is None:
        return None, [
            f"No visual proof receipt found for {repo} @ tree {tree_sha[:12]}."
        ]
    receipt = f"Visual receipt {rec['visual_id']}"
    reasons: list[str] = []
    if ts - rec["created_at"] > max_age_s:
        reasons.append(f"{receipt} is stale (older than {max_age_s}s).")
    captures = cast(list[dict[str, Any]], rec["captures"])
    reasons.extend(pictures_gone(captures))

    shown: dict[str, dict[str, set[str]]] = {}
    for cap in captures:
        kinds = {str(s["kind"]) for s in cap["screenshots"]}
        if "fold" in kinds:
            route = _normalize_visual_route(str(cap["route"]))
            shown.setdefault(route, {})[str(cap["viewport"]).strip().lower()] = kinds
    sizes = sorted({v.strip().lower() for v in required_viewports if v.strip()})
    specs = {_normalize_visual_route(r) for r in required_spec_routes if r.strip()}
    missing: dict[str, list[str]] = {"routes": [], "sizes": [], "specs": []}
    for route in sorted({_normalize_visual_route(r) for r in required_routes}):
        at = shown.get(route, {})
        if not at:
            missing["routes"].append(route)
            continue
        missing["sizes"] += [f"{route}@{size}" for size in sizes if size not in at]
        if route in specs:
            missing["specs"] += [
                f"{route}@{size}"
                for size in sizes or sorted(at)
                if size in at and "spec" not in at[size]
            ]
    for template in sorted(
        {_normalize_visual_route(r) for r in required_dynamic_routes}
    ):
        there = {
            size
            for route, at in shown.items()
            if dynamic_template_matches(template, route)
            for size in at
        }
        if not there:
            missing["routes"].append(template)
            continue
        missing["sizes"] += [
            f"{template}@{size}" for size in sizes if size not in there
        ]
    for what, said in (
        ("routes", "does not cover required route(s)"),
        ("sizes", "is missing required viewport capture(s)"),
        (
            "specs",
            "is missing configured Colophon design-spec comparison for route(s)",
        ),
    ):
        if missing[what]:
            reasons.append(f"{receipt} {said}: " + ", ".join(missing[what]))
    return (None, reasons) if reasons else (rec, [])


def _artifact_info(area: fs.SafeDir, name: str, prefix: str) -> os.stat_result | None:
    """Some old receipts point at a link. That link and what it leads to stay, and the record that has run out can still be
    retired."""
    if not name.startswith(prefix) or "/" in name or "\\" in name or ".." in name:
        raise HarnessError("receipt_artifact_invalid")
    try:
        return area.info(name, directory=True)
    except HarnessError as exc:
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
    """The last walk recorded for this subject. A store from before walks were recorded has none."""
    with open_db(config, workspace) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT walk_json FROM walks WHERE subject = ? ORDER BY id DESC LIMIT 1",
                (subject,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        return json.loads(row["walk_json"]) if row else None


def walk_builds(
    config: paths.HarnessPaths,
    workspace: Path,
    subject: str,
    tenant: str,
    site: str,
    version: str,
) -> set[tuple[str, str]]:
    """All builds previously declared for these exact bytes, even across a retry without --ran."""
    with open_db(config, workspace) as conn:
        if conn is None:
            return set()
        rows = conn.execute(
            """SELECT DISTINCT b.value ->> 0, b.value ->> 1
               FROM walks w CROSS JOIN json_each(w.walk_json, '$.ran') b
               WHERE w.subject = ? AND w.walk_json ->> 'state' = 'proven'
                 AND w.walk_json ->> 'workspace' = ? AND w.walk_json ->> 'site_id' = ?
                 AND w.walk_json ->> 'version_id' = ?""",
            (subject, tenant, site, version),
        )
        return {(repo, commit) for repo, commit in rows}


def walk_pins(
    config: paths.HarnessPaths,
    workspace: Path,
    subject: str,
    tenant: str,
    site: str,
    version: str,
) -> dict[tuple[str, str], dict[str, tuple[bool, int]]]:
    """Each pin used for a site and outcome, whether it showed this version, and its first ticket revision."""
    found: dict[tuple[str, str], dict[str, tuple[bool, int]]] = {}
    with open_db(config, workspace) as conn:
        if conn is not None:
            rows = conn.execute(
                """SELECT s.value ->> 'ticket', s.value ->> 'outcome', coalesce(s.value ->> 'pin_version', ''),
                          max(w.walk_json ->> 'version_id' = ?), min(s.value ->> 'version')
                   FROM walks w CROSS JOIN json_each(w.walk_json, '$.shows') s
                   WHERE w.subject = ? AND w.walk_json ->> 'state' = 'proven'
                     AND w.walk_json ->> 'workspace' = ? AND w.walk_json ->> 'site_id' = ?
                   GROUP BY 1, 2, 3""",
                (version, subject, tenant, site),
            )
            for ticket, outcome, first, same, revision in rows:
                found.setdefault((ticket, outcome), {})[first] = bool(same), revision
    return found


def share_walk_builds(
    pages: Collection[dict[str, Any]], reported: Iterable[tuple[str, str]] = ()
) -> None:
    """Give each record of the same site version the full set of repository and build pairs."""
    builds = {(repo, oid) for repo, oid in reported}
    for page in pages:
        builds.update((repo, oid) for repo, oid in page.get("ran", ()))
    if builds:
        ran = [list(pair) for pair in sorted(builds)]
        for page in pages:
            page["ran"] = ran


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
            return found
        versions: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for row in rows:
            walk = json.loads(row["walk_json"])
            found.setdefault(row["subject"], []).append(walk)
            if (
                walk.get("state") == "proven"
                and walk.get("workspace")
                and walk.get("site_id")
                and walk.get("version_id")
            ):
                key = walk["workspace"], walk["site_id"], walk["version_id"]
                versions.setdefault(key, []).append(walk)
        for same in versions.values():
            if len(same) > 1:
                share_walk_builds(same)
        return found
