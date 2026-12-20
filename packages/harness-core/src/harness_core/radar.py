"""Live git-aware shared-checkout radar, auto-brief, safe landing check, and advisory hooks.

Designed for shared-checkout multi-agent autonomy:
- Direct human/T3-steerable thread identities (no opaque 64-char actor hashes).
- Constant O(1) batched SQLite queries for 1 or 1,000 claimed paths.
- Multi-repo discovery (handles both single repos and nested workspace folders).
- Zero PreToolUse denials: strictly advisory SessionStart/PostToolUse/PreInvocation cues.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, paths
from harness_core.errors import HarnessError

EVENTS: Final[tuple[str, ...]] = ("PostToolUse", "SessionStart", "SessionEnd")
ACP_EVENTS: Final[tuple[str, ...]] = ("PreInvocation", "PostToolUse", "SessionStart")
DEFAULT_LEASE_MINUTES: Final = 240
DEFAULT_SCRATCH_WARN_MB: Final = 256
DEFAULT_SCRATCH_AGE_HOURS: Final = 12
DEFAULT_SCRATCH_CACHE_SECONDS: Final = 600
_MAX_SCRATCH_ENTRIES: Final = 2000
_MAX_WHISPER_BYTES: Final = 512 * 1024
_WHISPER_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sh", ".bash"}
)
_SHELL_TOOLS: Final[frozenset[str]] = frozenset(
    {"Bash", "run_command", "exec_command", "shell", "Shell"}
)
_READONLY_CMD_RE: Final = re.compile(
    r"^\s*(?:cd\s+[^;&|]+&&\s*)?(?:git\s+(?:status|log|diff|show|branch|rev-parse|ls-files|remote|tag)\b|"
    r"ls\b|cat\b|head\b|tail\b|rg\b|grep\b|fd\b|find\b|pwd\b|echo\b|which\b|stat\b|wc\b|"
    r"(?:\S+/)?harness\b|pytest\b|\.venv/bin/pytest\b)"
)
_SHELL_CLAIM_MAX_AGE_S: Final = 15.0
_SHELL_CLAIM_LIMIT: Final = 20
_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build", ".next"}
)
_IGNORE_SHM_PREFIXES: Final[tuple[str, ...]] = (
    "org.chromium.",
    ".org.chromium.",
    ".com.google.Chrome.",
    "sem.",
    "pulse-",
    "jack-",
    "pipewire-",
    "wayland-",
)

_DDL: Final = """
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS threads(
  thread_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  goal TEXT NOT NULL DEFAULT '',
  updated_at INTEGER NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS claims(
  path TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  claimed_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  source TEXT NOT NULL DEFAULT 'manual',
  PRIMARY KEY(path, thread_id)
) STRICT;
CREATE INDEX IF NOT EXISTS claims_by_thread ON claims(thread_id, updated_at);
CREATE INDEX IF NOT EXISTS claims_by_expiry ON claims(updated_at);
"""


@dataclass(frozen=True)
class Actor:
    thread_id: str
    provider: str
    steerable: bool


@dataclass(frozen=True)
class DirtyEntry:
    path: str
    repo: str
    code: str  # two-char git porcelain status (e.g. ' M', '??', 'M ')


@dataclass(frozen=True)
class RepoStatus:
    name: str
    path: Path
    branch: str
    dirty: tuple[DirtyEntry, ...]
    is_worktree: bool = False
    upstream_ref: str = ""
    upstream_behind: int = 0


@dataclass(frozen=True)
class ClaimRecord:
    path: str
    thread_id: str
    provider: str
    goal: str
    source: str
    claimed_at: int
    updated_at: int


@dataclass(frozen=True)
class ScratchWarning:
    path: str
    size_mb: float
    age_hours: float


def current_actor(
    env: Mapping[str, str] | None = None,
    *,
    session_id: object = None,
) -> Actor:
    """Resolve a direct, human-readable session/thread ID (preferring T3CODE_THREAD_ID)."""
    e = os.environ if env is None else env
    t3 = e.get("T3CODE_THREAD_ID", "").strip()
    if t3:
        provider = _infer_provider(e)
        return Actor(thread_id=t3, provider=provider, steerable=True)
    for key, provider in (
        ("CODEX_THREAD_ID", "codex"),
        ("CODEX_SESSION_ID", "codex"),
        ("CLAUDE_CODE_SESSION_ID", "claude"),
        ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
    ):
        val = e.get(key, "").strip()
        if val:
            return Actor(thread_id=val, provider=provider, steerable=False)
    if isinstance(session_id, str) and session_id.strip():
        return Actor(thread_id=session_id.strip(), provider="agent", steerable=False)
    return Actor(thread_id=f"shell:{os.getpid()}", provider="shell", steerable=False)


def _infer_provider(env: Mapping[str, str]) -> str:
    if env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID"):
        return "codex"
    if env.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    return "t3"


def _main_repo_from_gitdir(repo: Path) -> Path | None:
    """Resolve a linked git worktree's `.git` file back to its main repository root (0 subprocesses)."""
    dotgit = repo / ".git"
    if not dotgit.is_file():
        return None
    try:
        first_line = (
            dotgit.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        )
    except OSError, IndexError:
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    raw_dir = first_line.split(":", 1)[1].strip()
    if not raw_dir:
        return None
    gitdir = Path(raw_dir)
    if not gitdir.is_absolute():
        gitdir = (repo / gitdir).resolve()
    else:
        gitdir = gitdir.resolve()
    parts = gitdir.parts
    for idx in range(len(parts) - 2, -1, -1):
        if parts[idx] == ".git" and parts[idx + 1] == "worktrees":
            if idx == 0:
                return None
            return Path(*parts[:idx]).resolve()
    return None


def canonical_workspace(root: Path) -> Path:
    """Resolve linked git worktrees and multi-repo T3 Task Folders to their canonical repo/workspace root."""
    r = root.resolve()
    if (r / ".git").is_file():
        return _main_repo_from_gitdir(r) or r
    if (r / ".git").is_dir():
        return r
    # Multi-repo T3 Task Folder: child repos are linked worktrees pointing back to sibling repos
    # under one canonical parent workspace folder.
    for child in _child_git_repos(r):
        if (child / ".git").is_file():
            main_child = _main_repo_from_gitdir(child)
            if main_child is not None and main_child.name == child.name:
                return main_child.parent.resolve()
    return r


def checkout_label(root: Path) -> str:
    """Human-readable checkout tag ('root' vs 'worktree:<name>')."""
    r = root.resolve()
    canon = canonical_workspace(r)
    if canon != r:
        return f"worktree:{r.name}"
    return "root"


def workspace_id(root: Path) -> str:
    return hashlib.sha256(os.fsencode(canonical_workspace(root))).hexdigest()


def resolve_workspace(
    start: Path | None = None,
    *,
    config: paths.HarnessPaths | None = None,
) -> Path:
    """Resolve the workspace root, unifying nested multi-repo parents (both git and plain containers)."""
    base = (Path.cwd() if start is None else start).resolve()
    if base.is_file():
        base = base.parent
    cfg = paths.resolve() if config is None else config
    # 1. If an enrolled Harness team workspace exists on this path or an ancestor, anchor there.
    for folder in (base, *base.parents):
        db = cfg.state / "teams" / workspace_id(folder) / "work.sqlite3"
        if db.is_file():
            return folder
    # 2. Locate nearest git root; if its immediate parent is a multi-repo container (either a
    #    parent git repo, a plain folder with >=2 child git repos, or has t3.json), prefer parent
    #    so sibling repos (e.g. Backend + Frontend) share one unified Radar/Task/Lock DB.
    nearest_git: Path | None = None
    for folder in (base, *base.parents):
        if (folder / ".git").exists():
            nearest_git = folder
            break
    if nearest_git is not None:
        parent = nearest_git.parent
        if parent != nearest_git and (
            (parent / ".git").exists()
            or (parent / "t3.json").is_file()
            or len(_child_git_repos(parent)) >= 2
        ):
            return parent
        return nearest_git
    # 3. If base itself directly holds child git repos, keep base.
    if _child_git_repos(base):
        return base
    return base


def _child_git_repos(root: Path) -> list[Path]:
    repos: list[Path] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return repos
    for entry in entries:
        if entry.name.startswith(".") or entry.name in _SKIP_DIRS:
            continue
        try:
            if entry.is_dir() and not entry.is_symlink() and (entry / ".git").exists():
                repos.append(entry)
        except OSError:
            continue
    return repos


def discover_repos(workspace: Path) -> list[Path]:
    """Return workspace itself (if git) plus any direct child git repositories."""
    root = workspace.resolve()
    found: list[Path] = []
    if (root / ".git").exists():
        found.append(root)
    for child in _child_git_repos(root):
        if child not in found:
            found.append(child)
    return found


def normalize_claim_path(workspace: Path, raw: str | Path) -> str | None:
    """Normalize a workspace-relative POSIX path; return None if outside workspace or invalid."""
    text = str(raw).strip()
    if not text or "\x00" in text:
        return None
    ws = workspace.resolve()
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = ws / candidate
    try:
        resolved = candidate.resolve(strict=False)
        rel = resolved.relative_to(ws)
    except ValueError, OSError:
        return None
    posix = rel.as_posix().strip("/")
    if not posix or posix == "." or posix.startswith(".git/") or posix == ".git":
        return None
    return posix


def _db_path(config: paths.HarnessPaths, workspace: Path) -> Path:
    return config.state / "radar" / (workspace_id(workspace) + ".sqlite3")


@contextmanager
def open_db(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    write: bool = False,
) -> Any:
    path = _db_path(config, workspace)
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


def _parse_int_setting(
    raw: str | None, default: int, *, minimum: int = 1, maximum: int = 100_000
) -> int:
    if raw is None:
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def effective_settings(
    conn: sqlite3.Connection | None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    e = os.environ if env is None else env
    stored: dict[str, str] = {}
    if conn is not None:
        try:
            stored = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM meta")
            }
        except sqlite3.Error:
            stored = {}
    lease = _parse_int_setting(
        e.get("HARNESS_RADAR_LEASE_MINUTES") or stored.get("lease_minutes"),
        DEFAULT_LEASE_MINUTES,
        minimum=5,
        maximum=10_080,
    )
    scratch_mb = _parse_int_setting(
        e.get("HARNESS_RADAR_SCRATCH_WARN_MB") or stored.get("scratch_warn_mb"),
        DEFAULT_SCRATCH_WARN_MB,
        minimum=16,
        maximum=65_536,
    )
    scratch_cache_s = _parse_int_setting(
        e.get("HARNESS_RADAR_SCRATCH_CACHE_SECONDS")
        or stored.get("scratch_cache_seconds"),
        DEFAULT_SCRATCH_CACHE_SECONDS,
        minimum=0,
        maximum=86_400,
    )
    env_flag = e.get("HARNESS_RADAR")
    if env_flag is not None:
        enabled = env_flag.strip().lower() not in ("0", "false", "off", "no")
    else:
        enabled = stored.get("enabled", "1") != "0"
    whisper_flag = e.get("HARNESS_RADAR_WHISPERS")
    if whisper_flag is not None:
        whispers = whisper_flag.strip().lower() not in ("0", "false", "off", "no")
    else:
        whispers = stored.get("whispers", "1") != "0"
    return {
        "lease_minutes": lease,
        "scratch_warn_mb": scratch_mb,
        "scratch_cache_seconds": scratch_cache_s,
        "enabled": enabled,
        "whispers": whispers,
    }


def configure(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    lease_minutes: int | None = None,
    scratch_warn_mb: int | None = None,
    enabled: bool | None = None,
    whispers: bool | None = None,
) -> dict[str, Any]:
    """Persist per-workspace radar settings in SQLite."""
    ws = workspace.resolve()
    pairs: list[tuple[str, str]] = []
    if lease_minutes is not None:
        if lease_minutes < 5 or lease_minutes > 10_080:
            raise HarnessError("radar_setting_invalid")
        pairs.append(("lease_minutes", str(lease_minutes)))
    if scratch_warn_mb is not None:
        if scratch_warn_mb < 16 or scratch_warn_mb > 65_536:
            raise HarnessError("radar_setting_invalid")
        pairs.append(("scratch_warn_mb", str(scratch_warn_mb)))
    if enabled is not None:
        pairs.append(("enabled", "1" if enabled else "0"))
    if whispers is not None:
        pairs.append(("whispers", "1" if whispers else "0"))
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        if pairs:
            conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                pairs,
            )
        return effective_settings(conn)


