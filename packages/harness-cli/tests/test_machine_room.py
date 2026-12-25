"""`harness run` and `harness machines`: what a caller types, reads and gets back."""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import room as cli
from harness_core import files, paths, room, run_service
from harness_core.errors import HarnessError
from harness_core.results import read_report
from harness_core.run_service import (
    GIB,
    LEAST,
    Ask,
    Outcome,
    Run,
    Size,
    Stop,
    UserServices,
)

ROOM = "\n".join(
    [
        "[room]",
        *("cores = 1", "memory_gb = 1", "disk_gb = 1"),
        *(f'{name} = "off"' for name in room.SETTINGS[3:-2]),
        *('pause_file = "~/check-room/pause"', "end = true", ""),
    ]
)
over = partial(Outcome, ended=True)
# A machine that is always idle. Otherwise a test would wait until this one has an idle core.
QUIET = (
    "import time; room.read_machine=lambda _folder,runs,**_: room.Reading(time.monotonic(),"
    "time.monotonic()*9,9,99<<30,0.0,99<<30,{run.unit:0 for run in runs})"
)


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in tuple(os.environ):
        if key.startswith("XDG_") and key != "XDG_RUNTIME_DIR":
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(room, "outside", lambda: None)
    folder = tmp_path / ".config/agent-harness"
    folder.mkdir(parents=True)
    (folder / "host.toml").write_text(ROOM)
    return tmp_path


def _manager() -> bool:
    if sys.platform != "linux":
        return False
    try:
        UserServices(Path("/nowhere")).runs()
    except HarnessError:
        return False
    return True


real = pytest.mark.skipif(not _manager(), reason="no user service manager answers here")


