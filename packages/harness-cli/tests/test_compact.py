"""Install the compaction hooks into private homes and run them through the registered launchers."""

import json
import os
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import harness_cli

SID = "0b6f7c1e-1111-4222-8333-444455556666"
PRIVATE = "private sentence"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith(("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".claude/projects/-work").mkdir(parents=True)
    return tmp_path


def call(out: pytest.CaptureFixture[str], command: str, rc: int = 0) -> str:
    result = harness_cli.main(["compact", *command.split()])
    s, e = out.readouterr()
    assert PRIVATE not in s + e and SID not in s + e
    assert result == rc, (s, e)
    return s + e


def command(settings: Path, event: str) -> str:
    groups = json.loads(settings.read_bytes())["hooks"][event]
    (found,) = [
        h["command"]
        for g in groups
        for h in g["hooks"]
        if "agent-harness-compact-" in h["command"]
    ]
    return found


def launch(
    settings: Path, event: str, env: dict[str, str] | None = None, **data: Any
) -> str:
    message = {"hook_event_name": event, "session_id": SID, **data}
    with subprocess.Popen(
        ["/bin/sh", "-c", command(settings, event)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env={**os.environ, **(env or {})},
    ) as p:
        try:
            stdout, stderr = p.communicate(json.dumps(message).encode(), timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            raise
    assert p.returncode == 0 and not stderr, (stdout, stderr)
    assert SID.encode() not in stdout and PRIVATE.encode() not in stdout
    return stdout.decode()


def transcript(home: Path, tokens: int) -> Path:
    path = home / ".claude/projects/-work" / f"{SID}.jsonl"
    row = {
        "type": "assistant",
        "timestamp": datetime.now(UTC).isoformat(),
        "message": {
            "model": "m",
            "usage": {"input_tokens": tokens, "output_tokens": 0},
        },
    }
    path.write_text(json.dumps(row) + "\n")
    return path


def commit(home: Path, path: Path, env: dict[str, str] | None = None) -> str:
    settings = home / ".claude/settings.json"
    return launch(
        settings,
        "PostToolUse",
        env,
        transcript_path=str(path),
        tool_name="Bash",
        tool_input={"command": f'git commit -m "{PRIVATE}"'},
        tool_response={
            "stdout": f"[main 1234abcd] {PRIVATE}",
            "stderr": "",
            "interrupted": False,
        },
    )


def test_install_cycle_and_launchers(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = home / ".claude/settings.json"
    old = b'{ "other":"private sentence", "hooks": {"Stop":[{"hooks":[{"type":"command","command":"echo 1"}]}]}}\n'
    settings.write_bytes(old)
    assert call(capsys, "show") == call(capsys, "add --dry-run")
    assert settings.read_bytes() == old and not (home / ".local").exists()
    out = call(capsys, "add --soft 20000 --step 10000")
    assert "20,000" in out and "No auto-compact window" in out
    data = json.loads(settings.read_bytes())
    assert data["other"] == PRIVATE and data["hooks"]["Stop"]
    assert data["hooks"]["SessionStart"][0]["matcher"] == "compact"
    assert "TodoWrite" in data["hooks"]["PostToolUse"][0]["matcher"]
    assert "20000" in command(settings, "PostToolUse")
    # Status reads the saved thresholds, so custom values are not reported as outdated.
    assert "20,000" in call(capsys, "status")
    installed = settings.read_bytes()
    call(capsys, "add")
    assert settings.read_bytes() == installed

    assert not commit(home, transcript(home, 15_000))
    reply = json.loads(commit(home, transcript(home, 30_000)))
    assert "made a commit" in reply["hookSpecificOutput"]["additionalContext"]
    assert "/compact" in reply["systemMessage"]
    pre = launch(settings, "PreCompact", trigger="auto", custom_instructions=PRIVATE)
    assert "When summarizing, keep" in pre and "last commit 1234abcd" in pre
    assert (
        launch(settings, "PostCompact", trigger="auto", compact_summary=PRIVATE) == ""
    )
    restored = json.loads(launch(settings, "SessionStart", source="compact"))
    assert (
        "historical, may be stale"
        in restored["hookSpecificOutput"]["additionalContext"]
    )

    (home / ".local/state/agent-harness/compact/disabled").touch()
    assert launch(settings, "PreCompact", trigger="auto") == ""
    (home / ".local/state/agent-harness/compact/disabled").unlink()

    assert "would remove" in call(capsys, "remove --dry-run")
    call(capsys, "remove")
    data = json.loads(settings.read_bytes())
    assert data["other"] == PRIVATE and set(data["hooks"]) == {"Stop"}
    assert not (home / ".local/state/agent-harness/compact/sessions").exists()


def test_status_warns_when_native_compaction_comes_first(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = home / ".claude/settings.json"
    settings.write_text(
        json.dumps(
            {
                "autoCompactWindow": 200_000,
                "modelSettings": {"m": {"autoCompactWindow": 700_000}},
            }
        )
    )
    out = call(capsys, "add")
    assert "autoCompactWindow = 200,000" in out and "modelSettings.m" not in out
    call(capsys, "add --soft 5", 3)


def test_shared_account_home_and_concurrent_boundaries(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    call(capsys, "add --soft 20000 --step 10000")
    second = home / ".claude-second"
    second.mkdir()
    (second / "projects").symlink_to(home / ".claude/projects")
    path = transcript(home, 40_000)
    alias = second / "projects/-work" / path.name
    env = {"CLAUDE_CONFIG_DIR": str(second), "T3CODE_THREAD_ID": "thread-1"}
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(commit, [home] * 4, [alias] * 4, [env] * 4))
    advised = [r for r in replies if r]
    assert len(advised) == 1 and "systemMessage" not in json.loads(advised[0])


def test_refuse_tampering(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = home / ".claude/settings.json"
    call(capsys, "add")
    data = json.loads(p.read_bytes())
    data["hooks"]["PreCompact"][0]["hooks"][0]["command"] += " changed"
    p.write_text(json.dumps(data))
    changed = p.read_bytes()
    call(capsys, "remove", 3)
    assert p.read_bytes() == changed


def test_failed_add_keeps_thresholds_and_zero_is_rejected(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = home / ".claude/settings.json"
    call(capsys, "add --soft 200000")
    data = json.loads(settings.read_bytes())
    settings.write_text(json.dumps({**data, "disableAllHooks": True}))
    call(capsys, "add --soft 300000", 3)
    settings.write_text(json.dumps(data))
    assert "200,000" in call(capsys, "status")
    call(capsys, "add --soft 0", 3)
    call(capsys, "add --step 0", 3)


def test_remove_elsewhere_keeps_shared_state(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    call(capsys, "add --soft 20000")
    commit(home, transcript(home, 30_000))
    sessions = home / ".local/state/agent-harness/compact/sessions"
    assert any(sessions.iterdir())
    other = home / ".claude-other"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    assert "kept" in call(capsys, "remove")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert any(sessions.iterdir()) and "20,000" in call(capsys, "status")


def test_scale_guard_and_custom_hooks_survive_compact_cycle(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = home / "claude"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(home))
    settings = home / ".claude/settings.json"
    custom = [{"hooks": [{"type": "command", "command": "echo example"}]}]
    settings.write_text(
        json.dumps({"hooks": {"PreCompact": custom, "PostToolUse": custom}})
    )
    assert harness_cli.main(["guard", "add"]) == 0
    assert harness_cli.main(["scale", "add", "--agent", "claude"]) == 0
    before = json.loads(settings.read_bytes())
    call(capsys, "add --soft 20000")
    call(capsys, "add --step 10000")
    assert "20,000" in call(capsys, "status")
    assert harness_cli.main(["scale", "status", "--agent", "claude"]) == 0
    call(capsys, "remove")
    assert json.loads(settings.read_bytes()) == before
    assert harness_cli.main(["guard", "status"]) == 0
    assert harness_cli.main(["scale", "status", "--agent", "claude"]) == 0
