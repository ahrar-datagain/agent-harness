"""Find workspace policy independently of the current directory and Git target.

Which file holds is a finding, and it can be in doubt: a repository beside this one cannot be read, so nobody knows whether
the folder around has rules for all of them, or a linked worktree does not lead to its main checkout. Then whoever asks for
rules here is refused (`InDoubt`). A command that only shows something says so (`only_shows`), and is warned instead."""

import errno
import json
import os
import stat
import sys
import tomllib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, cast
from urllib.parse import quote

from harness_core.errors import HarnessError

if TYPE_CHECKING:
    from harness_core.t3_runs import ModelAt
    from harness_core.ui_proof import LandingEnvironment

_FILENAME = ".harness.toml"
_ALIASES = {"review": ("review", "consult"), "work": ("colophon", "work", "tickets")}
_LEGACY = {
    "review": ".harness-review.json",
    "work": ".harness-work.json",
    "ui": ".agent-harness/config.toml",
}
TABLES = frozenset(
    {
        "review",
        "consult",
        "work",
        "colophon",
        "tickets",
        "ui",
        "leak",
        "parity",
        "land",
        "verify",
        "memory",
        "moves",
        # Of a command and a reminder that are gone. A project that still has them must not lose all its other settings.
        "candidate",
        "handoff",
        "migrations",
        "neighbours",
        "copies",
        "pull_requests",
        "walks",
        # How a project goes live, and what people do with it every day. Whoever uses one of them checks it.
        "live",
        "ways",
    }
)
# In doubt these have an answer of their own. Private names are checked (`allow_private_names`), and the notes are given to
# nobody (`memory.stores`).
ANSWERED = frozenset({"leak", "memory"})


@dataclass(frozen=True)
class Location:
    roots: tuple[Path, ...]
    path: Path | None
    shadowed: tuple[Path, ...]
    owners: tuple[Path, ...]
    # The folder that leaves it in doubt whether this is what holds.
    doubt: Path | None = None


def shown(folder: Path) -> str:
    """How a sentence names a folder: without a name in it that looks like a secret."""
    from harness_core.memory import sharing

    text = sharing.line(str(folder))
    if text == sharing.NOT_PRINTED:
        text = sharing.line(str(Path(*map(sharing.line, folder.parts))))
    return text


class InDoubt(HarnessError):
    """Nobody can say which rules hold here. ``said`` names the folder: it is printed, never recorded."""

    def __init__(self, folder: Path) -> None:
        self.name = shown(folder)
        known = [folder] if self.name == str(folder) else []
        super().__init__("workspace_policy_unreadable", paths=known)
        self.folder = folder
        self.said = (
            f"{self.name} cannot be read, or its .git does not lead to a checkout that is there, so nobody knows which "
            f"{_FILENAME} holds here. Open, repair or remove that folder, then run the command again."
        )


type Owner = Path | tuple[Path, ...]


@dataclass(frozen=True)
class _Validated:
    warning: str = ""
    deployment_error: HarnessError | None = None
    landing: dict[str, LandingEnvironment] = field(
        default_factory=dict[str, "LandingEnvironment"]
    )


@dataclass
class _Invocation:
    model_reads: dict[tuple[str, str, str], ModelAt | None] = field(
        default_factory=dict[tuple[str, str, str], "ModelAt | None"]
    )
    locations: dict[Path, Location] = field(default_factory=dict[Path, Location])
    present: dict[Path, bool] = field(default_factory=dict[Path, bool])
    documents: dict[Path, dict[str, Any]] = field(
        default_factory=dict[Path, dict[str, Any]]
    )
    warnings: set[str] = field(default_factory=set[str])
    report_warnings: bool = True
    shape_only: bool = False
    shows: bool = False
    validating: set[Owner] = field(default_factory=set[Owner])
    checked: dict[Owner, _Validated | HarnessError] = field(
        default_factory=dict[Owner, _Validated | HarnessError]
    )


_invocation: ContextVar[_Invocation | None] = ContextVar(
    "workspace_policy", default=None
)


@contextmanager
def command_scope(
    *, report_warnings: bool = True, shape_only: bool = False
) -> Generator[None]:
    """Keep nested gate reads consistent. A retry or another caller takes a fresh snapshot."""
    token = _invocation.set(
        _Invocation(report_warnings=report_warnings, shape_only=shape_only)
    )
    try:
        yield
    finally:
        _invocation.reset(token)


