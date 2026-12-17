"""Exercise actual provider commands in isolated homes with no trust edits."""

import json
import os
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import files, paths
from harness_core.guard import codex
from harness_core.ux import hooks

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "skills/workflow-ux/references/example/plan.json"
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith(
            ("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_", "HARNESS_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "private-thread")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def launch(
    path: Path, event: str, data: dict[str, Any], *, acp: bool = False
) -> dict[str, Any]:
    payload = {"hookEventName" if acp else "hook_event_name": event, **data}
    body = json.loads(path.read_bytes())
    container = "agent-harness-ux-v1-" + event if acp else "hooks"
    handlers = [
        h
        for group in body[container][event]
        for h in group.get("hooks", [group])
        if "agent-harness-ux-v1" in h.get("command", "")
    ]
    (hook,) = handlers
    with subprocess.Popen(
        ["/bin/sh", "-c", hook["command"]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as p:
        try:
            out, err = p.communicate(json.dumps(payload).encode(), timeout=8)
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
    assert p.returncode == 0 and not err
    assert b"private" not in out
    return json.loads(out)


@pytest.mark.parametrize("agent", ["claude", "codex", "antigravity"])
def test_cycles(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
) -> None:
    def ux(*args: str, status: int = 0) -> str:
        rc = harness_cli.main(["ux", *args])
        msg, err = capsys.readouterr()
        assert rc == status and "private" not in msg + err, (rc, msg, err)
        return msg

    acp = agent == "antigravity"
    file = (
        home
        / {
            "claude": ".claude/settings.json",
            "codex": ".codex/hooks.json",
            "antigravity": ".t3/userdata/providers/antigravity/demo/config/hooks.json",
        }[agent]
    )
    file.parent.mkdir(parents=True)
    file.write_bytes(b"{}" if acp else b'{"other":42}')

    def untrusted(_home: Path) -> dict[str, Any]:
        return {"hooks": []}

    monkeypatch.setattr(codex, "listing", untrusted)
    arg = ("--agent", agent)
    dry = ux("hooks", "add", *arg, "--dry-run")
    assert dry.count("would register") == 4
    assert "agent-harness-ux" not in file.read_text()
    status = 3 if agent == "codex" else 0
    ux("hooks", "add", *arg, status=status)
    installed = file.read_bytes()
    ux("hooks", "add", *arg, status=status)
    assert file.read_bytes() == installed

    def event(name: str, payload: dict[str, Any]) -> dict[str, Any]:
        return launch(file, name, payload, acp=acp)

    def edit(path: str) -> dict[str, Any]:
        if acp:
            return {
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": path, "Replacement": "private"},
                }
            }
        if agent == "codex":
            return {
                "tool_name": "apply_patch",
                "tool_input": {
                    "command": f"*** Begin Patch\\n*** Update File: {path}\\n+private\\n*** End Patch".replace(
                        "\\n", "\n"
                    )
                },
            }
        return {
            "tool_name": "Edit",
            "tool_input": {"file_path": path, "new_string": "private"},
        }

    single = edit("src/private.tsx")
    pre = "PreToolUse"
    assert not event(pre, single)
    ux("enable", "--root", ".", "--require-plan")
    assert not event(pre, edit("private.py"))
    prompt = "PreInvocation" if acp else "UserPromptSubmit"
    content = (
        {"invocationNum": 0, "lastUserInput": "Fix the toolbar"}
        if acp
        else {"prompt": "Fix the toolbar"}
    )
    assert "workflow-ux" in str(event(prompt, content))
    assert "deny" in str(event(pre, single))
    ux("plan", "--bind", "--plan", str(EXAMPLE))
    assert not event(pre, single)
    with monkeypatch.context() as child:
        child.setenv("CODEX_SUBAGENT_ID", "other")
        assert "deny" in str(event(pre, single))
    reply = event("PostToolUse", single)
    if acp:
        assert not reply
        assert "review" in str(event("PreInvocation", {"invocationNum": 4}))
        assert not event("PreInvocation", {"invocationNum": 5})
    else:
        assert "review" in str(reply)
    assert "reload" in str(event("SessionStart", {}))
    saved = json.loads(ux("pending", status=3))
    assert not event("PostToolUse", single)
    ux("acknowledge", saved["ticket"], status=2)
    ux("acknowledge", json.loads(ux("pending", status=3))["ticket"])
    assert "deny" in str(event(pre, single))
    ux("disable", "--root", ".")
    assert not event(pre, single)
    ux("hooks", "remove", *arg)
    assert "agent-harness-ux" not in file.read_text()
    if not acp:
        assert json.loads(file.read_text())["other"] == 42


def test_isolated_projects_across_edits(home: Path) -> None:
    state = paths.resolve().state / "ux"
    left = home / "one"
    right = home / "two"
    for r in (left, right):
        r.mkdir()
        hooks.enable(state, r, "require")
    hooks.local(state, left, plan="f" * 64)

    def payload(roots: list[Path]) -> dict[str, Any]:
        return {
            "hook_event_name": "PreToolUse",
            "tool_name": "apply_patch",
            "tool_input": {
                "patch": "\n".join(f"*** Delete File: {r}/old.vue" for r in roots)
            },
        }

    assert not hooks.respond("PreToolUse", payload([left]), state)
    assert "deny" in str(hooks.respond("PreToolUse", payload([left, right]), state))
    hooks.enable(state, left, "off")
    hooks.enable(state, left, "require")
    assert "deny" in str(hooks.respond("PreToolUse", payload([left]), state))
    slot = hooks.session(hooks.workspace(state, left), {})[1]
    assert slot

    def mark(_: int) -> bool:
        return hooks.update(slot, edit=True)

    with ThreadPoolExecutor(4) as threads:
        assert sum(threads.map(mark, range(12))) == 1
    assert files.read_state(slot) and "private-thread" not in slot.read_text()