class Seen:
    """Stands in for the room: keeps what was asked, gives back what the test wants."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, answer: Outcome | HarnessError
    ) -> None:
        self.asked: Ask | None = None
        self.answer = answer
        monkeypatch.setattr(room.Room, "__init__", lambda *_: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        monkeypatch.setattr(room.Room, "run", self.run)

    def run(self, asked: Ask, *, stop: Stop, tell: Any, begun: Any) -> Outcome:
        self.asked = asked
        for reason in ("in_line", "in_line", "measuring", "cores_taken"):
            tell(reason)
        if isinstance(self.answer, HarnessError):
            raise self.answer
        return self.answer


def test_what_is_typed_is_what_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = Seen(monkeypatch, over("finished", 0))
    line = (
        "run --cores 6 --memory 12.5 --disk 0 --for hand-in --limit 5m --wait 2h --label a/b "
        "-- tool --cores 9 -- x"
    )
    assert harness_cli.main(line.split()) == 0
    assert seen.asked is not None
    asked, work = seen.asked, seen.asked.work
    assert (work.before, work.after) == ((), ())
    assert work.command.argv == ["tool", "--cores", "9", "--", "x"]
    assert asked.size == Size(6, int(12.5 * GIB), 0)
    assert (asked.purpose, work.limit, asked.wait, asked.label) == (
        "hand-in",
        300,
        7200,
        "a/b",
    )
    assert work.command.cwd == asked.folder == Path.cwd()
    assert work.command.env == dict(os.environ)


@pytest.mark.parametrize(
    ("done", "code", "said"),
    [
        (over("finished", 0), 0, ""),
        (over("finished", 3), 3, ""),
        (over("finished", -9), 137, ""),
        (over("no_room", reason="paused"), 75, "another project holds"),
        (over("no_room", reason="settings_invalid"), 75, "host.toml is not valid"),
        (over("timed_out"), 124, "time limit"),
        (over("cancelled"), 130, "cancelled"),
        # Somebody has to have seen the end, also of what never began: a service held its place.
        (over("cancelled", reason="before_the_command"), 130, "it had not begun"),
        (Outcome("cancelled"), 70, "nobody has seen the end"),
        (
            Outcome("cancelled", reason="before_the_command"),
            70,
            "nobody has seen the end",
        ),
        (
            Outcome("not_started", reason="connection_closed"),
            70,
            "nobody has seen the end",
        ),
        (Outcome("not_started", reason="x", run="x"), 70, "nobody has seen the end"),
        (
            Outcome("finished", 0, reason="before_the_command"),
            0,
            "nobody has seen the end",
        ),
        (over("out_of_memory"), 137, "--memory"),
        (
            over("lost", reason="no_result"),
            70,
            "lost: no result, neither passed nor failed. Start it again",
        ),
        (over("incomplete", reason="tests"), 70, "exactly one result"),
        (over("incomplete", reason="not_looked_at"), 70, "nobody could look"),
        (over("not_started", reason="FileNotFoundError"), 70, "FileNotFoundError"),
        (Outcome("finished", 0), 0, "nobody has seen the end"),
        (HarnessError("room_too_large"), 70, "room_too_large"),
    ],
)
def test_every_ending_has_a_code_and_a_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    home: Path,
    done: Outcome | HarnessError,
    code: int,
    said: str,
) -> None:
    Seen(monkeypatch, done)
    report = home / "report.json"
    argv = ["run", "--limit", "9s", "--report", str(report), "--", "x"]
    before = datetime.now(UTC).replace(microsecond=0)
    assert harness_cli.main(argv) == code
    out, err = capsys.readouterr()
    lines = err.splitlines()
    assert out == ""
    assert [line for line in lines if "waiting" in line] == [
        "harness run: waiting: others are before this one",
        "harness run: waiting: the cores for runs are taken",
    ]
    # Once, and at the very beginning. Whoever starts it may not wait that long.
    assert "it waits up to 60 min (--wait). `harness machines`" in lines[1]
    more = "nobody has seen the end" in said and code == 70
    assert len(lines) == 3 + bool(said) + more and said in lines[3 if more else -1]
    row = read_report(report)
    begun, over = (
        datetime.fromisoformat(row.pop(f"{k}_at")) for k in ("started", "finished")
    )
    assert row.pop("schema") == 1 and begun.utcoffset() == timedelta(0)
    assert before <= begun <= over <= datetime.now(UTC)
    if isinstance(done, HarnessError):
        assert row == {"outcome": "refused", "reason": "room_too_large"}
    else:
        assert row == done.to_dict() | {"proof": "exit_code"}


def test_a_report_begins_with_the_question_and_ends_with_the_answer(
    monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    times = ["asked"]
    monkeypatch.setattr("harness_cli.room._now", lambda: times[-1])
    seen = Seen(monkeypatch, Outcome("finished", 0, ended=True))

    def later(_: object, asked: Ask, *, stop: Stop, tell: Any, begun: Any) -> Outcome:
        times.append("answered")
        return seen.run(asked, stop=stop, tell=tell, begun=begun)

    monkeypatch.setattr(room.Room, "run", later)
    argv = ["run", "--limit", "9s", "--report", str(home / "r"), "--", "x"]
    assert harness_cli.main(argv) == 0
    row = json.loads((home / "r").read_text())
    assert (row["started_at"], row["finished_at"]) == ("asked", "answered")


def test_only_a_part_that_was_not_started_can_be_one_that_was_not_tried() -> None:
    row = {"reason": "not_tried", "exit_code": None, "failed": 0}
    every = set(Outcome.__annotations__["outcome"].__value__.__args__)
    named = {how for how in every if cli._bad(row | {"outcome": how})}  # pyright: ignore[reportPrivateUsage]
    assert named == every - {"finished", "not_started"}


def test_every_ending_is_known_to_the_command() -> None:
    every = set(Outcome.__annotations__["outcome"].__value__.__args__)
    assert every - {"finished"} == set(cli._SAID) == set(cli._EXIT)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    "line",
    [
        "run -- x",
        "run --limit 5m",
        "run --limit 5m --",
        "run --limit 0s -- x",
        "run --limit 5 -- x",
        "run --limit 1d -- x",
        "run --limit 5m --memory -1 -- x",
        "run --limit 5m --memory nan -- x",
        "run --limit 5m --cores many -- x",
        "run --limit 5m --for fun -- x",
        "run --lim 5m -- x",
        "run --limit 5m --report new --cores 0 -- x",
        "run --limit 5m --report new --memory 0 -- x",
        "run --limit 5m --report new --on= -- x",
        "run --limit 5m --on= -- x",
        "run --limit 5m --on -x -- x",
        "run --limit 5m --on here --parts 2 -- x",
        "run --limit 5m --on here --tests --parts 0 -- x",
        "run --limit 5m --on here --tests --parts 201 -- x",
        "run --limit 5m --report here -- x",
    ],
)
def test_a_wrong_line_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, home: Path, line: str
) -> None:
    seen = Seen(monkeypatch, Outcome("finished", 0))
    (home / "here").write_text("someone's file")
    before = signal.getsignal(signal.SIGTERM)
    assert harness_cli.main(line.split()) == 2 and seen.asked is None
    assert not (home / "new").exists()
    assert signal.getsignal(signal.SIGTERM) is before
    assert (home / "here").read_text() == "someone's file"


@pytest.mark.parametrize("which", ["the event", "the turn"])
def test_a_signal_never_waits_for_a_lock_of_the_code_it_interrupts(
    monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """The signal comes while this very thread holds a lock that whoever says stop has to take."""
    seen: list[bool] = []

    def run(
        _self: object, _asked: Ask, *, stop: Stop, tell: Any, begun: Any
    ) -> Outcome:
        event: Any = stop._event  # pyright: ignore[reportPrivateUsage]
        turn: Any = stop._turn  # pyright: ignore[reportPrivateUsage]
        with event._cond if which == "the event" else turn:
            os.kill(os.getpid(), signal.SIGTERM)
            seen.append(stop.is_set())  # At once, before anybody else has had a turn.
        seen.append(stop.before(lambda: None))
        seen.append(stop.wait(10))
        return over("cancelled")

    Seen(monkeypatch, over("cancelled"))
    monkeypatch.setattr(room.Room, "run", run)
    before = signal.getsignal(signal.SIGTERM)
    assert harness_cli.main(["run", "--limit", "9s", "--", "x"]) == 130
    assert seen == [True, False, True] and signal.getsignal(signal.SIGTERM) is before


@real
def test_a_real_run_and_what_the_others_see(home: Path) -> None:
    """One runs, one waits behind it, the machine shows both, and an end signal ends all of it."""
    # This test may itself be in a run, and those two are processes of their own.
    start = (
        "import harness_cli; from harness_core import room; room.outside=lambda: None\n"
        f"{QUIET}\nraise SystemExit(harness_cli.main())"
    )
    harness = [sys.executable, "-c", start]
    ask = ["run", "--memory", "0.5", "--disk", "0", "--limit", "1m", "--label", "first"]
    first = subprocess.Popen(
        [*harness, *ask, "--", "sh", "-c", "echo up; sleep 50"],
        stdout=subprocess.PIPE,
        text=True,
    )
    second = None
    try:
        assert first.stdout is not None and first.stdout.readline() == "up\n"
        second = subprocess.Popen(
            [*harness, *ask, "--report", "second.json", "--", "sh", "-c", "exit 5"],
            stderr=subprocess.PIPE,
            text=True,
        )
        assert second.stderr is not None
        assert "the cores for runs are taken" in second.stderr.readline()
        shown = subprocess.run(
            [*harness, "machines"], capture_output=True, text=True, check=True
        ).stdout
        assert "1 of 1 cores" in shown and "first" in shown
        assert "Waiting: check" in shown
        first.send_signal(signal.SIGTERM)
        assert first.wait(30) == 130
        said = second.stderr.read()
        assert second.wait(30) == 5, said
        assert json.loads((home / "second.json").read_text())["exit_code"] == 5
    finally:
        for process in (first, second):
            if process is not None:
                process.terminate()
                process.wait(30)
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
    view = room.Room(paths.resolve()).view()
    assert (view["runs"], view["waiting"], view["leftovers"]) == ([], [], [])


@real
@pytest.mark.parametrize(
    ("weight", "setting", "said"),
    [("1000", "off", True), ("100", "off", False), ("1000", "0", False)],
)
def test_a_machine_where_runs_push_logins_aside_says_so(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    home: Path,
    weight: str,
    setting: str,
    said: bool,
) -> None:
    manager = home / f"slice/user@{os.getuid()}.service"
    manager.mkdir(parents=True)
    (manager / "cpu.weight").write_text(weight)
    monkeypatch.setattr(room, "USER_SLICE", home / "slice")
    text = ROOM.replace('only_on_cpus = "off"', f'only_on_cpus = "{setting}"')
    (home / ".config/agent-harness/host.toml").write_text(text)
    assert harness_cli.main(["machines"]) == 0
    out = capsys.readouterr().out
    assert ("10 times as much" in out and "Set only_on_cpus" in out) is said


@real
def test_a_machine_is_set_up_with_one_command(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Until then nothing runs, and every way to ask says what is missing."""
    settings, mine = home / ".config/agent-harness/host.toml", '[report]\nto = "~/a"\n'
    settings.write_text(mine)
    assert harness_cli.main(["run", "--limit", "9s", "--", "true"]) == 70
    assert "--set-up writes a new one" in capsys.readouterr().err
    assert harness_cli.main(["machines"]) == 0
    shown = capsys.readouterr().out
    lines = shown[shown.index("[room]") :].strip()
    assert "Nothing runs here yet" in shown
    assert harness_cli.main(["machines", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)["machines"][0]
    assert row["name"] == "here" and row["not_set"].strip() == lines
    # Somebody may be writing in a file that is there. So its owner gets the lines, and nothing is changed.
    assert harness_cli.main(["machines", "--set-up"]) == 0
    assert lines in capsys.readouterr().out and settings.read_text() == mine
    settings.unlink()
    for _ in range(2):
        assert harness_cli.main(["machines", "--set-up"]) == 0
        out = capsys.readouterr().out
        assert "Room for runs: 0 of" in out and "Waiting: nobody" in out
        assert settings.read_text() == f"{lines}\n"


def test_whoever_finds_the_room_blocked_is_told_the_way_out(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    """Which run it is, since when, and the one command. Both to who wants to run something and to who looks."""
    monkeypatch.setattr(run_service, "_CGROUPS", str(home))
    unit = f"harness-run-{1:08x}-{2:016x}.service"
    group = Path(run_service.group_of(unit))
    group.mkdir(parents=True)
    (group / "cgroup.events").write_text("populated 1\n")
    os.utime(group / "cgroup.events", (0, 1_700_000_000))
    since = time.strftime("%Y-%m-%dT%H:%M", time.localtime(1_700_000_000))

    def one(_self: object) -> list[Run]:
        return [Run(unit, LEAST, "", "", "", "", True, 0, 0, "not_listed")]

    monkeypatch.setattr(run_service.UserServices, "runs", one)
    ask = ["run", "--limit", "9s", "--wait", "0s", "--memory", "0.5", "--", "true"]
    assert harness_cli.main(ask) == 70
    assert harness_cli.main(["machines"]) == 0
    out, err = capsys.readouterr()
    assert "refused: error code=room_run_unknown" in err and "Blocked: " in out
    assert "Room for runs: 0 of" in out
    for said in (out, err):
        assert (
            f"on {os.uname().nodename} nobody can say what {unit} takes (not_listed, since {since})"
            in said
        )
        assert f"ends it: echo 1 > {group}/cgroup.kill" in said


def test_a_report_that_cannot_be_written_hides_no_end(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    def full(*_: object) -> None:
        raise HarnessError("file_no_space")

    Seen(monkeypatch, over("finished", 7))
    monkeypatch.setattr(files, "atomic_write", full)
    argv = ["run", "--limit", "9s", "--report", str(home / "r"), "--", "x"]
    assert harness_cli.main(argv) == 7
    assert "no report could be written (file_no_space)" in capsys.readouterr().err
    assert (home / "r").read_text() == ""
