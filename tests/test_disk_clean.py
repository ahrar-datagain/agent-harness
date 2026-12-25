"""What may go from the temporary folder by itself, and above all what stays. All names and folders are invented."""

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import disk, disk_clean, disk_cleaners, disk_look, disk_night, paths
from harness_core.errors import HarnessError

DAY = 86_400
ONE, TWO = (f"{n}{n}{n}{n}{n}{n}{n}{n}-0000-4000-8000-000000000000" for n in "12")


class Temp:
    """A temporary folder, seen some days from now: nobody can set back when a file was moved."""

    def __init__(self, root: Path, config: paths.HarnessPaths) -> None:
        self.root, self.config = root, config
        self.days = 1.5
        self.agents = root / f"claude-{os.getuid()}/-people-ann-garden"
        self.runs = root / "pytest-of-ann"

    def file(self, at: Path, text: str = "x") -> Path:
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(text)
        return at

    def now(self) -> float:
        return time.time() + self.days * DAY

    def found(self, **more: Any) -> dict[str, str]:
        """Why each one stays, by its last name."""
        rows = disk_clean.found(self.config, temp=self.root, now=self.now, **more)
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


def test_the_last_run_of_pytest_stays(temp: Temp) -> None:
    for number in (1, 2):
        temp.file(temp.runs / f"pytest-{number}/file")
    (temp.runs / "pytest-current").symlink_to(temp.runs / "pytest-2")
    assert temp.found() == {"pytest-1": ""}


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
    (row,) = disk_clean.found(temp.config, temp=temp.root, now=temp.now)
    assert 100_000 <= row.size < 130_000


# --- Who may be using it ---------------------------------------------------------------------------------------------

USES = {
    "works there": "os.chdir(at)",
    "has a file open": "kept = open(at + '/file')",
    "has only its text in memory": "file = open(at + '/file'); m = mmap.mmap(file.fileno(), 0, prot=mmap.PROT_READ, trackfd=False); file.close()",
    "listens there": "s = socket.socket(socket.AF_UNIX); os.chdir(at); s.bind(at + '/s'); os.chdir('/'); s.listen()",
    "was started with it": "",
}


@pytest.mark.parametrize("name", ["pytest-1", "a, b=c"])
@pytest.mark.parametrize("how", USES)
def test_what_a_program_uses_stays(temp: Temp, how: str, name: str) -> None:
    folder = temp.runs / name
    if name != "pytest-1":
        # Go puts the name of the test into the name of the folder.
        folder = temp.root / f"Test{name}1/001"
    temp.file(folder / "file")
    text = f"import mmap, os, socket, sys; at = sys.stdin.readline().strip(); {USES[how]}\nprint(flush=True); sys.stdin.read()"
    more = [f"--data={folder}/x"] if how == "was started with it" else []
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
        program.stdout.readline()
        (why,) = temp.found(apply=True).values()
        assert why == "a program, a container or the keep file has it"
        assert (folder / "file").exists()
        program.stdin.close()
    assert [*temp.found().values()] == [""]


def test_an_open_conversation_keeps_its_folder(temp: Temp) -> None:
    folder = temp.file(temp.agents / ONE / "scratchpad/file")
    temp.days = 15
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


class Proc:
    """What another process says of itself, where a test can't have one."""

    def __init__(self, at: Path) -> None:
        self.at = at
        self.process("self", "4026531841", [("8:1", "/", "/")])
        (at / "net").mkdir()
        (at / "net/unix").write_text("Num RefCount\n")

    def process(
        self, name: str, space: str, mounts: list[tuple[str, str, str]]
    ) -> None:
        one = self.at / name
        (one / "fd").mkdir(parents=True)
        (one / "ns").mkdir()
        (one / "ns/mnt").symlink_to(f"mnt:[{space}]")
        (one / "status").write_text(f"Name: x\nUid:\t{os.getuid()}\t0\t0\t0\n")
        rows = [
            f"1 1 {disk_} {source} {at} rw - ext4 x rw\n"
            for disk_, source, at in mounts
        ]
        (one / "mountinfo").write_text("".join(rows))


