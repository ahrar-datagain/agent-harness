"""The managed installation: the stable launcher, its prefix and the revision its release record names."""

import os
import re
import stat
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


def _names_runtime(link: Path, roots: tuple[Path, ...]) -> bool:
    """True if the launcher link's own text names ``<data folder>/runtime/<prefix>/bin/harness``."""
    if not link.is_symlink():
        return False
    named = Path(os.path.normpath(link.parent / os.readlink(link)))
    for root in roots:
        if named.is_relative_to(root):
            parts = named.relative_to(root).parts
            if len(parts) == 4 and (parts[0], *parts[2:]) == (
                "runtime",
                "bin",
                "harness",
            ):
                return True
    return False


def installed(config: paths.HarnessPaths) -> Installation:
    """Follow the user's launcher to its prefix and read the release record there.

    The data folder is the anchor, resolved once. Below it nothing is reached
    through a link: the launcher must really be ``runtime/<prefix>/bin/harness``
    there, a regular file this user can run, and the record is read through
    folder handles opened from the anchor. The prefix keeps its name across
    upgrades because hook registrations point into it, so only the record names
    the revision. Opens nothing for writing.
    """
    reason = "unmanaged_launcher"
    try:
        data = config.data.resolve()
        link = config.home / ".local/bin/harness"
        launcher = link.resolve(strict=True)
        prefix = launcher.parent.parent
        if launcher == data / "runtime" / prefix.name / "bin" / "harness":
            with files.open_dir_below(launcher.parent, base=data) as folder:
                if folder is None:
                    return Installation(None, None, "runtime_unreadable")
                found = os.stat(launcher.name, dir_fd=folder, follow_symlinks=False)
                if found.st_uid != os.geteuid():
                    # Someone else's file, like someone else's folder or record.
                    return Installation(None, None, "runtime_unreadable")
                runs = stat.S_ISREG(found.st_mode) and os.access(
                    launcher.name, os.X_OK, dir_fd=folder
                )
            if not runs:
                return Installation(None, None, "launcher_not_executable")
            release = files.read_state(prefix / "release.json", base=data)
            value = (
                release.get("installed_revision") if isinstance(release, dict) else None
            )
            if isinstance(value, str) and REVISION.fullmatch(value):
                return Installation(prefix, value, None)
            return Installation(prefix, None, "installed_revision_unavailable")
        if _names_runtime(link, (data, config.data.absolute())):
            # It names the runtime, yet that is not where it leads: a link below the data folder.
            reason = "runtime_linked"
    except OSError, HarnessError:
        reason = "runtime_unreadable"
    return Installation(None, None, reason)


def runs_from_installed(config: paths.HarnessPaths, code: Path) -> bool:
    """True when ``code``, the file some running harness code was loaded from, lies inside the managed
    installation: the prefix the user's launcher points to.

    A checkout, an export of a tree and a wheel in a test or CI environment are other folders, whatever
    Python runs them, and so is every build under a home that has no launcher. The record's revision is
    not asked for: a managed prefix whose record cannot be read is still the installation.
    """
    prefix = installed(config).prefix
    if prefix is None:
        return False
    try:
        return code.resolve().is_relative_to(prefix)
    except OSError:
        return False
