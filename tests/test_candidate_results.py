"""Real Git candidates, with only the machine process and report reader replaced."""

import hashlib
import json
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import candidate_results, results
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


class Machine:
    def __init__(self) -> None:
        self.files: list[Path] = []
        self.calls: list[list[str]] = []
        self.report: Row = {}
        self.overrides: Row = {}
        self.bad_read = ""
        self.returncode = 0

    def invoke(self, repo: Path, args: list[str]) -> int:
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
        return self.returncode

    def read(self, path: Path) -> Row:
        assert path == self.files[-1] and path.is_file()
        if self.bad_read:
            raise HarnessError("report_unreadable", detail={"reason": self.bad_read})
        return self.report | self.overrides


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> Machine:
    from harness_core import candidate_runs

    fake = Machine()
    monkeypatch.setattr(candidate_runs, "_invoke", fake.invoke)
    monkeypatch.setattr(results, "read_report", fake.read, raising=False)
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
    assert "plan changes" in capsys.readouterr().out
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
    assert ask(repo, capsys, "check", "release", ok=False)["checks"] == result["checks"]
    assert len(machine.calls) == 5
    assert all(not f.parent.exists() for f in machine.files)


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
        return candidate_results.judge(step, target, "here", 0, report)["state"]

    assert state(base) == "passed"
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

    def replace(repo: Path, args: list[str]) -> int:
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


def test_our_published_checklist_and_all_listed_exceptions_are_accounted_for() -> None:
    root = Path(__file__).resolve().parents[1]
    doc = tomllib.loads((root / ".harness.toml").read_text())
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
    policy = tomllib.loads(
        (Path(__file__).resolve().parents[1] / ".harness.toml").read_text()
    )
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
