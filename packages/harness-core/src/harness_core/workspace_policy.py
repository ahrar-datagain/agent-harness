"""Find workspace policy independently of the current directory and Git target."""

import json
import os
import stat
import sys
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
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


@dataclass(frozen=True)
class Location:
    roots: tuple[Path, ...]
    path: Path | None
    shadowed: tuple[Path, ...]
    owners: tuple[Path, ...]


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


def _roots(start: Path) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Return policy owners separately from mirrors that are diagnostic only."""
    from harness_core import radar

    if start.is_file():
        start = start.parent
    repo = next((p for p in (start, *start.parents) if (p / ".git").exists()), None)
    if repo is not None:
        canonical = radar.canonical_workspace(repo)
        owner = radar.resolve_workspace(canonical)
        mirrors = (repo,) if repo != canonical else ()
        return tuple(dict.fromkeys((owner, canonical))), mirrors
    # A plain subdirectory may belong to a linked task folder. Its mirror
    # never becomes authoritative, even if the owner has no policy at all.
    for folder in (start, *start.parents):
        if folder == Path.home() or folder.parent == folder or folder == Path("/tmp"):
            break
        canonical = radar.canonical_workspace(folder)
        if canonical != folder:
            if any(
                radar.canonical_workspace(child).parent != canonical
                for child in radar.discover_repos(folder)
            ):
                raise HarnessError(
                    "workspace_policy_ambiguous", detail={"file": _FILENAME}
                )
            return (canonical,), tuple(dict.fromkeys((folder, start)))
        if (
            folder != start
            and _present(folder / _FILENAME)
            and ((folder / "t3.json").is_file() or radar.discover_repos(folder))
        ):
            return (folder,), (start,)
    return (start,), ()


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


def location(workspace: Path) -> Location:
    start = workspace.resolve()
    scope = _invocation.get()
    if scope is not None and start in scope.locations:
        return scope.locations[start]
    roots, mirrors = _roots(start)
    files = tuple(root / _FILENAME for root in roots if _present(root / _FILENAME))
    path = files[0] if files else None
    # The first TOML file owns the entire policy. Never fill missing tables
    # from a lower-priority checkout or its legacy sidecars.
    alternatives = files[1:] + tuple(root / _FILENAME for root in mirrors)
    shadowed = tuple(p for p in alternatives if _shadowed(path, p))
    result = Location((path.parent,) if path else roots, path, shadowed, roots)
    if scope is not None:
        scope.locations[start] = result
    if result.shadowed:
        _warn(shadow_warning(result.shadowed))
    return result


def discover_policy(workspace: Path) -> Path | None:
    return location(workspace).path


def _read(path: Path) -> dict[str, Any]:
    scope = _invocation.get()
    if scope is not None and path in scope.documents:
        return scope.documents[path]
    try:
        # Refuse a link or FIFO substituted between discovery and open.
        with open(path, "rb", opener=_open_policy) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise HarnessError(
                    "workspace_policy_unreadable",
                    detail={"file": path.name, "reason": "not_regular"},
                )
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
    except OSError:
        raise HarnessError(
            "workspace_policy_unreadable", detail={"file": path.name}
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
    loc = location(workspace)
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
        known = name in {
            "review",
            "consult",
            "work",
            "colophon",
            "tickets",
            "ui",
            "leak",
            "parity",
            "land",
            "handoff",
            "verify",
            "memory",
            "candidate",
            "walks",
        }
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
        if "handoff" in doc:
            from harness_core import handoff_interval

            handoff_interval.validate_handoff(doc["handoff"])
        if "candidate" in doc:
            from harness_core import candidate_results

            candidate_results.validate(doc["candidate"])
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
    loc = location(workspace)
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
            path = root / _LEGACY[name]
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
    return _choice(workspace, "leak", "private_names", ("block", "allow")) == "allow"


def recordings_in_bucket(workspace: Path) -> bool:
    """Whether the recordings of this project's walks go into the owner's bucket or stay with the page."""
    return _choice(workspace, "walks", "recordings", ("colophon", "bucket")) == "bucket"