def _thread_index_slot(config: paths.HarnessPaths, thread_id: str) -> Path:
    key = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
    return config.state / "radar" / "threads" / (key + ".json")


def _record_thread_workspace(
    config: paths.HarnessPaths, thread_id: str, workspace: Path
) -> None:
    """Remember which workspaces a thread claimed so SessionEnd releases all of them in O(1)."""
    ws_str = str(workspace.resolve())
    slot = _thread_index_slot(config, thread_id)
    try:
        files.ensure_private_dir(slot.parent, base=config.state)

        def add_ws(data: files.JSON) -> files.JSON:
            current: list[str] = []
            if isinstance(data, dict):
                raw_list = data.get("workspaces")
                if isinstance(raw_list, list):
                    current = [w for w in raw_list if isinstance(w, str)]
            if ws_str not in current:
                current.append(ws_str)
            # Cap tracked workspaces per thread to avoid unbounded growth.
            return {"workspaces": cast(list[files.JSON], current[-16:])}

        files.update_state(slot, add_ws, timeout_s=1.0)
    except OSError, HarnessError:
        pass


def release_thread_everywhere(
    config: paths.HarnessPaths,
    thread_id: str,
    *,
    extra_workspace: Path | None = None,
) -> int:
    """Release all Radar claims for thread_id across every workspace it touched."""
    workspaces: list[Path] = []
    seen: set[str] = set()
    slot = _thread_index_slot(config, thread_id)
    saved = files.read_state(slot)
    if isinstance(saved, dict):
        raw_list = saved.get("workspaces")
        if isinstance(raw_list, list):
            for raw in raw_list:
                if isinstance(raw, str) and raw not in seen:
                    seen.add(raw)
                    workspaces.append(Path(raw))
    if extra_workspace is not None:
        ws_str = str(extra_workspace.resolve())
        if ws_str not in seen:
            seen.add(ws_str)
            workspaces.append(extra_workspace.resolve())
    total = 0
    for ws in workspaces:
        try:
            total += release_paths(config, ws, thread_id)
        except OSError, sqlite3.Error, HarnessError:
            continue
    for cleanup in (slot, _pending_slot(config.state / "radar", thread_id)):
        try:
            if cleanup.exists():
                cleanup.unlink()
        except OSError:
            pass
    return total


