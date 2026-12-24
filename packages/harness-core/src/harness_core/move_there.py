"""The other end of a move: what happens on the machine that a thread or a project goes to.

This file is sent along and runs there from memory, so it needs nothing of the harness that is installed there, and an
older one does no harm. It imports only what Python brings. The session-start hook uses the same file, so a folder that
nobody has completed yet is completed by the thread that stands in it.

A move lies in a waiting folder of its own until T3 has written the thread here. Up to then nothing that is on this
machine already is changed, and `undo` takes away exactly what this move brought. After that only names are changed:
finished checkouts get their place, and branches their commit. Every step can be repeated.
"""

import contextlib
import fcntl
import filecmp
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import IO, Any, Final, cast
from urllib.parse import quote

NOTE: Final = ".harness-move"
MOVED: Final = "_moved"  # As `radar.MOVED`, which a file that is sent along can't ask.
AREA: Final = "refs/harness-move"
KEPT: Final = "refs/keep/moved"
_BLOCK: Final = 1 << 20
_GIT_S: Final = 900.0
_ZERO: Final = "0" * 40
_OWN: Final = (
    "-c",
    "user.name=harness move",
    "-c",
    "user.email=harness-move@localhost",
)


class No(Exception):
    """Why it does not go on, in one sentence for the person who asked."""


# --- small things ---------------------------------------------------------------------------------------------------


