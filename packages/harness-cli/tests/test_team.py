"""Public entry point and installed profiles, exercising provider-native inputs and outputs."""

import json
import os
import shlex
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
    # Advisory-only notify mode registers zero PreToolUse hooks (preserving existing user hooks untouched).
    assert team_hooks.MARKER not in json.dumps(
        json.loads(path.read_bytes())["hooks"]["PreToolUse"]
    )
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
    assert main(["team", "board", "--save"]) == 0
    saved = Path(capsys.readouterr().out.strip())
    assert (
        saved.is_relative_to(paths.resolve().state)
        and saved.stat().st_mode & 0o777 == 0o600
    )
    assert "</script><img" not in saved.read_text()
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
    capsys.readouterr()
    assert main(["team", "refresh", "unit"]) == 0
    assert json.loads(capsys.readouterr().out)["ticket_changed"] is True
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
            "2",
            "linked",
            actor_for_thread("replacement"),
            "3",
            "sample",
            "host",
            '{"thought_level":"high"}',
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
    assert state["notice_hours"] == 2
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


def activate_task(s: Store, name: str = "job") -> str:
    actor = actor_for_thread("alpha")
    engine.execute(
        s,
        actor,
        {
            "op": "work",
            "id": name,
            "generation": 1,
            "request": "work",
            "owner": actor,
            "objective": "Review local changes",
            "done_when": "Readback complete",
        },
    )
    version = engine.refresh(s, actor, name)["task"]["version"]
    engine.execute(
        s,
        actor,
        {
            "generation": 1,
            "id": name,
            "op": "apply",
            "note": "Reviewed",
            "version": version,
            "request": "apply",
        },
    )
    return actor


@pytest.mark.parametrize("mode", ["notify", "guard"])
def test_two_projects_each_require_their_own_assignment(
    folder: Path, mode: str
) -> None:
    a = setup(folder)
    activate_task(a)
    other = folder.parent / "other"
    (other / ".git").mkdir(parents=True)
    b = setup(other)
    pa = team_hooks.plan(a.config, folder, [], mode)
    pb = team_hooks.plan(b.config, other, [], "guard")
    path = team_gate.policy_file(a.config, folder)
    path.parent.mkdir(parents=True, mode=0o700)
    path.write_text(json.dumps({"policy": pa, "sha256": hooks.sha(hooks.encode(pa))}))
    team_gate.handle(
        a,
        {"hook_event_name": "SessionStart", "cwd": str(folder)},
        pa,
        "claude",
        "SessionStart",
    )

    def denied(cwd: Path, target: Path) -> bool:
        event = {
            "cwd": str(cwd),
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(target)},
        }
        return "deny" in str(team_gate.handle(b, event, pb, "claude", "PreToolUse"))

    assert denied(other, other / "a.py")
    assert denied(folder, other / "b.py")
    assert not denied(folder, folder / "c.py")
    path.unlink()
    assert denied(other, other / "d.py")
    activate_task(b)
    assert not denied(other, other / "e.py")
    assert (
        b.config.state
        / team_gate.FEATURE
        / "sessions"
        / (actor_for_thread("alpha") + ".json")
    ).is_file()
    assert denied(folder, folder / "c.py") is False


@pytest.mark.parametrize("provider", ["claude", "codex", "antigravity"])
def test_absolute_target_from_outside_project(folder: Path, provider: str) -> None:
    setup(folder)
    install(folder, "guard")
    target = folder / "inner" / "record.txt"
    link = folder.parent / "link"
    link.symlink_to(folder)
    for tool, fields in [
        ("Edit", {"file_path": str(target)}),
        ("edit_file", {"Path": str(link / "file.py")}),
        (
            "apply_patch",
            {
                "input": f"*** Begin Patch\n*** Update File: elsewhere.txt\n*** Move to: {target}\n*** End Patch"
            },
        ),
        ("exec_command", {"workdir": str(folder / "inner"), "cmd": "python worker.py"}),
        ("Bash", {"command": "echo x > " + shlex.quote(str(target))}),
    ]:
        assert "deny" in str(
            invoke(provider, "PreToolUse", folder.parent, tool=tool, fields=fields)
        ), tool
    assert (
        invoke(
            provider,
            "PreToolUse",
            folder.parent,
            tool="Read",
            fields={"file_path": str(target)},
        )
        == {}
    )
    assert (
        invoke(
            provider,
            "PreToolUse",
            folder.parent,
            fields={"file_path": str(folder.parent / "unrelated")},
        )
        == {}
    )


