"""Whose a folder of notes is, and who gets what is in it.

Claude Code keeps a project's notes in ``<its folder>/projects/<name>/memory``. ``<name>`` is the path of the checkout with
every character outside ``A-Za-z0-9`` turned into ``-``. A linked git worktree shares the main checkout's folder. A folder
of repositories has notes of its own plus those of each repository, so one workspace can have several stores. Machine-wide
notes are the harness's own, under its state directory.

So the name says whose a folder is, and nothing else does. `owners` goes the way back, from a name to every folder on this
machine that it can stand for. That is one, except where two paths differ only in a sign: ``app-x`` and ``app/x``. Then the
notes are both projects', and who gets them must be allowed by both. A store gets its rules this way before anything in it
is read, whoever asks and from wherever.

What cannot be placed like this is given to nobody, and said by name (`UNCLEAR`). "Nobody else has this name" is a finding
like any other: where a folder on the way cannot be listed, nobody knows it.

A project's own rules are its ``[memory]`` table: the one of the folder around the repositories holds for all of them, and
without one each repository's own. No command looks into the notes of a project outside its workspace. Somebody can still
name a file there (`holding`). Then these are only for a Claude session, whose program keeps those folders, and for a person
at a terminal (`policy.KEEPERS`), and only as far as that project's own rules allow it.

The reader rule is a default, not a boundary: the caller is known only by its environment, and every agent runs
as the same OS user, so any of them can read the files directly.
"""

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
"""Claude Code shortens longer names in a way this module does not reproduce, so it refuses them."""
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
"""Why nobody can say whose notes a folder holds, or read them. Each of these is refused for every caller."""
_UNSAFE: Final = {
    "symlink": "link",
    "owner": "owner",
    "not_dir": "not_folder",
    "EACCES": "closed",
}


@dataclass(frozen=True)
class Origin:
    """The machine that keeps the machine-wide notes of all, as far as this one has heard from it."""

    name: str
    at: float
    """When it has said last which notes hold. 0: never."""
    why: str = ""
    """Why it has said nothing since."""
    vouched: frozenset[tuple[str, str]] = frozenset()
    """The notes that it has screened, each with the number of its text. No other file in the copy is given."""

    @property
    def behind(self) -> str:
        """What has to be known of a copy when that machine could not be asked. Empty where all is well."""
        if not self.why:
            return ""
        from harness_core import neighbours

        known = f"for {neighbours.since(time.time() - self.at)}" if self.at else "ever"
        return (
            f"{self.name} keeps the notes of all machines, and has given none {known}: {self.why}. What it has said since is"
            " not in this answer"
        )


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
    doubt: Path | None = None
    """The folder that somebody has to look at, when that is why. Of another project it is what the name of the notes folder
    gives away: neither what is in it, nor where its main checkout is."""
    base: Path | None = None
    """No name on the way from here down to ``folder`` may be a link. Without it only ``folder`` itself may not."""
    origin: Origin | None = None
    """The other machine whose notes these are. What is here is a copy, and nobody changes it here."""
    link: Path | None = None
    """The path that leads to ``folder``, where that is another one after every change."""

    @property
    def path(self) -> Path:
        """Where people find these notes, also tomorrow."""
        return self.link or self.folder

    @property
    def why(self) -> str:
        """Why nobody gets these notes. Empty where it is known whose they are."""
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
    """The checkouts whose notes and rules hold for these, for a linked worktree its main checkout, each with the folder that
    leaves it in doubt. A doubt stays, whoever else leads to the same checkout."""
    out: dict[Path, Path | None] = {}
    for one in checkouts:
        main = radar.canonical_workspace(one)
        out[main] = out.get(main) or workspace_policy.whose_doubt(one)
    return out


