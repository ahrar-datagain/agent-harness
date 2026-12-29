"""What may go from the temporary folder by itself: leftovers of tests and builds, and the scratch folders of agents.

Only folders that a program names in its own way are looked at. Everything else in there is somebody's, and stays. Each one is
read right before it goes, and it stays if anybody has touched it lately or may be using it: that is asked of the processes, of
the containers, of the conversation it belongs to, and of the keep file of this machine."""

import fcntl
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from datetime import date
from pathlib import Path
from typing import Final, Literal, NamedTuple

from harness_core import disk, disk_cleaners, disk_look, paths
from harness_core.errors import HarnessError

__all__ = [
    "KEEP",
    "KINDS",
    "LATELY",
    "LIMIT_S",
    "NAME",
    "Done",
    "Folder",
    "clean",
    "found",
    "hourly",
    "in_use",
    "inside",
]

NAME: Final = "temporary-folders"
"""What this one is called among the programs that clean up."""
KEEP: Final = "~/.config/janitor/keep"
"""Lines such as `path /tmp/x 2027-01-31 who why` name what stays until that day."""
LIMIT_S: Final = 10 * 60
_FRESH_S: Final = {True: 1.0, False: 30.0}
"""How long an answer counts to what is in use: if folders go, and if they are only shown. To ask takes half a second, and
somebody can go on with an old conversation at any moment."""
_KINDS: Final = ("path", "db", "container", "port", "cmd")
"""What a line of the keep file can be about. Only the first is about folders."""

