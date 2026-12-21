"""The optional local list shared by authoring and repository checks."""

import os
import sys
from collections.abc import Callable
from functools import cached_property, wraps
from pathlib import Path
from typing import Concatenate

from harness_core import leak, paths


def location() -> str:
    base = "$XDG_CONFIG_HOME" if os.environ.get("XDG_CONFIG_HOME") else "~/.config"
    return base + "/agent-harness/leak-denylist.txt"


def read(
    explicit: Path | None = None, *, required: bool = False
) -> tuple[leak.Denylist, str | None]:
    source = explicit or paths.resolve().leak_denylist
    try:
        return leak.Denylist.load(source), None
    except leak.LeakError as exc:
        if (
            exc.code != "leak_denylist_missing"
            or explicit is not None
            or source.is_symlink()
            or required
        ):
            raise
        return (
            leak.Denylist.empty(),
            f"Add one term per line to {location()}. Built-in secret checks still run.",
        )


class WorkspaceScan:
    """One local policy decision and match counter per CLI invocation."""

    def __init__(self) -> None:
        self.allowed_matches: int | None = None

    @cached_property
    def private(self) -> leak.Denylist:
        return read()[0]

    def _count(self) -> None:
        assert self.allowed_matches is not None
        self.allowed_matches += 1

    def ruleset(
        self,
        workspace: Path,
        *,
        classes: frozenset[str] = leak.STRICT,
    ) -> leak.Ruleset:
        from harness_core import workspace_policy

        allow = workspace_policy.allow_private_names(workspace)
        if allow and self.allowed_matches is None:
            self.allowed_matches = 0
        return leak.Ruleset.local(
            self.private,
            classes=classes,
            on_allowed_literal=self._count if allow else None,
        )


def with_report[**P](
    command: Callable[Concatenate[WorkspaceScan, P], int],
) -> Callable[P, int]:
    """Report even on early returns and failures, without changing JSON stdout."""

    @wraps(command)
    def run(*args: P.args, **kwargs: P.kwargs) -> int:
        scan = WorkspaceScan()
        try:
            return command(scan, *args, **kwargs)
        finally:
            if scan.allowed_matches is not None:
                print(
                    f"leak private_names=allow allowed_matches={scan.allowed_matches}",
                    file=sys.stderr,
                )

    return run
