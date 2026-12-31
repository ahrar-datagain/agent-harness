from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections import Counter, deque
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import cache, partial
from itertools import groupby
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import claim_scope, files, inbox, paths, radar_sessions
from harness_core.actor import Actor as Actor
from harness_core.actor import actor_ids as actor_ids
from harness_core.actor import current_actor as current_actor
from harness_core.actor import direct_pairings, is_native_child, link_scope, link_scopes
from harness_core.actor import owner_ids as owner_ids
from harness_core.actor import owns_thread as owns_thread
from harness_core.errors import HarnessError

EVENTS: Final[tuple[str, ...]] = ("PostToolUse", "SessionStart", "SessionEnd")
MOVED: Final = "_moved"
_HOME_FOLDERS: Final = frozenset({"Desktop", "Documents", "Downloads"})
_TEMPORARY: Final = (Path("/tmp"), Path("/private/tmp"))
_MOST_INSIDE: Final = 10_000
_MOST_BESIDE: Final = 1_000
_STORES_IN_FLIGHT: Final = 3
ACP_EVENTS: Final[tuple[str, ...]] = ("PreInvocation", "PostToolUse", "SessionStart")
START_S: Final = 15
DEFAULT_LEASE_MINUTES: Final = 240
DEFAULT_SCRATCH_WARN_MB: Final = 256
DEFAULT_SCRATCH_AGE_HOURS: Final = 12
DEFAULT_SCRATCH_CACHE_SECONDS: Final = 600
_MAX_SCRATCH_ENTRIES: Final = 2000
_SHELL_TOOLS: Final[frozenset[str]] = frozenset({"Bash", "run_command", "exec_command", "shell", "Shell"})
_READONLY_CMD_RE: Final = re.compile(
    r"^\s*(?:cd\s+[^;&|]+&&\s*)?(?:git\s+(?:status|log|diff|show|branch|rev-parse|ls-files|remote|tag)\b|"
    r"ls\b|cat\b|head\b|tail\b|rg\b|grep\b|fd\b|find\b|pwd\b|echo\b|which\b|stat\b|wc\b|"
    r"(?:\S+/)?harness\b|pytest\b|\.venv/bin/pytest\b)"
)
_SHELL_CLAIM_MAX_AGE_S: Final = 15.0
_SHELL_CLAIM_LIMIT: Final = 20
_SKIP_DIRS: Final[frozenset[str]] = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build", ".next"})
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