@contextmanager
def reader_scope() -> Generator[None]:
    """Share the caller's command, or give a standalone operation its own snapshot."""
    if _invocation.get() is None:
        with command_scope(report_warnings=False):
            yield
    else:
        yield


@contextmanager
def only_shows() -> Generator[None]:
    """Whoever runs in here decides nothing and writes nothing by these rules. In doubt it is warned once and goes on."""
    with reader_scope():
        scope = _invocation.get()
        assert scope is not None
        before, scope.shows = scope.shows, True
        try:
            yield
        finally:
            scope.shows = before


def model_reads() -> dict[tuple[str, str, str], ModelAt | None]:
    """Share current-thread observations only within this command."""
    invocation = _invocation.get()
    return invocation.model_reads if invocation is not None else {}


def _warn(message: str) -> None:
    scope = _invocation.get()
    if scope is not None and scope.report_warnings and message not in scope.warnings:
        scope.warnings.add(message)
        print(f"warning {message}", file=sys.stderr)


def _present(candidate: Path) -> bool:
    scope = _invocation.get()
    if scope is not None and candidate in scope.present:
        return scope.present[candidate]
    try:
        candidate.lstat()
    except FileNotFoundError:
        present = False
    except OSError:
        raise HarnessError(
            "workspace_policy_unreadable", detail={"file": candidate.name}
        ) from None
    else:
        present = True
    if scope is not None:
        scope.present[candidate] = present
    return present


def is_own(entry: os.DirEntry[str] | Path) -> bool:
    """Whether a folder belongs to this user."""
    return entry.stat(follow_symlinks=False).st_uid == os.geteuid()


def _is_there(folder: Path, name: str) -> bool:
    """Whatever it is, also a link to nothing. Where nobody can say, the error names the folder."""
    try:
        os.lstat(folder / name)
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror, str(folder)) from None
    return True


def _repository(folder: Path) -> Path | None:
    """The repository that a folder is, or lies in."""
    return next((p for p in (folder, *folder.parents) if _is_there(p, ".git")), None)


def _leads_on(repo: Path) -> None:
    """Its ``.git`` leads to a checkout that is there."""
    from harness_core import radar

    main = radar.repo_owner(repo)
    if main is None and not _is_there(repo, ".git"):
        return  # It was removed meanwhile.
    if main is None or not (main == repo or (main / ".git").is_dir()):
        raise FileNotFoundError(errno.ENOENT, "no checkout", str(repo))


def _all_lead_on(folder: Path) -> None:
    """So does that of every repository in a plain folder. One that belongs to another user and is closed to this one is no
    checkout of this one, such as the files of a database."""
    for repo, closed in _repositories(folder):
        if closed:
            raise closed
        _leads_on(repo)


def _repositories(folder: Path) -> list[tuple[Path, OSError | None]]:
    from harness_core import radar

    return [
        (Path(entry), error)
        for entry, error in radar.git_children(folder)
        if not isinstance(error, PermissionError) or is_own(entry)
    ]


def _says(folder: Path, owner: Path) -> tuple[bool, Path | None]:
    """What the repositories in a plain folder say to `_roots`, which asks whether it is a task folder: whether one of them
    shows that ``owner`` is whose folder this is, and which of them does not answer."""
    from harness_core import radar

    silent: list[Path] = []
    shows = False
    try:
        inside = _repositories(folder)
    except PermissionError:
        if is_own(folder):
            raise
        inside = []
    for repo, closed in inside:
        main = None if closed else radar.repo_owner(repo)
        # In a task folder a worktree has the name of its main checkout. Any other one says that it is something else.
        linked = main is not None and main != repo and main.name == repo.name
        if main is None or linked and not (main / ".git").is_dir():
            # What leads to something else than a worktree has answered, also if that is gone, such as a copied submodule.
            answers = main is None and not closed and radar.git_folder(repo)
            # It can be removed meanwhile.
            if closed or not answers and _is_there(repo, ".git"):
                silent.append(repo)
        else:
            shows = shows or owner == (main.parent if linked else folder)
    return shows, silent[0] if silent else None


def _unanswered(question: Callable[[], None], folder: Path) -> Path | None:
    """The folder at which a question could not be answered. ``None`` only after all of it was."""
    try:
        question()
    except OSError as exc:
        return Path(exc.filename or folder)
    return None


def whose_doubt(folder: Path) -> Path | None:
    """What leaves it in doubt whose folder this is: the ``.git`` of its repository, or in a plain folder that of a repository
    in it."""

    def question() -> None:
        repo = _repository(folder)
        if repo:
            _leads_on(repo)
        if repo != folder:
            _all_lead_on(folder)

    return _unanswered(question, folder)


