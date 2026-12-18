"""Simulated homes for preview, opt-in, trust, removal and exceptions."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import guard
from harness_core import terminal
from harness_core.errors import HarnessError
from harness_core.guard import codex, decision, hook, launcher, settings
from harness_core.rules.publish import publish_bytes, staging
from harness_core.skills import swap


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


_INTERRUPT = """
import os, signal, sys
from pathlib import Path
from harness_core import files
from harness_core.guard import settings
from harness_core.rules.publish import staging, stage_name
from harness_core.skills import swap

target, state, at, operation = sys.argv[1:]
path = Path(target)
change = settings.plan(path, Path(state), remove=operation == "remove")
assert change.before != change.after
folder = staging(path).name
entry = stage_name(change.before, change.after)
def stop(point):
    if point == at:
        os.kill(os.getpid(), signal.SIGKILL)
write, move = files.atomic_write, swap.move_at
write_all = files.write_all
mkdir, unlink, rmdir = os.mkdir, os.unlink, os.rmdir
def making(name, *args, **kwargs):
    mkdir(name, *args, **kwargs)
    if name == folder:
        stop("mkdir")
def deleting(name, *args, **kwargs):
    unlink(name, *args, **kwargs)
    if name == entry:
        stop("unlink")
def cleaning(name, *args, **kwargs):
    rmdir(name, *args, **kwargs)
    if name == folder:
        stop("clean")
