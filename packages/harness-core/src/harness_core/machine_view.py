"""The machines view belongs only to the Harness project and its own repository."""

from collections.abc import Callable, Mapping

from harness_core import desk
from harness_core.neighbours import Row
from harness_core.paths import HarnessPaths


def body(
    key: str,
    repos: Mapping[str, str],
    config: HarnessPaths,
    now: float,
    public: Callable[[HarnessPaths, float], Row | None],
) -> Row | None:
    """Called only for direct views after the sender has checked the private names list."""
    if key != "HARNESS" or len(repos) != 1 or desk.HARNESS[1] not in repos:
        return None
    return public(config, now)
