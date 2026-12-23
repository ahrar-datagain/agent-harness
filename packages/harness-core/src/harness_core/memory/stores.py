"""Whose a folder of notes is, who gets what is in it, and where the harness keeps its own files for it.

Claude Code keeps a project's notes in ``<its folder>/projects/<name>/memory``. ``<name>`` is the path of the checkout with
every character outside ``A-Za-z0-9`` turned into ``-``. A linked git worktree shares the main checkout's folder. A folder
of repositories has notes of its own plus those of each repository, so one workspace can have several stores. Machine-wide
notes are the harness's own, under its state directory.

So the name says whose a folder is, and nothing else does. `owners` goes the way back, from a name to every folder on this
machine that it can stand for. That is one, except where two paths differ only in a sign: ``app-x`` and ``app/x``. Then the
notes are both projects', and who gets them must be allowed by both. A store gets its rules this way before anything in it
is read, whoever asks and from wherever.

What cannot be placed like this is given to nobody, and said by name (`UNCLEAR`).

A project's own rules are its ``[memory]`` table: the one of the folder around the repositories holds for all of them, and
without one each repository's own. Another project's notes are only for a Claude session, whose program keeps those folders,
and for a person at a terminal (`policy.KEEPERS`), and only as far as that project's own rules allow it.

The reader rule is a default, not a boundary: the caller is known only by its environment, and every agent runs
as the same OS user, so any of them can read the files directly.
"""

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, cast

from harness_core import actor, files, paths, radar
from harness_core.errors import HarnessError
from harness_core.memory import policy as policies
from harness_core.memory.policy import MemoryPolicy

MAX_FOLDER_NAME: Final = 200
"""Claude Code shortens longer names in a way this module does not reproduce, so it refuses them."""
LOCK: Final = "write.lock"
"""The lock, in a store's state folder, that every command which writes for the store holds. One at a time per store."""
UNCLEAR: Final = {
    "link": "the folder, or one above it, is a link",
    "owner": "the folder belongs to another user of this machine",
    "not_folder": "there is something else in place of the folder",
    "closed": "this user has no right to open the folder",
    "moved": "a setting of Claude Code keeps this project's notes in another folder (autoMemoryDirectory)",
    "renamed": "this session's notes have a folder name of its own choice (CLAUDE_CODE_PROJECT_DIR_NAME)",
}
"""Why nobody can say whose notes a folder holds, or read them. Each of these is refused for every caller."""
_UNSAFE: Final = {
    "symlink": "link",
    "owner": "owner",
    "not_dir": "not_folder",
    "EACCES": "closed",
}


@dataclass(frozen=True)
class Store:
    scope: str
    """``project`` or ``machine``."""
    folder: Path
    """Where the notes are."""
    present: bool
    checkout: Path | None = None
    """The checkout of this workspace whose notes these are."""
    rules: MemoryPolicy = field(default_factory=MemoryPolicy)
    """The ``[memory]`` table that holds for these notes."""
    foreign: bool = False
    """Another project's."""
    unclear: str = ""
    """A key of `UNCLEAR`: nobody gets these notes."""
    base: Path | None = None
    """No name on the way from here down to ``folder`` may be a link. Without it only ``folder`` itself may not."""

    @property
    def id(self) -> str:
        return hashlib.sha256(os.fsencode(self.folder)).hexdigest()[:20]


