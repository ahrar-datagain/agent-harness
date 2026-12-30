import contextlib
import json
import os
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, cast

from harness_core import actor, files, paths, radar, workspace_policy
from harness_core.errors import HarnessError
from harness_core.memory import policy as policies
from harness_core.memory.policy import MemoryPolicy

MAX_FOLDER_NAME: Final = 200
UNCLEAR: Final = {
    "link": "the folder, or one above it, is a link",
    "owner": "the folder belongs to another user of this machine",
    "not_folder": "there is something else in place of the folder",
    "closed": "this user has no right to open the folder",
    "moved": "a setting of Claude Code keeps this project's notes in another folder (autoMemoryDirectory)",
    "unknown": "{} cannot be read, or its .git does not lead to a checkout that is there, so somebody else's rules may hold: "
    "open, repair or remove that folder, and the notes are there again",
    "another": "{} is another project with the same notes folder, and nobody can say which rules it has: harness memory status "
    "there names the folder to open, repair or remove",
    "renamed": "this session's notes have a folder name of its own choice (CLAUDE_CODE_PROJECT_DIR_NAME)",
}
_UNSAFE: Final = {
    "symlink": "link",
    "owner": "owner",
    "not_dir": "not_folder",
    "EACCES": "closed",
}


@dataclass(frozen=True)
class Origin:
    name: str
    at: float
    why: str = ""
    vouched: frozenset[tuple[str, str]] = frozenset()

    @property
    def behind(self) -> str:
        if not self.why:
            return ""
        from harness_core import neighbours

        known = f"for {neighbours.since(time.time() - self.at)}" if self.at else "ever"
        return f"{self.name} keeps the notes of all machines, and has given none {known}: {self.why}. What it has said since is not in this answer"


@dataclass(frozen=True)
class Store:
    scope: str
    folder: Path
    present: bool
    checkout: Path | None = None
    rules: MemoryPolicy = field(default_factory=MemoryPolicy)
    foreign: bool = False
    unclear: str = ""
    doubt: Path | None = None
    base: Path | None = None
    origin: Origin | None = None
    link: Path | None = None

    @property
    def path(self) -> Path:
        return self.link or self.folder

    @property
    def why(self) -> str:
        if not self.unclear:
            return ""
        at = workspace_policy.shown(self.doubt) if self.doubt else ""
        return UNCLEAR[self.unclear].format(at)


