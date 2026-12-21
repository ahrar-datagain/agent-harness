"""Workspace settings for path-scoped verification."""

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files as resources
from pathlib import Path
from typing import Any, cast

from harness_core import workspace_policy
from harness_core.errors import HarnessError

_DEFAULTS = tomllib.loads(
    resources(__package__).joinpath("verify_defaults.toml").read_text(encoding="utf-8")
)


@dataclass(frozen=True)
class VerifyPolicy:
    test_idle_seconds: float
    mappings: dict[str, tuple[str, ...]]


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


def validate_verify(raw: Mapping[str, Any]) -> VerifyPolicy:
    for key in raw:
        if key not in {"test_idle_seconds", "mappings"}:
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
    return VerifyPolicy(float(seconds), _mappings(raw.get("mappings", {})))


def load(workspace: Path) -> VerifyPolicy:
    return validate_verify(workspace_policy.load_section(workspace, "verify"))