def claim_paths(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: Actor,
    raw_paths: Sequence[str | Path],
    *,
    goal: str = "",
    source: str = "manual",
    now: int | None = None,
) -> tuple[list[str], list[ClaimRecord]]:
    """Record claimed paths in O(1) batched SQL and return (claimed, peer_collisions)."""
    ws = workspace.resolve()
    normalized = sorted(
        {p for raw in raw_paths if (p := normalize_claim_path(ws, raw)) is not None}
    )
    if not normalized:
        return [], []
    ts = int(time.time()) if now is None else now
    clean_goal = " ".join(goal.split())[:200]
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        cfg = effective_settings(conn)
        cutoff = ts - int(cfg["lease_minutes"]) * 60
        payload = json.dumps(normalized)
        conn.execute("DELETE FROM claims WHERE updated_at < ?", (cutoff,))
        conn.execute(
            "DELETE FROM threads WHERE updated_at < ? "
            "AND thread_id NOT IN (SELECT DISTINCT thread_id FROM claims)",
            (cutoff,),
        )
        conn.execute(
            """INSERT INTO threads(thread_id, provider, goal, updated_at)
               VALUES(?, ?, ?, ?)
               ON CONFLICT(thread_id) DO UPDATE SET
                 provider=excluded.provider,
                 goal=CASE WHEN excluded.goal != '' THEN excluded.goal ELSE threads.goal END,
                 updated_at=excluded.updated_at""",
            (actor.thread_id, actor.provider, clean_goal, ts),
        )
        conn.execute(
            """INSERT INTO claims(path, thread_id, claimed_at, updated_at, source)
               SELECT j.value, ?, ?, ?, ? FROM json_each(?) j WHERE true
               ON CONFLICT(path, thread_id) DO UPDATE SET
                 updated_at=excluded.updated_at,
                 source=CASE WHEN claims.source='manual' THEN 'manual' ELSE excluded.source END""",
            (actor.thread_id, ts, ts, source, payload),
        )
        rows = conn.execute(
            """SELECT c.path, c.thread_id, t.provider, t.goal, c.source, c.claimed_at, c.updated_at
               FROM claims c
               JOIN json_each(?) j ON j.value = c.path
               JOIN threads t ON t.thread_id = c.thread_id
               WHERE c.thread_id != ? AND c.updated_at >= ?
               ORDER BY c.path, c.updated_at DESC""",
            (payload, actor.thread_id, cutoff),
        ).fetchall()
    _record_thread_workspace(config, actor.thread_id, ws)
    collisions = [
        ClaimRecord(
            path=str(r["path"]),
            thread_id=str(r["thread_id"]),
            provider=str(r["provider"]),
            goal=str(r["goal"]),
            source=str(r["source"]),
            claimed_at=int(r["claimed_at"]),
            updated_at=int(r["updated_at"]),
        )
        for r in rows
    ]
    return normalized, collisions


def release_paths(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str,
    raw_paths: Sequence[str | Path] | None = None,
) -> int:
    """Release specific paths or all claims held by thread_id (O(1) single statement)."""
    ws = workspace.resolve()
    if not _db_path(config, ws).is_file():
        return 0
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        if not raw_paths:
            cur = conn.execute("DELETE FROM claims WHERE thread_id = ?", (thread_id,))
            conn.execute("DELETE FROM threads WHERE thread_id = ?", (thread_id,))
            return cur.rowcount
        normalized = sorted(
            {p for raw in raw_paths if (p := normalize_claim_path(ws, raw)) is not None}
        )
        if not normalized:
            return 0
        cur = conn.execute(
            "DELETE FROM claims WHERE thread_id = ? AND path IN (SELECT value FROM json_each(?))",
            (thread_id, json.dumps(normalized)),
        )
        conn.execute(
            "DELETE FROM threads WHERE thread_id = ? "
            "AND NOT EXISTS(SELECT 1 FROM claims WHERE thread_id = ?)",
            (thread_id, thread_id),
        )
        return cur.rowcount


def prune_expired(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
) -> int:
    ws = workspace.resolve()
    if not _db_path(config, ws).is_file():
        return 0
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        cfg = effective_settings(conn)
        cutoff = ts - int(cfg["lease_minutes"]) * 60
        cur = conn.execute("DELETE FROM claims WHERE updated_at < ?", (cutoff,))
        conn.execute(
            "DELETE FROM threads WHERE updated_at < ? "
            "AND thread_id NOT IN (SELECT DISTINCT thread_id FROM claims)",
            (cutoff,),
        )
        return cur.rowcount


