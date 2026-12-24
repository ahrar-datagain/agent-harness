"""`harness run --on` from the command line to the report, with a stand-in for the ssh program."""

import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import room as room_cli
from harness_core import (
    content,
    durations,
    machines,
    parts,
    paths,
    results,
    room,
    spread,
    trip,
)
from harness_core.errors import HarnessError
from harness_core.results import read_report
from harness_core.run_service import Outcome, UserServices, nothing

# It takes what ssh would be given and runs the command in the home of the other machine.
SSH = """#!/bin/sh
echo "$@" >> {base}/asked
while [ "$1" != "--" ]; do shift; done
[ "$2" = alias ] || {{ echo "no such machine" >&2; exit 255; }}
cd {base}/there && HOME={base}/there exec sh -c "$3"
"""


ROOM = "\n".join(
    [
        "[room]",
        *("cores = 2", "memory_gb = 2", "disk_gb = 2"),
        *(f'{name} = "off"' for name in room.SETTINGS[3:-2]),
        *('pause_file = "~/check-room/pause"', "end = true", ""),
    ]
)


# A machine that is always idle. Otherwise a test would wait until this one has an idle core.
QUIET = (
    "import time; room.read_machine=lambda _folder,runs,**_: room.Reading(time.monotonic(),"
    "time.monotonic()*9,9,99<<30,0.0,99<<30,{run.unit:0 for run in runs})"
)


def as_they_lie(_folder: Path, _names: object) -> bool:
    return True


def _manager() -> bool:
    if sys.platform != "linux":
        return False
    try:
        UserServices(Path("/nowhere")).runs()
    except HarnessError:
        return False
    return True


