"""Which folders hold a workspace's notes, where the harness keeps its own files for them, and who may read them.

Project notes live where Claude Code puts them: ``~/.claude/projects/<name>/memory``, where ``<name>`` is the
checkout's path with every character outside ``A-Za-z0-9`` turned into ``-``. A linked git worktree shares the
main checkout's folder, and a container of repositories has one folder of its own plus one per repository, so one
workspace can have several stores. Machine-wide notes are the harness's own, under its state directory.

The reader rule is a default, not a boundary: the caller is known only by its environment, and every agent runs
as the same OS user, so any of them can read the files directly.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast

from harness_core import actor, paths, radar
from harness_core.errors import HarnessError
from harness_core.memory.policy import MemoryPolicy

MAX_FOLDER_NAME: Final = 200
"""Claude Code shortens longer names in a way this module does not reproduce, so it refuses them."""
_SETTINGS_KEY: Final = "autoMemoryDirectory"


LOCK: Final = "write.lock"
"""The lock, in a store's state folder, that every command which writes in the store holds: `add`, `retire`,
undo and the start map. One at a time per store."""


@dataclass(frozen=True)
class Store:
    scope: str
    """``project`` or ``machine``."""
    folder: Path
    """Where the notes are expected, as resolved. May be a link, and may not exist."""
    real: Path
    """The real directory. Two links to one directory are one store."""
    source: str
    """The rule that resolved it: ``flag``, ``policy``, ``claude_settings``, ``derived`` or ``machine``."""
    linked: bool
    present: bool
    """A real directory owned by this user."""
    checkout: Path | None = None
    """The checkout whose notes these are, when the folder was found through one."""

    @property
    def id(self) -> str:
        return hashlib.sha256(os.fsencode(self.real)).hexdigest()[:20]


def folder_name(checkout: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9]", "-", str(checkout))
    if len(name) > MAX_FOLDER_NAME:
        raise HarnessError("memory_project_unresolved", detail={"reason": "long_path"})
    return name


def _store(
    scope: str, folder: Path, source: str, checkout: Path | None = None
) -> Store:
    linked = folder.is_symlink()
    try:
        real = folder.resolve(strict=True)
        info = real.stat()
        present = stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
    except OSError:
        real, present = Path(os.path.abspath(folder)), False
    return Store(scope, folder, real, source, linked, present, checkout)


def _expand(value: str, home: Path) -> Path | None:
    if value.startswith("~/"):
        return home / value[2:]
    return Path(value) if value.startswith("/") else None


def _relocated(
    checkout: Path, claude: Path, home: Path, warnings: list[str]
) -> Path | None:
    """Claude's own ``autoMemoryDirectory``: the project's local file, then its shared file, then the user's.
    Managed settings are not read."""
    for file in (
        checkout / ".claude" / "settings.local.json",
        checkout / ".claude" / "settings.json",
        claude / "settings.json",
    ):
        try:
            document = cast(object, json.loads(file.read_bytes()))
        except FileNotFoundError:
            continue
        except OSError, ValueError:
            warnings.append("claude_settings_unreadable")
            continue
        if not isinstance(document, dict) or _SETTINGS_KEY not in document:
            continue
        value = cast(dict[str, Any], document)[_SETTINGS_KEY]
        target = _expand(value, home) if isinstance(value, str) else None
        if target is None:
            warnings.append("claude_settings_dir_invalid")
            continue
        return target
    return None


def project_stores(
    config: paths.HarnessPaths,
    workspace: Path,
    policy: MemoryPolicy,
    *,
    explicit: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[list[Store], list[str]]:
    """The workspace's project stores, first match first, and value-free warnings about what was skipped."""
    environ = os.environ if env is None else env
    if explicit is not None:
        return [_store("project", explicit, "flag")], []
    if policy.dir:
        chosen = _expand(policy.dir, config.home)
        assert chosen is not None  # the policy validator accepts only these two forms
        return [_store("project", chosen, "policy")], []
    claude = Path(environ.get("CLAUDE_CONFIG_DIR") or config.home / ".claude")
    if not claude.is_absolute():
        raise HarnessError("memory_claude_config_dir_relative")
    fixed = environ.get("CLAUDE_CODE_PROJECT_DIR_NAME", "")
    canonical = radar.canonical_workspace(workspace)
    checkouts = dict.fromkeys(
        [canonical, *map(radar.canonical_workspace, radar.discover_repos(canonical))]
    )
    warnings: list[str] = []
    found: dict[Path, Store] = {}
    for checkout in checkouts:
        moved = _relocated(checkout, claude, config.home, warnings)
        if moved is not None:
            store = _store("project", moved, "claude_settings", checkout)
        else:
            name = (
                paths.safe_name(fixed, what="project")
                if fixed
                else folder_name(checkout)
            )
            store = _store(
                "project", claude / "projects" / name / "memory", "derived", checkout
            )
        found.setdefault(store.real, store)
    return list(found.values()), list(dict.fromkeys(warnings))


def all_project_stores(
    config: paths.HarnessPaths, env: Mapping[str, str] | None = None
) -> list[Store]:
    """Every project folder Claude Code keeps on this machine, for maintenance across projects."""
    environ = os.environ if env is None else env
    root = (
        Path(environ.get("CLAUDE_CONFIG_DIR") or config.home / ".claude") / "projects"
    )
    try:
        names = sorted(entry.name for entry in os.scandir(root))
    except OSError:
        return []
    found: dict[Path, Store] = {}
    for name in names:
        store = _store("project", root / name / "memory", "derived")
        if store.present:
            found.setdefault(store.real, store)
    return list(found.values())


def writing_store(found: Sequence[Store], cwd: Path) -> Store:
    """Where a new project note goes: the store of the checkout the caller stands in, which is the one a Claude
    session started there would use; otherwise the workspace's own, the first. ``found`` is what `project_stores`
    returned, which is never empty."""
    start = cwd.resolve()
    inside = next((p for p in (start, *start.parents) if (p / ".git").exists()), None)
    if inside is not None:
        home = radar.canonical_workspace(inside)
        for store in found:
            if store.checkout == home:
                return store
    return found[0]


def machine_store(config: paths.HarnessPaths) -> Store:
    return _store("machine", config.memory_dir / "machine" / "notes", "machine")


def state_dir(config: paths.HarnessPaths, store: Store) -> Path:
    """The harness's own private folder for one store: its cache now, its lock and map history later."""
    return config.ensure_state_dir(config.memory_dir / "stores" / store.id)


def roots(workspace: Path) -> list[Path]:
    """Where a note's relative file paths are looked for: the workspace and every checkout in it."""
    canonical = radar.canonical_workspace(workspace)
    return list(
        dict.fromkeys(
            [workspace.resolve(), canonical, *radar.discover_repos(canonical)]
        )
    )


def caller(env: Mapping[str, str] | None = None) -> str:
    """The provider asking, as far as its environment says: claude, codex, antigravity, t3, agent or shell."""
    return actor.current_actor(env).provider


def may_read(policy: MemoryPolicy, provider: str) -> bool:
    return "any" in policy.project_readers or provider in policy.project_readers
