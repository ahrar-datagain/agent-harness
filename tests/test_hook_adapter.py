"""Check both sides of provider translations with real local commands and inert events."""

import ast
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1] / "skills/hook-adapter"
TOOL = ROOT / "scripts/adapt.py"
EXAMPLE = ROOT / "references/example.json"


def sample() -> dict[str, Any]:
    return json.loads(EXAMPLE.read_text())


def invoke(work: Path, argv: list[str], value: Any, code: int = 0) -> dict[str, Any]:
    raw = value if isinstance(value, bytes) else json.dumps(value).encode()
    env = {"HOME": str(work), "XDG_STATE_HOME": str(work / "state"), "PATH": os.defpath}
    with subprocess.Popen(
        argv,
        cwd=work,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as p:
        try:
            stdout, stderr = p.communicate(raw, timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=3)
            raise
    assert code == p.returncode, (stdout, stderr)
    assert b"private-input" not in stdout + stderr and b"Traceback" not in stderr
    if code == 2:
        assert not stdout
        return {}
    assert not stderr
    return json.loads(stdout)


def preview(
    work: Path, req: Any, *targets: str, code: int = 0, defer: bool = False
) -> dict[str, Any]:
    argv = [sys.executable, "-I", "-B", str(TOOL), "preview"]
    if defer:
        argv.append("--allow-deferred")
    for t in targets:
        argv.extend(["--target", t])
    return invoke(work, argv, req, code)


def replay(work: Path, command: str, **event: object) -> dict[str, Any]:
    return invoke(work, ["/bin/sh", "-c", command], event)


def test_session_shapes_and_round_trip(tmp_path: Path) -> None:
    ast.parse(TOOL.read_bytes(), feature_version=(3, 11))
    req = sample()
    req["message"] = "Keep the user's choice. $(touch stale) $HOME"
    req["fragment"]["hooks"]["SessionStart"][0]["hooks"][0]["command"] = (
        "touch private-input"
    )
    out = preview(tmp_path, req, "codex", "antigravity")
    assert out["installed"] is False and not out["manual"]
    a = out["drafts"]["antigravity"]["fragment"]
    c = out["drafts"]["codex"]["fragment"]
    assert not list(tmp_path.iterdir())
    direct = a[req["name"]]["SessionStart"][0]
    group = c["hooks"]["SessionStart"][0]["hooks"][0]
    for h in (group, direct):
        assert h.keys() == {"type", "timeout", "command"} and h["timeout"] == 5
    assert replay(tmp_path, direct["command"], hookEventName="SessionStart") == {
        "injectSteps": [{"systemMessage": {"systemMessage": req["message"]}}]
    }
    assert replay(tmp_path, group["command"], hook_event_name="SessionStart") == {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": req["message"],
        }
    }
    assert replay(tmp_path, direct["command"], hookEventName="PostToolUse") == {}
    assert not list(tmp_path.iterdir())
    req.update(provider="antigravity", fragment=a)
    converted = preview(tmp_path, req, "claude", "codex")
    assert converted["drafts"]["codex"]["fragment"] == c
    claude = converted["drafts"]["claude"]["fragment"]["hooks"]["SessionStart"][0][
        "hooks"
    ][0]
    assert (
        replay(tmp_path, claude["command"], hook_event_name="SessionStart")[
            "hookSpecificOutput"
        ]["additionalContext"]
        == req["message"]
    )


def test_prompt_is_not_every_model_invocation(tmp_path: Path) -> None:
    req = sample()
    hooks = req["fragment"]["hooks"]
    hooks["UserPromptSubmit"] = hooks.pop("SessionStart")
    out = preview(tmp_path, req, "codex", "antigravity", code=3, defer=True)
    assert out["manual"].keys() == {"antigravity"} and out["drafts"].keys() == {"codex"}
    cmd = out["drafts"]["codex"]["fragment"]["hooks"]["UserPromptSubmit"][0]["hooks"][
        0
    ]["command"]
    assert (
        replay(
            tmp_path, cmd, hook_event_name="UserPromptSubmit", prompt="private-input"
        )["hookSpecificOutput"]["additionalContext"]
        == req["message"]
    )


