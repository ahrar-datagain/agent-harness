"""What may go from the temporary folder by itself: leftovers of tests and builds, and the scratch folders of agents.

Only folders that a program names in its own way are looked at. Everything else in there is somebody's, and stays. Each one is
read right before it goes, and it stays if anybody has touched it lately or may be using it: that is asked of the processes, of
the containers, of the conversation it belongs to, and of the keep file of this machine."""

import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import Final, Literal, NamedTuple

from harness_core import disk, disk_cleaners, disk_look, files, paths
from harness_core.errors import HarnessError

__all__ = ["KEEP", "KINDS", "LATELY", "LIMIT_S", "NAME", "Folder", "clean", "found"]

NAME: Final = "temporary-folders"
"""What this one is called among the programs that clean up."""
KEEP: Final = "~/.config/janitor/keep"
"""Lines such as `path /tmp/x 2027-01-31 who why` name what stays until that day."""
LIMIT_S: Final = 10 * 60
_FRESH_S: Final = 30.0
"""So long an answer counts to what is in use. Whatever has lain there for a day is hardly opened in this very moment."""

_REFUSED: Final = {
    "disk_clean_unknown_use": "this machine can't say what is in use",
    "disk_docker_silent": "Docker doesn't answer, so nobody knows which folders its containers have",
}

LATELY: Final = "somebody has touched it lately"

Kind = Literal["pytest", "go", "agent"]
KINDS: Final[dict[str, str]] = {
    "pytest": "Leftovers of pytest",
    "go": "Leftovers of Go tests and builds",
    "agent": "Scratch folders of agents",
}
_PYTEST: Final = re.compile(r"pytest-\d+|garbage-[0-9a-f-]{36}")
_GO: Final = re.compile(r"go-(build|link-?)\d+")
_GO_TEST: Final = re.compile(r"Test[^/]*\d+")
"""Go numbers the folders in it: 001, 002. Nothing else lies there."""
_SESSION: Final = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Folder(NamedTuple):
    path: str
    kind: Kind
    size: int
    # When anything in it was written, moved or read last.
    last: float
    # Why it stays. Empty if it may go.
    why: str


class _Inside(NamedTuple):
    size: int
    last: float
    why: str
    # Folders in which nobody may write, such as those of Go's modules. They have to be opened before they can go.
    shut: tuple[str, ...]


def _inside(path: str, work: bool) -> _Inside:
    """All that lies in it, without ever following a link. A repository counts where somebody may have `work` in it: tests
    make repositories all the time."""
    me, size, last, why = os.getuid(), 0, 0.0, ""
    shut: list[str] = []
    top = os.lstat(path)
    stack = [(path, top)]
    linked: dict[int, int] = {}
    while stack:
        at, info = stack.pop()
        if info.st_uid != me:
            return _Inside(size, last, "a file of another user is in it", ())
        if info.st_dev != top.st_dev:
            return _Inside(size, last, "another disk is mounted in it", ())
        size += info.st_blocks * 512
        # The date of the content can be older than the file: whatever unpacks an archive sets it back.
        last = max(last, info.st_mtime, info.st_ctime)
        if stat.S_ISDIR(info.st_mode):
            if work and (os.path.basename(at) == ".git" or _bare(at)):
                why = "a Git repository is in it"
            if info.st_mode & 0o700 != 0o700:
                shut.append(at)
            with os.scandir(at) as entries:
                stack += [(e.path, e.stat(follow_symlinks=False)) for e in entries]
            continue
        if stat.S_ISREG(info.st_mode):
            # Whoever only reads it needs it as well: a program that starts from there every day.
            last = max(last, info.st_atime)
            if work and os.path.basename(at) == ".git":
                why = "a Git worktree is in it"
        if info.st_nlink > 1:
            linked[info.st_ino] = linked.get(info.st_ino, 0) + 1
            # What has a name elsewhere gives nothing back.
            if linked[info.st_ino] < info.st_nlink:
                size -= info.st_blocks * 512
    return _Inside(size, last, why, tuple(shut))


def _bare(at: str) -> bool:
    return all(os.path.lexists(f"{at}/{name}") for name in ("HEAD", "objects", "refs"))


class _Used(NamedTuple):
    """What may be in use now: each folder with something in it that somebody uses, and conversations that are open."""

    folders: frozenset[str]
    sessions: frozenset[str]
    # Folders that a container has, or that somebody keeps. With them all that lies in them stays.
    whole: tuple[str, ...]

    def why(self, path: str) -> str:
        if path in self.folders:
            return "a program, a container or the keep file has it"
        if any(f"{path}/".startswith(f"{one}/") for one in self.whole):
            return "it lies in a folder that a container or the keep file has"
        if os.path.basename(path) in self.sessions:
            return "its conversation is open"
        return ""