def _outermost(folder: Path) -> bool:
    return folder in (Path.home(), Path("/tmp")) or folder.parent == folder


def _rules_doubt(
    start: Path, owners: tuple[Path, ...], asked: list[Path]
) -> Path | None:
    """What leaves it in doubt that these are the owners. The file of the folder around holds for every repository in it, and
    only its repositories show that it is such a folder. So for a repository they are read where that file is there and does
    not hold, and nowhere else. For a plain folder `_roots` has ``asked`` them, up to the folder where it stopped. One that
    is no task folder needs an answer from each of its repositories, unless one shows that this is where the rules are."""

    def has_file(folder: Path) -> bool:
        return any(_is_there(folder, name) for name in (_FILENAME, *_LEGACY.values()))

    def question() -> None:
        if repo := _repository(start):
            _leads_on(repo)
            if len(owners) == 1 and has_file(owners[0].parent):
                _all_lead_on(owners[0].parent)
        known = False
        for folder in asked:
            shows, silent = _says(folder, owners[0])
            known = known or shows
            if silent and not shows and (not known or has_file(folder)):
                raise FileNotFoundError(errno.ENOENT, "no checkout", str(silent))

    return _unanswered(question, start)


def _roots(
    start: Path,
) -> tuple[tuple[Path, ...], tuple[Path, ...], list[Path]]:
    """Return policy owners separately from mirrors that are diagnostic only, and the plain folders that were asked for them."""
    from harness_core import radar

    if start.is_file():
        start = start.parent
    repo = next((p for p in (start, *start.parents) if (p / ".git").exists()), None)
    if repo is not None:
        canonical = radar.canonical_workspace(repo)
        owner = radar.resolve_workspace(canonical)
        mirrors = (repo,) if repo != canonical else ()
        return tuple(dict.fromkeys((owner, canonical))), mirrors, []
    # A plain subdirectory may belong to a linked task folder. Its mirror
    # never becomes authoritative, even if the owner has no policy at all.
    asked: list[Path] = []
    for folder in (start, *start.parents):
        if _outermost(folder):
            break
        asked.append(folder)
        canonical = radar.canonical_workspace(folder)
        if canonical != folder:
            if any(
                radar.canonical_workspace(child).parent != canonical
                for child in radar.discover_repos(folder)
            ):
                raise HarnessError(
                    "workspace_policy_ambiguous", detail={"file": _FILENAME}
                )
            return (canonical,), tuple(dict.fromkeys((folder, start))), asked
        if (
            folder != start
            and _present(folder / _FILENAME)
            and ((folder / "t3.json").is_file() or radar.discover_repos(folder))
        ):
            return (folder,), (start,), asked
    return (start,), (), asked


def _held(root: Path, name: str) -> Path:
    """The settings file that a folder has. T3 puts links to all that a project has into the folder of a thread, beside the
    checkouts of its repositories. If those all come from the project whose own file such a link leads to, it is that file.
    Any other link stays one, and `_opened` refuses it: otherwise a folder could take over what another project allows.
    A checkout can say that it comes from anywhere, so the project has to name it as well."""
    path = root / name
    leads = Path(os.path.realpath(path))
    if leads == path:
        return path
    # Only here. A hook asks for the sensors' settings after every edit, and seldom is there a link.
    from harness_core import parity, radar

    try:
        inside = _repositories(root)
    except OSError:
        return path
    projects: set[Path] = set()
    for repo, closed in inside:
        main = None if closed else radar.repo_owner(repo)
        # In the folder of a thread a checkout has the name of its main one.
        if main is None or main == repo or main.name != repo.name:
            return path
        try:
            parity.checked_checkout(repo, main=main)
        except HarnessError, OSError:
            return path
        projects.add(main.parent)
    ours = len(projects) == 1 and leads == projects.pop() / name
    return leads if ours else path


def shadow_warning(shadowed: tuple[Path, ...]) -> str:
    names = ", ".join(quote(f"{p.parent.name}/{p.name}") for p in shadowed)
    return f"workspace_policy_shadowed file={names} using owning workspace policy"


def _shadowed(chosen: Path | None, candidate: Path) -> bool:
    # T3 can expose the owner's file through a link in its task folder.
    # Compare identity only. Never open a lower-priority file for parsing.
    if not _present(candidate):
        return False
    if chosen is None:
        return True
    try:
        return not candidate.samefile(chosen)
    except OSError:
        # A broken or inaccessible alternative still needs the shadow warning.
        return True


