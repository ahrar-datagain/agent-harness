"""Real Git candidates, with simulated machines and a check of the runner interface."""

import hashlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import Executor, Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import harness_cli
from harness_core import candidate_results, parts, results, tools
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment", "candidate_enabled")


def ask(
    repo: Path, cap: pytest.CaptureFixture[str], *args: str, ok: bool = True
) -> dict[str, Any]:
    code = harness_cli.main(["candidate", *args, "--workspace", str(repo), "--json"])
    out = cap.readouterr()
    assert code == (0 if ok else 3), out
    return json.loads(out.out)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    folder = tmp_path / "repo"
    folder.mkdir()
    for args in (
        ["init", "-qb", "main"],
        ["config", "user.name", "Writer"],
        ["config", "user.email", "writer@example.test"],
        ["commit", "-qm", "base", "--allow-empty"],
        ["remote", "add", "origin", str(folder)],
        ["update-ref", "refs/remotes/origin/main", "HEAD"],
        ["switch", "-qc", "feature"],
        ["commit", "-qm", "change", "--allow-empty"],
        ["switch", "-q", "main"],
    ):
        subprocess.run(
            ["git", "-C", str(folder), *args],
            capture_output=True,
            check=True,
            timeout=10,
        )
    return folder


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        capture_output=True,
        timeout=10,
    ).stdout.strip()


type Row = dict[str, Any]
PLAN = """
[[candidate.steps]]
name = "quality"
command = ["inspect", "a file"]
limit_s = 90

[[candidate.steps]]
name = "all"
scope = "full"
command = ["pytest"]
runtimes = { python="3.15" }
parts = 2

[[candidate.steps]]
name = "needed"
scope = "required"
command = ["pytest"]
must_pass = ["tests/test_a.py::test_needed"]
"""
RUN = ("run", "release", "--on", "here")
ACCEPT = ("accept", "a", "--owner", "writer", "--source", "feature")
CHECKLIST = Path(__file__).resolve().parents[1] / "docs" / "candidate-plan.toml"
RENAME = "This candidate changes this step. Publish the plan first, then the rename."


def publish(repo: Path, text: str = PLAN) -> None:
    (repo / ".harness.toml").write_text(text)
    git(repo, "add", "--", ".harness.toml")
    git(repo, "commit", "-qm", "policy")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qC", "feature")
    (repo / "work").write_text("feature")
    git(repo, "add", "--", "work")
    git(repo, "commit", "-qm", "work")
    git(repo, "switch", "-q", "main")


