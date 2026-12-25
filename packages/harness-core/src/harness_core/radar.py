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
import shlex
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

from harness_core import files, inbox, paths, read_budget
from harness_core.actor import Actor as Actor
from harness_core.actor import actor_ids as actor_ids
from harness_core.actor import current_actor as current_actor
from harness_core.actor import direct_pairings, is_native_child, link_scope, link_scopes
from harness_core.actor import owner_ids as owner_ids
from harness_core.actor import owns_thread as owns_thread
from harness_core.errors import HarnessError

EVENTS: Final[tuple[str, ...]] = ("PostToolUse", "SessionStart", "SessionEnd")
# What the folder for threads from other machines is called, after the name of its project.
MOVED: Final = "_moved"
# Folders that everybody has in their home folder. What lies in one has nothing to do with each other.
_HOME_FOLDERS: Final = frozenset({"Desktop", "Documents", "Downloads"})
# How much is looked at to see whether a folder merely holds projects. One with more in it is no single project.
_MOST_INSIDE: Final = 10_000
_MOST_BESIDE: Final = 1_000
ACP_EVENTS: Final[tuple[str, ...]] = ("PreInvocation", "PostToolUse", "SessionStart")
START_S: Final = 15
"""How long a session may wait at its start for what the hooks say. After that they are ended and nothing is said."""
DEFAULT_LEASE_MINUTES: Final = 240
DEFAULT_SCRATCH_WARN_MB: Final = 256
DEFAULT_SCRATCH_AGE_HOURS: Final = 12
DEFAULT_SCRATCH_CACHE_SECONDS: Final = 600
_BUDGET_SETTING: Final = "Adjust with harness radar config --session-step-budget N."
TEAM_DEFERRED: Final = (
    "Team board: open count not computed within the read budget. "
    "Run harness brief for the full count or harness team catch-up for your assignments. "
    + _BUDGET_SETTING
)
TASKS_DEFERRED: Final = (
    "Tasks: open count not computed within the read budget. Run harness task list. "
    + _BUDGET_SETTING
)
NOTICE_DEFERRED: Final = (
    "Some team updates were not computed within the read budget. "
    "Run harness team catch-up for your assignments. " + _BUDGET_SETTING
)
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

if TYPE_CHECKING:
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
    code: str  # two-char git porcelain status (e.g. ' M', '??', 'M ')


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
    """One path per logical claim even if both the CLI and a hook recorded it."""
    return sorted({c.path for c in claims if c.thread_id in owners})


def reported_claims(
    claims: Sequence[ClaimRecord], *, viewer: str = "", viewer_host: str = ""
) -> tuple[list[ClaimRecord], str]:
    """Compare only direct, live pairs for display. Keep the underlying claims separate."""
    present = {c.thread_id for c in claims}
    if viewer:
        present.add(viewer)
    links = {
        c.thread_id: c.message_thread_id
        for c in claims
        if c.message_thread_id in present and c.message_thread_id != c.thread_id
    }
    if viewer_host in present and viewer:
        links[viewer] = viewer_host
    # Two sessions that can message the same host need not have run together.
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


def actor_ref(thread_id: str) -> str:
    """A stable local lookup key for a typed host ID in a screened handoff."""
    if _typed_host(thread_id):
        from harness_core.coordination.store import actor_for_thread

        return "actor-" + actor_for_thread(thread_id)
    return thread_id


def ensure_actor_links(conn: sqlite3.Connection) -> None:
    """Add the optional routing index inside an existing CLI write transaction."""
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


def shadow_links(
    conn: sqlite3.Connection | None, native_ids: set[str], *, now: int
) -> dict[str, tuple[str, str]]:
    """Return contact candidates only. Never expand an actor's ownership set."""
    if (
        not native_ids
        or conn is None
        or conn.execute("PRAGMA user_version").fetchone()[0] < 3
    ):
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
        elif (
            row["source"] != "cli"
            or not row["host_id"]
            or row["observed_at"] > now
            or row["conflict"]
            or (key in results and results[key][0] != "expired")
        ):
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
    # A conflict stays unresolved for the whole lease. Recency alone cannot
    # choose a host. Never consume a previously learned link as fresh evidence.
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


def remember_message_target(
    config: paths.HarnessPaths, workspace: Path, actor: Actor, *, now: int | None = None
) -> None:
    """Observe a routing hint on a mutating command, even before the first claim."""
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
    """Where the text of a ``.git`` file leads, whether or not that is there. ``None`` if no text says it."""
    try:
        first_line = (
            (repo / ".git")
            .read_text(encoding="utf-8", errors="replace")
            .splitlines()[0]
            .strip()
        )
    except OSError, IndexError:
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    raw_dir = first_line.split(":", 1)[1].strip()
    if not raw_dir or "\0" in raw_dir:
        return None
    return (repo / raw_dir).resolve()


def repo_owner(repo: Path) -> Path | None:
    """Identify a repository by its main checkout, even if a linked slot has gone."""
    dotgit = repo / ".git"
    if not dotgit.is_file():
        return repo if dotgit.is_dir() else None
    gitdir = git_folder(repo)
    if gitdir is None:
        return None
    parts = gitdir.parts
    # A submodule's Git directory can be under the slot, in modules/<name>.
    if len(parts) > 3 and parts[-3:-1] == (".git", "worktrees"):
        return gitdir.parents[2]
    # A separate Git directory or a submodule is its own checkout.
    return repo if gitdir.is_dir() else None


def _is_container_excluded(path: Path) -> bool:
    """Never scan children of filesystem roots or global system/temp directories."""
    parts = path.parts
    if len(parts) <= 2:
        return True
    if parts[1] in ("tmp", "var", "proc", "sys", "dev", "etc", "usr", "opt"):
        if len(parts) <= 3:
            return True
    return False


def _project_of(folder: Path) -> Path:
    """The project whose threads from other machines come into this folder. Any other folder is its own.

    T3 moves a thread only into a repository. So beside a project with several of them lies an empty one, `NAME_moved`,
    that ignores every file. Whoever works in one of its folders works in the project: claims and locks are the same.
    """
    name = folder.name.removesuffix(MOVED)
    project = folder.with_name(name) if name else folder
    if project == folder or (project / ".git").exists() or not project.is_dir():
        return folder
    try:
        # Agents add lines of their own.
        ignored = (folder / ".git/info/exclude").read_text(encoding="utf-8").split("\n")
    except OSError, UnicodeDecodeError:
        return folder
    return project if "*" in ignored else folder


def canonical_workspace(root: Path) -> Path:
    """Resolve linked git worktrees and multi-repo T3 Task Folders to their canonical repo/workspace root."""
    return _canonical_workspace(root, repo_owner, _child_git_repos)


def _canonical_workspace(
    root: Path,
    owner: Callable[[Path], Path | None],
    children: Callable[[Path], list[Path]],
) -> Path:
    r = root.resolve()
    if (r / ".git").is_file():
        return _project_of(owner(r) or r)
    if (r / ".git").is_dir():
        return _project_of(r)
    if _is_container_excluded(r):
        return r
    # Multi-repo T3 Task Folder: child repos are linked worktrees pointing back to sibling repos
    # under one canonical parent workspace folder.
    around: Path | None = None
    for child in children(r):
        main = owner(child)
        if main is not None and main != child and main.name == child.name:
            if around is not None:
                return around
            around = main.parent
    # A single one shows a task folder only of a workspace. What merely holds projects has none.
    return r if around is None or merely_holds(around) else around


def _comes_from(
    folder: Path,
    owner: Callable[[Path], Path | None],
    children: Callable[[Path], list[Path]],
) -> Path:
    """The folder that the checkouts in the folder of a thread come from. Each has the name of its main one there.

    Any other folder comes from nowhere. The first checkout that does not fit says so, however many there are.
    """
    mains: list[Path] = []
    for child in children(folder):
        main = owner(child)
        if main is None or main == child or main.name != child.name:
            return folder
        mains.append(main)
    return mains[0].parent if mains else folder


def _teams(state: Path) -> frozenset[str]:
    """The folders that are enrolled as teams, by their identity."""
    try:
        names = os.listdir(state / "teams")
    except OSError:
        return frozenset()
    return frozenset(
        n for n in names if (state / "teams" / n / "work.sqlite3").is_file()
    )


def _says_so(folder: Path, teams: frozenset[str]) -> bool:
    """It has a mark that makes it a workspace, whatever is in it."""
    return (
        os.path.exists(folder / ".git")
        or os.path.isfile(folder / "t3.json")
        or (bool(teams) and inbox.identity(folder) in teams)
    )