pytestmark = pytest.mark.skipif(
    not _manager(), reason="no user service manager answers here"
)


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in tuple(os.environ):
        if key.startswith("XDG_") and key != "XDG_RUNTIME_DIR":
            monkeypatch.delenv(key)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/ssh").write_text(SSH.format(base=tmp_path))
    (tmp_path / "bin/ssh").chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = tmp_path / "home/code"
    settings = ".config/agent-harness/host.toml"
    for home, text in (
        ("there", ROOM),
        (
            "home",
            f'[machines.big]\nssh = "alias"\nfolder = "ours"\npython = "{sys.executable}"\n'
            f'uv = "{shutil.which("uv") or "uv"}"\ncheckouts = ["~/code"]\n',
        ),
    ):
        (tmp_path / home / settings).parent.mkdir(parents=True)
        (tmp_path / home / settings).write_text(text)
    repo.mkdir()
    (repo / "test_a.py").write_text("def test_1(): pass\ndef test_2(): assert 0\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "x")
    monkeypatch.chdir(repo)
    # The files of this checkout go there as they lie, committed or not. And this test may itself be in a run.
    monkeypatch.setattr(content, "committed", as_they_lie)
    monkeypatch.setattr(trip, "outside", lambda: None)
    last = "sys.exit(trip.serve"
    more = f"from harness_core import room; room.outside=lambda: None\n{QUIET}\n{last}"
    start = trip._START.replace(last, more)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(trip, "_START", start)
    return tmp_path


def git(repo: Path, *argv: str) -> str:
    who = ("-c", "user.name=x", "-c", "user.email=x@example.org")
    return subprocess.run(
        ["git", "-C", repo, *who, *argv], check=True, capture_output=True, text=True
    ).stdout.strip()


ASK = ["run", "--on", "big", "--memory", "0.5", "--disk", "0", "--limit", "1m"]


def test_a_test_run_on_another_machine(
    base: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    repo = Path.cwd()
    (repo / "test_a.py").write_text("def test_3(): pass\n")
    (repo / "deep").mkdir()
    os.chdir(repo / "deep")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    report = base / "report.json"
    code = harness_cli.main([*ASK, "--tests", "--report", str(report), "--", *command])
    out, err = capfd.readouterr()
    assert code == 1 and "1 failed, 1 passed" in out
    assert "harness run: what is not committed does not travel" in err
    assert "harness run: 2 tests found: 1 passed, 0 skipped, 1 failed" in err
    row = read_report(report)
    assert (row["outcome"], row["exit_code"], row["removed"]) == ("finished", 1, True)
    assert row["proof"] == "tests" and "only its exit code" not in err
    assert row["commit"] == git(repo, "rev-parse", "HEAD")
    assert row["tree"] == git(repo, "rev-parse", "HEAD^{tree}")
    assert (row["machine"], row["command"]) == ("big", command)
    assert row["tests"]["not_passed"] == ["test_a.py::test_2"]
    assert row["tests"]["runtimes"]["python"] == [platform.python_version()]
    assert not [*(base / "there/ours").glob("trip-*")]
    asked = (base / "asked").read_text()
    for option in ("BatchMode=yes", "ForwardAgent=no", "ClearAllForwardings=yes"):
        assert f"-o{option}" in asked
    assert "pytest" not in asked


def test_a_change_of_the_content_is_said_and_a_proof_is_not_believed(
    base: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    script = f"for n in $(seq 30); do touch new$n; done; echo >> test_a.py; {sys.executable} -m pytest -q -k test_1"
    assert harness_cli.main([*ASK, "--", "sh", "-c", script]) == 0
    err = capfd.readouterr().err
    assert "not as in the commit: only in the folder: new1\n" in err
    assert "more, see --report" in err
    assert harness_cli.main([*ASK, "--tests", "--", "sh", "-c", script]) == 70
    last = capfd.readouterr().err.splitlines()[-1]
    assert "proves nothing (the command changed files of the commit)" in last


def test_what_may_not_go_never_connects(
    base: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    os.chdir(base)
    git(base, "init", "-q", "other")
    os.chdir(base / "other")
    assert harness_cli.main([*ASK, "--", "true"]) == 70
    assert "machine_not_for_this_checkout" in capfd.readouterr().err
    os.chdir(base / "home/code")
    assert harness_cli.main([*ASK, "--commit", "nope", "--", "true"]) == 70
    assert harness_cli.main(["run", "--limit", "1m", "--tests", "--", "true"]) == 2
    (base / "home/code/.gitattributes").write_text("*.py filter=lfs\n")
    git(base / "home/code", "add", "-A")
    git(base / "home/code", "commit", "-qm", "behind a filter")
    assert harness_cli.main([*ASK, "--", "true"]) == 70
    said = capfd.readouterr().err
    assert "content_has_filter path=checkout:test_a.py" in said
    assert not (base / "asked").exists()


def test_a_job_goes_where_there_is_room(
    base: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never to another machine that has not said so. This one has no room set, so nothing can start here."""
    monkeypatch.setattr(machines, "ANSWER_S", 30.0)
    settings, report = (
        base / "home/.config/agent-harness/host.toml",
        base / "report.json",
    )
    ask = ["run", "--on", "any", *ASK[3:]]
    assert harness_cli.main([*ask, "--", "true"]) == 70
    err = capfd.readouterr().err
    assert "nobody asked has room now, so it waits here. here: that machine has" in err
    assert not (base / "asked").exists()
    settings.write_text(settings.read_text() + "any = true\n")
    assert harness_cli.main([*ask, "--report", str(report), "--", "true"]) == 0
    err = capfd.readouterr().err
    assert "harness run: goes to big. here: that machine has no [room] yet" in err
    row = read_report(report)
    assert (row["machine"], row["outcome"]) == ("big", "finished")
    assert row["proof"] == "exit_code" and "only its exit code says how it went" in err
    # It is asked for this size, and has two cores to give at most. So it is said that waiting would be in vain.
    assert harness_cli.main([*ask, "--cores", "3", "--", "true"]) == 70
    err = capfd.readouterr().err
    assert "it waits here" in err
    assert "big: it asks for more than that machine gives to runs" in err
    # With room here, nobody else is asked.
    (base / "asked").unlink()
    settings.write_text(settings.read_text() + ROOM)
    assert harness_cli.main([*ask, "--", "true"]) == 0
    assert "harness run: goes to here\n" in capfd.readouterr().err
    assert not (base / "asked").exists()


def test_both_machines_are_shown_and_how_trips_ended(
    base: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    settings = base / "home/.config/agent-harness/host.toml"
    text = settings.read_text()
    settings.write_text(text + text.replace("big", "gone").replace("alias", "nowhere"))
    assert harness_cli.main([*ASK, "--", "true"]) == 0
    capfd.readouterr()
    assert harness_cli.main(["machines"]) == 0
    out = capfd.readouterr().out
    assert "--- here\n" in out and "--- big\nRoom for runs: 0 of 2 cores" in out
    assert "--- gone\nNo answer: connection_closed" in out
    assert "Trips of the last 30 days: 1 finished" in out
    assert harness_cli.main(["machines", "--json"]) == 0
    rows = json.loads(capfd.readouterr().out)
    assert [row["name"] for row in rows["machines"]] == ["here", "big", "gone"]
    assert rows["trips"] == {"finished": 1}


def test_a_set_in_parts_on_this_machine(
    base: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a clean copy: what is not committed plays no part, and nothing is asked of another machine."""
    repo, settings = Path.cwd(), base / "home/.config/agent-harness/host.toml"
    settings.write_text(f"{ROOM}[machines]\n")
    (repo / "test_b.py").write_text("def test_1(): pass\ndef test_2(): pass\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "two files")
    (repo / "test_a.py").write_text("def broken(:\n")
    state, now = (base / f"home/{at}/agent-harness" for at in (".local/state", ".cache"))  # fmt: skip
    (state / "trips/trip-abcdefgh").mkdir(parents=True)
    report = base / "report.json"
    pytest_run = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    ask = ["run", "--on", "here", "--parts", "2", "--tests", *ASK[3:]]
    code = harness_cli.main([*ask, "--report", str(report), "--", *pytest_run])
    out, err = capfd.readouterr()
    assert code == 1 and "--- part 1 of 2\n" in out and out.count("--- part") == 1
    assert "4 tests found in 2 parts: 3 passed, 0 skipped, 1 failed" in err
    assert "harness run: failed: test_a.py::test_2" in err and "part: " not in err
    row = read_report(report)
    assert (row["outcome"], row["exit_code"], row["machine"]) == ("finished", 1, "here")
    assert [part["tests"] for part in row["tests"]["parts"]] == [2, 2]
    # Enough to run the part once more that did not pass.
    assert [part.get("given") for part in row["tests"]["parts"]] == [
        ["test_a.py::test_1", "test_a.py::test_2"],
        None,
    ]
    assert row["tests"]["runtimes"]["python"] == [platform.python_version()]
    assert not (base / "asked").exists()
    # Not in the state folder any more, and what a killed one had left there is gone.
    assert (now / "trips").is_dir() and not [*now.glob("trips/trip-*")]
    assert not [*(state / "trips").iterdir()]
    # The next one is cut by what this one took. Without that it runs all the same, and says so.
    passed = {"test_a.py::test_1", "test_b.py::test_1", "test_b.py::test_2"}
    sent: list[object] = []
    travel = trip.travel

    def watched(*args: Any, **more: Any) -> trip.Arrival:
        sent.append(more["seconds"])
        return travel(*args, **more)

    monkeypatch.setattr(trip, "travel", watched)
    (times,) = (state / "durations").glob("*.json")
    # What travels has the times of tests of other commits too, so it names none.
    timed = {results.timed(name) for name in passed}
    for text, named in ((times.read_text(), timed), ("{", set[str]())):
        times.write_text(text)
        assert harness_cli.main([*ask, "--", *pytest_run]) == 1
        said = capfd.readouterr().err
        assert {*sent.pop()} == named and "3 passed, 0 skipped, 1 failed" in said  # pyright: ignore
        # Who waits for the whole hears of an error as soon as its part has ended.
        early = re.search(r"after \d+ s: failed: test_a.py::test_2\n", said)
        assert early and early.start() < said.index("4 tests found")
        for told in ("every test counts the same (", "the tests took is not kept ("):
            why = f"{told}error code=state_file_invalid path="
            assert (why in said and times.name in said) == (not named), said
    ask.remove("--tests")
    assert harness_cli.main([*ask, "--", "x"]) == 2


def test_one_set_on_all_machines_that_take_it_unasked(
    base: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, settings = Path.cwd(), base / "home/.config/agent-harness/host.toml"
    text = settings.read_text().replace("machines.big", "helpers.big")
    settings.write_text(f"{ROOM}[machines]\n{text}any = true\n")
    for name in "abc":
        slow = "import time\ndef test_1(): time.sleep(1)\ndef test_2(): pass\n"
        (repo / f"test_{name}.py").write_text(slow)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "three files")
    report = base / "report.json"
    pytest_run = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    ask = ["run", "--on", "all", "--parts", "4", "--tests", *ASK[3:]]
    code = harness_cli.main([*ask, "--report", str(report), "--", *pytest_run])
    err, row = capfd.readouterr().err, read_report(report)
    assert (
        code == 0 and "6 tests found in 4 parts: 6 passed, 0 skipped, 0 failed" in err
    )
    ran = {name: end["parts"] for name, end in row["machines"].items()}
    assert row["machine"] == "all" and {*ran} == {"here", "big"}
    assert (
        sorted(ran["here"] + ran["big"]) == [1, 2, 3, 4] and ran["here"] and ran["big"]
    )
    for name, had in ran.items():
        assert f"harness run: {name}: {len(had)} part" in err
        assert {one["on"] for one in row["tests"]["parts"] if one["part"] in had} == {
            name
        }
    # Whoever finds no test has passed none, whatever the command returns.
    report = base / "none.json"
    assert harness_cli.main([*ask, "--report", str(report), "--", "true"]) == 70
    row = read_report(report)
    assert (row["outcome"], row["reason"]) == ("incomplete", "not_all_found")
    # In a checkout that is not in the entry nobody hears of it.
    elsewhere = base / "elsewhere"
    git(repo, "clone", "-q", ".", str(elsewhere))
    for folder, seen in ((repo, True), (elsewhere, False)):
        monkeypatch.chdir(folder)
        assert harness_cli.main(["machines"]) == 0
        assert ("--- big" in capfd.readouterr().out) == seen
    # One that is wrong is said, and not left out.
    monkeypatch.chdir(repo)
    settings.write_text(settings.read_text() + "numbers = true\n")
    assert harness_cli.main(["machines"]) != 0
    assert "machine_settings_invalid" in capfd.readouterr().err


def test_how_it_stands_is_said_once_and_each_failed_test_once(
    capfd: pytest.CaptureFixture[str],
) -> None:
    heard = room_cli._early()  # pyright: ignore[reportPrivateUsage]
    end = Outcome("finished", 0, ended=True, looked=True)
    so_far = parts.Gathered(parts=[["a", "b"], ["c"], ["d"]])
    heard(so_far)
    said = list[str]()
    for number, rows in (
        (1, [["passed", "a"], ["skipped", "b"]]),
        (2, [["failed", "c"]]),
        (3, [["passed", "d"]]),
    ):
        so_far.ends[number] = end
        so_far.rows += rows
        heard(so_far)
        said.append(re.sub(r"after \d+ s", "then", capfd.readouterr().err))
    assert said == [
        "",
        "harness run: then: failed: c\n"
        "harness run: then: 3 of 4 tests have a result, 1 failed. The others go on\n",
        "",
    ]


@pytest.mark.parametrize("how", ["timed_out", "lost", "no_room", "cancelled"])
def test_a_part_that_ended_without_results_has_not_passed(
    capfd: pytest.CaptureFixture[str], how: Any
) -> None:
    """Whoever reads the early line would take "none failed" for all of them."""
    so_far = parts.Gathered(parts=[["a", "b"], ["c", "d", "e"], ["f"]])
    so_far.rows = [["found", name] for name in "abcdef"]
    so_far.rows += [["passed", "a"], ["passed", "b"], ["passed", "c"]]
    so_far.ends = {1: Outcome("finished", 0), 2: Outcome(how, reason="x")}
    room_cli._early()(so_far)  # pyright: ignore[reportPrivateUsage]
    said = re.sub(r"after \d+ s", "then", capfd.readouterr().err)
    assert said == (
        "harness run: then: 3 of 6 tests have a result, none failed, "
        "and 2 have none though their part has ended. The others go on\n"
    )


def test_a_machine_that_was_not_needed_is_no_lost_trip(
    base: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = base / "home/.config/agent-harness/host.toml"
    settings.write_text(settings.read_text() + "any = true\n")
    here, ran = (
        Outcome("finished", 0, ended=True, looked=True),
        {"here": [1], "big": []},
    )
    for end, said, noted in (
        (nothing("cancelled", spread.NOT_NEEDED), "big: 0 parts\n", {}),
        (
            Outcome("lost", reason="connection_closed"),
            "Part 3, 4 may have been at work there\n",
            {"lost:connection_closed": 1},
        ),
    ):
        broke = {"here": [], "big": [3, 4] if noted else []}
        ends = {"here": here, "big": end}
        done = spread.Spread(trip.Arrival(here), ends, ran, broke)

        def travel(*_: Any, done: spread.Spread = done, **_more: Any) -> spread.Spread:
            return done

        monkeypatch.setattr(spread, "travel", travel)
        ask = ["run", "--on", "all", "--parts", "1", "--tests", *ASK[3:]]
        assert harness_cli.main([*ask, "--", "true"]) == 0
        assert said in capfd.readouterr().err
        assert machines.ends(paths.resolve()) == noted


def loom(base: Path, home: str, name: str = "loom-7", version: str = "7.1.0") -> Path:
    """An invented program that calls itself `node`, so what a test finds can be compared, and a line for it."""
    at = base / f"{home}-{name}/{name.rpartition('-')[0]}"
    at.parent.mkdir()
    at.write_text(f"#!/bin/sh\necho v{version}\n")
    at.chmod(0o755)
    settings = base / home / ".config/agent-harness/host.toml"
    settings.write_text(f'{settings.read_text()}[tools]\n{name} = "{at}"\n')
    return at


def test_a_tool_and_a_preparation_stand_in_the_report(
    base: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    repo, report = Path.cwd(), base / "report.json"
    loom(base, "there", "node-7")
    (repo / "test_a.py").write_text("def test_1(): assert open('made').read() == 'x y'\n")  # fmt: skip
    git(repo, "commit", "-qam", "needs what is made first")
    more = ["--tool", "node-7", "--prepare", "sh -c 'printf \"x y\" > made'", "--prepare", "test -s made"]  # fmt: skip
    pytest_run = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    code = harness_cli.main([*ASK, *more, "--tests", "--report", str(report), "--", *pytest_run])  # fmt: skip
    err = capfd.readouterr().err
    assert code == 0 and "preparation" not in err
    row = read_report(report)
    # What a test finds under this name is what was asked for.
    assert (row["tools"], row["tests"]["runtimes"]["node"]) == ({"node-7": "7.1.0"}, ["7.1.0"])  # fmt: skip
    assert [one["argv"] for one in row["prepare"]] == [["sh", "-c", 'printf "x y" > made'], ["test", "-s", "made"]]  # fmt: skip
    assert [one["exit_code"] for one in row["prepare"]] == [0, 0]
    assert row["command"] == pytest_run and row["changed"] == [["only in the folder", "made"]]  # fmt: skip
    # Without them the fields are there and empty.
    report.unlink()
    assert harness_cli.main([*ASK, "--report", str(report), "--", "true"]) == 0
    row = read_report(report)
    assert (row["tools"], row["prepare"]) == ({}, [])


def test_what_was_missing_is_said(
    base: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    report = base / "report.json"
    loom(base, "there", "loom-8", "8.0.0")
    ask = [*ASK, "--report", str(report)]
    assert harness_cli.main([*ask, "--tool", "loom-7", "--", "true"]) == 70
    said = capfd.readouterr()
    assert f"on {socket.gethostname()}: [tools] in host.toml has no line loom-7" in said.out  # fmt: skip
    assert "not started ([tools] in its host.toml has no such line)" in said.err
    row = read_report(report)
    assert (row["outcome"], row["reason"], row["tools"]) == ("not_started", "tool_unknown", {})  # fmt: skip
    report.unlink()
    more = ["--tool", "loom-8", "--prepare", "true", "--prepare", "sh -c 'exit 3'"]
    assert harness_cli.main([*ask, *more, "--", "true"]) == 70
    err = capfd.readouterr().err
    assert "harness run: preparation: sh -c 'exit 3': exit 3" in err
    assert "preparation: true" not in err
    assert "not started (a preparation did not succeed)" in err
    row = read_report(report)
    assert (row["reason"], row["tools"]) == ("prepare_failed", {"loom-8": "8.0.0"})
    assert [one["exit_code"] for one in row["prepare"]] == [0, 3]


def test_a_job_goes_where_its_tool_is(
    base: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(machines, "ANSWER_S", 30.0)
    settings = base / "home/.config/agent-harness/host.toml"
    settings.write_text(settings.read_text() + "any = true\n" + ROOM)
    ask = ["run", "--on", "any", *ASK[3:], "--tool", "loom-7", "--", "loom"]
    loom(base, "there")
    assert harness_cli.main(ask) == 0
    said = capfd.readouterr()
    assert "goes to big. here: [tools] in its host.toml has no such line" in said.err
    assert said.out == "v7.1.0\n"
    # Nobody has it. Then it is not started, and does not wait for a machine that will never have room.
    (base / "there/.config/agent-harness/host.toml").write_text(ROOM)
    assert harness_cli.main(ask) == 70
    assert "not started ([tools] in its host.toml" in capfd.readouterr().err


@pytest.mark.parametrize(
    ("more", "says"),
    [
        (["--tool", "loom"], "as node-22"),
        (["--tool", "loom-7.1"], "as node-22"),
        (["--tool", "loom-7", "--tool", "loom-8"], "each program with one version"),
        (["--tool", "loom-7", "--tool", "loom-7"], "each program with one version"),
        (["--prepare", ""], "one command without a shell"),
        (["--prepare", "npm ci && npm test"], "one command without a shell"),
        (["--prepare", "sort < names"], "one command without a shell"),
        (["--prepare", "echo 'open"], "one command without a shell"),
    ],
)
def test_what_cannot_be_meant_is_refused_at_once(
    base: Path, capfd: pytest.CaptureFixture[str], more: list[str], says: str
) -> None:
    assert harness_cli.main([*ASK, *more, "--", "true"]) == 2
    assert says in capfd.readouterr().err and not (base / "asked").exists()


WAYS = {
    "--on here": 70,
    "--on any": 70,
    "--on big": 70,
    "--on here --commit HEAD": 70,
    "--on here --tests": 70,
    "--on here --tests --parts 2": 70,
    "--on any --tests --parts 2": 70,
    "--on all --tests --parts 2": 70,
    "--on all --tests": 2,
    "--on here --tool loom-7 --prepare x": 70,
    "--on here --temp-in-memory": 70,
    # Without --on there is no way to these at all.
    "--commit HEAD": 2,
    "--tests": 2,
    "--parts 2": 2,
    "--tests --parts 2": 2,
    "--tool loom-7": 2,
    "--prepare x": 2,
    "--temp-in-memory": 2,
}


@pytest.mark.parametrize("way", WAYS)
def test_without_its_switch_there_is_no_way_into_a_trip(
    base: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    way: str,
) -> None:
    def connected(*_args: object, **_more: object) -> None:
        raise AssertionError("something has connected")

    monkeypatch.setattr(trip, "_connected", connected)
    settings = base / "home/.config/agent-harness/host.toml"
    settings.write_text(ROOM)
    code = harness_cli.main(["run", *way.split(), *ASK[3:], "--", "true"])
    err = capfd.readouterr().err
    assert code == WAYS[way]
    assert ("machines_not_set" in err and "[machines]" in err) == (code == 70)
    assert harness_cli.main(["machines"]) == 0


@pytest.mark.parametrize("on", ["here", "big", "any"])
def test_nothing_is_started_a_second_time(
    base: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    on: str,
) -> None:
    """After the content is there, "not started" is only said. If that is wrong, a second start would run it twice."""
    settings = base / "home/.config/agent-harness/host.toml"
    settings.write_text(settings.read_text() + "any = true\n")
    gone = list[object]()

    def travel(machine: object, *_args: object, **_more: object) -> trip.Arrival:
        gone.append(machine)
        return trip.Arrival(Outcome("not_started", reason="content_failed"))

    def look(machine: trip.Machine, *_asked: object) -> dict[str, str]:
        return {"obstacle": "cores_taken" if machine.reach[0] == "sh" else ""}

    monkeypatch.setattr(trip, "travel", travel)
    monkeypatch.setattr(trip, "look", look)
    assert harness_cli.main(["run", "--on", on, *ASK[3:], "--", "true"]) == 70
    assert len(gone) == 1 and "not started (content_failed)" in capfd.readouterr().err


def test_a_result_is_reported_whatever_becomes_of_the_times(
    base: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a full machine no program can be started any more, and Git has to say whose times they are."""
    settings, report = (
        base / "home/.config/agent-harness/host.toml",
        base / "report.json",
    )
    settings.write_text(f"{ROOM}[machines]\n")
    rows = [["with", f"python {platform.python_version()}"], ["found", "a"]]
    rows += [["passed", "a"], ["took", "1.5 a"], ["over", ""]]

    def travel(*_args: object, **more: object) -> trip.Arrival:
        assert more["seconds"] == {}
        end = Outcome("finished", exit_code=0, ended=True, looked=True, removed=True)
        return trip.Arrival(end, tests=results.judge(rows) | {"of": 1, "parts": []})

    def full(*_args: object) -> None:
        raise BlockingIOError

    monkeypatch.setattr(trip, "travel", travel)
    monkeypatch.setattr(durations, "known", full)
    monkeypatch.setattr(durations, "learn", full)
    ask = [
        "run",
        "--on",
        "here",
        "--tests",
        "--parts",
        "1",
        "--temp-in-memory",
        *ASK[3:],
    ]
    assert harness_cli.main([*ask, "--report", str(report), "--", "x"]) == 0
    row = read_report(report)
    assert (row["tests"]["passed"], row["temp_in_memory"]) == (1, True)
    assert capfd.readouterr().err.count("(BlockingIOError)") == 2


def test_only_the_part_that_stopped_the_others_is_named(
    base: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, report = (
        base / "home/.config/agent-harness/host.toml",
        base / "report.json",
    )
    settings.write_text(f"{ROOM}[machines]\n")
    how = {"outcome": "not_started", "exit_code": None, "tests": 1, "failed": 0}
    rows = [how | {"part": 1, "outcome": "no_room", "reason": "cores_taken"}]
    rows += [how | {"part": n, "reason": "not_tried"} for n in range(2, 49)]
    seen = {"of": 48, "tests": 48, "passed": 0, "skipped": 0, "failed": 0}
    seen |= {"not_passed": [], "wrong": [], "parts": rows, "seconds": {}}

    def travel(*_args: object, **_more: object) -> trip.Arrival:
        return trip.Arrival(Outcome("no_room", reason="cores_taken"), tests=seen)

    monkeypatch.setattr(trip, "travel", travel)
    ask = ["run", "--on", "here", "--tests", "--parts", "48", *ASK[3:]]
    assert harness_cli.main([*ask, "--report", str(report), "--", "x"]) == 75
    err = capfd.readouterr().err
    assert err.count("part: ") == 1 and "part: 1: not run: no room" in err
    assert len(read_report(report)["tests"]["parts"]) == 48


@pytest.mark.parametrize("change", ["any = false\n", "any = true\n"])
def test_a_machine_that_changes_its_mind_while_it_is_asked_gets_nothing(
    base: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """It has room, and by then its entry says no, or stands for another machine."""
    settings = base / "home/.config/agent-harness/host.toml"
    entry = settings.read_text()
    settings.write_text(entry + "any = true\n")

    def look(machine: trip.Machine, *_asked: object) -> dict[str, str]:
        if machine.reach[0] == "sh":
            return {"obstacle": "cores_taken"}
        other = entry.replace("alias", "nowhere") if "true" in change else entry
        settings.write_text(other + change)
        return {"obstacle": ""}

    monkeypatch.setattr(trip, "look", look)
    assert harness_cli.main(["run", "--on", "any", *ASK[3:], "--", "true"]) == 70
    err = capfd.readouterr().err
    assert "goes to big" in err and "host.toml has changed meanwhile" in err
    assert not (base / "asked").exists()
