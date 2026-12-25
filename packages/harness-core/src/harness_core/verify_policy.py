"""Workspace settings for path-scoped verification."""

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from importlib.resources import files as resources
from pathlib import Path
from typing import Any, cast

from harness_core import calm_git, workspace_policy
from harness_core.errors import HarnessError

_FILE = ".harness.toml"
_DEFAULTS = tomllib.loads(
    resources(__package__).joinpath("verify_defaults.toml").read_text(encoding="utf-8")
)


@dataclass(frozen=True)
class VerifyPolicy:
    test_idle_seconds: float
    mappings: dict[str, tuple[str, ...]]
    commands: dict[str, dict[str, tuple[str, ...]]]
    prefix: str = ""
    original: VerifyPolicy | None = field(default=None, repr=False)


def _invalid(key: str, reason: str) -> HarnessError:
    return HarnessError(
        "workspace_policy_invalid", detail={"key": f"verify.{key}", "reason": reason}
    )


def _literal_path(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value == "."
        or any(c in value for c in "*?[]\\\0")
    ):
        raise _invalid("mappings", "expected_literal_path")
    path = Path(value)
    if (
        path.is_absolute()
        or path.as_posix() != value
        or set(path.parts) & {"..", ".git"}
    ):
        raise _invalid("mappings", "expected_relative_path")
    return value


def _mappings(raw: object) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        raise _invalid("mappings", "expected_table")
    result: dict[str, tuple[str, ...]] = {}
    for source, files in cast(dict[str, object], raw).items():
        if not isinstance(files, list) or not files:
            raise _invalid("mappings", "expected_test_paths")
        tests = tuple(_literal_path(f) for f in cast(list[object], files))
        if not all(
            t.endswith((".py", ".mjs", ".js", ".cjs", ".ts", ".tsx", ".jsx"))
            for t in tests
        ):
            raise _invalid("mappings", "unsupported_test_file")
        result[_literal_path(source)] = tests
    return result


def _commands(raw: object) -> dict[str, dict[str, tuple[str, ...]]]:
    if not isinstance(raw, dict):
        raise _invalid("commands", "expected_table")
    commands: dict[str, dict[str, tuple[str, ...]]] = {}
    for owner, runners in cast(dict[str, object], raw).items():
        if owner != ".":
            _literal_path(owner)
        if not isinstance(runners, dict) or not runners:
            raise _invalid("commands", "expected_runners")
        commands[owner] = {}
        for kind, argv in cast(dict[str, object], runners).items():
            if (
                not isinstance(argv, list)
                or not argv
                or not all(
                    isinstance(a, str) and a and "\0" not in a
                    for a in cast(list[object], argv)
                )
            ):
                raise _invalid("commands", "expected_argv")
            command = tuple(cast(list[str], argv))
            exe = command[0]
            if exe != "node":
                _literal_path(exe)
            if (
                kind == "pytest"
                and Path(exe).name in ("python", "python3")
                and command[1:3] == ("-m", "pytest")
            ):
                options = command[3:]
            elif kind == "pytest" and Path(exe).name == "pytest":
                options = command[1:]
            elif (
                kind == "node"
                and Path(exe).name == "node"
                and command[1:2] == ("--test",)
            ):
                options = command[2:]
            else:
                raise _invalid("commands", "unsupported_runner")
            if any(not a.startswith("-") or a == "--" for a in options):
                raise _invalid("commands", "unexpected_target")
            commands[owner][kind] = command
    return commands


def validate_verify(raw: Mapping[str, Any]) -> VerifyPolicy:
    for key in raw:
        if key not in {"test_idle_seconds", "mappings", "commands"}:
            raise HarnessError(
                "workspace_policy_invalid",
                detail={"key": f"verify.{key}", "reason": "unknown_key"},
            )
    seconds = raw.get("test_idle_seconds", _DEFAULTS["test_idle_seconds"])
    if type(seconds) not in (int, float) or seconds <= 0 or not math.isfinite(seconds):
        raise HarnessError(
            "workspace_policy_invalid",
            detail={
                "key": "verify.test_idle_seconds",
                "reason": "expected_positive_seconds",
            },
        )
    return VerifyPolicy(
        float(seconds),
        _mappings(raw.get("mappings", {})),
        _commands(raw.get("commands", {})),
    )


def for_workspace(policy: VerifyPolicy, workspace: Path, owner: Path) -> VerifyPolicy:
    """Give every selector paths relative to its caller, including a linked member."""
    from harness_core import radar

    local = radar.canonical_workspace(workspace)
    if local == owner:
        return policy
    if owner.is_relative_to(local):
        # A committed member policy can be authoritative for paths submitted
        # from a plain container that has no committed settings of its own.
        member = owner.relative_to(local).as_posix()
        return replace(
            policy,
            mappings={
                f"{member}/{k}": tuple(f"{member}/{p}" for p in v)
                for k, v in policy.mappings.items()
            },
            commands={
                member if k == "." else f"{member}/{k}": v
                for k, v in policy.commands.items()
            },
            original=policy,
        )
    if not local.is_relative_to(owner):
        raise _invalid("mappings", "different_repository")
    prefix = local.relative_to(owner).as_posix() + "/"
    mappings: dict[str, tuple[str, ...]] = {}
    for key, tests in policy.mappings.items():
        if key.startswith(prefix):
            if not all(name.startswith(prefix) for name in tests):
                raise _invalid("mappings", "different_repository")
            mappings[key.removeprefix(prefix)] = tuple(
                name.removeprefix(prefix) for name in tests
            )
    commands = {
        ("." if key == prefix[:-1] else key.removeprefix(prefix)): command
        for key, command in policy.commands.items()
        if key == prefix[:-1] or key.startswith(prefix)
    }
    return replace(
        policy, mappings=mappings, commands=commands, prefix=prefix, original=policy
    )


def in_commit(repo: Path, commit: str, *, broken: bool = False) -> VerifyPolicy:
    """What a commit brings as settings of its own, whichever hold here. With `broken`, unreadable ones are none."""
    name = f"{commit}:{_FILE}".encode()
    said = calm_git.look(repo, "cat-file", "--batch", data=name + b"\n")
    if said == name + b" missing\n":
        return validate_verify({})
    try:
        body = said.partition(b"\n")[2].decode()
        table: object = tomllib.loads(body).get("verify", {})
        if not isinstance(table, dict):
            raise _invalid("verify", "expected_table")
        return validate_verify(cast(dict[str, Any], table))
    except (ValueError, HarnessError) as exc:
        if broken:
            return validate_verify({})
        if isinstance(exc, HarnessError):
            raise
        raise HarnessError("workspace_policy_parse", detail={"file": _FILE}) from None


def load(workspace: Path) -> VerifyPolicy:
    policy = validate_verify(workspace_policy.load_section(workspace, "verify"))
    path = workspace_policy.location(workspace).path
    return for_workspace(policy, workspace, path.parent) if path else policy
