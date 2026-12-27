"""What may go from the temporary folder by itself, and above all what stays. All names and folders are invented."""

import contextlib
import fcntl
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from tests import t3_tables

import harness_cli
from harness_core import (
    disk,
    disk_clean,
    disk_cleaners,
    disk_look,
    disk_night,
    disk_shm,
    files,
    paths,
)
from harness_core.errors import HarnessError

DAY = 86_400
ONE, TWO = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-000000000000" for n in "12")


def process(
    proc: Path, name: str, mounts: list[tuple[str, str, str]], user: int, *call: str
) -> None:
    """What a process says of itself, where a test can't have one."""
    one = proc / name
    (one / "fd").mkdir(parents=True)
    (one / "ns").mkdir()
    (one / "ns/mnt").symlink_to(f"mnt:[{name}]")
    (one / "status").write_text(f"Name: x\nUid:\t{user}\t0\t0\t0\n")
    (one / "cmdline").write_text("\0".join(call))
    rows = [f"1 1 {disk_} {what} {at} rw - ext4 x rw\n" for disk_, what, at in mounts]
    (one / "mountinfo").write_text("".join(rows))


class Temp:
    """A temporary folder, seen some days from now: nobody can set back when a file was moved."""

    def __init__(self, root: Path, config: paths.HarnessPaths) -> None:
        self.root, self.config = root, config
        self.days = 1.5
        self.agents = root / f"claude-{os.getuid()}/-people-ann-garden"
        self.runs = root / "pytest-of-ann"
        # A machine on which nothing runs. To ask the real one takes half a second each time.
        self.proc = root.parent / "proc"
        process(self.proc, "self", [("8:1", "/", "/")], os.getuid())
        (self.proc / "net").mkdir()

    def file(self, at: Path, text: str = "x") -> Path:
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(text)
        return at

    def now(self) -> float:
        return time.time() + self.days * DAY

    def found(self, **more: Any) -> dict[str, str]:
        """Why each one stays, by its last name."""
        more = {"temp": self.root, "proc": self.proc, "now": self.now, **more}
        rows = disk_clean.found(self.config, **more)
        return {Path(one.path).name: one.why for one in rows}

    def why(self, at: Path) -> str:
        return self.found()[at.name]


@pytest.fixture
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Temp:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("config", "state", "data", "cache"):
        monkeypatch.setenv(f"XDG_{name.upper()}_HOME", str(tmp_path / name))
    programs = tmp_path / "programs"
    programs.mkdir()
    monkeypatch.setenv("PATH", str(programs))
    root = tmp_path / "temp"
    root.mkdir()
    return Temp(root, paths.resolve())


def docker(temp: Temp, text: str) -> None:
    program = temp.root.parent / "programs/docker"
    program.write_text(f"#!/bin/sh\n{text}\n")
    program.chmod(0o755)


# --- What the rules are about ----------------------------------------------------------------------------------------


def test_only_what_the_programs_name_in_their_own_way_goes(temp: Temp) -> None:
    old = [
        temp.file(temp.runs / "pytest-7/test_a0/file"),
        temp.file(temp.runs / f"garbage-{ONE}/file"),
        temp.file(temp.root / "go-build123/b001/file"),
        temp.file(temp.root / "go-link-123/file"),
        temp.file(temp.root / "TestTotal_of,a=b@c.d99/001/file"),
        temp.file(temp.agents / ONE / "scratchpad/file"),
    ]
    stays = [
        temp.file(temp.runs / "pytest-notes/file"),
        temp.file(temp.root / "Tests2026/results"),
        temp.file(temp.root / "Test1/001/file").parent.parent.parent / "Test1/more",
        temp.file(temp.root / "go-builder/file"),
        temp.file(temp.root / "com.google.Chrome.abc/SingletonSocket"),
        temp.file(temp.root / "playwright-artifacts-1/video"),
        temp.file(temp.agents / "notes/file"),
        temp.file(temp.agents / "all.txt"),
        temp.file(temp.root / "tmp.abcdef"),
    ]
    temp.file(stays[2])
    temp.days = 15
    # Nothing goes by looking at it.
    assert set(temp.found().values()) == {""} and all(one.exists() for one in old)
    assert set(temp.found(apply=True).values()) == {""}
    assert not any(one.exists() for one in old)
    assert all(one.exists() for one in stays)
    assert temp.found() == {}


def test_an_empty_folder_with_the_name_of_a_test_is_anybodys(temp: Temp) -> None:
    (temp.root / "TestBackup2026").mkdir()
    assert temp.found() == {}


