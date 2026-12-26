"""The managed installation: the stable launcher, its prefix and the revision its release record names."""

import os
import re
import stat
import subprocess
import time
from contextlib import suppress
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
    """True if the launcher link's own text names ``<data folder>/runtime/<prefix>/bin/harness``.

    The text is read name by name as it is written. One that goes back up
    names whatever the step before it leads to, and its letters do not say
    where that is, so such a text names nothing here.
    """
    if not link.is_symlink():
        return False
    text = os.readlink(link)
    if ".." in text.split("/"):
        return False
    named = link.parent / text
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


def _is_the_folder(written: Path, anchor: Path) -> bool:
    """True if the folder the handles start from is the one the system finds at ``written``.

    Where the data folder is, is worked out once. That is only a proposal for
    where to open it. While the system finds nothing there, there is nothing
    to tell apart.
    """
    try:
        seen = os.stat(written)
    except FileNotFoundError:
        return True
    with files.open_dir_below(anchor, base=anchor) as fd:
        if fd is None:
            return False
        found = os.fstat(fd)
    return (seen.st_dev, seen.st_ino) == (found.st_dev, found.st_ino)


def launcher_prefix(
    config: paths.HarnessPaths,
) -> tuple[Path | None, Path | None, str | None]:
    """Follow the user's launcher to its prefix: ``(prefix, data folder, None)``, or why there is none.

    The data folder is the anchor, resolved once and handed on. Below it nothing
    is reached through a link: the launcher must really be
    ``runtime/<prefix>/bin/harness`` there, a regular file this user can run.
    The release record is not asked. This step alone says which code is the
    installed release (`runs_from_installed`); `installed` goes on from it to
    the record. Opens nothing for writing.
    """
    reason = "unmanaged_launcher"
    try:
        data = config.data.resolve()
        if not _is_the_folder(config.data, data):
            return None, None, "runtime_unreadable"
        link = config.home / ".local/bin/harness"
        launcher = link.resolve(strict=True)
        prefix = launcher.parent.parent
        if launcher == data / "runtime" / prefix.name / "bin" / "harness":
            with files.open_dir_below(launcher.parent, base=data) as folder:
                if folder is None:
                    return None, None, "runtime_unreadable"
                found = os.stat(launcher.name, dir_fd=folder, follow_symlinks=False)
                if found.st_uid != os.geteuid():
                    # Someone else's file, like someone else's folder or record.
                    return None, None, "runtime_unreadable"
                runs = stat.S_ISREG(found.st_mode) and os.access(
                    launcher.name, os.X_OK, dir_fd=folder
                )
            if not runs:
                return None, None, "launcher_not_executable"
            return prefix, data, None
        if _names_runtime(link, (data, config.data.absolute())):
            # It names the runtime, yet that is not where it leads: a link below the data folder.
            reason = "runtime_linked"
    except OSError, HarnessError:
        reason = "runtime_unreadable"
    return None, None, reason


def installed(config: paths.HarnessPaths) -> Installation:
    """Follow the user's launcher to its prefix and read the release record there.

    The launcher's step is `launcher_prefix`. The record is read through folder
    handles opened from the data folder that step resolved. The prefix keeps its
    name across upgrades because hook registrations point into it, so only the
    record names the revision. Opens nothing for writing.
    """
    prefix, data, reason = launcher_prefix(config)
    if prefix is None or data is None:
        return Installation(None, None, reason)
    try:
        release = files.read_state(prefix / "release.json", base=data)
    except OSError, HarnessError:
        return Installation(None, None, "runtime_unreadable")
    value = release.get("installed_revision") if isinstance(release, dict) else None
    if isinstance(value, str) and REVISION.fullmatch(value):
        return Installation(prefix, value, None)
    return Installation(prefix, None, "installed_revision_unavailable")


def _launcher_there(config: paths.HarnessPaths) -> bool:
    """False only where nothing at all stands at the launcher's place. Whatever cannot be told counts as there."""
    try:
        os.lstat(config.home / ".local/bin/harness")
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError:
        pass
    return True