def partial(fd, data):
    if at == "partial" and data == change.after:
        write_all(fd, data[:len(data)//2])
        stop("partial")
    write_all(fd, data)
    if data == change.after:
        stop("staged")
def writing(*args, **kwargs):
    write(*args, **kwargs)
    stop("record")
def moving(src, name, dst, target, **kwargs):
    live = path.name in (name, target)
    if live:
        stop("before")
    move(src, name, dst, target, **kwargs)
    if live:
        stop("after")
    else:
        stop("ready")
os.mkdir, os.unlink, os.rmdir = making, deleting, cleaning
files.atomic_write, swap.move_at = writing, moving
files.write_all = partial
stop("start")
change.save()
stop("finish")
"""


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize(
    ("operation", "at", "edit"),
    [("add", at, True) for at in ("first", "second", "exchange")]
    + [
        (operation, at, edit)
        for operation in ("add", "update", "remove")
        for at in (
            "start",
            "record",
            "mkdir",
            "partial",
            "staged",
            "ready",
            "before",
            "after",
            "unlink",
            "clean",
            "finish",
        )
        for edit in (True, False)
    ],
)
@pytest.mark.parametrize("remove_first", [False, True])
def test_recover_registration(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
    operation: str,
    at: str,
    edit: bool,
    remove_first: bool,
) -> None:
    (home / (".claude" if agent == "codex" else ".codex")).rmdir()
    path = (
        home / ("." + agent) / ("hooks.json" if agent == "codex" else "settings.json")
    )
    state = home / ".local/state/agent-harness/guard"
    state.mkdir(parents=True, mode=0o700)
    other = b'{"matcher":"Bash", "hooks":[{"type":"command","command":"echo example"}]}'
    original = b'{"hooks": {"PreToolUse":[\r\n ' + other + b" ]}}\r\n"
    second = other.replace(b"example", b"second")

    def append(data: bytes) -> bytes:
        end = data.rindex(b" ]")
        return data[:end] + b",\r\n  " + second + data[end:]

    edited = append(original)
    path.write_bytes(original)
    if operation != "add":

        def old_command(folder: Path) -> str:
            return launcher.command(folder) + "\n# previous"

        with monkeypatch.context() as old:
            if operation == "update":
                old.setattr(settings, "command", old_command)
            settings.plan(path, state).save()
    change = settings.plan(path, state, remove=operation == "remove")
    exchanged = at in ("after", "unlink", "clean", "finish")

    if at in ("first", "second", "exchange"):
        move = swap.move_at

        def publish(*args: Any, **kwargs: Any) -> None:
            check = kwargs["recheck"]
            checks = 0

            def recheck() -> None:
                nonlocal checks
                checks += 1
                if (checks, at) in ((1, "first"), (2, "second")):
                    path.write_bytes(edited)
                check()

            kwargs["recheck"] = recheck
            publish_bytes(*args, **kwargs)

        def exchanging(*args: Any, **kwargs: Any) -> None:
            if (
                at == "exchange"
                and args[3] == path.name
                and path.read_bytes() == original
            ):
                path.write_bytes(edited)
            move(*args, **kwargs)

        with monkeypatch.context() as race:
            race.setattr(settings, "publish_bytes", publish)
            race.setattr(swap, "move_at", exchanging)
            with pytest.raises(HarnessError if at == "exchange" else ValueError):
                change.save()
        assert not staging(path).exists()
    else:
        with subprocess.Popen(
            [sys.executable, "-B", "-c", _INTERRUPT, path, state, at, operation],
            start_new_session=True,
        ) as child:
            try:
                assert child.wait(timeout=20) == -signal.SIGKILL
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        assert path.read_bytes() == (change.after if exchanged else change.before)
        if edit:
            path.write_bytes(append(path.read_bytes()))

    def trust(plan: settings.Change, *, timeout: float = 15) -> str:
        return "trusted" if plan.existing else "missing"

    monkeypatch.setattr(codex, "trust", trust)
    # This matrix exercises publication. test_cycle runs the real launcher probe.
    monkeypatch.setattr(guard, "_check_launcher", Path.is_dir)
    installed = (operation != "remove") if exchanged else (operation != "add")
    outdated = operation == "update" and not exchanged
    vacant = agent == "codex" and installed and edit
    expected = edited if edit else original
    if vacant:
        empty = settings.compact(settings.EMPTY).encode()
        expected = edited.replace(other, other + b"," + empty)
    before = path.read_bytes()
    receipt = change.record.read_bytes() if change.record.exists() else None
    report = call(capsys, "status", 0 if installed and not outdated else 3)
    message = (
        "another checkout"
        if outdated
        else "registered"
        if installed
        else "No guard entry"
    )
    assert message in report
    call(capsys, "add --dry-run")
    call(capsys, "remove --dry-run")
    assert path.read_bytes() == before
    assert (change.record.read_bytes() if change.record.exists() else None) == receipt
    assert staging(path).exists() == (
        at in ("mkdir", "partial", "staged", "ready", "before", "after", "unlink")
    )
    if at not in ("first", "start", "finish"):
        phases = {"add": "planned", "update": "updating", "remove": "removing"}
        assert receipt and json.loads(receipt)["phase"] == phases[operation]
        assert b"echo example" not in receipt and b"echo second" not in receipt
    if remove_first:
        call(capsys, "remove")
        assert change.record.exists() == vacant and not staging(path).exists()
        assert path.read_bytes() == expected
    call(capsys, "add")
    assert not staging(path).exists()
    assert path.read_bytes().count(b"agent-harness-guard-v1") == 1
    assert json.loads(change.record.read_bytes())["phase"] == "in_place"
    assert "registered" in call(capsys, "status")
    call(capsys, "remove")
    assert path.read_bytes() == expected
    assert change.record.exists() == vacant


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
    signals: list[int] = []
    killpg = os.killpg

    def record(pid: int, sig: int) -> None:
        killpg(pid, sig)
        signals.append(sig)

    monkeypatch.setattr(os, "killpg", record)
    monkeypatch.setenv("STOP", stop)
    program = home / "codex"
    program.write_text(
        f"#!{sys.executable}\n"
        + """
import sys,json,signal,os
stop = os.environ["STOP"]
assert os.environ["GIT_ALLOW_PROTOCOL"] == ""
assert os.environ["GIT_NO_LAZY_FETCH"] == "1"
assert os.environ["GIT_TERMINAL_PROMPT"] == "0"
assert os.environ["GIT_OPTIONAL_LOCKS"] == "0"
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


def test_rpc_reaps_child_after_successful_reply(home: Path) -> None:
    # A launcher can exit cleanly while its helper closed all three pipes.
    # The helper inherits the file lock, so this also detects a still-live child.
    (home / "codex").write_text(
        f"#!{sys.executable}\n"
        + """
import fcntl, json, os, signal, subprocess, sys
f = open("held", "w")
fcntl.flock(f, fcntl.LOCK_EX)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
    pass_fds=(f.fileno(),), stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open("group", "w") as g:
    g.write(str(os.getpgrp()))
for line in sys.stdin:
    call = json.loads(line)
    if "id" not in call: continue
    result = {"data": [{"hooks": [{}]}]}
    print(json.dumps({"id": call["id"], "result": result}), flush=True)
"""
    )
    try:
        assert codex.listing(home / ".codex")["hooks"]
        end = time.monotonic() + 2
        with (home / "held").open() as marker:
            while True:
                try:
                    fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    assert time.monotonic() < end, "provider helper still running"
                    time.sleep(0.01)
    finally:
        if (home / "group").is_file():
            group = int((home / "group").read_text())
            assert group != os.getpgrp()
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass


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