def test_each_kind_has_its_own_time(temp: Temp) -> None:
    test = temp.file(temp.runs / "pytest-7/file").parent
    known = temp.file(temp.agents / ONE / "scratchpad/file").parent.parent
    other = temp.file(temp.agents / TWO / "scratchpad/file").parent.parent
    said = temp.file(temp.config.home / f".claude/projects/-people-ann/{ONE}.jsonl")
    may: list[set[str]] = []
    for temp.days in (0.9, 1.1, 2.9, 3.1, 13.9, 14.1):
        may.append({name for name, why in temp.found().items() if not why})
    of_test, of_known = {test.name}, {test.name, known.name}
    every = of_known | {other.name}
    assert may == [set(), of_test, of_test, of_known, of_known, every]
    # Whoever still talks there may still need it.
    os.utime(said, (temp.now(), temp.now()))
    assert temp.why(known) == disk_clean.LATELY


def test_conversations_can_lie_elsewhere(
    temp: Temp, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp.file(temp.agents / ONE / "scratchpad/file")
    temp.days = 5
    assert temp.found() == {ONE: disk_clean.LATELY}
    elsewhere = temp.root.parent / "claude"
    temp.file(elsewhere / f"projects/-people-ann/{ONE}.jsonl")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(elsewhere))
    assert temp.found() == {ONE: ""}


def test_what_was_read_or_moved_lately_stays(temp: Temp) -> None:
    now = time.time()
    one = temp.file(temp.runs / "pytest-1/lib/run.py")
    os.utime(one, (now + DAY, now - 900 * DAY))
    # An archive sets the date of its files back to when they were made.
    two = temp.file(temp.runs / "pytest-2/font")
    for at in (two, two.parent):
        os.utime(at, (now - 900 * DAY, now - 900 * DAY))
    assert temp.found() == {"pytest-1": disk_clean.LATELY, "pytest-2": ""}
    temp.days = 0.5
    assert temp.found()["pytest-2"] == disk_clean.LATELY


def test_linux_can_have_seen_a_reading_that_it_did_not_write_down(temp: Temp) -> None:
    now = time.time()
    read = temp.file(temp.runs / "pytest-1/file")
    os.utime(read, (now + 0.1 * DAY, now - DAY))
    temp.file(temp.runs / "pytest-2/file")
    # The next reading is only written down a day after this one, so the last can have been a minute before that.
    assert temp.found() == {"pytest-1": disk_clean.LATELY, "pytest-2": ""}
    temp.days = 2.2
    assert temp.found() == {"pytest-1": "", "pytest-2": ""}


def test_the_last_run_of_pytest_stays(temp: Temp) -> None:
    for number in (1, 2):
        temp.file(temp.runs / f"pytest-{number}/file")
    (temp.runs / "pytest-current").symlink_to(temp.runs / "pytest-2")
    assert temp.found() == {"pytest-1": ""}


def test_a_run_that_was_stopped_goes_after_an_hour_and_one_that_goes_on_stays(
    temp: Temp,
) -> None:
    """pytest writes its number into the lock. In a sandbox that is the number that it has in there."""
    for run, number in enumerate(("71", "72", "7", "1", "74"), 1):
        temp.file(temp.runs / f"pytest-{run}/.lock", number)
    temp.file(temp.runs / "pytest-6/file")
    (temp.runs / "pytest-7").mkdir()
    os.mkfifo(temp.runs / "pytest-7/.lock")
    temp.days = 0.5 / 24
    lock = temp.runs / "pytest-1/.lock"
    read = lock.stat().st_atime_ns
    assert {*temp.found().values()} == {disk_clean.LATELY}
    assert lock.stat().st_atime_ns == read
    temp.days = 2 / 24
    me = os.getuid()
    process(temp.proc, "72", [], me, "python", "-m", "pytest")
    process(temp.proc, "73", [], me, "/x/bin/pytest")
    # Somebody else's, and one's own that runs no Python.
    process(temp.proc, "1", [], me + 1, "/x/python")
    process(temp.proc, "74", [], me, "sleep", "9")
    with (temp.proc / "73/status").open("a") as status:
        status.write("NSpid:\t73\t7\n")
    why = temp.found(apply=True)
    assert {why[f"pytest-{n}"] for n in (1, 4, 5)} == {""}
    assert {why[f"pytest-{n}"] for n in (2, 3)} == {"its run goes on"}
    # Without a lock that can be read it has the day of every other one.
    assert {why[f"pytest-{n}"] for n in (6, 7)} == {disk_clean.LATELY}
    left = {one.name[-1] for one in temp.runs.iterdir()}
    assert left == {"2", "3", "6", "7"}
    # Somebody else can have the same number in another sandbox, for as long as they like.
    temp.days = 3
    assert {*temp.found().values()} == {""}