if TYPE_CHECKING:
    from harness_core import parity
    from harness_core.leak import Ruleset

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
  checkout TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(path, thread_id)
) STRICT;
CREATE INDEX IF NOT EXISTS claims_by_thread ON claims(thread_id, updated_at);
CREATE INDEX IF NOT EXISTS claims_by_expiry ON claims(updated_at);
"""


@dataclass(frozen=True)
class DirtyEntry:
    path: str
    repo: str
    code: str


@dataclass(frozen=True)
class RepoStatus:
    name: str
    path: Path
    branch: str
    dirty: tuple[DirtyEntry, ...]
    is_worktree: bool = False
    upstream_ref: str = ""
    upstream_behind: int | None = None
    unborn: bool = False


@dataclass(frozen=True)
class ClaimRecord:
    path: str
    thread_id: str
    provider: str
    goal: str
    source: str
    claimed_at: int
    updated_at: int
    checkout: str = ""
    message_thread_id: str = ""


@dataclass(frozen=True)
class ScratchWarning:
    path: str
    size_mb: float
    age_hours: float


def owned_paths(claims: Sequence[ClaimRecord], owners: frozenset[str]) -> list[str]:
    return sorted({c.path for c in claims if c.thread_id in owners})


def reported_claims(claims: Sequence[ClaimRecord], *, viewer: str = "", viewer_host: str = "") -> tuple[list[ClaimRecord], str]:
    present = {c.thread_id for c in claims}
    if viewer:
        present.add(viewer)
    links = {c.thread_id: c.message_thread_id for c in claims if c.message_thread_id in present and c.message_thread_id != c.thread_id}
    if viewer_host in present and viewer:
        links[viewer] = viewer_host
    counts = Counter(links.values())
    names = {n: h for n, h in links.items() if counts[h] == 1 and h not in links}
    if not names:
        return list(claims), viewer
    holders: dict[tuple[str, str], ClaimRecord] = {}
    for c in claims:
        label = names.get(c.thread_id, c.thread_id)
        key = (c.path, label)
        if key not in holders or c.thread_id == label:
            holders[key] = c if c.thread_id == label else replace(c, thread_id=label)
    return list(holders.values()), names.get(viewer, viewer)


def _typed_host(thread_id: str) -> bool:
    return thread_id.startswith(("mcp:", "thread:", "node:"))


def ensure_actor_links(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 3:
        return
    conn.execute("""CREATE TABLE actor_links(
        native_id TEXT NOT NULL, scope TEXT NOT NULL, provider TEXT NOT NULL,
        kind TEXT NOT NULL, host_id TEXT NOT NULL, observed_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL, source TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 1, conflict INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(native_id,scope)
    ) STRICT""")
    conn.execute("CREATE INDEX links_by_host ON actor_links(host_id,scope,expires_at)")
    conn.execute("CREATE INDEX links_by_expiry ON actor_links(expires_at)")
    conn.execute("PRAGMA user_version=3")


def shadow_links(conn: sqlite3.Connection | None, native_ids: set[str], *, now: int) -> dict[str, tuple[str, str]]:
    if not native_ids or conn is None or conn.execute("PRAGMA user_version").fetchone()[0] < 3:
        return {}
    rows = conn.execute(
        """SELECT a.* FROM json_each(?) n CROSS JOIN json_each(?) s
           CROSS JOIN actor_links a WHERE a.native_id=n.value AND a.scope=s.value""",
        (json.dumps(sorted(native_ids)), json.dumps(link_scopes())),
    )
    results: dict[str, tuple[str, str]] = {}
    for row in rows:
        key = row["native_id"]
        if row["expires_at"] <= now:
            results.setdefault(key, ("expired", ""))
        elif row["source"] != "cli" or not row["host_id"] or row["observed_at"] > now or row["conflict"] or (key in results and results[key][0] != "expired"):
            results[key] = ("conflict", "")
        else:
            results[key] = ("matched", row["host_id"])
    return results


def _observe_pairings(
    db: sqlite3.Connection,
    actor: Actor,
    native: dict[str, str],
    now: int,
    lease_minutes: int,
) -> None:
    ensure_actor_links(db)
    db.execute(
        """INSERT INTO actor_links(native_id,scope,provider,kind,host_id,observed_at,expires_at,source)
           SELECT key,?,?,value,?,?,?,'cli' FROM json_each(?) WHERE true
           ON CONFLICT(native_id,scope) DO UPDATE SET
           conflict=actor_links.expires_at>excluded.observed_at AND
                    (actor_links.conflict OR actor_links.host_id!=excluded.host_id),
           generation=actor_links.generation+(actor_links.expires_at<=excluded.observed_at),
           host_id=excluded.host_id,kind=excluded.kind,observed_at=excluded.observed_at,
           expires_at=excluded.expires_at,source=excluded.source""",
        (
            link_scope(actor.provider),
            actor.provider,
            actor.thread_id,
            now,
            now + lease_minutes * 60,
            json.dumps(native),
        ),
    )
    db.execute("DELETE FROM actor_links WHERE expires_at<=?", (now,))


def remember_message_target(config: paths.HarnessPaths, workspace: Path, actor: Actor, *, now: int | None = None) -> None:
    native = direct_pairings(actor)
    if native:
        with open_db(config, workspace, write=True) as db:
            cfg = effective_settings(db)
            if cfg["enabled"]:
                _observe_pairings(
                    db,
                    actor,
                    native,
                    int(time.time()) if now is None else now,
                    cfg["lease_minutes"],
                )


def git_folder(repo: Path) -> Path | None:
    try:
        first_line = (repo / ".git").read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except OSError, IndexError:
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    raw_dir = first_line.split(":", 1)[1].strip()
    if not raw_dir or "\0" in raw_dir:
        return None
    return (repo / raw_dir).resolve()


def repo_owner(repo: Path) -> Path | None:
    dotgit = repo / ".git"
    if not dotgit.is_file():
        return repo if dotgit.is_dir() else None
    gitdir = git_folder(repo)
    if gitdir is None:
        return None
    parts = gitdir.parts
    if len(parts) > 3 and parts[-3:-1] == (".git", "worktrees"):
        return gitdir.parents[2]
    return repo if gitdir.is_dir() else None


def _is_container_excluded(path: Path) -> bool:
    parts = path.parts
    if len(parts) <= 2:
        return True
    if parts[1] in ("tmp", "var", "proc", "sys", "dev", "etc", "usr", "opt"):
        if len(parts) <= 3:
            return True
    return False


def _project_of(folder: Path) -> Path:
    name = folder.name.removesuffix(MOVED)
    project = folder.with_name(name) if name else folder
    if project == folder or (project / ".git").exists() or not project.is_dir():
        return folder
    try:
        ignored = (folder / ".git/info/exclude").read_text(encoding="utf-8").split("\n")
    except OSError, UnicodeDecodeError:
        return folder
    return project if "*" in ignored else folder


def canonical_workspace(root: Path) -> Path:
    return _canonical_workspace(root.resolve(), repo_owner, _child_git_repos)


def _canonical_workspace(
    r: Path,
    owner: Callable[[Path], Path | None],
    children: Callable[[Path], list[Path]],
) -> Path:
    if (r / ".git").is_file():
        return _project_of(owner(r) or r)
    if (r / ".git").is_dir():
        return _project_of(r)
    if _is_container_excluded(r):
        return r
    around: Path | None = None
    for child in children(r):
        main = owner(child)
        if main is not None and main != child and main.name == child.name:
            if around is not None:
                return around
            around = main.parent
    return r if around is None or merely_holds(around) else around


def _comes_from(
    folder: Path,
    owner: Callable[[Path], Path | None],
    children: Callable[[Path], list[Path]],
) -> Path:
    mains: list[Path] = []
    for child in children(folder):
        main = owner(child)
        if main is None or main == child or main.name != child.name:
            return folder
        mains.append(main)
    return mains[0].parent if mains else folder


def _says_so(folder: Path) -> bool:
    return os.path.exists(folder / ".git") or os.path.isfile(folder / "t3.json")


def is_workspace(folder: Path) -> bool:
    return not (_is_container_excluded(folder) or _everybody_has(folder)) and (_says_so(folder) or os.path.isfile(folder / ".harness.toml"))


def _everybody_has(folder: Path) -> bool:
    home = _once("home", Path(os.environ.get("HOME", "")), lambda: paths.resolve().home)
    return folder in (home, folder.parent, *_TEMPORARY) or folder.parent == home and folder.name in _HOME_FOLDERS


def merely_holds(folder: Path) -> bool:
    if _everybody_has(folder):
        return True
    if _says_so(folder) or os.path.isfile(folder / ".harness.toml"):
        return False
    return _once("holds", folder, lambda: _has_a_workspace_in_it(folder))


def _has_a_workspace_in_it(folder: Path) -> bool:
    left = _MOST_INSIDE
    try:
        beside = folders_in(folder)
    except OSError:
        return False
    if len(beside) > _MOST_BESIDE:
        return True
    for entry in beside:
        if not _can_be_project(entry):
            continue
        if os.path.isfile(f"{entry.path}/t3.json") and not os.path.lexists(f"{entry.path}/.git"):
            return True
        repositories = 0
        with suppress(OSError), os.scandir(entry) as inside:
            for one in inside:
                left -= 1
                if _can_be_project(one) and _is_folder(one):
                    repositories += os.path.isdir(f"{one.path}/.git")
                if repositories > 1 or left < 0:
                    return True
    return False


def _can_be_project(entry: os.DirEntry[str]) -> bool:
    return not entry.name.startswith(".") and entry.name not in _SKIP_DIRS


def _multiple_repositories(checkouts: list[Path], owner: Callable[[Path], Path | None]) -> bool:
    if len(checkouts) < 2:
        return False
    first = None
    for checkout in checkouts:
        main = owner(checkout)
        if main is None:
            continue
        if first is not None and main != first:
            return True
        first = main
    return False


def repo_key(repo: Path, workspace: Path) -> str:
    at, ws = repo.resolve(), workspace.resolve()
    if at == ws or not at.is_relative_to(ws):
        return canonical_workspace(at).name
    inner = at.relative_to(ws).as_posix()
    if (ws / ".git").exists() and inner == canonical_workspace(ws).name:
        return "./" + inner
    return inner


def checkout_label(root: Path) -> str:
    r = root.resolve()
    canon = canonical_workspace(r)
    if canon != r:
        return f"worktree:{r.name}"
    return "root"


def workspace_id(root: Path) -> str:
    return inbox.identity(canonical_workspace(root))


_LOOK: ContextVar[dict[tuple[str, Path], Any] | None] = ContextVar("look", default=None)


@contextmanager
def one_look() -> Generator[None]:
    token = _LOOK.set({}) if _LOOK.get() is None else None
    try:
        yield
    finally:
        if token:
            _LOOK.reset(token)


def _once[T](what: str, where: Path, ask: Callable[[], T]) -> T:
    seen = _LOOK.get()
    if seen is None:
        return ask()
    if (what, where) not in seen:
        try:
            seen[what, where] = ask(), None
        except OSError as exc:
            seen[what, where] = None, exc
    answer, error = seen[what, where]
    if error:
        raise error.with_traceback(None)
    return answer


@one_look()
def resolve_workspace(start: Path | None = None) -> Path:
    base = _folder_of(start)
    owner = cache(repo_owner)
    children = cache(_few_repos)
    nearest: Path | None = None
    marks: list[Path] = []
    way = (base, *base.parents)
    for folder in way:
        if folder != base and _everybody_has(folder):
            break
        if (folder / ".git").exists():
            nearest = folder
            break
        if (folder / "t3.json").is_file() and not _is_container_excluded(folder):
            marks.append(folder)
    marked = next((one for one in marks if nearest is None or children(one)), None)
    if marked is not None:
        inner = way[: way.index(marked)]
        return next((one for one in inner if _is_a_group(one, owner, children)), marked)
    if nearest is not None:
        return _with_its_parent(nearest, owner, children)
    for folder in way:
        if _is_container_excluded(folder) or _everybody_has(folder):
            break
        main = _once("unmarked", folder, partial(_canonical_workspace, folder, owner, children))
        if main != folder and _says_so(main):
            return folder
    return base


@one_look()
def workspace_before(start: Path | None = None) -> Path:
    base = _folder_of(start)
    for folder in (base, *base.parents):
        if (folder / ".git").exists():
            return _with_its_parent(folder, repo_owner, _few_repos)
    return base


def _folder_of(start: Path | None) -> Path:
    base = (Path.cwd() if start is None else start).resolve()
    return base.parent if base.is_file() else base


def _with_its_parent(
    repo: Path,
    owner: Callable[[Path], Path | None],
    children: Callable[[Path], list[Path]],
) -> Path:
    parent = repo.parent
    if parent == repo or _is_container_excluded(parent) or _everybody_has(parent):
        return repo
    return parent if _says_so(parent) or _is_a_group(parent, owner, children) else repo


def _is_a_group(
    folder: Path,
    owner: Callable[[Path], Path | None],
    children: Callable[[Path], list[Path]],
) -> bool:
    return _multiple_repositories(children(folder), owner) and not merely_holds(_comes_from(folder, owner, children))


def _few_repos(folder: Path) -> list[Path]:
    try:
        return [] if len(folders_in(folder)) > _MOST_BESIDE else _child_git_repos(folder)
    except OSError:
        return []


def folders_in(where: Path) -> list[os.DirEntry[str]]:

    def ask() -> list[os.DirEntry[str]]:
        with os.scandir(where) as inside:
            return sorted(filter(_is_folder, inside), key=lambda entry: entry.name)

    return _once("folders", where, ask)


def _is_folder(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return True


def git_children(where: Path) -> list[tuple[os.DirEntry[str], OSError | None]]:

    def ask() -> list[tuple[os.DirEntry[str], OSError | None]]:
        found: list[tuple[os.DirEntry[str], OSError | None]] = []
        for entry in folders_in(where):
            if not entry.name.startswith("."):
                try:
                    os.lstat(f"{entry.path}/.git")
                    found.append((entry, None))
                except FileNotFoundError, NotADirectoryError:
                    continue
                except OSError as exc:
                    found.append((entry, OSError(exc.errno, exc.strerror, entry.path)))
        return found

    return _once("repositories", where, ask)


class Around(NamedTuple):
    folder: Path
    below: str
    shared: bool

    def store(self, config: paths.HarnessPaths, kind: str) -> Path:
        return config.state / kind / (inbox.identity(self.folder) + ".sqlite3")


def around(workspace: Path) -> Around | None:
    main = canonical_workspace(workspace)
    if main.parent == main:
        return None
    return Around(main.parent, main.name + "/", (main / ".git").exists())


def is_there(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError, NotADirectoryError, ValueError:
        return False
    except OSError as exc:
        if exc.errno in (errno.ENAMETOOLONG, errno.ELOOP):
            return False
        leads = Path(os.path.realpath(path))
        raise _closed(next(filter(os.path.lexists, leads.parents))) from None
    return True


def _closed(folder: Path) -> HarnessError:
    from harness_core import workspace_policy

    return workspace_policy.InDoubt(folder)


def own_children(folder: Path) -> list[tuple[Path, OSError | None]]:
    from harness_core import workspace_policy

    return [(Path(entry), error) for entry, error in git_children(folder) if not isinstance(error, PermissionError) or workspace_policy.is_own(entry)]


def _child_git_repos(root: Path) -> list[Path]:
    try:
        found = git_children(root)
    except OSError:
        return []
    return [Path(entry) for entry, error in found if not error and entry.name not in _SKIP_DIRS and os.path.exists(f"{entry.path}/.git")]


def discover_repos(workspace: Path) -> list[Path]:
    root = workspace.resolve()
    if not is_there(root):
        return []
    found = [root] if is_there(root / ".git") else []
    try:
        inside = own_children(root)
    except NotADirectoryError:
        return found
    except OSError:
        raise _closed(root) from None
    return found + [repo for repo, closed in inside if repo.name not in _SKIP_DIRS and (not found if closed else (repo / ".git").exists())]


def led_out(path: str) -> str:
    before, back, after = f"{path}/".rpartition("/../")
    if not back or not os.path.isabs(path) or "\0" in path:
        return path
    return str(Path(os.path.realpath(before + "/.."), after.strip("/")))


def normalize_claim_path(workspace: Path, raw: str | Path) -> str | None:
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


def open_db(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    write: bool = False,
) -> Any:
    return _open_store(config, _db_path(config, workspace), write=write)


@contextmanager
def workspace_store(state: Path, path: Path, ddl: str, *, write: bool, versioned: bool = False) -> Generator[Any]:
    if write:
        files.ensure_private_dir(path.parent, base=state)
    else:
        try:
            path.stat()
        except FileNotFoundError:
            yield None
            return
    conn = files.open_sqlite(path, write=write, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    with closing(conn), conn:
        if write:
            conn.execute("PRAGMA synchronous=NORMAL")
            if not versioned or conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                files.share_sqlite(conn)
                conn.executescript("BEGIN IMMEDIATE;" + ddl)
                with suppress(OSError):
                    path.chmod(0o600)
            else:
                conn.execute("BEGIN IMMEDIATE")
        yield conn if write or files.has_schema(conn) else None


@contextmanager
def _open_store(config: paths.HarnessPaths, path: Path, *, write: bool = False) -> Any:
    with workspace_store(config.state, path, _DDL, write=write, versioned=True) as conn:
        if write:
            if conn.execute("PRAGMA user_version").fetchone()[0] < 2:
                if not any(r["name"] == "checkout" for r in conn.execute("PRAGMA table_info(claims)")):
                    conn.execute("ALTER TABLE claims ADD COLUMN checkout TEXT NOT NULL DEFAULT ''")
                conn.execute("PRAGMA user_version=2")
        yield conn


def _parse_int_setting(raw: str | None, default: int, *, minimum: int = 1, maximum: int = 100_000) -> int:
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
                for r in conn.execute("SELECT key, value FROM meta WHERE key IN ('enabled','lease_minutes','scratch_warn_mb','scratch_cache_seconds')")
            }
        except sqlite3.Error:
            stored = {}
    lease = _parse_int_setting(
        e.get("HARNESS_RADAR_LEASE_MINUTES") or stored.get("lease_minutes"),
        DEFAULT_LEASE_MINUTES,
        minimum=5,
        maximum=radar_sessions.MAX_LEASE_MINUTES,
    )
    scratch_mb = _parse_int_setting(
        e.get("HARNESS_RADAR_SCRATCH_WARN_MB") or stored.get("scratch_warn_mb"),
        DEFAULT_SCRATCH_WARN_MB,
        minimum=16,
        maximum=65_536,
    )
    scratch_cache_s = _parse_int_setting(
        e.get("HARNESS_RADAR_SCRATCH_CACHE_SECONDS") or stored.get("scratch_cache_seconds"),
        DEFAULT_SCRATCH_CACHE_SECONDS,
        minimum=0,
        maximum=86_400,
    )
    env_flag = e.get("HARNESS_RADAR")
    if env_flag is not None:
        enabled = env_flag.strip().lower() not in ("0", "false", "off", "no")
    else:
        enabled = stored.get("enabled", "1") != "0"
    return {
        "lease_minutes": lease,
        "scratch_warn_mb": scratch_mb,
        "scratch_cache_seconds": scratch_cache_s,
        "enabled": enabled,
    }


def configure(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    lease_minutes: int | None = None,
    scratch_warn_mb: int | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    ws = workspace.resolve()
    pairs: list[tuple[str, str]] = []
    if lease_minutes is not None:
        if lease_minutes < 5 or lease_minutes > radar_sessions.MAX_LEASE_MINUTES:
            raise HarnessError("radar_setting_invalid")
        pairs.append(("lease_minutes", str(lease_minutes)))
    if scratch_warn_mb is not None:
        if scratch_warn_mb < 16 or scratch_warn_mb > 65_536:
            raise HarnessError("radar_setting_invalid")
        pairs.append(("scratch_warn_mb", str(scratch_warn_mb)))
    if enabled is not None:
        pairs.append(("enabled", "1" if enabled else "0"))
    with open_db(config, ws, write=True) as conn:
        assert conn is not None
        if pairs:
            conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                pairs,
            )
        return effective_settings(conn)


def _thread_index_slot(config: paths.HarnessPaths, thread_id: str) -> Path:
    key = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()
    return config.state / "radar" / "threads" / (key + ".json")


def _index_entries(slot: Path, *, repair: bool = False) -> list[str]:
    from harness_core.errors import render

    try:
        saved = files.read_state(slot)
    except HarnessError as exc:
        if not repair or exc.code != "state_file_invalid":
            raise
        print("warning radar index rebuilding " + render(exc), file=sys.stderr)
        return []
    raw = saved.get("workspaces", []) if isinstance(saved, dict) else None
    valid = [w for w in raw if isinstance(w, str) and "\x00" not in w and Path(w).is_absolute()] if isinstance(raw, list) else []
    if valid != raw:
        print("warning radar_thread_index_invalid", file=sys.stderr)
    return valid


def _record_thread_workspaces(config: paths.HarnessPaths, thread_id: str, workspaces: Sequence[Path]) -> None:
    from harness_core.errors import render

    slot = _thread_index_slot(config, thread_id)
    roots: list[str] = []
    for ws in workspaces:
        try:
            roots.append(str(canonical_workspace(ws)))
        except (OSError, HarnessError) as exc:
            print("warning radar index " + render(exc), file=sys.stderr)
    try:
        try:
            if set(roots).issubset(_index_entries(slot)):
                return
        except HarnessError as exc:
            if exc.code != "state_file_invalid":
                raise
        files.ensure_private_dir(slot.parent, base=config.state)
        with files.exclusive_lock(slot.parent / f".{slot.name}.lock", timeout_s=1.0):
            before = _index_entries(slot, repair=True)
            recent = before.copy()
            for root in roots:
                if root not in recent:
                    recent = [*recent, root][-16:]
            if recent != before:
                files.atomic_write(slot, json.dumps({"workspaces": recent}).encode())
    except (OSError, HarnessError) as exc:
        print("warning radar index " + render(exc), file=sys.stderr)


def release_thread_everywhere(
    config: paths.HarnessPaths,
    thread_id: str | Actor,
    *,
    extra_workspace: Path | None = None,
    state: Path | None = None,
    ended: radar_sessions.End | None = None,
) -> int:
    from harness_core.errors import render

    ids = actor_ids(thread_id) if isinstance(thread_id, Actor) else owner_ids(thread_id)
    workspaces: set[Path] = set()
    indexes: list[Path] = []
    for tid in ids:
        slot = _thread_index_slot(config, tid)
        try:
            workspaces.update(Path(w) for w in _index_entries(slot))
            indexes.append(slot)
        except (OSError, HarnessError) as exc:
            print("warning radar index " + render(exc), file=sys.stderr)
    if extra_workspace is not None:
        workspaces.add(extra_workspace)
    total = 0
    failed = False
    seen: set[Path] = set()
    for candidate in workspaces:
        try:
            ws = canonical_workspace(candidate)
            if ws in seen:
                continue
            seen.add(ws)
            if not ws.exists() and not _db_path(config, ws).is_file():
                raise HarnessError("radar_workspace_missing")
            total += _release_claims(config, ws, ids, ended=ended)
        except (OSError, ValueError, RuntimeError, sqlite3.Error, HarnessError) as exc:
            failed = True
            print("warning radar release " + render(exc), file=sys.stderr)
    if ended and not ended.first:
        return total
    cleanup = [] if failed else indexes
    roots = {config.state / "radar"}
    if state is not None:
        roots.add(state)
    cleanup.extend(_pending_slot(root, tid) for root in roots for tid in ids)
    for path in cleanup:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            print("warning radar cleanup " + render(exc), file=sys.stderr)
    return total


class _Turn(NamedTuple):
    previous: Future[None]
    opened: Event
    saved: Future[None]

    def run[T, R](self, claim: Callable[[T, _Turn], R], key: T) -> R:
        try:
            result = claim(key, self)
            if not self.saved.done():
                self.previous.result()
                self.saved.set_result(None)
            return result
        except BaseException as exc:
            if not self.saved.done():
                self.saved.set_exception(exc)
            raise
        finally:
            self.opened.set()


def claim_paths(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: Actor,
    raw_paths: Sequence[str | Path],
    *,
    goal: str = "",
    source: str = "manual",
    now: int | None = None,
    committed: dict[str, list[Path]] | None = None,
    session: str = "",
    began: int | None = None,
    origin: claim_scope.Marks | None = None,
    disputed: list[str] | None = None,
    sources: Sequence[tuple[Path, list[str]]] = (),
    stores: dict[Path, Path] | None = None,
    turn: _Turn | None = None,
    saved: Callable[[], None] | None = None,
) -> tuple[list[str], list[ClaimRecord]]:
    began = began or time.time_ns()
    ws = workspace.resolve()
    normal = cache(partial(normalize_claim_path, ws))
    normalized = sorted({p for raw in raw_paths if (p := normal(raw)) is not None})
    if not normalized:
        return [], []
    ts = int(time.time()) if now is None else now
    clean_goal = " ".join(goal.split())[:200]

    def record(conn: sqlite3.Connection, names: list[str], cfg: dict[str, Any], cutoff: int) -> tuple[list[ClaimRecord], str]:
        if (
            os.environ.get("T3CODE_THREAD_ID")
            and checkout_label(ws) != "root"
            and ws.name.startswith("t3-")
            and ws.parent.parent == paths.t3_home(home=config.home) / "worktrees"
        ):
            conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('linked_observation',?)",
                (
                    json.dumps(
                        {
                            "time": ts,
                            "checkout": str(ws),
                            "version": os.environ.get("T3CODE_VERSION", ""),
                        }
                    ),
                ),
            )
        if source == "manual" and cfg["enabled"] and (native := direct_pairings(actor)):
            _observe_pairings(conn, actor, native, ts, cfg["lease_minutes"])
        payload = json.dumps(names)
        prune_claim_rows(conn, cutoff=cutoff)
        if source == "manual" and actor.steerable:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                ("contact:" + actor.thread_id, actor.thread_id),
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
            """INSERT INTO claims(path, thread_id, claimed_at, updated_at, source, checkout)
               SELECT j.value, ?, ?, ?, ?, ? FROM json_each(?) j WHERE true
               ON CONFLICT(path, thread_id) DO UPDATE SET
                 updated_at=excluded.updated_at,
                 checkout=excluded.checkout,
                 source=CASE WHEN claims.source='manual' THEN 'manual' ELSE excluded.source END""",
            (actor.thread_id, ts, ts, source, str(ws), payload),
        )
        native = session or inbox.native_session(None)
        radar_sessions.remember(conn, actor.thread_id, payload, native if native in actor_ids(actor) else "", began, cutoff)
        rows = conn.execute(
            """SELECT c.*, t.provider, t.goal, m.value AS direct_contact, s.value AS sessions
               FROM claims c
               JOIN json_each(?) j ON j.value = c.path
               JOIN threads t ON t.thread_id = c.thread_id
               LEFT JOIN meta m ON m.key='contact:'||c.thread_id AND m.value=c.thread_id
               LEFT JOIN meta s ON s.key='sessions:'||json_array(c.thread_id,c.path)
               WHERE c.thread_id != ? AND c.updated_at >= ?
               ORDER BY c.path, c.updated_at DESC""",
            (payload, actor.thread_id, cutoff),
        ).fetchall()
        return _claim_records(conn, radar_sessions.visible(config.state, rows), ts, actor.thread_id)

    refused = disputed if disputed is not None else []
    origin = claim_scope.capture(ws, normalized) if origin is None else origin
    by_source: dict[Path, set[str]] = {}
    if any(at != ws for at, _ in sources):
        for at, names in sources:
            by_source.setdefault(at, set()).update(p for name in names if (p := normal(name)))

    def opted_in(at: Path) -> bool:
        if at == ws:
            return True
        if not stores or at not in stores:
            return _enabled(config, at)
        with _open_store(config, stores[at]) as db:
            return bool(effective_settings(db)["enabled"])

    verified = claim_scope.verified(ws, normalized, origin, refused)
    retried = False
    peers, contact, cutoff = list[ClaimRecord](), "", 0
    while verified:
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            if turn:
                turn.opened.set()
            cfg = effective_settings(conn)
            if source == "auto" and not cfg["enabled"]:
                return [], []
            normalized = claim_scope.current(ws, verified)
            if len(normalized) == len(verified):
                cutoff = ts - int(cfg["lease_minutes"]) * 60
                peers, contact = record(conn, normalized, cfg, cutoff)
                if turn:
                    turn.previous.result()
                if by_source:
                    allowed = set[str]().union(*(names for at, names in by_source.items() if opted_in(at)))
                    verified = {p: m for p, m in verified.items() if p in allowed}
                confirmed = claim_scope.current(ws, verified)
                if normalized == confirmed:
                    break
            else:
                confirmed = normalized
            conn.rollback()
        if not retried:
            verified = claim_scope.verified(ws, list(verified), origin, refused)
            retried = True
        else:
            stable = set(confirmed)
            refused.extend(p for p in verified if p not in stable)
            verified = {p: m for p, m in verified.items() if p in stable}
    normalized = list(verified)
    if disputed is None and refused:
        print(claim_scope.warning(ws, refused), file=sys.stderr)
    if not normalized:
        return [], []
    if committed is None:
        _record_thread_workspaces(config, actor.thread_id, [ws])
    else:
        committed.setdefault(actor.thread_id, []).append(ws)
        if saved:
            saved()
        if turn:
            turn.saved.set_result(None)
    mine = actor_ids(actor)
    peers += [c for c in _around_for_a_hook(config, ws, ts) if c.path in normalized and c.thread_id not in mine]
    peers = [c for c in _let_go(peers, cutoff) if c.updated_at >= cutoff]
    holders, me = reported_claims(peers, viewer=actor.thread_id, viewer_host=contact)
    return normalized, [c for c in holders if c.thread_id != me]


def release_paths(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str,
    raw_paths: Sequence[str | Path] | None = None,
) -> int:
    return _release_claims(config, workspace, owner_ids(thread_id), raw_paths)


def _release_claims(
    config: paths.HarnessPaths,
    workspace: Path,
    ids: frozenset[str],
    raw_paths: Sequence[str | Path] | None = None,
    *,
    ended: radar_sessions.End | None = None,
) -> int:
    ws = workspace.resolve()
    owners = json.dumps(sorted(ids))
    query = "DELETE FROM claims WHERE thread_id IN (SELECT value FROM json_each(?))"
    args: list[str | int] = [owners]
    normalized: list[str] = []
    if raw_paths:
        normalized = sorted({p for raw in raw_paths if (p := normalize_claim_path(ws, raw)) is not None})
        if not normalized:
            return 0
        query += " AND path IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(normalized))
    if ended:
        query += """ AND (SELECT count(*)=1 AND min(j.key=? AND j.type='integer' AND j.value<=?)
            FROM meta s, json_each(s.value) j WHERE s.key='sessions:'||json_array(claims.thread_id,claims.path))"""
        args.extend((ended.key, ended.at))
    released = 0
    if _db_path(config, ws).is_file():
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            if ended and not effective_settings(conn)["enabled"]:
                return 0
            removed = conn.execute(query + " RETURNING 'sessions:'||json_array(thread_id,path)", args).fetchall()
            released = len(removed)
            if removed:
                conn.execute("DELETE FROM meta WHERE key IN (SELECT value FROM json_each(?))", (json.dumps([row[0] for row in removed]),))
            conn.execute(
                """DELETE FROM threads WHERE thread_id IN (SELECT value FROM json_each(?))
                   AND NOT EXISTS (SELECT 1 FROM claims WHERE thread_id=threads.thread_id)""",
                (owners,),
            )
            conn.execute(
                """DELETE FROM meta WHERE key IN (
                    SELECT 'contact:' || value FROM json_each(?) j
                    WHERE NOT EXISTS (SELECT 1 FROM claims WHERE thread_id=j.value))""",
                (owners,),
            )
    there = around(ws)
    if there and (mine := [there.below + c.path for c in claims_from_around(config, ws) if c.thread_id in ids and (not normalized or c.path in normalized)]):
        released += _release_claims(config, there.folder, ids, mine, ended=ended)
    return released


def prune_claim_rows(conn: sqlite3.Connection, *, cutoff: int, gc_at: int | None = None) -> int:
    conn.execute("DELETE FROM meta WHERE key IN (SELECT 'sessions:'||json_array(thread_id,path) FROM claims WHERE updated_at < ?)", (cutoff,))
    removed = conn.execute("DELETE FROM claims WHERE updated_at < ?", (cutoff,)).rowcount
    if removed or gc_at is not None:
        conn.execute("""DELETE FROM meta WHERE key GLOB 'contact:*'
            AND NOT EXISTS (SELECT 1 FROM claims WHERE thread_id=substr(meta.key,9))""")
    conn.execute(
        "DELETE FROM threads WHERE updated_at < ? AND NOT EXISTS (SELECT 1 FROM claims WHERE thread_id=threads.thread_id)",
        (cutoff,),
    )
    if gc_at is not None and conn.execute("PRAGMA user_version").fetchone()[0] >= 3:
        conn.execute("DELETE FROM actor_links WHERE expires_at<=?", (gc_at,))
    return removed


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
        return prune_claim_rows(conn, cutoff=cutoff, gc_at=ts)


def active_claims(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None = None,
    include_expired: bool = False,
) -> tuple[list[ClaimRecord], dict[str, Any]]:
    claims, cfg, _ = _read_claims(config, workspace, now=now, include_expired=include_expired)
    return claims, cfg


def _read_claims(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    now: int | None,
    include_expired: bool = False,
    viewer: str = "",
    for_hook: bool = False,
) -> tuple[list[ClaimRecord], dict[str, Any], str]:
    ws = workspace.resolve()
    ts = int(time.time()) if now is None else now
    ask = _around_for_a_hook if for_hook else claims_from_around
    around = ask(config, ws, now=ts)
    claims, contact = list[ClaimRecord](), ""
    with open_db(config, ws, write=False) as conn:
        cfg = effective_settings(conn)
        cutoff = ts - int(cfg["lease_minutes"]) * 60
        since = 0 if include_expired else cutoff
        if conn is not None:
            claims, contact = _claims_since(config, conn, since, ts, viewer)
    here = {(c.path, c.thread_id) for c in claims}
    claims += [c for c in around if (c.path, c.thread_id) not in here]
    claims = _let_go(claims, cutoff)
    return [c for c in claims if c.updated_at >= since], cfg, contact


def _let_go(claims: list[ClaimRecord], cutoff: int) -> list[ClaimRecord]:
    from harness_core import threads

    names = {one for c in claims for one in (c.thread_id, c.message_thread_id) if one}
    try:
        over = threads.over(names) if names else set[str]()
    except _UNREAD:
        return claims
    return [replace(c, updated_at=min(c.updated_at, cutoff - 1)) if over & {c.thread_id, c.message_thread_id} else c for c in claims]


def _claims_since(
    config: paths.HarnessPaths, conn: sqlite3.Connection, cutoff: int, ts: int, viewer: str = "", below: str = ""
) -> tuple[list[ClaimRecord], str]:
    rows = conn.execute(
        """SELECT c.*, t.provider, t.goal, m.value AS direct_contact, s.value AS sessions
           FROM claims c
           JOIN threads t ON t.thread_id = c.thread_id
           LEFT JOIN meta m ON m.key='contact:'||c.thread_id AND m.value=c.thread_id
           LEFT JOIN meta s ON s.key='sessions:'||json_array(c.thread_id,c.path)
           WHERE c.updated_at >= ? AND substr(c.path, 1, length(?)) = ?
           ORDER BY c.updated_at DESC, c.path, c.thread_id""",
        (cutoff, below, below),
    ).fetchall()
    return _claim_records(conn, radar_sessions.visible(config.state, rows), ts, viewer)


def claims_from_around(config: paths.HarnessPaths, workspace: Path, *, now: int | None = None) -> list[ClaimRecord]:
    if (there := around(workspace)) is None:
        return []
    with _open_store(config, there.store(config, "radar")) as conn:
        if conn is None:
            return []
        ts = int(time.time()) if now is None else now
        cutoff = ts - int(effective_settings(conn)["lease_minutes"]) * 60
        claims, _ = _claims_since(config, conn, cutoff, ts, below=there.below)
    return [
        replace(
            c,
            path=c.path.removeprefix(there.below),
            checkout=c.checkout and str(Path(c.checkout) / there.below),
        )
        for c in claims
    ]


_UNREAD: Final = (sqlite3.Error, OSError, HarnessError)


def _around_for_a_hook(config: paths.HarnessPaths, workspace: Path, now: int) -> list[ClaimRecord]:
    try:
        return claims_from_around(config, workspace, now=now)
    except _UNREAD as exc:
        from harness_core.errors import render

        print("warning radar around " + render(exc), file=sys.stderr)
        return []


def _unread_around(config: paths.HarnessPaths, workspace: Path) -> list[tuple[str, Path]]:
    if (there := around(workspace)) is None:
        return []
    unread: list[tuple[str, Path]] = []
    for what, kind, table in (
        ("claims", "radar", "claims"),
        ("locks", "locks", "resource_locks"),
    ):
        if not there.shared and kind != "radar":
            continue
        if (path := there.store(config, kind)).is_file():
            try:
                with closing(files.open_sqlite(path, timeout=1.0)) as db:
                    if files.has_schema(db):
                        db.execute(f"SELECT rowid FROM {table} LIMIT 1").fetchone()
            except _UNREAD:
                unread.append((what, path))
    return unread


def require_around(config: paths.HarnessPaths, workspace: Path) -> None:
    if unread := _unread_around(config, workspace):
        raise HarnessError("around_unreadable", paths=[path for _, path in unread])


def _claim_records(conn: sqlite3.Connection, rows: list[sqlite3.Row], ts: int, viewer: str) -> tuple[list[ClaimRecord], str]:
    if not rows:
        return [], ""
    native = {r["thread_id"] for r in rows if not r["direct_contact"] and not _typed_host(r["thread_id"])}
    if viewer and not _typed_host(viewer) and all(r["thread_id"] != viewer for r in rows):
        native.add(viewer)
    hints = shadow_links(conn, native, now=ts)
    return [
        ClaimRecord(
            path=str(r["path"]),
            thread_id=str(r["thread_id"]),
            provider=str(r["provider"]),
            goal=str(r["goal"]),
            source=str(r["source"]),
            claimed_at=int(r["claimed_at"]),
            updated_at=int(r["updated_at"]),
            checkout=str(r["checkout"]) if "checkout" in r.keys() else "",
            message_thread_id=(hints.get(r["thread_id"], ("", ""))[1] if r["thread_id"] in native else r["thread_id"]),
        )
        for r in rows
    ], hints.get(viewer, ("", ""))[1]


STATUS_S: Final = 5


def git_repo_status(repo: Path, workspace: Path, *, directories: bool = False) -> RepoStatus:
    from harness_core.leak import repository

    ws = workspace.resolve()
    rp = repo.resolve()
    is_wt = (rp / ".git").is_file()
    prefix = "" if rp == ws else rp.relative_to(ws).as_posix() + "/"
    name = rp.name if rp == ws else rp.relative_to(ws).as_posix()
    flags = ("--porcelain=v1", "-z", "-b", "--ignore-submodules=dirty", "--no-renames")
    untracked = "-unormal" if directories else "-uall"
    plain = "-c", "status.submoduleSummary=false"
    try:
        with repository.within(STATUS_S):
            said = repository.git(rp, *plain, "status", *flags, untracked)
    except HarnessError as exc:
        raise HarnessError("git_status_failed", paths=[rp], detail=exc.detail) from None
    branch = "HEAD"
    unborn = False
    entries: list[DirtyEntry] = []
    tokens = said.split(b"\x00")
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
                unborn = True
                head = head[len("No commits yet on ") :]
            branch = head or "HEAD"
            continue
        if len(text) < 4:
            continue
        code = text[:2]
        rel = text[3:]
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            i += 1
        if rel.endswith("/") and (rp / rel.rstrip("/") / ".git").exists():
            continue
        entries.append(DirtyEntry(path=prefix + rel, repo=name, code=code))
    return RepoStatus(
        name=name,
        path=rp,
        branch=branch,
        dirty=tuple(entries),
        is_worktree=is_wt,
        unborn=unborn,
    )


def scratch_warnings(
    *,
    shm_root: Path = Path("/dev/shm"),
    warn_mb: int = DEFAULT_SCRATCH_WARN_MB,
    max_age_hours: int = DEFAULT_SCRATCH_AGE_HOURS,
    now: float | None = None,
) -> list[ScratchWarning]:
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
        if size_mb >= warn_mb or (entry.is_dir(follow_symlinks=False) and age_h >= max_age_hours and size_mb >= 50.0):
            warnings.append(
                ScratchWarning(
                    path=entry.path,
                    size_mb=round(size_mb, 1),
                    age_hours=round(age_h, 1),
                )
            )
    return sorted(warnings, key=lambda w: w.size_mb, reverse=True)


def _all_repo_statuses(workspace: Path, *, directories: bool = False) -> tuple[list[RepoStatus], dict[Path, parity.Broken]]:
    from harness_core import parity

    repos = discover_repos(workspace)

    def ask(repo: Path) -> RepoStatus:
        return git_repo_status(repo, workspace, directories=directories)

    if len(repos) < 2:
        found, broken = parity.apart(repos, ask)
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(repos))) as pool:
            asked = {repo: pool.submit(ask, repo) for repo in repos}
            found, broken = parity.apart(repos, lambda repo: asked[repo].result())
    return [*found.values()], broken


def cached_scratch_warnings(
    config: paths.HarnessPaths,
    *,
    shm_root: Path = Path("/dev/shm"),
    warn_mb: int = DEFAULT_SCRATCH_WARN_MB,
    max_age_hours: int = DEFAULT_SCRATCH_AGE_HOURS,
    cache_ttl_s: int = DEFAULT_SCRATCH_CACHE_SECONDS,
    now: float | None = None,
) -> list[ScratchWarning]:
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
                if isinstance(rpath, str) and isinstance(rsize, (int, float)) and isinstance(rage, (int, float)):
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
    compare_topics: bool = True,
    use_scratch_cache: bool = False,
    advisory: bool = False,
    for_hook: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> dict[str, Any]:
    ws = workspace.resolve()
    if not for_hook:
        require_around(config, ws)
    ts = int(time.time()) if now is None else now
    from harness_core import parity

    records, cfg, contact = _read_claims(
        config,
        ws,
        now=ts,
        include_expired=True,
        viewer=self_thread or "",
        for_hook=for_hook,
    )
    claims = [c for c in records if c.updated_at >= ts - int(cfg["lease_minutes"]) * 60]
    inventory = parity.leftovers_snapshot(
        config,
        ws,
        now=ts,
        claims=records,
        lease_minutes=int(cfg["lease_minutes"]),
        advisory=advisory,
        topics="requested" if compare_topics else "not_requested",
        shown=True,
    )
    mine: list[tuple[str, dict[str, Any]]] = []
    elsewhere: list[dict[str, Any]] = []
    repos: list[RepoStatus] = []
    for r in inventory["repos"]:
        folder = parity.own_checkout(inventory, r)
        own = [d for d in r["dirty"] if d["checkout"] == folder]
        mine.extend((r["repo"], d) for d in own)
        elsewhere.extend(d for d in r["dirty"] if d["checkout"] != folder)
        if r["here"] is None:
            continue
        repos.append(
            RepoStatus(
                name=r["repo"],
                path=Path(folder),
                branch=r["here"]["branch"] or "HEAD",
                dirty=tuple(DirtyEntry(d["path"], r["repo"], d["code"]) for d in own),
                is_worktree=checkout_label(ws) != "root",
                upstream_ref=(r["line"] or "").removeprefix("refs/remotes/"),
                upstream_behind=r["here"]["behind"],
            )
        )

    visible, owner = reported_claims(claims, viewer=self_thread or "", viewer_host=contact)
    by_path: dict[str, dict[str, ClaimRecord]] = {}
    by_thread: dict[str, list[ClaimRecord]] = {}
    for c in visible:
        by_path.setdefault(c.path, {}).setdefault(c.thread_id, c)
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
                        for h in holders.values()
                    ],
                }
            )

    all_dirty = [d for repo in repos for d in repo.dirty]
    claimed_paths = set(by_path)
    unclaimed_dirty = [DirtyEntry(d["path"], repo, d["code"]) for repo, d in mine if not d["owners"]]
    unclaimed_groups = Counter("/".join(d.path.split("/")[:2]) if "/" in d.path else d.path for d in unclaimed_dirty)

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
                "message_thread_id": latest.message_thread_id or None,
                "is_self": tid == owner,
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
    from harness_core import clash_left, git_packs, migration_view, neighbours, pulls
    from harness_core import locks as locks_mod
    from harness_core import sensors as sensors_mod

    active_locks = locks_mod.list_locks(config, ws, now=ts, strict=not for_hook)
    active_migrations = locks_mod.list_migrations(config, ws)
    stale_wts = parity.stale(inventory)

    dirty_alembic_dirs: set[Path] = set()
    dirty_alembic_files: list[str] = []
    viewer = owner_ids(self_thread or "")
    for _, dirty in mine:
        path = dirty["path"]
        parts = path.split("/")
        if path.endswith(".py") and len(parts) >= 3 and parts[-2] == "versions" and parts[-3] in ("alembic", "migrations"):
            if advisory and dirty["owners"] and viewer.isdisjoint(dirty["owners"]):
                continue
            full = ws / path
            if full.is_file():
                dirty_alembic_dirs.add(full.parent)
                dirty_alembic_files.append(path)
    alembic_warnings = (
        [
            f.to_dict()
            for f in sensors_mod.scan_alembic_dirs(
                ws,
                dirty_alembic_dirs,
                touched_files=dirty_alembic_files,
                advisory=advisory,
                known=partial(migration_view.headers, config.state),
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
        "leftovers": inventory,
        "lost_commits": git_packs.said([Path(r["path"]) for r in inventory["repos"]]),
        "clash_memories": clash_left.memories([Path(r["path"]) for r in inventory["repos"]]),
        "dirty_total": len(all_dirty),
        "claimed_count": len(claimed_paths),
        "around_missing": [f"{what} ({path})" for what, path in _unread_around(config, ws)] if for_hook else [],
        "unclaimed_dirty_count": len(unclaimed_dirty),
        "other_checkouts": {
            "count": len({d["checkout"] for d in elsewhere}),
            "dirty": len(elsewhere),
            "unclaimed": sum(1 for d in elsewhere if not d["owners"]),
        },
        "unclaimed_top_areas": [{"area": area, "count": count} for area, count in unclaimed_groups.most_common(min(6, inventory["display_limit"]))],
        "threads": threads_summary,
        "collisions": collisions,
        "locks": active_locks,
        "migrations": active_migrations,
        "migration_lines": migration_view.brief(config.state, ws, viewer),
        "everywhere": neighbours.overview(config.state, viewer, float(ts)),
        "pull_requests": pulls.of_project(config.state, ws),
        "alembic_warnings": alembic_warnings,
        "scratch_warnings": [{"path": w.path, "size_mb": w.size_mb, "age_hours": w.age_hours} for w in scratch],
        "stale_worktrees": stale_wts,
    }


def _format_repo_chip(r: dict[str, Any]) -> str:
    wt = " [wt]" if r.get("is_worktree") else ""
    behind = r.get("upstream_behind")
    up_ref = str(r.get("upstream_ref") or "")
    drift = ""
    if up_ref and behind is None:
        drift = ", behind unknown"
    elif up_ref and behind:
        drift = f", behind {up_ref} by {behind}"
    return f"{r['name']}@{r['branch']}{wt} ({r['dirty_count']} dirty{drift})"


LOCAL_CLAIM_NOTE: Final = "Local claims cover workspace paths and do not verify ownership in the current project."


def format_radar_text(data: dict[str, Any]) -> str:
    checkout = str(data.get("checkout", "root"))
    canon = str(data.get("canonical_workspace", data["workspace"]))
    header = f"Workspace: {data['workspace']}"
    if checkout != "root":
        header += f" [{checkout} -> {Path(canon).name}]"
    from harness_core import parity

    lines: list[str] = [header]
    inventory = data.get("leftovers", {})
    if inventory.get("topic_comparison") == "not_requested" and any(not branch["protected"] for repo in inventory["repos"] for branch in repo["branches"]):
        lines.append(f"Branch history not compared. Run {parity.topic_retry(data['workspace'])}")
    for repo in inventory.get("repos", []):
        if repo.get("line_source") in ("no_remote", "line_unpublished"):
            lines.append(f"{repo['repo']} {repo['line_source']}. No cached line to compare.")
        lines.append(
            f"{repo['repo']} local branches absent on remote: {repo['local_branches_absent_remote'] if repo['local_branches_absent_remote'] is not None else 'unknown'}"
        )
        lines.extend(f"{repo['repo']}: {one}" for one in repo.get("remarks", [])[:3])
    for issue in inventory.get("issues", []):
        lines.append(f"NOT READY {parity.describe(issue)}. Run {issue['next_command']}")
    lines.extend(f"MISSING COMMIT {one}" for one in data.get("lost_commits", []))
    lines.extend(data.get("clash_memories", []))
    repos = cast(list[dict[str, Any]], data["repos"])
    if repos:
        lines.append("Repos: " + " | ".join(_format_repo_chip(r) for r in repos))
    else:
        some = any(i["code"] != "parity_no_repositories" for i in inventory["issues"])
        lines.append(f"Repos: none {'that can be read' if some else 'detected'}")
    threads = cast(list[dict[str, Any]], data["threads"])
    lines.append(f"Claims: {data['claimed_count']} files across {len(threads)} active thread(s); {data['unclaimed_dirty_count']} unclaimed dirty file(s)")
    if data["claimed_count"]:
        lines.append(LOCAL_CLAIM_NOTE)
    others = cast(dict[str, int], data["other_checkouts"])
    if others["dirty"]:
        lines.append(f"Other checkouts: {others['dirty']} uncommitted file(s) in {others['count']}, {others['unclaimed']} unclaimed")
    collisions = cast(list[dict[str, Any]], data["collisions"])
    if collisions:
        lines.append(f"COLLISIONS ({len(collisions)}):")
        for col in collisions[:10]:
            who = ", ".join(f"{h['thread_id']} ({h['provider']}, {h['age_min']}m)" for h in col["holders"])
            lines.append(f"  ! {col['path']} -> {who}")
    from harness_core import neighbours, pulls

    lines.extend(neighbours.render(data.get("everywhere", {}), time.time()))
    lines.extend(pulls.render(data.get("pull_requests", {})))
    active_locks = cast(list[dict[str, Any]], data.get("locks", []))
    if active_locks:
        bits = [f"{lk['name']}={lk['owner_thread']} ({lk['remaining_s'] // 60}m left)" for lk in active_locks[:5]]
        lines.append("Locks: " + ", ".join(bits))
    active_migs = cast(list[dict[str, Any]], data.get("migrations", []))
    if (seen := data.get("migration_lines")) is not None:
        lines.extend(seen)
    elif active_migs:
        bits = [f"{m['repo']}:{m['revision']}<-{m['parent_revision']} ({m['owner_thread']})" for m in active_migs[:5]]
        lines.append("Reserved migrations: " + ", ".join(bits))
    alembic_warns = cast(list[dict[str, Any]], data.get("alembic_warnings", []))
    for aw in alembic_warns[:3]:
        lines.append(f"ALEMBIC WARNING [{aw['rule']}]: {aw['message']}")
    if threads:
        lines.append("Active threads:")
        for t in threads[:10]:
            tag = " [you]" if t["is_self"] else ""
            if t.get("message_thread_id") and t["message_thread_id"] != t["thread_id"]:
                tag += f" [message {t['message_thread_id']}]"
            elif not t.get("message_thread_id"):
                tag += " [no known contact]"
            goal = f" — {t['goal']}" if t["goal"] else ""
            preview = ", ".join(t["paths"][:4])
            extra = f" (+{len(t['paths']) - 4} more)" if len(t["paths"]) > 4 else ""
            lines.append(f"  * {t['thread_id']}{tag} ({t['provider']}, {t['age_min']}m){goal}: {preview}{extra}")
    areas = cast(list[dict[str, Any]], data["unclaimed_top_areas"])
    if areas:
        summary = ", ".join(f"{a['area']} ({a['count']})" for a in areas)
        lines.append(f"Unclaimed dirty hotspots: {summary}")
    scratch = cast(list[dict[str, Any]], data["scratch_warnings"])
    if scratch:
        sw = ", ".join(f"{w['path']} ({w['size_mb']} MB, {w['age_hours']}h)" for w in scratch[:3])
        lines.append(f"Scratch hygiene warning: {sw}")
    return "\n".join(lines)


def _policy_warning(error: str) -> str:
    return f"Warning — invalid workspace policy. {error}\nCorrect the policy before continuing. Until then, landing, consult and UI will refuse to run."


def troubles(config: paths.HarnessPaths, workspace: Path) -> dict[str, str]:
    from harness_core import clash_left, workspace_policy

    found: dict[str, str] = {}
    repos: list[Path] = []
    with workspace_policy.command_scope(report_warnings=False):
        try:
            repos = discover_repos(workspace)
            found["policy"] = workspace_policy.validate(workspace)
        except HarnessError as exc:
            found["policy"] = " ".join(_policy_warning(str(exc)).split())
        if unread := [f"{what} ({at})" for what, at in _unread_around(config, workspace)]:
            found["around"] = f"What is kept for the folder around can't be read: {', '.join(unread)}."
    for repo in repos:
        found[f"clashes.{repo.name}"] = " ".join(clash_left.memories([repo]))
    return {about: text for about, text in found.items() if text}


def _notes_hint(config: paths.HarnessPaths, workspace: Path, warns: bool) -> str:
    from harness_core import history_state
    from harness_core.errors import render
    from harness_core.memory import folders, notes, stores

    count = 0
    try:
        for store in stores.given(config, workspace, stores.caller()):
            with folders.opened(store) as top:
                count += len(folders.listing(top, notes.credential_word).notes)
    except HarnessError as exc:
        if warns and exc.code.startswith("workspace_policy"):
            return "Notes warning · " + render(exc)
        return ""
    except OSError:
        return ""
    if not count:
        return ""
    said = ""
    with suppress(HarnessError):
        if history_state.settings().may_read():
            said = " and all that was said (`harness history find`)"
    return f"Known here: {count:,} dated notes (`harness memory find` with five to ten related words){said}. Ask before you ask your user."


def build_brief(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    self_thread: str | None = None,
    quiet_if_clean: bool = False,
    use_scratch_cache: bool = False,
    advisory: bool = False,
    helper: bool = False,
    numbers: bool = True,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> tuple[str, dict[str, Any]]:
    data = snapshot(
        config,
        workspace,
        self_thread=self_thread,
        include_scratch=not advisory,
        compare_topics=False,
        use_scratch_cache=use_scratch_cache,
        advisory=advisory,
        for_hook=True,
        shm_root=shm_root,
        now=now,
    )
    peers = [t for t in cast(list[dict[str, Any]], data["threads"]) if not t["is_self"]]
    collisions = cast(list[dict[str, Any]], data["collisions"])
    scratch = cast(list[dict[str, Any]], data["scratch_warnings"])
    stale_wts = cast(list[dict[str, Any]], data.get("stale_worktrees", []))
    active_locks = cast(list[dict[str, Any]], data.get("locks", []))
    active_migs = cast(list[dict[str, Any]], data.get("migrations", []))
    if not numbers:
        data["migration_lines"], active_migs = [], []
    alembic_warns = cast(list[dict[str, Any]], data.get("alembic_warnings", []))
    repos = cast(list[dict[str, Any]], data["repos"])
    any_behind = any(r.get("upstream_behind") for r in repos)
    unclaimed = int(data["unclaimed_dirty_count"])
    if advisory:
        own = owner_ids(self_thread or "")
        collisions = [c for c in collisions if any(h["thread_id"] in own for h in c["holders"])]
        active_locks = [lk for lk in active_locks if lk["owner_thread"] in own]
        stale_wts, unclaimed = [], 0

    from harness_core import neighbours, parity, pulls, waiting, words
    from harness_core.errors import render

    everywhere = neighbours.short(data["everywhere"], time.time(), always=not (quiet_if_clean or advisory))

    reminders: list[str] = [*data["lost_commits"]]
    if data["around_missing"] and not advisory:
        unread = ", ".join(data["around_missing"])
        reminders.append(f"Not readable, so missing here: what is kept for the folder around: {unread}.")
    issues = cast(list[dict[str, Any]], data["leftovers"]["issues"])
    policy_error = next((i for i in issues if parity.is_config_error(i["code"])), None)
    if policy_error:
        if not advisory:
            reminders.extend(_policy_warning(policy_error["message"]).splitlines())
        issues = [i for i in issues if not parity.is_config_error(i["code"])]
    issues = [i for i in issues if parity.about_here(data["leftovers"], i)]
    reminders += parity.own_damage(data["leftovers"])

    from harness_core import disk, disk_said, history_night, host, rules_lead

    if not advisory and (wrong := host.trouble(config)):
        reminders.append(wrong)
    data["disk"] = disk_said.told(config, now)
    if advisory and disk.ASKS not in data["disk"]:
        data["disk"] = ""
    full = [data["disk"]]
    leads = not advisory
    if advisory and self_thread and not helper:
        with suppress(OSError, HarnessError, ValueError, sqlite3.Error):
            leads = rules_lead.leads(config.state, self_thread, time.time())
    if leads and data.get("checkout", "root") == "root":
        at = time.time() if now is None else now
        others = neighbours.full(data["everywhere"], at)
        if others[1:]:
            others = [f"{others[0]} So are {len(others) - 1} more: harness radar."]
        full += others
    full = [*filter(None, full)]
    reminders[:0] = full

    if not advisory:
        reminders += data["clash_memories"]
    news: list[str] = []
    if leads and data.get("checkout", "root") == "root":
        if not advisory:
            news += waiting.brief(data["everywhere"].get("queues", []), time.time())
        news += pulls.brief(
            config.state,
            data["pull_requests"],
            owner_ids(self_thread or ""),
            time.time(),
            once=advisory,
        )
    if leads:
        try:
            news += words.brief(
                *(config.state, os.environ.get("T3CODE_THREAD_ID", "")),
                *(workspace, time.time()),
            )
        except (OSError, HarnessError, ValueError, sqlite3.Error) as exc:
            news += [] if advisory else ["The owner's words · " + render(exc)]
    if not advisory:
        try:
            if kept_up := history_night.line():
                news.append(kept_up)
        except (OSError, HarnessError, ValueError, sqlite3.Error) as exc:
            news.append("History warning · " + render(exc))

    if not policy_error and (asking := _notes_hint(config, workspace, not advisory)):
        news.append(asking)

    silent = {r["repo"] for r in data["leftovers"]["repos"] if r.get("unread")}
    issues = [i for i in issues if i["repo"] not in silent]
    if (
        quiet_if_clean
        and not silent
        and not everywhere
        and not reminders
        and not news
        and not peers
        and not collisions
        and not scratch
        and not active_locks
        and not active_migs
        and not alembic_warns
        and not any_behind
        and not stale_wts
        and unclaimed < 20
    ):
        return "", data

    lines: list[str] = []
    repo_str = (
        ", ".join(f"{r['name']} (not read)" if r["name"] in silent else _format_repo_chip(r) for r in repos) if repos else Path(str(data["workspace"])).name
    )
    ws_tag = Path(str(data["workspace"])).name
    if data.get("checkout", "root") not in ("root", f"worktree:{ws_tag}"):
        ws_tag = f"{ws_tag} ({data['checkout']})"
    lines.append(f"Harness brief ({ws_tag}): {repo_str}.")
    if silent and not advisory:
        lines.append(
            f"Git did not answer in time or failed for {', '.join(sorted(silent))}, so branch and uncommitted files are "
            "missing here. `harness brief` looks again."
        )
    lines.extend(reminders)
    if told := [parity.short(i) for i in issues if i["code"] != parity.NONE_HERE]:
        if not advisory:
            more = f", and {len(told) - 5} more" if len(told) > 5 else ""
            lines.append(f"Workspace: {', '.join(told[:5])}{more}. `harness radar` has more.")
    if collisions:
        sample = "; ".join(f"{c['path']} [{', '.join(h['thread_id'] for h in c['holders'])}]" for c in collisions[:3])
        lines.append(f"File collision — coordinate via steer before editing: {sample}.")
    lines.extend(everywhere)
    if alembic_warns:
        top_aw = alembic_warns[0]
        lines.append(f"Alembic alert [{top_aw['rule']}]: {top_aw['message']}")
    if active_locks:
        lk_str = ", ".join(f"{lk['name']}={lk['owner_thread']} ({lk['remaining_s'] // 60}m)" for lk in active_locks[:3])
        lines.append(f"Active locks: {lk_str}.")
    if (seen := data.get("migration_lines")) is not None:
        lines.extend(seen)
    elif active_migs:
        mg_str = ", ".join(f"{m['repo']}:{m['revision']}<-{m['parent_revision']} ({m['owner_thread']})" for m in active_migs[:3])
        lines.append(f"Reserved migrations: {mg_str}.")
    if peers and not advisory:
        peer_bits: list[str] = []
        for p in peers[:4]:
            sample_files = ", ".join(p["paths"][:3])
            more = f" +{len(p['paths']) - 3}" if len(p["paths"]) > 3 else ""
            peer_bits.append(f"{p['thread_id']} ({sample_files}{more})")
        lines.append("Active peer threads: " + "; ".join(peer_bits) + ".")
    lines.extend(news)
    all_worktrees = bool(repos) and all(bool(r.get("is_worktree")) for r in repos)
    if unclaimed >= 20 and not all_worktrees:
        areas = cast(list[dict[str, Any]], data["unclaimed_top_areas"])
        hot = ", ".join(f"{a['area']}={a['count']}" for a in areas[:4])
        lines.append(f"Shared checkout has {unclaimed} unclaimed dirty files ({hot}) — commit by path only.")
    if stale_wts:
        lines.append(f"Worktree bloat: {len(stale_wts)} stale/merged worktree(s) — inspect via `harness doctor --workspace`.")
    if scratch:
        top = scratch[0]
        lines.append(f"Scratch warning: {top['path']} is {top['size_mb']} MB ({top['age_hours']}h old).")
    return "\n".join(lines[: 10 + len(full)]), data


def shown(config: paths.HarnessPaths, brief: Mapping[str, Any]) -> None:
    from harness_core import disk_said

    if brief.get("checkout", "root") == "root":
        disk_said.heard(config, brief["disk"])


def land_check(
    config: paths.HarnessPaths,
    workspace: Path,
    actor: Actor,
    raw_paths: Sequence[str | Path] = (),
    *,
    ruleset: Any | None = None,
    scan: Any | None = None,
    include_sensors: bool = True,
    include_reviewer_suggestion: bool = True,
    review_packet: bool = False,
    strict: bool = False,
    use_receipt: bool = True,
    require_visual: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> dict[str, Any]:
    from harness_core import consult as consult_mod
    from harness_core import receipts as receipts_mod
    from harness_core import routes
    from harness_core import verify as verify_mod

    ws = workspace.resolve()
    claims, cfg, contact = _read_claims(config, ws, now=now, viewer=actor.thread_id)
    own_ids = actor_ids(actor)
    if raw_paths:
        targets = sorted({p for raw in raw_paths if (p := normalize_claim_path(ws, raw)) is not None})
    else:
        targets = owned_paths(claims, own_ids)

    peer_map: dict[str, list[ClaimRecord]] = {}
    visible, me = reported_claims(claims, viewer=actor.thread_id, viewer_host=contact)
    mine = {me} if any(c.thread_id == me for c in visible) else own_ids
    for c in visible:
        if c.thread_id not in mine:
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

    missing: list[str] = []
    existing: list[str] = []
    for t in targets:
        if is_there(ws / t):
            existing.append(t)
        else:
            missing.append(t)
    grouped = verify_mod.group_by_repo(ws, existing)
    states = _all_repo_statuses(ws) if strict and missing else None
    missing_errors: list[dict[str, Any]] = []
    deleted: dict[Path, set[str]] = {}
    if states is not None:
        from harness_core.strict_verification import classify_missing

        found, unread = states
        by_history = [RepoStatus(repo.name, repo, "", (), False) for repo in unread]
        deleted, missing_errors = classify_missing(ws, missing, found + by_history)
        for repo in deleted:
            grouped.setdefault(repo, [])
    comparison = verify_mod.compare_paths(
        config,
        ws,
        grouped,
        targets,
        include_sensors=include_sensors,
        ruleset=ruleset,
        scan=scan,
    )
    leak_hits = comparison.findings("leak")
    sensor_findings = comparison.findings("sensor")
    safe_comparison = not comparison.errors and not comparison.new
    strict_ok = True
    receipt_info: dict[str, Any] | None = None
    verify_steps: list[dict[str, Any]] = []
    coverage = None
    if (existing or deleted) and not missing_errors and use_receipt and safe_comparison:
        if strict and not collisions:
            from harness_core.strict_verification import StrictCheck

            coverage = StrictCheck(config, ws, existing, grouped, deleted=deleted)
        fp = comparison.fingerprint(comparison.candidate or receipts_mod.compute_tree_fingerprint(ws, targets))
        cached = receipts_mod.lookup_fresh_receipt(
            config,
            ws,
            fingerprint=fp,
            require_tests=strict,
            now=now,
            expected=coverage.expected if coverage else None,
        )
        if cached is not None and coverage and coverage.required and not coverage.validate(cached):
            cached = None
        if cached is not None:
            receipt_info = {
                "receipt_id": cached["receipt_id"],
                "tree_sha": cached["tree_sha"],
                "run_tests": cached["run_tests"],
                "unselected_importers": cached.get("unselected_importers"),
                "verified_at": cached["created_at"],
                "cached": True,
            }
            verify_steps = list(cached["steps"])
        elif coverage is not None:
            vrep = verify_mod.verify_changed(
                config,
                ws,
                actor,
                targets,
                run_tests=True,
                use_cache=False,
                strict_check=coverage,
            )
            strict_ok = bool(vrep["ok"])
            verify_steps = vrep["steps"]
            if vrep.get("receipt_id"):
                receipt_info = {
                    "receipt_id": vrep["receipt_id"],
                    "tree_sha": vrep["tree_sha"],
                    "run_tests": vrep["receipt"]["run_tests"],
                    "unselected_importers": vrep["receipt"].get("unselected_importers"),
                    "verified_at": vrep["receipt"]["created_at"],
                    "cached": False,
                }

    calls: dict[str, Any] = {"broken": [], "unread": ""}
    try:
        by_repo = verify_mod.group_by_repo(ws, targets, include_missing=True)
        calls["broken"] = routes.broken_by(ws, by_repo)
    except (HarnessError, OSError, ValueError, subprocess.SubprocessError) as refused:
        calls["unread"] = getattr(refused, "code", type(refused).__name__)

    policy = consult_mod.load_policy(ws)
    high_risk = consult_mod.match_high_risk_paths(targets, policy)
    consult_target, consult_suggestion = consult_mod.reviewer_suggestion(ws, actor, targets) if include_reviewer_suggestion else (None, "")
    if high_risk and consult_target:
        consult_suggestion = (
            f"High-risk path(s) touched ({', '.join(high_risk[:3])}): "
            "hand in finished work with `harness desk say --ready`. "
            "For a manual review, `harness consult` prepares a read-only brief for "
            f"{consult_target['reviewer_provider']} ({consult_target['reviewer_model']}) in a visible T3 thread."
        ) + (f" {consult_suggestion}" if consult_suggestion else "")

    repos, unread = states or _all_repo_statuses(ws)
    comparison.notes += [
        f"What is open in {repo.name} is not known and not counted: Git failed there or needed longer than {STATUS_S} seconds." for repo in unread
    ]
    dirty_by_path = {d.path: d for r in repos for d in r.dirty}
    target_set = set(targets)
    unrelated_dirty = sum(1 for p in dirty_by_path if p not in target_set)
    scratch = scratch_warnings(shm_root=shm_root, warn_mb=int(cfg["scratch_warn_mb"]))

    visual_gate: dict[str, Any] | None = None
    if targets:
        from harness_core import ui_config_inputs
        from harness_core import ui_proof as ui_proof_mod

        fp_vis = receipts_mod.compute_tree_fingerprint(ws, targets)
        config_inputs = ui_config_inputs.inspect(ws)
        repo_entries = sorted(config_inputs.consumers(targets, fp_vis.repo_trees or {fp_vis.repo: fp_vis.tree_sha}).items())
        per_repo_gates: list[dict[str, Any]] = []
        for r_k, r_t in repo_entries:
            per_repo_gates.append(
                ui_proof_mod.evaluate_visual_gate(
                    config,
                    ws,
                    repo_key=r_k,
                    tree_sha=r_t,
                    changed_files=targets,
                    config_inputs=config_inputs,
                    require_visual=require_visual,
                    now=now,
                )
            )
        if len(per_repo_gates) == 1:
            visual_gate = per_repo_gates[0]
        else:
            combined_affected: list[dict[str, Any]] = []
            combined_default: list[str] = []
            combined_dynamic: list[str] = []
            combined_traps: list[dict[str, Any]] = []
            combined_reasons: list[str] = []
            combined_warnings: list[str] = []
            combined_issues: list[dict[str, Any]] = []
            first_receipt: dict[str, Any] | None = None
            for g in per_repo_gates:
                combined_affected.extend(cast(list[dict[str, Any]], g.get("affected_routes", [])))
                for dr in cast(list[str], g.get("default_capture_routes", [])):
                    if dr not in combined_default:
                        combined_default.append(dr)
                for dyr in cast(list[str], g.get("dynamic_routes", [])):
                    if dyr not in combined_dynamic:
                        combined_dynamic.append(dyr)
                combined_traps.extend(cast(list[dict[str, Any]], g.get("default_view_traps", [])))
                combined_reasons.extend(cast(list[str], g.get("reasons", [])))
                combined_warnings.extend(cast(list[str], g.get("warnings", [])))
                combined_issues.extend(cast(list[dict[str, Any]], g.get("visual_issues", [])))
                if first_receipt is None and g.get("visual_receipt") is not None:
                    first_receipt = cast(dict[str, Any], g["visual_receipt"])
            visual_gate = {
                "ui_touched": any(bool(g.get("ui_touched")) for g in per_repo_gates),
                "required": any(bool(g.get("required")) for g in per_repo_gates),
                "ok": all(bool(g.get("ok", True)) for g in per_repo_gates),
                "affected_routes": combined_affected,
                "default_capture_routes": combined_default,
                "dynamic_routes": combined_dynamic,
                "default_view_traps": combined_traps,
                "visual_receipt": first_receipt,
                "reasons": combined_reasons,
                "warnings": combined_warnings,
                "visual_issues": combined_issues,
                "per_repo": per_repo_gates,
            }

    steps_ok = all(bool(s.get("ok", True)) for s in verify_steps)
    visual_ok = visual_gate is None or bool(visual_gate.get("ok", True))
    ok = (
        bool(targets)
        and not missing_errors
        and not collisions
        and safe_comparison
        and strict_ok
        and (coverage is None or coverage.satisfied)
        and visual_ok
        and (not strict or (steps_ok and receipt_info is not None))
    )
    actionable_failures = receipts_mod.format_actionable_failures(
        collisions=collisions,
        leak_hits=leak_hits,
        sensor_findings=sensor_findings,
        failed_steps=verify_steps,
        visual_issues=(cast(list[dict[str, Any]], visual_gate.get("visual_issues", [])) if visual_gate is not None else ()),
    )
    if coverage is not None:
        actionable_failures = coverage.failures + actionable_failures
    actionable_failures = missing_errors + actionable_failures
    safe_git_add = shlex.join(["git", "add", "--", *targets]) if targets else ""
    return {
        "ok": ok,
        "workspace": str(ws),
        "actor": actor.thread_id,
        "targets": targets,
        "missing": missing,
        "collisions": collisions,
        **comparison.report(),
        "status": "unverified" if comparison.errors else "passed" if ok else "failed",
        "sensor_findings": sensor_findings,
        "calls": calls,
        "actionable_failures": actionable_failures,
        "receipt": receipt_info,
        "high_risk_paths": high_risk,
        "consult_target": consult_target,
        "consult_suggestion": consult_suggestion,
        "visual_proof": visual_gate,
        "steps": verify_steps,
        "strict": strict,
        **({"strict_note": coverage.note} if coverage is not None and coverage.note else {}),
        "unrelated_dirty_count": unrelated_dirty,
        "scratch_warnings": [{"path": w.path, "size_mb": w.size_mb, "age_hours": w.age_hours} for w in scratch],
        "safe_git_add": safe_git_add,
    }


def review_packet_workspace_headers(
    workspace: Path,
) -> tuple[tuple[str, str], tuple[str, str]]:
    ws = workspace.resolve()
    access_raw = (
        f"- Full read-only codebase access: `{ws}` — read surrounding source files, callers, schemas, and tests rather than reviewing the diff in isolation."
    )
    access_masked = (
        "- Full read-only codebase access: `<WORKSPACE_ROOT>` — read surrounding source files, "
        "callers, schemas, and tests rather than reviewing the diff in isolation."
    )
    ws_raw = f"- Workspace: `{ws.name}` (`{ws}`)"
    ws_masked = f"- Workspace: `{ws.name}` (`<WORKSPACE_ROOT>`)"
    return ((access_raw, access_masked), (ws_raw, ws_masked))


def build_review_packet(
    workspace: Path,
    report: dict[str, Any],
    *,
    max_diff_chars: int = 24_000,
    context: dict[str, Any] | None = None,
    since: str = "",
    rules: Ruleset | None = None,
) -> str:
    from harness_core import change_shown

    leaks = [one for one in (*report.get("leak_hits", ()), *report.get("leaks_now", ())) if rules is None or rules.looks_for(one["pattern"])]
    leaks += [{"path": name, "line": 0, "col": 0, "pattern": "scan.not_done"} for name in report.get("unscanned", ())]
    if leaks:
        raise change_shown.Held([one for n, one in enumerate(leaks) if one not in leaks[:n]])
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
        by_repo.setdefault(owner, []).append(full.resolve(strict=False).relative_to(owner).as_posix())

    risky = {*cast(list[str], report.get("high_risk_paths", []))}
    room, about, changes = max_diff_chars, list[str](), list[str]()
    first = {repo: [p for p in rpaths if _in_workspace(ws, repo, p) in risky] for repo, rpaths in by_repo.items()}
    for repo, rpaths in sorted(by_repo.items(), key=lambda kv: (not first[kv[0]], str(kv[0]))):
        change = change_shown.shown(
            repo,
            rpaths,
            room,
            since=since,
            first=first[repo],
            rules=rules,
            at=repo.relative_to(ws).as_posix() if repo != ws else "",
        )
        if len(by_repo) > 1:
            about.append(f"In `{repo.name}`:")
        about += change.about
        changes += [change.text] if change.text else []
        room -= len(change.text)

    arch_docs: list[str] = []
    if context is not None:
        arch_docs = cast(list[str], context.get("architecture_docs", []))
    else:
        for base in [ws, *repos[:3]]:
            for name in (
                "AGENTS.md",
                "ARCHITECTURE.md",
                "DESIGN.md",
                "CLAUDE.md",
                "README.md",
            ):
                cand = base / name
                if cand.is_file():
                    rel = cand.relative_to(ws).as_posix()
                    if rel not in arch_docs:
                        arch_docs.append(rel)

    (access_hdr, _), (ws_hdr, _) = review_packet_workspace_headers(ws)
    lines = [
        "# Review Packet",
        "",
        "## Independent Review Rubric (Full Codebase & Architecture Access)",
        access_hdr,
        "- Stay independent of author conclusions: verify requirements, architectural fit, edge cases, concurrency, error paths, scale (1 vs 1,000 items), and security directly in code.",
        "- Cite exact `file:line` for every finding. Distinguish confirmed defects from architectural trade-offs and open questions.",
        "",
        "## Target Scope",
        ws_hdr,
        f"- Files ({len(targets)}): " + ", ".join(f"`{t}`" for t in targets),
        f"- Pre-landing checks: `ok={report['ok']}`, collisions={len(cast(list[Any], report['collisions']))}, "
        f"leaks={len(cast(list[Any], report['leak_hits']))}, "
        f"arch_sensors={len(cast(list[Any], report.get('sensor_findings', [])))}",
    ]
    if arch_docs and context is None:
        lines.append("- Architecture & repo docs: " + ", ".join(f"`{d}`" for d in arch_docs[:10]))
    sensor_list = cast(list[dict[str, Any]], report.get("sensor_findings", []))
    if sensor_list:
        lines.append("")
        lines.append("## Automated Architectural Sensor Findings")
        for sf in sensor_list[:15]:
            lines.append(f"- `{sf['rule']}` at `{sf['path']}:{sf['line']}`: {sf['message']} Fix: {sf['fix']}")
    consult_target = cast(dict[str, Any] | None, report.get("consult_target"))
    if consult_target and consult_target.get("target"):
        lines.append("")
        lines.append("## Recommended Reviewer (visible T3 thread)")
        lines.append(f"- Reviewer: `{consult_target.get('reviewer_provider')}` (`{consult_target.get('reviewer_model')}`)")
        lines.append("```json")
        lines.append(json.dumps(consult_target["target"], indent=2))
        lines.append("```")
    high_risk_list = cast(list[str], report.get("high_risk_paths", []))
    if high_risk_list:
        lines.append("")
        lines.append(f"## High-Risk Paths Touched ({len(high_risk_list)}): " + ", ".join(f"`{p}`" for p in high_risk_list[:8]))
    lines.append("")
    lines.append("## Path-Scoped Diff")
    lines += about
    if changes:
        lines += ["```diff", *(text.rstrip("\n") for text in changes), "```"]
    return "\n".join(lines)


def _in_workspace(workspace: Path, repo: Path, path: str) -> str:
    return (repo / path).relative_to(workspace).as_posix() if repo != workspace else path


def edited_paths(data: dict[str, Any]) -> list[str]:
    at = data.get("cwd")
    at = at.strip() if isinstance(at, str) else ""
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
                        found.append(led_out(os.path.join(at, target)))
        return found
    if tool in ("Write", "Edit", "MultiEdit", "write_file", "edit_file"):
        for key in ("file_path", "Path", "path"):
            val = typed.get(key)
            if isinstance(val, str) and val.strip():
                return [led_out(os.path.join(at, val.strip()))]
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
    return "Harness radar collision notice (advisory): " + "; ".join(parts) + more + ". Steer the owning thread directly to coordinate shared edits."


def _merge_pending_notice(slot: Path, state: Path, collision_text: str) -> None:
    files.ensure_private_dir(slot.parent, base=state)

    def _update(raw: files.JSON) -> files.JSON:
        cur = raw if isinstance(raw, dict) else {}
        raw_cols = cur.get("collisions")
        cols: list[files.JSON] = [c for c in raw_cols if isinstance(c, str)] if isinstance(raw_cols, list) else []
        if collision_text not in cols:
            cols.append(collision_text)
        return {"collisions": cols[-3:]}

    files.update_state(slot, _update, timeout_s=1.0)


def _drain_pending_notice(slot: Path) -> list[str]:
    if not files.read_state(slot):
        return []
    taken: list[files.JSON] = []

    def take(current: files.JSON) -> files.JSON:
        taken.append(current)
        return {}

    files.update_state(slot, take, timeout_s=1.0)
    record = taken[0]
    if not isinstance(record, dict) or not record:
        return []
    parts: list[str] = []
    legacy = record.get("notice")
    if isinstance(legacy, str) and legacy.strip():
        parts.append(legacy.strip())
    cols = record.get("collisions")
    if isinstance(cols, list):
        parts.extend(c.strip() for c in cols if isinstance(c, str) and c.strip())
    return parts


def tool_failed(data: dict[str, Any]) -> bool:
    if data.get("error") or data.get("is_error") is True:
        return True
    resp = data.get("tool_response")
    if isinstance(resp, dict):
        typed = cast(dict[str, Any], resp)
        if typed.get("is_error") is True or typed.get("error"):
            return True
        for key in ("exit_code", "returncode", "exitCode"):
            val = typed.get(key)
            if isinstance(val, int) and val != 0:
                return True
    elif isinstance(resp, str):
        low = resp.lstrip().lower()
        if low.startswith("error:") or (low.startswith("command exited with code ") and not low.startswith("command exited with code 0")):
            return True
    return False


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
    ts = time.time() if now is None else now
    ws = workspace.resolve()
    claims, _, _ = _read_claims(config, ws, now=int(ts), for_hook=True)
    own_ids = actor_ids(actor)
    peer_claimed = {c.path for c in claims if c.thread_id not in own_ids}
    recent: list[tuple[float, str]] = []
    try:
        repos, _ = _all_repo_statuses(ws, directories=True)
    except HarnessError:
        return []
    for repo in repos:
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


def _moved_here(folder: Path) -> str:
    from harness_core import move_there, unsaid

    with unsaid.noted("moved here"):
        return move_there.welcome(folder)
    return ""


def _start(data: dict[str, Any]) -> Path:
    raw = data.get("cwd")
    return Path(raw) if isinstance(raw, str) and raw.strip() else Path.cwd()


def _enabled(cfg: paths.HarnessPaths, ws: Path) -> bool:
    with open_db(cfg, ws, write=False) as conn:
        return bool(effective_settings(conn)["enabled"])


def _edit_target(cfg: paths.HarnessPaths, ws: Path, parent: Path) -> Path:
    if not parent.is_absolute():
        return ws
    target = resolve_workspace(parent)
    if target == ws or not target.is_relative_to(ws) or target != parent.resolve():
        return target
    if _everybody_has(ws) or _is_container_excluded(ws) or is_workspace(target):
        return target
    return target if _db_path(cfg, target).exists() else ws


def edit_folders(calls: Sequence[dict[str, Any]]) -> Generator[str]:
    for call in calls:
        for name in edited_paths(call):
            yield os.path.dirname(name)


@one_look()
def edit_origins(calls: Sequence[dict[str, Any]], bound: claim_scope.Bound | None = None) -> claim_scope.Marks:
    cfg = paths.resolve()
    workspace = cache(resolve_workspace)
    destination = cache(partial(_edit_target, cfg))
    groups: dict[Path, set[str]] = {}
    origins: claim_scope.Marks = {}
    for call in calls:
        if tool_failed(call):
            continue
        with suppress(HarnessError, OSError, ValueError, RuntimeError):
            start = _start(call)
            ws = workspace(start)
            if not (names := edited_paths(call)):
                if (cmd := _shell_command_text(call)) and not _READONLY_CMD_RE.match(cmd):
                    repos = [str(repo.relative_to(ws)) for repo in discover_repos(ws)]
                    origins.update((key, key) for key in claim_scope.capture(ws, repos, bound=bound).values() if key)
                continue
            parent = Path(names[0]).parent
            target = ws if parent == start else destination(ws, parent)
            group = groups.setdefault(target, set())
            for name in names:
                path = Path(name)
                if path.parent == target and not path.is_symlink():
                    group.add(path.name)
                elif normal := normalize_claim_path(target, path):
                    group.add(normal)
    for target, names in groups.items():
        origins.update(claim_scope.capture(target, names, bound=bound))
    return origins


def _new_collisions(cfg: paths.HarnessPaths, target: Path, actor: Actor, collisions: list[ClaimRecord]) -> list[ClaimRecord]:
    if not collisions:
        return []
    from harness_core import neighbours

    folder = str(target.resolve())
    held = [(c.thread_id, c.path, c.checkout == folder) for c in collisions]
    news = neighbours.once(cfg.state, actor.thread_id, held, time.time())
    return [c for c in collisions if (c.thread_id, c.path) in news]


def _ordered_claims[T, R](pool: ThreadPoolExecutor, claim: Callable[[T, _Turn], R], batch: list[T]) -> Generator[R]:
    pending: deque[Future[R]] = deque()
    previous: Future[None] = Future()
    previous.set_result(None)
    for key in batch:
        turn = _Turn(previous, Event(), Future())
        pending.append(pool.submit(turn.run, claim, key))
        turn.opened.wait()
        previous = turn.saved
        if previous.done() and previous.exception() is not None:
            break
        if len(pending) == _STORES_IN_FLIGHT:
            yield pending.popleft().result()
    while pending:
        yield pending.popleft().result()


@one_look()
def edit_batch(
    calls: Sequence[dict[str, Any]],
    same_batch: Callable[[str, int], bool] | None = None,
    progress: Callable[[int], None] | None = None,
    *,
    resume: tuple[str, int, int] | None = None,
) -> str:
    arrived = claim_scope.arrival()
    began = resume[1] if resume else arrived or time.time_ns()
    cfg = paths.resolve()
    origin = claim_scope.original(calls)
    refused: dict[tuple[Path, str], list[str]] = {}
    workspace = cache(resolve_workspace)
    enabled = cache(partial(_enabled, cfg))
    destination = cache(partial(_edit_target, cfg))
    sources: dict[tuple[Path, str], list[tuple[Path, list[str]]]] = {}
    edits = [
        (str(_start(call)), inbox.native_session(call.get("session_id")), names) for call in calls if not tool_failed(call) and (names := edited_paths(call))
    ]
    if same_batch and edits and all(session for _, session, _ in edits):
        same_batch(hashlib.sha256(json.dumps([edits, origin]).encode()).hexdigest(), began)
    else:
        same_batch = None
    for start, session, names in edits:
        ws = workspace(Path(start))
        if not enabled(ws):
            continue
        target = destination(ws, Path(names[0]).parent)
        if enabled(target):
            sources.setdefault((target, session), []).append((ws, names))
    groups = {key: [name for _, names in entries for name in names] for key, entries in sources.items()}
    actors = cache(current_actor)
    if arrived or resume:
        owners = {s: radar_sessions.key(actors(session_id=s).thread_id, s) for _, s in groups if s}
        ended = radar_sessions.ended_since(cfg.state, set(owners.values()), began)
        groups = {pair: names for pair, names in groups.items() if owners.get(pair[1]) not in ended}
        sources = {pair: entries for pair, entries in sources.items() if pair in groups}
    committed: dict[str, list[Path]] = {}
    collisions: list[tuple[Path, Actor, list[ClaimRecord]]] = []
    order: dict[tuple[Path, str], int] = {}
    if resume or same_batch and len(groups) > 1:
        marks: dict[tuple[Path, str], list[str]] = {}
        for (target, session), entries in sources.items():
            scope = str(target), str(canonical_workspace(target)), session
            marks[target, session] = [
                hashlib.sha256(json.dumps((*scope, str(ws), name, normalize_claim_path(target, name), origin.get(str(Path(name))))).encode()).hexdigest()
                for ws, names in entries
                for name in names
            ]
        if resume:
            original = {mark: n for n, batch in enumerate(resume[0].split(), 1) for mark in batch.split(",")}
            for key, stamps in marks.items():
                target, session = key
                matched = [(name, original[mark]) for name, mark in zip(groups.pop(key), stamps, strict=True) if mark in original]
                if not matched:
                    continue
                if matched[0][1] > resume[2]:
                    groups[key] = [name for name, _ in matched]
                else:
                    wanted = {p for path, _ in matched if (p := normalize_claim_path(target, path))}
                    if wanted:
                        actor = actors(session_id=session)
                        seen, _, contact = _read_claims(cfg, target, now=None, viewer=actor.thread_id, for_hook=True)
                        mine = actor_ids(actor)
                        own = {row.path for row in seen if row.thread_id in mine and row.path in wanted}
                        if own:
                            committed.setdefault(actor.thread_id, []).append(target)
                            peers, me = reported_claims([row for row in seen if row.path in own], viewer=actor.thread_id, viewer_host=contact)
                            collisions.append((target, actor, [row for row in peers if row.thread_id not in mine and row.thread_id != me]))
        elif same_batch and same_batch(" ".join(",".join(stamps) for stamps in marks.values()), 0):
            return ""
        else:
            if progress:
                order = {pair: n for n, pair in enumerate(groups, 1)}
            still_enabled = cache(partial(_enabled, cfg))
            for key, entries in sources.items():
                groups[key] = [name for ws, names in entries if ws == key[0] or still_enabled(ws) for name in names]

    stores = {ws: _db_path(cfg, ws) for ws in {at for (target, _), entries in sources.items() for at, _ in entries if at != target}}

    @one_look()
    def claim(key: tuple[Path, str], turn: _Turn | None = None) -> list[ClaimRecord]:
        target, session = key
        actor = actors(session_id=session)
        saved = partial(progress, order[key]) if progress and order else None
        return claim_paths(
            cfg,
            target,
            actor,
            groups[key],
            sources=sources[key],
            stores=stores,
            origin=origin,
            disputed=refused.setdefault(key, []),
            source="auto",
            committed=committed,
            session=session,
            began=began,
            turn=turn,
            saved=saved,
        )[1]

    try:
        with ThreadPoolExecutor(max_workers=_STORES_IN_FLIGHT) as pool:
            for (_, session), siblings in groupby(groups, lambda key: (key[0].parent, key[1])):
                keys = list(siblings)
                separate = len(keys) > 1 and all(canonical_workspace(root) == root for root, _ in keys)
                results = _ordered_claims(pool, claim, keys) if separate else map(claim, keys)
                for (target, _), peers in zip(keys, results, strict=True):
                    if peers:
                        collisions.append((target, actors(session_id=session), peers))
    finally:
        for thread, roots in committed.items():
            _record_thread_workspaces(cfg, thread, roots)
    notices = [claim_scope.warning(at, names) for (at, _), names in refused.items() if names]
    for target, actor, peers in collisions:
        by_path: dict[str, list[ClaimRecord]] = {}
        for record in _new_collisions(cfg, target, actor, peers):
            by_path.setdefault(record.path, []).append(record)
        notices.extend(_format_collision_hint(records) for records in by_path.values())
    return "\n\n".join(notices)


def context(
    event: str,
    data: dict[str, Any],
    state: Path,
    *,
    defer: bool = False,
    config: paths.HarnessPaths | None = None,
    goes_on: bool = False,
) -> str:
    if data.get("hook_event_name") != event:
        return ""
    arrived = claim_scope.arrival() if event == "PostToolUse" else 0
    began = arrived or time.time_ns()
    cfg = paths.resolve() if config is None else config
    session = inbox.native_session(data.get("session_id"))
    actor = current_actor(session_id=session)
    start = _start(data)
    came = _moved_here(start) if event == "SessionStart" and not data.get("agent_id") else ""
    ws = resolve_workspace(start)

    if event == "SessionEnd":
        if not session or data.get("agent_id") or is_native_child() or tool_failed(data) or not _enabled(cfg, ws):
            return ""
        ended = radar_sessions.finish(cfg.state, radar_sessions.key(actor.thread_id, session), began)
        release_thread_everywhere(cfg, actor, extra_workspace=ws, state=state, ended=ended)
        _session_end_hygiene(cfg, ws)
        return ""

    if arrived and session and radar_sessions.ended_since(cfg.state, {radar_sessions.key(actor.thread_id, session)}, began):
        return ""
    paths_list = edited_paths(data) if event == "PostToolUse" else []
    origin = claim_scope.original([data]) if paths_list else None
    target_ws = _edit_target(cfg, ws, Path(paths_list[0]).parent) if paths_list else ws
    helper = bool(data.get("agent_id")) or is_native_child(conversation=data.get("conversationId"), root=data.get("rootConversationId"))
    if not _enabled(cfg, ws) or (target_ws != ws and not _enabled(cfg, target_ws)):
        return came

    if event == "SessionStart":
        from harness_core import workspace_policy

        if session and not helper and not tool_failed(data):
            with suppress(*_UNREAD):
                radar_sessions.resume(cfg.state, radar_sessions.key(actor.thread_id, session))
        with workspace_policy.command_scope(report_warnings=False):
            brief_text, found = build_brief(
                cfg,
                ws,
                self_thread=actor.thread_id,
                quiet_if_clean=True,
                use_scratch_cache=True,
                advisory=True,
                helper=helper,
                numbers=not goes_on,
            )
            if not helper:
                shown(cfg, found)
            return "\n".join(filter(None, (came, brief_text)))

    if event != "PostToolUse" or tool_failed(data):
        return ""

    if not paths_list:
        cmd_text = _shell_command_text(data)
        if cmd_text is None or _READONLY_CMD_RE.match(cmd_text):
            return ""
        origin = claim_scope.original([data])
        paths_list = _recent_shell_dirty_paths(cfg, ws, actor)
        if not paths_list:
            return ""
    refused: list[str] = []
    _, peers = claim_paths(
        cfg, target_ws, actor, paths_list, source="auto", session=session, began=began, origin=origin, disputed=refused, sources=[(ws, paths_list)]
    )
    collisions = _new_collisions(cfg, target_ws, actor, peers)
    if not collisions and not refused:
        return ""
    collision_text = "\n".join(filter(None, (claim_scope.warning(target_ws, refused), _format_collision_hint(collisions) if collisions else "")))
    if defer:
        _merge_pending_notice(_pending_slot(state, actor.thread_id), state, collision_text)
        return ""
    return collision_text


def acp_context(
    event: str,
    payload: dict[str, Any],
    state: Path,
    *,
    config: paths.HarnessPaths | None = None,
    goes_on: bool = False,
) -> str:
    if payload.get("hookEventName") != event:
        return ""
    sid = payload.get("conversationId")
    cwd = payload.get("cwd")
    if event == "PostToolUse":
        call = payload.get("toolCall")
        if not isinstance(call, dict):
            return ""
        typed_call = cast(dict[str, Any], call)
        name = typed_call.get("name")
        args = typed_call.get("args")
        if not isinstance(args, dict):
            args = {}
        if payload.get("error") or name not in (
            "write_file",
            "edit_file",
            "run_command",
        ):
            return ""
        context(
            event,
            {
                "hook_event_name": event,
                "session_id": sid,
                "conversationId": sid,
                "rootConversationId": payload.get("rootConversationId"),
                "cwd": cwd,
                "tool_name": str(name or ""),
                "tool_input": args,
                "tool_response": payload.get("toolResponse"),
            },
            state,
            defer=True,
            config=config,
        )
        return ""
    if event == "SessionStart":
        return context(
            event,
            {
                "hook_event_name": event,
                "session_id": sid,
                "conversationId": sid,
                "rootConversationId": payload.get("rootConversationId"),
                "cwd": cwd,
            },
            state,
            config=config,
            goes_on=goes_on,
        )
    if event != "PreInvocation":
        return ""
    actor = current_actor(session_id=sid)
    from harness_core.errors import render

    notices: dict[str, None] = {}
    for tid in sorted(actor_ids(actor)):
        try:
            notices.update(dict.fromkeys(_drain_pending_notice(_pending_slot(state, tid))))
        except (OSError, HarnessError) as exc:
            print("warning radar notice " + render(exc), file=sys.stderr)
    return "\n\n".join(notices)


def _is_ours(importer: str | None, _name: str, _wanted: object) -> bool:
    return bool(importer) and importer.startswith("harness_core")


@contextmanager
def _loading_late() -> Generator[None]:
    before = sys.get_lazy_imports(), sys.get_lazy_imports_filter()
    sys.set_lazy_imports_filter(_is_ours)
    sys.set_lazy_imports("all")
    try:
        yield
    finally:
        sys.set_lazy_imports(before[0])
        sys.set_lazy_imports_filter(before[1])


@contextmanager
def _start_in_time(event: str) -> Generator[None]:
    if event != "SessionStart":
        yield
        return
    from harness_core.leak import repository

    with repository.within(START_S / 2):
        yield


def _finish_installation() -> None:
    from harness_core import installation

    with suppress(Exception):
        installation.finish(paths.resolve())


def hook() -> None:
    event = sys.argv[2]
    acp = sys.argv[4:] == ["acp"]
    if event not in (ACP_EVENTS if acp else EVENTS):
        return
    if event == "SessionStart":
        _finish_installation()
    message = ""
    data: object = None
    try:
        data = json.load(sys.stdin.buffer)
        if isinstance(data, dict):
            handler = acp_context if acp else context
            with _loading_late(), _start_in_time(event):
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
    ) as exc:
        from harness_core import unsaid

        unsaid.note(event, exc)
    if message or acp:
        inbox.emit(inbox.context(event, acp, message))