def run_git(
    repo: Path,
    *args: str,
    data: str | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
) -> str:
    """Git without hooks, questions and settings of the caller's own environment."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean |= {"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(env or {})}
    verb = next((one for one in args if one[:1] != "-" and "=" not in one), "")
    fixed = ("core.hooksPath=/dev/null", "core.fsmonitor=false", "gc.auto=0")
    settings = (*fixed, "maintenance.auto=false")
    argv = ["git", *(part for one in settings for part in ("-c", one))]
    try:
        done = subprocess.run(
            [*argv, "-C", str(repo), *args],
            input=data,
            stdin=subprocess.DEVNULL if data is None else None,
            capture_output=True,
            text=True,
            errors="surrogateescape",
            env=clean,
            timeout=_GIT_S,
        )
    except subprocess.TimeoutExpired:
        raise No(f"{repo.name}: git {verb} took too long.") from None
    if check and done.returncode:
        why = (done.stderr.strip().splitlines() or ["no reason given"])[-1]
        raise No(f"{repo.name}: git {verb} failed ({why[:200]}).")
    return done.stdout.rstrip("\n") if not done.returncode else ""


def place(text: str) -> Path:
    """A path as the other machine names it: absolute, or below the home folder with `~/`."""
    return Path.home() / text[2:] if text.startswith("~/") else Path(text)


def state() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "agent-harness"


def _t3() -> Path:
    return Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")


def _private(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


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
def _alone(move: str, seconds: float = 120) -> Generator[None]:
    """One at a time per move: the helper that waits here, the hook of the thread, and whoever takes it back."""
    folder = _private(state() / "arriving")
    with (folder / f".{move}.lock").open("w") as held:
        until = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > until:
                    raise No("Somebody else is still at this move here.") from None
                time.sleep(0.05)
        yield
        if not _stage(move).exists():
            # Whoever still waits for this file finds the move over, with or without it.
            (folder / f".{move}.lock").unlink(missing_ok=True)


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


def _same(one: str | Path, other: str | Path) -> bool:
    """Also if the two have different names for one folder, as with a home folder that is mounted twice."""
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def _projects() -> list[tuple[str, str, str]]:
    rows = _asked(
        "SELECT project_id, workspace_root, title FROM projection_projects WHERE deleted_at IS NULL AND archived_at IS NULL"
    )
    if rows is None:
        raise No(f"T3's list of projects on {socket.gethostname()} can't be read.")
    return [(str(a), str(b), str(c)) for a, b, c in rows]


def _project_id(folder: Path, rows: Iterable[tuple[str, str, str]]) -> str:
    return next((key for key, root, _ in rows if _same(root, folder)), "")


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
    where = f"on {socket.gethostname()}"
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
        "host": socket.gethostname(),
        "environment": _environment(),
        "project": str(project),
        "there": project.is_dir(),
        "project_id": _project_id(project, rows),
        "moved_id": _project_id(moved(project), rows),
        "account": _signed_in(job["account"], job["model"]),
        "free": shutil.disk_usage(_nearest(state())).free,
        "free_notes": [
            shutil.disk_usage(_nearest(_note_place(one, job["home"]))).free
            for one in job["notes"]
        ],
        "repos": repos,
    }


def _about_repo(row: Mapping[str, Any]) -> dict[str, Any]:
    repo = place(row["home"])
    if not is_repo(repo):
        return {"there": False}
    refs = run_git(repo, "for-each-ref", "--format=%(objectname)").split()
    branch = row["branch"]
    return {
        "there": True,
        "refs": sorted(set(refs)),
        "branch": _tip(repo, f"refs/heads/{branch}") if branch else "",
        "used": _used(repo, branch) if branch else "",
    }


def _tip(repo: Path, ref: str) -> str:
    return run_git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)


def _used(repo: Path, branch: str, but: Path | None = None) -> str:
    """The folder that stands on this branch, if there is one."""
    folder = ""
    for line in run_git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            folder = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}" and Path(folder).exists():
            if but is None or not _same(folder, but):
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
    """Receive everything first, then build it in the waiting folder. If anything fails, nothing of it stays."""
    note: dict[str, Any] = job["note"]
    move: str = note["move"]
    if _stage(move).exists():
        undo({"move": move}, source)
    stage = _private(_stage(move))
    write(stage / "note.json", note)
    try:
        for name, size, digest in job["parts"]:
            _take(source, size, stage / name, digest)
        with _alone(move):
            if note["kind"] == "many":
                _threads_folder(Path(note["project"]))
            with ThreadPoolExecutor(4) as pool:
                numbers = range(len(note["repos"]))
                list(pool.map(partial(_build, note, stage), numbers))
            told = _lay_notes(note, stage)
    except BaseException:
        undo({"move": move}, source)
        raise
    return {"notes": told, "moved_id": _moved_id(note)}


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
    if work_tree(folder) != run_git(repo, "rev-parse", f"{row['open']}^{{tree}}"):
        raise No(f"{row['name']}: the files here are not the ones that were sent.")
    run_git(folder, "read-tree", "-m", row["staged"])
    run_git(folder, "update-index", "-q", "--refresh", check=False)


def work_tree(folder: Path) -> str:
    """The files of a checkout as they lie there, as the number of a tree. Its own index stays as it is."""
    index = Path(run_git(folder, "rev-parse", "--absolute-git-dir")) / "index"
    own = index.with_name(f"harness-move-look.{os.getpid()}")
    try:
        shutil.copyfile(index, own)
        env = {"GIT_INDEX_FILE": str(own)}
        run_git(folder, "add", "--all", env=env)
        return run_git(folder, "write-tree", env=env)
    finally:
        own.unlink(missing_ok=True)


def may_have(repo: Path, row: Mapping[str, Any]) -> None:
    """A branch here only ever moves forward. Refused if it holds work that the thread does not have."""
    branch = row["branch"]
    old = _tip(repo, f"refs/heads/{branch}") if branch else ""
    if not old or old == row["commit"]:
        return
    base = run_git(repo, "merge-base", old, row["commit"], check=False)
    if base != old:
        raise No(
            f"{row['name']}: the branch {branch} on {socket.gethostname()} holds other work ({old[:10]})."
        )


def _threads_folder(project: Path) -> None:
    """The empty Git folder beside a project with several repositories, as T3 can only move into a repository."""
    folder = moved(project)
    if not (folder / ".git").exists():
        fresh = folder.with_name(f".{folder.name}.{os.getpid()}")
        shutil.rmtree(fresh, ignore_errors=True)
        run_git(
            project,
            "init",
            "--quiet",
            "--initial-branch=moved",
            "--template=",
            str(fresh),
        )
        _private(fresh / ".git/info")
        (fresh / ".git/info/exclude").write_text("*\n")
        text = f"Threads that move here get their code from ../{project.name}"
        run_git(fresh, *_OWN, "commit", "--quiet", "--allow-empty", "-m", text)
        folder.mkdir(exist_ok=True)
        try:
            (fresh / ".git").rename(folder / ".git")
        except OSError:  # Another move of this project was faster.
            if not (folder / ".git").exists():
                raise
        shutil.rmtree(fresh)
    if not _project_id(folder, _projects()):
        _enter(folder, f"{_title(project)}, moved threads")


def _title(project: Path) -> str:
    return next(
        (title for _, root, title in _projects() if _same(root, project)), project.name
    )


def _enter(folder: Path, title: str) -> None:
    """Make a folder a project of T3 here, with T3's own command."""
    tool = shutil.which("t3") or str(Path.home() / ".local/bin/t3")
    argv = [tool, "project", "add", str(folder), "--title", title]
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise No(
            f"T3 on {socket.gethostname()} did not take the project ({type(error).__name__})."
        ) from None
    if done.returncode and not _project_id(folder, _projects()):
        raise No(f"T3 on {socket.gethostname()} did not take the project {title}.")