def is_workspace(folder: Path, state: Path) -> bool:
    """It is marked as one. That its repositories look as if they belong together is a guess, and not enough to share
    something that only one of them may have."""
    return not _is_container_excluded(folder) and (
        _says_so(folder, _teams(state)) or os.path.isfile(folder / ".harness.toml")
    )


def merely_holds(folder: Path, teams: frozenset[str] | None = None) -> bool:
    """Whether a folder only holds projects beside each other, and so is no workspace.

    One with a mark is a workspace. So is one without, if its repositories belong together. They do not if something in it
    is a workspace of its own: it is enrolled, a plain folder with a ``t3.json``, or it holds several repositories. A
    linked checkout is none of those, it belongs to its main one.
    """
    enrolled = _teams(paths.resolve().state) if teams is None else teams
    if _says_so(folder, enrolled) or os.path.isfile(folder / ".harness.toml"):
        return False
    home = paths.resolve().home
    if folder == home or (folder.parent == home and folder.name in _HOME_FOLDERS):
        return True
    return _once("holds", folder, lambda: _has_a_workspace_in_it(folder, enrolled))


def _has_a_workspace_in_it(folder: Path, enrolled: frozenset[str]) -> bool:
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
        if enrolled and inbox.identity(Path(entry)) in enrolled:
            return True
        if os.path.isfile(f"{entry.path}/t3.json") and not os.path.lexists(
            f"{entry.path}/.git"
        ):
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


def _multiple_repositories(
    checkouts: list[Path], owner: Callable[[Path], Path | None]
) -> bool:
    """A second checkout is evidence of a shared workspace only for a different owner."""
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
    """What a repository is called here: the workspace by its name, a child by its folder.

    It is the same in the root and in every linked checkout. A child that has the name of
    its root is `./<name>`, which is a path of it as well.
    """
    at, ws = repo.resolve(), workspace.resolve()
    if at == ws or not at.is_relative_to(ws):
        return canonical_workspace(at).name
    inner = at.relative_to(ws).as_posix()
    if (ws / ".git").exists() and inner == canonical_workspace(ws).name:
        return "./" + inner
    return inner


def checkout_label(root: Path) -> str:
    """Human-readable checkout tag ('root' vs 'worktree:<name>')."""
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
    """In here a folder is listed once, whoever asks for it. Only for what asks: a folder that comes or goes in between is
    not seen."""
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
    # The board walk and parent inference can visit the same siblings. A later
    # hook must see a checkout added, removed or moved since this call.
    owner = cache(repo_owner)
    children = cache(_child_git_repos)
    # 1. If an enrolled Harness team workspace exists on this path or an ancestor, anchor there.
    #    Check enrolled team IDs once via a single listdir so we never stat /tmp or / children!
    teams = _teams(cfg.state)
    if teams:
        for folder in (base, *base.parents):
            if not _is_container_excluded(folder) and (
                inbox.identity(folder) in teams
                or inbox.identity(_canonical_workspace(folder, owner, children))
                in teams
            ):
                return folder
    # 2. Prefer an explicit parent or one whose distinct repositories belong together.
    nearest_git: Path | None = None
    for folder in (base, *base.parents):
        if (folder / ".git").exists():
            nearest_git = folder
            break
    if nearest_git is not None:
        parent = nearest_git.parent
        if (
            parent != nearest_git
            and not _is_container_excluded(parent)
            and (
                _says_so(parent, teams)
                # The folder of a thread has no mark. It is judged as the folder is that its checkouts come from.
                or (
                    _multiple_repositories(children(parent), owner)
                    and not merely_holds(_comes_from(parent, owner, children), teams)
                )
            )
        ):
            return parent
        return nearest_git
    return base


def folders_in(where: Path) -> list[os.DirEntry[str]]:
    """The folders in a folder by name, without links. One that nobody can say it of counts as a folder."""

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
    """The folders in a folder that have a ``.git``, whatever it is, and those of which nobody can say it, with the error."""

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
    """The folder around a workspace, for which claims, locks and open work in this workspace can be kept as well."""

    folder: Path
    below: str  # How the paths of this workspace begin there.
    shared: bool  # What names no file can be about this workspace too.

    def store(self, config: paths.HarnessPaths, kind: str) -> Path:
        return config.state / kind / (inbox.identity(self.folder) + ".sqlite3")


def around(workspace: Path) -> Around | None:
    """Where else to look for what is held in this workspace.

    A session can stand in the folder of all projects, and until that folder stopped being a workspace, it was the one of
    each repository in it. What is kept for it stays there, because it can be about several of them. So whoever asks in a
    repository reads it there, is refused by it and gives it back there. A project with several repositories was always a
    workspace of its own: only what names one of its files is about it.
    """
    main = canonical_workspace(workspace)
    if main.parent == main:
        return None
    return Around(main.parent, main.name + "/", (main / ".git").exists())


def _child_git_repos(root: Path) -> list[Path]:
    try:
        found = git_children(root)
    except OSError:
        return []
    return [
        Path(entry)
        for entry, error in found
        if not error
        and entry.name not in _SKIP_DIRS
        and os.path.exists(f"{entry.path}/.git")
    ]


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


def open_db(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    write: bool = False,
) -> Any:
    return _open_store(config, _db_path(config, workspace), write=write)


@contextmanager
def _open_store(config: paths.HarnessPaths, path: Path, *, write: bool = False) -> Any:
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
            conn.execute("PRAGMA synchronous=NORMAL")
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if ver < 1:
                files.share_sqlite(conn)
                conn.executescript(_DDL)
                conn.execute("PRAGMA user_version=1")
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            conn.execute("BEGIN IMMEDIATE")
            if ver < 2:
                if not any(
                    r["name"] == "checkout"
                    for r in conn.execute("PRAGMA table_info(claims)")
                ):
                    conn.execute(
                        "ALTER TABLE claims ADD COLUMN checkout TEXT NOT NULL DEFAULT ''"
                    )
                conn.execute("PRAGMA user_version=2")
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


