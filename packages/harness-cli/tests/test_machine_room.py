"""`harness run` and `harness machines`: what a caller types, reads and gets back."""

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import room as cli
from harness_core import paths, room
from harness_core.errors import HarnessError
from harness_core.run_service import GIB, Outcome, Size, UserServices


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in tuple(os.environ):
        if key.startswith("XDG_") and key != "XDG_RUNTIME_DIR":
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / ".config/agent-harness"
    folder.mkdir(parents=True)
    (folder / "host.toml").write_text("[room]\ncores = 1\nmemory_gb = 1\ndisk_gb = 1\n")
    return tmp_path


def _manager() -> bool:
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
        self.argv: list[str] = []
        self.asked: dict[str, Any] = {}
        self.answer = answer
        monkeypatch.setattr(room.Room, "__init__", lambda *_: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        monkeypatch.setattr(room.Room, "run", self.run)

    def run(self, argv: list[str], **asked: Any) -> Outcome:
        self.argv, self.asked = argv, asked
        for reason in ("in_line", "in_line", "measuring", "cores_taken"):
            asked["tell"](reason)
        if isinstance(self.answer, HarnessError):
            raise self.answer
        return self.answer


def test_what_is_typed_is_what_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = Seen(monkeypatch, Outcome("finished", 0))
    line = (
        "run --cores 6 --memory 12.5 --disk 0 --for hand-in --limit 5m --wait 2h --label a/b "
        "-- tool --cores 9 -- x"
    )
    assert harness_cli.main(line.split()) == 0
    assert seen.argv == ["tool", "--cores", "9", "--", "x"]
    asked = seen.asked
    assert asked["size"] == Size(6, int(12.5 * GIB), 0)
    assert (asked["purpose"], asked["limit"], asked["wait"], asked["label"]) == (
        "hand-in",
        300,
        7200,
        "a/b",
    )
    assert asked["cwd"] == Path.cwd() and asked["env"] == dict(os.environ)


@pytest.mark.parametrize(
    ("done", "code", "said"),
    [
        (Outcome("finished", 0), 0, ""),
        (Outcome("finished", 3), 3, ""),
        (Outcome("finished", -9), 137, ""),
        (Outcome("no_room", reason="paused"), 75, "another project holds"),
        (Outcome("timed_out"), 124, "time limit"),
        (Outcome("cancelled"), 130, "cancelled"),
        (Outcome("out_of_memory"), 137, "--memory"),
        (
            Outcome("lost", reason="no_result"),
            70,
            "lost: no result, neither passed nor failed. Start it again",
        ),
        (Outcome("incomplete", reason="tests"), 70, "exactly one result"),
        (Outcome("not_started", reason="FileNotFoundError"), 70, "FileNotFoundError"),
        (Outcome("finished", 0, ended=False), 0, "still alive"),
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
    assert harness_cli.main(argv) == code
    out, err = capsys.readouterr()
    lines = err.splitlines()
    assert out == ""
    assert [line for line in lines if "waiting" in line] == [
        "harness run: waiting: others are before this one",
        "harness run: waiting: the cores for runs are taken",
    ]
    assert len(lines) == (3 if said else 2) and said in lines[-1]
    row = json.loads(report.read_text())
    if isinstance(done, HarnessError):
        assert row == {"outcome": "refused", "reason": "room_too_large"}
    else:
        assert row == done.to_dict()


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
        "run --limit 5m --report here -- x",
    ],
)
def test_a_wrong_line_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, home: Path, line: str
) -> None:
    seen = Seen(monkeypatch, Outcome("finished", 0))
    (home / "here").write_text("someone's file")
    assert harness_cli.main(line.split()) == 2 and seen.asked == {}
    assert (home / "here").read_text() == "someone's file"


def test_a_signal_never_waits_for_a_lock_of_the_code_it_interrupts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The signal comes while this very thread holds the lock of the event that says stop."""
    seen: list[bool] = []

    def run(_self: object, _argv: list[str], **asked: Any) -> Outcome:
        stop: threading.Event = asked["cancelled"]
        with stop._cond:  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
            os.kill(os.getpid(), signal.SIGTERM)
        seen.append(stop.wait(10))
        return Outcome("cancelled")

    Seen(monkeypatch, Outcome("cancelled"))
    monkeypatch.setattr(room.Room, "run", run)
    before = signal.getsignal(signal.SIGTERM)
    assert harness_cli.main(["run", "--limit", "9s", "--", "x"]) == 130
    assert seen == [True] and signal.getsignal(signal.SIGTERM) is before


@real
def test_a_real_run_and_what_the_others_see(home: Path) -> None:
    """One runs, one waits behind it, the machine shows both, and an end signal ends all of it."""
    harness = [sys.executable, "-c", "import harness_cli; raise SystemExit(harness_cli.main())"]  # fmt: skip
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
    [("1000", "", True), ("100", "", False), ("1000", 'only_on_cpus = "0"\n', False)],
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
    with (home / ".config/agent-harness/host.toml").open("a") as stream:
        stream.write(setting)
    assert harness_cli.main(["machines"]) == 0
    out = capsys.readouterr().out
    assert ("10 times as much" in out and "Set only_on_cpus" in out) is said


@real
def test_the_machine_without_settings(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".config/agent-harness/host.toml").unlink()
    assert harness_cli.main(["machines"]) == 0
    out = capsys.readouterr().out
    assert "default, no [room] in host.toml" in out and "Waiting: nobody" in out
    assert harness_cli.main(["machines", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["schema"] == 1 and row["machines"][0]["name"] == "here"