def active_claims(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
) -> tuple[list[ClaimRecord], dict[str, Any]]:
    """Read all unexpired claims for workspace in a single SQL statement."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    with open_db(config, ws, write=False) as conn:
        cfg = effective_settings(conn)
        if conn is None:
            return [], cfg
        cutoff = ts - int(cfg["lease_minutes"]) * 60
        rows = conn.execute(
            """SELECT c.path, c.thread_id, t.provider, t.goal, c.source, c.claimed_at, c.updated_at
               FROM claims c
               JOIN threads t ON t.thread_id = c.thread_id
               WHERE c.updated_at >= ?
               ORDER BY c.updated_at DESC, c.path""",
            (cutoff,),
        ).fetchall()
    return [
        ClaimRecord(
            path=str(r["path"]),
            thread_id=str(r["thread_id"]),
            provider=str(r["provider"]),
            goal=str(r["goal"]),
            source=str(r["source"]),
            claimed_at=int(r["claimed_at"]),
            updated_at=int(r["updated_at"]),
        )
        for r in rows
    ], cfg


def _offline_upstream_behind(rp: Path) -> tuple[str, int]:
    """Offline check of commits HEAD is behind local origin/qa or origin/main (<5ms, zero network)."""
    for ref in ("origin/qa", "origin/main", "origin/master"):
        try:
            proc = subprocess.run(
                ["git", "-C", str(rp), "rev-list", "--count", f"HEAD..{ref}"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0:
                val = proc.stdout.strip()
                if val.isdigit():
                    return ref, int(val)
        except OSError, subprocess.SubprocessError:
            return "", 0
    return "", 0


def git_repo_status(repo: Path, workspace: Path) -> RepoStatus:
    """Capture branch, worktree flag, offline upstream drift, and dirty paths for one repo."""
    ws = workspace.resolve()
    rp = repo.resolve()
    is_wt = (rp / ".git").is_file()
    prefix = "" if rp == ws else rp.relative_to(ws).as_posix() + "/"
    name = rp.name if rp == ws else rp.relative_to(ws).as_posix()
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(rp),
                "-c",
                "status.submoduleSummary=false",
                "status",
                "--porcelain=v1",
                "-z",
                "-b",
                "--ignore-submodules=dirty",
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return RepoStatus(
            name=name, path=rp, branch="unknown", dirty=(), is_worktree=is_wt
        )
    if proc.returncode != 0:
        return RepoStatus(
            name=name, path=rp, branch="unknown", dirty=(), is_worktree=is_wt
        )
    branch = "HEAD"
    entries: list[DirtyEntry] = []
    tokens = proc.stdout.split(b"\x00")
    i = 0
    while i < len(tokens):
        raw = tokens[i]
        i += 1
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        if text.startswith("## "):
            head = text[3:].split("...", 1)[0].strip()
            if head.startswith("No commits yet on "):
                head = head[len("No commits yet on ") :]
            branch = head or "HEAD"
            continue
        if len(text) < 4:
            continue
        code = text[:2]
        rel = text[3:]
        # Renamed/copied porcelain -z records emit the original path in the next NUL token.
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            i += 1
        # Ignore nested child git repo pointers when scanning a parent mono-workspace.
        if rel.endswith("/") and (rp / rel.rstrip("/") / ".git").exists():
            continue
        entries.append(DirtyEntry(path=prefix + rel, repo=name, code=code))
    upstream_ref, upstream_behind = _offline_upstream_behind(rp)
    return RepoStatus(
        name=name,
        path=rp,
        branch=branch,
        dirty=tuple(entries),
        is_worktree=is_wt,
        upstream_ref=upstream_ref,
        upstream_behind=upstream_behind,
    )


def scratch_warnings(
    *,
    shm_root: Path = Path("/dev/shm"),
    warn_mb: int = DEFAULT_SCRATCH_WARN_MB,
    max_age_hours: int = DEFAULT_SCRATCH_AGE_HOURS,
    now: float | None = None,
) -> list[ScratchWarning]:
    """Bounded scan of /dev/shm owned by the current user to surface large/stale leftovers."""
    if not shm_root.is_dir():
        return []
    uid = os.getuid()
    ts = time.time() if now is None else now
    warnings: list[ScratchWarning] = []
    scanned = 0
    try:
        top_entries = list(os.scandir(shm_root))
    except OSError:
        return []
    for entry in top_entries:
        if entry.name.startswith(_IGNORE_SHM_PREFIXES):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if st.st_uid != uid:
            continue
        age_h = max(0.0, (ts - st.st_mtime) / 3600.0)
        size_bytes = st.st_size
        if entry.is_dir(follow_symlinks=False):
            stack = [Path(entry.path)]
            size_bytes = 0
            while stack and scanned < _MAX_SCRATCH_ENTRIES:
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for sub in it:
                            scanned += 1
                            if scanned >= _MAX_SCRATCH_ENTRIES:
                                break
                            try:
                                sst = sub.stat(follow_symlinks=False)
                                if sub.is_dir(follow_symlinks=False):
                                    stack.append(Path(sub.path))
                                else:
                                    size_bytes += sst.st_size
                            except OSError:
                                continue
                except OSError:
                    continue
        size_mb = size_bytes / (1024 * 1024)
        if size_mb >= warn_mb or (
            entry.is_dir(follow_symlinks=False)
            and age_h >= max_age_hours
            and size_mb >= 50.0
        ):
            warnings.append(
                ScratchWarning(
                    path=entry.path,
                    size_mb=round(size_mb, 1),
                    age_hours=round(age_h, 1),
                )
            )
    return sorted(warnings, key=lambda w: w.size_mb, reverse=True)


def _read_team_context(
    config: paths.HarnessPaths, workspace: Path
) -> dict[str, Any] | None:
    """Read-only peek at enrolled work.sqlite3 (if present) for brief generation."""
    db_file = config.state / "teams" / workspace_id(workspace) / "work.sqlite3"
    if not db_file.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        proj = conn.execute(
            "SELECT name, generation, delivery, routing FROM project"
        ).fetchone()
        if proj is None:
            return None
        open_tasks = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE cancelled=0 AND settled=0"
        ).fetchone()[0]
        topics = [
            {
                "id": str(r["id"]),
                "origin": str(r["origin"]),
                "note": " ".join(str(r["note"]).split())[:120],
            }
            for r in conn.execute(
                "SELECT id, origin, note FROM topics "
                "WHERE origin IN ('direction', 'decision', 'constraint') "
                "ORDER BY seq DESC LIMIT 3"
            )
        ]
        return {
            "name": str(proj["name"]),
            "generation": int(proj["generation"]),
            "delivery": bool(proj["delivery"]),
            "routing": str(proj["routing"]),
            "open_tasks": int(open_tasks),
            "decisions": topics,
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _all_repo_statuses(workspace: Path) -> list[RepoStatus]:
    """Scan all discovered repos in parallel when a workspace has nested repositories."""
    repos = discover_repos(workspace)
    if len(repos) <= 1:
        return [git_repo_status(r, workspace) for r in repos]

    def _scan(repo: Path) -> RepoStatus:
        return git_repo_status(repo, workspace)

    with ThreadPoolExecutor(max_workers=min(4, len(repos))) as pool:
        return list(pool.map(_scan, repos))


def cached_scratch_warnings(
    config: paths.HarnessPaths,
    *,
    shm_root: Path = Path("/dev/shm"),
    warn_mb: int = DEFAULT_SCRATCH_WARN_MB,
    max_age_hours: int = DEFAULT_SCRATCH_AGE_HOURS,
    cache_ttl_s: int = DEFAULT_SCRATCH_CACHE_SECONDS,
    now: float | None = None,
) -> list[ScratchWarning]:
    """Return scratch warnings using a bounded TTL cache on hot hook paths."""
    ts = time.time() if now is None else now
    if cache_ttl_s <= 0:
        return scratch_warnings(
            shm_root=shm_root,
            warn_mb=warn_mb,
            max_age_hours=max_age_hours,
            now=ts,
        )
    shm_key = str(shm_root)
    cache_file = config.state / "radar" / "scratch-cache.json"
    saved = files.read_state(cache_file)
    if isinstance(saved, dict):
        cached_at = saved.get("checked_at")
        cached_warn_mb = saved.get("warn_mb")
        cached_root = saved.get("shm_root")
        items = saved.get("warnings")
        if (
            isinstance(cached_at, (int, float))
            and isinstance(cached_warn_mb, int)
            and cached_warn_mb == warn_mb
            and cached_root == shm_key
            and ts - float(cached_at) < cache_ttl_s
            and isinstance(items, list)
        ):
            out: list[ScratchWarning] = []
            for row in items:
                if not isinstance(row, dict):
                    continue
                rpath = row.get("path")
                rsize = row.get("size_mb")
                rage = row.get("age_hours")
                if (
                    isinstance(rpath, str)
                    and isinstance(rsize, (int, float))
                    and isinstance(rage, (int, float))
                ):
                    out.append(
                        ScratchWarning(
                            path=rpath,
                            size_mb=float(rsize),
                            age_hours=float(rage),
                        )
                    )
            return out
    fresh = scratch_warnings(
        shm_root=shm_root,
        warn_mb=warn_mb,
        max_age_hours=max_age_hours,
        now=ts,
    )
    try:
        files.ensure_private_dir(cache_file.parent, base=config.state)
        payload: dict[str, files.JSON] = {
            "checked_at": ts,
            "warn_mb": warn_mb,
            "shm_root": shm_key,
            "warnings": [
                {
                    "path": w.path,
                    "size_mb": w.size_mb,
                    "age_hours": w.age_hours,
                }
                for w in fresh
            ],
        }
        files.atomic_write(cache_file, (json.dumps(payload) + "\n").encode())
    except OSError, HarnessError:
        pass
    return fresh


def snapshot(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    self_thread: str | None = None,
    include_scratch: bool = True,
    use_scratch_cache: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> dict[str, Any]:
    """Build the complete live radar snapshot for a workspace."""
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    claims, cfg = active_claims(config, ws, now=ts)
    repos = _all_repo_statuses(ws)

    by_path: dict[str, list[ClaimRecord]] = {}
    by_thread: dict[str, list[ClaimRecord]] = {}
    for c in claims:
        by_path.setdefault(c.path, []).append(c)
        by_thread.setdefault(c.thread_id, []).append(c)

    collisions: list[dict[str, Any]] = []
    for path_key, holders in sorted(by_path.items()):
        if len(holders) > 1:
            collisions.append(
                {
                    "path": path_key,
                    "holders": [
                        {
                            "thread_id": h.thread_id,
                            "provider": h.provider,
                            "goal": h.goal,
                            "age_min": max(0, (ts - h.updated_at) // 60),
                        }
                        for h in holders
                    ],
                }
            )

    all_dirty = [d for repo in repos for d in repo.dirty]
    claimed_paths = set(by_path)
    unclaimed_dirty = [d for d in all_dirty if d.path not in claimed_paths]
    unclaimed_groups = Counter(
        "/".join(d.path.split("/")[:2]) if "/" in d.path else d.path
        for d in unclaimed_dirty
    )

    threads_summary: list[dict[str, Any]] = []
    for tid, tclaims in sorted(
        by_thread.items(),
        key=lambda item: max(c.updated_at for c in item[1]),
        reverse=True,
    ):
        latest = max(tclaims, key=lambda c: c.updated_at)
        threads_summary.append(
            {
                "thread_id": tid,
                "is_self": self_thread is not None and tid == self_thread,
                "provider": latest.provider,
                "goal": latest.goal,
                "age_min": max(0, (ts - latest.updated_at) // 60),
                "paths": sorted(c.path for c in tclaims),
            }
        )

    scratch = (
        cached_scratch_warnings(
            config,
            shm_root=shm_root,
            warn_mb=int(cfg["scratch_warn_mb"]),
            cache_ttl_s=int(cfg["scratch_cache_seconds"]) if use_scratch_cache else 0,
            now=float(ts),
        )
        if include_scratch
        else []
    )
    team = _read_team_context(config, ws)
    from harness_core import locks as locks_mod
    from harness_core import sensors as sensors_mod
    from harness_core import tasks as tasks_mod

    task_summary = tasks_mod.read_summary(config, ws)
    active_locks = locks_mod.list_locks(config, ws, now=ts)
    active_migrations = locks_mod.list_migrations(config, ws)

    dirty_alembic_dirs: set[Path] = set()
    dirty_alembic_files: list[str] = []
    for d in all_dirty:
        parts = d.path.split("/")
        if (
            d.path.endswith(".py")
            and len(parts) >= 3
            and parts[-2] == "versions"
            and parts[-3] in ("alembic", "migrations")
        ):
            full = ws / d.path
            if full.is_file():
                dirty_alembic_dirs.add(full.parent)
                dirty_alembic_files.append(d.path)
    alembic_warnings = (
        [
            f.to_dict()
            for f in sensors_mod.scan_alembic_dirs(
                ws, dirty_alembic_dirs, touched_files=dirty_alembic_files
            )
        ]
        if dirty_alembic_dirs
        else []
    )

    return {
        "workspace": str(ws),
        "canonical_workspace": str(canonical_workspace(ws)),
        "checkout": checkout_label(ws),
        "settings": cfg,
        "repos": [
            {
                "name": r.name,
                "branch": r.branch,
                "dirty_count": len(r.dirty),
                "is_worktree": r.is_worktree,
                "upstream_ref": r.upstream_ref,
                "upstream_behind": r.upstream_behind,
            }
            for r in repos
        ],
        "dirty_total": len(all_dirty),
        "claimed_count": len(claimed_paths),
        "unclaimed_dirty_count": len(unclaimed_dirty),
        "unclaimed_top_areas": [
            {"area": area, "count": count}
            for area, count in unclaimed_groups.most_common(6)
        ],
        "threads": threads_summary,
        "collisions": collisions,
        "locks": active_locks,
        "migrations": active_migrations,
        "alembic_warnings": alembic_warnings,
        "scratch_warnings": [
            {"path": w.path, "size_mb": w.size_mb, "age_hours": w.age_hours}
            for w in scratch
        ],
        "team": team,
        "tasks": task_summary,
    }


def _format_repo_chip(r: dict[str, Any]) -> str:
    wt = " [wt]" if r.get("is_worktree") else ""
    behind = int(r.get("upstream_behind") or 0)
    up_ref = str(r.get("upstream_ref") or "")
    drift = f", behind {up_ref} by {behind}" if behind > 0 and up_ref else ""
    return f"{r['name']}@{r['branch']}{wt} ({r['dirty_count']} dirty{drift})"


def format_radar_text(data: dict[str, Any]) -> str:
    checkout = str(data.get("checkout", "root"))
    canon = str(data.get("canonical_workspace", data["workspace"]))
    header = f"Workspace: {data['workspace']}"
    if checkout != "root":
        header += f" [{checkout} -> {Path(canon).name}]"
    lines: list[str] = [header]
    repos = cast(list[dict[str, Any]], data["repos"])
    if repos:
        lines.append("Repos: " + " | ".join(_format_repo_chip(r) for r in repos))
    else:
        lines.append("Repos: none detected")
    threads = cast(list[dict[str, Any]], data["threads"])
    lines.append(
        f"Claims: {data['claimed_count']} files across {len(threads)} active thread(s); "
        f"{data['unclaimed_dirty_count']} unclaimed dirty file(s)"
    )
    collisions = cast(list[dict[str, Any]], data["collisions"])
    if collisions:
        lines.append(f"COLLISIONS ({len(collisions)}):")
        for col in collisions[:10]:
            who = ", ".join(
                f"{h['thread_id']} ({h['provider']}, {h['age_min']}m)"
                for h in col["holders"]
            )
            lines.append(f"  ! {col['path']} -> {who}")
    active_locks = cast(list[dict[str, Any]], data.get("locks", []))
    if active_locks:
        bits = [
            f"{lk['name']}={lk['owner_thread']} ({lk['remaining_s'] // 60}m left)"
            for lk in active_locks[:5]
        ]
        lines.append("Locks: " + ", ".join(bits))
    active_migs = cast(list[dict[str, Any]], data.get("migrations", []))
    if active_migs:
        bits = [
            f"{m['repo']}:{m['revision']}<-{m['parent_revision']} ({m['owner_thread']})"
            for m in active_migs[:5]
        ]
        lines.append("Reserved migrations: " + ", ".join(bits))
    alembic_warns = cast(list[dict[str, Any]], data.get("alembic_warnings", []))
    for aw in alembic_warns[:3]:
        lines.append(f"ALEMBIC WARNING [{aw['rule']}]: {aw['message']}")
    if threads:
        lines.append("Active threads:")
        for t in threads[:10]:
            tag = " [you]" if t["is_self"] else ""
            goal = f" — {t['goal']}" if t["goal"] else ""
            preview = ", ".join(t["paths"][:4])
            extra = f" (+{len(t['paths']) - 4} more)" if len(t["paths"]) > 4 else ""
            lines.append(
                f"  * {t['thread_id']}{tag} ({t['provider']}, {t['age_min']}m){goal}: {preview}{extra}"
            )
    areas = cast(list[dict[str, Any]], data["unclaimed_top_areas"])
    if areas:
        summary = ", ".join(f"{a['area']} ({a['count']})" for a in areas)
        lines.append(f"Unclaimed dirty hotspots: {summary}")
    scratch = cast(list[dict[str, Any]], data["scratch_warnings"])
    if scratch:
        sw = ", ".join(
            f"{w['path']} ({w['size_mb']} MB, {w['age_hours']}h)" for w in scratch[:3]
        )
        lines.append(f"Scratch hygiene warning: {sw}")
    return "\n".join(lines)


def build_brief(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    self_thread: str | None = None,
    quiet_if_clean: bool = False,
    use_scratch_cache: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Produce a compact (<10 lines) situational brief for session start or handoff."""
    data = snapshot(
        config,
        workspace,
        self_thread=self_thread,
        include_scratch=True,
        use_scratch_cache=use_scratch_cache,
        shm_root=shm_root,
        now=now,
    )
    peers = [t for t in cast(list[dict[str, Any]], data["threads"]) if not t["is_self"]]
    collisions = cast(list[dict[str, Any]], data["collisions"])
    scratch = cast(list[dict[str, Any]], data["scratch_warnings"])
    team = cast(dict[str, Any] | None, data["team"])
    task_summary = cast(dict[str, Any] | None, data.get("tasks"))
    active_locks = cast(list[dict[str, Any]], data.get("locks", []))
    active_migs = cast(list[dict[str, Any]], data.get("migrations", []))
    alembic_warns = cast(list[dict[str, Any]], data.get("alembic_warnings", []))
    repos = cast(list[dict[str, Any]], data["repos"])
    any_behind = any(int(r.get("upstream_behind") or 0) > 0 for r in repos)
    unclaimed = int(data["unclaimed_dirty_count"])

    if (
        quiet_if_clean
        and not peers
        and not collisions
        and not scratch
        and not active_locks
        and not active_migs
        and not alembic_warns
        and not any_behind
        and unclaimed < 20
        and not (team and team["decisions"])
        and not task_summary
    ):
        return "", data

    lines: list[str] = []
    repo_str = (
        ", ".join(_format_repo_chip(r) for r in repos)
        if repos
        else Path(str(data["workspace"])).name
    )
    ws_tag = Path(str(data["workspace"])).name
    if data.get("checkout", "root") != "root":
        ws_tag = f"{ws_tag} ({data['checkout']})"
    lines.append(f"Harness brief ({ws_tag}): {repo_str}.")
    if collisions:
        sample = "; ".join(
            f"{c['path']} [{', '.join(h['thread_id'] for h in c['holders'])}]"
            for c in collisions[:3]
        )
        lines.append(f"File collision — coordinate via steer before editing: {sample}.")
    if alembic_warns:
        top_aw = alembic_warns[0]
        lines.append(f"Alembic alert [{top_aw['rule']}]: {top_aw['message']}")
    if active_locks:
        lk_str = ", ".join(
            f"{lk['name']}={lk['owner_thread']} ({lk['remaining_s'] // 60}m)"
            for lk in active_locks[:3]
        )
        lines.append(f"Active locks: {lk_str}.")
    if active_migs:
        mg_str = ", ".join(
            f"{m['repo']}:{m['revision']}<-{m['parent_revision']} ({m['owner_thread']})"
            for m in active_migs[:3]
        )
        lines.append(f"Reserved migrations: {mg_str}.")
    if peers:
        peer_bits: list[str] = []
        for p in peers[:4]:
            sample_files = ", ".join(p["paths"][:3])
            more = f" +{len(p['paths']) - 3}" if len(p["paths"]) > 3 else ""
            peer_bits.append(f"{p['thread_id']} ({sample_files}{more})")
        lines.append("Active peer threads: " + "; ".join(peer_bits) + ".")
    all_worktrees = bool(repos) and all(bool(r.get("is_worktree")) for r in repos)
    if unclaimed >= 20 and not all_worktrees:
        areas = cast(list[dict[str, Any]], data["unclaimed_top_areas"])
        hot = ", ".join(f"{a['area']}={a['count']}" for a in areas[:4])
        lines.append(
            f"Shared checkout has {unclaimed} unclaimed dirty files ({hot}) — commit by path only."
        )
    if team:
        fwd = "auto-forward ON" if team["delivery"] else "forwarding manual"
        lines.append(
            f"Team board: {team['name']} g{team['generation']} ({team['open_tasks']} open, {fwd})."
        )
        for dec in cast(list[dict[str, Any]], team["decisions"])[:2]:
            lines.append(f"Recent {dec['origin']} ({dec['id']}): {dec['note']}")
    if task_summary:
        next_ready = cast(list[dict[str, Any]], task_summary.get("next_ready", []))
        nxt = (
            f" (next: {next_ready[0]['id']} [P{next_ready[0]['priority']}] — run 'harness task ready')"
            if next_ready
            else ""
        )
        lines.append(
            f"Tasks: {task_summary['in_progress']} in_progress, {task_summary['ready']} ready{nxt}."
        )
    if scratch:
        top = scratch[0]
        lines.append(
            f"Scratch warning: {top['path']} is {top['size_mb']} MB ({top['age_hours']}h old)."
        )
    return "\n".join(lines[:10]), data