def _dashed(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", text)


def folder_name(checkout: Path) -> str:
    name = _dashed(str(checkout))
    if len(name) > MAX_FOLDER_NAME:
        raise HarnessError("memory_project_unresolved", detail={"reason": "long_path"})
    return name


class _Owners:
    """The way back from a folder's name. What was listed for one name is kept for the next: one use of this object is
    one look at the machine."""

    def __init__(self) -> None:
        self._inside: dict[Path, list[tuple[str, str]]] = {}

    def _folders(self, where: Path) -> list[tuple[str, str]]:
        if where not in self._inside:
            try:
                with os.scandir(where) as listing:
                    names = [e.name for e in listing if e.is_dir(follow_symlinks=False)]
            except OSError:
                names = []  # whoever cannot be listed by this user has no session of this user
            self._inside[where] = [(name, "-" + _dashed(name)) for name in names]
        return self._inside[where]

    def of(self, name: str) -> list[Path]:
        """Every main checkout, or folder outside git, that Claude Code calls by this name."""
        found: list[Path] = []
        pending = [(Path("/"), name)]
        while pending:
            where, rest = pending.pop()
            for entry, part in self._folders(where):
                if rest == part:
                    found.append(where / entry)
                elif rest.startswith(part + "-"):
                    pending.append((where / entry, rest[len(part) :]))
        return sorted(p for p in found if radar.canonical_workspace(p) == p)


def _both(one: tuple[str, ...], other: tuple[str, ...]) -> tuple[str, ...]:
    if "any" in one:
        return other
    return one if "any" in other else tuple(name for name in one if name in other)


def _rules(checkout: Path) -> MemoryPolicy:
    try:
        return policies.load(checkout)
    except HarnessError as exc:
        # Closed until it is corrected. Which repository it is, is said.
        where = {**exc.detail, "repository": checkout.name}
        raise HarnessError(exc.code, detail=where) from None


def _place(
    root: Path, name: str, owners: _Owners, checkout: Path | None, unclear: str = ""
) -> Store:
    """The one place that says what a folder is to a caller. ``root`` is the resolved folder of all projects."""
    folder = root / name / "memory"
    present = False
    if not unclear:
        try:
            with files.open_dir_below(folder, base=root) as opened:
                present = opened is not None
        except HarnessError as exc:
            why = exc.detail.get("reason") or exc.detail.get("errno")
            unclear = _UNSAFE.get(str(why), "")
            if not unclear:
                raise
    # This checkout's rules first. Those of another project with the same folder can only take readers away.
    known = [checkout] if checkout else []
    known += [path for path in owners.of(name) if path != checkout]
    rules = [_rules(path) for path in known] or [MemoryPolicy()]
    readers = rules[0].project_readers
    for more in rules[1:]:
        readers = _both(readers, more.project_readers)
    return Store(
        "project",
        folder,
        present,
        checkout,
        replace(
            rules[0],
            project_readers=readers,
            generated_map=all(more.generated_map for more in rules),
        ),
        foreign=checkout is None,
        unclear=unclear,
        base=root,
    )


def _projects(config: paths.HarnessPaths, env: Mapping[str, str]) -> Path:
    claude = Path(env.get("CLAUDE_CONFIG_DIR") or config.home / ".claude")
    if not claude.is_absolute():
        raise HarnessError("memory_claude_config_dir_relative")
    return (claude / "projects").resolve()


def _moved(checkout: Path, claude: Path) -> bool:
    """Whether Claude Code was told to keep this project's notes elsewhere. Managed settings are not read."""
    for file in (
        checkout / ".claude" / "settings.local.json",
        checkout / ".claude" / "settings.json",
        claude / "settings.json",
    ):
        try:
            document = cast(object, json.loads(file.read_bytes()))
        except OSError, ValueError:
            continue
        if isinstance(document, dict) and "autoMemoryDirectory" in document:
            return True
    return False


def project_stores(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> list[Store]:
    """The workspace's project stores: its own first, then one for each repository in it."""
    environ = os.environ if env is None else env
    root = _projects(config, environ)
    renamed = "renamed" if environ.get("CLAUDE_CODE_PROJECT_DIR_NAME") else ""
    canonical = radar.canonical_workspace(workspace)
    checkouts = dict.fromkeys(
        [canonical, *map(radar.canonical_workspace, radar.discover_repos(canonical))]
    )
    owners = _Owners()
    return [
        _place(
            root,
            folder_name(checkout),
            owners,
            checkout,
            renamed or ("moved" if _moved(checkout, root.parent) else ""),
        )
        for checkout in checkouts
    ]


def all_project_stores(
    config: paths.HarnessPaths,
    env: Mapping[str, str] | None = None,
    *,
    own: Sequence[Store] = (),
) -> list[Store]:
    """Every project folder Claude Code keeps on this machine, for maintenance across projects: ``own``, the stores of
    this workspace, and then the others that have notes."""
    root = _projects(config, os.environ if env is None else env)
    try:
        with os.scandir(root) as listing:
            names = sorted(e.name for e in listing if e.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        names = []
    mine = {store.folder for store in own}
    owners = _Owners()
    others = [
        _place(root, name, owners, None)
        for name in names
        if root / name / "memory" not in mine
    ]
    return [*own, *(store for store in others if store.present or store.unclear)]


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
    with files.open_dir_below(folder, base=config.state) as opened:
        return Store(
            "machine",
            folder,
            opened is not None,
            rules=policy or MemoryPolicy(),
            base=config.state,
        )


def state_dir(config: paths.HarnessPaths, store: Store) -> Path:
    """The harness's own private folder for one store."""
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


def usable(store: Store) -> None:
    """Refuse a store with nothing to read or write in it, for a command that is about this one."""
    if store.unclear:
        raise HarnessError("memory_store_unclear", detail={"reason": store.unclear})
    if not store.present:
        raise HarnessError("memory_store_missing")


def readers(store: Store) -> tuple[str, ...]:
    """Who gets this project's notes. Nobody, where nobody can say whose they are."""
    if store.unclear:
        return ()
    allowed = store.rules.project_readers
    return _both(policies.KEEPERS, allowed) if store.foreign else allowed


def may_read(store: Store, provider: str) -> bool:
    if store.scope == "machine":
        return True  # screened with the private list each time instead
    allowed = readers(store)
    return "any" in allowed or provider in allowed
