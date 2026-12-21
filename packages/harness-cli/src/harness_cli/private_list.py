"""The optional local list shared by authoring and repository checks."""

import os
import sys
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Concatenate

from harness_core import leak, paths
from harness_core.leak.review import WorkspaceScan as WorkspaceScan


def location() -> str:
    base = "$XDG_CONFIG_HOME" if os.environ.get("XDG_CONFIG_HOME") else "~/.config"
    return base + "/agent-harness/leak-denylist.txt"


def read(
    explicit: Path | None = None, *, required: bool = False
) -> tuple[leak.Denylist, str | None]:
    source = explicit or paths.resolve().leak_denylist
    if explicit is not None or required:
        return leak.Denylist.load(source), None
    private = leak.Denylist.load_optional(source)
    if private is not None:
        return private, None
    return (
        leak.Denylist.empty(),
        f"Add one term per line to {location()}. Built-in secret checks still run.",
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
