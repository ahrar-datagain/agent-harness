"""Simulated homes for preview, opt-in, trust, removal and exceptions."""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import guard
from harness_core import terminal
from harness_core.guard import codex, decision, hook


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith(("XDG_", "GIT_", "CODEX_", "CLAUDE_")) or key == "CLAUDECODE":
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for name in ("claude", "codex"):
        (tmp_path / ("." + name)).mkdir()
        binary = tmp_path / name
        binary.write_text("#!/bin/sh\nexit 1\n")
        binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path


def call(capsys: pytest.CaptureFixture[str], args: str, code: int = 0) -> str:
    rc = harness_cli.main(["guard", *args.split()])
    out, err = capsys.readouterr()
    assert rc == code, (out, err)
    assert "private sentence" not in out + err
    return out + err


def test_cycle(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    claude = home / ".claude/settings.json"
    claude.write_bytes(b'{"my":"private sentence"}\r\n')
    path = home / ".codex/hooks.json"
    calls: list[Path] = []
    state = "untrusted"

    def listing(folder: Path) -> dict[str, Any]:
        calls.append(folder)
        rows: list[dict[str, Any]] = []
        if path.exists():
            row = json.loads(path.read_bytes())["hooks"]["PreToolUse"][0]["hooks"][0]
            rows.append(
                dict(
                    row,
                    enabled=state != "disabled",
                    trustStatus=state,
                    sourcePath=str(path),
                    source="user",
                    matcher="^Bash$",
                    handlerType="command",
                    eventName="preToolUse",
                    **{"async": False},
                )
            )
            if state == "duplicate":
                rows.append(dict(rows[0], sourcePath="other"))
        return {"hooks": rows}

    monkeypatch.setattr(codex, "listing", listing)
    assert guard.note().note and not calls
    assert "/hooks" in call(capsys, "show")
    assert "would add" in call(capsys, "add --dry-run")
    assert not path.exists()
    assert "registered, untrusted" in call(capsys, "add", 3)
    assert path.is_file()
    before = path.stat().st_ino
    assert "untrusted" in guard.note().message
    for state in ("disabled", "modified", "duplicate"):
        assert state in call(capsys, "status", 3)
    state = "trusted"
    report = call(capsys, "status")
    assert (
        "enabled and trusted" in report
        and "Could not check repository exceptions" in report
    )
    call(capsys, "add")
    assert path.stat().st_ino == before
    call(capsys, "remove --dry-run")
    assert path.stat().st_ino == before
    call(capsys, "remove")
    call(capsys, "remove")
    assert not path.exists()
    assert claude.read_bytes() == b'{"my":"private sentence"}\r\n'


def test_unavailable(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = home / ".codex/hooks.json"
    assert "couldn't check" in call(capsys, "add", 3)
    assert not path.exists()
    claude = home / ".claude/settings.json"
    assert claude.exists()
    doc = json.loads(claude.read_bytes())
    doc["disableAllHooks"] = True
    claude.write_text(json.dumps(doc))
    assert "disabled" in call(capsys, "status", 3)
    call(capsys, "remove")
    assert json.loads(claude.read_bytes()) == {"disableAllHooks": True}


def test_terminal(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def keep(_: Path) -> bool:
        return False

    monkeypatch.setattr(decision, "temporary", keep)
    for name in ("one", "two"):
        subprocess.run(["git", "init", "-q", name], check=True, timeout=5)
    monkeypatch.chdir(home / "one")
    monkeypatch.setenv("CODEX_THREAD_ID", "example")
    assert "agent" in call(capsys, "allow stash", 3)
    monkeypatch.delenv("CODEX_THREAD_ID")
    assert "terminal" in call(capsys, "allow stash", 3)
    monkeypatch.setattr(terminal, "refusal", lambda: None)

    def answer(_: str) -> str:
        return reply

    reply = "no"
    monkeypatch.setattr("builtins.input", answer)
    call(capsys, "allow stash", 3)
    reply = "yes"
    call(capsys, "allow stash")
    assert "repository  stash" in call(capsys, "status", 3)
    state = home / ".local/state/agent-harness/guard"
    assert hook.exceptions(state, home / "one/.git") == ["stash"]
    assert not hook.exceptions(state, home / "two/.git")
    call(capsys, "revoke stash")
    assert not hook.exceptions(state, home / "one/.git")


def test_rpc(home: Path) -> None:
    import sys

    program = home / "codex"
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import sys,json
for line in sys.stdin:
    call=json.loads(line)
    if "id" not in call:continue
    reply={"initialize":{},"hooks/list":{"data":[{"hooks":[]}]},"experimentalFeature/list":{"data":[{"name":"hooks","enabled":False}]}}[call["method"]]
    print(json.dumps({"id":call["id"],"result":reply}),flush=True)
"""
    )
    assert codex.listing(home / ".codex")["disabled"]
    program.write_text("#!/bin/sh\nexit 1\n")
    assert not (home / ".codex/hooks.json").exists()
