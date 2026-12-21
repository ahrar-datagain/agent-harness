"""Private mapped attempts and unchanged behavior in an unconfigured workspace."""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from harness_core import (
    paths,
    radar,
    receipts,
    suite_home,
    verify,
    verify_plan,
    verify_policy,
)
from harness_core.errors import HarnessError
from harness_core.processes import finish_group


def _plan(repo: Path, test: str, **settings: object) -> verify_plan.Plan:
    plans, _ = verify.plan_tests(
        repo, {repo: [test]}, verify_policy.validate_verify(settings)
    )
    return plans[repo][0]


def _python(repo: Path, source: str) -> str:
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (repo / "pytest.ini").write_text("[pytest]\n")
    test = "test_home.py"
    (repo / test).write_text(source)
    return test


def test_private_workspace_setting() -> None:
    root = Path(__file__).resolve().parents[3]
    table = tomllib.loads((root / ".harness.toml").read_text())["verify"]
    assert table["isolate_tests"] is True
    for value in ("true", 1, None, dict[str, object]()):
        with pytest.raises(HarnessError, match="workspace_policy_invalid"):
            verify_policy.validate_verify({"isolate_tests": value})


def test_pytest_default_and_explicit_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    outside = tmp_path / "caller"
    outside.mkdir()
    for key in (
        "HOME",
        "XDG_STATE_HOME",
        "CODEX_HOME",
        "GIT_CONFIG_GLOBAL",
        "UV_CACHE_DIR",
        "T3CODE_THREAD_ID",
    ):
        monkeypatch.setenv(key, str(outside))
    test = _python(
        repo,
        """import json, os, subprocess, sys
from pathlib import Path

def record(stage):
    home = Path.home()
    with Path('../seen').open('a') as output:
        print(json.dumps([stage, str(home), os.getenv('TMPDIR'), os.getenv('XDG_STATE_HOME'), os.getenv('T3CODE_THREAD_ID')]), file=output)

record('import')
def test_child():
    record('case')
    subprocess.run([sys.executable, '-c', "from test_home import record; record('child')"], check=True, timeout=15)
""",
    )
    (repo / "conftest.py").write_text(
        "from test_home import record\nrecord('conftest')\n"
    )

    def observed(plan: verify_plan.Plan) -> list[list[str | None]]:
        result = plan.execute()
        assert result.ok, result.output
        lines = (tmp_path / "seen").read_text().splitlines()
        (tmp_path / "seen").unlink()
        return [json.loads(row) for row in lines]

    original = _plan(repo, test)
    plain = observed(original)
    assert all(
        home == state == identity == str(outside)
        for _, home, _, state, identity in plain
    )
    disabled = _plan(repo, test, isolate_tests=False)
    assert disabled.signature == original.signature and observed(disabled) == plain
    private = _plan(repo, test, isolate_tests=True)
    assert private.signature and private.signature != original.signature
    seen = observed(private)
    assert [row[0] for row in seen] == ["import", "conftest", "case", "import", "child"]
    assert all(row[1:] == seen[0][1:] for row in seen)
    _, home, temp, state, identity = seen[0]
    assert home and temp and home != str(outside) and home != temp
    assert not Path(home).exists() and not Path(temp).exists()
    assert state is identity is None
    assert os.environ["HOME"] == str(outside)
    replacement = tmp_path / "different-policy"
    replacement.write_text("changed")
    monkeypatch.setattr(suite_home, "__file__", str(replacement))
    assert _plan(repo, test, isolate_tests=True).signature != private.signature


def test_each_retry_replaces_the_private_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".harness.toml").write_text("[verify]\nisolate_tests = true\n")
    test = _python(
        repo,
        """from pathlib import Path


def test_retry():
    attempt = Path("../attempts")
    first = not attempt.exists()
    with attempt.open("a") as out:
        print(Path.home(), file=out)
    assert not first
""",
    )
    key = (repo.name, "pytest-mapped", receipts.targets_hash_for([test]))

    def flaky(*_: object) -> set[tuple[str, str, str]]:
        return {key}

    monkeypatch.setattr(receipts, "known_flaky_steps", flaky)
    report = verify.verify_changed(paths.resolve(), repo, radar.current_actor(), [test])
    assert report["ok"] and report["flaky_warnings"], report["steps"]
    attempts = (tmp_path / "attempts").read_text().splitlines()
    assert len(attempts) == len(set(attempts)) == 2
    assert all(not Path(home).exists() for home in attempts)


def test_node_probe_and_execution_are_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = shutil.which("node")
    assert node
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    runner = tmp_path / "node_modules/.bin/node"
    runner.parent.mkdir(parents=True)
    runner.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$HOME" >> observed\n'
        'test -z "$XDG_CONFIG_HOME" || exit 41\n'
        f'exec {shlex.quote(node)} "$@"\n'
    )
    runner.chmod(0o700)
    (tmp_path / "package.json").write_text('{"scripts":{"test":"node --test"}}')
    test = "home.test.mjs"
    (tmp_path / test).write_text(
        "import test from 'node:test'; import assert from 'node:assert/strict';"
        "test('private', () => assert.equal(process.env.XDG_CONFIG_HOME, undefined));"
    )
    result = _plan(tmp_path, test, isolate_tests=True).execute()
    assert result.ok, result.output
    homes = (tmp_path / "observed").read_text().splitlines()
    assert len(homes) == 2 and all(not Path(p).exists() for p in homes)


def test_isolated_timeout_and_unavailable_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test = _python(
        tmp_path,
        """import time
from pathlib import Path

def test_blocked():
    Path('started').write_text(str(Path.home()))
    time.sleep(60)
""",
    )
    plan = _plan(tmp_path, test, isolate_tests=True, test_idle_seconds=6)
    result = plan.execute()
    assert result.status == "timeout", result
    assert not Path((tmp_path / "started").read_text()).exists()

    def memory(_: Path) -> str:
        return "tmpfs"

    monkeypatch.setattr(suite_home, "filesystem_type", memory)
    refused = plan.execute()
    assert refused.status == "unavailable_runner" and "disk-backed" in refused.output


def test_termination_releases_the_private_root(tmp_path: Path) -> None:
    _python(
        tmp_path,
        """import time
from pathlib import Path

def test_wait():
    Path('started').write_text(str(Path.home()))
    time.sleep(60)
""",
    )
    script = """from pathlib import Path
from harness_core import verify, verify_policy
repo = Path.cwd()
policy = verify_policy.validate_verify({'isolate_tests': True})
plans, _ = verify.plan_tests(repo, {repo: ['test_home.py']}, policy)
plans[repo][0].execute()
"""
    with subprocess.Popen(
        [sys.executable, "-c", script], cwd=tmp_path, start_new_session=True
    ) as proc:
        try:
            ready = tmp_path / "started"
            end = time.monotonic() + 35
            while not ready.exists() or not ready.stat().st_size:
                assert proc.poll() is None and time.monotonic() < end
                time.sleep(0.02)
            root = Path(ready.read_text()).parent
            assert root.is_dir()
            proc.terminate()
            assert proc.wait(timeout=15) in (-signal.SIGTERM, 128 + signal.SIGTERM)
            assert not root.exists()
        finally:
            if proc.poll() is None:
                finish_group(proc)
