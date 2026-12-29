"""The other end of a move: what happens on the machine that a thread or a project goes to.

This file is sent along and runs there from memory, so it needs nothing of the harness that is installed there, and an
older one does no harm. It imports only what Python brings. The session-start hook uses the same file, so a folder that
nobody has completed yet is completed by the thread that stands in it.

A move lies in a waiting folder of its own until T3 has written the thread here. Up to then nothing outside of it is
changed, apart from hidden names in Git, and `undo` takes away exactly what this move brought. After that `complete` gives
everything its place: checkouts, notes, branches, links. Each thing gets its name only once it is whole, never in
the place of something else, and every step can be repeated.
"""

import contextlib
import errno
import fcntl
import filecmp
import hashlib
import json
import os
import pwd
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from itertools import groupby
from pathlib import Path
from typing import IO, Any, Final, NamedTuple, cast
from urllib.parse import quote

NOTE: Final = ".harness-move"
MOVED: Final = "_moved"  # As `radar.MOVED`, which a file that is sent along can't ask.
AREA: Final = "refs/harness-move"
KEPT: Final = "refs/keep/moved"
_BLOCK: Final = 1 << 20
_GIT_S: Final = 900.0
_ZERO: Final = "0" * 40
# So T3 0.1.17 begins what it adds to a conversation about a thread's helpers, in one or more entries in a row. All of
# them have the time of the move, so they would count as the last answer.
_REPORTS: Final = "Subagents this thread started before it moved"
# A session start takes about 10,000 characters from a hook, and Radar has something to say as well.
_GREETING: Final = 8500
_LISTS: Final = 4000
_QUOTED: Final = 4000
_LEAST: Final = 1000
_ASKED: Final = 500
_UNANSWERED: Final = 4
NAMED: Final = 10
# A session start gives its hooks five seconds, and Radar needs some of them.
_HOOK_S: Final = 2.5
_OWN: Final = (
    "-c",
    "user.name=harness move",
    "-c",
    "user.email=harness-move@localhost",
)


# How every message begins that we write into a thread.
HARNESS: Final = "[harness move] "
_called = ""  # By whoever asked, see `here`.


class No(Exception):
    """Why it does not go on, in one sentence for the person who asked."""


def here() -> str:
    """What people call this machine: the name in the settings of whoever asked. Its own one often says nothing to them."""
    return _called or socket.gethostname()


# --- small things ---------------------------------------------------------------------------------------------------


# An edit can have the old size and modification time. A scan must also check the change time, and must
# re-enter folders whose permissions could have changed since the untracked cache was populated.
SCAN_SETTINGS: Final = (
    "core.trustctime=true",
    "core.checkStat=default",
    "core.untrackedCache=false",
)


def run_git(
    repo: Path,
    *args: str,
    data: str | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    scan: bool = False,
) -> str:
    """Git without hooks, questions and settings of the caller's own environment. And only what a commit says itself of
    its parents counts, as in `leak.repository.offline`, which a file that is sent along can't ask."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean |= {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": "/dev/null/none"}
    clean |= {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(env or {})}
    if scan:
        clean |= {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    verb = next((one for one in args if one[:1] != "-" and "=" not in one), "")
    fixed = ("core.hooksPath=/dev/null", "core.fsmonitor=false", "gc.auto=0")
    settings = (*fixed, "maintenance.auto=false")
    if scan:
        settings += (*SCAN_SETTINGS, "core.splitIndex=false")
    argv = ["git", *(part for one in settings for part in ("-c", one))]
    try:
        done = subprocess.run(
            [*argv, "-C", str(repo), *args],
            # As bytes: a path can have a letter in it that Python would take for the end of a line.
            input=None if data is None else data.encode(errors="surrogateescape"),
            stdin=subprocess.DEVNULL if data is None else None,
            capture_output=True,
            env=clean,
            timeout=_GIT_S,
        )
    except subprocess.TimeoutExpired:
        raise No(f"{repo.name}: git {verb} took too long.") from None
    if scan and (
        done.returncode or any(map(scan_problem, os.fsdecode(done.stderr).split("\n")))
    ):
        # Diagnostics may contain private paths or the output of a filter.
        raise No(
            f"{repo.name}: Git could not check all open files. Check folder access and required filters before moving."
        )
    if check and done.returncode:
        error = done.stderr.decode(errors="surrogateescape").strip()
        why = (error.splitlines() or ["no reason given"])[-1]
        raise No(f"{repo.name}: git {verb} failed ({why[:200]}).")
    said = done.stdout.decode(errors="surrogateescape")
    return said.rstrip("\n") if not done.returncode else ""


_SYSTEM_ERRORS: Final = frozenset(map(os.strerror, errno.errorcode))


def scan_problem(line: str) -> bool:
    """Git can skip a whole folder or just name a tracked file and a system error, yet exit successfully."""
    return line.startswith(
        (
            "warning: could not open directory",
            "warning: unable to access",
            "warning: unable to read",
            "error:",
            "fatal:",
        )
    ) or (": " in line and line.rpartition(": ")[2] in _SYSTEM_ERRORS)


def place(text: str) -> Path:
    """A path as the other machine names it: absolute, or below the home folder with `~/`."""
    return Path.home() / text[2:] if text.startswith("~/") else Path(text)


def state() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "agent-harness"


def t3_home(given: str, home: Path) -> Path:
    """The folder of T3, by T3CODE_HOME and HOME. This is the one place for the whole harness, as `t3_program` is.

    Every agent of T3 inherits T3CODE_HOME. With it a trial in a home of its own would reach the real T3, so that is refused."""
    if not given:
        return home / ".t3"
    place = home / given[2:] if given.startswith("~/") else Path(given)
    own = mine = home.resolve()
    with contextlib.suppress(KeyError):
        own = Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve()
    if mine != own and not (place.is_absolute() and place.resolve().is_relative_to(mine)):  # fmt: skip
        raise No("This HOME is a trial, and T3CODE_HOME leads to a T3 outside of it. Unset T3CODE_HOME.")  # fmt: skip
    return place


def _t3() -> Path:
    return t3_home(os.environ.get("T3CODE_HOME", ""), Path.home())


def _private(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def printable(name: str) -> str:
    """A name in a line of text, as everything that a move says or notes has it. Nothing in it can end the line, and no
    output refuses it: Linux takes any byte in a name, and Python keeps one that is no UTF-8 as half a character."""

    def shown(one: str) -> str:
        code = ord(one)
        if 0xDC80 <= code <= 0xDCFF:
            return f"\\x{code - 0xDC00:02x}"
        return one.encode("unicode_escape", "surrogatepass").decode("ascii")

    return "".join(one if one.isprintable() else shown(one) for one in name)


def write(path: Path, value: object) -> None:
    fresh = path.with_name(f".{path.name}.{os.getpid()}")
    fresh.write_text(json.dumps(value))
    fresh.replace(path)


def read(path: Path) -> dict[str, Any]:
    """What a file of ours says, or nothing if it is not there or was cut off."""
    try:
        found = json.loads(path.read_text())
    except OSError, ValueError:
        return {}
    return cast(dict[str, Any], found) if isinstance(found, dict) else {}


def _stage(move: str) -> Path:
    return state() / "arriving" / move


def _done(move: str) -> Path:
    return state() / "arrived" / f"{move}.json"


@contextlib.contextmanager
def _alone(what: str, seconds: float = 120) -> Generator[None]:
    """One at a time at this thing: a move, a repository, the folder of a project, or the notes of this machine."""
    path = _private(state() / "arriving") / f".{what}.lock"
    until = time.monotonic() + seconds
    while True:
        held = path.open("w")
        with contextlib.suppress(BlockingIOError, FileNotFoundError):
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Whoever had it before has taken the file away. Then what we hold is no longer the lock.
            if os.path.samestat(os.fstat(held.fileno()), path.stat()):
                break
        held.close()
        if time.monotonic() > until:
            raise No(f"Somebody else is at work on this on {here()}.")
        time.sleep(0.05)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)
        held.close()


def _key(place: Path) -> str:
    """One name for a place, however its path is written."""
    return hashlib.sha256(os.path.realpath(place).encode()).hexdigest()[:16]


def _asked(sql: str, *values: object) -> list[tuple[Any, ...]] | None:
    """Rows of T3's own store, read only. None if it cannot be read, or has another form than we know."""
    store = _t3() / "userdata/statev2.sqlite"
    try:
        with contextlib.closing(
            sqlite3.connect(f"{store.as_uri()}?mode=ro", uri=True, timeout=5)
        ) as db:
            return db.execute(sql, values).fetchall()
    except sqlite3.Error:
        return None