def _dashed(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", text)


def folder_name(checkout: Path) -> str:
    name = _dashed(str(checkout))
    if len(name) > MAX_FOLDER_NAME:
        raise HarnessError("memory_project_unresolved", detail={"reason": "long_path"})
    return name


def _mains(checkouts: Iterable[Path]) -> dict[Path, Path | None]:
    out: dict[Path, Path | None] = {}
    for one in checkouts:
        main = radar.canonical_workspace(one)
        out[main] = out.get(main) or workspace_policy.whose_doubt(one)
    return out


class _Owners:
    def __init__(self) -> None:
        self._inside: dict[Path, list[tuple[str, str]]] = {}
        self._closed: set[Path] = set()

    def _folders(self, where: Path) -> list[tuple[str, str]]:
        if where not in self._inside:
            try:
                names = [entry.name for entry in radar.folders_in(where)]
            except FileNotFoundError, NotADirectoryError:
                names = []
            except OSError:
                names = []
                self._closed.add(where)
            self._inside[where] = [(name, "-" + _dashed(name)) for name in names]
        return self._inside[where]

    def of(self, name: str) -> tuple[list[tuple[Path, Path]], Path | None]:
        found: list[Path] = []
        closed: list[Path] = []
        pending = [(Path("/"), name)]
        while pending:
            where, rest = pending.pop()
            for entry, part in self._folders(where):
                if rest == part:
                    found.append(where / entry)
                elif rest.startswith(part + "-"):
                    pending.append((where / entry, rest[len(part) :]))
            if where in self._closed:
                closed.append(where)
        named = [(radar.canonical_workspace(one), one) for one in found]
        return sorted(named), closed[0] if closed else None


def _both(one: tuple[str, ...], other: tuple[str, ...]) -> tuple[str, ...]:
    if "any" in one:
        return other
    return one if "any" in other else tuple(name for name in one if name in other)


def _rules(checkout: Path, *, own: bool) -> MemoryPolicy:
    try:
        return policies.load(checkout)
    except HarnessError as exc:
        named = {**exc.detail, "repository": checkout.name}
        raise HarnessError(exc.code, detail=named if own else {"repository": "another_project"}) from None


def _place(
    root: Path,
    name: str,
    owners: _Owners,
    checkout: Path | None,
    unclear: str = "",
    doubt: Path | None = None,
) -> Store:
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
    named, closed = owners.of(name)
    mains = [main for main, _ in named]
    known = list(dict.fromkeys([checkout, *mains] if checkout else mains))
    asked = [path for path in known if path != doubt]
    rules = [_rules(path, own=path == checkout) for path in asked] or [MemoryPolicy()]
    doubt = doubt or closed or (checkout and workspace_policy.doubt(checkout))
    kind = "unknown"
    for main, at in named:
        if not doubt and (found := workspace_policy.whose_doubt(at) or workspace_policy.doubt(main)):
            given_away = main == checkout or found in (at, *at.parents)
            doubt, kind = (found, "unknown") if given_away else (at, "another")
    if unclear:
        doubt = None
    elif doubt:
        unclear = kind
    readers = rules[0].project_readers
    for more in rules[1:]:
        readers = _both(readers, more.project_readers)
    return Store(
        "project",
        folder,
        present and not unclear,
        checkout,
        replace(rules[0], project_readers=readers),
        foreign=checkout is None,
        unclear=unclear,
        doubt=doubt,
        base=root,
    )


def _projects(config: paths.HarnessPaths, env: Mapping[str, str]) -> Path:
    claude = Path(env.get("CLAUDE_CONFIG_DIR") or config.home / ".claude")
    if not claude.is_absolute():
        raise HarnessError("memory_claude_config_dir_relative")
    return (claude / "projects").resolve()


def _moved(checkout: Path, claude: Path) -> bool:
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


def _inside(workspace: Path) -> list[Path]:
    with contextlib.suppress(workspace_policy.InDoubt):
        return radar.discover_repos(workspace)
    return []


@radar.one_look()
def project_stores(
    config: paths.HarnessPaths,
    workspace: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> list[Store]:
    environ = os.environ if env is None else env
    root = _projects(config, environ)
    renamed = "renamed" if environ.get("CLAUDE_CODE_PROJECT_DIR_NAME") else ""
    canonical = radar.canonical_workspace(workspace)
    checkouts = _mains([workspace.resolve(), *_inside(canonical)])
    owners = _Owners()
    return [
        _place(
            root,
            folder_name(checkout),
            owners,
            checkout,
            renamed or ("moved" if _moved(checkout, root.parent) else ""),
            doubt,
        )
        for checkout, doubt in checkouts.items()
    ]


def writing_store(found: Sequence[Store], cwd: Path) -> Store:
    start = cwd.resolve()
    inside = next((p for p in (start, *start.parents) if (p / ".git").exists()), None)
    if inside is not None:
        home = radar.canonical_workspace(inside)
        for store in found:
            if store.checkout == home:
                return store
    return found[0]


def _below(path: Path, top: Path) -> tuple[str, ...] | None:
    try:
        wanted = os.stat(top)
    except OSError:
        return None
    for above in path.parents:
        with contextlib.suppress(OSError):
            if os.path.samestat(os.stat(above), wanted):
                return path.relative_to(above).parts
    return None


def holding(
    config: paths.HarnessPaths,
    workspace: Path,
    file: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Store | None:
    root = _projects(config, os.environ if env is None else env)
    names = _below(file, root)
    if names is None or len(names) < 3 or names[1] != "memory":
        return None
    own = project_stores(config, workspace, env=env)
    return next((store for store in own if store.folder == root / names[0] / "memory"), None) or _place(root, names[0], _Owners(), None)


def kept_by_harness(config: paths.HarnessPaths, file: Path) -> bool:
    return _below(file, config.memory_dir) is not None


def beside(store: Store) -> list[Path]:
    if store.checkout is None or store.base is None:
        return []
    found: list[Path] = []
    for known in sorted((store.checkout / ".git" / "worktrees").glob("*/gitdir")):
        with contextlib.suppress(OSError, ValueError, HarnessError):
            tree = Path(known.read_text().strip()).parent
            folder = store.base / folder_name(tree) / "memory"
            if folder != store.folder and folder.is_dir() and not folder.is_symlink():
                found.append(folder)
    return found


def machine_store(config: paths.HarnessPaths, policy: MemoryPolicy | None = None) -> Store:
    folder = config.memory_dir / "machine" / "notes"
    with files.open_dir_below(folder, base=config.state) as opened:
        return Store(
            "machine",
            folder,
            opened is not None,
            rules=policy or MemoryPolicy(),
            base=config.state,
        )


def copied(config: paths.HarnessPaths) -> dict[str, Any]:
    with contextlib.suppress(OSError, HarnessError):
        said: object = files.read_state(copy_folder(config).parent / "said.json")
        if isinstance(said, dict):
            return cast(dict[str, Any], said)
    return {}


def copy_folder(config: paths.HarnessPaths) -> Path:
    return config.memory_dir / "machine" / "copy" / "notes"


def _keeper(config: paths.HarnessPaths) -> tuple[str | None, str]:
    from harness_core import machines, neighbours

    try:
        name = machines.keeper(machines.load(config))
    except HarnessError as exc:
        return "", f"host.toml here is wrong ({exc.code})"
    if name and name == neighbours.name_here(config.state):
        return None, ""
    return name, "" if name else "no machine is set any more to keep them"


def copy_store(config: paths.HarnessPaths, policy: MemoryPolicy | None = None) -> Store:
    said, link = copied(config), copy_folder(config)
    name, why = _keeper(config)
    from_, at = str(said.get("from", "")), said.get("at", 0)
    store = Store("machine", link, False, rules=policy or MemoryPolicy())
    store = replace(store, base=config.state, link=link)
    if name is None or not (at or name):
        return store
    if not at:
        why = str(said.get("why", "")) or "it has not been asked yet"
        return replace(store, origin=Origin(name, 0, why))
    if name and name != from_:
        why = f"now {name} is set to keep them, and has not answered yet"
    vouched = frozenset((str(rel), str(sha)) for rel, sha, *_ in said["notes"])
    origin = Origin(from_, at, why or str(said.get("why", "")), vouched)
    folder = link.parent / str(said["in"])
    with files.open_dir_below(folder, base=config.state) as opened:
        return replace(store, folder=folder, present=opened is not None, origin=origin)


def roots(workspace: Path) -> list[Path]:
    canonical = radar.canonical_workspace(workspace)
    return list(dict.fromkeys([workspace.resolve(), canonical, *_inside(canonical)]))


def caller(env: Mapping[str, str] | None = None) -> str:
    signs = actor.agents(env)
    if not signs:
        return "shell"
    others = signs - {"claude"}
    if not others:
        return "claude"
    return next(iter(others)) if len(others) == 1 else "agent"


def usable(store: Store) -> None:
    if store.unclear:
        raise HarnessError("memory_store_unclear", detail={"reason": store.unclear})
    if not store.present:
        raise HarnessError("memory_store_missing")


def readers(store: Store) -> tuple[str, ...]:
    if store.unclear:
        return ()
    allowed = store.rules.project_readers
    return _both(policies.KEEPERS, allowed) if store.foreign else allowed


def may_read(store: Store, provider: str) -> bool:
    if store.scope == "machine":
        return True
    allowed = readers(store)
    return "any" in allowed or provider in allowed


def given(config: paths.HarnessPaths, workspace: Path, provider: str) -> list[Store]:
    found = [
        *project_stores(config, workspace),
        machine_store(config),
        copy_store(config),
    ]
    return [s for s in found if s.present and may_read(s, provider)]