def test_a_link_leads_nowhere(temp: Temp) -> None:
    kept = temp.file(temp.config.home / "notes/file")
    folder = temp.file(temp.runs / "pytest-1/file").parent
    (folder / "notes").symlink_to(kept.parent)
    (folder / "file2").symlink_to(kept)
    (temp.runs / "pytest-2").symlink_to(kept.parent)
    (temp.root / f"claude-{os.getuid()}").symlink_to(temp.config.home)
    # A link to something that was touched a moment ago says nothing about the folder.
    os.utime(kept, (temp.now(), temp.now()))
    assert temp.found(apply=True) == {"pytest-1": ""}
    assert kept.exists() and not folder.exists()


def test_folders_in_which_nobody_may_write_go_too(temp: Temp) -> None:
    folder = temp.file(temp.root / "TestModules1/001/pkg/mod/file").parent
    folder.chmod(0o500)
    assert temp.found(apply=True) == {"TestModules1": ""}
    assert not folder.exists()


def test_what_cannot_be_read_stays_and_is_named(temp: Temp) -> None:
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    folder = temp.file(temp.runs / "pytest-1/shut/file").parent
    folder.chmod(0)
    try:
        assert temp.found(apply=True) == {"pytest-1": "not all of it can be read"}
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("how", ["folder", "worktree", "bare"])
def test_a_repository_of_an_agent_stays_and_one_of_a_test_goes(
    temp: Temp, how: str
) -> None:
    inside = {
        "folder": ["repo/.git/HEAD"],
        "worktree": ["repo/.git"],
        "bare": ["HEAD", "objects/x", "refs/x"],
    }[how]
    for name in inside:
        temp.file(temp.runs / "pytest-1" / name)
        temp.file(temp.agents / ONE / "scratchpad" / name)
    temp.days = 15
    said = temp.found()
    assert said["pytest-1"] == "" and "a Git " in said[ONE]


def test_what_has_a_name_elsewhere_gives_nothing_back(temp: Temp) -> None:
    one = temp.file(temp.runs / "pytest-1/one", "x" * 200_000)
    two = temp.file(temp.runs / "pytest-1/two", "x" * 100_000)
    os.link(one, temp.root / "elsewhere")
    os.link(two, two.with_name("three"))
    (row,) = disk_clean.found(temp.config, temp=temp.root, proc=temp.proc, now=temp.now)
    assert 100_000 <= row.size < 130_000


# --- Who may be using it ---------------------------------------------------------------------------------------------

USES = {
    "works there": "os.chdir(at)",
    "has a file open": "kept = open(at + '/file')",
    "has only its text in memory": "file = open(at + '/file'); m = mmap.mmap(file.fileno(), 0, prot=mmap.PROT_READ, trackfd=False); file.close()",
    "listens there": "s = socket.socket(socket.AF_UNIX); os.chdir(at); s.bind(at + '/s'); os.chdir('/'); s.listen()",
    "has named a socket from inside": "s = socket.socket(socket.AF_UNIX); os.chdir(at); s.bind(f's{os.getpid()}'); os.chdir('/'); s.listen()",
    "was started with it": "",
    "goes there now and then": "",
}


@pytest.fixture
def short() -> Iterator[Path]:
    """Linux takes no name of a socket with more than 107 characters, and the folder of a full run is longer than that."""
    with tempfile.TemporaryDirectory(prefix="harness-", dir="/var/tmp") as folder:
        yield Path(folder)


