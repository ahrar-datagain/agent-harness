"""Workspace settings for path-scoped verification."""

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any

from harness_core import workspace_policy
from harness_core.errors import HarnessError

_DEFAULTS = tomllib.loads(
    files(__package__).joinpath("verify_defaults.toml").read_text(encoding="utf-8")
)


@dataclass(frozen=True)
class VerifyPolicy:
    test_idle_seconds: float


def validate_verify(raw: Mapping[str, Any]) -> VerifyPolicy:
    for key in raw:
        if key != "test_idle_seconds":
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
    return VerifyPolicy(float(seconds))


def load(workspace: Path) -> VerifyPolicy:
    return validate_verify(workspace_policy.load_section(workspace, "verify"))