def land_check(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: Actor,
    raw_paths: Sequence[str | Path] = (),
    *,
    ruleset: Any | None = None,
    include_sensors: bool = True,
    review_packet: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> dict[str, Any]:
    """Pre-landing check for path-scoped commits on a shared checkout."""
    from harness_core import sensors, telemetry
    from harness_core.leak.rules import Ruleset
    from harness_core.leak.scan import scan_tree

    ws = workspace.resolve()
    claims, cfg = active_claims(config, ws, now=now)
    if raw_paths:
        targets = sorted(
            {p for raw in raw_paths if (p := normalize_claim_path(ws, raw)) is not None}
        )
    else:
        targets = sorted(c.path for c in claims if c.thread_id == actor.thread_id)

    peer_map: dict[str, list[ClaimRecord]] = {}
    for c in claims:
        if c.thread_id != actor.thread_id:
            peer_map.setdefault(c.path, []).append(c)

    collisions: list[dict[str, Any]] = []
    for t in targets:
        if t in peer_map:
            collisions.append(
                {
                    "path": t,
                    "peers": [
                        {
                            "thread_id": p.thread_id,
                            "provider": p.provider,
                            "goal": p.goal,
                        }
                        for p in peer_map[t]
                    ],
                }
            )

    rs = Ruleset.local() if ruleset is None else ruleset
    missing: list[str] = []
    existing: list[str] = []
    for t in targets:
        if (ws / t).exists():
            existing.append(t)
        else:
            missing.append(t)
    leak_hits: list[dict[str, Any]] = []
    if existing:
        scan_result = scan_tree(rs, ws, paths=existing)
        leak_hits = [
            {
                "path": h.path,
                "line": h.line,
                "col": h.col,
                "pattern": h.pattern_id,
                "denylist": h.is_denylist,
            }
            for h in scan_result.hits
        ]

    sensor_findings = (
        [f.to_dict() for f in sensors.scan_paths(ws, existing)]
        if include_sensors and existing
        else []
    )

    repos = _all_repo_statuses(ws)
    dirty_by_path = {d.path: d for r in repos for d in r.dirty}
    target_set = set(targets)
    unrelated_dirty = sum(1 for p in dirty_by_path if p not in target_set)
    scratch = scratch_warnings(shm_root=shm_root, warn_mb=int(cfg["scratch_warn_mb"]))

    ok = bool(targets) and not collisions and not leak_hits and not sensor_findings
    safe_git_add = "git add -- " + " ".join(targets) if targets else ""
    if targets:
        telemetry.record(
            config,
            ws,
            actor,
            "land_check",
            ok=ok,
            count=len(targets),
            meta={
                "collisions": len(collisions),
                "leaks": len(leak_hits),
                "sensors": len(sensor_findings),
                "review_packet": review_packet,
            },
            now=now,
        )
    return {
        "ok": ok,
        "workspace": str(ws),
        "actor": actor.thread_id,
        "targets": targets,
        "missing": missing,
        "collisions": collisions,
        "leak_hits": leak_hits,
        "sensor_findings": sensor_findings,
        "unrelated_dirty_count": unrelated_dirty,
        "scratch_warnings": [
            {"path": w.path, "size_mb": w.size_mb, "age_hours": w.age_hours}
            for w in scratch
        ],
        "safe_git_add": safe_git_add,
    }


def build_review_packet(
    workspace: Path,
    report: dict[str, Any],
    *,
    max_diff_chars: int = 24_000,
) -> str:
    """Emit a leak-screened, author-conclusion-free cold review packet for cross-model critique."""
    ws = workspace.resolve()
    targets = cast(list[str], report.get("targets", []))
    repos = sorted(discover_repos(ws), key=lambda p: len(p.parts), reverse=True)
    by_repo: dict[Path, list[str]] = {}
    for rel in targets:
        full = ws / rel
        owner = ws
        for r in repos:
            try:
                full.resolve(strict=False).relative_to(r)
                owner = r
                break
            except ValueError:
                continue
        by_repo.setdefault(owner, []).append(
            full.resolve(strict=False).relative_to(owner).as_posix()
        )

    diff_chunks: list[str] = []
    remaining = max_diff_chars
    truncated = False
    for repo, rpaths in sorted(by_repo.items(), key=lambda kv: str(kv[0])):
        if remaining <= 0:
            truncated = True
            break
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "diff", "HEAD", "--", *rpaths],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            text = proc.stdout or ""
            if not text.strip():
                parts: list[str] = []
                for rp in rpaths:
                    fp = repo / rp
                    if fp.is_file():
                        body = fp.read_text(encoding="utf-8", errors="replace")
                        parts.append(f"+++ new file: {rp}\n{body}")
                text = "\n".join(parts)
            if len(text) > remaining:
                diff_chunks.append(text[:remaining])
                remaining = 0
                truncated = True
            elif text:
                diff_chunks.append(text)
                remaining -= len(text)
        except OSError, subprocess.SubprocessError:
            continue

    lines = [
        "# Cold Cross-Model Review Packet",
        "",
        "## Independent Review Rubric (Author Framing Omitted)",
        "- Inspect the diff below cold without assuming correctness.",
        "- Challenge assumptions, edge cases, concurrency, error paths, scale (1 vs 1,000 items), and security/tenant isolation.",
        "- Cite exact `file:line` for every finding. Distinguish confirmed defects from open questions.",
        "",
        "## Target Scope",
        f"- Workspace: `{ws.name}`",
        f"- Files ({len(targets)}): " + ", ".join(f"`{t}`" for t in targets),
        f"- Pre-landing checks: `ok={report['ok']}`, collisions={len(cast(list[Any], report['collisions']))}, "
        f"leaks={len(cast(list[Any], report['leak_hits']))}, "
        f"arch_sensors={len(cast(list[Any], report.get('sensor_findings', [])))}",
    ]
    sensor_list = cast(list[dict[str, Any]], report.get("sensor_findings", []))
    if sensor_list:
        lines.append("")
        lines.append("## Automated Architectural Sensor Findings")
        for sf in sensor_list[:15]:
            lines.append(
                f"- `{sf['rule']}` at `{sf['path']}:{sf['line']}`: {sf['message']} Fix: {sf['fix']}"
            )
    lines.append("")
    lines.append("## Path-Scoped Diff")
    lines.append("```diff")
    diff_body = (
        "\n".join(diff_chunks).strip() or "(no unstaged/uncommitted diff vs HEAD)"
    )
    lines.append(diff_body)
    if truncated:
        lines.append("... (diff truncated to max_diff_chars budget)")
    lines.append("```")
    return "\n".join(lines)


