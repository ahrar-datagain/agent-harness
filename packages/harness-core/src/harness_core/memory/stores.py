"""Which folders hold a workspace's notes, where the harness keeps its own files for them, and who may read them.

Project notes live where Claude Code puts them: ``~/.claude/projects/<name>/memory``, where ``<name>`` is the
checkout's path with every character outside ``A-Za-z0-9`` turned into ``-``. A linked git worktree shares the
main checkout's folder, and a container of repositories has one folder of its own plus one per repository, so one
workspace can have several stores. Machine-wide notes are the harness's own, under its state directory.

Each store has the rules of its own checkout (`Store.rules`), wherever it is asked for: a container's policy file rules
all its repositories, and without one each repository's own file does. Where no table names readers,
`policy.DEFAULT_PROJECT_READERS` does. The rules of another project cannot be found from its notes folder, so only a
Claude session, whose program keeps those folders, and a person at a terminal get to them (`policy.KEEPERS`).

The reader rule is a default, not a boundary: the caller is known only by its environment, and every agent runs
as the same OS user, so any of them can read the files directly.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, cast

from harness_core import actor, paths, radar
from harness_core.errors import HarnessError
from harness_core.memory import policy as policies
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
    rules: MemoryPolicy = field(default_factory=MemoryPolicy)
    """The ``[memory]`` table that holds for these notes."""
    foreign: bool = False
    """Another project's folder. What its workspace allows is not known here."""

    @property
    def id(self) -> str:
        return hashlib.sha256(os.fsencode(self.real)).hexdigest()[:20]


def folder_name(checkout: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9]", "-", str(checkout))
    if len(name) > MAX_FOLDER_NAME:
        raise HarnessError("memory_project_unresolved", detail={"reason": "long_path"})
    return name


def _store(
    scope: str,
    folder: Path,
    source: str,
    checkout: Path | None = None,
    rules: MemoryPolicy | None = None,
) -> Store:
    linked = folder.is_symlink()
    try:
        real = folder.resolve(strict=True)
        info = real.stat()
        present = stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
    except OSError:
        real, present = Path(os.path.abspath(folder)), False
    rules = rules or MemoryPolicy()
    return Store(scope, folder, real, source, linked, present, checkout, rules)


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
    """The workspace's project stores, first match first, and value-free warnings about what was skipped. ``policy`` is
    the workspace's own. A repository in it that has another one is given that."""
    environ = os.environ if env is None else env
    if explicit is not None:
        return _named(config, workspace, policy, explicit, environ)
    if policy.dir:
        chosen = _expand(policy.dir, config.home)
        assert chosen is not None  # the policy validator accepts only these two forms
        return [_store("project", chosen, "policy", rules=policy)], []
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
        try:
            rules = policy if checkout == canonical else policies.load(checkout)
        except HarnessError as exc:
            # Closed until it is corrected. Which repository it is, is said.
            where = {**exc.detail, "repository": checkout.name}
            raise HarnessError(exc.code, detail=where) from None
        moved = _relocated(checkout, claude, config.home, warnings)
        if chosen := _expand(rules.dir, config.home):
            store = _store("project", chosen, "policy", checkout, rules)
        elif moved is not None:
            store = _store("project", moved, "claude_settings", checkout, rules)
        else:
            name = (
                paths.safe_name(fixed, what="project")
                if fixed
                else folder_name(checkout)
            )
            folder = claude / "projects" / name / "memory"
            store = _store("project", folder, "derived", checkout, rules)
        found.setdefault(store.real, store)
    return list(found.values()), list(dict.fromkeys(warnings))


def _named(
    config: paths.HarnessPaths,
    workspace: Path,
    policy: MemoryPolicy,
    folder: Path,
    env: Mapping[str, str],
) -> tuple[list[Store], list[str]]:
    """The store in a folder the caller named, under the rules it has when it is found without its name."""
    named = _store("project", folder, "flag", rules=policy)
    if named.real.name != "memory" or named.real.parent.parent.name != "projects":
        return [named], []
    own, warnings = project_stores(config, workspace, policy, env=env)
    for store in own:
        if store.real == named.real:
            return [replace(store, folder=folder, linked=named.linked)], warnings
    others = {store.real for store in all_project_stores(config, env)}
    return [replace(named, foreign=named.real in others)], warnings


def all_project_stores(
    config: paths.HarnessPaths,
    env: Mapping[str, str] | None = None,
    *,
    own: Sequence[Store] = (),
) -> list[Store]:
    """Every project folder Claude Code keeps on this machine, for maintenance across projects. ``own`` are the stores
    of this workspace, which keep their rules."""
    environ = os.environ if env is None else env
    root = (
        Path(environ.get("CLAUDE_CONFIG_DIR") or config.home / ".claude") / "projects"
    )
    try:
        names = sorted(entry.name for entry in os.scandir(root))
    except OSError:
        return []
    found = {store.real: store for store in own}
    for name in names:
        store = _store("project", root / name / "memory", "derived")
        if store.present:
            found.setdefault(store.real, replace(store, foreign=True))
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


def machine_store(
    config: paths.HarnessPaths, policy: MemoryPolicy | None = None
) -> Store:
    """The machine-wide notes, with the limits of the workspace they are asked for in."""
    folder = config.memory_dir / "machine" / "notes"
    return _store("machine", folder, "machine", rules=policy)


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
    """Who asks, as far as the environment says: claude, codex, antigravity, t3, agent, or shell for a person.

    A person is only who shows no sign of an agent at all. Where signs of two are there, one started the other and nobody
    knows which of them asks: it is the one that is not Claude, and with two such ones an agent without a name."""
    signs = actor.agents(env)
    if not signs:
        return "shell"
    others = signs - {"claude"}
    if not others:
        return "claude"
    return next(iter(others)) if len(others) == 1 else "agent"


def readers(store: Store) -> tuple[str, ...]:
    return policies.KEEPERS if store.foreign else store.rules.project_readers


def may_read(store: Store, provider: str) -> bool:
    if store.scope == "machine":
        return True  # screened with the private list each time instead
    allowed = readers(store)
    return "any" in allowed or provider in allowed