def _session_limit(value: int) -> int:
    if type(value) is not int or value < 1:
        raise HarnessError("radar_setting_invalid")
    return value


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
                for r in conn.execute(
                    "SELECT key, value FROM meta WHERE key IN "
                    "('enabled','whispers','lease_minutes','scratch_warn_mb',"
                    "'scratch_cache_seconds','session_step_budget')"
                )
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
    try:
        limit = int(stored.get("session_step_budget", str(read_budget.DEFAULT_LIMIT)))
    except ValueError as exc:
        raise HarnessError("radar_setting_invalid") from exc
    return {
        "session_step_budget": _session_limit(limit),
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
    session_step_budget: int | None = None,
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
    if session_step_budget is not None:
        pairs.append(("session_step_budget", str(_session_limit(session_step_budget))))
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
    valid = (
        [
            w
            for w in raw
            if isinstance(w, str) and "\x00" not in w and Path(w).is_absolute()
        ]
        if isinstance(raw, list)
        else []
    )
    if valid != raw:
        print("warning radar_thread_index_invalid", file=sys.stderr)
    return valid


def _record_thread_workspace(
    config: paths.HarnessPaths, thread_id: str, workspace: Path
) -> None:
    """Remember which workspaces a thread claimed so SessionEnd releases all of them in O(1)."""
    from harness_core.errors import render

    slot = _thread_index_slot(config, thread_id)
    try:
        # A linked checkout can be removed before its last SessionEnd arrives.
        ws_str = str(canonical_workspace(workspace))
        try:
            if ws_str in _index_entries(slot):
                return
        except HarnessError as exc:
            if exc.code != "state_file_invalid":
                raise
        files.ensure_private_dir(slot.parent, base=config.state)
        # Same lock as files.update_state. Re-read before repairing truncated JSON,
        # and never replace unsafe files (including symlinks).
        with files.exclusive_lock(slot.parent / f".{slot.name}.lock", timeout_s=1.0):
            current = _index_entries(slot, repair=True)
            if ws_str not in current:
                current.append(ws_str)
                files.atomic_write(
                    slot, json.dumps({"workspaces": current[-16:]}).encode()
                )
    except (OSError, HarnessError) as exc:
        print("warning radar index " + render(exc), file=sys.stderr)


def release_thread_everywhere(
    config: paths.HarnessPaths,
    thread_id: str | Actor,
    *,
    extra_workspace: Path | None = None,
    state: Path | None = None,
) -> int:
    """Close each workspace once, including indexes left by native hooks."""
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
            total += _release_claims(config, ws, ids)
        except (OSError, ValueError, RuntimeError, sqlite3.Error, HarnessError) as exc:
            failed = True
            print("warning radar release " + render(exc), file=sys.stderr)
    # Keep workspace pointers available for retry on partial failure.
    cleanup = [] if failed else indexes
    roots = {config.state / "radar"}
    if state is not None:
        roots.add(state)
    cleanup.extend(_pending_slot(root, tid) for root in roots for tid in ids)
    for path in cleanup:
        try:
            # harness: allow-private-unlink Hashed thread index or pending marker in private radar state after session release.
            path.unlink(missing_ok=True)
        except OSError as exc:
            print("warning radar cleanup " + render(exc), file=sys.stderr)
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
        payload = json.dumps(normalized)
        cutoff = ts - int(cfg["lease_minutes"]) * 60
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
        rows = conn.execute(
            """SELECT c.*, t.provider, t.goal, m.value AS direct_contact
               FROM claims c
               JOIN json_each(?) j ON j.value = c.path
               JOIN threads t ON t.thread_id = c.thread_id
               LEFT JOIN meta m ON m.key='contact:'||c.thread_id AND m.value=c.thread_id
               WHERE c.thread_id != ? AND c.updated_at >= ?
               ORDER BY c.path, c.updated_at DESC""",
            (payload, actor.thread_id, cutoff),
        ).fetchall()
        peers, contact = _claim_records(conn, rows, ts, actor.thread_id)
    _record_thread_workspace(config, actor.thread_id, ws)
    mine = actor_ids(actor)
    peers += [
        c
        for c in _around_for_a_hook(config, ws, ts)
        if c.path in normalized and c.thread_id not in mine
    ]
    holders, me = reported_claims(peers, viewer=actor.thread_id, viewer_host=contact)
    return normalized, [c for c in holders if c.thread_id != me]


def release_paths(
    config: paths.HarnessPaths,
    workspace: Path,
    thread_id: str,
    raw_paths: Sequence[str | Path] | None = None,
) -> int:
    """Release only this owner's claims, including co-present aliases."""
    return _release_claims(config, workspace, owner_ids(thread_id), raw_paths)


def _release_claims(
    config: paths.HarnessPaths,
    workspace: Path,
    ids: frozenset[str],
    raw_paths: Sequence[str | Path] | None = None,
) -> int:
    ws = workspace.resolve()
    owners = json.dumps(sorted(ids))
    query = "DELETE FROM claims WHERE thread_id IN (SELECT value FROM json_each(?))"
    args = [owners]
    normalized: list[str] = []
    if raw_paths:
        normalized = sorted(
            {p for raw in raw_paths if (p := normalize_claim_path(ws, raw)) is not None}
        )
        if not normalized:
            return 0
        query += " AND path IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(normalized))
    released = 0
    if _db_path(config, ws).is_file():
        with open_db(config, ws, write=True) as conn:
            assert conn is not None
            released = conn.execute(query, args).rowcount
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
    # After one's own: a store of the folder around that cannot be read must not keep those.
    there = around(ws)
    if there and (
        mine := [
            there.below + c.path
            for c in claims_from_around(config, ws)
            if c.thread_id in ids and (not normalized or c.path in normalized)
        ]
    ):
        released += _release_claims(config, there.folder, ids, mine)
    return released


def prune_claim_rows(
    conn: sqlite3.Connection, *, cutoff: int, gc_at: int | None = None
) -> int:
    """Expire claims and legacy contacts together. Only maintenance scans orphans."""
    removed = conn.execute(
        "DELETE FROM claims WHERE updated_at < ?", (cutoff,)
    ).rowcount
    if removed or gc_at is not None:
        conn.execute("""DELETE FROM meta WHERE key GLOB 'contact:*'
            AND NOT EXISTS (SELECT 1 FROM claims WHERE thread_id=substr(meta.key,9))""")
    conn.execute(
        "DELETE FROM threads WHERE updated_at < ? "
        "AND NOT EXISTS (SELECT 1 FROM claims WHERE thread_id=threads.thread_id)",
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
    """Read claims with display contacts only. A contact never grants ownership."""
    claims, cfg, _ = _read_claims(
        config, workspace, now=now, include_expired=include_expired
    )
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
    with open_db(config, ws, write=False) as conn:
        cfg = effective_settings(conn)
        if conn is None:
            return around, cfg, ""
        cutoff = 0 if include_expired else ts - int(cfg["lease_minutes"]) * 60
        claims, contact = _claims_since(conn, cutoff, ts, viewer)
    here = {(c.path, c.thread_id) for c in claims}
    claims += [c for c in around if (c.path, c.thread_id) not in here]
    return claims, cfg, contact


def _claims_since(
    conn: sqlite3.Connection, cutoff: int, ts: int, viewer: str = "", below: str = ""
) -> tuple[list[ClaimRecord], str]:
    rows = conn.execute(
        """SELECT c.*, t.provider, t.goal, m.value AS direct_contact
           FROM claims c
           JOIN threads t ON t.thread_id = c.thread_id
           LEFT JOIN meta m ON m.key='contact:'||c.thread_id AND m.value=c.thread_id
           WHERE c.updated_at >= ? AND substr(c.path, 1, length(?)) = ?
           ORDER BY c.updated_at DESC, c.path, c.thread_id""",
        (cutoff, below, below),
    ).fetchall()
    return _claim_records(conn, rows, ts, viewer)


def claims_from_around(
    config: paths.HarnessPaths, workspace: Path, *, now: int | None = None
) -> list[ClaimRecord]:
    """What is claimed in this workspace by those who work in the folder around it, as if it had been claimed in here.

    A claim belongs to its file. It must not matter that a session began in the folder of all projects, or that this folder
    counted as a workspace when the claim was made and does not any more.
    """
    if (there := around(workspace)) is None:
        return []
    with _open_store(config, there.store(config, "radar")) as conn:
        if conn is None:
            return []
        ts = int(time.time()) if now is None else now
        cutoff = ts - int(effective_settings(conn)["lease_minutes"]) * 60
        claims, _ = _claims_since(conn, cutoff, ts, below=there.below)
    return [
        replace(
            c,
            path=c.path.removeprefix(there.below),
            checkout=c.checkout and str(Path(c.checkout) / there.below),
        )
        for c in claims
    ]


_UNREAD: Final = (sqlite3.Error, OSError, HarnessError)


def _around_for_a_hook(
    config: paths.HarnessPaths, workspace: Path, now: int
) -> list[ClaimRecord]:
    """The same, but a store of the folder around that cannot be read takes nothing from what is known here."""
    try:
        return claims_from_around(config, workspace, now=now)
    except _UNREAD as exc:
        from harness_core.errors import render

        print("warning radar around " + render(exc), file=sys.stderr)
        return []


def _unread_around(
    config: paths.HarnessPaths, workspace: Path
) -> list[tuple[str, Path]]:
    """What is kept for the folder around and cannot be read now, with the file it is in."""
    if (there := around(workspace)) is None:
        return []
    unread: list[tuple[str, Path]] = []
    for what, kind, table in (
        ("claims", "radar", "claims"),
        ("locks", "locks", "resource_locks"),
        ("open work", "work", "work_items"),
    ):
        # Locks and open work are read there only by a workspace that they can be about.
        if not there.shared and kind != "radar":
            continue
        if (path := there.store(config, kind)).is_file():
            try:
                with closing(files.open_sqlite(path, timeout=1.0)) as db:
                    # harness: allow-loop-io three stores, whatever is in them
                    db.execute(f"SELECT rowid FROM {table} LIMIT 1").fetchone()
            except _UNREAD:
                unread.append((what, path))
    return unread


def require_around(config: paths.HarnessPaths, workspace: Path) -> None:
    """For a command that says who holds what. Nobody may take "cannot be read" for "nobody"."""
    if unread := _unread_around(config, workspace):
        raise HarnessError("around_unreadable", paths=[path for _, path in unread])


def _claim_records(
    conn: sqlite3.Connection, rows: list[sqlite3.Row], ts: int, viewer: str
) -> tuple[list[ClaimRecord], str]:
    if not rows:
        return [], ""
    native = {
        r["thread_id"]
        for r in rows
        if not r["direct_contact"] and not _typed_host(r["thread_id"])
    }
    if (
        viewer
        and not _typed_host(viewer)
        and all(r["thread_id"] != viewer for r in rows)
    ):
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
            message_thread_id=(
                hints.get(r["thread_id"], ("", ""))[1]
                if r["thread_id"] in native
                else r["thread_id"]
            ),
        )
        for r in rows
    ], hints.get(viewer, ("", ""))[1]