def shadowed_members(workspace: Path, members: list[Path]) -> tuple[Path, ...]:
    """Include member files even when doctor was asked about the container itself."""
    loc = location(workspace)
    if not loc.path or loc.path.parent != workspace:
        return loc.shadowed
    return loc.shadowed + tuple(
        member / _FILENAME
        for member in members
        if _shadowed(loc.path, member / _FILENAME)
    )


def _located(workspace: Path) -> Location:
    from harness_core import radar

    start = workspace.resolve()
    scope = _invocation.get()
    if scope is not None and start in scope.locations:
        return scope.locations[start]
    with radar.one_look():
        roots, mirrors, asked = _roots(start)
        in_doubt = _rules_doubt(start, roots, asked)
    files = tuple(filter(_present, (_held(root, _FILENAME) for root in roots)))
    path = files[0] if files else None
    # The first TOML file owns the entire policy. Never fill missing tables
    # from a lower-priority checkout or its legacy sidecars.
    alternatives = files[1:] + tuple(root / _FILENAME for root in mirrors)
    shadowed = tuple(p for p in alternatives if _shadowed(path, p))
    result = Location(
        (path.parent,) if path else roots,
        path,
        shadowed,
        roots,
        in_doubt,
    )
    if scope is not None:
        scope.locations[start] = result
    if result.shadowed:
        _warn(shadow_warning(result.shadowed))
    return result


def doubt(workspace: Path) -> Path | None:
    """The folder that leaves it in doubt which file holds. For whoever has an answer of their own to that."""
    return _located(workspace).doubt


def settled(workspace: Path) -> None:
    """Refuse where that is in doubt, also what only shows. For a command that decides or writes, before it does."""
    if folder := doubt(workspace):
        raise InDoubt(folder)


def location(workspace: Path) -> Location:
    """Which file holds. Refused in doubt, except to what only shows and to the check of the file itself."""
    found = _located(workspace)
    scope = _invocation.get()
    if found.doubt and not (scope and scope.validating):
        if scope is None or not scope.shows:
            raise InDoubt(found.doubt)
        _warn(InDoubt(found.doubt).said)
    return found


def discover_policy(workspace: Path) -> Path | None:
    return location(workspace).path


def _refused(path: Path, reason: str = "") -> HarnessError:
    more = {"reason": reason} if reason else {}
    return HarnessError(
        "workspace_policy_unreadable", detail={"file": path.name, **more}
    )


@contextmanager
def _opened(path: Path) -> Generator[BinaryIO]:
    """A settings file. All of them are opened here, and none through a link, whether the file is one or a folder above
    it."""
    leads = Path(os.path.realpath(path))
    # Of links that lead round in a circle the path is as good as real.
    if leads != path or path.is_symlink():
        _warn(
            f"{shown(path)} is a link to {shown(leads)}, and only the folder of a thread may link to settings, to those of "
            "its own project. Put a file there, or take the link out"
        )
        raise _refused(path, "link")
    try:
        # Refuse a link or FIFO substituted between discovery and open.
        with open(path, "rb", opener=_open_policy) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise _refused(path, "not_regular")
            yield stream
    except OSError:
        raise _refused(path) from None


def beside(root: Path, name: str) -> bytes | None:
    """What a settings file holds that is no part of the policy, such as that of the sensors. None if there is none, or if
    it is refused like any other. A command says so then."""
    path = _held(root.resolve(), name)
    try:
        if not _present(path):
            return None
        with _opened(path) as stream:
            return stream.read()
    except HarnessError as exc:
        _warn(f"{shown(path)} does not count: {exc}")
        return None


def _read(path: Path) -> dict[str, Any]:
    scope = _invocation.get()
    if scope is not None and path in scope.documents:
        return scope.documents[path]
    try:
        with _opened(path) as stream:
            data: object = (
                json.load(stream) if path.suffix == ".json" else tomllib.load(stream)
            )
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        raise HarnessError(
            "workspace_policy_parse", detail={"file": path.name, "line": exc.lineno}
        ) from None
    except UnicodeDecodeError as exc:
        raise HarnessError(
            "workspace_policy_parse",
            detail={
                "file": path.name,
                "line": exc.object[: exc.start].count(b"\n") + 1,
            },
        ) from None
    if not isinstance(data, dict):
        raise HarnessError(
            "workspace_policy_invalid",
            detail={"file": path.name, "key": "root", "reason": "expected_table"},
        )
    doc = cast(dict[str, Any], data)
    if scope is not None:
        scope.documents[path] = doc
    return doc