def managed(config: paths.HarnessPaths, found: Installation) -> bool:
    """Whether this machine has an installed release, also while nothing of it can be read.

    ``found`` is what `installed` answered. A machine stays one while an upgrade
    replaces its files, while its record is damaged and while something on the
    way to its runtime is a link: only what it holds is unknown then, and
    whoever asks must not take the machine for one without a release. It is
    not one where no launcher stands, or where the launcher leads elsewhere.
    """
    if found.prefix is not None:
        return True
    if found.reason != "runtime_unreadable":
        return found.reason != "unmanaged_launcher"
    if not _launcher_there(config):
        return False
    link = config.home / ".local/bin/harness"
    try:
        data = config.data.resolve()
        try:
            os.stat(link)
        except FileNotFoundError:
            # It leads to nothing. Where the system stops says what it led to.
            return Path(os.path.realpath(link)).is_relative_to(
                data / "runtime"
            ) or _names_runtime(link, (data, config.data.absolute()))
    except OSError, RuntimeError:
        pass
    # Something is there, and nobody can tell where it leads.
    return True


def runs_from_installed(config: paths.HarnessPaths, code: Path) -> bool | None:
    """True when ``code``, the file some running harness code was loaded from, lies inside the managed
    installation: the prefix the user's launcher points to. ``None`` when a launcher is there and could
    not be read, so nobody can tell: the caller treats it as "no" for now and asks again.

    A checkout, an export of a tree and a wheel in a test or CI environment are other folders, whatever
    Python runs them, and so is every build under a home that has no launcher. The launcher and its
    prefix decide alone (`launcher_prefix`). The release record is not asked: a managed prefix is the
    installation whatever its record holds, and whether or not it can be read.
    """
    prefix, _data, reason = launcher_prefix(config)
    if prefix is None:
        if reason != "runtime_unreadable":
            return False
        # That reason stands for two states. A home with no launcher at all is every checkout, test and
        # CI run: a plain no. Anything else under it could not be read.
        return None if _launcher_there(config) else False
    try:
        # Not strict: code inside an archive has no file of its own to follow, and lies where its path says.
        return code.resolve().is_relative_to(prefix)
    except OSError:
        return None


def version_said(config: paths.HarnessPaths) -> str:
    """The commit that the command which asks was built from, in words. Code that is not the installed one says where it lies."""
    found = installed(config)
    if found.prefix is None or runs_from_installed(config, Path(__file__)) is not True:
        there = f". Installed here is {found.revision[:12]}" if found.revision else ""
        return f"out of {Path(__file__).resolve().parent}, which is not an installed version{there}"
    if not found.revision:
        return f"installed, but its commit is not known ({found.reason})"
    since = (found.prefix / "release.json").stat().st_mtime
    return f"{found.revision[:12]}, installed {time.strftime('%Y-%m-%d %H:%M', time.localtime(since))}"


def finished(config: paths.HarnessPaths) -> Path:
    """Written each time that everything which belongs to an installation was put in place (`harness_cli.always`)."""
    return config.state / "always" / "put"


def unfinished(config: paths.HarnessPaths) -> bool:
    """Whether nobody has done that since this release was installed. An installer that is at work gets five minutes."""
    prefix, _data, _reason = launcher_prefix(config)
    if prefix is None:
        return False
    try:
        installed_at = (prefix / "release.json").stat().st_mtime
        with suppress(FileNotFoundError):
            if finished(config).stat().st_mtime >= installed_at:
                return False
    except OSError:
        return False
    return time.time() - installed_at > 300


def finish(config: paths.HarnessPaths) -> None:
    """Have the installed release put in place what an installer that ended too early has left out. Nobody waits for it, and it
    is tried once an hour at most. An entry of a hook can still run the release from before, so this asks for the new one."""
    prefix, _data, _reason = launcher_prefix(config)
    if prefix is None or not unfinished(config):
        return
    tried = finished(config).with_name("tried")
    with suppress(FileNotFoundError):
        if time.time() - tried.stat().st_mtime < 3600:
            return
    config.ensure_state_dir(tried.parent)
    files.atomic_write(tried, b"")
    subprocess.Popen(
        [str(prefix / "bin/python"), "-I", "-B", "-c", "from harness_cli.always import alone; alone()"],
        **dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL),
        cwd="/",
        start_new_session=True,
    )  # fmt: skip