def git_repo_status(
    repo: Path, workspace: Path, *, directories: bool = False
) -> RepoStatus:
    """Capture branch, worktree flag, and dirty paths for one repo."""
    # Hooks load this module on every call. This part of it is not needed for most.
    from harness_core.leak.repository import offline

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
                "--no-renames",
                "-unormal" if directories else "-uall",
            ],
            capture_output=True,
            timeout=5,
            env=offline(),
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
    unborn = False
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
                unborn = True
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
    try:
        db_file.stat()
    except FileNotFoundError:
        return None
    from harness_core.coordination import focus
    from harness_core.coordination.store import Store, check_layout
    from harness_core.coordination.view import View

    with (
        closing(files.open_sqlite(db_file, timeout=1.0)) as conn,
        read_budget.watch(conn),
    ):
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM project WHERE singleton=1").fetchone() is None:
            return None
        check_layout(conn)
        # A workspace aggregate, without assuming the session has a team role.
        view = View(Store(config, canonical_workspace(workspace)), conn, "")
        proj = view.meta
        keys, params = focus.open_tasks(view)
        open_tasks = conn.execute(f"SELECT count(*) FROM ({keys})", params).fetchone()[
            0
        ]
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


def session_limit(config: paths.HarnessPaths, workspace: Path) -> int:
    with open_db(config, workspace) as db:
        return int(effective_settings(db)["session_step_budget"])


def _task_summaries(
    config: paths.HarnessPaths, workspace: Path, limit: int | None
) -> dict[str, Any]:
    """Keep independent readers and their warnings when one exceeds its allowance."""
    from harness_core import tasks

    data: dict[str, Any] = {"team": None, "tasks": None}
    try:
        with read_budget.scope(limit) if limit is not None else nullcontext():
            data["team"] = _read_team_context(config, workspace)
    except read_budget.Deferred:
        data["team_deferred"] = True
    except Exception:
        # Never pass ledger contents or exception text to hooks.
        data["team_error"] = "open_count_unavailable"
    try:
        with read_budget.scope(limit) if limit is not None else nullcontext():
            data["tasks"] = tasks.read_summary(config, workspace)
    except read_budget.Deferred:
        data["tasks_deferred"] = True
    return data


def measure_session(
    config: paths.HarnessPaths, workspace: Path
) -> tuple[read_budget.Budget, read_budget.Budget]:
    """Re-run each independently metered reader without storing a sample."""
    from harness_core import tasks

    limit = session_limit(config, workspace)
    with read_budget.scope(limit, counting=True) as team:
        _read_team_context(config, workspace)
    with read_budget.scope(limit, counting=True) as legacy:
        tasks.read_summary(config, workspace)
    return team, legacy


def _all_repo_statuses(
    workspace: Path, *, directories: bool = False
) -> list[RepoStatus]:
    """Scan all discovered repos in parallel when a workspace has nested repositories."""
    repos = discover_repos(workspace)
    if len(repos) <= 1:
        return [git_repo_status(r, workspace, directories=directories) for r in repos]

    def _scan(repo: Path) -> RepoStatus:
        return git_repo_status(repo, workspace, directories=directories)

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
    compare_topics: bool = True,
    use_scratch_cache: bool = False,
    advisory: bool = False,
    for_hook: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> dict[str, Any]:
    """Build the complete live radar snapshot for a workspace.

    For a hook (`for_hook`) it leaves out what cannot be read for the folder around, and names it. Any other caller is refused.
    """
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
    # What is said about this checkout is read from its own files, branch and history. The
    # inventory has every checkout of the workspace.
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

    visible, owner = reported_claims(
        claims, viewer=self_thread or "", viewer_host=contact
    )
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
    unclaimed_dirty = [
        DirtyEntry(d["path"], repo, d["code"]) for repo, d in mine if not d["owners"]
    ]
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
                "actor_ref": actor_ref(tid),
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
    from harness_core import watchdog as watchdog_mod
    from harness_core import work as work_mod

    summaries = _task_summaries(
        config, ws, cfg["session_step_budget"] if advisory else None
    )
    work_summary = work_mod.read_summary(config, ws)
    contract_pointer = work_mod.read_recovery_pointer(
        config, ws, thread_id=self_thread or ""
    )
    active_locks = locks_mod.list_locks(config, ws, now=ts, strict=not for_hook)
    active_migrations = locks_mod.list_migrations(config, ws)
    stuck_threads = watchdog_mod.active_stuck_threads(config, ws, now=ts)
    stale_wts = parity.stale(inventory)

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
                ws,
                dirty_alembic_dirs,
                touched_files=dirty_alembic_files,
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
        # Also of one that could not be read: a missing commit can be the reason.
        "lost_commits": git_packs.said([Path(r["path"]) for r in inventory["repos"]]),
        "clash_memories": clash_left.memories(
            [Path(r["path"]) for r in inventory["repos"]]
        ),
        "dirty_total": len(all_dirty),
        "claimed_count": len(claimed_paths),
        "around_missing": [
            f"{what} ({path})" for what, path in _unread_around(config, ws)
        ]
        if for_hook
        else [],
        "unclaimed_dirty_count": len(unclaimed_dirty),
        "other_checkouts": {
            "count": len({d["checkout"] for d in elsewhere}),
            "dirty": len(elsewhere),
            "unclaimed": sum(1 for d in elsewhere if not d["owners"]),
        },
        "unclaimed_top_areas": [
            {"area": area, "count": count}
            for area, count in unclaimed_groups.most_common(
                min(6, inventory["display_limit"])
            )
        ],
        "threads": threads_summary,
        "collisions": collisions,
        "locks": active_locks,
        "migrations": active_migrations,
        # At the start of a session the text of the first turn brings them.
        "migration_lines": []
        if advisory
        else migration_view.brief(config.state, ws, owner_ids(self_thread or "")),
        "everywhere": neighbours.overview(
            config.state, owner_ids(self_thread or ""), float(ts)
        ),
        "pull_requests": pulls.of_project(config.state, ws),
        "alembic_warnings": alembic_warnings,
        "scratch_warnings": [
            {"path": w.path, "size_mb": w.size_mb, "age_hours": w.age_hours}
            for w in scratch
        ],
        **summaries,
        "work": work_summary,
        "contract_pointer": contract_pointer,
        "stuck_threads": stuck_threads,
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