def invalid(source: str, key: str, reason: str = "invalid_value") -> HarnessError:
    return HarnessError(
        "workspace_policy_invalid",
        detail={"file": source, "key": key, "reason": reason},
    )


type Purpose = Literal["inspect", "environment", "land"]


def _for_command(workspace: Path, purpose: Purpose) -> _Validated:
    """A later strict reader cannot inherit a warning as a successful validation."""
    if _invocation.get() is None:
        with command_scope():
            return _for_command(workspace, purpose)
    checked = _validated(workspace)
    if problem := checked.deployment_error:
        if purpose == "land" or (
            purpose == "environment"
            and problem.detail.get("reason") != "missing_repository_scope"
        ):
            raise problem.with_traceback(None) from None
        _warn(checked.warning)
    return checked


def validate(workspace: Path, *, purpose: Purpose = "inspect") -> str:
    """Validate shape everywhere, and enforce deployment refs on their consumers."""
    return _for_command(workspace, purpose).warning


def _validated(workspace: Path) -> _Validated:
    scope = _invocation.get()
    if scope is None:
        with command_scope():
            return _validated(workspace)
    loc = _located(workspace)
    owner = loc.path or loc.roots
    if owner in scope.checked:
        result = scope.checked[owner]
        if isinstance(result, HarnessError):
            raise result.with_traceback(None) from None
        return result
    if owner in scope.validating:
        # A domain validator may ask for its own section of this snapshot.
        return _Validated()
    scope.validating.add(owner)
    try:
        checked = _validate_document(workspace, loc)
    except HarnessError as exc:
        scope.checked[owner] = exc
        raise
    finally:
        scope.validating.remove(owner)
    scope.checked[owner] = checked
    return checked


def _validate_document(workspace: Path, loc: Location) -> _Validated:
    if loc.path is None and not any(
        _present(root / file) for root in loc.roots for file in _LEGACY.values()
    ):
        return _Validated()
    doc = _read(loc.path) if loc.path else {}
    unknown: list[str] = []
    for name, section in doc.items():
        known = name in TABLES
        if not isinstance(section, dict) and (
            known
            or not isinstance(section, list)
            or not section
            or not all(isinstance(item, dict) for item in cast(list[object], section))
        ):
            raise invalid(_FILENAME, name, "expected_table")
        if not known:
            unknown.append(quote(name))
    # Providers and ticket keys are also available through historical sidecars.
    from harness_core import colophon_tickets, consult, ui_proof

    consult.load_policy(workspace)
    colophon_tickets.read_workspace_config(workspace)
    ui = ui_proof.load_ui_policy(workspace)
    if "leak" in doc:
        allow_private_names(workspace)
    if "walks" in doc:
        recordings_in_bucket(workspace)
    profiles: dict[str, LandingEnvironment] = {}
    problem = None
    try:
        if loc.path is not None and "land" in doc:
            profiles = ui_proof.validate_landing(doc["land"])
            scope = _invocation.get()
            assert scope is not None
            try:
                ui_proof.validate_deployment_lines(
                    loc.path.parent, profiles, ui, check_refs=not scope.shape_only
                )
            except HarnessError as exc:
                if exc.detail.get("reason") not in {
                    "unresolved_remote_line",
                    "unreadable_remote_line",
                    "ref_inventory_unavailable",
                    "missing_repository_scope",
                }:
                    raise
                problem = exc.with_traceback(None)
        if "parity" in doc:
            from harness_core import parity

            parity.validate_parity(doc["parity"])
        if "verify" in doc:
            from harness_core import verify_policy

            verify_policy.validate_verify(doc["verify"])
        if "migrations" in doc:
            from harness_core import migration_map

            migration_map.validate(doc["migrations"])
        if "neighbours" in doc:
            from harness_core import neighbours

            neighbours.validate(doc["neighbours"])
        if "copies" in doc:
            from harness_core import copies_allowed

            copies_allowed.validate(doc["copies"])
        if "pull_requests" in doc:
            from harness_core import pulls

            pulls.validate(doc["pull_requests"])
        if "moves" in doc:
            from harness_core import goes_on

            goes_on.validate(doc["moves"])
        if "memory" in doc:
            from harness_core.memory import policy as memory_policy

            memory_policy.validate_memory(doc["memory"])
    except HarnessError as exc:
        raise HarnessError(exc.code, detail={"file": _FILENAME, **exc.detail}) from None
    warning = ""
    if unknown:
        warning = f"workspace_policy_unknown_table file={_FILENAME} tables={','.join(sorted(unknown))}"
        _warn(warning)
    if problem:
        warning = str(problem)
    return _Validated(warning, problem, profiles)


