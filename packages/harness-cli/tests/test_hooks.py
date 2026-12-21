"""The actual installed shell, host adapters and approved Python source, in a private home."""

import json
import os
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness_cli import hooks
from harness_core import inbox, paths, telemetry
from harness_core.guard import codex

type Obj = dict[str, Any]
READER = """import json,sys,os
request=json.load(sys.stdin)
assert set(request)=={"hook_event_name"}
assert "PRIVATE" not in os.environ
print(json.dumps({"hookSpecificOutput":{"hookEventName":request["hook_event_name"],"additionalContext":"Arrived"}}))
"""
GUARD = """import json,sys
data=json.load(sys.stdin)
assert "private text" not in str(data)
if "blocked" in str(data["tool_input"]):
 print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Protected"}}))
"""


@pytest.fixture
def root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook_install: Callable[[Path, str], Path],
) -> Path:
    for key in list(os.environ):
        if key.startswith(
            ("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_", "HARNESS_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "private-test-session")
    monkeypatch.setenv("PRIVATE", "private text")
    hook_install(tmp_path, ".local/share/agent-harness/runtime/fixture")
    path = tmp_path / "work ' $name"
    for folder in (
        path / ".git",
        path / "library" / ".git",
        tmp_path / ".claude",
        tmp_path / ".t3/userdata/providers/antigravity/one/config",
    ):
        folder.mkdir(parents=True)
    (path / "reader.py").write_text(READER)
    (path / "gate.py").write_text(GUARD)
    monkeypatch.chdir(path)
    return path


def add(root: Path, preview: bool = False) -> list[str]:
    args = [
        "add",
        "--workspace",
        str(root),
        "--include-root",
        str(root / "library"),
        "--inbox",
        str(root / "reader.py"),
        "--guard",
        str(root / "gate.py"),
    ]
    if not preview:
        doc = hooks.policy(
            paths.resolve(),
            root,
            [root / "library"],
            root / "reader.py",
            root / "gate.py",
        )
        args.extend(["--apply-sha256", hooks.sha(hooks.encode(doc))])
    return args


def invoke(
    provider: str, event: str, cwd: Path, *, expected_stderr: bytes = b"", **data: Any
) -> Obj:
    target = next(
        p for p in hooks.destinations(paths.resolve()) if p.provider == provider
    )
    settings = json.loads(target.path.read_bytes())
    acp = provider == "antigravity"
    if acp:
        name = next(
            s
            for s in settings
            if s.startswith(hooks.MARKER) and s.endswith("-" + event)
        )
        group = settings[name][event][0]
        data["hookEventName"] = event
    else:
        group = next(g for g in settings["hooks"][event] if hooks.MARKER in str(g))
        data["hook_event_name"] = event
    data.setdefault("cwd", str(cwd))
    command = (group["hooks"][0] if "hooks" in group else group)["command"]
    with subprocess.Popen(
        ["/bin/sh", "-c", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        start_new_session=True,
    ) as proc:
        try:
            output, err = proc.communicate(json.dumps(data).encode(), timeout=12)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    assert proc.returncode == 0 and err == expected_stderr
    assert b"private text" not in output and b"private-test-session" not in output
    return json.loads(output or b"{}")


def test_sync_sweeps_only_old_owned_inbox_temps(root: Path) -> None:
    assert hooks.run(add(root)) == 0
    (seen,) = (paths.resolve().state / "inbox").glob("*/*/seen")
    old = seen / ".profile-root-SessionStart.0123456789abcdef.tmp"
    recent = seen / ".profile-root-SessionStart.fedcba9876543210.tmp"
    health = seen / "profile-root-SessionStart"
    for path in (old, recent, health):
        path.write_text("observed")
    for path in (old, health):
        os.utime(path, (1, 1))
    assert hooks.run(["sync"]) == 0
    assert not old.exists()
    assert recent.read_text() == health.read_text() == "observed"


def test_inbox_uses_one_managed_build(
    root: Path, hook_install: Callable[[Path, str], Path]
) -> None:
    config = paths.resolve()
    prefix = config.data / "runtime/fixture"
    python = str(prefix / "bin/python")
    library = next((prefix / "lib").glob("python*/site-packages"))
    adapter = library / "harness_core/inbox.py"
    # Distinguish the installed adapter from the checkout copy and check the real child.
    adapter.write_bytes(adapter.read_bytes() + b"\n# installed fixture\n")
    (root / "reader.py").write_text(READER + f"\nassert sys.executable == {python!r}\n")
    assert hooks.run(add(root)) == 0
    doc = hooks.load(hooks.approved(config, root))
    assert doc["python"] == python
    assert doc["library"] == str(library)
    assert doc["runtime"] == hooks.sha(adapter.read_bytes())
    assert invoke("claude", "SessionStart", root) == inbox.context(
        "SessionStart", False, "Arrived"
    )
    assert hooks.run(["sync"]) == 0
    adapter.write_bytes(adapter.read_bytes() + b"\n# changed after approval\n")
    assert hooks.run(["sync"]) == 3
    hook_install(root.parent, "checkout/.venv")
    with pytest.raises(ValueError):
        hooks.policy(config, root, [], root / "reader.py", root / "gate.py")
    assert hooks.run(["remove", "--workspace", str(root), "--apply"]) == 0


def test_preview_install_repair_and_remove(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    foreign = b'{ "model":"kept" }\n'
    path = root.parent / ".claude/settings.json"
    path.write_bytes(foreign)
    assert hooks.run(add(root, True)) == 0
    assert path.read_bytes() == foreign
    assert not paths.resolve().state.exists()
    assert hooks.run(add(root)) == 0
    before = path.read_bytes()
    assert hooks.run(["sync"]) == 0 and path.read_bytes() == before
    assert hooks.run(["status", "--workspace", str(root / "library")]) == 0
    assert not (root / "library/.claude").exists()
    assert not (root.parent / ".gemini").exists()
    path.write_bytes(foreign)
    report, changes = hooks.inspect(paths.resolve())
    assert (
        any(c.state == "you" for c in report)
        and not changes
        and path.read_bytes() == foreign
    )
    report, changes = hooks.inspect(paths.resolve(), repair=True)
    assert (
        all(c.state == "ok" for c in report) and changes and path.read_bytes() == before
    )
    assert hooks.run(["remove", "--workspace", str(root), "--apply"]) == 0
    assert path.read_bytes() == foreign
    assert not hooks.inspect(paths.resolve())[0]
    assert "private" not in capsys.readouterr().out


def test_hook_text_counts_only_delivered_context(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = paths.resolve()
    data = {"session_id": "first-native", "cwd": str(root)}
    inbox.emit("scale", data, {})
    inbox.emit("ux", data, inbox.deny(False, "reason"))
    assert not telemetry.db_path(config).exists()
    inbox.emit("scale", data, inbox.context("UserPromptSubmit", False, "abcd"))
    inbox.emit("scale", data, inbox.context("PostToolUse", False, "efghi"))
    inbox.emit("compact", data, "keep")
    reply = inbox.context("PostToolUse", False, "hint")
    reply["systemMessage"] = "more"
    inbox.emit("compact", data, reply)
    inbox.emit(
        "scale",
        {"conversationId": "second-native"},
        inbox.context("PreInvocation", True, "ok"),
    )
    summary = telemetry.summarize(config, workspace=root)
    rows = summary["hook_text"]
    assert len({row["session"] for row in rows}) == 2
    assert {
        (row["hook"], row["additions"], row["characters"], row["estimated_tokens"])
        for row in rows
    } == {("scale", 2, 9, 3), ("compact", 2, 12, 3), ("scale", 1, 2, 1)}
    assert "first-native" not in str(rows)
    assert "2 characters" in telemetry.format_stats_text(summary)
    with telemetry.open_db(config, write=True):
        capsys.readouterr()
        inbox.emit(
            "scale", data, inbox.context("PostToolUse", False, "still delivered")
        )
        output = capsys.readouterr()
        assert "still delivered" in output.out and "unavailable" in output.err


@pytest.mark.parametrize("event", ["SessionStart", "UserPromptSubmit", "PostToolUse"])
def test_scoped_context(
    root: Path, event: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert hooks.run(add(root)) == 0
    child = root / "library"
    assert invoke("claude", event, child, prompt="private text") == inbox.context(
        event, False, "Arrived"
    )
    counts = telemetry.summarize(paths.resolve())["hook_text"]
    assert len(counts) == 1
    assert counts[0]["hook"] == "inbox" and counts[0]["characters"] == len("Arrived")
    sibling = root.with_name(root.name + "2")
    sibling.mkdir()
    assert invoke("claude", event, sibling) == {}
    assert invoke("claude", event, child, agent_id="native-child") == {}
    (root / "unrelated/.git").mkdir(parents=True)
    assert invoke("claude", event, root / "unrelated") == {}
    (root / "link").symlink_to(sibling)
    assert invoke("claude", event, root, prompt="private text") == inbox.context(
        event, False, "Arrived"
    )
    assert inbox.owner(root / "link", [str(root)]) is None
    monkeypatch.delenv("T3CODE_THREAD_ID")
    assert invoke("claude", event, child) == {}


@pytest.mark.parametrize(
    "name,fields",
    [
        ("run_command", {"CommandLine": "echo blocked", "Cwd": "."}),
        ("edit_file", {"Path": "blocked", "Content": "private text"}),
        ("write_to_file", {"TargetFile": "blocked", "CodeContent": "private text"}),
        ("multi_replace_file_content", {"TargetFile": "blocked"}),
    ],
)
def test_antigravity_preserves_output_and_denies_writes(
    root: Path, name: str, fields: Obj
) -> None:
    assert hooks.run(add(root)) == 0
    reply = invoke(
        "antigravity", "PreToolUse", root, toolCall={"name": name, "args": fields}
    )
    assert reply == {"decision": "deny", "reason": "Protected"}
    assert (
        invoke(
            "antigravity",
            "PreToolUse",
            root,
            toolCall={"name": "run_command", "args": {"CommandLine": "echo allowed"}},
        )
        == {}
    )
    assert invoke(
        "antigravity", "PreToolUse", root, toolCall={"name": "run_command", "args": {}}
    ) == inbox.deny(True, inbox.STALE)
    for event in ("SessionStart", "PreInvocation"):
        assert (
            invoke(
                "antigravity", event, root, conversationId="n", rootConversationId="r"
            )
            == {}
        )
        assert (
            invoke("antigravity", event, root, workspacePaths=[str(root.parent)]) == {}
        )
        assert invoke(
            "antigravity", event, root, invocationNum=1, workspacePaths=[str(root)]
        ) == inbox.context(event, True, "Arrived")


def test_pin_changes_and_failure_are_visible(root: Path) -> None:
    args = add(root)
    reader = root / "reader.py"
    reader.write_text("raise AssertionError()")
    assert hooks.run(args) == 3
    assert not (root.parent / ".claude/settings.json").exists()
    reader.write_text(READER)
    assert hooks.run(args) == 0
    reader.write_text("print('private text')")
    assert invoke("claude", "PostToolUse", root) == inbox.context(
        "PostToolUse", False, inbox.STALE
    )
    assert hooks.run(["sync"]) == 3
    reader.write_text(READER)
    assert hooks.run(["status"]) == 3
    assert invoke("claude", "PostToolUse", root) == inbox.context(
        "PostToolUse", False, "Arrived"
    )
    assert hooks.run(["status"]) == 0
    (root / "gate.py").unlink()
    assert invoke(
        "antigravity",
        "PreToolUse",
        root,
        toolCall={"name": "write_file", "args": {"Path": "x"}},
    ) == inbox.deny(True, inbox.STALE)
    assert hooks.run(["remove", "--workspace", str(root), "--apply"]) == 0


def test_foreign_or_disabled_hooks_block_before_edit(root: Path) -> None:
    other = root.parent / ".t3/userdata/providers/antigravity/one/config/hooks.json"
    claude = root.parent / ".claude/settings.json"
    claude.write_text('{"disableAllHooks":true}')
    assert hooks.run(add(root)) == 3 and not other.exists()
    claude.write_text("{}")
    assert hooks.run(add(root)) == 0
    other.write_bytes(other.read_bytes().replace(b"exec ", b"other ", 1))
    before = other.read_bytes()
    claude.write_text("{}")
    assert hooks.run(["sync"]) == 3
    assert other.read_bytes() == before and claude.read_text() == "{}"


def test_reuse_native_in_root_only(root: Path) -> None:
    local = root / ".claude/settings.local.json"
    local.parent.mkdir()
    import shlex

    command = shlex.join(["python3", "-I", str(root / "reader.py")])
    local.write_text(
        json.dumps(
            {
                "hooks": {
                    "PostToolUse": [
                        {"hooks": [{"command": command, "type": "command"}]}
                    ]
                }
            }
        )
    )
    assert hooks.run(add(root)) == 0
    assert invoke("claude", "PostToolUse", root) == {}
    assert invoke("claude", "PostToolUse", root / "library") == inbox.context(
        "PostToolUse", False, "Arrived"
    )
    local.unlink()
    assert hooks.run(["sync"]) == 3


def test_codex_native_trust_is_required_on_every_root(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = root.parent / ".codex"
    config.mkdir()
    state = "untrusted"
    calls: list[int] = []

    def query(folder: Path, roots: list[Path]) -> list[Obj]:
        assert folder == config
        calls.append(len(roots))
        rows: list[Obj] = []
        for cwd in roots:
            items: list[Obj] = []
            for event, groups in json.loads((config / "hooks.json").read_bytes())[
                "hooks"
            ].items():
                item = groups[0]
                items.append(
                    {
                        "command": item["hooks"][0]["command"],
                        "eventName": event[0].lower() + event[1:],
                        "source": "user",
                        "sourcePath": str(config / "hooks.json"),
                        "matcher": item.get("matcher"),
                        "handlerType": "command",
                        "enabled": True,
                        "async": False,
                        "trustStatus": state if cwd != root else "trusted",
                    }
                )
            rows.append({"cwd": str(cwd), "hooks": items})
        return rows

    monkeypatch.setattr(codex, "listings", query)
    assert hooks.run(add(root)) == 3
    assert calls == [2]
    state = "trusted"
    assert hooks.run(["status", "--json"]) == 0
    assert invoke("codex", "SessionStart", root) == inbox.context(
        "SessionStart", False, "Arrived"
    )
    assert invoke(
        "codex",
        "PreToolUse",
        root,
        tool_name="Bash",
        tool_input={"command": "echo blocked"},
    ) == inbox.deny(False, "Protected")
    assert (
        invoke(
            "codex",
            "PreToolUse",
            root,
            tool_name="Write",
            tool_input={"file_path": "ok", "content": "private text"},
        )
        == {}
    )
    assert calls == [2, 2]
    (seen,) = (paths.resolve().state / "inbox").glob("*/*/seen")
    seen.rename(seen.with_name("saved"))
    for provider in ("codex", "claude", "antigravity"):
        assert invoke(
            provider,
            "SessionStart",
            root,
            expected_stderr=b"warning inbox health write failed (FileNotFoundError)\n",
        ) == inbox.context("SessionStart", provider == "antigravity", "Arrived")


def test_unknown_nested_project_and_ambiguous_provider(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert hooks.run(add(root)) == 0
    (root / "new/.git").mkdir(parents=True)
    assert not hooks.inspect(paths.resolve(), workspace=root / "new")[0]
    assert hooks.run(["sync", "--workspace", str(root / "new")]) == 3
    monkeypatch.setenv("CODEX_THREAD_ID", "private-test-session")
    assert hooks.provider_hint() == "codex"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "another-session")
    assert hooks.provider_hint() == "unknown"


def test_unavailable_codex_does_not_skip_other_hosts(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root.parent / ".codex").mkdir()

    def unavailable(*_args: object) -> None:
        raise TimeoutError

    monkeypatch.setattr(codex, "listings", unavailable)
    assert hooks.run(add(root)) == 3
    assert invoke("antigravity", "SessionStart", root) == inbox.context(
        "SessionStart", True, "Arrived"
    )
    report, _ = hooks.inspect(paths.resolve())
    assert [r.code for r in report if r.state != "ok"] == ["hooks.codex"]


def test_four_registrations_for_a_thousand_roots(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = root.parent / ".codex"
    config.mkdir()
    target = next(
        p for p in hooks.destinations(paths.resolve()) if p.provider == "codex"
    )
    doc = hooks.policy(paths.resolve(), root, [], root / "reader.py", root / "gate.py")
    roots = [str(root / str(n)) for n in range(1000)]
    doc["roots"] = roots
    doc["native"] = {p: {"codex": {}} for p in roots}
    calls: list[str] = []
    original = hooks.entry

    def track(*args: Any) -> Any:
        calls.append("plan")
        return original(*args)

    def listing(_home: Path, workspaces: list[Path]) -> list[Obj]:
        calls.append("lookup")
        return [{"cwd": str(p), "hooks": []} for p in workspaces]

    monkeypatch.setattr(codex, "listings", listing)
    monkeypatch.setattr(hooks, "entry", track)
    ok, summary = hooks.codex_report(doc, config, target)
    assert not ok and "0/4000" in summary
    assert calls.count("lookup") == 1 and calls.count("plan") == 4
