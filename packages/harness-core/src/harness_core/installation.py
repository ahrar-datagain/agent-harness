import os
import re
import stat
import time
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from harness_core import files, paths, processes
from harness_core.errors import HarnessError

REVISION = re.compile("(?:[0-9a-f]{40}|[0-9a-f]{64})")


class Installation(NamedTuple):
    prefix: Path | None
    revision: str | None
    reason: str | None


def _names_runtime(link: Path, roots: tuple[Path, ...]) -> bool:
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
                    return None, None, "runtime_unreadable"
                runs = stat.S_ISREG(found.st_mode) and os.access(launcher.name, os.X_OK, dir_fd=folder)
            if not runs:
                return None, None, "launcher_not_executable"
            return prefix, data, None
        if _names_runtime(link, (data, config.data.absolute())):
            reason = "runtime_linked"
    except OSError, HarnessError:
        reason = "runtime_unreadable"
    return None, None, reason


def installed(config: paths.HarnessPaths) -> Installation:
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
    try:
        os.lstat(config.home / ".local/bin/harness")
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError:
        pass
    return True


def managed(config: paths.HarnessPaths, found: Installation) -> bool:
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
            return Path(os.path.realpath(link)).is_relative_to(data / "runtime") or _names_runtime(link, (data, config.data.absolute()))
    except OSError, RuntimeError:
        pass
    return True


def runs_from_installed(config: paths.HarnessPaths, code: Path) -> bool | None:
    prefix, _data, reason = launcher_prefix(config)
    if prefix is None:
        if reason != "runtime_unreadable":
            return False
        return None if _launcher_there(config) else False
    try:
        return code.resolve(strict=False).is_relative_to(prefix)
    except OSError:
        return None


def trial_store(path: Path, code: Path) -> bool:
    config = paths.resolve()
    if not path.resolve().is_relative_to(config.home):
        account = paths.resolve({})
        if account.home != config.home and _launcher_there(account):
            config = paths.resolve({"HOME": str(account.home), "XDG_DATA_HOME": os.environ.get("XDG_DATA_HOME", "")})
    prefix, _, reason = launcher_prefix(config)
    if reason == "unmanaged_launcher" and os.environ.get("XDG_DATA_HOME"):
        config = paths.resolve({"HOME": str(config.home)})
        prefix, _, reason = launcher_prefix(config)
    if prefix is not None:
        return not code.resolve().is_relative_to(prefix)
    return managed(config, Installation(None, None, reason))


def version_said(config: paths.HarnessPaths) -> str:
    found = installed(config)
    if found.prefix is None or runs_from_installed(config, Path(__file__)) is not True:
        there = f". Installed here is {found.revision[:12]}" if found.revision else ""
        return f"out of {Path(__file__).resolve().parent}, which is not an installed version{there}"
    if not found.revision:
        return f"installed, but its commit is not known ({found.reason})"
    from harness_core import words

    since = (found.prefix / "release.json").stat().st_mtime
    return f"{found.revision[:12]}, installed {words.told_at(since, '%Y-%m-%d %H:%M')}"


def finished(config: paths.HarnessPaths) -> Path:
    return config.state / "always" / "put"


def unfinished(config: paths.HarnessPaths) -> bool:
    prefix, _data, _reason = launcher_prefix(config)
    if prefix is None:
        return False
    try:
        record = prefix / "release.json"
        release = files.read_state(record, base=config.data)
        if isinstance(release, dict) and release.get("setup") is True:
            return False
        installed_at = record.stat().st_mtime
        with suppress(FileNotFoundError):
            if finished(config).stat().st_mtime >= installed_at:
                return False
    except OSError, HarnessError:
        return False
    return time.time() - installed_at > 300


def finish(config: paths.HarnessPaths) -> None:
    prefix, _data, _reason = launcher_prefix(config)
    if prefix is None or not unfinished(config):
        return
    tried = finished(config).with_name("tried")
    with suppress(FileNotFoundError):
        if time.time() - tried.stat().st_mtime < 3600:
            return
    config.ensure_state_dir(tried.parent)
    files.atomic_write(tried, b"")
    processes.apart([str(prefix / "bin/python"), "-I", "-B", "-c", "from harness_cli.always import alone; alone()"])