# --- notes ----------------------------------------------------------------------------------------------------------


def _note_place(one: str, home: str) -> Path:
    """The same path if it can be there, else the same place below this home folder, else a folder for such notes."""
    path = Path(one)
    if os.access(_nearest(path), os.W_OK | os.X_OK):
        return path
    if path.is_relative_to(home):
        return Path.home() / path.relative_to(home)
    return Path.home() / "moved-notes" / path.relative_to("/")


def _lay_notes(note: Mapping[str, Any], stage: Path) -> list[dict[str, Any]]:
    """Put the notes at their old paths. A file that is here already stays, and ours then lies in `~/moved-notes`."""
    packed, own = stage / "notes.tar", stage / "notes"
    if not packed.exists():
        return []
    with tarfile.open(packed) as tar:
        tar.extractall(own, filter="tar")
    packed.unlink()
    told: list[dict[str, Any]] = []
    fresh: list[str] = []
    jobs: list[tuple[Path, Path]] = []
    for number, one in enumerate(note["notes"]):
        root, target = own / str(number), _note_place(one, note["home"])
        beside = Path.home() / "moved-notes" / note["move"] / str(number)
        other = 0
        for path in _files(root):
            into = target / path.relative_to(root) if path != root else target
            if os.path.lexists(into):
                if _alike(path, into):
                    continue
                other += 1
                into = beside / (path.relative_to(root) if path != root else path.name)
            jobs.append((path, into))
            fresh.append(str(into))
        row = {"from": one, "to": str(target), "other": other}
        told.append(row | ({"beside": str(beside)} if other else {}))
    # Written down before the first one is made, so that taking back finds them all.
    made = {str(up) for one in fresh for up in Path(one).parents if not up.exists()}
    laid = {"files": fresh, "from": [str(a) for a, _ in jobs]}
    write(stage / "laid.json", laid | {"folders": sorted(made, key=len, reverse=True)})
    for path, into in jobs:
        into.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, into, follow_symlinks=False)
    return told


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


def _lift_notes(stage: Path) -> None:
    laid = read(stage / "laid.json")
    for path, into in zip(laid.get("from", []), laid.get("files", []), strict=True):
        if os.path.lexists(into) and _alike(Path(path), Path(into)):
            Path(into).unlink()
    for folder in laid.get("folders", []):
        with contextlib.suppress(OSError):  # Somebody else has put something there.
            Path(folder).rmdir()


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
        _lift_notes(stage)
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
    if thread := note.get("there"):
        rows = _asked(
            "SELECT json_extract(payload_json, '$.worktreePath') FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            thread,
        )
        if rows and rows[0][0]:
            return Path(rows[0][0]), thread
    return None


def _thread_in(folder: Path) -> str:
    rows = _asked(
        "SELECT thread_id FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL AND"
        " CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.worktreePath') END = ?",
        str(folder),
    )
    return str(rows[0][0]) if rows else ""


def arrive(job: Mapping[str, Any], _: IO[bytes]) -> dict[str, Any]:
    """Complete a folder as soon as T3 has written its thread. `there` is the thread, once T3 has named it."""
    move: str = job["move"]
    until = time.monotonic() + job.get("wait", 0)
    while True:
        if told := read(_done(move)):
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