def format_radar_text(data: dict[str, Any]) -> str:
    checkout = str(data.get("checkout", "root"))
    canon = str(data.get("canonical_workspace", data["workspace"]))
    header = f"Workspace: {data['workspace']}"
    if checkout != "root":
        header += f" [{checkout} -> {Path(canon).name}]"
    from harness_core import parity

    lines: list[str] = [header]
    inventory = data.get("leftovers", {})
    if inventory.get("topic_comparison") == "not_requested" and any(
        not branch["protected"]
        for repo in inventory["repos"]
        for branch in repo["branches"]
    ):
        lines.append(
            f"Branch history not compared. Run {parity.topic_retry(data['workspace'])}"
        )
    for repo in inventory.get("repos", []):
        if repo.get("line_source") in ("no_remote", "line_unpublished"):
            lines.append(
                f"{repo['repo']} {repo['line_source']}. No cached line to compare."
            )
        lines.append(
            f"{repo['repo']} local branches absent on remote: {repo['local_branches_absent_remote'] if repo['local_branches_absent_remote'] is not None else 'unknown'}"
        )
        # It closes nothing. A newer Git can say something that matters all the same, so somebody has to see it.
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
    lines.append(
        f"Claims: {data['claimed_count']} files across {len(threads)} active thread(s); "
        f"{data['unclaimed_dirty_count']} unclaimed dirty file(s)"
    )
    others = cast(dict[str, int], data["other_checkouts"])
    if others["dirty"]:
        lines.append(
            f"Other checkouts: {others['dirty']} uncommitted file(s) in"
            f" {others['count']}, {others['unclaimed']} unclaimed"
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
    from harness_core import neighbours, pulls

    lines.extend(neighbours.render(data.get("everywhere", {}), time.time()))
    lines.extend(pulls.render(data.get("pull_requests", {})))
    active_locks = cast(list[dict[str, Any]], data.get("locks", []))
    if active_locks:
        bits = [
            f"{lk['name']}={lk['owner_thread']} ({lk['remaining_s'] // 60}m left)"
            for lk in active_locks[:5]
        ]
        lines.append("Locks: " + ", ".join(bits))
    active_migs = cast(list[dict[str, Any]], data.get("migrations", []))
    if (seen := data.get("migration_lines")) is not None:
        lines.extend(seen)
    elif active_migs:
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
            if t.get("message_thread_id") and t["message_thread_id"] != t["thread_id"]:
                tag += f" [message {t['message_thread_id']}]"
            elif not t.get("message_thread_id"):
                tag += " [no known contact]"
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


def _policy_warning(error: str) -> str:
    return (
        f"Warning — invalid workspace policy. {error}\n"
        "Correct the policy before continuing. Until then, landing, consult, "
        "UI, work submit and work done will refuse to run."
    )


def _model_reminders(config: paths.HarnessPaths) -> list[str]:
    """Notice and judge new versions. Say what changed, then what waits, each once."""
    from harness_core import catalog, line_versions, version_news, version_trials

    if config.state != paths.resolve().state:
        # The record belongs to this machine's own state. A brief for another
        # one, as a test asks for, must neither read nor write it.
        return []
    snapshot = catalog.Catalog()
    try:
        record = line_versions.load(wait=0) if snapshot.problem else None
        if record and not (record.lines or record.broken):
            # No T3 here, or settings it cannot use. `harness roster` explains that.
            return []
        look = version_trials.advance(snapshot, brief=True)
        return [*version_news.lines(look), *version_trials.waiting(look)]
    except HarnessError as exc:
        return [f"Model versions were not checked ({exc.code})."]


def build_brief(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    self_thread: str | None = None,
    quiet_if_clean: bool = False,
    use_scratch_cache: bool = False,
    advisory: bool = False,
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Produce a compact (<10 lines) situational brief for session start or handoff."""
    data = snapshot(
        config,
        workspace,
        self_thread=self_thread,
        include_scratch=True,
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
    team = cast(dict[str, Any] | None, data["team"])
    task_summary = cast(dict[str, Any] | None, data.get("tasks"))
    work_summary = cast(dict[str, Any] | None, data.get("work"))
    contract_pointer = cast(dict[str, Any] | None, data.get("contract_pointer"))
    stuck_threads = cast(list[dict[str, Any]], data.get("stuck_threads", []))
    stale_wts = cast(list[dict[str, Any]], data.get("stale_worktrees", []))
    active_locks = cast(list[dict[str, Any]], data.get("locks", []))
    active_migs = cast(list[dict[str, Any]], data.get("migrations", []))
    alembic_warns = cast(list[dict[str, Any]], data.get("alembic_warnings", []))
    repos = cast(list[dict[str, Any]], data["repos"])
    any_behind = any(r.get("upstream_behind") for r in repos)
    unclaimed = int(data["unclaimed_dirty_count"])

    from harness_core import (
        handoff,
        handoff_interval,
        neighbours,
        parity,
        pulls,
        waiting,
        watchdog,
        words,
    )
    from harness_core.errors import render

    everywhere = neighbours.short(
        data["everywhere"], time.time(), always=not (quiet_if_clean or advisory)
    )

    reminders: list[str] = [*data["lost_commits"]]
    if work_summary:
        reminders.extend(work_summary.get("waiting_tickets", []))
    if data.get("team_error"):
        reminders.append("Team board open count unavailable.")
    if data["around_missing"]:
        unread = ", ".join(data["around_missing"])
        reminders.append(
            f"Not readable, so missing here: what is kept for the folder around: {unread}."
        )
    issues = cast(list[dict[str, Any]], data["leftovers"]["issues"])
    policy_error = next((i for i in issues if parity.is_config_error(i["code"])), None)
    if policy_error:
        reminders.extend(_policy_warning(policy_error["message"]).splitlines())
        issues = [i for i in issues if not parity.is_config_error(i["code"])]
    # Files left in another checkout are for whoever works there. `harness radar` has them.
    issues = [i for i in issues if parity.about_here(data["leftovers"], i)]
    # Every other command of Git fails here until then.
    reminders += parity.own_damage(data["leftovers"])
    try:
        latest = handoff.latest_packet(config, workspace)
        if latest:
            label = "draft" if latest.name.endswith("-draft.md") else "prepared"
            data["latest_handoff"] = str(latest.relative_to(config.state))
            reminders.append(
                f"Latest lead handoff ({label}) · {data['latest_handoff']}"
            )
        if self_thread and data["settings"]["enabled"]:
            counters = handoff_interval.status(config, self_thread, now=now)
            data["handoff"] = counters
            if (
                not policy_error
                and counters["available"]
                and watchdog.handoff_policy(workspace).due(
                    counters, int(time.time()) if now is None else now
                )
            ):
                reminders.append(handoff_interval.ADVICE)
    except (OSError, HarnessError, ValueError) as exc:
        reminders.append("Handoff warning · " + render(exc))

    from harness_core import disk_said, history_night, host

    if wrong := host.trouble(config):
        reminders.append(wrong)
    # A full disk stops every agent on the machine. It comes first, and takes the place of nothing else in the brief.
    data["disk"] = disk_said.told(config, now)
    full = [data["disk"]]
    if data.get("checkout", "root") == "root":
        # Of other machines only whoever leads hears, in one line.
        at = time.time() if now is None else now
        others = neighbours.full(data["everywhere"], at)
        if others[1:]:
            others = [f"{others[0]} So are {len(others) - 1} more: harness radar."]
        full += others
    full = [*filter(None, full)]
    reminders[:0] = full

    reminders += data["clash_memories"]
    # A brief is cut after ten lines, so news come after whatever can hurt somebody now.
    news: list[str] = []
    if data.get("checkout", "root") == "root":
        # The lead works there. Whoever has a worktree is told of its own.
        news += waiting.brief(data["everywhere"].get("queues", []), time.time())
        news += pulls.brief(
            config.state,
            data["pull_requests"],
            owner_ids(self_thread or ""),
            time.time(),
            once=advisory,
        )
    try:
        news += words.brief(
            *(config.state, os.environ.get("T3CODE_THREAD_ID", "")),
            *(workspace, time.time()),
        )
    except (OSError, HarnessError, ValueError, sqlite3.Error) as exc:
        news.append("The owner's words · " + render(exc))
    try:
        if kept_up := history_night.line():
            news.append(kept_up)
    except (OSError, HarnessError, ValueError, sqlite3.Error) as exc:
        news.append("History warning · " + render(exc))
    models = _model_reminders(config)
    news.extend(models if len(models) < 4 else models[:2])
    if len(models) > 3:
        news.append(f"{len(models) - 2} more about model versions: harness roster")

    from harness_core.memory import notice

    if not policy_error and (asking := notice.hint(config, workspace)):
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
        and not stuck_threads
        and not stale_wts
        and unclaimed < 20
        and not (team and (advisory or team["decisions"]))
        and not data.get("team_deferred")
        and not data.get("tasks_deferred")
        and not task_summary
        and not work_summary
        and not contract_pointer
    ):
        return "", data

    lines: list[str] = []
    repo_str = (
        ", ".join(
            f"{r['name']} (not read)" if r["name"] in silent else _format_repo_chip(r)
            for r in repos
        )
        if repos
        else Path(str(data["workspace"])).name
    )
    ws_tag = Path(str(data["workspace"])).name
    if data.get("checkout", "root") != "root":
        ws_tag = f"{ws_tag} ({data['checkout']})"
    lines.append(f"Harness brief ({ws_tag}): {repo_str}.")
    if silent:
        lines.append(
            f"Git did not answer in time or failed for {', '.join(sorted(silent))}, so branch and uncommitted files are "
            "missing here. `harness brief` looks again."
        )
    lines.extend(reminders)
    if issues:
        lines.append(
            "Workspace: "
            + ", ".join(
                f"{i['repo']} "
                + ("root " if i["code"] in ("parity_ahead", "parity_behind") else "")
                + f"{i['code'].removeprefix('parity_')}={i['count']}"
                for i in issues[:5]
            )
            + ". Run harness radar for details."
        )
    if collisions:
        sample = "; ".join(
            f"{c['path']} [{', '.join(h['thread_id'] for h in c['holders'])}]"
            for c in collisions[:3]
        )
        lines.append(f"File collision — coordinate via steer before editing: {sample}.")
    lines.extend(everywhere)
    if alembic_warns:
        top_aw = alembic_warns[0]
        lines.append(f"Alembic alert [{top_aw['rule']}]: {top_aw['message']}")
    if active_locks:
        lk_str = ", ".join(
            f"{lk['name']}={lk['owner_thread']} ({lk['remaining_s'] // 60}m)"
            for lk in active_locks[:3]
        )
        lines.append(f"Active locks: {lk_str}.")
    if (seen := data.get("migration_lines")) is not None:
        lines.extend(seen)
    elif active_migs:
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
    lines.extend(news)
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
    elif data.get("team_deferred"):
        lines.append(TEAM_DEFERRED)
    if task_summary:
        next_ready = cast(list[dict[str, Any]], task_summary.get("next_ready", []))
        nxt = (
            f" (next: {next_ready[0]['id']} [P{next_ready[0]['priority']}] — run 'harness task ready')"
            if next_ready
            else ""
        )
        lines.append(
            f"Tasks: {task_summary['open']} open, {task_summary['ready']} ready{nxt}, "
            f"{task_summary['in_progress']} in progress."
        )
    elif data.get("tasks_deferred"):
        lines.append(TASKS_DEFERRED)
    if contract_pointer:
        lines.append(
            f"Active contract {contract_pointer['work_id']} v{contract_pointer['generation']}: "
            f"{contract_pointer['unresolved_count']}/{contract_pointer['required_count']} required criteria unresolved, "
            f"{contract_pointer['reference_count']} approved ref(s). Run `harness work context`."
        )
    if work_summary and work_summary.get("active_count"):
        unsync = (
            f", {work_summary['unsynced']} pending sync"
            if work_summary.get("unsynced")
            else ""
        )
        kept = (
            f" {work_summary['kept_count']} of them kept for {folder}: "
            f"`harness work {shlex.quote(f'--workspace={folder}')} status`."
            if (folder := work_summary.get("kept_for"))
            else ""
        )
        lines.append(
            f"Work: {work_summary['active_count']} active ({work_summary['top_id']}: "
            f"{work_summary['top_title']} [{work_summary['top_status']}]{unsync}).{kept}"
        )
    if stuck_threads:
        st_str = ", ".join(
            f"{s['thread_id']} ({s['consecutive_failures']} fails)"
            for s in stuck_threads[:2]
        )
        lines.append(f"Watchdog stuck thread(s): {st_str}.")
    if stale_wts:
        lines.append(
            f"Worktree bloat: {len(stale_wts)} stale/merged worktree(s) — inspect via `harness doctor --workspace`."
        )
    if scratch:
        top = scratch[0]
        lines.append(
            f"Scratch warning: {top['path']} is {top['size_mb']} MB ({top['age_hours']}h old)."
        )
    # A missing count must not evict even a warning that follows its slot.
    omitted: list[str] = []
    most = 10 + len(full)
    for name, deferred in (("task", TASKS_DEFERRED), ("team", TEAM_DEFERRED)):
        if len(lines) > most and deferred in lines:
            lines.remove(deferred)
            omitted.append(name)
    if omitted:
        counts = "team and task counts" if len(omitted) == 2 else f"{omitted[0]} count"
        lines[0] = f"{lines[0].removesuffix('.')} ({counts} not computed)."
    return "\n".join(lines[:most]), data


def shown(config: paths.HarnessPaths, brief: Mapping[str, Any]) -> None:
    """This brief is just going out to a session. A person hears of it in the main folder of a project, where whoever leads
    works, and on the other machines too it is said only there. In a worktree somebody works for whoever has sent them, and
    that can be on another machine."""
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
    submitting: bool = False,
    require_visual: bool = False,
    on_behalf_of: Collection[str] = (),
    shm_root: Path = Path("/dev/shm"),
    now: int | None = None,
) -> dict[str, Any]:
    """Pre-landing check for path-scoped commits with Tree-SHA receipt reuse and actionable remediation.

    The claims of the threads in `on_behalf_of` stop nothing: the check is made for them.
    """
    from harness_core import consult as consult_mod
    from harness_core import receipts as receipts_mod
    from harness_core import routes, telemetry
    from harness_core import verify as verify_mod

    ws = workspace.resolve()
    claims, cfg, contact = _read_claims(config, ws, now=now, viewer=actor.thread_id)
    own_ids = actor_ids(actor)
    if raw_paths:
        targets = sorted(
            {p for raw in raw_paths if (p := normalize_claim_path(ws, raw)) is not None}
        )
    else:
        targets = owned_paths(claims, own_ids)

    peer_map: dict[str, list[ClaimRecord]] = {}
    visible, me = reported_claims(claims, viewer=actor.thread_id, viewer_host=contact)
    # A directly observed native-only claim can be mine. Two separate holders
    # that the comparison left apart still collide, even in my own check.
    mine = {me} if any(c.thread_id == me for c in visible) else own_ids
    for c in visible:
        if c.thread_id not in mine and c.thread_id not in on_behalf_of:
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
        if (ws / t).exists():
            existing.append(t)
        else:
            missing.append(t)
    grouped = verify_mod.group_by_repo(ws, existing)
    repos = _all_repo_statuses(ws) if strict and missing else None
    missing_errors: list[dict[str, Any]] = []
    deleted: dict[Path, set[str]] = {}
    if repos is not None:
        from harness_core.strict_verification import classify_missing

        deleted, missing_errors = classify_missing(ws, missing, repos)
        for repo in deleted:
            grouped.setdefault(repo, [])
    comparison = verify_mod.compare_paths(
        config,
        ws,
        grouped,
        include_sensors=include_sensors,
        ruleset=ruleset,
        scan=scan,
    )
    leak_hits = comparison.findings("leak")
    sensor_findings = comparison.findings("sensor")
    safe_comparison = not comparison.errors and not comparison.new
    strict_ok = True
    # Check for a fresh passing verification receipt & review receipt for this exact tree SHA.
    receipt_info: dict[str, Any] | None = None
    review_receipt: dict[str, Any] | None = None
    verify_steps: list[dict[str, Any]] = []
    receipt_hit = False
    coverage = None
    if (existing or deleted) and not missing_errors and use_receipt and safe_comparison:
        if strict and not collisions:
            from harness_core.strict_verification import StrictCheck

            coverage = StrictCheck(
                config, ws, existing, grouped, deleted=deleted, submit=submitting
            )
        fp = comparison.fingerprint(receipts_mod.compute_tree_fingerprint(ws, targets))
        review_receipt = receipts_mod.latest_review_receipt(
            config, ws, repo=fp.repo, tree_sha=fp.tree_sha
        )
        cached = receipts_mod.lookup_fresh_receipt(
            config,
            ws,
            fingerprint=fp,
            require_tests=strict,
            now=now,
            expected=coverage.expected if coverage else None,
        )
        if (
            cached is not None
            and coverage
            and coverage.required
            and not coverage.validate(cached)
        ):
            cached = None
        if cached is not None:
            receipt_hit = True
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
    consult_target, consult_suggestion = (
        consult_mod.reviewer_suggestion(ws, actor, targets)
        if include_reviewer_suggestion
        else (None, "")
    )
    if high_risk and consult_target:
        consult_suggestion = (
            f"High-risk path(s) touched ({', '.join(high_risk[:3])}): "
            f"run `harness consult` for a read-only {consult_target['reviewer_provider']} "
            f"({consult_target['reviewer_model']}) architecture-aware review via `delegate_task`."
        ) + (f" {consult_suggestion}" if consult_suggestion else "")
    same_provider_warning = ""
    if review_receipt is not None and not review_receipt.get("cross_provider", True):
        same_provider_warning = receipts_mod.review_standing_note(review_receipt)

    if repos is None:
        repos = _all_repo_statuses(ws)
    dirty_by_path = {d.path: d for r in repos for d in r.dirty}
    target_set = set(targets)
    unrelated_dirty = sum(1 for p in dirty_by_path if p not in target_set)
    scratch = scratch_warnings(shm_root=shm_root, warn_mb=int(cfg["scratch_warn_mb"]))

    visual_gate: dict[str, Any] | None = None
    if targets:
        from harness_core import ui_proof as ui_proof_mod

        fp_vis = receipts_mod.compute_tree_fingerprint(ws, targets)
        repo_entries: list[tuple[str, str]] = (
            sorted(fp_vis.repo_trees.items())
            if fp_vis.repo_trees
            else [(fp_vis.repo, fp_vis.tree_sha)]
        )
        per_repo_gates: list[dict[str, Any]] = []
        for r_k, r_t in repo_entries:
            per_repo_gates.append(
                ui_proof_mod.evaluate_visual_gate(
                    config,
                    ws,
                    repo_key=r_k,
                    tree_sha=r_t,
                    changed_files=targets,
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
                combined_affected.extend(
                    cast(list[dict[str, Any]], g.get("affected_routes", []))
                )
                for dr in cast(list[str], g.get("default_capture_routes", [])):
                    if dr not in combined_default:
                        combined_default.append(dr)
                for dyr in cast(list[str], g.get("dynamic_routes", [])):
                    if dyr not in combined_dynamic:
                        combined_dynamic.append(dyr)
                combined_traps.extend(
                    cast(list[dict[str, Any]], g.get("default_view_traps", []))
                )
                combined_reasons.extend(cast(list[str], g.get("reasons", [])))
                combined_warnings.extend(cast(list[str], g.get("warnings", [])))
                combined_issues.extend(
                    cast(list[dict[str, Any]], g.get("visual_issues", []))
                )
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
        visual_issues=(
            cast(list[dict[str, Any]], visual_gate.get("visual_issues", []))
            if visual_gate is not None
            else ()
        ),
    )
    if coverage is not None:
        actionable_failures = coverage.failures + actionable_failures
    actionable_failures = missing_errors + actionable_failures
    safe_git_add = shlex.join(["git", "add", "--", *targets]) if targets else ""
    if targets and not (submitting and strict and not ok):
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
                "strict": strict,
                "receipt_hit": receipt_hit,
                "high_risk": bool(high_risk),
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
        **comparison.report(),
        "status": "unverified" if comparison.errors else "passed" if ok else "failed",
        "sensor_findings": sensor_findings,
        "calls": calls,
        "actionable_failures": actionable_failures,
        "receipt": receipt_info,
        "review_receipt": review_receipt,
        "high_risk_paths": high_risk,
        "consult_target": consult_target,
        "consult_suggestion": consult_suggestion,
        "same_provider_review_warning": same_provider_warning,
        "visual_proof": visual_gate,
        "steps": verify_steps,
        "strict": strict,
        **(
            {"strict_note": coverage.note}
            if coverage is not None and coverage.note
            else {}
        ),
        "unrelated_dirty_count": unrelated_dirty,
        "scratch_warnings": [
            {"path": w.path, "size_mb": w.size_mb, "age_hours": w.age_hours}
            for w in scratch
        ],
        "safe_git_add": safe_git_add,
    }


def review_packet_workspace_headers(
    workspace: Path,
) -> tuple[tuple[str, str], tuple[str, str]]:
    """Return `(raw, masked)` pairs for the two workspace header lines emitted by `build_review_packet`.

    Shared with `consult.py` so rendering and outbound leak screening can never drift.
    """
    ws = workspace.resolve()
    access_raw = (
        f"- Full read-only codebase access: `{ws}` — read surrounding source files, "
        "architecture docs, callers, schemas, and tests rather than reviewing the diff in isolation."
    )
    access_masked = (
        "- Full read-only codebase access: `<WORKSPACE_ROOT>` — read surrounding source files, "
        "architecture docs, callers, schemas, and tests rather than reviewing the diff in isolation."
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
    """Emit a leak-screened, context-rich cross-provider review packet with codebase & architecture access.

    It shows what was changed after the commit `since`, or else since the branch began. A reader is sent to these files and
    reads more of them than is shown. So nothing goes out at all (`change_shown.Held`) as long as anything in them may not,
    wherever it stands and whoever has put it there, or if nobody could look for that."""
    from harness_core import change_shown

    leaks = [*report.get("leak_hits", ()), *report.get("leaks_now", ())]
    leaks += [{"path": name, "line": 0, "col": 0, "pattern": "scan.not_done"} for name in report.get("unscanned", ())]  # fmt: skip
    if leaks:
        raise change_shown.Held([one for n, one in enumerate(leaks) if one not in leaks[:n]])  # fmt: skip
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

    risky = {*cast(list[str], report.get("high_risk_paths", []))}
    room, about, changes = max_diff_chars, list[str](), list[str]()
    first = {
        repo: [p for p in rpaths if _in_workspace(ws, repo, p) in risky]
        for repo, rpaths in by_repo.items()
    }
    # The room is for what is critical first, in whichever repository that is.
    for repo, rpaths in sorted(by_repo.items(), key=lambda kv: (not first[kv[0]], str(kv[0]))):  # fmt: skip
        # harness: allow-loop-io the repositories of one change, mostly one, each with the same few questions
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

    # Discover top-level architecture/repo docs when caller did not pre-attach context.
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
        "# Cross-Provider Architecture-Aware Review Packet",
        "",
        "## Independent Review Rubric (Full Codebase & Architecture Access)",
        access_hdr,
        "- Stay independent of author conclusions: verify requirements, architectural fit, edge cases, concurrency, error paths, scale (1 vs 1,000 items), and security/tenant isolation directly in code.",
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
        lines.append(
            "- Architecture & repo docs: " + ", ".join(f"`{d}`" for d in arch_docs[:10])
        )
    sensor_list = cast(list[dict[str, Any]], report.get("sensor_findings", []))
    if sensor_list:
        lines.append("")
        lines.append("## Automated Architectural Sensor Findings")
        for sf in sensor_list[:15]:
            lines.append(
                f"- `{sf['rule']}` at `{sf['path']}:{sf['line']}`: {sf['message']} Fix: {sf['fix']}"
            )
    consult_target = cast(dict[str, Any] | None, report.get("consult_target"))
    if consult_target and consult_target.get("target"):
        lines.append("")
        lines.append(
            "## Recommended Opposite-Provider Reviewer (`delegate_task` target)"
        )
        lines.append(
            f"- Author provider: `{consult_target.get('author_provider', 'unknown')}` -> "
            f"Reviewer: `{consult_target.get('reviewer_provider')}` (`{consult_target.get('reviewer_model')}`)"
        )
        lines.append("```json")
        lines.append(json.dumps(consult_target["target"], indent=2))
        lines.append("```")
    high_risk_list = cast(list[str], report.get("high_risk_paths", []))
    if high_risk_list:
        lines.append("")
        lines.append(
            f"## High-Risk Paths Touched ({len(high_risk_list)}): "
            + ", ".join(f"`{p}`" for p in high_risk_list[:8])
        )
    lines.append("")
    lines.append("## Path-Scoped Diff")
    lines += about
    if changes:
        # Each line of it begins with a sign or a word of Git, so none ends the block.
        lines += ["```diff", *(text.rstrip("\n") for text in changes), "```"]
    return "\n".join(lines)


def _in_workspace(workspace: Path, repo: Path, path: str) -> str:
    return (repo / path).relative_to(workspace).as_posix() if repo != workspace else path  # fmt: skip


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
    from harness_core import migration_view, sensors, telemetry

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

    known = partial(migration_view.headers, config.state)
    # Whoever solves a clash saves the file with the other ones still marked.
    cfg = sensors.load_config(ws).without(sensors.CLASH)
    findings = sensors.scan_paths(ws, scannable, config=cfg, known=known)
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
    watchdog_text: str = "",
) -> None:
    """Merge deferred advisory notices for Antigravity PreInvocation and clear fixed paths."""
    if not collision_text and not hit_notices and not clean_paths and not watchdog_text:
        return
    if (
        not collision_text
        and not hit_notices
        and not watchdog_text
        and not slot.is_file()
    ):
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
        raw_wd = cur.get("watchdog")
        wd_list: list[str] = (
            [w for w in raw_wd if isinstance(w, str)]
            if isinstance(raw_wd, list)
            else []
        )
        if watchdog_text and watchdog_text not in wd_list:
            wd_list.append(watchdog_text)
        # Cap stored notices so pending state stays bounded.
        trimmed_cols = cast(list[files.JSON], cols[-3:])
        trimmed_whispers: dict[str, files.JSON] = {
            k: v for k, v in list(whispers.items())[-5:]
        }
        trimmed_wd = cast(list[files.JSON], wd_list[-2:])
        return {
            "collisions": trimmed_cols,
            "whispers": trimmed_whispers,
            "watchdog": trimmed_wd,
        }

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
    whispers = record.get("whispers")
    if isinstance(whispers, dict):
        parts.extend(
            v.strip() for v in whispers.values() if isinstance(v, str) and v.strip()
        )
    wd = record.get("watchdog")
    if isinstance(wd, list):
        parts.extend(w.strip() for w in wd if isinstance(w, str) and w.strip())
    return parts


def tool_failed(data: dict[str, Any]) -> bool:
    """Detect whether a PostToolUse payload represents a failed tool call."""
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
        if low.startswith("error:") or (
            low.startswith("command exited with code ")
            and not low.startswith("command exited with code 0")
        ):
            return True
    return False


def _watchdog_target(
    workspace: Path, data: dict[str, Any], paths_list: Sequence[str]
) -> str:
    if paths_list:
        return normalize_claim_path(workspace, paths_list[0]) or paths_list[0]
    cmd = _shell_command_text(data)
    if cmd:
        return " ".join(cmd.split())[:100]
    args = data.get("tool_input")
    if isinstance(args, dict):
        typed = cast(dict[str, Any], args)
        for key in ("file_path", "Path", "path", "url", "query", "pattern"):
            val = typed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:100]
    return ""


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
    claims, _, _ = _read_claims(config, ws, now=int(ts), for_hook=True)
    own_ids = actor_ids(actor)
    peer_claimed = {c.path for c in claims if c.thread_id not in own_ids}
    recent: list[tuple[float, str]] = []
    for repo in _all_repo_statuses(ws, directories=True):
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


def _shadow_status(conn: sqlite3.Connection | None, actor: Actor) -> str:
    """Compare without changing hook routing or passing contact IDs to the watchdog."""
    from harness_core.errors import render

    try:
        found = shadow_links(conn, {actor.thread_id}, now=int(time.time()))
        return found.get(actor.thread_id, ("missing", ""))[0]
    except sqlite3.Error as exc:
        print("warning radar shadow " + render(exc), file=sys.stderr)
        return "unavailable"


def _moved_here(folder: Path) -> str:
    """Completes the folder of a thread that has just come from another machine, and says where its work is now."""
    from harness_core import move_there

    try:
        return move_there.welcome(folder)
    except Exception as exc:
        # Whatever it is, a session starts without this line rather than not at all.
        print("warning moved thread " + type(exc).__name__, file=sys.stderr)
        return ""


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
    came = (
        _moved_here(start)
        if event == "SessionStart" and not data.get("agent_id")
        else ""
    )
    ws = resolve_workspace(start, config=cfg)

    if event == "SessionEnd":
        from harness_core import watchdog as watchdog_mod

        release_thread_everywhere(cfg, actor, extra_workspace=ws, state=state)
        watchdog_mod.clear_actor(cfg, actor)
        _session_end_hygiene(cfg, ws)
        return ""

    paths_list = edited_paths(data) if event == "PostToolUse" else []
    target_ws = ws
    if paths_list and (first := Path(paths_list[0])).is_absolute():
        target_ws = resolve_workspace(first.parent, config=cfg)
    helper = bool(data.get("agent_id")) or is_native_child(
        conversation=data.get("conversationId"), root=data.get("rootConversationId")
    )
    probe = (
        event == "PostToolUse"
        and not actor.steerable
        and actor.provider != "shell"
        and not helper
    )
    with open_db(cfg, ws, write=False) as conn:
        ws_settings = effective_settings(conn)
        if not ws_settings["enabled"]:
            return came
        shadow = _shadow_status(conn, actor) if probe and target_ws == ws else ""
    target_settings = ws_settings
    if target_ws != ws:
        with open_db(cfg, target_ws, write=False) as target_conn:
            target_settings = effective_settings(target_conn)
            if not target_settings["enabled"]:
                return ""
            if probe:
                shadow = _shadow_status(target_conn, actor)

    if event == "SessionStart":
        from harness_core import watchdog as watchdog_mod
        from harness_core import workspace_policy

        if not data.get("agent_id"):
            watchdog_mod.record_observation(cfg, ws, actor, kind="start")
        with workspace_policy.command_scope(shape_only=True, report_warnings=False):
            try:
                warning = workspace_policy.validate(ws)
            except HarnessError as exc:
                return "\n".join(filter(None, (came, _policy_warning(str(exc)))))
            brief_text, found = build_brief(
                cfg,
                ws,
                self_thread=actor.thread_id,
                quiet_if_clean=True,
                use_scratch_cache=True,
                advisory=True,
            )
            if not helper:
                shown(cfg, found)
            return "\n".join(
                filter(
                    None,
                    (came, f"Warning: {warning}" if warning else "", brief_text),
                )
            )

    if event != "PostToolUse":
        return ""

    from harness_core import watchdog as watchdog_mod

    tool_name = str(data.get("tool_name") or "")
    failed = tool_failed(data)

    watchdog_text = watchdog_mod.record_tool_event(
        cfg,
        target_ws,
        actor,
        tool_name=tool_name,
        target=_watchdog_target(target_ws, data, paths_list),
        failed=failed,
        shadow=shadow,
    )

    if failed:
        if defer and watchdog_text:
            _merge_pending_notice(
                _pending_slot(state, actor.thread_id),
                state,
                collision_text="",
                clean_paths=(),
                hit_notices={},
                watchdog_text=watchdog_text,
            )
            return ""
        return watchdog_text

    if not paths_list:
        cmd_text = _shell_command_text(data)
        if cmd_text is None or _READONLY_CMD_RE.match(cmd_text):
            if defer and watchdog_text:
                _merge_pending_notice(
                    _pending_slot(state, actor.thread_id),
                    state,
                    collision_text="",
                    clean_paths=(),
                    hit_notices={},
                    watchdog_text=watchdog_text,
                )
                return ""
            return watchdog_text
        paths_list = _recent_shell_dirty_paths(cfg, ws, actor)
        if not paths_list:
            if defer and watchdog_text:
                _merge_pending_notice(
                    _pending_slot(state, actor.thread_id),
                    state,
                    collision_text="",
                    clean_paths=(),
                    hit_notices={},
                    watchdog_text=watchdog_text,
                )
                return ""
            return watchdog_text
    # Explicit edits already resolved their own workspace before the watchdog.
    # The shell fallback returns only paths relative to ws.
    claimed, collisions = claim_paths(cfg, target_ws, actor, paths_list, source="auto")
    if collisions:
        from harness_core import neighbours

        folder = str(target_ws.resolve())
        held = [(c.thread_id, c.path, c.checkout == folder) for c in collisions]
        news = neighbours.once(cfg.state, actor.thread_id, held, time.time())
        collisions = [c for c in collisions if (c.thread_id, c.path) in news]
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
            watchdog_text=watchdog_text,
        )
        return ""

    parts = [p for p in (collision_text, whisper_text, watchdog_text) if p]
    return "\n\n".join(parts)


def acp_context(
    event: str,
    payload: dict[str, Any],
    state: Path,
    *,
    config: paths.HarnessPaths | None = None,
) -> str:
    """ACP adapter for Antigravity: PostToolUse records claims + AST whispers + watchdog, PreInvocation/SessionStart injects."""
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
        err = payload.get("error")
        if not err and name not in ("write_file", "edit_file", "run_command"):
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
                "error": err,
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
        )
    if event != "PreInvocation":
        return ""
    actor = current_actor(session_id=sid)
    from harness_core.errors import render

    notices: dict[str, None] = {}
    for tid in sorted(actor_ids(actor)):
        try:
            notices.update(
                dict.fromkeys(_drain_pending_notice(_pending_slot(state, tid)))
            )
        except (OSError, HarnessError) as exc:
            print("warning radar notice " + render(exc), file=sys.stderr)
    return "\n\n".join(notices)


def _is_ours(importer: str | None, _name: str, _wanted: object) -> bool:
    return bool(importer) and importer.startswith("harness_core")


@contextmanager
def _loading_late() -> Generator[None]:
    """In here each of our modules is loaded when something in it is used, and not when another one names it at its top.

    A hook is a new process that somebody waits for, and it needs a small part of what our modules name.
    """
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
    """The start of a session is ended after `START_S`. Without an answer from Git before that, it says the rest."""
    if event != "SessionStart":
        yield
        return
    from harness_core.leak import repository

    with repository.within(START_S / 2):
        yield


def _finish_installation() -> None:
    """An installer that ended too early has left out what belongs to the harness. Nobody waits for it here."""
    from harness_core import installation

    with suppress(Exception):
        installation.finish(paths.resolve())


def hook() -> None:
    """Advisory-only hook entrypoint invoked by Claude, Codex, and Antigravity."""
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
    ):
        # Never break or block an agent turn if radar state is unreadable.
        message = ""
    if message or acp:
        inbox.emit("radar", data, inbox.context(event, acp, message))
