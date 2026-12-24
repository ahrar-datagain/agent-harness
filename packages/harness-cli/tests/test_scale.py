"""Exercise registered launchers with artificial event payloads and private homes."""

import hashlib
import json
import os
import signal
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import scale as scale_cli
from harness_core import files, scale
from harness_core.errors import HarnessError
from harness_core.guard import codex, settings

HIDDEN = "private sentence"
SESSION = "sample-session-secret"


@pytest.fixture
def home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook_install: Callable[[Path, str], Path],
) -> Path:
    for key in list(os.environ):
        if key.startswith(("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", SESSION)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "native-session")
    monkeypatch.chdir(tmp_path)
    for name in (".claude", ".codex"):
        (tmp_path / name).mkdir()
    hook_install(tmp_path, "runtime")
    return tmp_path


def call(out: pytest.CaptureFixture[str], command: str, rc: int = 0) -> str:
    result = harness_cli.main(["scale", *command.split()])
    s, e = out.readouterr()
    assert HIDDEN not in s + e and SESSION not in s + e
    assert result == rc, (s, e)
    return s + e


def launch(path: Path, event: str, *, acp: bool = False, **kwargs: Any) -> str:
    data = json.loads(path.read_bytes())
    parent = f"agent-harness-scale-v1-{event}" if acp else "hooks"
    commands = [
        entry["command"]
        for g in data[parent][event]
        for entry in (
            [g] if acp and event in ("SessionStart", "PreInvocation") else g["hooks"]
        )
        if "agent-harness-scale-" in entry["command"]
    ]
    (command,) = commands
    message = {"hookEventName" if acp else "hook_event_name": event, **kwargs}
    with subprocess.Popen(
        ["/bin/sh", "-c", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as p:
        try:
            stdout, stderr = p.communicate(json.dumps(message).encode(), timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            raise
    assert p.returncode == 0 and not stderr, (stdout, stderr)
    assert SESSION.encode() not in stdout and HIDDEN.encode() not in stdout
    if acp:
        body = json.loads(stdout)
        if event == "PostToolUse":
            assert body == {}
        if not body:
            return ""
        hint = body["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert body == {"injectSteps": [{"systemMessage": {"systemMessage": hint}}]}
        return str(hint)
    if not stdout:
        return ""
    obj = json.loads(stdout)
    assert obj.keys() == {"hookSpecificOutput"}
    reply = obj["hookSpecificOutput"]
    assert (
        reply.keys() == {"hookEventName", "additionalContext"}
        and reply["hookEventName"] == event
    )
    return str(reply["additionalContext"])


def test_t3_profiles_receive_only_named_acp_groups(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    locations = home / ".t3/userdata/providers/antigravity"
    configs = [locations / user / "config/hooks.json" for user in ("first", "second")]
    for path in configs:
        path.parent.mkdir(parents=True)
    foreign = b'{ "other": {"enabled":false,"SessionStart":[]} }\n'
    p = configs[0]
    p.write_bytes(foreign)
    assert (
        call(capsys, "add --agent antigravity --dry-run").count("would register") == 6
    )
    assert not configs[1].exists() and p.read_bytes() == foreign
    call(capsys, "add --agent antigravity")
    current = p.read_bytes()
    call(capsys, "add --agent antigravity")
    assert current == p.read_bytes() and len(json.loads(current)) == 4
    assert not (home / ".gemini").exists()
    assert not (home / ".codex/hooks.json").exists()
    assert "scale-architect" in launch(
        p,
        "PreInvocation",
        acp=True,
        invocationNum=0,
        lastUserInput="Plan a Kafka consumer",
    )
    assert not launch(
        p,
        "PreInvocation",
        acp=True,
        invocationNum=1,
        lastUserInput="Plan a Kafka consumer",
    )
    edit = {
        "name": "edit_file",
        "args": {"Path": "view.py", "Target": "old", "Replacement": "redis.set(k,v)"},
    }
    assert not launch(
        p, "PostToolUse", acp=True, toolCall=edit, error="cancelled", result=HIDDEN
    )
    assert not launch(p, "PreInvocation", acp=True, invocationNum=1)
    for tool in (
        edit,
        {"name": "write_file", "args": {"Path": "work.py", "Content": "db.commit()"}},
    ):
        assert not launch(p, "PostToolUse", acp=True, toolCall=tool, result=HIDDEN)
    message = launch(p, "PreInvocation", acp=True, invocationNum=3)
    assert "invalidation" in message and "dependent views" in message
    assert not launch(p, "PreInvocation", acp=True, invocationNum=4)
    assert not launch(p, "SessionStart", acp=True)
    assert "invalidation" in call(capsys, "pending", 3)
    call(capsys, "remove --agent antigravity")
    assert p.read_bytes() == foreign and not configs[1].exists()


def test_upgrade_only_owned_legacy_acp_commands(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = home / ".t3/userdata/providers/antigravity/demo/config/hooks.json"
    config.parent.mkdir(parents=True)
    original = scale_cli.entry

    def legacy(
        event: str, root: Path, is_codex: bool, acp: bool = False
    ) -> settings.Registration:
        spec = original(event, root, is_codex, acp)
        if acp and event in ("SessionStart", "PreInvocation"):
            return settings.Registration(
                event, spec.markers, {"hooks": [spec.entry]}, spec.container
            )
        return spec

    with monkeypatch.context() as m:
        m.setattr(scale_cli, "entry", legacy)
        call(capsys, "add --agent antigravity")
    before = json.loads(config.read_bytes())
    call(capsys, "status --agent antigravity", 3)
    assert (
        call(capsys, "add --dry-run --agent antigravity").count("would register") == 2
    )
    call(capsys, "add --agent antigravity")
    current = json.loads(config.read_bytes())
    for event in ("SessionStart", "PreInvocation"):
        key = "agent-harness-scale-v1-" + event
        (handler,) = current[key][event]
        assert handler.keys() == {"type", "command", "timeout"}
        assert handler == before[key][event][0]["hooks"][0]
    tool = "agent-harness-scale-v1-PostToolUse"
    assert before[tool] == current[tool]
    assert current[tool]["PostToolUse"][0]["matcher"] == "^(write_file|edit_file)$"
    call(capsys, "status --agent antigravity")
    call(capsys, "remove --agent antigravity")
    assert not config.exists()


def test_refuse_an_unowned_acp_group(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = home / ".t3/userdata/providers/antigravity/a/config/hooks.json"
    config.parent.mkdir(parents=True)
    initial = b'{"agent-harness-scale-v1-SessionStart":{"enabled":false}}'
    config.write_bytes(initial)
    for cmd in ("add", "remove"):
        call(capsys, cmd + " --agent antigravity", 3)
        assert config.read_bytes() == initial


def test_managed_hooks_cycle_and_recovery(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    claude = home / ".claude/settings.json"
    old = b'{ "other":"private sentence", "hooks": {"Stop":[{"hooks":[{"type":"command","command":"echo 1"}]}]}}\r\n'
    claude.write_bytes(old)
    config = home / ".codex/hooks.json"
    trust = "untrusted"

    def listing(folder: Path) -> dict[str, Any]:
        assert folder == config.parent
        hooks = json.loads(config.read_bytes())["hooks"]
        return {
            "hooks": [
                dict(
                    source="user",
                    sourcePath=str(config),
                    enabled=True,
                    handlerType="command",
                    eventName=k[0].lower() + k[1:],
                    matcher=g.get("matcher"),
                    command=g["hooks"][0]["command"],
                    trustStatus=trust,
                    **{"async": False},
                )
                for k, groups in hooks.items()
                for g in groups
                if g["hooks"]
            ]
        }

    monkeypatch.setattr(codex, "listing", listing)
    assert call(capsys, "show") == call(capsys, "add --dry-run")
    assert (
        not config.exists()
        and claude.read_bytes() == old
        and not (home / ".local/state").exists()
    )
    assert "requires trust review" in call(capsys, "add", 3)
    installed = claude.read_bytes(), config.read_bytes()
    trust = "trusted"
    assert call(capsys, "status").count("enabled and trusted") == 3
    call(capsys, "add")
    assert installed == (claude.read_bytes(), config.read_bytes())
    assert not launch(claude, "SessionStart", source="startup")
    assert not launch(
        config, "UserPromptSubmit", prompt="Fix spelling in a Redis guide."
    )
    assert "scale-architect" in launch(
        claude, "UserPromptSubmit", prompt="Design a Kafka pipeline " + HIDDEN
    )
    assert not launch(
        config,
        "PostToolUse",
        tool_name="apply_patch",
        tool_input={"command": "*** Update File: README.md\n+Kafka " + HIDDEN},
    )
    assert not launch(
        claude, "PostToolUse", tool_name="Bash", tool_input={"command": "db.commit()"}
    )
    msg = launch(
        config,
        "PostToolUse",
        tool_name="apply_patch",
        tool_input={
            "command": "*** Update File: app.py\n+for k in items:\n+    db.execute(k) # "
            + HIDDEN
            + "\n*** End Patch"
        },
    )
    assert "iteration" in msg and "buffers" in msg
    first = call(capsys, "pending", 3).split()[-1]
    msg = launch(
        claude,
        "PostToolUse",
        tool_name="Edit",
        tool_input=dict(file_path="/fake.py", new_string="redis.set(k,v)"),
    )
    assert "tenant" in msg
    assert not launch(
        claude,
        "PostToolUse",
        tool_name="Write",
        tool_input=dict(file_path="/fake.py", content="redis.set(k,v)"),
    )
    monkeypatch.setenv("CODEX_THREAD_ID", "provider-switched")
    assert not launch(config, "UserPromptSubmit", prompt="Ready to ship?")
    assert not launch(claude, "SessionStart", source="compact")
    assert not launch(config, "SessionStart", source="resume")
    monkeypatch.setenv("T3CODE_THREAD_ID", "second")
    assert not launch(claude, "SessionStart", source="resume")
    monkeypatch.setenv("T3CODE_THREAD_ID", SESSION)
    call(capsys, "acknowledge " + first, 3)
    last = call(capsys, "pending", 3).split()[-1]
    assert first != last
    pending = home / ".local/state/agent-harness/scale/pending"
    (record,) = pending.glob("*.json")
    assert json.loads(record.read_text()).keys() == {"topics", "ticket"}
    assert record.stat().st_mode & 0o077 == 0
    assert pending.stat().st_mode & 0o077 == 0
    for secret in (SESSION, HIDDEN, "fake.py", "db.execute", "app.py"):
        assert secret not in record.name + record.read_text()
    assert "No evidence" in call(capsys, "acknowledge " + last)
    assert not launch(config, "SessionStart", source="compact")
    call(capsys, "remove --dry-run")
    assert installed == (claude.read_bytes(), config.read_bytes())
    call(capsys, "remove")
    call(capsys, "remove")
    assert claude.read_bytes() == old and not config.exists()


def test_refuse_tampering_and_preserve_unmanaged_settings(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = home / ".claude/settings.json"
    p.write_text('{"disableAllHooks":true}')
    call(capsys, "add --agent claude", 3)
    assert p.read_text() == '{"disableAllHooks":true}'
    p.unlink()
    p.symlink_to(home / "absent")
    call(capsys, "add --agent claude", 3)
    assert p.is_symlink() and not p.exists()
    p.unlink()
    call(capsys, "add --agent claude")
    original = json.loads(p.read_bytes())
    original["hooks"]["PostToolUse"][0]["hooks"][0]["command"] += " changed"
    p.write_text(json.dumps(original))
    changed = p.read_bytes()
    call(capsys, "remove --agent claude", 3)
    call(capsys, "add --agent claude", 3)
    assert p.read_bytes() == changed


def test_codex_reorder_updates_only_the_reminder_receipt(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = home / ".codex/hooks.json"
    neighbour = {
        "matcher": "^Bash$",
        "hooks": [{"type": "command", "command": "other"}],
    }
    config.write_text(json.dumps({"hooks": {"PostToolUse": [neighbour]}}))

    def untrusted(folder: Path) -> dict[str, Any]:
        data = json.loads((folder / "hooks.json").read_bytes())
        group = next(g for g in data["hooks"]["PostToolUse"] if g != neighbour)
        return {
            "hooks": [
                {
                    "source": "user",
                    "sourcePath": str(config),
                    "command": group["hooks"][0]["command"],
                    "trustStatus": "modified",
                    "enabled": True,
                }
            ]
        }

    monkeypatch.setattr(codex, "listing", untrusted)
    call(capsys, "add --agent codex", 3)
    data = json.loads(config.read_bytes())
    data["hooks"]["PostToolUse"].reverse()
    config.write_text(json.dumps(data, indent=2))
    original = config.read_bytes(), config.stat().st_ino
    assert "would refresh ownership receipt only" in call(
        capsys, "add --agent codex --dry-run"
    )
    assert "requires trust review" in call(capsys, "add --agent codex", 3)
    assert "would refresh" not in call(capsys, "show --agent codex")
    assert original == (config.read_bytes(), config.stat().st_ino)
    data["hooks"]["PostToolUse"].reverse()
    data["hooks"]["PostToolUse"][1]["hooks"][0]["command"] += " changed"
    config.write_text(json.dumps(data))
    assert "Incomplete" in call(capsys, "add --agent codex", 3)
    assert json.loads(config.read_bytes()) == data


def test_newer_codex_neighbour_keeps_its_position(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_hooks(_: Path) -> dict[str, Any]:
        return {"hooks": []}

    monkeypatch.setattr(codex, "listing", no_hooks)
    call(capsys, "add --agent codex", 3)
    p = home / ".codex/hooks.json"
    data = json.loads(p.read_bytes())
    neighbour = {
        "matcher": "^apply_patch$",
        "hooks": [{"type": "command", "command": "other"}],
    }
    data["hooks"]["PostToolUse"].append(neighbour)
    p.write_text(json.dumps(data))
    call(capsys, "remove --agent codex")
    after = json.loads(p.read_bytes())
    assert after["hooks"]["PostToolUse"][1] == neighbour
    assert not after["hooks"]["PostToolUse"][0]["hooks"]


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("Scale this import tenfold.", True),
        ("Can this workflow handle ten times the traffic on the same build?", True),
        ("Trace repeated O(N) scans and O(N²) work.", True),
        ("Avoid rereading a million rows for one page.", True),
        ("Scale the image to 512px", False),
        ("Fix a typo in the Kafka description.", False),
        ("Change the form label.", False),
        ("Move the cache section heading up one line", False),
        ("The SQL and Redis checks are complete. Ready to ship?", False),
        ("Use scale-architect. Cache checks are complete.", False),
        ("Fix the toolbar. Redis is already configured.", False),
        ("Can you design Redis cache invalidation?", True),
    ],
)
def test_route_architecture_questions_only(
    home: Path, prompt: str, expected: bool
) -> None:
    message = scale.context(
        "UserPromptSubmit",
        {"hook_event_name": "UserPromptSubmit", "prompt": prompt},
        home / "state",
    )
    assert ("scale-architect" in message) is expected
    assert (home / "state").exists() is expected


def test_t3_wrapper_and_handoff_do_not_trigger_scale_hints(home: Path) -> None:
    handoff_non_scale = (
        "<USER_REQUEST>\n"
        "<t3_code_instructions>\nCheck SQLite cache and database queries.\n</t3_code_instructions>\n"
        "<user_request>\n"
        "Context handoff (full_thread_summary):\n"
        "Batched SQL queries and Redis cache invalidation completed before handoff.\n\n"
        "User message:\n"
        "why can't I view the images\n"
        "</user_request><runtime_info>Antigravity</runtime_info>\n"
        "</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>cache</ADDITIONAL_METADATA>"
    )
    assert not scale.acp_context(
        "PreInvocation",
        {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "lastUserInput": handoff_non_scale,
        },
        home / "state",
    )
    handoff_real_scale = (
        "<USER_REQUEST>\n"
        "<t3_code_instructions>\nPlain instructions.\n</t3_code_instructions>\n"
        "<user_request>\n"
        "Context handoff (full_thread_summary):\n"
        "Prior unrelated image check.\n\n"
        "User message:\n"
        "Fix PostgreSQL N+1 queries and Redis cache invalidation.\n"
        "</user_request><runtime_info>Antigravity</runtime_info>\n"
        "</USER_REQUEST>"
    )
    msg = scale.acp_context(
        "PreInvocation",
        {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "lastUserInput": handoff_real_scale,
        },
        home / "state",
    )
    assert "scale-architect" in msg and "actual plan" in msg and "invalidation" in msg


@pytest.mark.parametrize("event", ["PostToolUse", "UserPromptSubmit", "PreInvocation"])
def test_busy_advisory_skips_once(
    home: Path, capsys: pytest.CaptureFixture[str], event: str
) -> None:
    root = home / ".local/state/agent-harness/scale"
    slot = scale.location(root, SESSION)
    assert slot is not None
    slot.parent.mkdir(parents=True)
    if event == "PreInvocation":
        slot.write_text(
            json.dumps({"topics": ["cache"], "ticket": "a" * 24, "notify": True})
        )
        handler = scale.acp_context
        data = dict(hookEventName=event, conversationId=SESSION, invocationNum=1)
    else:
        handler = scale.context
        data = dict(
            hook_event_name=event,
            session_id=SESSION,
            prompt="Design a Redis cache",
            tool_name="Edit",
            tool_input=dict(file_path="app.py", new_string="redis.mget(keys)"),
        )

    def send() -> str:
        return handler(event, data, root)

    target = slot if event == "PostToolUse" else slot.with_suffix(".seen")
    lock = target.with_name(f".{target.name}.lock")
    with ThreadPoolExecutor(max_workers=1) as pool, files.exclusive_lock(lock):
        assert pool.submit(send).result() == ""

    assert harness_cli.main(["stats", "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["hook_text"]
    assert row["session"] == hashlib.sha256(SESSION.encode()).hexdigest()
    assert row["hook"] == "scale" and row["skipped_busy"] == 1
    assert row["additions"] == row["characters"] == row["estimated_tokens"] == 0
    assert harness_cli.main(["stats"]) == 0
    assert "skipped: busy" in capsys.readouterr().out
    assert "invalidation" in send()
    assert not send()


def test_concurrent_events_and_bad_state(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test the merge independently of the hook's lock deadline.
    monkeypatch.setattr(scale, "LOCK_S", None)
    root = home / "state"
    slot = scale.location(root)
    assert slot is not None

    def send(text: str) -> str:
        return scale.context(
            "PostToolUse",
            dict(
                hook_event_name="PostToolUse",
                tool_name="MultiEdit",
                tool_input=dict(file_path="src/main.py", edits=[dict(new_string=text)]),
            ),
            root,
        )

    with ThreadPoolExecutor(max_workers=4) as threads:
        replies = list(
            threads.map(
                send,
                [
                    "db.commit()",
                    "Redis",
                    "temporal",
                    "OpenSearch",
                    "kafka",
                    "db.execute()",
                    "pool_size",
                ],
            )
        )
    assert len(replies) == 7 and all(replies)
    topics, _ = scale.unpack(files.read_state(slot))
    assert topics == {
        "events",
        "cache",
        "work",
        "search",
        "database",
        "write",
        "capacity",
    }
    slot.write_text("invalid")
    with pytest.raises(HarnessError) as error:
        send("cache")
    assert error.value.code == "state_file_invalid"
    assert slot.read_text() == "invalid"


def test_ten_prompt_replay(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    call(capsys, "add --agent claude")
    config = home / ".claude/settings.json"
    edit = dict(file_path="api.py", new_string="redis.mget(keys)")
    assert "invalidation" in launch(
        config, "PostToolUse", tool_name="Edit", tool_input=edit, session_id=SESSION
    )
    prompts = [
        launch(
            config,
            "UserPromptSubmit",
            session_id=SESSION,
            prompt="Review the typography",
        )
        for _ in range(10)
    ]
    assert sum(map(bool, prompts)) == 0
    assert not launch(config, "SessionStart", session_id=SESSION, source="compact")
    assert not launch(
        config,
        "UserPromptSubmit",
        session_id=SESSION,
        prompt="Move the cache section heading up one line",
    )
    assert harness_cli.main(["stats", "--all", "--json"]) == 0
    counts = json.loads(capsys.readouterr().out)["hook_text"]
    assert len(counts) == 1
    assert counts[0]["hook"] == "scale" and counts[0]["additions"] == 1


def test_native_session_delivery_and_ticket_lookup(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = home / ".local/state/agent-harness/scale"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    edit = dict(
        hook_event_name="PostToolUse",
        tool_name="Edit",
        tool_input={"file_path": "tasks.py", "new_string": "redis.mget(keys)"},
    )
    assert not scale.context("PostToolUse", edit, root)
    assert not scale.context(
        "UserPromptSubmit",
        dict(hook_event_name="UserPromptSubmit", prompt="Design a Kafka consumer"),
        root,
    )
    assert not scale.context(
        "PostToolUse",
        dict(edit, session_id="first", tool_response={"is_error": True}),
        root,
    )
    assert not root.exists()
    monkeypatch.delenv("T3CODE_THREAD_ID")
    assert scale.context("PostToolUse", dict(edit, session_id="first"), root)
    monkeypatch.setenv("T3CODE_THREAD_ID", SESSION)
    monkeypatch.setenv("CODEX_THREAD_ID", "first")
    assert scale.context("PostToolUse", dict(edit, session_id="second"), root)
    assert not scale.context("PostToolUse", edit, root)
    ticket = call(capsys, "pending", 3).split()[-1]
    call(capsys, "acknowledge " + ticket)
    call(capsys, "pending")
    assert not scale.context("PostToolUse", edit, root)
    monkeypatch.setenv("CODEX_THREAD_ID", "second")
    assert ticket not in call(capsys, "pending", 3)


def test_legacy_marker_aliases_require_a_unique_ticket(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pending = home / ".local/state/agent-harness/scale/pending"
    pending.mkdir(parents=True)
    ticket = "b" * 24
    host = hashlib.sha256(("T3CODE_THREAD_ID\0" + SESSION).encode()).hexdigest()
    native = hashlib.sha256(b"CLAUDE_CODE_SESSION_ID\0native-session").hexdigest()
    files_by_id = [pending / f"{key}.json" for key in (host, native)]
    for path in files_by_id:
        path.write_text(json.dumps({"topics": ["cache"], "ticket": ticket}))
    assert call(capsys, "pending", 3).count(ticket) == 2
    call(capsys, "acknowledge " + ticket, 3)
    assert all(ticket in path.read_text() for path in files_by_id)
    other = "c" * 24
    files_by_id[0].write_text(json.dumps({"topics": ["write"], "ticket": other}))
    call(capsys, "acknowledge " + ticket)
    assert other in call(capsys, "pending", 3)
    call(capsys, "acknowledge " + other)
    call(capsys, "pending")


def test_legacy_and_deferred_delivery(home: Path) -> None:
    root = home / "state"
    slot = scale.location(root)
    assert slot
    slot.parent.mkdir(parents=True)
    legacy = {"topics": ["cache"], "ticket": "a" * 24}
    slot.write_text(json.dumps(legacy))
    prompt = dict(hook_event_name="UserPromptSubmit", prompt="Design a Redis cache")
    assert not scale.context("UserPromptSubmit", prompt, root)
    slot.write_text(json.dumps(dict(legacy, notify=True)))
    invocation = dict(hookEventName="PreInvocation", invocationNum=1)
    assert "invalidation" in scale.acp_context("PreInvocation", invocation, root)
    assert not scale.acp_context("PreInvocation", invocation, root)
    scale.acp_context(
        "PostToolUse",
        dict(
            hookEventName="PostToolUse",
            toolCall={
                "name": "write_file",
                "args": {"Path": "tasks.py", "Content": "celery"},
            },
        ),
        root,
    )
    notice = scale.acp_context("PreInvocation", invocation, root)
    assert "queue age" in notice and "invalidation" not in notice


@pytest.mark.parametrize("with_edit", [False, True])
def test_concurrent_prompt_claim(
    home: Path, monkeypatch: pytest.MonkeyPatch, with_edit: bool
) -> None:
    monkeypatch.setattr(scale, "LOCK_S", None)

    def send(index: int) -> str:
        if with_edit and index % 2:
            return scale.context(
                "PostToolUse",
                dict(
                    hook_event_name="PostToolUse",
                    tool_name="Edit",
                    tool_input=dict(file_path="app.py", new_string="redis.mget(keys)"),
                ),
                home / "state",
            )
        return scale.context(
            "UserPromptSubmit",
            dict(hook_event_name="UserPromptSubmit", prompt="Design a Redis cache"),
            home / "state",
        )

    with ThreadPoolExecutor(max_workers=4) as threads:
        assert sum(map(bool, threads.map(send, range(10)))) == 1
