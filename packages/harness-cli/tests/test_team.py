"""Public entry point and installed profiles, exercising provider-native inputs and outputs."""

import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_cli import hooks, main, team_hooks
from harness_core import paths, terminal
from harness_core.coordination import commands, engine
from harness_core.coordination.store import Doc, Store, actor_for_thread
from harness_core.guard import codex
from harness_guardd import team_gate

from .test_ticket_guard import project as project
from .test_ticket_guard import register, simulate


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in list(os.environ):
        if name.startswith(
            ("CODEX_", "CLAUDE", "T3CODE", "ANTIGRAVITY", "HARNESS_", "XDG_")
        ):
            monkeypatch.delenv(name)
    root = tmp_path / "work 'example' ω"
    for path in (
        root / ".git",
        root / "inner" / ".git",
        tmp_path / ".claude",
        tmp_path / ".codex",
        tmp_path
        / ".t3"
        / "userdata"
        / "providers"
        / "antigravity"
        / "example"
        / "config",
    ):
        path.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    monkeypatch.chdir(root)
    return root


def setup(folder: Path) -> Store:
    store = Store(paths.resolve(), folder)
    commands.initialize(store, actor_for_thread("alpha"), name="sample")
    return store


def install(folder: Path, mode: str) -> None:
    conf = paths.resolve()
    doc = team_hooks.plan(conf, folder, [folder / "inner"], mode)
    pin = hooks.sha(hooks.encode(doc))
    args = [
        "hooks",
        "team",
        "add",
        "--workspace",
        str(folder),
        "--include-root",
        str(folder / "inner"),
        "--mode",
        mode,
    ]
    assert main(args) == 0
    assert not (conf.config / "team-gates").exists()
    assert main([*args, "--apply-sha256", "00"]) == 3
    with patch.object(codex, "listings", return_value=[]):
        assert (
            main([*args, "--apply-sha256", pin]) == 3
        )  # The fixture has no native Codex trust.
    assert (conf.config / "team-gates").is_dir()