def complete(
    note: Mapping[str, Any], folder: Path, thread: str, patience: float = 120
) -> dict[str, Any]:
    """The code gets its place, the branches their commit, and the old paths lead here."""
    move: str = note["move"]
    with _alone(move, patience):
        if told := read(_done(move)):
            return told
        stage = _stage(move)
        repos = [
            # harness: allow-loop-io one entry per repository of the thread
            _settle(note, number, stage, folder)
            for number in range(len(note["repos"]))
        ]
        if note["kind"] == "many":
            loose = stage / "notes/loose"
            for path in loose.iterdir() if loose.is_dir() else ():
                if not os.path.lexists(folder / path.name):
                    shutil.move(path, folder / path.name)
            _share(Path(note["project"]), folder, note["linked"])
        told = {
            "move": move,
            "at": time.time(),
            "from": note["from"],
            "thread": thread,
            "old_thread": note["thread"],
            "link": _link(thread),
            "environment": _environment(),
            "folder": str(folder),
            "repos": repos,
            "notes": note["notes"],
            "paths": [_lead_here(one, folder) for one in note["old"]],
            "new": True,
        }
        _private(_done(move).parent)
        write(_done(move), told)
        shutil.rmtree(stage)
    return told


def _environment() -> str:
    try:
        return (_t3() / "userdata/environment-id").read_text().strip()
    except OSError:
        return ""


def _link(thread: str) -> str:
    return f"https://app.t3.codes/threads/{_environment()}/{quote(thread, safe='')}"


def _settle(
    note: Mapping[str, Any], number: int, stage: Path, folder: Path
) -> dict[str, Any]:
    row = note["repos"][number]
    repo, move = Path(row["home"]), note["move"]
    said = ""
    target = folder
    if note["kind"] == "many":
        ready, target = stage / "code" / row["name"], folder / row["name"]
        if not target.exists():
            try:
                ready.rename(target)
            except (
                OSError
            ):  # Another disk. Then it is copied, with everything open in it.
                shutil.copytree(ready, target, symlinks=True)
                shutil.rmtree(ready)
        run_git(repo, "worktree", "repair", str(target))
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
        if _same(at, folder):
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


def _ours(link: Path) -> bool:
    """A link of an earlier move whose folder is gone, or was left when its thread moved on."""
    goal = str(link.readlink())
    made = [read(one) for one in (state() / "arrived").glob("*.json")]
    known = f"{MOVED}/" in goal or any(
        one.get("folder") == goal
        and any(str(link) in (x["path"], x.get("at")) for x in one["paths"])
        for one in made
    )
    left = [read(one) for one in (state() / "moves").glob("*.json")]
    return known and (
        not Path(goal).exists()
        or any(one.get("folder") == goal and one.get("stage") == "gone" for one in left)
    )


# --- the thread that arrived -------------------------------------------------------------------------------------------


def welcome(folder: Path) -> str:
    """For the session-start hook: complete this folder if nobody has, and say once where the thread is now."""
    for one in _waiting():
        note = read(one / "note.json")
        if not note or not _is_for(note, folder):
            continue
        try:
            # A session start waits five seconds for its hooks, and then goes on without a word of them.
            complete(note, folder, _thread_in(folder), patience=3)
        except (No, OSError, subprocess.SubprocessError) as error:
            why = str(error) if isinstance(error, No) else type(error).__name__
            return (
                f"STOP: this thread was moved here from {note['from']}, and its folder is NOT complete: {why} "
                f"Nothing is lost, everything is still in {one}. Run `harness move finish {note['move']}` before "
                "anything else, and do no other work here until it says that the folder is complete."
            )
    for path in (state() / "arrived").glob("*.json"):
        # Said on the first day or not at all, so a long list of old moves costs a session nothing.
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > 86400:
                continue
        told = read(path)
        if told.get("new") and _same(told["folder"], folder):
            write(path, told | {"new": False})
            return _hello(told)
    return ""


def _waiting() -> list[Path]:
    try:
        return [one for one in (state() / "arriving").iterdir() if one.is_dir()]
    except OSError:
        return []


