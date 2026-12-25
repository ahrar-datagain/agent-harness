"""What a hook does for the commits that go to the one place: it says that there may be a new one, and goes on.

Most hooks have no time to load anything, so this looks at three files and imports little. All else is in `shared_send`."""

import time
from contextlib import suppress
from pathlib import Path
from typing import Final

from harness_core import files, migration_view, paths

ALIVE_S: Final = 20
"""A process that sends has not said for so long that it is there. Then it was ended, or it is busy, and a second one leaves
at once."""
OFF_S: Final = 600
"""So long nobody looks again whether the place has been set in the meantime."""


def mark(state: Path, name: str) -> Path:
    return state / "shared" / name


def young(file: Path, seconds: float) -> bool:
    with suppress(OSError):
        return 0 <= time.time() - file.stat().st_mtime < seconds
    return False


def _set() -> bool:
    """Whether the settings can name a place at all. Where they don't, nothing is ever started."""
    with suppress(OSError):
        text = paths.resolve().host_toml.read_bytes()
        return b"commits" in text or b"copy" in text
    return False


def wakes(state: Path) -> None:
    if young(mark(state, "off"), OFF_S) or not _set():
        return
    asked, alive = mark(state, "asked"), mark(state, "alive")
    files.ensure_private_dir(asked.parent, base=state)
    asked.touch(0o600)
    if not young(alive, ALIVE_S):
        alive.touch(0o600)
        migration_view.away("from harness_core.shared_send import reader; reader()")


def at_event(state: Path) -> None:
    """Whatever goes wrong here, the turn goes on. The next hook tries again."""
    from harness_core.neighbours import switched_on

    if switched_on():
        with suppress(Exception):
            wakes(state)