def invoke(
    provider: str,
    event: str,
    folder: Path,
    *,
    tool: str = "Edit",
    fields: Doc | None = None,
    **extra: Any,
) -> Doc:
    target = next(
        t for t in hooks.destinations(paths.resolve()) if t.provider == provider
    )
    d = json.loads(target.path.read_bytes())
    acp = provider == "antigravity"
    if acp:
        k = next(
            k for k in d if k.startswith(team_hooks.MARKER) and k.endswith("-" + event)
        )
        group = d[k][event][0]
        body: Doc = {
            "hookEventName": event,
            "toolCall": {"name": tool, "args": fields or {}},
        }
    else:
        group = next(g for g in d["hooks"][event] if team_hooks.MARKER in str(g))
        body = {"hook_event_name": event, "tool_name": tool, "tool_input": fields or {}}
    command = (group["hooks"][0] if "hooks" in group else group)["command"]
    body.update(cwd=str(folder), **extra)
    with subprocess.Popen(
        ["/bin/sh", "-c", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        cwd=folder,
    ) as proc:
        try:
            out, err = proc.communicate(json.dumps(body).encode(), timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    assert proc.returncode == 0 and not err
    assert b"private-incoming-text" not in out
    result: Doc = json.loads(out)
    return result


@pytest.mark.parametrize("provider", ["claude", "codex", "antigravity"])
def test_profile_guard_and_notifications(
    folder: Path, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = setup(folder)
    lead = actor_for_thread("alpha")
    actor = actor_for_thread("beta")
    install(folder, "guard")
    monkeypatch.setenv("T3CODE_THREAD_ID", "beta")
    assert "team refresh" in str(
        invoke(provider, "SessionStart", folder, prompt="private-incoming-text")
    )

    def denied(**kw: Any) -> bool:
        d = invoke(provider, "PreToolUse", folder / "inner", **kw)
        return bool(
            d
            and (
                d.get("decision") == "deny"
                or d.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
            )
        )

    assert denied()
    assert not denied(tool="Read")
    assert not denied(tool="Bash", fields={"command": "harness team refresh one"})
    assert denied(
        tool="Bash", fields={"command": "harness team refresh one && python script.py"}
    )
    engine.execute(
        store,
        lead,
        {
            "generation": 1,
            "op": "work",
            "id": "one",
            "owner": actor,
            "request": "a",
            "objective": "Investigate",
            "done_when": "Confirmed",
        },
    )
    engine.refresh(store, actor, "one")
    assert denied()
    engine.execute(
        store,
        actor,
        {
            "generation": 1,
            "op": "apply",
            "id": "one",
            "version": 2,
            "request": "b",
            "note": "Reviewed",
        },
    )
    assert not denied()
    assert denied(agent_id="a-child")
    ev = "PreInvocation" if provider == "antigravity" else "PostToolUse"
    assert "working" in str(invoke(provider, ev, folder))
    assert invoke(provider, ev, folder) == {}
    engine.execute(
        store,
        lead,
        {
            "generation": 1,
            "op": "correct",
            "id": "one",
            "version": 2,
            "request": "c",
            "reason": "Scope changed",
            "objective": "Recheck",
        },
    )
    assert denied()
    assert "refresh" in str(invoke(provider, ev, folder))
    monkeypatch.setenv("T3CODE_THREAD_ID", "unrelated")
    assert invoke(provider, "PreToolUse", folder.parent) == {}
    assert invoke(provider, "PreToolUse", folder.parent, agent_id="a-child") == {}
    assert main(["hooks", "team", "remove", "--workspace", str(folder), "--apply"]) == 0
    for target in hooks.destinations(paths.resolve()):
        assert (
            not target.path.exists() or team_hooks.MARKER not in target.path.read_text()
        )


def test_notify_preserves_other_hooks_and_trust(folder: Path) -> None:
    setup(folder)
    other = (
        b'{"hooks":{"PreToolUse":[{"hooks":[{"type":"command","command":"other"}]}]}}\n'
    )
    path = folder.parent / ".claude" / "settings.json"
    path.write_bytes(other)
    install(folder, "notify")
    assert invoke("claude", "PreToolUse", folder) == {}
    assert "Harness lead generation" in str(invoke("claude", "SessionStart", folder))
    before = path.read_bytes()
    with patch.object(codex, "listings", return_value=[]):
        assert main(["hooks", "team", "sync"]) == 3
    assert path.read_bytes() == before
    assert main(["hooks", "team", "remove", "--workspace", str(folder), "--apply"]) == 0
    assert path.read_bytes() == other


def test_cli_handoff_ticket_and_board(
    folder: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def cli(*args: str, exit: int = 0) -> Doc:
        assert main(["team", *args]) == exit
        streams = capsys.readouterr()
        result: Doc = json.loads(streams.err if exit else streams.out)
        return result

    assert cli("init", "--name", "Example")["generation"] == 1
    assert cli("board", "--json")["tasks"] == []
    work = (
        "work",
        "one",
        "--generation",
        "1",
        "--objective",
        "</script><img src=x>",
        "--owner",
        "self",
        "--done-when",
        "Approved",
    )
    assert cli(*work)["version"] == 2
    assert cli(*work)["replayed"]
    assert cli("refresh", "one")["task"]["status"] == "read"
    assert (
        cli(
            "apply", "one", "--generation", "1", "--version", "2", "--note", "Reviewed"
        )["version"]
        == 2
    )
    assert cli("check", "one", "--version", "2")["status"] == "working"
    assert main(["team", "board", "--html"]) == 0
    page = capsys.readouterr().out
    assert (
        "__PROJECT_DATA__" not in page
        and "</script><img" not in page
        and "Project work" in page
    )
    assert cli("brief")["task"]["objective"] == "</script><img src=x>"
    assert (
        cli(
            "work",
            "remote",
            "--generation",
            "1",
            "--objective",
            "External",
            "--owner",
            "self",
            "--done-when",
            "Approved",
            "--ticket",
            "EX-1",
        )["version"]
        == 4
    )
    assert cli("refresh", "remote", exit=3)["code"] == "team_ticket_refresh"
    assert cli("--operator", "brief", exit=3)["code"] == "team_operator"
    monkeypatch.delenv("T3CODE_THREAD_ID")
    monkeypatch.setattr(terminal, "person_present", lambda: True)
    result = cli(
        "--operator",
        "settings",
        "--generation",
        "1",
        "--position",
        "4",
        "--successor",
        actor_for_thread("beta"),
        "--routing",
        "linked",
    )
    assert result["generation"] == 1
    monkeypatch.setenv("T3CODE_THREAD_ID", "alpha")
    cli(
        "handover",
        "--generation",
        "1",
        "--position",
        "5",
        "--successor",
        actor_for_thread("beta"),
    )
    assert cli("check", "one", "--version", "2", exit=3)["code"] == "team_handover"
    monkeypatch.setenv("T3CODE_THREAD_ID", "beta")
    assert cli("inspect")["position"] == 6
    assert cli("accept", "--generation", "1", "--position", "6")["generation"] == 2
    assert cli("brief")["lead"] == actor_for_thread("beta")
    assert main(["team", "identity"]) == 0
    assert capsys.readouterr().out.strip() == actor_for_thread("beta")


def test_live_ticket_fence_between_team_reads(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The actual isolated ticket client and real team gate share the same session."""
    from harness_core.errors import HarnessError

    home = project.parent
    register(project)
    assert main(["team", "init", "--name", "Example"]) == 0
    assert (
        main(
            [
                "team",
                "work",
                "unit",
                "--owner",
                "self",
                "--objective",
                "Handle a corrected request",
                "--done-when",
                "Assignee verified",
                "--generation",
                "1",
                "--ticket",
                "EX-1",
            ]
        )
        == 0
    )
    s = Store(paths.resolve(), project)
    who = actor_for_thread("fixture-lead")
    assert main(["team", "refresh", "unit"]) == 3
    assert main(["tk", "refresh", "EX-1"]) == 0
    assert main(["team", "refresh", "unit"]) == 0
    assert (
        main(
            [
                "team",
                "apply",
                "unit",
                "--generation",
                "1",
                "--version",
                "2",
                "--note",
                "Current",
            ]
        )
        == 0
    )
    assert team_gate.before(s, who) is None
    simulate(home, version=5, description="changed recipient")
    with pytest.raises(HarnessError):
        team_gate.before(s, who)
    assert main(["tk", "refresh", "EX-1"]) == 0
    with pytest.raises(HarnessError):
        team_gate.before(s, who)
    assert main(["team", "refresh", "unit"]) == 0
    with pytest.raises(HarnessError):
        team_gate.before(s, who)
    assert (
        main(
            [
                "team",
                "apply",
                "unit",
                "--generation",
                "1",
                "--version",
                "2",
                "--note",
                "Old",
            ]
        )
        == 3
    )
    assert (
        main(
            [
                "team",
                "apply",
                "unit",
                "--generation",
                "1",
                "--version",
                "4",
                "--note",
                "Current again",
            ]
        )
        == 0
    )
    assert team_gate.before(s, who) is None
    assert b"changed recipient" not in s.file.read_bytes()
    capsys.readouterr()


def test_override_policy_is_explicit_and_saved(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup(folder)
    monkeypatch.delenv("T3CODE_THREAD_ID")
    monkeypatch.setattr(terminal, "person_present", lambda: True)
    with patch(
        "builtins.input",
        side_effect=[
            "12",
            "linked",
            actor_for_thread("replacement"),
            "3",
            "sample",
            "yes",
            "no",
        ],
    ):
        assert main(["team", "--operator", "configure"]) == 0
    capsys.readouterr()
    assert main(["team", "--operator", "board", "--json"]) == 0
    state = json.loads(capsys.readouterr().out)
    assert (
        state["term_hours"],
        state["routing"],
        state["budget"],
        state["delivery"],
    ) == (12, "linked", 3, False)
    assert state["successor"] == actor_for_thread("replacement")
    assert (
        main(
            [
                "team",
                "--operator",
                "settings",
                "--generation",
                "1",
                "--position",
                "1",
                "--term-hours",
                "9",
            ]
        )
        == 3
    )
    assert "team_changed" in capsys.readouterr().err


def test_unidentified_children_can_inspect_but_never_write(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup(folder)
    doc = team_hooks.plan(s.config, s.root, [], "guard")
    monkeypatch.delenv("T3CODE_THREAD_ID")
    for tool in ("Read", "Write"):
        result = team_gate.handle(
            s,
            {
                "hook_event_name": "PreToolUse",
                "agent_id": "child",
                "cwd": str(folder),
                "tool_name": tool,
            },
            doc,
            "claude",
            "PreToolUse",
        )
        assert ("deny" in str(result)) == (tool == "Write")


def test_only_authorized_current_context_reaches_recipient(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup(folder)
    lead = actor_for_thread("alpha")
    worker = actor_for_thread("beta")
    for doc in [
        {
            "op": "topic",
            "id": "map",
            "version": 0,
            "note": "Old mapping",
            "source": "design",
        },
        {
            "op": "work",
            "id": "unit",
            "owner": worker,
            "objective": "Run once",
            "done_when": "Confirmed",
            "needs": ["map"],
        },
        {
            "op": "work",
            "id": "other",
            "owner": lead,
            "objective": "Unrelated work",
            "done_when": "Elsewhere",
        },
    ]:
        engine.execute(s, lead, {"generation": 1, "request": doc["id"], **doc})
    engine.refresh(s, worker, "unit")
    signals = team_hooks.plan(s.config, s.root, [], "notify")
    summary = team_hooks.plan(s.config, s.root, [], "notify", "summary")
    monkeypatch.setenv("T3CODE_THREAD_ID", "beta")

    def message(doc: Doc, kind: str) -> str:
        return json.dumps(
            team_gate.handle(
                s,
                {
                    "hook_event_name": kind,
                    "cwd": str(folder),
                    "prompt": "Incoming private message",
                },
                doc,
                "claude",
                kind,
            )
        )

    assert "Run once" not in message(signals, "SessionStart")
    assert "Old mapping" in message(summary, "SessionStart")
    engine.execute(
        s,
        lead,
        {
            "op": "topic",
            "generation": 1,
            "request": "edit",
            "id": "map",
            "version": 2,
            "note": "Corrected mapping",
            "source": "new-design",
        },
    )
    changed = message(summary, "PostToolUse")
    assert "Corrected mapping" in changed and "Old mapping" not in changed
    assert "Unrelated work" not in changed and "Incoming private" not in changed
    assert message(summary, "PostToolUse") == "{}"
    engine.execute(
        s,
        lead,
        {
            "op": "topic",
            "generation": 1,
            "request": "large",
            "id": "map",
            "version": 5,
            "note": "Private description " + ("a " * team_gate.CONTEXT_LIMIT),
            "source": "confirmed",
        },
    )
    overflow = message(summary, "PostToolUse")
    assert "inline budget" in overflow and "Private description" not in overflow
    engine.execute(
        s,
        lead,
        {
            "op": "assign",
            "generation": 1,
            "request": "transfer",
            "id": "unit",
            "version": 6,
            "owner": lead,
        },
    )
    assert "Run once" not in message(summary, "SessionStart")


def test_guard_accepts_only_the_fixed_stdin_form_during_a_hold(folder: Path) -> None:
    s = setup(folder)
    policy = team_hooks.plan(s.config, s.root, [], "guard")

    def held(command: str) -> bool:
        req = {
            "hook_event_name": "PreToolUse",
            "cwd": str(folder),
            "tool_name": "Bash",
            "tool_input": {"command": command},
        }
        return "deny" in str(team_gate.handle(s, req, policy, "claude", "PreToolUse"))

    assert not held("""printf '%s\\n' '{"intent":"question"}' | harness team intake""")
    assert held("""printf '%s\\n' '{}' | harness team intake && touch other""")
    assert held("""printf '%s\\n' '{}' | harness team intake > report""")
    assert held("""printf '%s\\n' '{}' | harness team --operator configure""")


def test_one_batch_is_current_across_replayed_structured_input(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import sys

    setup(folder)
    item = {
        "intent": "new",
        "id": "child",
        "request": "message-1",
        "generation": 1,
        "objective": "Inventory the workflow",
        "done_when": "Count the affected steps",
    }
    for repeated in (False, True):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(item)))
        assert main(["team", "intake"]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["replayed"] is repeated
    assert main(["team", "changes", "--after", "1"]) == 0
    assert len(json.loads(capsys.readouterr().out)["events"]) == 1