def _used(config: paths.HarnessPaths, temp: str, proc: Path, now: float) -> _Used:
    """Processes of others can't be asked, and a few of one's own neither. Of those only what they were started with counts."""
    names, sessions, spaces = set[str](), set[str](), set[str]()
    # In a list of files a name goes on to the end of its line. What a program was started with is anybody's text, so there
    # it is read in two ways.
    listed = re.compile(rf"(?<=\s){re.escape(temp)}/.*$", re.MULTILINE)
    said = [
        re.compile(rf"{re.escape(temp)}/[^\0{ends}]*") for ends in ("\n", r"\s'\":;,=")
    ]
    from_disk = _source(temp, proc)
    for one in proc.glob("[0-9]*"):
        with suppress(OSError):
            if not _mine(one):
                continue
        for name in ("cwd", "exe"):
            with suppress(OSError):
                names.add(os.readlink(one / name))
        with suppress(OSError):
            for fd in os.scandir(one / "fd"):
                with suppress(OSError):
                    names.add(os.readlink(fd.path))
        with suppress(OSError):
            names.update(listed.findall(_text(one / "maps")))
        for name in ("cmdline", "environ"):
            with suppress(OSError):
                text = _text(one / name)
                for form in said:
                    names.update(form.findall(text))
                if name == "cmdline":
                    sessions.update(_SESSION.findall(text))
        with suppress(OSError):
            space = os.readlink(one / "ns/mnt")
            if space not in spaces:
                spaces.add(space)
                for disk_, source, at in disk_look.mounts(one):
                    names.add(at)
                    # In a sandbox the same folder can have another name.
                    if disk_ == from_disk[0] and source.startswith(from_disk[1]):
                        names.add(from_disk[2] + source[len(from_disk[1]) :])
    # A socket has only a number among the files of a process. Its name stands here, whoever has it.
    with suppress(OSError):
        names.update(listed.findall(_text(proc / "net/unix")))
    whole = [one for one in _containers() if one.startswith(f"{temp}/")]
    whole += _kept(config, now)
    folders: set[str] = set()
    for name in [*names, *whole]:
        # Each folder above it as well, up to the temporary one.
        while name.startswith(f"{temp}/") and name not in folders:
            folders.add(name)
            name = os.path.dirname(name)
    return _Used(frozenset(folders), frozenset(sessions), tuple(whole))


def _text(file: Path) -> str:
    return file.read_bytes().decode("utf-8", "replace")


def _source(temp: str, proc: Path) -> tuple[str, str, str]:
    """The disk that the temporary folder is on, which part of it that is, and what that part is called here."""
    disk_, source, at = max(
        (
            row
            for row in disk_look.mounts(proc / "self")
            if f"{temp}/".startswith(row[2].rstrip("/") + "/")
        ),
        key=lambda row: len(row[2]),
    )
    return disk_, source.rstrip("/"), at.rstrip("/")


def _mine(process: Path) -> bool:
    """What a process of one's own hides, as an agent for keys does, belongs to root in the list. Here it says whose it is."""
    rows = _text(process / "status").splitlines()
    me = next(row for row in rows if row.startswith("Uid:")).split()[1]
    return me == str(os.getuid())


def _containers() -> list[str]:
    """The folders of this machine that containers have, also those that are stopped."""
    try:
        ids = _docker("ps", "--all", "--quiet", "--no-trunc").split()
        form = "{{range .Mounts}}{{.Source}}{{println}}{{end}}"
        said = _docker("inspect", "--format", form, *ids) if ids else ""
    except FileNotFoundError:
        return []
    return [row for row in said.splitlines() if row.startswith("/")]


