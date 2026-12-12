"""Exercise the actual POSIX shell and isolated interpreter without running the input."""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from harness_core.guard import Refusal, hook, launcher


def shell(script: str, command: str, folder: Path) -> str:
    data = json.dumps(
        {
            "tool_name": "Bash",
            "hook_event_name": "PreToolUse",
            "tool_input": {"command": command},
            "cwd": str(folder),
        },
        indent=2,
    )
    result = subprocess.run(
        ["/bin/sh", "-c", script],
        input=data,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0 and not result.stderr
    return result.stdout


def stub(folder: Path) -> Path:
    tool = folder / "git"
    tool.write_text("""#!/bin/sh
echo call >> "$PATH/calls"
case "$*" in
*rev-parse*) printf '/acme\\n/acme/.git\\n/acme/.git\\n';;
*status*) printf ' M a file\\000';;
esac
""")
    tool.chmod(0o700)
    return tool


def test_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "acme 'space"
    folder.mkdir()
    stub(folder)
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.chdir(folder)
    state = folder / "state"
    state.mkdir()
    script = launcher.command(state)
    broken = script.replace(shlex.quote(sys.executable), "/missing")
    for cmd in ("ls", "git status", "git diff", "git log", "git show HEAD"):
        assert not shell(broken, cmd, folder)
    assert not list(state.iterdir())
    assert not shell(script, "git commit -m x -- a", folder)
    assert not Path("calls").exists()
    assert not shell(broken, "git add -A", folder)
    assert (state / "fault").is_dir()
    (state / "fault").rmdir()
    assert not shell(
        script.replace("from guard.hook", "from missing.hook"), "git add -A", folder
    )
    assert (state / "fault").is_dir()


def test_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    stub(tmp_path)
    # A real directory is needed for status and the common-dir identity.
    # This fixture uses the existing non-temporary system directory only as an identity.
    tool = tmp_path / "git"
    tool.write_text(
        tool.read_text().replace("/acme/.git", "/usr/bin").replace("/acme", "/usr")
    )
    script = launcher.command(tmp_path)
    out = shell(script, "cd . && git add -A", tmp_path)
    reply = json.loads(out)["hookSpecificOutput"]
    assert reply["permissionDecision"] == "deny"
    assert "git commit -m" in reply["permissionDecisionReason"]
    assert " -- 'a file'" in reply["permissionDecisionReason"]
    assert not shell(script, "echo 'git reset --hard'", tmp_path)
    assert not shell(script, "git add -u -- a", tmp_path)
    assert not (tmp_path / "fault").exists()


def test_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def status(path: Path, *args: str) -> bytes:
        assert "status" in args
        return b"?? a file\0"

    monkeypatch.setattr(hook, "git", status)
    hit = Refusal("commit", tmp_path, tmp_path, tmp_path)
    assert "git add -- 'a file' && git commit -m" in hook.advice(hit)
    (tmp_path / "MERGE_HEAD").touch()
    assert "git commit -m" not in hook.advice(hit)
    assert "git add -- 'a file'" in hook.advice(hit)
    assert "git archive HEAD" in hook.advice(hit._replace(rule="stash"))


def test_failure_modes(tmp_path: Path) -> None:
    script = launcher.command(tmp_path)
    for payload in ("{git add .", '{"tool_input":{"new":"git add ."}}'):
        result = subprocess.run(
            ["/bin/sh", "-c", script],
            input=payload,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert not result.stdout + result.stderr and result.returncode == 0
        (tmp_path / "fault").rmdir()


def test_substitution_advice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.guard import decide, decision

    def normal(_: Path) -> bool:
        return False

    monkeypatch.setattr(decision, "temporary", normal)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=5)
    hit = decide('git commit -m "fix: stop using `git stash`"', tmp_path)
    assert hit and "single quotes" in hook.advice(hit)