def edit_source() -> dict[str, Any]:
    req = sample()
    hooks = req["fragment"]["hooks"]
    group = hooks.pop("SessionStart")[0]
    group["matcher"] = "^(Edit|MultiEdit|Write)$"
    hooks["PostToolUse"] = [group]
    return req


def test_edit_context_and_separate_deferred_delivery(tmp_path: Path) -> None:
    req = edit_source()
    assert not preview(tmp_path, req, "antigravity", code=3)["drafts"]
    out = preview(tmp_path, req, "codex", "antigravity", defer=True)
    group = out["drafts"]["codex"]["fragment"]["hooks"]["PostToolUse"][0]
    assert group["matcher"] == "^apply_patch$"
    cmd = group["hooks"][0]["command"]
    assert not replay(tmp_path, cmd, hook_event_name="PostToolUse", tool_name="Bash")
    assert (
        replay(tmp_path, cmd, hook_event_name="PostToolUse", tool_name="apply_patch")[
            "hookSpecificOutput"
        ]["additionalContext"]
        == req["message"]
    )
    a = out["drafts"]["antigravity"]
    assert a["timing"] == "next_invocation"
    definition = a["fragment"][req["name"]]
    post = definition["PostToolUse"][0]
    assert post["matcher"] == "^(write_file|edit_file)$"
    after = post["hooks"][0]["command"]
    before = definition["PreInvocation"][0]["command"]
    event = dict(
        hookEventName="PostToolUse",
        toolCall={"name": "edit_file"},
        conversationId="one",
        result="private-input",
    )
    assert replay(tmp_path, after, **event, error="failed") == {}
    assert not replay(
        tmp_path, before, hookEventName="PreInvocation", conversationId="one"
    )
    for _ in range(2):
        assert replay(tmp_path, after, **event) == {}
    assert not replay(
        tmp_path, before, hookEventName="PreInvocation", conversationId="two"
    )
    assert replay(
        tmp_path, before, hookEventName="PreInvocation", conversationId="one"
    ) == {"injectSteps": [{"systemMessage": {"systemMessage": req["message"]}}]}
    assert not replay(
        tmp_path, before, hookEventName="PreInvocation", conversationId="one"
    )
    assert not list((tmp_path / "state/agent-harness/hook-adapter").iterdir())


@pytest.mark.parametrize(
    "kind",
    ["permission", "filter", "narrow", "other", "disabled", "timeout", "handler"],
)
def test_no_silent_broadening(tmp_path: Path, kind: str) -> None:
    req = edit_source()
    events = req["fragment"]["hooks"]
    g = events["PostToolUse"][0]
    if kind == "permission":
        req["behavior"] = "approval_required"
    elif kind == "filter":
        g["hooks"][0]["if"] = "private-input"
    elif kind == "narrow":
        g["matcher"] = "Write"
    elif kind == "other":
        events["PreToolUse"] = events.pop("PostToolUse")
    elif kind == "disabled":
        req["provider"] = "antigravity"
        req["fragment"] = {"another": {"enabled": False, **events}}
    elif kind == "timeout":
        g["hooks"][0]["timeout"] = True
    elif kind == "handler":
        g["hooks"][0]["type"] = "mcp_tool"
    out = preview(tmp_path, req, "codex", code=3)
    assert out["installed"] is False and not out["drafts"]
    assert not list(tmp_path.iterdir())


def test_ambiguous_source_input_is_invalid(tmp_path: Path) -> None:
    req = sample()
    preview(tmp_path, req, "claude", code=2)
    preview(tmp_path, req, "codex", "codex", code=2)
    preview(tmp_path, b'{"message":"private-input","message":"other"}', "codex", code=2)
    req["fragment"]["hooks"]["SessionStart"] *= 2
    preview(tmp_path, req, "codex", code=2)
    assert not list(tmp_path.iterdir())