def landing_profiles(
    workspace: Path, *, purpose: Purpose = "land"
) -> dict[str, LandingEnvironment]:
    """Reuse the command's validated profile map without a second Git lookup."""
    location(workspace)
    return _for_command(workspace, purpose).landing


def section_key(workspace: Path, table: str, option: str) -> str:
    """Identify the original table spelling in an alias-aware error."""
    # A standalone reader has already passed the alias-aware preflight.
    # Do not reopen the file just to build a diagnostic for a valid option.
    if _invocation.get() is None:
        return f"{table}.{option}"
    path = discover_policy(workspace)
    if path:
        doc = _read(path)
        for key in _ALIASES.get(table, (table,)):
            if option in doc.get(key, {}):
                return f"{key}.{option}"
    return f"{table}.{option}"


def table_as_written(workspace: Path, name: str) -> dict[str, Any] | None:
    """A table of the policy that holds for ``workspace``, unchecked, or ``None`` where it is not set. For a command that
    speaks only where it is. What is wrong with the file is said by the commands that check it, so here a file that
    cannot be read has no table."""
    try:
        path = location(workspace).path
        table = _read(path).get(name) if path else None
    except InDoubt:
        raise
    except HarnessError:
        return None
    return cast(dict[str, Any], table) if isinstance(table, dict) else None


def section_with_source(
    workspace: Path, name: str
) -> tuple[dict[str, Any], Path | None]:
    if _invocation.get() is None:
        with command_scope(report_warnings=False):
            return section_with_source(workspace, name)
    validate(workspace)
    loc = _located(workspace) if name in ANSWERED else location(workspace)
    keys = _ALIASES.get(name, (name,))
    if loc.path:
        doc = _read(loc.path)
        if any(key in doc for key in keys):
            result: dict[str, Any] = {}
            for key in keys:
                if key not in doc:
                    continue
                section = doc[key]
                if not isinstance(section, dict):
                    raise HarnessError(
                        "workspace_policy_invalid",
                        detail={
                            "file": loc.path.name,
                            "key": key,
                            "reason": "expected_table",
                        },
                    )
                values = cast(dict[str, Any], section)
                for option in result.keys() & values.keys():
                    raise invalid(loc.path.name, f"{key}.{option}", "duplicate_alias")
                result.update(values)
            return result, loc.path
    if name in _LEGACY:
        for root in loc.roots:
            path = _held(root, _LEGACY[name])
            if _present(path):
                legacy = _read(path)
                if path.suffix == ".json":
                    return dict(legacy), path
                if name in legacy:
                    section = legacy[name]
                    if not isinstance(section, dict):
                        raise HarnessError(
                            "workspace_policy_invalid",
                            detail={
                                "file": path.name,
                                "key": name,
                                "reason": "expected_table",
                            },
                        )
                    return dict(cast(dict[str, Any], section)), path
    return {}, None


def load_section(workspace: Path, name: str) -> dict[str, Any]:
    return section_with_source(workspace, name)[0]


def _open_policy(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _choice(workspace: Path, section: str, key: str, choices: tuple[str, str]) -> str:
    """The one setting a section has. Without it, the first of its two choices stands."""
    table = load_section(workspace, section)

    def invalid(name: str, reason: str) -> HarnessError:
        detail = {"file": _FILENAME, "key": f"{section}.{name}", "reason": reason}
        return HarnessError("workspace_policy_invalid", detail=detail)

    for name in table:
        if name != key:
            raise invalid(name, "unknown_key")
    value = table.get(key, choices[0])
    if value not in choices:
        raise invalid(key, f"expected_{'_or_'.join(choices)}")
    return value


def allow_private_names(workspace: Path) -> bool:
    mode = _choice(workspace, "leak", "private_names", ("block", "allow"))
    if folder := doubt(workspace):
        scope = _invocation.get()
        if scope and not scope.validating:
            _warn(
                f"private names are checked as with block: {InDoubt(folder).name} "
                f"leaves it in doubt which {_FILENAME} holds here"
            )
        return False
    return mode == "allow"


def recordings_in_bucket(workspace: Path) -> bool:
    """Whether the recordings of this project's walks go into the owner's bucket or stay with the page."""
    return _choice(workspace, "walks", "recordings", ("colophon", "bucket")) == "bucket"
