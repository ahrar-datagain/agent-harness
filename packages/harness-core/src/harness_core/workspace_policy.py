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
from typing import Any, BinaryIO, cast
from urllib.parse import quote

from harness_core.errors import HarnessError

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
        "verify",
        "memory",
        "moves",
        "migrations",
        "neighbours",
        "copies",
        "pull_requests",
        "walks",
        "people",
        "live",
        "ways",
        "travels",
    }
)
_UNREAD = {"land": "", "candidate": "", "handoff": "", "parity": "enforce"}
ANSWERED = frozenset({"leak", "memory"})


@dataclass(frozen=True)
class Location:
    roots: tuple[Path, ...]
    path: Path | None
    shadowed: tuple[Path, ...]
    owners: tuple[Path, ...]
    doubt: Path | None = None


def shown(folder: Path) -> str:
    from harness_core.memory import sharing

    text = sharing.line(str(folder))
    if text == sharing.NOT_PRINTED:
        text = sharing.line(str(Path(*map(sharing.line, folder.parts))))
    return text


class InDoubt(HarnessError):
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


@dataclass
class _Invocation:
    locations: dict[Path, Location] = field(default_factory=dict[Path, Location])
    present: dict[Path, bool] = field(default_factory=dict[Path, bool])
    documents: dict[Path, dict[str, Any]] = field(
        default_factory=dict[Path, dict[str, Any]]
    )
    warnings: set[str] = field(default_factory=set[str])
    report_warnings: bool = True
    shows: bool = False
    validating: set[Owner] = field(default_factory=set[Owner])
    checked: dict[Owner, str | HarnessError] = field(
        default_factory=dict[Owner, str | HarnessError]
    )


_invocation: ContextVar[_Invocation | None] = ContextVar(
    "workspace_policy", default=None
)


@contextmanager
def command_scope(*, report_warnings: bool = True) -> Generator[None]:
    token = _invocation.set(_Invocation(report_warnings=report_warnings))
    try:
        yield
    finally:
        _invocation.reset(token)


@contextmanager
def reader_scope() -> Generator[None]:
    if _invocation.get() is None:
        with command_scope(report_warnings=False):
            yield
    else:
        yield


@contextmanager
def only_shows() -> Generator[None]:
    with reader_scope():
        scope = _invocation.get()
        assert scope is not None
        before, scope.shows = scope.shows, True
        try:
            yield
        finally:
            scope.shows = before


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
    return entry.stat(follow_symlinks=False).st_uid == os.geteuid()


def _is_there(folder: Path, name: str) -> bool:
    try:
        os.lstat(folder / name)
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror, str(folder)) from None
    return True


def _repository(folder: Path) -> Path | None:
    return next((p for p in (folder, *folder.parents) if _is_there(p, ".git")), None)


def _leads_on(repo: Path) -> None:
    from harness_core import radar

    main = radar.repo_owner(repo)
    if main is None and not _is_there(repo, ".git"):
        return
    if main is None or not (main == repo or (main / ".git").is_dir()):
        raise FileNotFoundError(errno.ENOENT, "no checkout", str(repo))


def _all_lead_on(folder: Path) -> None:
    for repo, closed in _repositories(folder):
        if closed:
            raise closed
        _leads_on(repo)


def _repositories(folder: Path) -> list[tuple[Path, OSError | None]]:
    from harness_core import radar

    return radar.own_children(folder)


def _says(folder: Path, owner: Path) -> tuple[bool, Path | None]:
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
        linked = main is not None and main != repo and main.name == repo.name
        if main is None or linked and not (main / ".git").is_dir():
            answers = main is None and not closed and radar.git_folder(repo)
            if closed or not answers and _is_there(repo, ".git"):
                silent.append(repo)
        else:
            shows = shows or owner == (main.parent if linked else folder)
    return shows, silent[0] if silent else None


def _unanswered(question: Callable[[], None], folder: Path) -> Path | None:
    try:
        question()
    except OSError as exc:
        return Path(exc.filename or folder)
    return None


def whose_doubt(folder: Path) -> Path | None:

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
    from harness_core import radar

    if start.is_file():
        start = start.parent
    repo = next((p for p in (start, *start.parents) if (p / ".git").exists()), None)
    if repo is not None:
        canonical = radar.canonical_workspace(repo)
        owner = radar.resolve_workspace(canonical)
        mirrors = (repo,) if repo != canonical else ()
        return tuple(dict.fromkeys((owner, canonical))), mirrors, []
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
    path = root / name
    leads = Path(os.path.realpath(path))
    if leads == path:
        return path
    from harness_core import parity, radar

    try:
        inside = _repositories(root)
    except OSError:
        return path
    projects: set[Path] = set()
    for repo, closed in inside:
        main = None if closed else radar.repo_owner(repo)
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
    if not _present(candidate):
        return False
    if chosen is None:
        return True
    try:
        return not candidate.samefile(chosen)
    except OSError:
        return True


def shadowed_members(workspace: Path, members: list[Path]) -> tuple[Path, ...]:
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
    return _located(workspace).doubt


def settled(workspace: Path) -> None:
    if folder := doubt(workspace):
        raise InDoubt(folder)


def location(workspace: Path) -> Location:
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
    leads = Path(os.path.realpath(path))
    if leads != path or path.is_symlink():
        _warn(
            f"{shown(path)} is a link to {shown(leads)}, and only the folder of a thread may link to settings, to those of "
            "its own project. Put a file there, or take the link out"
        )
        raise _refused(path, "link")
    try:
        with open(path, "rb", opener=_open_policy) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise _refused(path, "not_regular")
            yield stream
    except OSError:
        raise _refused(path) from None


def beside(root: Path, name: str) -> bytes | None:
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


def validate(workspace: Path) -> str:
    scope = _invocation.get()
    if scope is None:
        with command_scope():
            return validate(workspace)
    loc = _located(workspace)
    owner = loc.path or loc.roots
    if owner in scope.checked:
        result = scope.checked[owner]
        if isinstance(result, HarnessError):
            raise result.with_traceback(None) from None
        return result
    if owner in scope.validating:
        return ""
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


def _validate_document(workspace: Path, loc: Location) -> str:
    if loc.path is None and not any(
        _present(root / file) for root in loc.roots for file in _LEGACY.values()
    ):
        return ""
    doc = _read(loc.path) if loc.path else {}
    unknown: list[str] = []
    for name, section in doc.items():
        known = name in TABLES or name in _UNREAD
        if not isinstance(section, dict) and (
            known
            or not isinstance(section, list)
            or not section
            or not all(isinstance(item, dict) for item in cast(list[object], section))
        ):
            raise invalid(_FILENAME, name, "expected_table")
        if not known:
            unknown.append(quote(name))
    from harness_core import colophon_tickets, consult, ui_proof

    consult.load_policy(workspace)
    colophon_tickets.read_workspace_config(workspace)
    ui_proof.load_ui_policy(workspace)
    if "leak" in doc:
        allow_private_names(workspace)
    if "walks" in doc:
        recordings_in_bucket(workspace)
    try:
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
    return warning


def unread(workspace: Path) -> list[str]:
    found = (
        (table, option, table_as_written(workspace, table))
        for table, option in _UNREAD.items()
    )
    return [
        f"{table}.{option}".rstrip(".")
        for table, option, there in found
        if there is not None and (not option or option in there)
    ]


def section_key(workspace: Path, table: str, option: str) -> str:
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
    return _choice(workspace, "walks", "recordings", ("colophon", "bucket")) == "bucket"