def edited_paths(data: dict[str, Any]) -> list[str]:
    """Extract edited file path(s) from a Claude, Codex, or Antigravity PostToolUse payload."""
    tool = data.get("tool_name")
    args = data.get("tool_input")
    if not isinstance(args, dict):
        return []
    typed = cast(dict[str, Any], args)
    if tool == "apply_patch":
        source = typed.get("command", typed.get("patch", ""))
        if not isinstance(source, str):
            return []
        found: list[str] = []
        for line in source.splitlines():
            for prefix in ("*** Add File: ", "*** Update File: ", "*** Move to: "):
                if line.startswith(prefix):
                    target = line[len(prefix) :].strip()
                    if target:
                        found.append(target)
        return found
    if tool in ("Write", "Edit", "MultiEdit", "write_file", "edit_file"):
        for key in ("file_path", "Path", "path"):
            val = typed.get(key)
            if isinstance(val, str) and val.strip():
                return [val.strip()]
    return []


def _pending_slot(state: Path, thread_id: str) -> Path:
    key = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
    return state / "pending" / (key + ".json")


def _format_collision_hint(collisions: list[ClaimRecord]) -> str:
    by_path: dict[str, list[ClaimRecord]] = {}
    for c in collisions:
        by_path.setdefault(c.path, []).append(c)
    parts: list[str] = []
    for path_key, holders in list(by_path.items())[:3]:
        peers = ", ".join(h.thread_id for h in holders[:2])
        parts.append(f"{path_key} (held by {peers})")
    more = f" (+{len(by_path) - 3} more)" if len(by_path) > 3 else ""
    return (
        "Harness radar collision notice (advisory): "
        + "; ".join(parts)
        + more
        + ". Steer the owning thread directly to coordinate shared edits."
    )