def test_child_cli_and_hook_are_one_separate_participant(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.coordination.store import session
    from harness_core.errors import HarnessError

    s = setup(folder)
    lead = activate_task(s)
    install(folder, "guard")
    child: Doc = {"conversationId": "child", "rootConversationId": "parent"}
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "child")
    actor = session()
    assert actor == session(child="child") and actor != lead
    engine.execute(
        s,
        lead,
        {
            "generation": 1,
            "id": "sub",
            "op": "work",
            "request": "sub",
            "owner": actor,
            "objective": "Read separately",
            "done_when": "Complete",
        },
    )
    engine.refresh(s, actor, "sub")
    with pytest.raises(HarnessError):
        engine.execute(
            s,
            actor,
            {
                "op": "work",
                "id": "extra",
                "generation": 1,
                "request": "extra",
                "objective": "Separate",
                "done_when": "Proof",
            },
        )
    assert invoke("antigravity", "PreToolUse", folder, **child)["decision"] == "deny"
    assert (
        invoke("antigravity", "PreToolUse", folder.parent, **child)["decision"]
        == "deny"
    )
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "parent")
    assert actor == session(child="child") == session()
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "parent")
    assert session() == lead
    assert invoke("antigravity", "PreToolUse", folder, **child)["decision"] == "deny"


def test_recovery_commands_and_wrapped_delegation(folder: Path) -> None:
    import sys

    s = setup(folder)
    policy = team_hooks.plan(s.config, s.root, [], "guard")

    def denied(tool: str, fields: Doc) -> bool:
        event = {
            "cwd": str(folder),
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": fields,
        }
        return "deny" in str(team_gate.handle(s, event, policy, "claude", "PreToolUse"))

    for prefix in (
        "harness",
        shlex.quote(str(Path(sys.executable).with_name("harness"))),
        "uv run --no-sync harness",
    ):
        assert not denied("Bash", {"command": f"{prefix} hooks team status"})
        assert not denied(
            "Bash",
            {"command": f"printf '%s' '{{}}' | {prefix} team --workspace . intake"},
        )
        assert not denied(
            "Bash", {"command": f"timeout -k 2 10 {prefix} team refresh one"}
        )
        assert denied(
            "Bash", {"command": f"{prefix} team refresh one && python worker.py"}
        )
    actor = activate_task(s)
    for name in (
        "delegate_task",
        "mcp__t3-code__delegate_task",
        "Agent",
        "spawn_agent",
        "invoke_subagent",
        "mcp__t3_code__t3_thread_launch",
        "create_threads",
    ):
        assert denied(name, {"task": "No reservation"})
    assert denied("tool_call", {"name": "delegate_task", "arguments": {}})
    assert denied("call_mcp_tool", {"tool": "delegate_task", "args": {}})
    assert not denied("Edit", {"file_path": "a.py"})
    engine.execute(
        s,
        actor,
        {
            "op": "work",
            "id": "child",
            "generation": 1,
            "request": "reserve",
            "objective": "Separate",
            "done_when": "Checked",
        },
    )
    packet = engine.execute(
        s,
        actor,
        {
            "op": "dispatch",
            "id": "child",
            "version": 4,
            "generation": 1,
            "request": "send",
        },
        operator=True,
    )["delegate_task"]
    assert denied("delegate_task", {**packet, "target": {"model": "changed"}})
    wrapped = {
        "name": "mcp__t3-code__delegate_task",
        "arguments": {**packet, "mode": "async"},
    }
    assert not denied("call_mcp_tool", wrapped)
    assert denied("mcp__t3_code_direct__delegate_task", packet)


