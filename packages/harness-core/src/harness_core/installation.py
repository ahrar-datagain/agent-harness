"""The managed installation: the stable launcher, its prefix and the revision its release record names."""

import re
from pathlib import Path
from typing import NamedTuple

from harness_core import files, paths
from harness_core.errors import HarnessError

REVISION = re.compile("(?:[0-9a-f]{40}|[0-9a-f]{64})")


class Installation(NamedTuple):
    """``revision`` is the installed revision, or ``reason`` says why none can be named."""

    prefix: Path | None
    revision: str | None
    reason: str | None


def installed(config: paths.HarnessPaths) -> Installation:
    """Follow the user's launcher to its prefix and read the release record there.

    The prefix keeps its name across upgrades because hook registrations point
    into it, so only the record names the revision. Opens nothing for writing.
    """
    reason = "unmanaged_launcher"
    try:
        launcher = (config.home / ".local/bin/harness").resolve(strict=True)
        prefix = launcher.parent.parent
        if (
            launcher.is_file()
            and launcher.parent.name == "bin"
            and prefix.parent == (config.data / "runtime").resolve()
        ):
            release = files.read_state(prefix / "release.json")
            value = (
                release.get("installed_revision") if isinstance(release, dict) else None
            )
            if isinstance(value, str) and REVISION.fullmatch(value):
                return Installation(prefix, value, None)
            return Installation(prefix, None, "installed_revision_unavailable")
    except OSError, HarnessError:
        reason = "runtime_unreadable"
    return Installation(None, None, reason)