@pytest.mark.parametrize("name", ["a, b=c"])
@pytest.mark.parametrize("how", USES)
def test_what_a_program_uses_stays(
    temp: Temp, short: Path, how: str, name: str
) -> None:
    temp.proc, temp.days = Path("/proc"), 2.5
    temp.root, temp.runs = short, short / "pytest-of-ann"
    folder = temp.runs / name
    if name != "pytest-1":
        # Go puts the name of the test into the name of the folder.
        folder = temp.root / f"Test{name}1/001"
    temp.file(folder / "file")
    text = f"import mmap, os, socket, sys; at = sys.stdin.readline().strip(); {USES[how]}\nprint(flush=True); sys.stdin.read()"
    more = {
        "was started with it": [f"--data={folder}/x"],
        "goes there now and then": [f"(cd {folder})&&true"],
    }.get(how, [])
    with subprocess.Popen(
        [sys.executable, "-c", text, *more],
        cwd="/",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as program:
        assert program.stdin and program.stdout
        program.stdin.write(f"{folder}\n")
        program.stdin.flush()
        assert program.stdout.readline(), "the program has begun"
        (why,) = temp.found(apply=True).values()
        assert why == "a program, a container or the keep file has it"
        assert (folder / "file").exists()
        program.stdin.close()
    assert [*temp.found().values()] == [""]


def test_a_socket_counts_by_the_name_that_it_was_given(temp: Temp) -> None:
    for number in (1, 2, 3):
        temp.file(temp.runs / f"pytest-{number}/file")
    at = temp.runs / "pytest-2/s"
    # Its owner had gone into the folder and gave it a short one.
    with socket.socket(socket.AF_UNIX) as one, contextlib.chdir(at.parent):
        one.bind(at.name)
    rows = "Num RefCount Protocol Flags Type St Inode Path\n"
    for name in (f"{temp.runs}/pytest-1/a b", "s", "@pytest-3", ""):
        rows += f"0000000000000000: 00000002 0 00010000 0001 01 4711 {name}\n"
    (temp.proc / "net/unix").write_text(rows)
    said = temp.found()
    assert said["pytest-3"] == "" and said["pytest-1"] == said["pytest-2"] != ""


def test_who_comes_while_others_go_keeps_its_folder(
    temp: Temp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody goes on with an old conversation, or starts a program, while the folders before theirs are removed."""
    temp.proc = Path("/proc")
    for name in (ONE, TWO):
        temp.file(temp.agents / name / "scratchpad/file")
    temp.file(temp.runs / "pytest-1/file")
    temp.file(temp.runs / "pytest-2/file")
    temp.days = 15
    gone: list[str] = []
    programs: list[subprocess.Popen[str]] = []
    remove = shutil.rmtree

    def removes(path: str) -> None:
        gone.append(Path(path).name)
        remove(path)
        if len(gone) > 1:
            return
        for name in {ONE, TWO} - {*gone}:
            said = temp.file(temp.config.home / f".claude/projects/-x/{name}.jsonl")
            os.utime(said, (temp.now(), temp.now()))
        for name in {"pytest-1", "pytest-2"} - {*gone}:
            text = "print(flush=True); input()"
            program = subprocess.Popen(
                [sys.executable, "-c", text, str(temp.runs / name)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            programs.append(program)
            assert program.stdout
            program.stdout.readline()
        # A folder that takes long to remove.
        time.sleep(1.1)

    monkeypatch.setattr(shutil, "rmtree", removes)
    try:
        temp.found(apply=True)
        assert len(gone) == 1
    finally:
        for program in programs:
            program.communicate("\n")


def test_two_do_not_clear_at_once(temp: Temp) -> None:
    folder = temp.file(temp.runs / "pytest-1/file")
    other = os.open(temp.root, os.O_RDONLY)
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        with pytest.raises(HarnessError, match="disk_clean_at_work"):
            temp.found(apply=True)
        assert folder.exists() and temp.found() == {"pytest-1": ""}
    finally:
        os.close(other)
    assert temp.found(apply=True) == {"pytest-1": ""}
    # And the lock is free again.
    assert temp.found(apply=True) == {}


def test_an_open_conversation_keeps_its_folder(temp: Temp) -> None:
    folder = temp.file(temp.agents / ONE / "scratchpad/file")
    temp.proc, temp.days = Path("/proc"), 15
    text = "print(flush=True); input()"
    with subprocess.Popen(
        [sys.executable, "-c", text, "--resume", ONE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as program:
        assert program.stdin and program.stdout
        program.stdout.readline()
        assert temp.found(apply=True) == {ONE: "its conversation is open"}
        program.stdin.close()
    assert folder.exists() and temp.found() == {ONE: ""}


@pytest.mark.parametrize("own_disk", [False, True])
def test_a_folder_with_another_name_in_a_sandbox_stays(
    temp: Temp, own_disk: bool
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file").parent
    temp.file(temp.runs / "pytest-2/file")
    source = str(folder)
    if own_disk:
        # The temporary folder is a disk in memory. There its own top is the root.
        rows = f"1 1 0:9 / {temp.root} rw - tmpfs x rw\n"
        with (temp.proc / "self/mountinfo").open("a") as file:
            file.write(rows)
        source = source.removeprefix(str(temp.root))
    mounts = [("0:9" if own_disk else "8:1", source, "/work")]
    process(temp.proc, "77", mounts, os.getuid())
    said = temp.found()
    assert said["pytest-2"] == "" and "a program" in said["pytest-1"]


def test_of_somebody_elses_program_its_name_counts(temp: Temp) -> None:
    for number in (1, 2):
        temp.file(temp.runs / f"pytest-{number}/file")
    process(temp.proc, "77", [], 0, "sudo", "serve", f"{temp.runs}/pytest-1")
    said = temp.found()
    assert said["pytest-2"] == "" and "a program" in said["pytest-1"]


def test_without_anybody_who_says_what_is_in_use_nothing_goes(
    temp: Temp, tmp_path: Path
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file")
    with pytest.raises(HarnessError, match="disk_clean_unknown_use"):
        temp.found(apply=True, proc=tmp_path / "none")
    assert folder.exists()


def test_what_a_container_has_stays(temp: Temp) -> None:
    for number in (1, 2, 3):
        temp.file(temp.runs / f"pytest-{number}/data/file")
    mounts = f"/\n{temp.root}\n{temp.runs}/pytest-1/data\nname-of-a-volume\n{temp.runs}/pytest-2"
    docker(temp, f'[ "$1" = ps ] && echo abc || echo "{mounts}"')
    said = temp.found()
    # One that watches the whole machine has all of it, and uses none of it.
    assert said.pop("pytest-3") == ""
    assert {*said.values()} == {"a program, a container or the keep file has it"}


def test_docker_without_an_answer_stops_it(temp: Temp) -> None:
    folder = temp.file(temp.runs / "pytest-1/file")
    docker(temp, "echo 'Cannot connect to the Docker daemon.' >&2; exit 1")
    with pytest.raises(HarnessError, match="disk_docker_silent"):
        temp.found(apply=True)
    assert folder.exists()
    # In Windows' Linux a program of this name can stand there that only says that Docker isn't.
    docker(temp, "echo \"The command 'docker' could not be found in this WSL 2 distro.\"; exit 1")  # fmt: skip
    assert temp.found() == {"pytest-1": ""}
    # Whoever may not ask it has started no container either.
    docker(temp, "echo 'Permission denied while trying to connect' >&2; exit 1")
    assert temp.found() == {"pytest-1": ""}


def test_a_container_that_ends_while_it_is_asked_for_stops_nothing(temp: Temp) -> None:
    for number in (1, 2):
        temp.file(temp.runs / f"pytest-{number}/file")
    once = temp.root.parent / "once"
    docker(
        temp,
        f'[ "$1" = ps ] && echo abc && exit 0\n[ -e {once} ] && echo {temp.runs}/pytest-1 && exit 0\n'
        f"echo gone > {once}; echo 'No such object: abc' >&2; exit 1",
    )
    said = temp.found()
    assert said["pytest-2"] == "" and "a container" in said["pytest-1"]


def test_the_keep_file_counts_until_its_day(temp: Temp) -> None:
    for number in range(1, 6):
        temp.file(temp.runs / f"pytest-{number}/data/file")
    today = date.fromtimestamp(temp.now()).isoformat()
    temp.file(
        temp.config.home / disk_clean.KEEP[2:],
        f"# words\npath {temp.runs}/pytest-1/data {today} ann what lies in it\n"
        f"path  {temp.runs}/pytest-2/ soon ann no day\n"
        f"path {temp.runs}/pytest-3 2020-01-01 ann it is over\n"
        f"port 5432 {today} ann\n\npath\t{temp.runs}/pytest-4\t{today}",
    )
    said = temp.found()
    assert {name for name, why in said.items() if why} == {
        "pytest-1",
        "pytest-2",
        "pytest-4",
    }
    temp.file(temp.config.home / disk_clean.KEEP[2:], f"path {temp.root} {today} ann")
    assert all(why.startswith("it lies in") for why in temp.found().values())


def test_the_keep_file_may_be_written_by_people(
    temp: Temp, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = date.fromtimestamp(temp.now()).isoformat()
    keep = temp.config.home / disk_clean.KEEP[2:]
    keep.parent.mkdir(parents=True)
    temp.file(temp.runs / "pytest-1/file")
    spaced = temp.file(temp.root / "TestA name with spaces1/001/file").parent.parent
    other = temp.root.parent / "another name"
    other.symlink_to(temp.root)
    keep.write_bytes(
        f"# caf\u00e9\npath {spaced} {today} ann\n".encode("latin-1")
        + f"path {other}/pytest-of-ann {today} ann\n".encode()
    )
    assert "" not in temp.found().values() and len(temp.found()) == 2
    # Whoever wanted to keep something and mistyped it shouldn't lose it.
    for wrong in (f"pth {temp.runs}/pytest-1", "path", "path tmp/x 2030-01-01"):
        temp.file(keep, f"# words\n{wrong}\n")
        with pytest.raises(HarnessError, match="disk_keep_unreadable.* line=2"):
            temp.found(apply=True)
    # Never the temporary folder of the machine, also if this rule should break one day.
    here = partial(disk_clean.found, temp=temp.root, proc=temp.proc)
    monkeypatch.setattr(disk_clean, "found", here)
    done = disk_clean.clean(temp.config, temp.now)
    assert done.refused.endswith("nobody can read, number 2") and not done.gone


def test_a_container_can_have_it_under_another_name(temp: Temp) -> None:
    temp.file(temp.runs / "pytest-1/file")
    other = temp.root.parent / "other"
    other.symlink_to(temp.root)
    docker(temp, f'[ "$1" = ps ] && echo abc || echo {other}/pytest-of-ann/pytest-1')
    assert "a container" in temp.found()["pytest-1"]


# --- Every hour ------------------------------------------------------------------------------------------------------


@pytest.fixture
def timer(temp: Temp, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """What happens in one run of the timer."""
    done: list[str] = []

    def look(*_: object, **__: object) -> dict[str, Any]:
        done.append("look")
        return {}

    found = disk_clean.found

    def here(
        config: paths.HarnessPaths,
        *,
        apply: bool = False,
        now: Callable[[], float] = time.time,
    ) -> Iterator[disk_clean.Folder]:
        done.append("clean")
        return found(config, apply=apply, temp=temp.root, proc=temp.proc, now=now)

    monkeypatch.setattr(disk_look, "look", look)
    monkeypatch.setattr(disk_clean, "found", here)
    yield done


def _night() -> float:
    then = time.localtime(time.time() + 3 * DAY)
    return time.mktime((*then[:3], 3, 0, 0, 0, 0, -1))


@pytest.mark.parametrize("older", ["", "clean = true\n", "clean = false\n"])
def test_it_goes_every_hour_by_itself(temp: Temp, timer: list[str], older: str) -> None:
    temp.file(temp.config.disk_toml, older)
    folder = temp.file(temp.runs / "pytest-1/file", "x" * 100_000)
    disk_night.hourly(temp.config, lambda: _night() + 9 * disk.HOUR)
    assert timer == ["clean"] and not folder.exists()
    row = disk_cleaners.read(temp.config)[disk_clean.NAME]
    assert row["removed"] >= 100_000 and not row["could"] and not row["refused"]


def test_to_clear_once_by_hand_promises_nothing(temp: Temp, timer: list[str]) -> None:
    temp.file(temp.runs / "pytest-1/file")
    assert harness_cli.main(["disk", "clean", "--apply"]) == 0
    assert timer == ["clean"] and disk_cleaners.read(temp.config) == {}


def test_without_the_timer_nobody_misses_it(temp: Temp) -> None:
    disk_cleaners.report(temp.config, disk_clean.NAME, time.time(), every=DAY)
    disk_cleaners.report(temp.config, "broom", time.time(), every=DAY)
    assert harness_cli.main(["disk", "hourly", "--remove"]) == 0
    assert [*disk_cleaners.read(temp.config)] == ["broom"]


def test_on_a_full_disk_it_comes_all_the_same(
    temp: Temp, timer: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file")

    def full(*_: object, **__: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(disk, "note", full)
    monkeypatch.setattr(disk_cleaners, "report", full)
    monkeypatch.setattr(files, "ensure_private_dir", full)
    disk_night.hourly(temp.config, _night)
    assert not folder.exists() and timer == ["clean", "look"]


def test_what_it_must_not_or_cannot_do_is_heard(
    temp: Temp, timer: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    temp.file(temp.runs / "pytest-1/file", "x" * 100_000)
    now = temp.now

    def fails(*_: object, **__: object) -> None:
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(shutil, "rmtree", fails)
    disk_clean.hourly(temp.config, True, now)
    row = disk_cleaners.read(temp.config)[disk_clean.NAME]
    assert row["could"] >= 100_000 and not row["removed"] and not row["refused"]

    docker(temp, "exit 1")
    disk_clean.hourly(temp.config, True, now)
    row = disk_cleaners.read(temp.config)[disk_clean.NAME]
    assert "Docker doesn't answer" in row["refused"]
    # It comes every hour, so after a day somebody hears of it.
    assert disk_cleaners.trouble(temp.config, now() + 23 * disk.HOUR) == []
    disk_clean.hourly(temp.config, True, lambda: now() + 25 * disk.HOUR)
    (said,) = disk_cleaners.trouble(temp.config, now() + 25 * disk.HOUR)
    assert "has refused to work" in said


def test_the_command_shows_before_it_removes(
    temp: Temp,
    timer: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file", "x" * 200_000_000)
    temp.file(temp.agents / ONE / "repo/.git/HEAD")
    real, begin = time.time, time.time() + 15 * DAY
    here = disk_clean.found

    def later() -> float:
        return begin + real() % 1

    def found(
        config: paths.HarnessPaths, *, apply: bool = False, now: object = None
    ) -> Iterator[disk_clean.Folder]:
        return here(config, apply=apply, now=later)

    monkeypatch.setattr(disk_clean, "found", found)
    assert harness_cli.main(["disk", "clean"]) == 0
    out = capsys.readouterr().out
    assert "May go: 0.2 GB\n   0.2  Leftovers of pytest, 1\n" in out
    assert f"{ONE}: a Git repository is in it" in out and "clean --apply" in out
    assert folder.exists()
    assert harness_cli.main(["disk", "clean", "--apply"]) == 0
    assert capsys.readouterr().out == "Removed: 0.2 GB.\n" and not folder.exists()
    assert harness_cli.main(["disk", "--json", "clean", "--apply"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said == {"schema": 1, "gone": 0, "left": 0, "refused": ""}
    docker(temp, "exit 1")
    assert harness_cli.main(["disk", "clean", "--apply"]) == 1
    assert "Then it stopped: Docker" in capsys.readouterr().err


# --- Shared memory ---------------------------------------------------------------------------------------------------


def test_shared_creation_uses_the_command_at_birth(
    temp: Temp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use the real run and step indexes. Later work and deleted files do not claim a folder."""
    root = temp.root / "t3"
    monkeypatch.setenv("T3CODE_HOME", str(root))
    (root / "userdata").mkdir(parents=True)
    now = datetime(2026, 12, 26, 12, tzinfo=UTC)
    stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    command = (
        'r=/dev/shm/a/sub; mkdir -m 750 -p "${r}" /dev/shm/b; '
        'r=/dev/shm/c; mkdir --mode=700 "$r"; r=/dev/shm/d; mkdir -p -- ${r}/x; '
        'echo "mkdir /dev/shm/fake"'
    )
    actions = [
        dict(type="command_execution", input=command),
        dict(type="file_change", fileName="/dev/shm/deleted/x", operation="delete"),
        dict(type="file_change", fileName="/dev/shm/e/x", operation="create"),
        dict(type="command_execution", input="mkdir /dev/shm/failed", exitCode=1),
    ]
    with contextlib.closing(sqlite3.connect(root / "userdata/statev2.sqlite")) as db:
        t3_tables.make(db)
        db.execute("INSERT INTO projection_projects(project_id) VALUES('p')")
        db.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id,project_id,updated_at) VALUES('maker','p',?)",
            (stamp,),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id,thread_id,requested_at,completed_at) VALUES('r','maker',?,?)",
            (stamp, stamp),
        )
        db.executemany(
            """INSERT INTO orchestration_v2_projection_turn_items(turn_item_id,thread_id,run_id,type,status,updated_at,payload_json)
            VALUES(?, 'maker', 'r', ?, 'completed', ?, ?)""",
            [
                (str(n), action["type"], stamp, json.dumps(action))
                for n, action in enumerate(actions)
            ],
        )
        db.commit()
    born = {
        f"/dev/shm/{key}": now.timestamp()
        for key in (*"abcde", "deleted", "failed", "fake")
    }
    edits = disk_shm._edits(born, time.monotonic() + 10)  # pyright: ignore[reportPrivateUsage]
    assert set(edits) == {(f"/dev/shm/{key}", "maker") for key in "abcde"}

    # No history configuration means T3 is the only source. A broken configuration is different.
    assert not temp.config.history_toml.exists()
    monkeypatch.setattr(disk_shm, "_births", Mock(return_value=born))
    for configured in (False, True):
        if configured:
            temp.file(temp.config.history_toml, 'readers = ["any"]')
        folders: dict[str, dict[str, Any]] = {name: {} for name in born}
        trouble: list[str] = []
        disk_shm._makers(folders, time.monotonic() + 10, trouble)  # pyright: ignore[reportPrivateUsage]
        assert bool(trouble) == configured
        assert {p for p, row in folders.items() if row.get("thread")} == (
            set() if configured else {p for p, _ in edits}
        )


