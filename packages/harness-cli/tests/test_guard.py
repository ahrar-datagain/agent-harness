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
    source = path
    calls: list[Path] = []
    state = "untrusted"

    def listing(folder: Path, *, timeout: float) -> dict[str, Any]:
        assert timeout in (5, 15)
        calls.append(folder)
        rows: list[dict[str, Any]] = []
        if path.exists():
            row = json.loads(path.read_bytes())["hooks"]["PreToolUse"][0]["hooks"][0]
            rows.append(
                dict(
                    row,
                    enabled=state != "disabled",
                    trustStatus=state,
                    sourcePath=str(source),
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
    note = guard.note()
    assert note.note and note.state == "you" and not calls
    assert "uv run harness guard show" in note.next
    for cmd in ("show", "add --dry-run"):
        preview = call(capsys, cmd)
        assert preview.count("# agent-harness-guard-v1\n") == 1
        assert "Asking Codex" not in preview and "trust" in preview
        assert not calls
        assert "1. " not in preview and "At byte" not in preview
        assert preview.count("Would add") == 2 and "PreToolUse" in preview
    assert not path.exists()
    added = call(capsys, "add", 3)
    assert "Codex won't run it until you trust it" in added and "1. " in added
    assert "At byte" not in added and "raw=" not in added and "Added" in added
    assert path.is_file()
    before = path.stat().st_ino
    assert calls == [path.parent, path.parent]
    for cmd in ("show", "add --dry-run"):
        preview = call(capsys, cmd)
        assert "Already registered" in preview and "trust" in preview
    assert len(calls) == 2
    assert "trust" in guard.note().message
    assert len(calls) == 3
    for state in ("disabled", "modified", "duplicate"):
        assert ("trust" if state == "modified" else state) in call(capsys, "status", 3)
    state = "trusted"
    report = call(capsys, "status")
    assert (
        "enabled and trusted" in report
        and "Could not check repository exceptions" in report
    )
    assert "1. " not in report and "1. " not in call(capsys, "add")
    source = home / "other.json"
    source.write_bytes(path.read_bytes())
    assert "duplicate" in call(capsys, "status", 3)
    source = home / "same-file.json"
    source.symlink_to(path)
    assert "enabled and trusted" in call(capsys, "status")
    assert guard.note().state == "ok"
    assert path.stat().st_ino == before
    assert call(capsys, "remove --dry-run").count("# agent-harness-guard-v1\n") == 1
    assert path.stat().st_ino == before
    assert "raw=" not in call(capsys, "remove")
    call(capsys, "remove")
    assert not list(home.rglob("registration-*.json"))
    assert not path.exists()
    assert claude.read_bytes() == b'{"my":"private sentence"}\r\n'


def test_unavailable(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = home / ".codex/hooks.json"
    assert "couldn't check" in call(capsys, "add", 3).lower()
    assert not path.exists()
    claude = home / ".claude/settings.json"
    assert claude.exists()
    doc = json.loads(claude.read_bytes())
    doc["disableAllHooks"] = True
    claude.write_text(json.dumps(doc))
    assert "disabled" in call(capsys, "status", 3)
    call(capsys, "remove")
    assert json.loads(claude.read_bytes()) == {"disableAllHooks": True}


@pytest.mark.parametrize("codex_only", [True, False])
def test_added_neighbour(
    home: Path, capsys: pytest.CaptureFixture[str], codex_only: bool
) -> None:
    from harness_core.guard import settings

    claude = home / ".claude"
    codex_home = home / ".codex"
    if codex_only:
        claude.rmdir()
        path = codex_home / "hooks.json"
    else:
        codex_home.rmdir()
        path = claude / "settings.json"
    state = home / ".local/state/agent-harness/guard"
    state.mkdir(parents=True, mode=0o700)
    settings.plan(path, state).save()
    neighbour = {"hooks": [{"type": "command", "command": "echo example"}]}
    root = json.loads(path.read_bytes())
    root["hooks"]["PreToolUse"].insert(0, neighbour)
    before = json.dumps(root).encode()
    path.write_bytes(before)
    for action in ("status", "add", "add --dry-run"):
        report = call(capsys, action, 3 if codex_only else 0)
        if codex_only:
            assert (
                "position" in report and "guard remove" in report and "/hooks" in report
            )
        else:
            assert "registered" in report
        assert path.read_bytes() == before
    call(capsys, "remove --dry-run")
    assert path.read_bytes() == before
    call(capsys, "remove")
    assert json.loads(path.read_bytes())["hooks"]["PreToolUse"] == [neighbour]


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
    for add, remove in (("switch", "checkout"), ("checkout", "switch")):
        report = call(capsys, "allow " + add)
        assert "checkout" in report and "switch" in report
        assert hook.exceptions(state, home / "one/.git") == ["checkout"]
        assert "repository  checkout" in call(capsys, "status", 3)
        call(capsys, "revoke " + remove)
        assert not hook.exceptions(state, home / "one/.git")


@pytest.mark.parametrize("stop", ["eof", "term", "kill"])
def test_rpc(home: Path, stop: str, monkeypatch: pytest.MonkeyPatch) -> None:
    import signal
    import sys

    signals: list[int] = []
    killpg = os.killpg

    def record(pid: int, sig: int) -> None:
        signals.append(sig)
        killpg(pid, sig)

    monkeypatch.setattr(os, "killpg", record)
    monkeypatch.setenv("STOP", stop)
    program = home / "codex"
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import sys,json,signal,os
stop = os.environ["STOP"]
if stop == "kill":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
for line in sys.stdin:
    call=json.loads(line)
    if "id" not in call:continue
    reply={"initialize":{},"hooks/list":{"data":[{"hooks":[]}]},"experimentalFeature/list":{"data":[{"name":"hooks","enabled":False}]}}[call["method"]]
    print(json.dumps({"id":call["id"],"result":reply}),flush=True)
with open("finished", "w") as f:
    f.write("eof")
if stop != "eof":
    signal.pause()
"""
    )
    assert codex.listing(home / ".codex")["disabled"]
    assert (home / "finished").read_text() == "eof"
    assert (
        signals
        == {
            "eof": [],
            "term": [signal.SIGTERM],
            "kill": [signal.SIGTERM, signal.SIGKILL],
        }[stop]
    )
    program.write_text("#!/bin/sh\nexit 1\n")
    assert not (home / ".codex/hooks.json").exists()


def test_explain_why_no_edit(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = home / ".claude/settings.json"
    target.write_text("{")
    assert "JSON" in call(capsys, "add", 3)
    target.write_text("{}")
    target.chmod(0o444)
    assert "read-only" in call(capsys, "add", 3)
    target.chmod(0o600)
    (home / ".git").mkdir()
    assert "version control" in call(capsys, "add", 3)
    (home / ".git").rmdir()
    target.unlink()
    target.symlink_to(home / "example")
    assert "link" in call(capsys, "add", 3)
    assert not (home / "example").exists()
    target.unlink()
    call(capsys, "add", 3)
    target.write_text(target.read_text().replace('"timeout":5', '"timeout":50'))
    assert "edited" in call(capsys, "remove", 3)
    assert '"timeout":50' in target.read_text()