def test_operator_can_export_but_cannot_approve_with_redirection(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    setup(folder)
    for k in (
        "AI_AGENT",
        "T3CODE_THREAD_ID",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CODEX_THREAD_ID",
        "CODEX_SHELL",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["team", "--operator", "board", "--html"]) == 0
    assert "html" in capsys.readouterr().out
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
                "48",
            ]
        )
        == 3
    )
    monkeypatch.setenv("CODEX_THREAD_ID", "other")
    assert main(["team", "--operator", "board", "--json"]) == 3


def test_failed_review_and_deep_reconnect_are_injected_only_once(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup(folder)
    worker = actor_for_thread("alpha")
    reviewer = actor_for_thread("beta")

    def submit(who: str, op: str, **fields: Any) -> Doc:
        return engine.execute(
            s, who, dict(op=op, id="fix", generation=1, request=op, **fields)
        )

    submit(
        worker,
        "work",
        owner=worker,
        reviewer=reviewer,
        objective="Reconcile",
        done_when="The next read agrees",
    )
    engine.refresh(s, worker, "fix")
    submit(worker, "apply", version=2, note="Applied")
    submission = submit(worker, "submit", version=2, evidence="run", result="OK")[
        "position"
    ]
    submit(
        reviewer,
        "assess",
        version=2,
        submission=submission,
        note="Checked",
        counterexample="A delayed write",
        reconsider="Correct reply",
    )
    submit(
        reviewer,
        "review",
        version=2,
        submission=submission,
        verdict="fail",
        reason="A late correction is missing",
    )
    policy = team_hooks.plan(s.config, s.root, [], "notify", "summary")

    def notice() -> str:
        return json.dumps(
            team_gate.handle(
                s,
                {"hook_event_name": "PostToolUse", "cwd": str(folder)},
                policy,
                "codex",
                "PostToolUse",
            )
        )

    assert "A late correction is missing" in notice()
    with s.open(write=True) as db:
        db.execute(
            """WITH RECURSIVE n(i) AS (SELECT 7 UNION ALL SELECT i+1 FROM n WHERE i<5007)
               INSERT INTO events SELECT i,1,?,1,'label','project','e'||i,'f','{}' FROM n""",
            (worker,),
        )
        db.execute("UPDATE project SET updated=5007")
    assert "More pages remain" in notice() and notice() == "{}"
    with s.open() as db:
        hinted, acknowledged = db.execute(
            "SELECT hinted,announced FROM sessions WHERE actor=?", (worker,)
        ).fetchone()
        assert (hinted, acknowledged) == (5007, 0)


def test_guard_uses_one_local_snapshot_and_rejects_replaced_store(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from collections.abc import Generator
    from contextlib import contextmanager

    s = setup(folder)
    activate_task(s)
    policy = team_hooks.plan(s.config, s.root, [], "guard")
    event = {
        "hook_event_name": "PreToolUse",
        "cwd": str(folder),
        "tool_name": "Edit",
        "tool_input": {"file_path": "note.py"},
    }
    original = s.open
    queries: list[str] = []

    @contextmanager
    def observed(*, write: bool = False) -> Generator[sqlite3.Connection]:
        with original(write=write) as db:
            queries.append("open")
            db.set_trace_callback(queries.append)
            yield db

    monkeypatch.setattr(s, "open", observed)
    assert not team_gate.handle(s, event, policy, "claude", "PreToolUse")
    assert queries.count("open") == 1
    assert sum("WITH RECURSIVE page" in q for q in queries) == 1
    changed = {**policy, "instance": "different"}
    assert "deny" in str(team_gate.handle(s, event, changed, "claude", "PreToolUse"))


def test_runtime_stamp_does_not_import_optional_engines(folder: Path) -> None:
    import sys

    from harness_core.processes import finish_group

    code = """import sys
from harness_guardd import team_gate
from harness_core.coordination import view, updates
print(team_gate.runtime_stamp())
for m in ('harness_core.decisions','harness_core.leak','harness_guardd.ticket_gate','harness_core.coordination.engine'):
    assert m not in sys.modules, m
"""
    with subprocess.Popen(
        [sys.executable, "-IB", "-c", code],
        cwd=folder,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=10)
        finally:
            finish_group(proc)
    assert proc.returncode == 0 and not err
    assert out.decode().strip() == team_gate.runtime_stamp()


def test_guard_keeps_current_workspace_after_an_unrelated_reassignment(
    folder: Path,
) -> None:
    from harness_core import files

    home = folder.parent
    other = home / "two"
    (other / ".git").mkdir(parents=True)
    a = setup(folder)
    b = setup(other)
    lead = activate_task(a)
    activate_task(b)

    def register_policy(s: Store, mode: str) -> Doc:
        policy = team_hooks.plan(s.config, s.root, [], mode)
        path = team_gate.policy_file(s.config, s.root)
        s.config.ensure_config_dir(path.parent)
        files.atomic_write(
            path,
            hooks.encode({"policy": policy, "sha256": hooks.sha(hooks.encode(policy))}),
        )
        return policy

    def allowed(
        s: Store, policy: Doc, cwd: Path, tool: str = "Edit", **fields: Any
    ) -> bool:
        event = {
            "hook_event_name": "PreToolUse",
            "cwd": str(cwd),
            "tool_name": tool,
            "tool_input": fields,
        }
        return not team_gate.handle(s, event, policy, "claude", "PreToolUse")

    pa = register_policy(a, "guard")
    pb = register_policy(b, "guard")
    assert allowed(a, pa, folder)
    engine.execute(
        a,
        lead,
        {
            "generation": 1,
            "id": "job",
            "version": 2,
            "op": "assign",
            "owner": actor_for_thread("new"),
            "request": "reassign",
        },
    )
    assert allowed(a, pa, other) and allowed(a, pa, home)
    assert not allowed(a, pa, other, file_path=str(folder / "inside.py"))
    assert allowed(b, pb, other)
    engine.execute(
        b,
        lead,
        {
            "generation": 1,
            "op": "pause",
            "id": "job",
            "version": 2,
            "reason": "Paused",
            "request": "hold",
        },
    )
    assert not allowed(b, pb, home, "Bash", command="run_job")
    assert allowed(b, pb, folder, file_path="other.py")
    assert not allowed(a, pa, folder)
    notification = register_policy(a, "notify")
    team_gate.handle(
        a,
        {"hook_event_name": "SessionStart", "cwd": str(folder)},
        notification,
        "claude",
        "SessionStart",
    )
    assert not allowed(b, pb, other)
    assert not allowed(b, pb, home, "Bash", command="run_job")


def test_guard_reads_wrapped_metadata_and_literal_targets(folder: Path) -> None:
    from harness_guardd import team_tools

    s = setup(folder)
    policy = team_hooks.plan(s.config, s.root, [], "guard")
    target = shlex.quote(str(folder))
    for command in [
        f"cd {shlex.quote(folder.name)} && build",
        f"git -C{target} add .",
        f"tool of={target}/out",
        f"WORK={target} run",
    ]:
        assert team_tools.targets(
            "Bash", {"command": command}, folder.parent, folder
        ), command
    for fields in (
        {"src": str(folder)},
        {"old_path": str(folder)},
        {"files": [{"path": str(folder / "entry")}]},
        {"source": str(folder)},
    ):
        assert team_tools.targets("move", fields, folder.parent, folder)
    for name in (
        "t3_thread_read",
        "orchestrator_capabilities",
        "task_status",
        "tool_search",
    ):
        event: Doc = {
            "cwd": str(folder),
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ToolName": name, "Arguments": {}},
            },
        }
        assert not team_gate.handle(s, event, policy, "antigravity", "PreToolUse")
    event["toolCall"]["args"] = {"ToolName": "delegate_task", "Arguments": "{}"}
    assert (
        team_gate.handle(s, event, policy, "antigravity", "PreToolUse")["decision"]
        == "deny"
    )


def test_reloading_hook_mode_and_explicit_removal(folder: Path) -> None:
    setup(folder)
    install(folder, "notify")
    conf = paths.resolve()
    target = next(t for t in hooks.destinations(conf) if t.provider == "claude")

    def installed() -> str:
        e = json.loads(target.path.read_bytes())["hooks"]["PreToolUse"]
        return next(r["hooks"][0]["command"] for r in e if team_hooks.MARKER in str(r))

    def run(command: str, tool: str) -> Doc:
        from harness_core.processes import finish_group

        payload = {
            "cwd": str(folder),
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": {"file_path": "file.py"},
        }
        with subprocess.Popen(
            ["/bin/sh", "-c", command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc:
            try:
                out, err = proc.communicate(json.dumps(payload).encode(), timeout=12)
            finally:
                finish_group(proc)
        assert not err and proc.returncode == 0
        return json.loads(out)

    # Advisory-only notify mode installs zero PreToolUse hooks.
    assert "PreToolUse" not in json.loads(target.path.read_bytes()).get("hooks", {})
    policy = team_hooks.plan(conf, folder, [folder / "inner"], "guard")
    with patch.object(codex, "listings", return_value=[]):
        team_hooks.registered(conf, policy, "add")
    guarded = installed()
    assert "deny" in str(run(guarded, "Edit"))
    assert not run(guarded, "Read")
    # Downgrading back to notify cleanly removes PreToolUse and neutralizes cached commands.
    notify_again = team_hooks.plan(conf, folder, [folder / "inner"], "notify")
    with patch.object(codex, "listings", return_value=[]):
        team_hooks.registered(conf, notify_again, "add")
    assert "PreToolUse" not in json.loads(target.path.read_bytes()).get("hooks", {})
    assert run(guarded, "Edit") == {}
    assert main(["hooks", "team", "remove", "--workspace", str(folder), "--apply"]) == 0
    assert not run(guarded, "Edit")
    assert not run(guarded, "Read")


def test_antigravity_native_root_is_proven_before_inheriting_parent(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.coordination.store import session

    s = setup(folder)
    lead = activate_task(s)
    policy = team_hooks.plan(s.config, s.root, [], "guard")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "primary")
    assert session() != lead
    event = {
        "hookEventName": "SessionStart",
        "cwd": str(folder),
        "conversationId": "primary",
        "rootConversationId": "primary",
    }
    assert "working" in str(
        team_gate.handle(s, event, policy, "antigravity", "SessionStart")
    )
    assert session() == lead
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "sub")
    child = team_gate.handle(
        s, {**event, "conversationId": "sub"}, policy, "antigravity", "SessionStart"
    )
    assert session() != lead and session() == session(child="sub")
    assert "working" not in str(child)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "primary")
    assert session() == lead
    monkeypatch.setenv("T3CODE_THREAD_ID", "other")
    assert session() != actor_for_thread("other")


def test_lead_can_coordinate_with_members_without_gaining_a_release_override(
    folder: Path,
) -> None:
    s = setup(folder)
    worker = actor_for_thread("beta")
    engine.execute(
        s,
        actor_for_thread("alpha"),
        {
            "generation": 1,
            "id": "check",
            "op": "work",
            "request": "assign",
            "owner": worker,
            "objective": "Inspect",
            "done_when": "Confirmed",
        },
    )
    doc = team_hooks.plan(s.config, s.root, [], "guard")

    def denied(name: str, **fields: Any) -> bool:
        event = {
            "cwd": str(folder),
            "hook_event_name": "PreToolUse",
            "tool_name": name,
            "tool_input": fields,
        }
        return "deny" in str(team_gate.handle(s, event, doc, "claude", "PreToolUse"))

    assert not denied("mcp__t3_code__t3_thread_send", mode="steer", threadId="beta")
    assert denied("mcp__t3_code__t3_thread_send", mode="auto", threadId="beta")
    assert denied("mcp__t3_code__t3_thread_send", mode="steer", threadId="other")
    assert denied("Edit", file_path="generated.ts")
    activate_task(s, "integration")
    assert not denied("Edit", file_path="generated.ts")


def test_guard_keeps_read_only_investigators_in_contact_with_only_related_peers(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup(folder)
    lead = actor_for_thread("alpha")

    def record(op: str, name: str, **fields: Any) -> Doc:
        return engine.execute(
            s, lead, {"generation": 1, "id": name, "op": op, "request": name, **fields}
        )

    record("topic", "facts", note="Shared revision", version=0, source="manual")
    for actor, topic in (
        ("diagnostic", True),
        ("integration", True),
        ("neighbor", False),
    ):
        record(
            "plan",
            actor,
            workflow="diagnosis",
            owner=actor_for_thread(actor),
            objective="Trace",
            done_when="Proof",
            source="release",
            needs=["facts"] if topic else [],
        )
    doc = team_hooks.plan(s.config, s.root, [], "guard", "summary")
    monkeypatch.setenv("T3CODE_THREAD_ID", "diagnostic")

    def denied(name: str, **data: Any) -> bool:
        event = {
            "cwd": str(folder),
            "hook_event_name": "PreToolUse",
            "tool_name": name,
            "tool_input": data,
        }
        return "deny" in str(team_gate.handle(s, event, doc, "claude", "PreToolUse"))

    tool = "mcp__t3_code__t3_thread_send"
    assert denied(tool, mode="steer", threadId="integration")
    who = actor_for_thread("diagnostic")
    row = engine.refresh(s, who, "diagnostic")["task"]
    assert row["read_only"]
    assert not denied(tool, mode="steer", threadId="integration")
    assert not denied(tool, mode="steer", threadId="alpha")
    assert denied(tool, mode="steer", threadId="neighbor")
    assert denied(tool, mode="auto", threadId="integration")
    assert denied("Edit", file_path="private.ts")
    assert not denied("Read", file_path="file.ts")
    assert not denied("Bash", command="harness team catch-up")
    assert denied("Bash", command="harness team catch-up && touch file")


def test_non_current_deadline_appears_once_even_without_new_input(folder: Path) -> None:
    from harness_core import clock

    s = setup(folder)
    start = s.now()
    from datetime import UTC, datetime

    timer = clock.ManualClock(start * 10**9)
    s = Store(s.config, s.root, timer=timer)
    who = actor_for_thread("alpha")
    engine.execute(
        s,
        who,
        dict(
            op="work",
            request="task",
            generation=1,
            id="check",
            objective="Review the result",
            done_when="Reproduced",
            owner=actor_for_thread("other"),
            due=datetime.fromtimestamp(start + 3700, UTC).isoformat(),
        ),
    )
    doc = team_hooks.plan(s.config, s.root, [], "guard", "summary")

    def read() -> str:
        event = {"cwd": str(folder), "hook_event_name": "UserPromptSubmit"}
        return str(team_gate.handle(s, event, doc, "codex", "UserPromptSubmit"))

    read()
    assert read() == "{}"
    timer.set((start + 100) * 10**9)
    assert "deadline window" in read() and read() == "{}"
    timer.set((start + 3701) * 10**9)
    assert "deadline window" in read() and read() == "{}"


def test_typed_clock_and_receipt_roundtrip_in_the_real_cli(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def call(*args: str, exit: int = 0) -> Doc:
        assert main(["team", *args]) == exit
        output = capsys.readouterr()
        return json.loads(output.err if exit else output.out)

    call("init", "--name", "Example")
    generation = ["--generation", "1"]
    goal = {
        "name": "Serving",
        "unit": "seconds",
        "rule": "below",
        "target": 600,
        "from": "push",
        "to": "serving",
    }
    version = call(
        "plan",
        "ship",
        *generation,
        "--workflow",
        "delivery",
        "--owner",
        "self",
        "--source",
        "goal-1",
        "--reviewer",
        actor_for_thread("review"),
        "--objective",
        "Serve release",
        "--done-when",
        "Confirmed live",
        "--metric",
        json.dumps(goal),
    )["version"]
    current = [*generation, "--version", str(version)]
    call("refresh", "ship")
    assert (
        call("check", "ship", "--version", str(version), exit=3)["code"]
        == "team_investigate"
    )
    call(
        "investigate",
        "ship",
        *current,
        "--exposure",
        "informed",
        "--note",
        "Build dominates",
        "--evidence",
        "trace",
        "--counterexample",
        "Check waiting",
        "--reconsider",
        "Long queue",
        "--trace",
        json.dumps(
            {"producer": "push", "consumer": "worker", "test": "time all intervals"}
        ),
    )
    call(
        "apply",
        "ship",
        *current,
        "--stance",
        "revise",
        "--note",
        "Include waiting",
        "--evidence",
        "queue",
    )
    assert call("check", "ship", "--version", str(version))["status"] == "working"
    timing = {
        "from": {"at": "2030-01-02T09:00:00Z", "event": "push", "source": "push-7"},
        "to": {
            "at": "2030-01-02T09:09:25Z",
            "event": "serving",
            "source": "last-worker-7",
        },
    }
    args = [
        "measure",
        "ship",
        *current,
        "--revision",
        "build-7",
        "--environment",
        "QA",
        "--evidence",
        "trace-7",
        "--timing",
        json.dumps(timing),
    ]
    sample = call(*args)
    assert sample["sample"]["elapsed_us"] == 565_000_000 and call(*args)["replayed"]
    receipt = {
        "revision": "build-7",
        "environment": "QA",
        "receipt": "job-7",
        "observed": "All workloads passed",
        "next_reader": "browser-7",
    }
    call(
        "submit",
        "ship",
        *current,
        "--measurement",
        str(sample["position"]),
        "--result",
        "All serving",
        "--evidence",
        "trace-7",
        "--outcome-proof",
        json.dumps(receipt),
    )
    assert call("catch-up")["work"][0]["status"] == "review"
    assert call("brief", "ship")["task"]["sample"]["met"]
    assert call("requirements", "delivery")["read_only"] is False
    assert call("deadlines")["alerts"] == []
    assert main(["team", "board", "--html"]) == 0
    assert '"open_only":true' in capsys.readouterr().out
    assert main(["team", "board", "--html", "--include-closed"]) == 0
    assert '"open_only":false' in capsys.readouterr().out


def test_guard_scope_is_current_during_selection_and_peer_steers(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core.coordination.view import View

    s = setup(folder)
    lead = actor_for_thread("alpha")

    def work(name: str, owner: str) -> int:
        return engine.execute(
            s,
            lead,
            {
                "generation": 1,
                "id": name,
                "op": "work",
                "request": name,
                "owner": actor_for_thread(owner),
                "objective": "Review one change",
                "done_when": "Confirmed",
            },
        )["position"]

    work("current", "alpha")
    work("next", "alpha")
    other = work("former", "reviewer")
    doc = team_hooks.plan(s.config, s.root, [], "guard", "summary")

    def can_send() -> bool:
        event = {
            "cwd": str(folder),
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp__t3_code.t3_thread_send",
            "tool_input": {"mode": "steer", "threadId": "reviewer"},
        }
        return not team_gate.handle(s, event, doc, "codex", "PreToolUse")

    assert can_send()
    engine.execute(
        s,
        lead,
        dict(
            generation=1,
            request="gone",
            op="cancel",
            id="former",
            version=other,
            reason="Retired",
        ),
    )
    assert not can_send()
    install(folder, "guard")
    assert main(["team", "refresh", "current"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(team_gate, "runtime_stamp", lambda: "stale")
    assert main(["team", "refresh", "next"]) == 0
    capsys.readouterr()
    with s.open() as db:
        assert View(s, db, lead).current() == "next"
        assert db.execute("SELECT 1 FROM seen WHERE task='next'").fetchone()
