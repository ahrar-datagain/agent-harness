"""The optional local list shared by authoring and repository checks."""

import os
from pathlib import Path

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