_REFUSED: Final = {
    "disk_clean_unknown_use": "this machine can't say what is in use",
    "disk_docker_silent": "Docker doesn't answer, so nobody knows which folders its containers have",
    "disk_keep_unreadable": f"{KEEP} has a line that nobody can read",
    "disk_clean_at_work": "somebody else clears it at this moment",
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
_STOPPED_S: Final = disk.HOUR
"""So long after its last change a run of pytest may go that was stopped before its end. pytest itself waits three days."""
_SESSION: Final = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Folder(NamedTuple):
    path: str
    kind: Kind
    size: int
    """As far as it was read: not to the end if somebody has touched it lately."""
    last: float
    """When anything in it was written, moved or read last."""
    why: str
    """Why it stays. Empty if it may go."""


class _Inside(NamedTuple):
    size: int
    last: float
    why: str
    shut: tuple[str, ...]
    """Folders in which nobody may write, such as those of Go's modules. They are opened before they go."""
    sockets: frozenset[str]
    """The names of the sockets in it."""


_NOTHING: Final = frozenset[str]()


def inside(
    path: str,
    work: bool,
    until: float,
    unseen: float,
    *,
    counting: set[int] | None = None,
    ends: Callable[[], bool] | None = None,
) -> _Inside:
    """All that lies in it, without ever following a link, or up to the first thing that was touched after `until`. A
    repository counts where somebody may have `work` in it: tests make repositories all the time. `unseen` is how long
    somebody can have read something without Linux writing it down. When counting instead of clearing, a shared file
    counts under its first name, even if its other name is outside this folder. When clearing, what has a name elsewhere gives
    nothing back. The date of the content can be older than the file, because whatever unpacks an archive sets it back. So that
    of the last change counts too. Counting changes no date of reading, and follows no link that has taken the place of a folder
    since its parent was read."""
    me, size, last, why = os.getuid(), 0, 0.0, ""
    shut: list[str] = []
    sockets: set[str] = set()
    top = os.lstat(path)
    if not stat.S_ISDIR(top.st_mode):
        raise NotADirectoryError(path)
    stack = [(path, top)]
    linked: dict[int, int] = {}
    while stack:
        if ends and ends():
            raise TimeoutError
        if last > until:
            return _Inside(size, last, LATELY, (), _NOTHING)
        at, info = stack.pop()
        if info.st_uid != me:
            return _Inside(size, last, "a file of another user is in it", (), _NOTHING)
        if info.st_dev != top.st_dev:
            return _Inside(size, last, "another disk is mounted in it", (), _NOTHING)
        size += info.st_blocks * 512
        last = max(last, info.st_mtime, info.st_ctime)
        if stat.S_ISDIR(info.st_mode):
            if work and (os.path.basename(at) == ".git" or _bare(at)):
                why = "a Git repository is in it"
            if info.st_mode & 0o700 != 0o700:
                shut.append(at)
            if counting is None:
                with os.scandir(at) as entries:
                    stack += [(e.path, e.stat(follow_symlinks=False)) for e in entries]
            else:
                if info.st_ino in counting:
                    return _Inside(
                        size - info.st_blocks * 512, last, "mounted twice", (), _NOTHING
                    )
                counting.add(info.st_ino)
                fd = os.open(
                    at,
                    os.O_RDONLY
                    | os.O_DIRECTORY
                    | os.O_NOFOLLOW
                    | getattr(os, "O_NOATIME", 0),
                )
                try:
                    if not os.path.samestat(info, os.fstat(fd)):
                        raise FileNotFoundError(at)
                    with os.scandir(fd) as entries:
                        for entry in entries:
                            if ends and ends():
                                raise TimeoutError
                            stack.append(
                                (
                                    os.path.join(at, entry.name),
                                    entry.stat(follow_symlinks=False),
                                )
                            )
                finally:
                    os.close(fd)
            continue
        if stat.S_ISREG(info.st_mode):
            # Whoever only reads it needs it too, and Linux notes only the first reading after a change, then one a day: https://man7.org/linux/man-pages/man8/mount.8.html
            again = info.st_atime > max(info.st_mtime, info.st_ctime)
            last = max(last, info.st_atime + (unseen if again else 0))
            if work and os.path.basename(at) == ".git":
                why = "a Git worktree is in it"
        elif stat.S_ISSOCK(info.st_mode):
            sockets.add(os.path.basename(at))
        if info.st_nlink > 1:
            if counting is not None:
                if info.st_ino in counting:
                    size -= info.st_blocks * 512
                counting.add(info.st_ino)
            else:
                linked[info.st_ino] = linked.get(info.st_ino, 0) + 1
                if linked[info.st_ino] < info.st_nlink:
                    size -= info.st_blocks * 512
    return _Inside(size, last, why, tuple(shut), frozenset(sockets))


def _bare(at: str) -> bool:
    return all(os.path.lexists(f"{at}/{name}") for name in ("HEAD", "objects", "refs"))


class _Used(NamedTuple):
    """What may be in use now: each folder with something in it that somebody uses, and conversations that are open."""

    folders: frozenset[str]
    sessions: frozenset[str]
    whole: tuple[str, ...]
    """Folders that a container has, or that somebody keeps. With them all that lies in them stays."""
    sockets: frozenset[str]
    """Sockets that somebody listens on, of which only the last part of the name is known."""
    numbers: frozenset[str]
    """The number of each of one's own Pythons where it runs: in a sandbox that is another one than here."""

    def why(self, path: str, sockets: frozenset[str]) -> str:
        if path in self.folders or sockets & self.sockets:
            return "a program, a container or the keep file has it"
        if any(f"{path}/".startswith(f"{one}/") for one in self.whole):
            return "it lies in a folder that a container or the keep file has"
        if os.path.basename(path) in self.sessions:
            return "its conversation is open"
        return ""


def in_use(config: paths.HarnessPaths, temp: str, proc: Path, now: float) -> _Used:
    """Of the processes of others, and of a few of one's own that hide what they do, only what they were started with
    counts. The others can be asked. They come last, because Docker can take seconds. Everything goes by its real name, and by
    the one that people write down. A container that has the whole machine, to watch it, uses none of it. The name of a socket
    stands in `net/unix`, whoever has it, and as it was given: a program can have been in the folder when it gave it. With each
    name all folders above it count, up to the temporary one."""
    has, keeps = _containers(), _kept(config, now)
    has = [*has, *map(os.path.realpath, has)]
    keeps = [*keeps, *map(os.path.realpath, keeps)]
    whole = [*(one for one in has if one.startswith(f"{temp}/")), *keeps]
    names, sessions, numbers = _named(temp, proc)
    sockets: set[str] = set()
    with suppress(OSError):
        for row in _text(proc / "net/unix").splitlines()[1:]:
            at = [*row.split(None, 7), ""][7]
            if at.startswith("/"):
                names.add(at)
            elif at and not at.startswith("@"):
                sockets.add(os.path.basename(at))
    folders: set[str] = set()
    for name in [*names, *whole]:
        while name.startswith(f"{temp}/") and name not in folders:
            folders.add(name)
            name = os.path.dirname(name)
    return _Used(
        frozenset(folders),
        frozenset(sessions),
        tuple(whole),
        frozenset(sockets),
        frozenset(numbers),
    )


def _named(temp: str, proc: Path) -> tuple[set[str], set[str], set[str]]:
    """The places that any process has or names, the conversations that one was started with, and their numbers. In a list of
    files a name goes on to the end of its line. What a program was started with is anybody's text, so there it is read in two
    ways, and only its first three words say whether it is Python: further on anybody can name a file that ends in `.py`. Only
    the numbers of Pythons count, because in a sandbox somebody else has the low numbers of a run that is over. The same folder
    can have another name in there."""
    names, sessions, spaces, numbers = set[str](), set[str](), set[str](), set[str]()
    listed = re.compile(rf"(?<=\s){re.escape(temp)}/.*$", re.MULTILINE)
    said = [
        re.compile(rf"{re.escape(temp)}/[^\0{ends}]*")
        for ends in ("\n", r"\s'\"`:;,=()\[\]{}<>&|")
    ]
    from_disk = _source(temp, proc)
    for one in proc.glob("[0-9]*"):
        status = program = ""
        with suppress(OSError):
            status = _text(one / "status")
        for name in ("cmdline", "environ"):
            with suppress(OSError):
                text = _text(one / name)
                for form in said:
                    names.update(form.findall(text))
                if name == "cmdline":
                    sessions.update(_SESSION.findall(text))
                    program = " ".join(text.split("\0")[:3])
        if not _mine(status):
            continue
        for name in ("cwd", "exe"):
            with suppress(OSError):
                at = os.readlink(one / name)
                names.add(at)
                program += at if name == "exe" else ""
        if "py" in program:
            inner = re.search(r"^NSpid:.*\s(\d+)$", status, re.MULTILINE)
            numbers.add(inner[1] if inner else one.name)
        with suppress(OSError):
            for fd in os.scandir(one / "fd"):
                with suppress(OSError):
                    names.add(os.readlink(fd.path))
        with suppress(OSError):
            names.update(listed.findall(_text(one / "maps")))
        with suppress(OSError):
            space = os.readlink(one / "ns/mnt")
            if space not in spaces:
                spaces.add(space)
                for disk_, source, at in disk_look.mounts(one):
                    names.add(at)
                    if disk_ == from_disk[0] and source.startswith(from_disk[1]):
                        names.add(from_disk[2] + source[len(from_disk[1]) :])
    return names, sessions, numbers


def _text(file: Path) -> str:
    return file.read_bytes().decode("utf-8", "replace")


def _source(temp: str, proc: Path) -> tuple[str, str, str]:
    """The disk that the temporary folder is on, which part of it that is, and what that part is called here."""
    rows = [
        row
        for row in disk_look.mounts(proc / "self")
        if f"{temp}/".startswith(row[2].rstrip("/") + "/")
    ]
    if not rows:
        raise HarnessError("disk_clean_unknown_use")
    disk_, source, at = max(rows, key=lambda row: len(row[2]))
    return disk_, source.rstrip("/"), at.rstrip("/")


def _mine(status: str) -> bool:
    """What a process of one's own hides, as an agent for keys does, belongs to root in the list. Here it says whose it is."""
    said = re.search(r"^Uid:\s+(\d+)", status, re.MULTILINE)
    return bool(said and said[1] == str(os.getuid()))


def _containers() -> list[str]:
    """The folders of this machine that containers have, also those that are stopped. One of them can have ended in between, so
    they are asked again."""
    form = "{{range .Mounts}}{{.Source}}{{println}}{{end}}"
    for again in (True, True, False):
        try:
            ids = _docker("ps", "--all", "--quiet", "--no-trunc")
            said = _docker("inspect", "--format", form, *ids.split()) if ids else ""
        except FileNotFoundError:
            return []
        except _Failed:
            if again:
                continue
            raise HarnessError("disk_docker_silent") from None
        return [row for row in said.splitlines() if row.startswith("/")]
    raise AssertionError


class _Failed(Exception):
    pass


def _docker(*args: str) -> str:
    """Whoever may not ask it has not started a container with it either, and in Windows' Linux a program of this name can stand
    there that only says that Docker isn't. Any other silence says nothing: containers go on without the service."""
    try:
        ran = subprocess.run(
            ["docker", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError("disk_docker_silent") from None
    if ran.returncode and ("permission denied" in ran.stderr.casefold() or "could not be found in this WSL" in ran.stdout + ran.stderr):  # fmt: skip
        raise FileNotFoundError
    if ran.returncode:
        raise _Failed
    return ran.stdout


def _kept(config: paths.HarnessPaths, now: float) -> list[str]:
    """What the keep file of this machine names. A day that nobody can read never comes. A line that nobody can read stops
    all of it: somebody wanted to keep something. A name can have a space in it, so it goes up to the day. Its first word counts
    as well, because the day can be missing."""
    file = Path(str(config.home) + KEEP[1:])
    try:
        rows = _text(file).splitlines()
    except FileNotFoundError:
        return []
    found: list[str] = []
    for number, row in enumerate(rows, 1):
        kind, rest = [*row.split(None, 1), "", ""][:2]
        if not kind or kind.startswith("#"):
            continue
        rest = rest.strip()
        if kind not in _KINDS or kind == "path" and not rest.startswith(("/", "~/")):
            where = {"line": number}
            raise HarnessError("disk_keep_unreadable", paths=[file], detail=where)
        if kind != "path":
            continue
        said = re.match(r"(.+?)\s+(\d{4}-\d\d-\d\d)(?:\s|$)", rest)
        if said:
            with suppress(ValueError):
                if date.fromisoformat(said[2]) < date.fromtimestamp(now):
                    continue
        for at in {rest.split()[0], said[1] if said else rest}:
            at = str(config.home) + at[1:] if at.startswith("~") else at
            found.append(at.rstrip("/"))
    return found


def _talked(home: Path, name: str) -> float:
    """When something was written last in this conversation, or zero if it isn't on this machine."""
    own = os.environ.get("CLAUDE_CONFIG_DIR", "")
    last = 0.0
    for place in {home / ".claude", Path(own or home / ".claude")}:
        for file in place.glob(f"projects/*/{name}.jsonl"):
            with suppress(OSError):
                last = max(last, file.stat().st_mtime)
    return last


def _candidates(temp: Path) -> Iterator[tuple[str, Kind]]:
    """Only by the names that the programs give, and only one's own. The last run of pytest stays, because somebody may want to
    see its results. An empty folder with Go's name can be anybody's."""
    for top in _folders(temp):
        name = os.path.basename(top)
        if name.startswith("pytest-of-"):
            for run in _folders(top):
                last = os.path.realpath(f"{top}/pytest-current")
                if _PYTEST.fullmatch(os.path.basename(run)) and run != last:
                    yield run, "pytest"
        elif _GO.fullmatch(name):
            yield top, "go"
        elif _GO_TEST.fullmatch(name):
            with suppress(OSError):
                names = os.listdir(top)
                if names and all(re.fullmatch(r"\d{3}", one) for one in names):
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


def _run_of(path: str) -> str:
    """The number of the process that has this run of pytest. It stands in a lock that pytest takes away at its end, so
    whoever finds one has a run that goes on, or one that was stopped hard. Our own look must not count as a reading, and what
    isn't a file of one's own is no lock."""
    how = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_NOATIME", 0)
    try:
        fd = os.open(f"{path}/.lock", how)
    except OSError:
        return ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return ""
        number = os.read(fd, 20).strip()
    except OSError:
        return ""
    finally:
        os.close(fd)
    return number.decode() if number.isdigit() else ""


def _look(
    home: Path,
    path: str,
    kind: Kind,
    now: Callable[[], float],
    ask: Callable[[], _Used],
) -> tuple[Folder, tuple[str, ...]]:
    """`ask` comes last, so that nothing happens between its answer and the end of the folder. If it changes while it is read,
    somebody is at work in it. The number of a run holds it for two days at most, because in another sandbox somebody else can
    have the same one for months: the day of every other run, and the one in which a reading isn't written down. Without a
    conversation it may be over, or go on on another machine, and then something may lie there for somebody. So it stays
    longer."""
    run = _run_of(path) if kind == "pytest" else ""
    age = _STOPPED_S if run else (3 if kind == "agent" else 1) * disk.DAY
    try:
        unseen = 0 if run else disk.DAY
        contents = inside(path, kind == "agent", now() - age, unseen)
    except FileNotFoundError:
        return Folder(path, kind, 0, now(), LATELY), ()
    except OSError:
        return Folder(path, kind, 0, now(), "not all of it can be read"), ()
    size, last, why, shut, sockets = contents
    if now() - last < age:
        return Folder(path, kind, size, last, LATELY), ()
    used = ask()
    if run in used.numbers and now() - last < 2 * disk.DAY:
        return Folder(path, kind, size, last, "its run goes on"), ()
    if kind == "agent":
        talked = _talked(home, os.path.basename(path))
        age = (3 if talked else 14) * disk.DAY
        last = max(last, talked)
    if now() - last < age:
        why = LATELY
    return Folder(path, kind, size, last, why or used.why(path, sockets)), shut


def found(
    config: paths.HarnessPaths,
    *,
    apply: bool = False,
    limit_s: float = LIMIT_S,
    temp: Path = Path("/tmp"),
    proc: Path = Path("/proc"),
    now: Callable[[], float] = time.time,
) -> Iterator[Folder]:
    """Each folder that one of the rules is about, and with `apply` what may go is gone when it is named. Where nobody can say
    what is in use, as on a Mac, it refuses. That is asked even if nothing is old enough today: whoever is told that it works
    should be able to rely on it."""
    if not (proc / "self/fd").is_dir():
        raise HarnessError("disk_clean_unknown_use")
    temp = Path(os.path.realpath(temp))
    began, asked = now(), 0.0
    used: _Used | None = None

    def ask() -> _Used:
        nonlocal asked, used
        if used is None or not 0 <= now() - asked < _FRESH_S[apply]:
            used = in_use(config, str(temp), proc, now())
            asked = now()
        return used

    with _alone(temp) if apply else nullcontext():
        ask()
        for path, kind in _candidates(temp):
            if now() - began > limit_s:
                return
            folder, shut = _look(config.home, path, kind, now, ask)
            if apply and not folder.why:
                folder = folder._replace(why=_remove(path, shut))
            yield folder


@contextmanager
def _alone(temp: Path) -> Generator[None]:
    """One at a time. The lock is on the folder itself, as systemd does it, because on a full disk no new file can be made."""
    fd = os.open(temp, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HarnessError("disk_clean_at_work") from None
        yield
    finally:
        os.close(fd)


def _remove(path: str, shut: Iterable[str]) -> str:
    """Why it could not go, or nothing. `rmtree` opens each folder by its number, so no link can lead it elsewhere."""
    try:
        for one in shut:
            os.chmod(one, 0o700)
        shutil.rmtree(path)
    except OSError as error:
        return f"it could not be removed ({error.strerror})"
    return ""


class Done(NamedTuple):
    gone: int
    left: int
    """What could go and did not."""
    refused: str
    """Why it had to stop."""


def clean(config: paths.HarnessPaths, now: Callable[[], float] = time.time) -> Done:
    gone = left = 0
    refused = ""
    try:
        for one in found(config, apply=True, now=now):
            gone += 0 if one.why else one.size
            left += one.size if one.why.startswith("it could not") else 0
    except HarnessError as error:
        refused = _REFUSED.get(error.code, error.code)
        if line := error.detail.get("line"):
            refused += f", number {line}"
    except OSError as error:
        refused = error.strerror or type(error).__name__
    return Done(gone, left, refused)


def hourly(
    config: paths.HarnessPaths, wanted: bool, now: Callable[[], float] = time.time
) -> None:
    """What the timer does every hour. It says of itself what every cleaner says.
    Nothing that goes wrong with that stops the look that comes after it."""
    done = clean(config, now) if wanted else None
    with suppress(OSError, HarnessError):
        if done:
            disk_cleaners.report(
                *(config, NAME, now()),
                every=disk.HOUR,
                removed=done.gone,
                could=done.left,
                refused=done.refused,
            )
        else:
            disk_cleaners.retire(config, NAME)