def same_place(one: str | Path, other: str | Path) -> bool:
    """Also if the two have different names for one folder, as with a home folder that is mounted twice."""
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def _put(source: Path, target: Path, move: str) -> None:
    """What is ready gets its place, whole or not at all. From another disk it is copied beside it first."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        source.rename(target)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    beside = target.with_name(f".{target.name}.{move}")
    _away(beside)
    try:
        if source.is_dir() and not source.is_symlink():
            shutil.copytree(source, beside, symlinks=True)
        else:
            shutil.copy2(source, beside, follow_symlinks=False)
        beside.rename(target)
    except BaseException:
        _away(beside)
        raise
    _discard(source, move)


def _discard(ready: Path, move: str) -> None:
    """What has its place by now leaves the waiting folder at one stroke, so half of it is never taken for something."""
    gone = _stage(move) / f"gone-{secrets.token_hex(4)}"
    ready.rename(gone)
    _away(gone)


def _away(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _projects() -> list[tuple[str, str, str]]:
    rows = _asked(
        "SELECT project_id, workspace_root, title FROM projection_projects WHERE deleted_at IS NULL AND archived_at IS NULL"
    )
    if rows is None:
        raise No(f"T3's list of projects on {here()} can't be read.")
    return [(str(a), str(b), str(c)) for a, b, c in rows]


def _project_id(folder: Path, rows: Iterable[tuple[str, str, str]]) -> str:
    return next((key for key, root, _ in rows if same_place(root, folder)), "")


def moved(project: Path) -> Path:
    """Where T3 puts the threads that come to a project with several repositories."""
    return project.with_name(project.name + MOVED)


def is_repo(folder: Path) -> bool:
    return (folder / ".git").exists() and not folder.is_symlink()


# --- questions ------------------------------------------------------------------------------------------------------


def _nearest(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


def _signed_in(instance: str, model: str) -> str:
    """Why an agent of this account could not answer here. Empty if it can."""
    seen = read(_t3() / "caches" / f"{instance}.json")
    where = f"on {here()}"
    if not seen or not seen.get("enabled") or not seen.get("installed"):
        return f"The account {instance} is not set up {where}."
    auth: dict[str, Any] = seen.get("auth") or {}
    if auth.get("status") == "unauthenticated":
        return f"Nobody is signed in to {instance} {where}."
    offered: list[dict[str, Any]] = seen.get("models") or []
    if model and offered and not any(one.get("slug") == model for one in offered):
        return f"The model {model} is not there with {instance} {where}."
    return ""


def about(job: Mapping[str, Any], _: IO[bytes]) -> dict[str, Any]:
    """All that has to be known before anything is sent. Changes nothing."""
    project = place(job["project"])
    rows = _projects()
    with ThreadPoolExecutor(8) as pool:
        repos = list(pool.map(_about_repo, job["repos"]))
    return {
        "home": str(Path.home()),
        "host": here(),
        "environment": _environment(),
        "project": str(project),
        "there": project.is_dir(),
        "project_id": _project_id(project, rows),
        "moved_id": _project_id(moved(project), rows),
        "account": _signed_in(job["account"], job["model"]),
        "free": min(
            shutil.disk_usage(_nearest(one)).free
            for one in (
                state(),
                project,
                _t3() / "worktrees",
                *(_note_place(one, job["home"]) for one in job["notes"]),
            )
        ),
        "finishes": not job.get("card") or _says(b"finish", "move"),
        "reaches": _reaches(job.get("lead", "")),
        "knows": bool(job.get("lead")) and _says(b"also a helper's", "move", "thread"),
        "repos": repos,
    }


def t3_owns_store(place: Path) -> bool:
    """Whether a T3 holds the store in this folder. It keeps this lock as long as it runs, and a client that gets it may
    change the store (`serverOwnership.ts`). It is only looked at, as T3's own `isServerOwnershipHeld` does."""
    lock = (place / "server-owner.sqlite").resolve().as_uri() + "?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(lock, uri=True, timeout=0)) as db:
            db.execute("SELECT 1 FROM sqlite_schema").fetchone()
    except sqlite3.OperationalError as exc:
        return exc.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
    return False


def running_t3() -> str:
    """The program file of the T3 that runs for this home. Empty if none runs or nobody can say which it is.

    A standalone server is its own command. For the desktop app use the launcher it writes at startup, since running
    the app itself would open another window. Linux marks an executable removed during an update as deleted."""
    home = _t3()
    data = home / "userdata"
    pid = read(data / "server-runtime.json").get("pid")
    if type(pid) is not int or pid <= 0:
        return ""
    try:
        if sys.platform == "linux":
            name = os.readlink(f"/proc/{pid}/exe")
        else:
            ask = ["ps", "-o", "comm=", "-p", str(pid)]
            done = subprocess.run(ask, stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)  # fmt: skip
            name = done.stdout.decode(errors="replace").strip()
        if not name or name.endswith(" (deleted)"):
            return ""
        # Even another home's t3 can inherit a stopped server's process number.
        if not t3_owns_store(data):
            return ""
        if Path(name).name != "t3":
            name = str(home / "bin/t3")
    except OSError, ValueError, sqlite3.Error, subprocess.SubprocessError:
        return ""
    if os.path.isabs(name) and os.path.isfile(name) and os.access(name, os.X_OK):
        return name
    return ""


def t3_program() -> str:
    """Which `t3` is asked. This is the one place for the whole harness, because this file has to do without the rest of it.

    The one in the path can be older than the T3 that runs, for example if that came with an app. It refuses the newer store then,
    and nothing reaches a thread. So it only counts where no T3 runs."""
    return running_t3() or shutil.which("t3") or str(Path.home() / ".local/bin/t3")