def _format_whisper_hint(findings: Sequence[Any]) -> str:
    lines: list[str] = ["Harness sensor whisper (advisory, non-blocking):"]
    for f in findings[:3]:
        lines.append(f"- [{f.rule}] {f.path}:{f.line} — {f.message} Fix: {f.fix}")
    if len(findings) > 3:
        lines.append(
            f"- (+{len(findings) - 3} more; run `harness sensors` for the full list)"
        )
    return "\n".join(lines)


def _scan_post_edit_whispers(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: Actor,
    claimed_paths: Sequence[str],
) -> tuple[str, list[str], dict[str, str]]:
    """Run fast single-file AST sensors on edited source files; silent on clean edits."""
    from harness_core import sensors, telemetry

    ws = workspace.resolve()
    scannable: list[str] = []
    for rel in claimed_paths:
        full = ws / rel
        if full.suffix.lower() not in _WHISPER_SUFFIXES:
            continue
        try:
            st = full.stat(follow_symlinks=False)
        except OSError:
            continue
        if not full.is_file() or st.st_size > _MAX_WHISPER_BYTES:
            continue
        scannable.append(rel)
    if not scannable:
        return "", [], {}

    findings = sensors.scan_paths(ws, scannable)
    by_path: dict[str, list[Any]] = {}
    for f in findings:
        by_path.setdefault(f.path, []).append(f)

    clean_paths = [p for p in scannable if p not in by_path]
    events: list[dict[str, Any]] = [
        {"kind": "whisper_clean", "ok": True, "path": p, "count": 0}
        for p in clean_paths
    ]
    hit_notices: dict[str, str] = {}
    for p, pfindings in by_path.items():
        hit_notices[p] = _format_whisper_hint(pfindings)
        by_rule = Counter(f.rule for f in pfindings)
        for rule_name, cnt in by_rule.items():
            events.append(
                {
                    "kind": "whisper_hit",
                    "ok": False,
                    "rule": rule_name,
                    "path": p,
                    "count": cnt,
                }
            )
    telemetry.record_many(config, ws, actor, events)

    if not findings:
        return "", clean_paths, {}
    return _format_whisper_hint(findings), clean_paths, hit_notices


def _merge_pending_notice(
    slot: Path,
    state: Path,
    *,
    collision_text: str,
    clean_paths: Sequence[str],
    hit_notices: dict[str, str],
) -> None:
    """Merge deferred advisory notices for Antigravity PreInvocation and clear fixed paths."""
    if not collision_text and not hit_notices and not clean_paths:
        return
    if not collision_text and not hit_notices and not slot.is_file():
        return
    files.ensure_private_dir(slot.parent, base=state)

    def _update(raw: files.JSON) -> files.JSON:
        cur = raw if isinstance(raw, dict) else {}
        raw_cols = cur.get("collisions")
        cols: list[str] = (
            [c for c in raw_cols if isinstance(c, str)]
            if isinstance(raw_cols, list)
            else []
        )
        if collision_text and collision_text not in cols:
            cols.append(collision_text)
        whispers: dict[str, str] = {}
        raw_w = cur.get("whispers")
        if isinstance(raw_w, dict):
            for k, v in raw_w.items():
                if isinstance(v, str):
                    whispers[k] = v
        for cp in clean_paths:
            whispers.pop(cp, None)
        for hp, msg in hit_notices.items():
            whispers[hp] = msg
        # Cap stored notices so pending state stays bounded.
        trimmed_cols = cast(list[files.JSON], cols[-3:])
        trimmed_whispers: dict[str, files.JSON] = {
            k: v for k, v in list(whispers.items())[-5:]
        }
        return {"collisions": trimmed_cols, "whispers": trimmed_whispers}

    files.update_state(slot, _update, timeout_s=1.0)