class _Owners:
    """The way back from a folder's name. What was listed for one name is kept for the next: one use of this object is
    one look at the machine."""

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
        """Every folder that Claude Code calls by this name, with the checkout whose notes and rules hold for it, for a
        linked worktree its main checkout, and the folder that leaves it in doubt whether these are all."""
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
    """Closed until it is corrected. Which repository of this workspace it is, is said. Of another one only that it is another
    one: its name and its table are nobody's business here."""
    try:
        return policies.load(checkout)
    except HarnessError as exc:
        named = {**exc.detail, "repository": checkout.name}
        raise HarnessError(
            exc.code, detail=named if own else {"repository": "another_project"}
        ) from None


def _place(
    root: Path,
    name: str,
    owners: _Owners,
    checkout: Path | None,
    unclear: str = "",
    doubt: Path | None = None,
) -> Store:
    """The one place that says what a folder is to a caller. ``root`` is the resolved folder of all projects. ``doubt`` is
    what is in doubt about ``checkout`` already: nobody gets its notes, so nobody asks it for its rules, and those of its
    neighbours go on. Rules of another project with the same folder can only take readers away."""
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
        if not doubt and (
            found := workspace_policy.whose_doubt(at) or workspace_policy.doubt(main)
        ):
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


def _inside(workspace: Path) -> list[Path]:
    """The checkouts in a workspace. If nobody can list them, that of the workspace itself is in doubt (`_mains`)."""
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
    """The workspace's project stores: its own first, then one for each repository in it."""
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


def _below(path: Path, top: Path) -> tuple[str, ...] | None:
    """The names from ``top`` down to ``path``, or ``None`` if it is not in there. It goes by what the folders are, not by
    how somebody spells them."""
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
    """The folder of notes that ``file`` lies in, with the rules of whoever owns it. ``None`` if it is in none."""
    root = _projects(config, os.environ if env is None else env)
    names = _below(file, root)
    if names is None or len(names) < 3 or names[1] != "memory":
        return None
    own = project_stores(config, workspace, env=env)
    return next(
        (store for store in own if store.folder == root / names[0] / "memory"), None
    ) or _place(root, names[0], _Owners(), None)


def kept_by_harness(config: paths.HarnessPaths, file: Path) -> bool:
    """Whether a file is one of the harness's own notes: machine-wide, or in the old archive."""
    return _below(file, config.memory_dir) is not None


def beside(store: Store) -> list[Path]:
    """Folders of notes named after a linked worktree of this store's checkout. Claude Code reads and writes the main
    checkout's folder there, so nobody finds what is in these. A worktree is known here until Git forgets it."""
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


def copied(config: paths.HarnessPaths) -> dict[str, Any]:
    """What the other machine has said about the notes of which a copy lies here (`shared_notes`). Nothing, if that cannot
    be read: the next visit writes it anew."""
    with contextlib.suppress(OSError, HarnessError):
        said: object = files.read_state(copy_folder(config).parent / "said.json")
        if isinstance(said, dict):
            return cast(dict[str, Any], said)
    return {}


def copy_folder(config: paths.HarnessPaths) -> Path:
    """Where people find the copy. It is a link to its newest state, each of which is a folder beside it."""
    return config.memory_dir / "machine" / "copy" / "notes"


def _keeper(config: paths.HarnessPaths) -> tuple[str | None, str]:
    """The other machine that is set to keep the notes of all, or why there is none. None for the name if it is this one:
    then its own notes are those of all, and no copy counts. What this needs is loaded only for whoever asks for these notes."""
    from harness_core import machines, neighbours

    try:
        name = machines.keeper(machines.load(config))
    except HarnessError as exc:
        return "", f"host.toml here is wrong ({exc.code})"
    if name and name == neighbours.name_here(config.state):
        return None, ""
    return name, "" if name else "no machine is set any more to keep them"


def copy_store(config: paths.HarnessPaths, policy: MemoryPolicy | None = None) -> Store:
    """The machine-wide notes that another machine keeps for all, as they were at its last whole answer."""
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
    """Where a note's relative file paths are looked for: the workspace and every checkout in it."""
    canonical = radar.canonical_workspace(workspace)
    return list(dict.fromkeys([workspace.resolve(), canonical, *_inside(canonical)]))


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
    """Those of a machine are screened with the private list each time instead."""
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
