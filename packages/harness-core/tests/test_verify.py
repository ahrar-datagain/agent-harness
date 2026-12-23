"""Integration checks for mapped verification, using private project and state directories."""

import fcntl
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from harness_core import paths, radar, receipts, verify


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / ".harness.toml").write_text("[verify]\ntest_idle_seconds = 3\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    return repo


def _verify(repo: Path, *files: str, cache: bool = False) -> dict[str, Any]:
    return verify.verify_changed(
        paths.resolve(), repo, radar.current_actor(), files, use_cache=cache
    )


def test_success_without_progress_is_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _project(tmp_path, monkeypatch)
    (repo / "test_empty.py").write_text("import os\n\nos._exit(0)\n")
    result = _verify(repo, "test_empty.py")
    assert result["ok"] is False, result["steps"]
    assert result["status"] == "unverified"
    assert not result["receipt"]["ok"]


def test_pytest_progress_outlives_idle_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _project(tmp_path, monkeypatch)
    (repo / "test_many.py").write_text(
        "import time\n\nimport pytest\n\n\n"
        '@pytest.mark.parametrize("i", range(4))\n'
        "def test_slow(i):\n    time.sleep(0.9)\n"
    )
    result = _verify(repo, "test_many.py")
    assert result["ok"] and result["status"] == "passed", result
    assert result["steps"][-1]["duration_ms"] > 3000
    assert _verify(repo, "test_many.py", cache=True)["cached"]


def test_tool_timeout_stops_the_wrappers_child(tmp_path: Path) -> None:
    from harness_core.verify import _run_step  # pyright: ignore[reportPrivateUsage]

    wrapper = """import fcntl, os, time
if os.fork():
    time.sleep(30)
else:
    with open("child", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        print("ready", file=lock, flush=True)
        time.sleep(10)
        print("survived", file=lock, flush=True)
"""
    cmd = [sys.executable, "-IS", "-c", wrapper]
    result = _run_step("pyright", tmp_path, tmp_path, cmd, timeout=3)
    assert result.status == "timeout" and not result.ok
    with (tmp_path / "child").open() as lock:
        # Wait for the child to release the lock even on a regression.
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert lock.read() == "ready\n"


def test_timeout_stops_group_and_supersedes_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _project(tmp_path, monkeypatch)
    files = ("test_first.py", "test_second.py")
    (repo / files[0]).write_text("def test_first():\n    pass\n")
    (repo / files[1]).write_text(
        "import os\nimport time\nfrom pathlib import Path\n\n\n"
        "def test_second():\n"
        '    if not Path("stall").exists():\n        return\n'
        '    with open("attempts", "a") as stream:\n        stream.write("x")\n'
        "    if os.fork() == 0:\n"
        "        import fcntl\n\n"
        '        with open("lock", "w") as stream:\n'
        "            fcntl.flock(stream, fcntl.LOCK_EX)\n"
        "            time.sleep(30)\n"
        "        os._exit(0)\n"
        "    for _ in range(150):\n"
        '        os.write(2, b"noise\\n")\n        time.sleep(0.1)\n'
    )
    # Freeze receipt timestamps so row order is the only tiebreaker.
    import time

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    passed = _verify(repo, *files)
    assert passed["ok"], passed
    key = (repo.name, "pytest-mapped", passed["receipt"]["targets_hash"])

    def flaky(*_: object) -> set[tuple[str, str, str]]:
        return {key}

    monkeypatch.setattr(receipts, "known_flaky_steps", flaky)
    (repo / "stall").touch()
    from harness_cli.radar import run_verify_changed

    assert (
        run_verify_changed(["--no-cache", "--workspace", str(repo), "--json", *files])
        == 124
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["status"] == "timeout" and not result["ok"]
    step = result["steps"][-1]
    assert step["status"] == "timeout" and step["active_file"] == files[1]
    warning = captured.err
    assert repo.name in warning and files[1] in warning and "80%" in warning
    assert (repo / "attempts").read_text() == "x"
    with (repo / "lock").open() as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    cfg = paths.resolve()
    fp = receipts.compute_tree_fingerprint(repo, files)
    assert receipts.lookup_fresh_receipt(cfg, repo, fingerprint=fp) is None
    assert not result["receipt"]["ok"] and not result["flaky_warnings"]
    assert files[1] in json.dumps(result["actionable_failures"])
    assert not receipts.flaky_summary(cfg, repo)["flaky_steps"]
    (repo / "stall").unlink()
    recovered = _verify(repo, *files, cache=True)
    assert recovered["ok"] and not recovered["cached"]


def test_invalid_idle_policy_is_refused() -> None:
    from harness_core import verify_policy
    from harness_core.errors import HarnessError

    assert verify_policy.validate_verify({}).test_idle_seconds == 450
    for value in (0, -1, True, "120", float("inf"), float("nan")):
        with pytest.raises(HarnessError, match="workspace_policy_invalid"):
            verify_policy.validate_verify({"test_idle_seconds": value})
    with pytest.raises(HarnessError, match="workspace_policy_invalid"):
        verify_policy.validate_verify({"test_idle_second": 80})


def test_pytest_runner_handles_collection_and_missing_command(tmp_path: Path) -> None:
    from harness_core.mapped_runner import run_pytest

    tests = ["test_collect.py"]
    (tmp_path / tests[0]).write_text("import time\ntime.sleep(15)\n")
    missing = run_pytest(tmp_path, "sample", ["./missing"], tests, 3)
    assert missing.status == "unavailable_runner" and not missing.ok
    stopped = run_pytest(tmp_path, "sample", [sys.executable, "-m", "pytest"], tests, 3)
    assert stopped.status == "timeout", stopped
    assert (stopped.phase, stopped.active_file) == ("collect", tests[0])


def test_runner_rejects_missing_progress_and_preserves_nonzero(tmp_path: Path) -> None:
    from harness_core.mapped_runner import run_pytest

    tests = ["test_silent.py"]
    command = [sys.executable, "-m", "pytest"]
    for source, status in (
        ("import os\nos._exit(0)\n", "unverified"),
        ("def test_real_failure(): assert False\n", "failed"),
        ("def test_ok(): pass\n", "passed"),
    ):
        (tmp_path / tests[0]).write_text(source)
        step = run_pytest(tmp_path, "sample", command, tests, 10)
        assert step.status == status, step
        assert step.ok == (status == "passed")


def test_mapped_batch_cost_is_independent_of_path_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import sqlite3
    import subprocess

    repo = _project(tmp_path, monkeypatch)
    (repo / ".harness.toml").write_text("[verify]\ntest_idle_seconds = 60\n")
    # Include unrelated tests in every directory. No bare directory may run.
    first = repo / "example.py"
    first.write_text("def test_ok():\n    pass\n")
    files = [f"group_{i // 25}/test_{i}.py" for i in range(1000)]
    for directory in sorted({Path(name).parent for name in files}):
        (repo / directory).mkdir()
        (repo / directory / "test_unrelated.py").write_text("raise AssertionError\n")
    for name in files:
        os.link(first, repo / name)

    connect = sqlite3.connect
    launch = subprocess.Popen
    statements: list[str] = []
    commands: list[str] = []

    def tracked_db(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    def tracked_child(
        cmd: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.Popen[Any]:
        commands.append(Path(cmd[0]).name)
        return launch(cmd, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracked_db)
    monkeypatch.setattr(subprocess, "Popen", tracked_child)

    def cost(size: int) -> tuple[int, list[str]]:
        statements.clear()
        commands.clear()
        result = _verify(repo, *files[:size])
        assert result["ok"], result["steps"]
        assert f"{size} passed" in result["steps"][-1]["output"]
        assert commands.count("python") == 1
        return len(statements), commands.copy()

    # Start with a populated schema in both measurements.
    cost(1)
    one, many = cost(1), cost(1000)
    print("mapped cost", one, many)
    assert one == many


@pytest.mark.parametrize("deselect", [False, True])
def test_no_executed_case_explains_the_gap(tmp_path: Path, deselect: bool) -> None:
    from harness_core.mapped_runner import run_pytest

    tests = ["test_gap.py"]
    (tmp_path / tests[0]).write_text(
        "import pytest\n\ndef test_skipped(): pytest.skip('not applicable')\n"
    )
    command = [sys.executable, "-m", "pytest"]
    if deselect:
        command.extend(["-k", "nonexistent"])
    step = run_pytest(tmp_path, "sample", command, tests, 10)
    assert step.status == "unverified"
    assert tests[0] in step.output and "skipped or deselected" in step.output


def test_verify_policy_preflight(tmp_path: Path) -> None:
    from harness_core import workspace_policy
    from harness_core.errors import HarnessError

    policy = tmp_path / ".harness.toml"
    policy.write_text("[verify]\ntest_idle_seconds = 42\n")
    assert workspace_policy.validate(tmp_path) == ""
    policy.write_text("[verify]\nunknown = 42\n")
    with pytest.raises(HarnessError) as error:
        workspace_policy.validate(tmp_path)
    assert error.value.detail["key"] == "verify.unknown"


def test_skipped_cli_explains_how_to_continue_without_test_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import harness_cli

    repo = _project(tmp_path, monkeypatch)
    (repo / "worker.py").write_text("value = 1\n")
    (repo / "test_worker.py").write_text(
        "import pytest\n\n\ndef test_contract():\n    pytest.skip()\n"
    )
    args = ["verify", "--workspace", str(repo), "worker.py"]
    assert harness_cli.main(args) == 3
    message = capsys.readouterr().out
    assert "test_worker.py" in message and "skipped or deselected" in message
    assert "rerun where the test is enabled" in message
    assert "--no-tests for checks without test proof" in message
    assert harness_cli.main([*args, "--no-tests", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "untested" and not report["receipt"]["run_tests"]
    assert not receipts.receipt_has_executed_tests(report["receipt"])
