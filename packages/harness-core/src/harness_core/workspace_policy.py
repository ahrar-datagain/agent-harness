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
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from harness_core.errors import HarnessError

if TYPE_CHECKING:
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


@dataclass
class _Invocation:
    locations: dict[Path, Location] = field(default_factory=dict[Path, Location])
    documents: dict[Path, dict[str, Any]] = field(
        default_factory=dict[Path, dict[str, Any]]
    )
    warnings: set[str] = field(default_factory=set[str])
    landing: dict[Path, dict[str, LandingEnvironment]] = field(
        default_factory=dict[Path, dict[str, "LandingEnvironment"]]
    )


_invocation: ContextVar[_Invocation | None] = ContextVar(
    "workspace_policy", default=None
)


@contextmanager
def command_scope() -> Generator[None]:
    """Keep nested gate reads consistent. A retry or another caller takes a fresh snapshot."""
    token = _invocation.set(_Invocation())
    try:
        yield
    finally:
        _invocation.reset(token)


def _warn(message: str) -> None:
    scope = _invocation.get()
    if scope is not None and message not in scope.warnings:
        scope.warnings.add(message)
        print(f"warning {message}", file=sys.stderr)


def _present(candidate: Path) -> bool:
    try:
        candidate.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise HarnessError(
            "workspace_policy_unreadable", detail={"file": candidate.name}
        ) from None
    return True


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
    result = Location((path.parent,) if path else roots, path, shadowed)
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


def validate(workspace: Path) -> str:
    """Preflight every known section before a gate can act, including non-UI gates."""
    if _invocation.get() is None:
        with command_scope():
            return validate(workspace)
    loc = location(workspace)
    if loc.path is None and not any(
        _present(root / file) for root in loc.roots for file in _LEGACY.values()
    ):
        return ""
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
    ui_proof.load_ui_policy(workspace)
    if "leak" in doc:
        allow_private_names(workspace)
    try:
        if "land" in doc:
            landing_profiles(workspace)
        if "parity" in doc:
            from harness_core import parity

            parity.validate_parity(doc["parity"])
        if "verify" in doc:
            from harness_core import verify_policy

            verify_policy.validate_verify(doc["verify"])
        if "handoff" in doc:
            from harness_core import handoff_interval

            handoff_interval.validate_handoff(doc["handoff"])
    except HarnessError as exc:
        raise HarnessError(exc.code, detail={"file": _FILENAME, **exc.detail}) from None
    if unknown:
        warning = f"workspace_policy_unknown_table file={_FILENAME} tables={','.join(sorted(unknown))}"
        _warn(warning)
        return warning
    return ""


def landing_profiles(workspace: Path) -> dict[str, LandingEnvironment]:
    """Bind the policy file's member names and local destinations once per command."""
    from harness_core import ui_proof

    section, source = section_with_source(workspace, "land")
    if source is None:
        return {}
    scope = _invocation.get()
    if scope is not None and source in scope.landing:
        return scope.landing[source]
    profiles = ui_proof.validate_landing(section)
    ui_proof.validate_deployment_lines(source.parent, profiles)
    if scope is not None:
        scope.landing[source] = profiles
    return profiles


def section_key(workspace: Path, table: str, option: str) -> str:
    """Identify the original table spelling in an alias-aware error."""
    path = discover_policy(workspace)
    if path:
        doc = _read(path)
        for key in _ALIASES.get(table, (table,)):
            if option in doc.get(key, {}):
                return f"{key}.{option}"
    return f"{table}.{option}"


def section_with_source(
    workspace: Path, name: str
) -> tuple[dict[str, Any], Path | None]:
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


def allow_private_names(workspace: Path) -> bool:
    table = load_section(workspace, "leak")
    for key in table:
        if key != "private_names":
            raise HarnessError(
                "workspace_policy_invalid",
                detail={
                    "file": _FILENAME,
                    "key": f"leak.{key}",
                    "reason": "unknown_key",
                },
            )
    mode = table.get("private_names", "block")
    if mode not in ("block", "allow"):
        raise HarnessError(
            "workspace_policy_invalid",
            detail={
                "file": _FILENAME,
                "key": "leak.private_names",
                "reason": "expected_block_or_allow",
            },
        )
    return mode == "allow"