def test_shared_mkdir_uses_the_scope_of_its_last_word() -> None:
    commands = (
        '(r=/dev/shm/sub; mkdir -p "$r"); '
        'r=/dev/shm/outer; (r=/dev/shm/inner; (r=/dev/shm/nested; mkdir "$r"); mkdir "$r"); '
        '(r=/dev/shm/unused); mkdir "$r"'
    )
    assert list(disk_shm._created(commands)) == [  # pyright: ignore[reportPrivateUsage]
        "/dev/shm/sub",
        "/dev/shm/nested",
        "/dev/shm/inner",
        "/dev/shm/outer",
    ]


def test_shared_claims_during_a_daily_write(
    temp: Temp, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import history_days, history_known, history_state, history_text

    temp.file(temp.config.history_toml, 'time_zone = "UTC"\nreaders = ["any"]\n')
    config = history_state.settings()
    config.root.mkdir(parents=True)
    state = history_state.State(
        config.root / "state.json",
        "UTC",
        history_known.Known(config.secrets).save(),
        run={"whole": True},
    )
    state.save()
    now = datetime(2026, 12, 26, 12, tzinfo=UTC)
    days = history_days.Days(config.root, config.zone)
    text = "I made /dev/shm/a. I created /dev/shm/b, then left. I made /dev/shm/c on another-machine. I made /dev/shm/d/x."
    doc = history_text.Doc(
        "Work",
        {"source": "T3", "thread": "maker"},
        [history_text.Entry("123456abcdef", now, "Agent", text)],
    )
    temp.file(days.path(now.date(), "012345abcdef"), "damaged /dev/shm/x")
    temp.file(days.path(now.date(), "abcdef012345"), history_text.render(doc).decode())
    born = {f"/dev/shm/{key}": now.timestamp() for key in "abcd"}
    with days.alone():
        claims = disk_shm._said(born, time.monotonic() + 10, [])  # pyright: ignore[reportPrivateUsage]
    assert set(claims) == {("/dev/shm/a", "maker"), ("/dev/shm/b", "maker")}
    monkeypatch.setattr(disk_shm, "_births", Mock(return_value=born))
    monkeypatch.setattr(disk_shm, "_said", Mock(return_value=claims))

    def failed(*_: object) -> None:
        raise sqlite3.OperationalError

    monkeypatch.setattr(disk_shm, "_edits", failed)
    folders: dict[str, dict[str, Any]] = {name: {} for name in born}
    trouble: list[str] = []
    disk_shm._makers(folders, time.monotonic() + 10, trouble)  # pyright: ignore[reportPrivateUsage]
    assert trouble and not any(folders.values())


def test_shared_notice_survives_a_reset_and_accounts_for_the_group(
    temp: Temp, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import desk

    now = temp.now()
    state = temp.config.state
    files.ensure_private_dir(disk.folder(temp.config))
    monkeypatch.delattr(os, "O_NOATIME", raising=False)
    rows: list[dict[str, Any]] = []
    for n in range(7):
        folder = temp.file(temp.root / str(n) / "file").parent
        info = folder.stat()
        content = disk_clean.inside(str(folder), False, now, 0, counting=set())
        rows.append(
            dict(
                idle=True,
                thread="maker",
                path=str(folder),
                device=info.st_dev,
                inode=info.st_ino,
                newest=content.last,
                size=content.size,
                born=info.st_ctime,
            )
        )
    shared = {"at": now, "folders": rows}
    disk_shm.note(state, shared)
    notice = partial(disk_shm.notice, state, "maker", now, False)
    assert not notice(10)
    line = notice(1500)
    assert "2 more" in line and "harness disk --owner maker" in line
    disk_shm.note(state, shared)
    assert not notice(1500)
    monkeypatch.setattr(desk, "kept", Mock(return_value={"maker": rows}))
    files.update_state(state / "disk/shm.json", lambda _: {})
    assert not notice(1500)