def _is_for(note: Mapping[str, Any], folder: Path) -> bool:
    if note["kind"] == "many":
        return read(folder / NOTE).get("move") == note["move"]
    row = note["repos"][0]
    if not is_repo(folder):
        return False
    shared = run_git(
        folder, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False
    )
    branch = run_git(folder, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    head = run_git(folder, "rev-parse", "HEAD", check=False)
    # Another folder can stand on the same branch or commit. Only T3's own mark of an arrived thread tells them apart.
    return (
        _same(shared, Path(row["home"]) / ".git")
        and (head == row["commit"] or bool(branch) and branch == row["branch"])
        and _thread_in(folder).startswith("thread:import:")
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


def _hello(told: Mapping[str, Any]) -> str:
    where = "; ".join(
        f"{one['name']} on {one['branch'] or 'no branch'} at {one['commit'][:10]}, {one['open']} open file(s)"
        for one in told["repos"]
    )
    more = [one["said"] for one in told["repos"] if one["said"]]
    more += (
        [f"Its notes are here: {', '.join(told['notes'])}."] if told["notes"] else []
    )
    more += [f"{one}." for one in old_paths(told["paths"])]
    return " ".join(
        [
            f"You were moved from {told['from']} to {socket.gethostname()}. Your work is here, complete: {where}.",
            *more,
            f"Nobody can write to your old address any more. Begin your answer with your new one: {told['link']} "
            f"(environmentId {told['environment']}, threadId {told['thread']}).",
            "If your last answer said that you were finished or waiting for somebody, say so in one line and end the turn.",
        ]
    )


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
        "host": socket.gethostname(),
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
    """One number for every branch and name of a repository with its commit. What T3 keeps for itself does not count."""
    rows = run_git(
        repo, "for-each-ref", "--format=%(objectname) %(refname)"
    ).splitlines()
    own = [
        one
        for one in rows
        if not one.split(" ", 1)[1].startswith(("refs/t3", "refs/harness-move/"))
    ]
    return hashlib.sha256("\n".join(own).encode()).hexdigest()


def project(job: Mapping[str, Any], source: IO[bytes]) -> dict[str, Any]:
    """Take a project in: receive it beside its place, compare it, and only then give it its name. A folder that is
    already here is never written to. Entering it in T3 and the way back are looked at each time."""
    folder = place(job["project"])
    if job["size"]:
        if os.path.lexists(folder):
            raise No(f"{folder} came to be there in the meantime. Nothing was changed.")
        beside = _private(folder.parent / ".arriving") / folder.name
        shutil.rmtree(beside, ignore_errors=True)
        try:
            with tarfile.open(fileobj=source, mode="r|") as tar:
                tar.extractall(beside, filter="tar")
            for name, digest in job["repos"].items():
                # harness: allow-loop-io one entry per repository of the project
                _whole(beside / name, digest)
            beside.rename(folder)
        except tarfile.TarError, EOFError:
            raise No("The line broke off before everything was there.") from None
        finally:
            shutil.rmtree(beside, ignore_errors=True)
            with contextlib.suppress(OSError):  # Another project is on its way.
                beside.parent.rmdir()
    if not folder.is_dir():
        return {"there": False}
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
            url = f"ssh://{name}{there.replace(' ', '%20')}"
            run_git(repo, "remote", "add", name, url)
    return "ready"


_WORK: Final[dict[str, Callable[[Mapping[str, Any], IO[bytes]], dict[str, Any]]]] = {
    "about": about,
    "prepare": prepare,
    "undo": undo,
    "arrive": arrive,
    "look": look,
    "project": project,
}


def main() -> int:
    """One job from the line, one answer. Whoever asked hears a sentence or the result, never a traceback."""
    source = sys.stdin.buffer
    try:
        job = json.loads(source.readline())
        said = {"ok": _WORK[job["do"]](job, source)}
    except No as no:
        said = {"no": str(no)}
    except Exception as error:
        said = {"no": f"{type(error).__name__} on {socket.gethostname()}.", "bug": True}
    print(json.dumps(said))
    return 0


if __name__ == "__there__":
    sys.exit(main())
