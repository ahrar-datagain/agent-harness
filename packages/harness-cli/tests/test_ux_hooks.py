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
from harness_core.errors import HarnessError
from harness_core.guard import codex
from harness_core.ux import hooks

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "skills/walkthrough/references/example/plan.json"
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
                    "command": f"*** Begin Patch\n*** Update File: {path}\n+private\n*** End Patch"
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
    assert "Use walkthrough" in str(event(prompt, content))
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


def test_unread_edits_share_one_write_until_review(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = paths.resolve().state / "ux"
    hooks.enable(state, home, "require")
    hooks.local(state, home, plan="c" * 64)
    _, slot = hooks.session(hooks.workspace(state, home), {})
    assert slot
    written: list[bytes] = []
    original = files.atomic_write

    def track(path: str, data: bytes, **kw: Any) -> None:
        written.append(data)
        original(path, data, **kw)

    monkeypatch.setattr(files, "atomic_write", track)
    assert hooks.update(slot, edit=True, defer=True)
    assert not any(hooks.update(slot, edit=True, defer=True) for _ in range(11))
    assert len(written) == 1
    first = hooks.local(state, home)
    assert first["pending"] and isinstance(first["ticket"], str)
    assert hooks.local(state, home) == first
    assert not hooks.update(slot, edit=True)
    with pytest.raises(HarnessError, match="ux_ticket_changed"):
        hooks.local(state, home, ack=first["ticket"])
    second = hooks.local(state, home)
    assert second["plan_sha256"] == "c" * 64
    assert isinstance(second["ticket"], str) and second["ticket"] != first["ticket"]
    assert not hooks.local(state, home, ack=second["ticket"])["pending"]


@pytest.mark.parametrize("size", [1, 1000])
def test_bulk_paths_one_reminder_and_unrelated_traffic(
    home: Path, size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = paths.resolve().state / "ux"
    project = home / "one"
    project.mkdir()
    hooks.enable(state, project, "advisory")
    data: dict[str, Any] = {
        "hook_event_name": "PostToolUse",
        "tool_name": "apply_patch",
        "tool_input": {
            "patch": "\n".join(
                f"*** Update File: {project}/widget{n}.tsx" for n in range(size)
            )
        },
    }
    initial = hooks.locate
    count = 0

    def locate(
        state: Path, where: Path, ancestors: dict[Path, Path | None] | None = None
    ) -> Path | None:
        nonlocal count
        count += 1
        return initial(state, where, ancestors)

    monkeypatch.setattr(hooks, "locate", locate)
    assert hooks.respond("PostToolUse", data, state)
    assert count == 1
    assert not hooks.respond("PostToolUse", data, state)
    assert count == 2
    assert not hooks.respond(
        "SessionStart", {"hook_event_name": "SessionStart", "cwd": str(home)}, state
    )
    assert hooks.respond(
        "SessionStart", {"hook_event_name": "SessionStart", "cwd": str(project)}, state
    )
    hooks.enable(state, project, "require")
    data["hook_event_name"] = "PreToolUse"
    data["tool_input"] = {"command": f"*** Add File: {project}/view.ts"}
    assert not hooks.respond("PreToolUse", data, state)
    hooks.enable(state, project, "require", scripts=True)
    assert "deny" in str(hooks.respond("PreToolUse", data, state))
    data["tool_input"] = {
        "command": f"*** Update File: {home}/notes.md\n*** Move to: {project}/view.tsx"
    }
    assert "deny" in str(hooks.respond("PreToolUse", data, state))


def test_resolution_cache_does_not_cross_siblings_or_events(home: Path) -> None:
    root = home / "site"
    other = root / "embedded"
    second = root / "two"
    for folder in (other, second):
        folder.mkdir(parents=True)
    state = paths.resolve().state / "ux"
    hooks.enable(state, root, "advisory")
    hooks.enable(state, other, "require")
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": "apply_patch",
        "tool_input": {
            "patch": "*** Add File: site/embedded/Panel.tsx\n*** Update File: site/two/Form.vue"
        },
    }
    assert "deny" in str(hooks.respond("PreToolUse", event, state))
    hooks.enable(state, other, "off")
    assert not hooks.respond("PreToolUse", event, state)
    hooks.enable(state, root, "require")
    assert "deny" in str(hooks.respond("PreToolUse", event, state))


def test_untrusted_event_and_foreign_paths(home: Path) -> None:
    state = paths.resolve().state / "ux"
    root = home / "one"
    root.mkdir()
    hooks.enable(state, root, "require")
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": str(home / "unrelated.tsx")},
    }
    assert not hooks.respond("PreToolUse", event, state)
    assert not hooks.respond("PostToolUse", event, state)
    prompt = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": str(root),
        "prompt": "Fix worker retries",
    }
    assert not hooks.respond("UserPromptSubmit", prompt, state)
    event["tool_input"] = {"file_path": str(root / "Panel.tsx")}
    (hooks.workspace(state, root) / "policy.json").write_text("null")
    assert "deny" in str(hooks.respond("PreToolUse", event, state))
    assert not (root / "Panel.tsx").exists()


def test_off_and_invalid_arguments_are_actionable_and_private(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness_cli.main(["ux", "pending"]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "not_enabled"
    assert (
        harness_cli.main(["ux", "inspect", "--plan", "hidden text", "--private-value"])
        == 2
    )
    msg, err = capsys.readouterr()
    assert not err and "private-value" not in msg and "hidden text" not in msg
    assert json.loads(msg)["reason"] == "arguments"