def test_without_a_plan_there_is_no_pass(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ask(repo, capsys, *ACCEPT)
    out = ask(repo, capsys, "check", "release", ok=False)
    assert (
        "no plan of checks here" in out["checks"]["release"]["repo"]["message"].lower()
    )
    assert ask(repo, capsys, *RUN, ok=False)["release_state"] == "unconfirmed"


@pytest.mark.parametrize(
    "change",
    [
        {"command": ["pytest", "-k", "few"]},
        {"command": ["pytest", "tests"]},
        {"command": ["pytest", "--collect-only"]},
        {"command": "pytest"},
        {"command": ["sh", "-c", "pytest"]},
        {"scope": "selection"},
        {"parts": True},
        {"prepare": ["inspect", "{repo}"]},
        {"prepare_hint": "missing command"},
        {"parts": 0},
        {"limit_s": -1},
        {"oops": 1},
        {"runtimes": {"python": ""}},
        {"must_pass": ["a", "a"]},
        {"name": "quality"},
    ],
)
def test_bad_plan_cannot_make_a_partial_run_count(change: Row) -> None:
    policy = tomllib.loads(PLAN)["candidate"]
    policy["steps"][1].update(change)
    with pytest.raises(HarnessError):
        candidate_results.validate(policy)


def test_published_plan_has_no_repository_defaults() -> None:
    steps = candidate_results.validate(tomllib.loads(PLAN)["candidate"])
    assert [s["name"] for s in steps[:2]] == ["quality", "all"]
    assert candidate_results.validate({}) == []
    assert candidate_results.validate({"required_checks": ["legacy"]}) == []


@pytest.mark.parametrize(
    "name", ["example-cli-22", "c++-2", "tool-12345", "a" * 32 + "-1", 42]
)
def test_plan_accepts_the_runners_tool_names(name: object) -> None:
    policy = tomllib.loads(PLAN)["candidate"]
    policy["steps"][0]["tool"] = name
    if isinstance(name, str) and tools.NAME.fullmatch(name):
        assert candidate_results.validate(policy)[0]["tool"] == name
    else:
        with pytest.raises(HarnessError):
            candidate_results.validate(policy)


def test_plan_uses_the_runners_part_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = tomllib.loads(PLAN)["candidate"]
    monkeypatch.setattr(parts, "MOST", 2)
    assert candidate_results.validate(policy)[1]["parts"] == 2
    policy["steps"][1]["parts"] = 3
    with pytest.raises(HarnessError):
        candidate_results.validate(policy)


class Machine:
    def __init__(self) -> None:
        self.files: list[Path] = []
        self.calls: list[list[str]] = []
        self.report: Row = {}
        self.overrides: Row = {}
        self.bad_read = ""
        self.returncode = 0
        self.only = (
            ""  # The command that `overrides` and `returncode` are for, if not all.
        )
        self.others = False

    def invoke(self, repo: Path, args: list[str], *_: object) -> int:
        assert args[0] == sys.executable
        assert args[args.index("-m") + 1 : args.index("-m") + 3] == [
            "harness_cli",
            "run",
        ]
        assert args[args.index("--for") + 1] == "release"
        path = Path(args[args.index("--report") + 1])
        assert path.parent.is_dir() and not path.exists() and path not in self.files
        self.files.append(path)
        self.calls.append(args)
        commit = args[args.index("--commit") + 1]
        command = args[args.index("--") + 1 :]
        tests = "--tests" in args
        self.report = dict(
            schema=1,
            started_at="2026-12-23T12:00:00+00:00",
            finished_at="2026-12-23T12:00:01+00:00",
            command=command,
            machine=args[args.index("--on") + 1],
            run=str(len(self.calls)),
            commit=commit,
            tree=git(repo, "rev-parse", commit + "^{tree}"),
            changed=[["only in the folder", "generated"]],
            exit_code=0,
            outcome="finished",
            reason="",
            ended=True,
            looked=True,
            removed=True,
            proof="tests" if tests else "exit_code",
            tests=None,
            tools={},
            prepare=[],
        )
        if "--prepare" in args:
            argv = shlex.split(args[args.index("--prepare") + 1])
            self.report["prepare"] = [dict(argv=argv, exit_code=0, ran_s=0.25)]
        if tests:
            names = command[1:] or [
                "tests/test_a.py::test_needed",
                "tests/test_b.py::test_ok",
            ]
            seen: Row = dict(
                tests=len(names),
                passed=len(names),
                failed=0,
                skipped=0,
                not_passed=[],
                skipped_names=[],
                wrong=[],
                names=hashlib.sha256(json.dumps(sorted(names)).encode()).hexdigest(),
                collected_names=names,
                results="a" * 64,
                runtimes={"python": ["3.15.2"]},
            )
            if "--parts" in args:
                seen.update(
                    of=2,
                    rest=[],
                    parts=[
                        dict(part=n, tests=1, failed=0, outcome="finished", exit_code=0)
                        for n in (1, 2)
                    ],
                )
            self.report["tests"] = seen
        path.touch()
        self.others = self.only not in ("", command[0])
        return 0 if self.others else self.returncode

    def read(self, path: Path) -> Row:
        assert path == self.files[-1] and path.is_file()
        if self.bad_read:
            raise HarnessError("report_unreadable", detail={"reason": self.bad_read})
        return self.report | ({} if self.others else self.overrides)


class InTurn(Executor):
    """One step after the other, where a test is about what is made of them."""

    def __init__(self, _: int) -> None: ...

    def submit(self, fn: Callable[..., Any], /, *args: Any, **more: Any) -> Future[Any]:
        done = Future[Any]()
        done.set_result(fn(*args, **more))
        return done


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> Machine:
    from harness_core import candidate_runs

    fake = Machine()
    monkeypatch.setattr(candidate_runs, "_invoke", fake.invoke)
    monkeypatch.setattr(candidate_runs, "ThreadPoolExecutor", InTurn)
    monkeypatch.setattr(results, "read_report", fake.read)
    return fake


def test_attempt_uses_published_plan_and_check_never_runs(
    repo: Path, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    publish(repo)
    git(repo, "switch", "-q", "feature")
    (repo / ".harness.toml").write_text(PLAN.replace("inspect", "weaken"))
    git(repo, "commit", "-qam", "change the plan")
    git(repo, "switch", "-q", "main")
    current = ask(repo, capsys, *ACCEPT)
    ask(repo, capsys, "check", "release", ok=False)
    assert not machine.calls
    passed = ask(repo, capsys, *RUN)
    checks = passed["checks"]["release"]["repo"]
    assert checks["plan_changed"] and checks["state"] == "passed"
    assert checks["tip"] == current["release"]["repo"]
    assert [a[a.index("--") + 1 :] for a in machine.calls] == [
        ["inspect", "a file"],
        ["pytest"],
        ["pytest", "tests/test_a.py::test_needed"],
    ]
    assert "--tests" not in machine.calls[0] and "90s" in machine.calls[0]
    assert "--parts" in machine.calls[1] and "--parts" not in machine.calls[2]
    assert all(not f.parent.exists() for f in machine.files)
    assert ask(repo, capsys, "check", "testing")["testing_state"] == "passed"
    assert ask(repo, capsys, "status")["checks"] == passed["checks"]
    assert (
        harness_cli.main(["candidate", "check", "release", "--workspace", str(repo)])
        == 0
    )
    shown = capsys.readouterr().out
    assert "plan changes" in shown and RENAME not in shown
    assert len(machine.calls) == 3
    ask(repo, capsys, "hold", "a", "--reason", "pending")
    ask(repo, capsys, "check", "testing", ok=False)
    tested = ask(repo, capsys, "run", "testing", "--on", "here")
    assert (
        tested["testing_state"] == "passed" and tested["release_state"] == "unconfirmed"
    )
    ask(repo, capsys, "check", "release", ok=False)


def test_failed_retry_and_reader_refusals_do_not_restore_a_pass(
    repo: Path, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    publish(repo)
    ask(repo, capsys, *ACCEPT)
    ask(repo, capsys, *RUN)
    machine.returncode = 1
    machine.overrides = {"exit_code": 1}
    assert ask(repo, capsys, *RUN, ok=False)["release_state"] == "failed"
    machine.overrides = {}
    machine.returncode = 0
    machine.bad_read = "unknown_schema"
    result = ask(repo, capsys, *RUN, ok=False)
    assert result["release_state"] == "unconfirmed"
    assert "unknown_schema" in result["checks"]["release"]["repo"]["jobs"][0]["message"]
    assert ask(repo, capsys, "check", "release", ok=False)["checks"] == result["checks"]
    assert len(machine.calls) == 9  # A step that fails keeps no other one back.
    assert all(not f.parent.exists() for f in machine.files)


@pytest.mark.parametrize("change", ["different", "removed", "unrelated", "missing ID"])
def test_explain_the_first_failure_and_only_advise_on_a_changed_step(
    repo: Path,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    publish(repo)
    if change == "different":
        proposal = PLAN.replace("a file", "renamed file")
    elif change == "removed":
        proposal = PLAN[PLAN.index("[[candidate.steps]]", 5) :]
    else:
        proposal = PLAN.replace("test_needed", "test_renamed")
    git(repo, "switch", "-q", "feature")
    (repo / ".harness.toml").write_text(proposal)
    git(repo, "commit", "-qam", "edit the plan")
    git(repo, "switch", "-q", "main")
    ask(repo, capsys, *ACCEPT)
    if change == "missing ID":

        def renamed(path: Path) -> Row:
            row = machine.read(path)
            if seen := row["tests"]:
                names = ["tests/test_a.py::test_renamed", "tests/test_b.py::test_ok"]
                seen.update(
                    collected_names=names, names=candidate_results.digest(names)
                )
            return row

        monkeypatch.setattr(results, "read_report", renamed)
    else:
        machine.returncode = 4
        machine.overrides = {"exit_code": 4}
        machine.only = "inspect"
    out = ask(repo, capsys, *RUN, ok=False)
    jobs = out["checks"]["release"]["repo"]["jobs"]
    job = next(job for job in jobs if job["state"] != "passed")
    if change == "missing ID":
        assert job["state"] == "unconfirmed"
        assert "tests/test_a.py::test_needed" in job["message"]
        assert "not collected" in job["message"]
    else:
        assert job["state"] == "failed"
        assert "exit" in job["message"].lower() and "4" in job["message"]
    assert (RENAME in job.get("advice", "")) == (change != "unrelated")
    for action in (("status",), ("check", "release")):
        saved = ask(repo, capsys, *action, ok=action[0] == "status")
        assert saved["checks"] == out["checks"]
        assert harness_cli.main(["candidate", *action, "--workspace", str(repo)]) == (
            0 if action[0] == "status" else 3
        )
        shown = capsys.readouterr().out
        assert job["message"] in shown
        advised = sum(RENAME in job.get("advice", "") for job in jobs)
        assert shown.count(RENAME) == advised
        assert advised == {"unrelated": 0, "missing ID": 2}.get(change, 1)


def every_step(
    monkeypatch: pytest.MonkeyPatch, step: Callable[[str, Any], str], *names: str
) -> list[tuple[str, str]]:
    """A plan of these steps for two repositories. `step` says how each of them ends."""
    from harness_core import candidate_runs as runs

    def ended(_repo: object, row: Row, _target: object, on: str, open_: Any) -> Row:
        state = step(row["name"], open_)
        return dict(name=row["name"], state=state, message="" if on == "here" else on)

    monkeypatch.setattr(runs, "_step", ended)
    keys = ("app", "web")
    store: Any = SimpleNamespace(repos=dict.fromkeys(keys, Path()))
    plans: Row = {key: [dict(name=f"{key} {n}") for n in names] for key in keys}
    done = runs._all(store, dict(targets=dict.fromkeys(keys)), plans, "here")  # pyright: ignore[reportPrivateUsage]
    assert {key: [job["name"] for job in jobs] for key, jobs in done.items()} == {
        key: [step["name"] for step in plan] for key, plan in plans.items()
    }
    return [(job["name"], job["state"]) for jobs in done.values() for job in jobs]


def test_no_step_waits_for_another_and_the_record_keeps_the_order_of_the_plan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Also after one has failed: whoever has to mend something sees all of it at once."""
    together, first = threading.Barrier(4), threading.Event()

    def step(name: str, _: object) -> str:
        together.wait(10)
        if name == "app lint":
            first.wait(10)  # The first of the plan is the last to end.
        elif "tests" in name:
            first.set()
        return "failed" if name == "web lint" else "passed"

    states = every_step(monkeypatch, step, "lint", "tests")
    assert states == [("app lint", "passed"), ("app tests", "passed"), ("web lint", "failed"), ("web tests", "passed")]  # fmt: skip
    said = capsys.readouterr().err.splitlines()
    assert sorted(said) == [
        "app · app lint · passed",
        "app · app tests · passed",
        "web · web lint · failed",
        "web · web tests · passed",
    ]


def test_two_steps_that_end_together_have_a_line_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Slow(io.StringIO):
        def write(self, text: str) -> int:
            time.sleep(0.01)
            return super().write(text)

    together, said = threading.Barrier(6), Slow()

    def step(_name: str, _runs: object) -> str:
        together.wait(10)
        return "passed"

    monkeypatch.setattr(sys, "stderr", said)
    every_step(monkeypatch, step, "a", "b", "c")
    assert sorted(said.getvalue().splitlines()) == [
        f"{key} · {key} {name} · passed" for key in ("app", "web") for name in "abc"
    ]


@pytest.mark.parametrize("how", ["signal", "error", "error in the last one"])
def test_whatever_ends_the_attempt_ends_each_of_its_runs(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    from harness_core import candidate_runs as runs

    invoke: Callable[..., int] = runs._invoke  # pyright: ignore[reportPrivateUsage]
    sleeps = [sys.executable, "-c", "import time; time.sleep(30)"]
    wrong = "web b" if how == "error in the last one" else "app a"
    codes, before = list[int](), signal.getsignal(signal.SIGTERM)

    def step(name: str, open_: Any) -> str:
        if name == wrong:
            until = time.monotonic() + 10
            while len(open_.open) < 3 and time.monotonic() < until:
                time.sleep(0.01)
            if how != "signal":
                raise HarnessError("candidate_corrupt")
            os.kill(os.getpid(), signal.SIGTERM)
            while not open_.cancelled and time.monotonic() < until:
                time.sleep(0.01)
        # That one asks for its run only now, and gets none.
        codes.append(invoke(Path(), sleeps, open_))
        return "unconfirmed"

    start = time.monotonic()
    if how != "signal":
        with pytest.raises(HarnessError, match="candidate_corrupt"):
            every_step(monkeypatch, step, "a", "b")
    else:
        assert {state for _, state in every_step(monkeypatch, step, "a", "b")} == {"unconfirmed"}  # fmt: skip
    assert time.monotonic() - start < 20
    assert codes == [130] * (4 if how == "signal" else 3)
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_signal_in_the_middle_of_a_cancel_does_not_wait_for_itself() -> None:
    from harness_core import candidate_runs as runs

    open_, ended = runs._Runs(), list[int]()  # pyright: ignore[reportPrivateUsage]

    def terminate() -> None:
        ended.append(1)
        if len(ended) == 1:
            open_.cancel()

    child: Any = type("Child", (), {"terminate": staticmethod(terminate)})()
    open_.open.add(child)
    asked = threading.Thread(target=open_.cancel, daemon=True)
    asked.start()
    asked.join(10)
    assert not asked.is_alive() and ended == [1, 1]


def test_sibling_missing_a_plan_blocks_the_group(
    repo: Path, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    group = repo.parent / "group"
    group.mkdir()
    publish(repo)
    other = group / "other"
    other.mkdir()
    git(other, "init", "-qb", "main")
    git(other, "config", "user.name", "Writer")
    git(other, "config", "user.email", "writer@example.test")
    git(other, "commit", "-qm", "base", "--allow-empty")
    git(other, "remote", "add", "origin", str(other))
    git(other, "update-ref", "refs/remotes/origin/main", "HEAD")
    publish(other, "[review]\n")
    root = repo.rename(group / "repo")
    git(root, "remote", "set-url", "origin", str(root))
    ask(
        group,
        capsys,
        "accept",
        "both",
        "--owner",
        "writer",
        "--source",
        "repo=feature",
        "--source",
        "other=feature",
    )
    out = ask(group, capsys, *RUN, ok=False)
    assert "no plan" in out["checks"]["release"]["other"]["message"].lower()
    assert not machine.calls


def test_publish_the_plan_then_rename_the_file(
    repo: Path,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (repo / "a file").write_text("original")
    git(repo, "add", "--", "a file")
    git(repo, "commit", "-qm", "original file")
    publish(repo)
    git(repo, "switch", "-qc", "plan-only")
    (repo / ".harness.toml").write_text(PLAN.replace("a file", "renamed file"))
    git(repo, "commit", "-qam", "publish the new name")
    git(repo, "switch", "-q", "main")
    ask(repo, capsys, "accept", "plan", "--owner", "writer", "--source", "plan-only")
    first = ask(repo, capsys, *RUN)
    tip = first["release"]["repo"]
    assert machine.calls[0][-2:] == ["inspect", "a file"]
    assert git(repo, "show", tip + ":a file") == "original"
    git(repo, "merge", "--ff-only", tip)
    git(repo, "update-ref", "refs/remotes/origin/main", tip)
    ask(repo, capsys, "refresh")
    git(repo, "switch", "-qc", "rename")
    git(repo, "mv", "a file", "renamed file")
    git(repo, "commit", "-qm", "rename the file")
    git(repo, "switch", "-q", "main")
    ask(repo, capsys, "accept", "file", "--owner", "writer", "--source", "rename")
    machine.calls.clear()
    second = ask(repo, capsys, *RUN)
    assert machine.calls[0][-2:] == ["inspect", "renamed file"]
    assert git(repo, "show", second["release"]["repo"] + ":renamed file") == "original"


def test_only_the_expected_complete_run_counts() -> None:
    step: Row = dict(
        name="all",
        scope="full",
        command=["pytest"],
        tool="node-22",
        runtimes={"python": "3.15"},
        prepare=["setup", "one argument"],
        allow_skips=["needed"],
        parts=3,
    )
    target: Row = dict(commit="a" * 40, tree="b" * 40)
    seen: Row = dict(
        tests=2,
        passed=1,
        failed=0,
        skipped=1,
        skipped_names=["needed"],
        wrong=[],
        collected_names=["needed", "other"],
        runtimes={"python": ["3.15.2"], "node": ["22.1.0"]},
        of=2,
        rest=[],
        parts=[
            dict(part=n, tests=1, failed=0, outcome="finished", exit_code=0)
            for n in (1, 2)
        ],
    )
    base: Row = dict(
        **target,
        command=["pytest"],
        machine="here",
        run="one",
        changed=[],
        outcome="finished",
        exit_code=0,
        ended=True,
        looked=True,
        removed=True,
        proof="tests",
        prepare=[dict(argv=step["prepare"], exit_code=0, ran_s=1.5)],
        tools={"node-22": "v22.1.0"},
        tests=seen,
    )

    def state(report: Row) -> str:
        job = candidate_results.judge(step, target, "here", 0, report)
        assert bool(job["message"]) == (job["state"] != "passed")
        return job["state"]

    def why(report: Row) -> str:
        job = candidate_results.judge(step, target, "here", 0, report)
        assert job["state"] == "unconfirmed"
        return job["message"]

    assert state(base) == "passed"
    assert (
        "part 2" in why(dict(base, tests=dict(seen, parts=seen["parts"][:1]))).lower()
    )
    assert (
        "part 2"
        in why(dict(base, tests=dict(seen, parts=[seen["parts"][0]] * 2))).lower()
    )
    lost = dict(seen, parts=seen["parts"][:1], runtimes={}, rest=["needed"])
    incomplete = why(
        dict(base, outcome="incomplete", reason="part_missing", tests=lost)
    )
    assert "part 2" in incomplete.lower()
    gap = dict(seen, wrong=[["no result", "test_left_out"]])
    assert "test_left_out" in why(
        dict(base, outcome="incomplete", reason="tests", tests=gap)
    )
    skipped = why(dict(base, tests=dict(seen, skipped_names=["test_extra"])))
    assert "test_extra" in skipped and "skip" in skipped.lower()
    unusual = why(dict(base, tests=dict(seen, skipped_names=["case[one\ntwo]"])))
    assert len(unusual.splitlines()) == 1 and "case[one\\ntwo]" in unusual
    timeout = why(
        dict(
            base,
            outcome="not_started",
            reason="prepare_timed_out",
            prepare=[dict(base["prepare"][0], exit_code=None)],
        )
    )
    assert "timed out" in timeout
    wrong_version = why(dict(base, tools={"node-22": "24.5.0"}))
    assert "node-22" in wrong_version and "24.5.0" in wrong_version
    drift = why(dict(base, tools={"node-22": "22.4.0"}))
    assert "22.1.0" in drift and "22.4.0" in drift
    changed = why(
        dict(
            base,
            outcome="incomplete",
            reason="content_changed",
            changed=[["only in the folder", "generated"], ["differs", "tracked.py"]],
        )
    )
    assert "tracked.py" in changed and "generated" not in changed
    setup = why(
        dict(base, prepare=[dict(base["prepare"][0], argv=["setup", "replacement"])])
    )
    assert (
        "preparation" in setup.lower()
        and "one argument" in setup
        and "replacement" in setup
    )
    private = why(
        dict(
            base, prepare=[dict(base["prepare"][0], argv=["setup", "/private/folder"])]
        )
    )
    assert "path" in private and "/private/folder" not in private
    step["runtimes"]["uv"] = "0.13.7"
    many = dict(
        seen,
        runtimes=dict(seen["runtimes"], uv=["0.14.1"]),
        skipped_names=["also_skipped"],
    )
    first = why(dict(base, tests=many))
    assert all(v in first for v in ("uv", "0.13.7", "0.14.1"))
    assert "also_skipped" not in first
    del step["runtimes"]["uv"]
    proof = candidate_results.judge(step, target, "here", 0, base)
    assert proof["prepare"] == [dict(exit_code=0, ran_s=1.5)]
    assert state(dict(base, removed=False)) == "passed"
    for change in (
        dict(machine="elsewhere"),
        dict(tree="c" * 40),
        dict(commit="c" * 40),
        dict(run=""),
        dict(looked=False),
        dict(ended=False),
        dict(proof="exit_code"),
        dict(outcome="incomplete"),
        dict(outcome="not_started", reason="tool_missing"),
        dict(exit_code=1),
        dict(prepare=[]),
        dict(prepare=[step["prepare"]]),
        dict(prepare=base["prepare"] * 2),
        dict(prepare=[dict(base["prepare"][0], argv=["setup", "different"])]),
        dict(prepare=[dict(base["prepare"][0], exit_code=1)]),
        dict(prepare=[dict(base["prepare"][0], exit_code=None)]),
        dict(command=["pytest", "-k", "few"]),
        dict(changed=[["differs", "tracked"]]),
        dict(tools={"node-22": "v22.1.1"}),
        dict(tools={"node-22": "v24.1.0"}),
        dict(tools=dict[str, str]()),
    ):
        assert state(base | change) == "unconfirmed", change
    for damage in (
        dict(skipped_names=["unexpected"]),
        dict(collected_names=["other"]),
        dict(wrong=[["no result", "needed"]]),
        dict(passed=0),
        dict(failed=1),
        dict(rest=["needed"]),
        dict(of=3),
        dict(parts=seen["parts"][:1]),
        dict(parts=[seen["parts"][0]] * 2),
        dict(parts=[seen["parts"][0], dict(seen["parts"][1], exit_code=1)]),
        dict(runtimes={"python": ["3.150.1"], "node": ["22.1.0"]}),
        dict(runtimes={"python": ["3.15.1", "3.15.2"], "node": ["22.1.0"]}),
        dict(runtimes={"python": ["3.15.2"]}),
    ):
        assert state(dict(base, tests=seen | damage)) == "unconfirmed", damage
    seen.update(passed=2, skipped=0, skipped_names=[])
    assert state(base) == "passed"
    assert (
        state(dict(base, tests=dict(seen, collected_names=["other", "replacement"])))
        == "unconfirmed"
    )
    step.update(scope="required", must_pass=["needed", "other"], allow_skips=[])
    base["command"] = ["pytest", "needed", "other"]
    seen["names"] = hashlib.sha256(json.dumps(["needed", "other"]).encode()).hexdigest()
    assert state(base) == "passed"
    assert state(dict(base, tests=dict(seen, names="d" * 64))) == "unconfirmed"
    assert (
        state(dict(base, tests=dict(seen, passed=1, skipped_names=["needed"])))
        == "unconfirmed"
    )


def test_an_interrupted_or_superseded_attempt_cannot_restore_an_old_pass(
    repo: Path,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core import candidate, candidate_runs, paths

    publish(repo)
    ask(repo, capsys, *ACCEPT)
    passed = ask(repo, capsys, *RUN)
    store, _ = candidate.locate(paths.resolve(), repo)
    actual = candidate_runs.latest(store)["release"]
    identity = actual["identity"]
    plans = {
        "repo": candidate_results.approved(repo, identity["targets"]["repo"]["base"])
    }

    request = candidate_runs.Request("release", "here", lambda: None)

    def interrupted(*args: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(candidate_runs, "_invoke", interrupted)
    with pytest.raises(KeyboardInterrupt):
        candidate_runs.execute(store, identity, plans, request)
    check = ask(repo, capsys, "check", "release", ok=False)
    assert (
        check["checks"]["release"]["repo"]["attempt"]
        != passed["checks"]["release"]["repo"]["attempt"]
    )

    def replace(repo: Path, args: list[str], *_: object) -> int:
        monkeypatch.setattr(candidate_runs, "_invoke", machine.invoke)
        machine.overrides = {"exit_code": 1}
        machine.returncode = 1
        candidate_runs.execute(store, identity, plans, request)
        machine.overrides = {}
        machine.returncode = 0
        return machine.invoke(repo, args)

    monkeypatch.setattr(candidate_runs, "_invoke", replace)
    assert ask(repo, capsys, *RUN, ok=False)["code"] == "candidate_changed"
    assert ask(repo, capsys, "check", "release", ok=False)["release_state"] == "failed"


def test_stale_evidence_never_follows_the_tree_alone(
    repo: Path,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import copy

    from harness_core import candidate, candidate_runs, paths

    publish(repo)
    ask(repo, capsys, *ACCEPT)
    record = ask(repo, capsys, *RUN)
    store, _ = candidate.locate(paths.resolve(), repo)
    saved = candidate_runs.latest(store)
    for field in ("commit", "tree", "base", "plan", "jobs", "generation", "version"):
        rows = copy.deepcopy(saved)
        row = rows["release"]
        if field == "jobs":
            row[field]["repo"].pop()
        elif field in ("generation", "version"):
            row["identity"][field] = 1 if field == "version" else "stale"
        else:
            row["identity"]["targets"]["repo"][field] = "stale"

        def read_rows(_store: object) -> Row:
            return rows

        monkeypatch.setattr(candidate_runs, "latest", read_rows)
        assert (
            candidate_results.status(store, record)["release_state"] == "unconfirmed"
        ), field

    older = copy.deepcopy(saved)
    old_job = older["release"]["jobs"]["repo"][0]
    old_job.pop("message")
    old_job["state"] = "unconfirmed"

    def previous_attempt(_store: object) -> Row:
        return older

    monkeypatch.setattr(candidate_runs, "latest", previous_attempt)
    checked = candidate_results.status(store, record)
    assert checked["release_state"] == "unconfirmed"
    assert (
        "no explanation" in checked["checks"]["release"]["repo"]["jobs"][0]["message"]
    )
    assert "message" not in old_job


def test_our_release_checklist_and_all_listed_exceptions_are_accounted_for() -> None:
    doc = tomllib.loads(CHECKLIST.read_text())
    plan = candidate_results.validate(doc["candidate"])
    steps = {step["name"]: step for step in plan}
    assert set(steps) == {
        "lock",
        "lint",
        "format",
        "types",
        "skills",
        "scale",
        "frames",
        "routing",
        "ux",
        "journeys",
        "team",
        "mapped 22",
        "mapped 24",
        "mapped 26",
        "suite",
        "browser",
        "latency",
        "history",
    }
    full = steps["suite"]
    assert full["scope"] == "full" and full["parts"] > 1 and "prepare" not in full
    assert len(full["allow_skips"]) == 23 and len(full["platform_only"]) == 3
    for name, count in (("browser", 17), ("latency", 1), ("history", 2)):
        assert (
            steps[name]["scope"] == "required"
            and len(steps[name]["must_pass"]) == count
        )
        assert set(steps[name]["must_pass"]) <= set(full["allow_skips"])
    assert steps["browser"]["on"] == "here"
    assert steps["browser"]["prepare"] == [
        "npm",
        "ci",
        "--prefix",
        "integrations/playwright",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
    ]
    for major in ("22", "24", "26"):
        mapped = steps["mapped " + major]
        assert mapped["tool"] == "node-" + major and mapped["runtimes"]["node"] == major
        assert (
            mapped["scope"] == "selection"
            and len([n for n in mapped["command"] if n.endswith(".py")]) == 3
        )
    assert all("-c" not in step["command"] for step in plan)


def test_release_checklist_round_trips_through_the_runner(
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the CLI parser, Git resolution, report writer, reader and candidate gate real."""
    from harness_cli import room
    from harness_core import candidate_runs, machines, trip
    from harness_core.run_service import Outcome

    publish(repo, CHECKLIST.read_text())
    plan = candidate_results.approved(repo, "main")
    current = ask(repo, capsys, *ACCEPT)
    tree = git(repo, "rev-parse", current["release"]["repo"] + "^{tree}")
    calls: list[Path] = []

    def invoke(folder: Path, args: list[str], *_: object) -> int:
        assert folder == repo and args[:5] == [
            sys.executable,
            "-I",
            "-m",
            "harness_cli",
            "run",
        ]
        calls.append(Path(args[args.index("--report") + 1]))
        return room.run(args[5:])

    def travel(
        _machine: object, folder: Path, tested: str, argv: list[str], **opts: Any
    ) -> trip.Arrival:
        step = plan[len(calls) - 1]
        assert folder == repo and tested == tree
        assert argv == [*step["command"], *step.get("must_pass", [])]
        assert opts["purpose"] == "release" and opts["limit"] == step.get(
            "limit_s", 2700
        )
        assert opts["count"] == step.get("parts", 0)
        versions = {k: k.rsplit("-", 1)[1] + ".1.0" for k in opts["needs"]}
        prepared = [dict(argv=a, exit_code=0, ran_s=0.25) for a in opts["prepare"]]
        outcome = Outcome(
            "finished",
            exit_code=0,
            run=f"{len(calls):016x}",
            ended=True,
            looked=True,
            removed=True,
        )
        seen = None
        if opts["tests"]:
            skipped = step.get("allow_skips", [])
            ids = step.get("must_pass", ["test_run", *skipped])
            rows = [["with", "python 3.15.2"], ["with", "uv 0.13.7"]]
            rows.extend(["with", f"node {v}"] for v in versions.values())
            rows.extend(["found", i] for i in ids)
            rows.extend(["skipped" if i in skipped else "passed", i] for i in ids)
            seen = results.judge([*rows, ["over", ""]])
            if n := opts["count"]:
                seen.update(
                    of=n,
                    rest=[],
                    parts=[
                        dict(
                            part=i + 1,
                            tests=len(ids[i::n]),
                            outcome="finished",
                            exit_code=0,
                            failed=0,
                        )
                        for i in range(n)
                    ],
                )
        return trip.Arrival(outcome, tests=seen, tools=versions, prepare=prepared)

    def no_host(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.chdir(repo)
    monkeypatch.setattr(candidate_runs, "_invoke", invoke)
    monkeypatch.setattr(candidate_runs, "ThreadPoolExecutor", InTurn)
    monkeypatch.setattr(machines, "for_checkout", no_host)
    monkeypatch.setattr(trip, "travel", travel)
    passed = ask(repo, capsys, *RUN)
    assert passed["release_state"] == "passed"
    assert ask(repo, capsys, "check", "release")["checks"] == passed["checks"]
    assert len(calls) == len(plan) == 18
    assert len(set(calls)) == len(calls)
    assert all(not path.parent.exists() for path in calls)


def test_a_publication_change_while_running_cannot_leave_a_local_pass(
    repo: Path,
    machine: Machine,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    publish(repo)
    ask(repo, capsys, *ACCEPT)

    def publish_during_run(path: Path) -> Row:
        if len(machine.calls) == 1:
            # This repository is also its own origin. Advance the branch but leave
            # the cached tracking ref alone, as another lead's push would.
            git(repo, "commit", "-qm", "published elsewhere", "--allow-empty")
        return machine.read(path)

    monkeypatch.setattr(results, "read_report", publish_during_run)
    assert ask(repo, capsys, *RUN, ok=False)["code"] == "candidate_fetch_required"
    assert ask(repo, capsys, "status")["release_state"] == "unconfirmed"


def test_invalid_published_toml_is_a_settings_refusal(
    repo: Path, machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    publish(repo)
    ask(repo, capsys, *ACCEPT)
    (repo / ".harness.toml").write_text("[broken =")
    git(repo, "commit", "-qam", "malformed")
    with pytest.raises(HarnessError) as error:
        candidate_results.approved(repo, "HEAD")
    assert error.value.code == "candidate_settings_invalid"
    assert not machine.calls


def test_history_preparation_gets_a_non_tip_commit_without_touching_refs(
    tmp_path: Path,
    repo: Path,
    capsys: pytest.CaptureFixture[str],
    machine: Machine,
) -> None:
    policy = tomllib.loads(CHECKLIST.read_text())
    history = next(s for s in policy["candidate"]["steps"] if s["name"] == "history")
    assert history["on"] == "here" and "{repo}" in history["prepare"]
    assert history["prepare"][-1] == "6731eabaa555dbc283bf1e021b2e85ab1fa8883b"
    git(repo, "commit", "--allow-empty", "-qm", "middle")
    old = git(repo, "rev-parse", "HEAD")
    args = [*history["prepare"][:-1], old]
    publish(
        repo,
        PLAN.replace(
            "limit_s = 90",
            'limit_s = 90\non = "here"\nprepare_hint = "Missing the old commit."\nprepare = '
            + json.dumps(args),
        ),
    )
    assert not git(repo, "for-each-ref", "--points-at", old)
    ask(repo, capsys, *ACCEPT)
    local = [str(repo) if k == "{repo}" else k for k in args]
    machine.overrides = {
        "outcome": "not_started",
        "reason": "prepare_failed",
        "exit_code": None,
        "prepare": [dict(argv=local, exit_code=None, ran_s=90.0)],
    }
    refused = ask(repo, capsys, "run", "release", "--on", "other", ok=False)
    assert refused["release_state"] == "unconfirmed"
    assert (
        refused["checks"]["release"]["repo"]["jobs"][0]["advice"]
        == "Missing the old commit."
    )
    first = machine.calls[0]
    assert first[first.index("--on") + 1] == "here"
    resolved = shlex.split(first[first.index("--prepare") + 1])
    assert resolved == local
    job = refused["checks"]["release"]["repo"]["jobs"][0]
    assert "prepar" in job["message"].lower()
    assert str(repo) not in json.dumps(job)
    assert job["prepare"] == [dict(exit_code=None, ran_s=90.0)]
    machine.overrides = {}
    passed = ask(repo, capsys, "run", "release", "--on", "other")
    saved = ask(repo, capsys, "check", "release")
    assert saved["checks"] == passed["checks"]
    job = saved["checks"]["release"]["repo"]["jobs"][0]
    assert job["prepare"] == [dict(exit_code=0, ran_s=0.25)]
    assert str(repo) not in json.dumps(job)
    target = tmp_path / "temporary trip"
    target.mkdir()
    git(target, "init", "-qb", "main")
    git(
        target,
        "-c",
        "user.name=A",
        "-c",
        "user.email=a@example.test",
        "commit",
        "--allow-empty",
        "-qm",
        "new",
    )
    before = git(target, "show-ref")
    git(target, *resolved[1:])
    assert (
        git(target, "show-ref") == before
        and not (target / ".git" / "FETCH_HEAD").exists()
    )
    assert git(target, "rev-list", "--count", old) == "1"
    assert git(target, "cat-file", "-t", old) == "commit"
    assert not git(target, "status", "--porcelain")