def _reaches(environment: str) -> bool:
    """Whether a thread here can write to one on that machine. Without its number nobody can."""
    if not environment or environment == _environment():
        return bool(environment)
    try:
        done = subprocess.run(
            [t3_program(), "environment", "list", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        linked = json.loads(done.stdout)
        return any(
            one["environmentId"] == environment and one["access"] == "full-access"
            for one in linked
        )
    except OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError:
        return False


def asks(thread: str) -> bool:
    """Whether a question of this thread to a person is open. T3 takes the next message that its command sends for the
    answer. Its run counts as running all the while, so only T3's list of questions says it."""
    rows = _asked(
        "SELECT 1 FROM orchestration_v2_projection_runtime_requests"
        " WHERE thread_id = ? AND kind = 'user_input' AND status = 'pending'",
        thread,
    )
    if rows is None:
        raise No(f"T3's list of open questions on {here()} can't be read.")
    return bool(rows)


def tell(job: Mapping[str, Any], _: IO[bytes] | None = None) -> dict[str, Any]:
    """A message from the harness into a thread of this machine. It wakes a thread that rests."""
    thread, text = job["thread"], job["text"]
    if thread.startswith("-") or not text.startswith(HARNESS):
        raise No("This is no message from the harness to a thread.")
    if asks(thread):
        raise No("it waits for an answer from a person")
    try:
        done = subprocess.run(
            [t3_program(), "thread", "send", thread, "-"],
            input=text.encode(errors="backslashreplace"),
            capture_output=True,
            timeout=40,
        )
    except OSError, subprocess.SubprocessError:
        raise No(f"T3 on {here()} does not answer.") from None
    if done.returncode:
        raise No(f"T3 on {here()} did not take a message for it.")
    return {}


def _says(what: bytes, *command: str) -> bool:
    """What the harness that is installed here can do, by the help of a command. One that knows `finish` completes a
    folder when its thread begins, and without it an agent that comes by a click would find an empty one. One that takes
    helpers tells a thread that arrives who its lead is."""
    tool = shutil.which("harness") or str(Path.home() / ".local/bin/harness")
    try:
        done = subprocess.run(
            [tool, *command, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return not done.returncode and what in b" ".join(done.stdout.split())


def _about_repo(row: Mapping[str, Any]) -> dict[str, Any]:
    repo = place(row["home"])
    if not is_repo(repo):
        return {"there": False}
    branch = row["branch"]
    return {
        "there": True,
        "refs": sorted({one.split(" ", 1)[0] for one in _names(repo)}),
        "branch": _tip(repo, f"refs/heads/{branch}") if branch else "",
        "used": _used(repo, branch) if branch else "",
    }


def _names(repo: Path) -> list[str]:
    """Every branch and name with its commit. Those of T3 and of a move that is under way are gone again soon, so what
    only they hold is not here."""
    rows = run_git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    return [
        one
        for one in rows.splitlines()
        if not one.split(" ", 1)[1].startswith(("refs/t3", f"{AREA}/"))
    ]


def _tip(repo: Path, ref: str) -> str:
    return run_git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)


def worktrees(repo: Path) -> list[str]:
    return run_git(repo, "worktree", "list", "--porcelain", "-z").split("\0")


def _used(repo: Path, branch: str, but: Path | None = None) -> str:
    """The folder that stands on this branch, if there is one."""
    folder = ""
    for line in worktrees(repo):
        if line.startswith("worktree "):
            folder = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and Path(folder).exists():
            if but is None or not same_place(folder, but):
                return folder
    return ""


# --- getting everything ready ----------------------------------------------------------------------------------------


def _take(source: IO[bytes], size: int, into: Path, digest: str) -> None:
    seen = hashlib.sha256()
    with into.open("wb") as out:
        while size:
            block = source.read(min(size, _BLOCK))
            if not block:
                raise No("The line broke off before everything was there.")
            seen.update(block)
            out.write(block)
            size -= len(block)
    if seen.hexdigest() != digest:
        raise No("What arrived is not what was sent.")


def prepare(job: Mapping[str, Any], source: IO[bytes]) -> dict[str, Any]:
    """Receive everything first, then build it in the waiting folder, and nowhere else. If anything fails, nothing of it
    stays."""
    note: dict[str, Any] = job["note"]
    move: str = note["move"]
    if _stage(move).exists():
        undo({"move": move}, source)
    stage = _private(_stage(move))
    # Who arrived before this move began is somebody else, also on the same branch.
    write(
        stage / "note.json",
        note | {"before": [one[0] for one in _imported("thread:import:*")]},
    )
    try:
        for name, size, digest in job["parts"]:
            _take(source, size, stage / name, digest)
        with _alone(move):
            if not read(stage / "note.json"):
                raise No("The move was taken back in the meantime.")
            if note["kind"] == "many":
                _threads_folder(Path(note["project"]))
            with ThreadPoolExecutor(4) as pool:
                numbers = range(len(note["repos"]))
                list(pool.map(partial(_build, note, stage), numbers))
            _unpack_notes(stage)
    except BaseException:
        undo({"move": move}, source)
        raise
    return {"moved_id": _moved_id(note)}


def _moved_id(note: Mapping[str, Any]) -> str:
    if note["kind"] != "many":
        return ""
    return _project_id(moved(Path(note["project"])), _projects())


def _fetch(repo: Path, bundle: Path, area: str) -> None:
    """Git checks what it fetched against every folder of the repository, and fails while somebody just makes one: another
    thread that arrives, or a new one of T3. A moment later it works."""
    quiet = ("--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
    for wait in (0.2, 0.5, 1.5, 0):
        try:
            # harness: allow-loop-io the same fetch again, four times at most
            run_git(repo, "fetch", *quiet, str(bundle), f"+{area}/*:{area}/*")
            return
        except No:
            if not wait:
                raise
            time.sleep(wait)


def _build(note: Mapping[str, Any], stage: Path, number: int) -> None:
    """One repository: its commits under hidden names, and for a project of several the finished checkout."""
    row = note["repos"][number]
    repo, area = Path(row["home"]), f"{AREA}/{note['move']}/{number}"
    bundle = stage / f"{number}.bundle"
    if bundle.exists():
        _fetch(repo, bundle, area)
        bundle.unlink()
    wanted: dict[str, str] = {
        "commit": row["commit"],
        "open": row["open"],
        "staged": row["staged"],
        **{f"named-{one}": one for one in row["named"]},
    }
    # What was here before was not sent again, so it has no name yet.
    lines = "".join(f"update {area}/{key} {one}\n" for key, one in wanted.items())
    run_git(repo, "update-ref", "--stdin", data=lines)
    may_have(repo, row)
    if note["kind"] != "many":
        return
    folder = stage / "code" / row["name"]
    folder.parent.mkdir(exist_ok=True)
    run_git(
        repo,
        "worktree",
        "add",
        "--quiet",
        "--detach",
        "--no-checkout",
        str(folder),
        row["commit"],
    )
    run_git(folder, "read-tree", "--reset", "-u", row["open"])
    if not _whole_tree(folder, row):
        raise No(f"{row['name']}: the files here are not the ones that were sent.")
    run_git(folder, "read-tree", "-m", row["staged"])
    run_git(folder, "update-index", "-q", "--refresh", check=False)


def _whole_tree(folder: Path, row: Mapping[str, Any]) -> bool:
    return work_tree(folder) == run_git(folder, "rev-parse", f"{row['open']}^{{tree}}")


@contextlib.contextmanager
def private_index(folder: Path) -> Generator[dict[str, str]]:
    """Each look has its own index, also for two looks in the same process."""
    index = Path(run_git(folder, "rev-parse", "--absolute-git-dir")) / "index"
    if not index.is_file(follow_symlinks=False):
        raise No(f"{folder.name}: Git's index could not be checked.")
    with tempfile.TemporaryDirectory(
        dir=index.parent, prefix="harness-move-"
    ) as directory:
        # With its time, or Git takes a file for unchanged that was written in the second it was staged.
        own = Path(directory) / "index"
        shutil.copy2(index, own, follow_symlinks=False)
        if not own.is_file(follow_symlinks=False):
            raise No(f"{folder.name}: Git's index changed during the scan.")
        yield {"GIT_INDEX_FILE": str(own)}


def work_tree(folder: Path, *, before_write: Callable[[], None] | None = None) -> str:
    """The files of a checkout as they lie there, as the number of a tree. Its own index stays as it is."""
    with private_index(folder) as env:
        run_git(folder, "add", "--all", env=env, scan=True)
        if before_write:
            before_write()
        return run_git(folder, "write-tree", env=env, scan=True)


def may_have(repo: Path, row: Mapping[str, Any]) -> None:
    """A branch here only ever moves forward. Refused if it holds work that the thread does not have."""
    branch = row["branch"]
    old = _tip(repo, f"refs/heads/{branch}") if branch else ""
    if not old or old == row["commit"]:
        return
    base = run_git(repo, "merge-base", old, row["commit"], check=False)
    if base != old:
        raise No(
            f"{row['name']}: the branch {branch} on {here()} holds other work ({old[:10]})."
        )


def _threads_folder(project: Path) -> None:
    """The empty Git folder beside a project with several repositories, as T3 can only move into a repository."""
    folder = moved(project)
    with _alone(_key(folder)):
        stands = os.path.lexists(folder)
        if (
            run_git(folder, "ls-files")
            if is_repo(folder)
            else stands and (not folder.is_dir() or any(folder.iterdir()))
        ):
            raise No(
                f"{folder} on {here()} is something else than the empty folder for moved threads that "
                "belongs there. Give it another name first."
            )
        if not is_repo(folder):
            fresh = folder.with_name(f".{folder.name}.{secrets.token_hex(4)}")
            try:
                branch = ("--initial-branch=moved", "--template=")
                run_git(project, "init", "--quiet", *branch, str(fresh))
                _private(fresh / ".git/info")
                (fresh / ".git/info/exclude").write_text("*\n")
                text = f"Threads that move here get their code from ../{project.name}"
                empty = ("commit", "--quiet", "--allow-empty", "-m", text)
                run_git(fresh, *_OWN, *empty)
                fresh.rename(folder)
            finally:
                shutil.rmtree(fresh, ignore_errors=True)
        if not _project_id(folder, _projects()):
            _enter(folder, f"{_title(project)}, moved threads")


def _title(project: Path) -> str:
    return next(
        (title for _, root, title in _projects() if same_place(root, project)),
        project.name,
    )


def _enter(folder: Path, title: str) -> None:
    """Make a folder a project of T3 here, with T3's own command."""
    argv = [t3_program(), "project", "add", str(folder), f"--title={title}"]
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise No(
            f"T3 on {here()} did not take the project ({type(error).__name__})."
        ) from None
    if done.returncode and not _project_id(folder, _projects()):
        raise No(f"T3 on {here()} did not take the project {title}.")


# --- notes ----------------------------------------------------------------------------------------------------------


def _note_place(
    one: str, home: str, old: Iterable[Mapping[str, str]] = (), folder: Path = Path()
) -> Path:
    """The same path if it can be there, else the same place below this home folder, else a folder for such notes. What
    lay in the thread's own folder lies in its new one."""
    path = Path(one)
    for up in (way for row in old for way in (row["path"], row.get("real"))):
        if up and path.is_relative_to(up):
            return folder / path.relative_to(up)
    if os.access(_nearest(path if path.is_dir() else path.parent), os.W_OK | os.X_OK):
        return path
    if path.is_relative_to(home):
        return Path.home() / path.relative_to(home)
    return Path.home() / "moved-notes" / path.relative_to("/")


def _unpack_notes(stage: Path) -> None:
    packed = stage / "notes.tar"
    if packed.exists():
        with tarfile.open(packed) as tar:
            # Our own machine packed it. A link that leads out of the notes is a link there too.
            tar.extractall(stage / "notes", filter="fully_trusted")
        packed.unlink()


def _lay_notes(
    note: Mapping[str, Any], stage: Path, folder: Path
) -> list[dict[str, Any]]:
    """Put the notes at their old paths. A file that is here already stays, and ours then lies in `~/moved-notes`."""
    move, told = note["move"], list[dict[str, Any]]()
    with _alone("notes"):
        for number, one in enumerate(note["notes"]):
            target = _note_place(one, note["home"], note["old"], folder)
            beside = Path.home() / "moved-notes" / move / str(number)
            # harness: allow-loop-io one entry per folder of notes that was named
            _lay(stage / "notes" / str(number), target, beside, move)
            count = sum(1 for _ in _files(beside))
            row = {"from": printable(one), "to": printable(str(target))}
            row |= {"other": count, **({"beside": str(beside)} if count else {})}
            told.append(row)
    return told


def _lay(root: Path, target: Path, beside: Path, move: str) -> None:
    """A file or a folder gets its place. Where there is one already it goes in file by file, and a file that is
    different there stays: ours then lies in `beside`. Whatever a crash left over is done by the next try."""
    if os.path.lexists(root) and not os.path.lexists(target):
        with contextlib.suppress(OSError):  # Then file by file, as far as it goes.
            return _put(root, target, move)
    for path in list(_files(root)):
        inside = path.relative_to(root)
        into = target / inside
        other = beside / (target.name if path == root else inside)
        if os.path.lexists(into) and _alike(path, into):
            path.unlink()
            continue
        if os.path.lexists(into):
            into = other
        try:
            # harness: allow-loop-io one file at a time, as each has its own place
            _put(path, into, move)
        except OSError:  # A file where a folder should be, or no right to write there.
            _put(path, other, move)


def _files(root: Path) -> Generator[Path]:
    if root.is_symlink() or not root.is_dir():
        if os.path.lexists(root):
            yield root
        return
    for folder, below, names in root.walk():
        yield from (folder / name for name in names)
        yield from (folder / name for name in below if (folder / name).is_symlink())


def _alike(one: Path, other: Path) -> bool:
    if one.is_symlink() or other.is_symlink():
        both = one.is_symlink() and other.is_symlink()
        return both and one.readlink() == other.readlink()
    return other.is_file() and filecmp.cmp(one, other, shallow=False)


# --- taking back ------------------------------------------------------------------------------------------------------


def undo(job: Mapping[str, Any], _: IO[bytes]) -> dict[str, Any]:
    """Take away what this move brought. Never after the thread has arrived."""
    move: str = job["move"]
    with _alone(move):
        stage = _stage(move)
        note = read(stage / "note.json")
        if _done(move).exists() or (note and _arrived(note)):
            raise No("The thread has arrived there, so nothing was taken back.")
        if not stage.exists():
            return {"undone": False}
        for number, row in enumerate(note.get("repos", [])):
            # harness: allow-loop-io one entry per repository of the thread
            _drop(Path(row["home"]), move, number, stage / "code" / row["name"])
        shutil.rmtree(stage)
    return {"undone": True}


def _drop(repo: Path, move: str, number: int, folder: Path | None) -> None:
    if not is_repo(repo):
        return
    if folder is not None and folder.exists():
        run_git(repo, "worktree", "remove", "--force", "--force", str(folder))
    names = run_git(
        repo, "for-each-ref", "--format=delete %(refname)", f"{AREA}/{move}/{number}/"
    )
    if names:
        run_git(repo, "update-ref", "--stdin", data=names + "\n")


# --- arriving ---------------------------------------------------------------------------------------------------------


def _arrived(note: Mapping[str, Any]) -> tuple[Path, str] | None:
    """The folder that T3 made for this move, and its thread. The thread is empty while T3 is still writing it."""
    if note["kind"] == "many":
        area = moved(Path(note["project"])) / ".git/worktrees"
        for head in area.glob("*/HEAD"):
            with contextlib.suppress(OSError):
                if head.read_text().strip() == f"ref: refs/heads/{note['label']}":
                    link = (head.parent / "gitdir").read_text().strip()
                    folder = Path(link).parent
                    if (folder / NOTE).exists():
                        return folder, _thread_in(folder)
        return None
    there = note.get("there")
    for thread, folder in _imported(there or "thread:import:*"):
        if there or _is_for(note, folder):
            return folder, thread
    return None


def _imported(which: str) -> list[tuple[str, Path]]:
    """Threads that T3 has written here for another machine, and their folders."""
    rows = _asked(
        "SELECT thread_id, json_extract(payload_json, '$.worktreePath') FROM orchestration_v2_projection_threads"
        " WHERE thread_id GLOB ? AND deleted_at IS NULL AND json_valid(payload_json)",
        which,
    )
    return [(str(one[0]), Path(one[1])) for one in rows or () if one[1]]


def _thread_in(folder: Path) -> str:
    """The thread that arrived in this folder. T3 may write its place by another name of the home folder."""
    threads = _imported("thread:import:*")
    return next((one for one, place in threads if same_place(place, folder)), "")


def _over(move: str) -> dict[str, Any]:
    """What was said when this move was complete. Whoever died right after that has left its waiting folder."""
    if told := read(_done(move)):
        shutil.rmtree(_stage(move), ignore_errors=True)
    return told


def arrive(job: Mapping[str, Any], _: IO[bytes]) -> dict[str, Any]:
    """Complete a folder as soon as T3 has written its thread. `there` is the thread, once T3 has named it."""
    move: str = job["move"]
    until = time.monotonic() + job.get("wait", 0)
    while True:
        if told := _over(move):
            return told
        note = read(_stage(move) / "note.json")
        if not note:
            raise No("There is nothing of this move on that machine.")
        note |= {"there": job["there"]} if job.get("there") else {}
        found = _arrived(note)
        if found and (found[1] or job.get("there")):
            return complete(note, found[0], job.get("there") or found[1])
        if time.monotonic() >= until:
            raise No("T3 has not made a folder for this thread there yet.")
        time.sleep(0.02)


def complete(note: Mapping[str, Any], folder: Path, thread: str) -> dict[str, Any]:
    """The code and the notes get their place, the branches their commit, and the old paths lead here."""
    global _called
    _called = _called or note.get("to", "")
    move: str = note["move"]
    with _alone(move):
        if told := _over(move):
            return told
        stage, numbers = _stage(move), range(len(note["repos"]))
        with ThreadPoolExecutor(4) as pool:
            repos = list(pool.map(partial(_settle, note, stage, folder), numbers))
        if note["kind"] == "many":
            loose = stage / "notes/loose"
            for path in sorted(loose.iterdir()) if loose.is_dir() else ():
                other = Path.home() / "moved-notes" / move / path.name
                # harness: allow-loop-io one entry per thing beside the repositories
                _lay(path, folder / path.name, other, move)
            _share(Path(note["project"]), folder, note["linked"])
        told = {
            "move": move,
            "at": time.time(),
            "from": note["from"],
            "to": here(),
            "thread": thread,
            "old_thread": note["thread"],
            "link": _link(thread),
            "environment": _environment(),
            "folder": str(folder),
            "repos": repos,
            "laid": _lay_notes(note, stage, folder),
            "stashes": note.get("stashes", []),
            "unseen": note.get("unseen", []),
            "kept": note.get("kept", {}),
            "last": note.get("last", ""),
            "lead": note.get("lead", {}),
            "settled": note.get("settled", False),
            "withdrawn": note.get("withdrawn", []),
            "paths": [_lead_here(one, folder) for one in note["old"]],
            "new": True,
        }
        _private(_done(move).parent)
        write(_done(move), told)
        _over(move)
    return told


def words(job: Mapping[str, Any], _: IO[bytes]) -> dict[str, Any]:
    """Lay down what the owner has said in this thread and what is open of it. The harness here takes it in at the
    thread's next step. One that is too old for that leaves the file for the next one."""
    # Each folder by itself, because `mkdir` makes those above with everybody's rights.
    file = _private(_private(state() / "words") / "arrived") / f"{job['move']}.json"
    about = {key: job[key] for key in ("move", "there", "words")}
    write(file, about | {"at": time.time()})
    file.chmod(0o600)
    return {}


def _environment() -> str:
    try:
        return (_t3() / "userdata/environment-id").read_text().strip()
    except OSError:
        return ""


def _link(thread: str) -> str:
    return f"https://app.t3.codes/threads/{_environment()}/{quote(thread, safe='')}"


def _settle(
    note: Mapping[str, Any], stage: Path, folder: Path, number: int
) -> dict[str, Any]:
    row = note["repos"][number]
    repo, move = Path(row["home"]), note["move"]
    said = ""
    target = folder
    if note["kind"] == "many":
        ready, target = stage / "code" / row["name"], folder / row["name"]
        if ready.exists():
            if not os.path.lexists(target):
                _put(ready, target, move)
            elif _alike(ready / ".git", target / ".git") and _whole_tree(target, row):
                _discard(ready, move)  # Copied from another disk, and then cut off.
            else:
                raise No(f"{target} is something else than what was sent.")
        run_git(repo, "worktree", "repair", str(target))
    with _alone(_key(repo)):
        if note["kind"] == "many":
            said = _give_branch(repo, row, target)
        if row["named"]:
            lines = "".join(f"update {KEPT}/{one} {one}\n" for one in row["named"])
            run_git(repo, "update-ref", "--stdin", data=lines)
        _drop(repo, move, number, None)
    head = run_git(target, "rev-parse", "HEAD", check=False)
    files = run_git(target, "status", "--porcelain", check=False).splitlines()
    return {
        "name": row["name"],
        "branch": run_git(
            target, "symbolic-ref", "--quiet", "--short", "HEAD", check=False
        ),
        "commit": head,
        "open": len([one for one in files if not one.endswith(NOTE)]),
        "right": head == row["commit"],
        "said": said,
    }


def _give_branch(repo: Path, row: Mapping[str, Any], target: Path) -> str:
    """The branch moves to the commit and the checkout onto the branch. No file is touched."""
    branch = row["branch"]
    if not branch:
        return ""
    if other := _used(repo, branch, but=target):
        return f"{branch} is in use in {other}, so this folder stands on the commit without a branch."
    old = _tip(repo, f"refs/heads/{branch}") or _ZERO
    try:
        may_have(repo, row)
    except No as no:
        return f"{no} So this folder stands on the commit without a branch."
    # If Git can't do this, the folder isn't complete, and it is tried again.
    run_git(repo, "update-ref", f"refs/heads/{branch}", row["commit"], old)
    run_git(target, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    return ""


def _share(project: Path, folder: Path, only_read: Sequence[str]) -> None:
    """What lies beside the repositories, such as rules and tools, belongs to all threads. T3 links it, and so do we.
    A repository is linked only if it was before."""
    for entry in project.iterdir():
        if entry.name in only_read or not (
            entry.name == ".git" or (entry / ".git").exists()
        ):
            with contextlib.suppress(FileExistsError):
                (folder / entry.name).symlink_to(entry)


def _lead_here(one: Mapping[str, str], folder: Path) -> dict[str, str]:
    """A link from a path the thread had before. It replaces nothing but a link of ours that leads nowhere any more.

    `home` is the home folder that the path belongs to. Where this machine calls its own one differently, the link lies at
    the same place in there. A session can see that under the other name too, which a line from outside does not.
    """
    old, told = Path(one["path"]), {"path": one["path"], "home": one["home"]}
    places = [old]
    if old.is_relative_to(one["home"]) and one["home"] != str(Path.home()):
        places.append(Path.home() / old.relative_to(one["home"]))
    for at in places:
        if same_place(at, folder):
            return told
        if os.path.lexists(at):
            if not (at.is_symlink() and _ours(at)):
                return told | {"why": "something else is there"}
            at.unlink()
        try:
            at.parent.mkdir(parents=True, exist_ok=True)
            at.symlink_to(folder)
        except OSError:
            continue
        return told if at == old else told | {"at": str(at)}
    return told | {"why": "it can't be made on this machine"}


def _is_at(folder: str, goal: Path) -> bool:
    """Also if the folder is gone, or has another name through a home folder that is a link."""
    return Path(folder) == goal or same_place(folder, goal)


def _ours(link: Path) -> bool:
    """A link that a move made here, by our own record of it, and whose folder is gone or was left again since."""
    goal = link.parent / link.readlink()
    made = [
        one
        for path in (state() / "arrived").glob("*.json")
        for one in [read(path)]
        for row in one.get("paths", [])
        if "why" not in row and str(link) == row.get("at", row["path"])
        if _is_at(one["folder"], goal)
    ]
    if not made:
        return False
    left = [read(one) for one in (state() / "moves").glob("*.json")]
    return not goal.exists() or any(
        one.get("stage") in ("gone", "done") and _is_at(one["folder"], goal)
        for one in left
    )


# --- the thread that arrived -------------------------------------------------------------------------------------------


def welcome(folder: Path) -> str:
    """For the session-start hook: complete this folder if nobody has, and say once where the thread is now.

    The work is done by a process of its own. It goes on if the session has waited long enough for its hooks.
    """
    if note := unfinished(folder):
        if stop := _finish(note):
            return stop
    for path in (state() / "arrived").glob("*.json"):
        # Said on the first day or not at all, so a long list of old moves costs a session nothing.
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > 86400:
                continue
        told = read(path)
        if told.get("new") and same_place(told["folder"], folder):
            said = hello(told)
            write(path, told | {"new": False})
            return said
    return ""


def _finish(note: Mapping[str, Any]) -> str:
    """Let another process complete the folder. Says what the thread has to do if it is not complete in time."""
    move: str = note["move"]
    command, how = f"harness move finish {move}", "is NOT complete"
    # `-I`: from the harness itself, and never from a file of that name in the thread's folder.
    argv = [sys.executable, "-I", "-m", "harness_cli", *command.split()[1:]]
    # The reason goes into a file, as this session start may be over before there is one. Each process has its own.
    why, reason = _stage(move) / f"why.{secrets.token_hex(4)}", ""
    try:
        with why.open("w") as said:
            run = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=said,
                start_new_session=True,
            )
        try:
            run.wait(_HOOK_S)
            reason = why.read_text(errors="replace").strip().rpartition("\n")[2]
        except subprocess.TimeoutExpired:
            # It outlives this session start, and nobody here waits for it any more.
            run.returncode, how = 0, "is being completed right now"
    except OSError as error:  # The disk is full, or the waiting folder has just gone.
        reason = f"{type(error).__name__}."
    if _done(move).exists():  # By this process, or by another one meanwhile.
        return ""
    return (
        f"STOP: this thread was moved here from {note['from']}, and its folder {how}{f': {reason}' if reason else '.'} "
        f"Nothing is lost, everything is still in {_stage(move)}. Run `{command}` before anything else, and do no other "
        "work here until it says that the folder is complete."
    )


def unfinished(folder: Path) -> dict[str, Any]:
    """The note of the move that brought this folder here, if its work has not got its place yet."""
    notes = (read(one / "note.json") for one in _waiting())
    return next(
        (one for one in notes if one and _is_for(one, folder)), dict[str, Any]()
    )


def _waiting() -> list[Path]:
    """The moves to this machine that are not complete."""
    try:
        return [
            one
            for one in (state() / "arriving").iterdir()
            if one.is_dir() and not _done(one.name).exists()
        ]
    except OSError:
        return []


def _is_for(note: Mapping[str, Any], folder: Path) -> bool:
    """Every session asks this for every move that waits, so what is cheap comes first."""
    if note["kind"] == "many":
        return read(folder / NOTE).get("move") == note["move"]
    row = note["repos"][0]
    try:
        said = (folder / ".git").read_text().removeprefix("gitdir: ").strip()
    except OSError, UnicodeDecodeError:
        return False
    if not same_place((folder / said).parent.parent, Path(row["home"]) / ".git"):
        return False
    # Another folder can stand on the same branch or commit. Only T3's own mark of an arrived thread tells them apart.
    thread = _thread_in(folder)
    if not thread or thread in note.get("before", ()):
        return False
    branch = run_git(folder, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    return (bool(branch) and branch == row["branch"]) or row["commit"] == run_git(
        folder, "rev-parse", "HEAD", check=False
    )


def old_paths(rows: Iterable[Mapping[str, str]]) -> list[str]:
    """What there is to say about the paths a thread had before. Nothing about one that simply works."""
    said = [
        f"The old path {one['path']} does not lead to the new folder: {one['why']}"
        for one in rows
        if one.get("why")
    ]
    return said + [
        f"The old path {one['path']} leads to the new folder as {one['at']}"
        for one in rows
        if one.get("at")
    ]


def time_of(at: object) -> datetime | None:
    """A time as T3 writes it. One that can't be read counts for nothing, so it keeps nobody from anything."""
    try:
        when = datetime.fromisoformat(str(at))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _number(at: object, role: str, text: str) -> str:
    """A message as one number, the same on both machines. One whose end T3 has cut off is another one there."""
    when = time_of(at)
    about = f"{when.timestamp():.3f}" if when else str(at)
    return hashlib.sha256(
        f"{about}\0{role}\0{text}".encode(errors="replace")
    ).hexdigest()[:16]


def spoken(thread: str, until: float) -> dict[str, Any]:
    """All that was said in this one thread, as T3 here has it at this moment: a number for each message, made of its time,
    its sender and its text, and how many pictures and notices of T3 itself there are. `gone` is `deleted` or `departed`.
    Raises `No` if that can't be read until then (`time.monotonic`), so that nobody takes a part for the whole.

    T3 marks an entry as deleted before it clears what was said in it. Both are read from one state of the store, so without
    the mark all of it was still there."""
    found: dict[str, Any] = {"said": [], "pictures": 0, "notices": 0, "gone": ""}
    store = _t3() / "userdata/statev2.sqlite"
    messages = "SELECT created_at, role, payload_json FROM orchestration_v2_projection_messages WHERE thread_id = ?"
    entry = (
        "SELECT deleted_at IS NOT NULL, json_extract(payload_json, '$.handoff.state')"
        " FROM orchestration_v2_projection_threads WHERE thread_id = ? AND json_valid(payload_json)"
    )
    try:
        with contextlib.closing(
            sqlite3.connect(f"{store.as_uri()}?mode=ro", uri=True, timeout=5)
        ) as db:
            db.set_progress_handler(lambda: time.monotonic() > until, 10_000)
            db.execute("BEGIN")
            deleted, state = db.execute(entry, (thread,)).fetchone() or (True, "")
            found["gone"] = (
                "deleted" if deleted else "departed" if state == "departed" else ""
            )
            for at, role, raw in db.execute(messages, (thread,)):
                one = json.loads(raw)
                if time.monotonic() > until:
                    raise No(f"its conversation on {here()} is too long to compare")
                found["pictures"] += len(one.get("attachments") or [])
                text = str(one.get("text") or "")
                if one.get("notification") or one.get("delegatedCompletion"):
                    found["notices"] += 1
                elif text.strip():
                    found["said"].append(_number(at, role, text))
    except (sqlite3.Error, ValueError, AttributeError) as error:
        why = f"T3 on {here()} can't be read ({type(error).__name__})"
        raise No(why) from None
    return found


def _spoken(job: Mapping[str, Any], _: IO[bytes]) -> dict[str, Any]:
    """The same for whoever compares it with the old entries. One that can't be read holds up no other one."""
    found: dict[str, Any] = {}
    until = time.monotonic() + job["seconds"]
    for thread in job["threads"]:
        try:
            found[thread] = spoken(thread, until)
        except No as no:
            found[thread] = {"why": str(no)}
    return {"threads": found}


def answers(rows: Iterable[tuple[str, object, str]]) -> list[tuple[datetime, int, str]]:
    """The answers among (role, time, text), each with its place. T3's reports about helpers are none, also those of an
    earlier move."""
    found: list[tuple[datetime, int, str]] = []
    for (role, at), group in groupby(enumerate(rows, 1), lambda one: one[1][:2]):
        when = time_of(at)
        entries = [(place, text) for place, (_, _, text) in group]
        # The beginning of the reports can stand behind their other parts.
        if role != "assistant" or any(text.startswith(_REPORTS) for _, text in entries):
            continue
        found += [
            (when, place, text) for place, text in entries if when and text.strip()
        ]
    return found


class _Stood(NamedTuple):
    """Where the thread stood: about its last answer, the answer, and what nobody has answered."""

    about: str = ""
    quote: str = ""
    still_open: str = ""
    # Its last answer here is the one that the machine it left has seen.
    same: bool = False


def _stood(told: Mapping[str, Any]) -> _Stood:
    """Where the thread stood, in its own words.

    T3 puts messages that never got a number of their own behind all others, however old they are: those that somebody
    took back from the queue, and an answer that was cut off. So the end of the conversation can be old work. Each
    message has kept its time, and that alone counts here.
    """
    thread: str = told["thread"]
    rows = _asked(
        "SELECT role, created_at, json_extract(payload_json, '$.text')"
        " FROM orchestration_v2_projection_messages WHERE thread_id = ?1 AND message_id GLOB ?1 || ':[0-9]*'"
        " ORDER BY message_id",
        thread,
    )
    if rows is None:
        return _Stood(
            "Go by the times in your conversation: T3 can put old messages behind your last answer, and which one that "
            "is can't be read here."
        )
    said = [(str(role), at, str(text or "")) for role, at, text in rows]
    last = max(answers(said), default=None)
    # What the machine it left knew. The thread can have answered once more in the last second, so this is the least.
    known = time_of(told.get("last"))
    if known and (not last or last[0] < known):
        return _Stood(
            f"Your last answer, of {_when(known)}, is NOT in your conversation here: T3 takes along only so much of a "
            f"long one. Read it on {told['from']} before you go on (threadId {told.get('old_thread')}), and take no "
            "older one for it.",
            still_open=_still_open(told, said, (known, len(said))),
        )
    if not last:
        return _Stood(still_open=_still_open(told, said, None), same=True)
    when, place, quote = last
    still_open = _still_open(told, said, (when, place))
    behind = len(said) - place - len(_unanswered(told, said, (when, place), place))
    about = f"Your last answer is of {_when(when)}, entry {place} of {len(said)} in your conversation."
    if behind:
        about += (
            f" T3 put {behind} entries behind it that are OLDER, reports of your helpers, or taken back before you got "
            "them. They are no new work: don't start any of it again."
        )
    return _Stood(about, quote, still_open, same=when == known)


def _when(at: datetime) -> str:
    from harness_core import words

    return words.told_at(at.timestamp(), "%d %b at %H:%M")


def _unanswered(
    told: Mapping[str, Any],
    said: Sequence[tuple[str, object, str]],
    last: tuple[datetime, int] | None,
    behind: int = 0,
) -> list[tuple[datetime, int, str]]:
    """What came after the last answer, by time, apart from what was taken back. `behind`: only from this place on."""
    late = [
        (when, place, text)
        for place, (role, at, text) in enumerate(said, 1)
        if role == "user"
        and (when := time_of(at))
        and (not last or (when, place) > last)
    ]
    # Two can have the same time. What was taken back stands further behind.
    gone = [time_of(one) for one in told.get("withdrawn", ())]
    left: list[tuple[datetime, int, str]] = []
    for one in sorted(late, reverse=True):
        if one[0] in gone:
            gone.remove(one[0])
        elif one[1] > behind:
            left.append(one)
    return left[::-1]


def _still_open(
    told: Mapping[str, Any],
    said: Sequence[tuple[str, object, str]],
    last: tuple[datetime, int] | None,
) -> str:
    asked = _unanswered(told, said, last)
    if not asked:
        return ""
    shown = "; ".join(
        f"entry {place} of {_when(at)}: “{_cut(text, _ASKED)}”"
        for at, place, text in asked[-_UNANSWERED:]
    )
    some = f", the last {_UNANSWERED}" if len(asked) > _UNANSWERED else ""
    after = "after your last answer " if last else ""
    return (
        f"OPEN: {after}you were written to {len(asked)} time(s), and nobody has answered yet{some}: {shown}."
        + (
            ""
            if told.get("last")
            else " One that was taken back from the queue looks the same."
        )
    )


def _cut(text: str, most: int) -> str:
    text = text.strip()
    if len(text) <= most:
        return text
    return (
        f"{text[:most]} […{len(text) - most} more characters stand in the conversation]"
    )


def _about_lead(lead: Mapping[str, Any]) -> str:
    """What changes for a helper: here it stands by itself, and nobody hears of it by T3."""
    said = (
        f"Until now you were a helper. Your lead is “{lead['title']}” (environmentId {lead['environment']}, threadId "
        f"{lead['thread']}). T3 does not tell it any more when you end a turn."
    )
    if lead["why"]:
        return f"{said} Nobody can write to it: {lead['why']}. Report to whoever writes to you."
    if not lead.get("reached"):
        return (
            f"{said} You can't write to it either, as T3 here is not linked with its machine. Say in your last answer "
            "what it has to know."
        )
    return (
        f"{said} So write to it yourself with `t3_thread_send`, once you are finished or if you need something. It "
        "hears your new address without you."
    )


def hello(told: Mapping[str, Any]) -> str:
    """What a thread that has arrived hears, from the session start or from `harness move finish`."""
    where = "; ".join(
        f"{one['name']} on {one['branch'] or 'no branch'} at {one['commit'][:10]}, {one['open']} open file(s)"
        for one in told["repos"]
    )
    where = printable(where)
    lead: Mapping[str, Any] = told.get("lead") or {}
    more = [one["said"] for one in told["repos"] if one["said"]]
    more += [f"{one}." for one in told.get("stashes", [])]
    for one in told.get("laid", []):
        more.append(f"Your notes {one['from']} lie at {one['to']}.")
        if one["other"]:
            more.append(
                f"{one['other']} of these files were here already and are different. Yours lie in {one['beside']}."
            )
    if kept := told.get("kept"):
        named = [f"{path} ({why})" for path, why in kept.items()]
        rest = len(named) - NAMED
        if rest > 0:
            named[NAMED:] = [f"and {rest} more, all in {_done(told['move'])}"]
        more.append(
            f"These files did NOT come along and still lie on {told['from']}: {', '.join(named)}. Whatever you need of "
            "them has to be brought over, by you or by a person."
        )
    more += [f"{one}." for one in told.get("unseen", [])]
    more += [f"{one}." for one in old_paths(told["paths"])]
    lists = " ".join(map(printable, more))
    if len(lists) > _LISTS:
        lists = (
            f"{lists[:_LISTS]} […this list was cut. All of it: {_done(told['move'])}]"
        )
    stood = _stood(told)
    settle = (
        ", call `t3_thread_organize` with `action: settle` (this thread was settled before it moved)"
        if told.get("settled") and stood.same
        else ""
    )
    about = " ".join(
        [
            f"You were moved from {told['from']} to {told.get('to') or here()}. Your code is here, complete: {where}.",
            *([lists] if lists else []),
            f"Nobody can write to your old address any more. Begin your answer with your new one: {told['link']} "
            f"(environmentId {told.get('environment') or _environment()}, threadId {told['thread']}).",
            *([_about_lead(lead)] if lead else []),
            "Something is OPEN, see below. Go on with that."
            if stood.still_open
            else "If your last answer said that you were finished or waiting for somebody, and you were given nothing new "
            f"since, say so in one line{settle} and end the turn.",
        ]
    )
    rest = "\n".join(filter(None, (about, stood.about, stood.still_open)))
    quote = _cut(stood.quote, min(_QUOTED, max(_LEAST, _GREETING - len(rest))))
    parts = (
        about,
        stood.about,
        quote and f"In your last answer you said:\n“{quote}”",
        stood.still_open,
    )
    return "\n".join(filter(None, parts))


# --- looking around, and whole projects ----------------------------------------------------------------------------------


def look(_: Mapping[str, Any], __: IO[bytes]) -> dict[str, Any]:
    """Which projects stand here, and what has not been completed."""
    waiting: list[dict[str, Any]] = []
    for one in _waiting():
        note = read(one / "note.json")
        if note:
            found = _arrived(note)
            row = {key: note[key] for key in ("move", "from", "title")}
            waiting.append(row | {"folder": str(found[0]) if found else ""})
    return {
        "host": here(),
        "projects": [
            {
                "root": root,
                "title": title,
                "stands": Path(root).is_dir(),
                "one": is_repo(Path(root)),
            }
            for _, root, title in _projects()
        ],
        "arriving": waiting,
    }


def refs(repo: Path) -> str:
    """One number for every branch and name of a repository with its commit."""
    return hashlib.sha256("\n".join(_names(repo)).encode()).hexdigest()


def project(job: Mapping[str, Any], source: IO[bytes]) -> dict[str, Any]:
    """Take a project in: receive it beside its place, compare it, and only then give it its name. A folder that is
    already here is never written to. Entering it in T3 and the way back are looked at each time."""
    folder = place(job["project"])
    if job["size"]:
        with _alone(_key(folder), seconds=5):
            _receive(job, folder, source)
    if not folder.is_dir():
        return {
            "there": False,
            "free": shutil.disk_usage(_nearest(folder)).free,
        }
    if not job.get("enter"):
        return {"there": True}
    if not _project_id(folder, _projects()):
        _enter(folder, job["title"])
    many = not is_repo(folder)
    if many:
        _threads_folder(folder)
    return {
        "there": True,
        "folder": str(folder),
        "many": many,
        "back": _way_back(folder, job["from"], job["origin"], many),
    }


def _receive(job: Mapping[str, Any], folder: Path, source: IO[bytes]) -> None:
    mark = state() / "arriving" / f"{_key(folder)}.project"
    if left := read(mark).get("beside"):  # By somebody who died here.
        shutil.rmtree(left, ignore_errors=True)
    if os.path.lexists(folder):
        raise No(f"{folder} came to be there in the meantime. Nothing was changed.")
    beside = folder.with_name(f".{folder.name}.{secrets.token_hex(4)}")
    write(mark, {"beside": str(beside)})
    try:
        beside.mkdir(parents=True)
        with tarfile.open(fileobj=source, mode="r|") as tar:
            # Our own machine packed it. A link that leads out of the project is a link there too.
            tar.extractall(beside, filter="fully_trusted")
        for name, digest in job["repos"].items():
            # harness: allow-loop-io one entry per repository of the project
            _whole(beside / name, digest)
        beside.rename(folder)
    except tarfile.TarError, EOFError:
        raise No("The line broke off before everything was there.") from None
    finally:
        shutil.rmtree(beside, ignore_errors=True)
        mark.unlink(missing_ok=True)


def _whole(repo: Path, digest: str) -> None:
    if refs(repo) != digest:
        raise No(
            f"{repo.name}: the branches changed while they were copied. Try again."
        )
    run_git(repo, "fsck", "--connectivity-only", "--no-dangling", "--no-progress")


def _way_back(folder: Path, name: str, origin: str, many: bool) -> str:
    """Whether this machine reaches the other one, and then a remote with its name in every repository that has none."""
    try:
        argv = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=8", "--", name, "true"]
        reached = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=20
        )
    except OSError, subprocess.SubprocessError:
        return "no_ssh"
    if reached.returncode:
        return "no_ssh"
    for repo in [one for one in folder.iterdir() if is_repo(one)] if many else [folder]:
        # harness: allow-loop-io one entry per repository of the project
        if not run_git(repo, "remote", "get-url", name, check=False):
            there = f"{origin}/{repo.name}" if many else origin
            url = f"ssh://{name}{quote(there)}"
            run_git(repo, "remote", "add", name, url)
    return "ready"


_WORK: Final[dict[str, Callable[[Mapping[str, Any], IO[bytes]], dict[str, Any]]]] = {
    "about": about,
    "prepare": prepare,
    "undo": undo,
    "arrive": arrive,
    "look": look,
    "project": project,
    "tell": tell,
    "words": words,
    "spoken": _spoken,
}


def main() -> int:
    """One job from the line, one answer. Whoever asked hears a sentence or the result, never a traceback."""
    global _called
    source = sys.stdin.buffer
    try:
        job = json.loads(source.readline())
        _called = job.get("called", "")
        said = {"ok": _WORK[job["do"]](job, source)}
    except No as no:
        said = {"no": str(no)}
    except Exception as error:
        said = {"no": f"{type(error).__name__} on {here()}.", "bug": True}
    print(json.dumps(said))
    return 0


if __name__ == "__there__":
    sys.exit(main())