def _drain_pending_notice(slot: Path) -> str:
    record = files.read_state(slot)
    if not isinstance(record, dict) or not record:
        return ""
    parts: list[str] = []
    legacy = record.get("notice")
    if isinstance(legacy, str) and legacy.strip():
        parts.append(legacy.strip())
    cols = record.get("collisions")
    if isinstance(cols, list):
        parts.extend(c.strip() for c in cols if isinstance(c, str) and c.strip())
    whispers = record.get("whispers")
    if isinstance(whispers, dict):
        parts.extend(
            v.strip() for v in whispers.values() if isinstance(v, str) and v.strip()
        )
    if parts:
        files.update_state(slot, lambda _: {}, timeout_s=1.0)
    return "\n\n".join(parts)


def _shell_command_text(data: dict[str, Any]) -> str | None:
    tool = data.get("tool_name")
    if tool not in _SHELL_TOOLS:
        return None
    args = data.get("tool_input")
    if not isinstance(args, dict):
        return None
    typed = cast(dict[str, Any], args)
    for key in ("command", "CommandLine", "cmd"):
        val = typed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _recent_shell_dirty_paths(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: Actor,
    *,
    max_age_s: float = _SHELL_CLAIM_MAX_AGE_S,
    limit: int = _SHELL_CLAIM_LIMIT,
    now: float | None = None,
) -> list[str]:
    """Find newly created/modified dirty files after a mutating shell command without stealing peer claims."""
    ts = time.time() if now is None else now
    ws = workspace.resolve()
    claims, _ = active_claims(config, ws, now=int(ts))
    peer_claimed = {c.path for c in claims if c.thread_id != actor.thread_id}
    recent: list[tuple[float, str]] = []
    for repo in _all_repo_statuses(ws):
        for entry in repo.dirty:
            if entry.path in peer_claimed:
                continue
            full = ws / entry.path
            try:
                st = full.stat(follow_symlinks=False)
            except OSError:
                continue
            if not full.is_file():
                continue
            if ts - st.st_mtime <= max_age_s:
                recent.append((st.st_mtime, entry.path))
    recent.sort(reverse=True)
    return [p for _, p in recent[:limit]]


def _session_end_hygiene(config: paths.HarnessPaths, workspace: Path) -> None:
    """Safe, strictly non-destructive background hygiene on SessionEnd."""
    try:
        prune_expired(config, workspace)
    except OSError, sqlite3.Error:
        pass
    try:
        from harness_core import locks as locks_mod

        locks_mod.prune_expired_locks(config, workspace)
    except OSError, sqlite3.Error:
        pass
    try:
        from harness_core import gc as gc_mod

        gc_mod.clean_dead_git_locks(workspace, min_age_s=3600)
    except OSError:
        pass


def context(
    event: str,
    data: dict[str, Any],
    state: Path,
    *,
    defer: bool = False,
    config: paths.HarnessPaths | None = None,
) -> str:
    """Strictly advisory hook handler. Never blocks or denies any tool call."""
    if data.get("hook_event_name") != event:
        return ""
    cfg = paths.resolve() if config is None else config
    actor = current_actor(session_id=data.get("session_id"))
    raw_cwd = data.get("cwd")
    start = (
        Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd.strip() else Path.cwd()
    )
    ws = resolve_workspace(start, config=cfg)

    if event == "SessionEnd":
        release_thread_everywhere(cfg, actor.thread_id, extra_workspace=ws)
        _session_end_hygiene(cfg, ws)
        return ""

    with open_db(cfg, ws, write=False) as conn:
        ws_settings = effective_settings(conn)
        if not ws_settings["enabled"]:
            return ""

    if event == "SessionStart":
        brief_text, _ = build_brief(
            cfg,
            ws,
            self_thread=actor.thread_id,
            quiet_if_clean=True,
            use_scratch_cache=True,
        )
        return brief_text

    if event != "PostToolUse":
        return ""

    paths_list = edited_paths(data)
    if not paths_list:
        cmd_text = _shell_command_text(data)
        if cmd_text is None or _READONLY_CMD_RE.match(cmd_text):
            return ""
        paths_list = _recent_shell_dirty_paths(cfg, ws, actor)
        if not paths_list:
            return ""
    # If the edited path lives inside a different workspace than cwd (e.g. agent-harness
    # edited from agent-teams-plugin), resolve the workspace from the edited file itself!
    first = Path(paths_list[0])
    target_ws = (
        resolve_workspace(first.parent, config=cfg) if first.is_absolute() else ws
    )
    target_settings = ws_settings
    if target_ws != ws:
        with open_db(cfg, target_ws, write=False) as target_conn:
            target_settings = effective_settings(target_conn)
            if not target_settings["enabled"]:
                return ""
    claimed, collisions = claim_paths(cfg, target_ws, actor, paths_list, source="auto")
    collision_text = _format_collision_hint(collisions) if collisions else ""

    whisper_text = ""
    clean_paths: list[str] = []
    hit_notices: dict[str, str] = {}
    if target_settings.get("whispers", True) and claimed:
        whisper_text, clean_paths, hit_notices = _scan_post_edit_whispers(
            cfg, target_ws, actor, claimed
        )

    if defer:
        _merge_pending_notice(
            _pending_slot(state, actor.thread_id),
            state,
            collision_text=collision_text,
            clean_paths=clean_paths,
            hit_notices=hit_notices,
        )
        return ""

    parts = [p for p in (collision_text, whisper_text) if p]
    return "\n\n".join(parts)


def acp_context(
    event: str,
    payload: dict[str, Any],
    state: Path,
    *,
    config: paths.HarnessPaths | None = None,
) -> str:
    """ACP adapter for Antigravity: PostToolUse records claims + AST whispers, PreInvocation/SessionStart injects."""
    if payload.get("hookEventName") != event:
        return ""
    sid = payload.get("conversationId")
    cwd = payload.get("cwd")
    if event == "PostToolUse":
        call = payload.get("toolCall")
        if payload.get("error") or not isinstance(call, dict):
            return ""
        typed_call = cast(dict[str, Any], call)
        name = typed_call.get("name")
        if name not in ("write_file", "edit_file", "run_command"):
            return ""
        args = typed_call.get("args")
        if not isinstance(args, dict):
            return ""
        context(
            event,
            {
                "hook_event_name": event,
                "session_id": sid,
                "cwd": cwd,
                "tool_name": name,
                "tool_input": args,
            },
            state,
            defer=True,
            config=config,
        )
        return ""
    if event == "SessionStart":
        return context(
            event,
            {"hook_event_name": event, "session_id": sid, "cwd": cwd},
            state,
            config=config,
        )
    if event != "PreInvocation":
        return ""
    actor = current_actor(session_id=sid)
    return _drain_pending_notice(_pending_slot(state, actor.thread_id))


def hook() -> None:
    """Advisory-only hook entrypoint invoked by Claude, Codex, and Antigravity."""
    event = sys.argv[2]
    acp = sys.argv[4:] == ["acp"]
    if event not in (ACP_EVENTS if acp else EVENTS):
        return
    message = ""
    try:
        data = json.load(sys.stdin.buffer)
        if isinstance(data, dict):
            handler = acp_context if acp else context
            message = handler(event, cast(dict[str, Any], data), Path(sys.argv[3]))
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        HarnessError,
        sqlite3.Error,
        RecursionError,
        OverflowError,
    ):
        # Never break or block an agent turn if radar state is unreadable.
        message = ""
    if acp:
        if message and event != "PostToolUse":
            print(
                json.dumps(
                    {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
                )
            )
        else:
            print("{}")
        return
    if message:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": event,
                        "additionalContext": message,
                    }
                }
            )
        )
