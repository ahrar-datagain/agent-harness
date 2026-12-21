"""Find workspace policy independently of the current directory and Git target."""

import os
import stat
import tomllib
from pathlib import Path
from typing import Any, cast

from harness_core import radar
from harness_core.errors import HarnessError

_FILENAME = ".harness.toml"


def _candidate(root: Path) -> Path | None:
    candidate = root / _FILENAME
    try:
        mode = candidate.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError:
        raise HarnessError(
            "workspace_policy_unreadable", detail={"file": _FILENAME}
        ) from None
    if not stat.S_ISREG(mode):
        raise HarnessError(
            "workspace_policy_unreadable",
            detail={"file": _FILENAME, "reason": "not_regular"},
        )
    return candidate


def discover_policy(workspace: Path) -> Path | None:
    """Use the owning container or checkout, never a sibling's or incoming branch's file."""
    start = workspace.resolve()
    if start.is_file():
        start = start.parent
    repo = next((p for p in (start, *start.parents) if (p / ".git").exists()), None)
    if repo is not None:
        canonical = radar.canonical_workspace(repo)
        owner = radar.resolve_workspace(canonical)
        roots = (owner, canonical, repo)
    else:
        # A T3 task folder can point to the owner via each linked child.
        canonical = radar.canonical_workspace(start)
        if canonical != start:
            if any(
                radar.canonical_workspace(child).parent != canonical
                for child in radar.discover_repos(start)
            ):
                raise HarnessError(
                    "workspace_policy_ambiguous", detail={"file": _FILENAME}
                )
            roots = (canonical, start)
        else:
            roots = (start,)
    for root in dict.fromkeys(roots):
        if candidate := _candidate(root):
            return candidate
    return None


def load_section(workspace: Path, name: str) -> dict[str, Any]:
    """Only absence allows defaults. Do not retry a different policy after a read error."""
    path = discover_policy(workspace)
    if path is None:
        return {}
    try:
        # Refuse a link or FIFO substituted between discovery and open.
        with open(path, "rb", opener=_open_policy) as stream:
            doc = tomllib.load(stream)
    except tomllib.TOMLDecodeError as exc:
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
    table = doc.get(name, {})
    if not isinstance(table, dict):
        raise HarnessError(
            "workspace_policy_invalid",
            detail={"file": path.name, "key": name, "reason": "expected_table"},
        )
    return cast(dict[str, Any], table)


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