@pytest.mark.parametrize("own_disk", [False, True])
def test_a_folder_with_another_name_in_a_sandbox_stays(
    temp: Temp, tmp_path: Path, own_disk: bool
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file").parent
    temp.file(temp.runs / "pytest-2/file")
    proc = Proc(tmp_path / "proc")
    source = str(folder)
    if own_disk:
        # The temporary folder is a disk in memory. There its own top is the root.
        rows = f"1 1 0:9 / {temp.root} rw - tmpfs x rw\n"
        with (proc.at / "self/mountinfo").open("a") as file:
            file.write(rows)
        source = source.removeprefix(str(temp.root))
    proc.process("77", "9", [("0:9" if own_disk else "8:1", source, "/work")])
    said = temp.found(proc=proc.at)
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


@pytest.mark.parametrize(
    ("answer", "goes"),
    [
        ("permission denied while trying to connect to the docker API", True),
        ("Cannot connect to the Docker daemon. Is the docker daemon running?", False),
    ],
)
def test_docker_without_an_answer_stops_it(
    temp: Temp, monkeypatch: pytest.MonkeyPatch, answer: str, goes: bool
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file")
    docker(temp, f"echo '{answer}' >&2; exit 1")
    monkeypatch.setenv("DOCKER_HOST", "unix:///x")
    if goes:
        # Whoever may not ask it has started none either.
        assert temp.found() == {"pytest-1": ""}
        return
    with pytest.raises(HarnessError, match="disk_docker_silent"):
        temp.found(apply=True)
    assert folder.exists()
    # Where none runs at all, as on a machine that only has the program, there is no container.
    monkeypatch.setenv("DOCKER_HOST", str(temp.root / "no socket"))
    assert temp.found() == {"pytest-1": ""}


def test_the_keep_file_counts_until_its_day(temp: Temp) -> None:
    for number in range(1, 6):
        temp.file(temp.runs / f"pytest-{number}/data/file")
    today = date.fromtimestamp(temp.now()).isoformat()
    temp.file(
        temp.config.home / disk_clean.KEEP[2:],
        f"# words\npath {temp.runs}/pytest-1/data {today} ann what lies in it\n"
        f"path  {temp.runs}/pytest-2/ soon ann no day\n"
        f"path {temp.runs}/pytest-3 2020-01-01 ann it is over\n"
        f"port 5432 {today} ann\n\npath\npath {temp.runs}/pytest-4",
    )
    said = temp.found()
    assert {name for name, why in said.items() if why} == {
        "pytest-1",
        "pytest-2",
        "pytest-4",
    }
    temp.file(temp.config.home / disk_clean.KEEP[2:], f"path {temp.root} {today} ann")
    assert all(why.startswith("it lies in") for why in temp.found().values())


# --- Every night -----------------------------------------------------------------------------------------------------


@pytest.fixture
def nightly(temp: Temp, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """What happens in one hour of the night."""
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
        return found(config, apply=apply, temp=temp.root, now=now)

    monkeypatch.setattr(disk_look, "look", look)
    monkeypatch.setattr(disk_clean, "found", here)
    yield done


def _night() -> float:
    then = time.localtime(time.time() + 3 * DAY)
    return time.mktime((*then[:3], 3, 0, 0, 0, 0, -1))


def test_it_goes_by_itself_only_where_somebody_wants_it(
    temp: Temp, nightly: list[str]
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file", "x" * 100_000)
    disk_night.hourly(temp.config, _night)
    assert nightly == ["look"] and folder.exists()
    assert disk_cleaners.read(temp.config) == {}
    temp.file(temp.config.disk_toml, "clean = true\n")
    disk_night.hourly(temp.config, _night)
    assert nightly == ["look", "clean", "look"] and not folder.exists()
    row = disk_cleaners.read(temp.config)[disk_clean.NAME]
    assert row["removed"] >= 100_000 and not row["could"] and not row["refused"]


def test_on_a_full_disk_it_comes_all_the_same(
    temp: Temp, nightly: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = temp.file(temp.runs / "pytest-1/file")
    temp.file(temp.config.disk_toml, "clean = true\n")

    def full(*_: object, **__: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(disk, "note", full)
    disk_night.hourly(temp.config, _night)
    assert not folder.exists()


def test_what_it_must_not_or_cannot_do_is_heard(
    temp: Temp, nightly: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    temp.file(temp.runs / "pytest-1/file", "x" * 100_000)
    now = temp.now

    def fails(*_: object, **__: object) -> None:
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(shutil, "rmtree", fails)
    assert disk_clean.clean(temp.config, now) == 0
    row = disk_cleaners.read(temp.config)[disk_clean.NAME]
    assert row["could"] >= 100_000 and not row["refused"]

    docker(temp, "exit 1")
    monkeypatch.setenv("DOCKER_HOST", "unix:///x")
    assert disk_clean.clean(temp.config, now) == 0
    (said,) = disk_cleaners.trouble(temp.config, now() + 4 * DAY)
    assert "has not reported" in said
    assert "Docker" in disk_cleaners.read(temp.config)[disk_clean.NAME]["refused"]


def test_the_command_shows_before_it_removes(
    temp: Temp,
    nightly: list[str],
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