def _docker(*args: str) -> str:
    try:
        ran = subprocess.run(
            ["docker", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError("disk_docker_silent") from None
    if ran.returncode:
        at = os.environ.get("DOCKER_HOST", "/var/run/docker.sock")
        there = "://" in at or os.path.exists(at)
        # Whoever may not ask it has not started a container with it either. And where none runs there is none.
        if "permission denied" in ran.stderr or not there:
            raise FileNotFoundError
        raise HarnessError("disk_docker_silent")
    return ran.stdout


def _kept(config: paths.HarnessPaths, now: float) -> list[str]:
    """What the keep file of this machine names. A line whose day can't be read keeps for good."""
    file = Path(str(config.home) + KEEP[1:])
    try:
        rows = file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    found: list[str] = []
    for row in rows:
        kind, at, day, *_ = [*row.split(), "", "", ""]
        if kind == "path" and at.startswith("/"):
            with suppress(ValueError):
                if date.fromisoformat(day) < date.fromtimestamp(now):
                    continue
            found.append(at.rstrip("/"))
    return found


def _sessions(home: Path) -> dict[str, float]:
    """When something was last written in each conversation."""
    found: dict[str, float] = {}
    for file in home.glob(".claude/projects/*/*.jsonl"):
        with suppress(OSError):
            found[file.stem] = max(found.get(file.stem, 0.0), file.stat().st_mtime)
    return found


def _candidates(temp: Path) -> Iterator[tuple[str, Kind]]:
    """Only by the names that the programs give, and only one's own."""
    for top in _folders(temp):
        name = os.path.basename(top)
        if name.startswith("pytest-of-"):
            for run in _folders(top):
                # The link that pytest sets leads to the last run, whose results somebody may want to see.
                last = os.path.realpath(f"{top}/pytest-current")
                if _PYTEST.fullmatch(os.path.basename(run)) and run != last:
                    yield run, "pytest"
        elif _GO.fullmatch(name):
            yield top, "go"
        elif _GO_TEST.fullmatch(name):
            with suppress(OSError):
                if all(re.fullmatch(r"\d{3}", one) for one in os.listdir(top)):
                    yield top, "go"
        elif name == f"claude-{os.getuid()}":
            for project in _folders(top):
                for session in _folders(project):
                    if _SESSION.fullmatch(os.path.basename(session)):
                        yield session, "agent"


def _folders(at: str | Path) -> list[str]:
    """One's own folders in this one. Tests make and remove some all the time."""
    found: list[str] = []
    with suppress(OSError):
        for one in os.scandir(at):
            with suppress(OSError):
                info = one.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
                    found.append(one.path)
    return found


def _days(kind: Kind, path: str, sessions: dict[str, float]) -> int:
    if kind != "agent":
        return 1
    # Without a conversation it may be over, or go on on another machine. Then something may lie there for somebody.
    return 3 if os.path.basename(path) in sessions else 14


def _look(
    path: str, kind: Kind, sessions: dict[str, float], now: float, used: _Used
) -> tuple[Folder, tuple[str, ...]]:
    try:
        inside = _inside(path, kind == "agent")
    except FileNotFoundError:
        # Somebody is at work in it at this moment.
        return Folder(path, kind, 0, now, LATELY), ()
    except OSError:
        return Folder(path, kind, 0, now, "not all of it can be read"), ()
    last = max(inside.last, sessions.get(os.path.basename(path), 0.0))
    days = _days(kind, path, sessions)
    why = "" if now - last >= days * disk.DAY else LATELY
    why = why or inside.why or used.why(path)
    return Folder(path, kind, inside.size, last, why), inside.shut


def found(
    config: paths.HarnessPaths,
    *,
    apply: bool = False,
    limit_s: float = LIMIT_S,
    temp: Path = Path("/tmp"),
    proc: Path = Path("/proc"),
    now: Callable[[], float] = time.time,
) -> Iterator[Folder]:
    """Each folder that one of the rules is about, and with `apply` what may go is gone when it is named."""
    if not (proc / "self/fd").is_dir():
        # A Mac can't say what is in use.
        raise HarnessError("disk_clean_unknown_use")
    temp = Path(os.path.realpath(temp))
    began, asked = now(), 0.0
    sessions, used = dict[str, float](), _Used(frozenset(), frozenset(), ())
    for path, kind in _candidates(temp):
        if now() - began > limit_s:
            return
        if not 0 <= now() - asked < _FRESH_S:
            sessions = _sessions(config.home)
            used, asked = _used(config, str(temp), proc, now()), now()
        folder, shut = _look(path, kind, sessions, now(), used)
        if apply and not folder.why:
            folder = folder._replace(why=_remove(path, shut))
        yield folder


def _remove(path: str, shut: Iterable[str]) -> str:
    """Why it could not go, or nothing. `rmtree` opens each folder by its number, so no link can lead it elsewhere."""
    try:
        for one in shut:
            os.chmod(one, 0o700)
        shutil.rmtree(path)
    except OSError as error:
        return f"it could not be removed ({error.strerror})"
    return ""


def clean(config: paths.HarnessPaths, now: Callable[[], float] = time.time) -> int:
    """What the timer does once a night, and how much it was. It says of itself what every cleaner says."""
    files.ensure_private_dir(disk.folder(config))
    gone = left = 0
    refused = ""
    try:
        for one in found(config, apply=True, now=now):
            gone += 0 if one.why else one.size
            left += one.size if one.why.startswith("it could not") else 0
    except HarnessError as error:
        refused = _REFUSED.get(error.code, error.code)
    except OSError as error:
        refused = error.strerror or type(error).__name__
    disk_cleaners.report(
        config, NAME, now(), every=disk.DAY, removed=gone, could=left, refused=refused
    )
    return gone
