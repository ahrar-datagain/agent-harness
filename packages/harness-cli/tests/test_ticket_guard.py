"""One private service fixture, three provider adapters, no live writes."""

import io
import json
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import hooks, ticket_hooks
from harness_core import inbox, paths
from harness_core.guard import codex
from harness_core.guard.ticket_tools import read_command, read_only
from harness_guardd import ticket_gate as gate
from harness_guardd.ticket_reader import stamp

type Obj = dict[str, Any]
PRIVATE = "fixture-only discussion"
CLIENT = """
import sys,json,os
from pathlib import Path
home=Path.home()
assert sys.argv[1:]==["mcp","--workspace","example"]
assert not os.getenv("T3CODE_THREAD_ID")
for line in sys.stdin:
    call=json.loads(line)
    if "id" not in call:continue
    answer={}
    if call["method"]=="tools/call":
        args=call["params"]["arguments"];name=call["params"]["name"]
        data=json.loads((home/"server").read_bytes())
        assert 'private-input' not in line
        with (home/"calls").open("a") as out:print(name,file=out)
        if name=="whoami":result=data["who"]
        elif name=="get_project":
            assert args["key"]=="EX"
            result=data["project"]
        elif name=="get_issue":
            assert args["key"] in ("EX-1","EX-2")
            result=data["row"]
        elif name=="find_issue_artifacts":
            assert args["key"]=="EX-1"
            assert args.get("url")=="https://example.org/plan/" or args.get("q")=="plan"
            result=data["targets"]
        elif name=="get_issue_investigation":
            assert args["key"]=="EX-1" and args["issue_version"]==4
            if "range_id" in args:
                assert args["metadata_only"] is True and args["range_version"]==2
            result=data[name]
        elif name=="list_milestones" or name=="list_delivery" and args.get("view")=="recent":
            assert args["project"]=="EX" and args["limit"]==50
            result=data[name]
        elif name in ("list_delivery","list_todos","list_deadline_reminders"):
            assert args["project"]=="EX" and args["limit"]==25
            if name=="list_deadline_reminders":
                assert "view" not in args and "mine" not in args
                result=data[name][args.get("cursor","first")]
            else:
                assert args["mine"] is True
                result=data[name]
        elif name=="search_issues":
            assert args["fields"]==[] and args["limit"]==200
            assert args["tql"].startswith('project = "EX" AND statusCategory != done AND ')
            assert "ORDER BY due ASC, key ASC" in args["tql"]
            assert "assignee.person = currentUser()" in args["tql"]
            assert "due IS EMPTY" in args["tql"]
            result=data["issues"][args.get("cursor","first")]
        elif name in ("get_issue_context", "list_issue_work"):
            assert args["key"]=="EX-1" and args["issue_version"]==data["row"]["version"]
            result=data[name][args.get("cursor","first")]
            if name=="get_issue_context":
                for which in ("feedback","history"):
                    if which+"_cursor" in args:
                        later=data[which][args[which+"_cursor"]]
                        result[which]=later["items"]
                        result[which+"_next"]=later["next"]
            if data.get("revoke"):
                data["row"]["context_summary"]["visibility_hash"]="access-changed"
                (home/"server").write_text(json.dumps(data))
        elif name in ("update_issue_context","update_issue_work"):
            assert args["key"]=="EX-1" and args["expected_version"]==data["row"]["version"]
            assert args["idempotency_key"]=="00000000-0000-4000-9000-000000000022"
            (home/"sent").write_text(json.dumps(args))
            data["row"]["version"]+=1
            (home/"server").write_text(json.dumps(data))
            if data.get("lose_reply"):sys.exit(1)
            result={"key":"EX-1","issue_version":data["row"]["version"],"changed":True}
            if name=="update_issue_work":
                result["ids"]=[x["id"] for x in args["items"]]
        elif name=="list_decisions":
            assert args["issue"]=="EX-1"
            result={"decisions":[{"id":"d","issue_key":"EX-1","state":"answered","question":"Which owner?","answer":"Revised owner","version":2}],"next":None}
            if data.get("race"):
                data["row"]["version"]+=1
                (home/"server").write_text(json.dumps(data))
        elif name=="list_issue_comments":
            assert args["key"]=="EX-1" and args["cursor"]=="older"
            result={"comments":[{"id":"old","body":"older comment"}],"next":None}
        else:raise AssertionError
        answer={"content":[{"type":"text","text":json.dumps(result)}]}
    print(json.dumps({"jsonrpc":"2.0","id":call["id"],"result":answer}),flush=True)
"""


def simulate(home: Path, **fields: Any) -> Obj:
    data: Obj = {
        "who": {
            "workspace": {"id": "ws", "subdomain": "example"},
            "person": {"id": "p"},
            "tickets": {
                "contract": "1",
                "features": ["issues", "projects", "decisions"],
            },
        },
        "project": {
            "key": "EX",
            "archived": False,
            "config_version": 1,
            "permissions": {"edit": True},
        },
        "row": {
            "project": "EX",
            "key": "EX-1",
            "version": 4,
            "status": "working",
            "status_category": "in_progress",
            "description": "first instruction",
            "priority": "high",
            "due": "2031-02-01",
            "due_at": "2031-02-01T22:00:00Z",
            "permissions": {"edit": True},
            "assignee": {"person": {"id": "p"}},
            "comments": {
                "items": [{"id": "new", "body": PRIVATE}],
                "next": "older",
                "total": 2,
            },
            "current_worker": {
                "conversation": {"kind": "t3", "thread_id": "private-thread"}
            },
        },
    }
    data["row"].update(fields)
    (home / "server").write_text(json.dumps(data))
    return data


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path.resolve()
    for key in list(os.environ):
        if key.startswith(("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-lead")
    root = home / "two words"
    for folder in (
        root / ".git",
        root / "lib/.git",
        home / ".claude",
        home / ".codex",
        home / ".t3/userdata/providers/antigravity/one/config",
    ):
        folder.mkdir(parents=True)
    (home / "client.py").write_text(CLIENT)
    p = home / "reader"
    p.write_text(
        "#!/bin/sh\nexec "
        + shlex.join([sys.executable, "-IB", str(home / "client.py")])
        + ' "$@"\n'
    )
    p.chmod(0o700)
    simulate(home)
    monkeypatch.chdir(root)

    def listing(path: Path, folders: list[Path]) -> list[Obj]:
        source = path / "hooks.json"
        groups = json.loads(source.read_text())["hooks"]
        return [
            {
                "cwd": str(folder),
                "hooks": [
                    {
                        "command": entry["hooks"][0]["command"],
                        "enabled": True,
                        "eventName": event[0].lower() + event[1:],
                        "source": "user",
                        "sourcePath": str(source),
                        "handlerType": "command",
                        "async": False,
                        "trustStatus": "trusted",
                        "matcher": entry.get("matcher"),
                    }
                    for event, rows in groups.items()
                    for entry in rows
                ],
            }
            for folder in folders
        ]

    monkeypatch.setattr(codex, "listings", listing)
    return root


def ticket_id(n: int) -> str:
    return f"00000000-0000-4000-9000-{n:012d}"


def delivery(home: Path) -> Obj:
    summary = {
        "issue_version": 3,
        "updated_at": "2030-01-03T08:20:00Z",
        "artifact_count": 2,
        "artifacts_visible": True,
        "visibility_hash": "visible",
    }
    work = {
        "todo_count": 1,
        "todo_done": 0,
        "criterion_count": 1,
        "criterion_met": 0,
        "missing_definition": False,
        "blocked_reasons": ["Review required"],
    }
    doc = simulate(home, work=work, context_summary=summary)
    doc["who"]["tickets"]["features"] += [
        "issues.context",
        "issues.artifacts",
        "issues.work",
    ]
    doc["who"]["can_call"] = [
        "get_issue_context",
        "update_issue_context",
        "list_issue_work",
        "get_issue",
        "get_project",
        "list_issue_comments",
        "list_decisions",
    ]
    base: Obj = {"key": "EX-1", "issue_version": 4}
    card = {
        "objective": "Verify the imported amounts",
        "in_progress": "Comparing rows",
        "next_action": "Check the rounded total",
        "issue_version": 3,
        "updated_at": summary["updated_at"],
        "source": {"id": "internal-source", "revision": 2},
    }
    first = {
        "id": ticket_id(2),
        "available": True,
        "site_id": ticket_id(3),
        "version_id": ticket_id(4),
        "purpose": "Approved example",
        "path": "report/index.html",
        "name": "Report",
        "newer_version": True,
        "open_url": "https://example.org/view/approved",
    }
    context = {
        **base,
        "context": card,
        "summary": summary,
        "history": [{"private": "history-private"}],
    }
    doc["get_issue_context"] = {
        "first": {**context, "artifacts": [first], "next": "later"},
        "later": {
            **context,
            "artifacts": [
                {
                    "id": ticket_id(5),
                    "available": False,
                    "name": "unavailable-private",
                    "open_url": "private-link",
                }
            ],
            "next": None,
        },
    }
    doc["list_issue_work"] = {
        "first": {
            **base,
            "work": work,
            "items": [
                {
                    "id": ticket_id(6),
                    "kind": "criterion",
                    "position": 1,
                    "title": "Correct total",
                    "state": "open",
                    "human_required": True,
                    "conversation": {"thread_id": "private-thread"},
                }
            ],
            "next": "second",
        },
        "second": {
            **base,
            "work": work,
            "items": [
                {
                    "id": ticket_id(7),
                    "kind": "todo",
                    "position": 1,
                    "title": "Check invoice",
                    "state": "in_progress",
                }
            ],
            "next": None,
        },
    }
    (home / "server").write_text(json.dumps(doc))
    return doc


def test_read_context_and_each_page_without_retaining_private_details(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    register(project)
    home = project.parent
    delivery(home)
    capsys.readouterr()
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    out = capsys.readouterr().out
    for yes in (
        "Check the rounded total",
        "Check invoice",
        "Correct total",
        "Approved example",
        "https://example.org/view/approved",
        '"newer_version": true',
        '"available": false',
        '"human_required": true',
    ):
        assert yes in out
    for no in (
        "internal-source",
        "private-thread",
        "history-private",
        "unavailable-private",
        "private-link",
    ):
        assert no not in out
    assert (home / "calls").read_text().splitlines().count("get_issue_context") == 2
    slot = gate.session(paths.resolve())
    assert all(
        v not in slot.read_text()
        for v in (
            "Check invoice",
            "Approved example",
            "rounded total",
            "https://",
            "visible",
        )
    )
    before = (home / "calls").read_text()
    assert not run("codex", project, "apply_patch")
    assert (home / "calls").read_text()[len(before) :].splitlines() == [
        "whoami",
        "get_project",
        "get_issue",
    ]


@pytest.mark.parametrize(
    "reason",
    [
        "version",
        "scope",
        "revoked",
    ],
)
def test_changed_or_partial_delivery_cannot_authorize(
    project: Path, reason: str
) -> None:
    register(project)
    home = project.parent
    data = delivery(home)
    last = data["get_issue_context"]["later"]
    if reason == "version":
        last["issue_version"] = 3
    if reason == "scope":
        last["key"] = "EX-9"
    if reason == "revoked":
        data["revoke"] = True
    if reason == "short":
        last["artifacts"] = []
    if reason == "duplicate":
        last["artifacts"][0]["id"] = ticket_id(2)
    if reason == "loop":
        last["next"] = "later"
    if reason == "work_count":
        data["list_issue_work"]["second"]["items"] = []
    if reason == "link":
        data["get_issue_context"]["first"]["artifacts"][0]["open_url"] = (
            "https://example.org/?token=test"
        )
    if reason == "hidden":
        data["row"]["context_summary"]["artifacts_visible"] = False
    if reason == "omitted":
        del data["row"]["context_summary"]
    if reason == "capability":
        data["who"]["can_call"].remove("list_issue_work")
    if reason == "partial_rollout":
        data["who"]["tickets"]["features"].remove("issues.work")
    if reason == "unknown":
        data["list_issue_work"]["second"]["items"][0]["kind"] = "unexpected"
    (home / "server").write_text(json.dumps(data))
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 3
    assert run("codex", project, "apply_patch") == inbox.deny(False, gate.MISSING)


def test_handoff_requires_a_current_ticket_and_leaves_prior_read_stale(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    register(project)
    home = project.parent
    delivery(home)
    capsys.readouterr()
    payload = {
        "context": {"next_action": "Review the results"},
        "artifacts": [
            {
                "id": ticket_id(2),
                "site_id": ticket_id(3),
                "version_id": ticket_id(4),
                "path": "report/index.html",
                "purpose": "Approved example",
            }
        ],
    }
    args = ["tk", "handoff", "EX-1", "--version", "4", "--request-id", ticket_id(22)]

    def send() -> int:
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        return harness_cli.main(args)

    assert send() == 3 and not (home / "sent").exists()
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    capsys.readouterr()
    assert send() == 0
    sent = json.loads((home / "sent").read_bytes())
    agent = sent.pop("agent")
    assert (
        agent["provider"] == "t3"
        and agent["session"].startswith("t3:")
        and len(agent["session"]) == 35
    )
    assert "fixture-lead" not in str(agent)
    assert sent == dict(
        payload, key="EX-1", expected_version=4, idempotency_key=ticket_id(22)
    )
    assert "Review the results" not in capsys.readouterr().out
    assert "changed since v4" in str(run("antigravity", project, "write_file"))
    assert send() == 3
    assert (home / "calls").read_text().splitlines().count("update_issue_context") == 1


@pytest.mark.parametrize(
    "body",
    [
        {"context": {"conversation": "private-input"}},
        {"context": {"update": "https://example.org/?sig=private-input"}},
        {"context": {"next_owner": "not-an-id"}},
    ],
)
def test_unapproved_or_ambiguous_handoffs_stay_local(
    project: Path,
    body: Obj,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register(project)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(body)))
    assert harness_cli.main(["tk", "handoff", "EX-1", "--version", "4"]) in (2, 3)
    assert not (project.parent / "calls").exists()
    assert "private-input" not in str(capsys.readouterr())


def test_unknown_write_is_not_replayed_after_a_newer_issue_version(
    project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = project.parent
    data = delivery(home)
    data["lose_reply"] = True
    (home / "server").write_text(json.dumps(data))
    args = [
        "tk",
        "handoff",
        "EX-1",
        "--version",
        "4",
        "--request-id",
        ticket_id(22),
        "--tenant",
        "example",
        "--mcp-client",
        str(home / "reader"),
    ]
    payload = {
        "feedback": [
            {
                "artifact_id": ticket_id(2),
                "version_id": ticket_id(4),
                "kind": "finding",
                "body": "Recheck totals",
            }
        ]
    }
    for _attempt in range(2):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert harness_cli.main(args) == 3
        out = capsys.readouterr()
        assert "Recheck totals" not in str(out) and ticket_id(22) in out.err
    assert (home / "calls").read_text().splitlines().count("update_issue_context") == 1
    sent = json.loads((home / "sent").read_bytes())
    assert sent["feedback"][0]["id"] and sent["feedback"][0]["version_id"] == ticket_id(
        4
    )
    assert "fixture-lead" not in str(sent)
    assert not gate.session(paths.resolve()).exists()


@pytest.mark.parametrize(
    "reason",
    [
        "cycle",
        "same",
    ],
)
def test_progress_rejects_bad_input_without_contact(
    project: Path, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(project)
    a: Obj = {"ref": "first", "revision": 2, "title": "QA", "state": "in_progress"}
    b: Obj = {
        "ref": "second",
        "parent_ref": "first",
        "revision": 1,
        "title": "Review",
        "state": "open",
    }
    if reason == "cycle":
        a["parent_ref"] = "second"
    if reason == "same":
        b["parent_ref"] = "second"
    if reason == "repeat":
        b["ref"] = "first"
    if reason == "approval":
        a["review"] = "approve"
    if reason == "met":
        b["state"] = "met"
    if reason == "owner":
        b["owner"] = "other"
    if reason == "omit":
        del b["revision"]
    if reason == "missing_reason":
        b["state"] = "blocked"
    if reason == "raw_target":
        a["conversation"] = {"thread_id": "private-thread"}
    if reason == "bool_revision":
        a["revision"] = True
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"items": [a, b]})))
    assert harness_cli.main(["tk", "progress", "EX-1", "--version", "4"]) == 2
    assert not (project.parent / "calls").exists()


def register(root: Path) -> list[str]:
    args = [
        "hooks",
        "ticket",
        "add",
        "--project",
        "EX",
        "--tenant",
        "example",
        "--workspace",
        str(root),
        "--include-root",
        str(root / "lib"),
        "--allow-status",
        "working",
        "--mcp-client",
        str(root.parent / "reader"),
    ]
    doc = ticket_hooks.plan(
        paths.resolve(),
        root,
        [root / "lib"],
        "EX",
        "example",
        ["working"],
        root.parent / "reader",
    )
    assert harness_cli.main([*args, "--apply-sha256", stamp(doc)]) == 0
    return args


def run(provider: str, folder: Path, name: str, **fields: Any) -> Obj:
    target = next(
        p for p in hooks.destinations(paths.resolve()) if p.provider == provider
    )
    data = json.loads(target.path.read_bytes())
    acp = provider == "antigravity"
    group = (
        next(
            k
            for k in data
            if k.startswith(ticket_hooks.MARKER) and "PreToolUse" in data[k]
        )
        if acp
        else "hooks"
    )
    handler = next(
        g["hooks"][0]
        for g in data[group]["PreToolUse"]
        if ticket_hooks.MARKER in str(g)
    )
    event: Obj = {"cwd": str(folder)}
    if acp:
        event.update(
            hookEventName="PreToolUse", toolCall={"name": name, "args": fields}
        )
    else:
        event.update(hook_event_name="PreToolUse", tool_name=name, tool_input=fields)
    with subprocess.Popen(
        ["/bin/sh", "-c", handler["command"]],
        env=dict(os.environ),
        cwd=folder,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            out, err = proc.communicate(json.dumps(event).encode(), timeout=24)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    assert proc.returncode == 0 and not err
    assert all(
        value.encode() not in out
        for value in (PRIVATE, "fixture-lead", "private-thread", "private-input")
    )
    return json.loads(out)


@pytest.mark.parametrize(
    "change",
    [
        {"assignee": None},
        {"assignee": {"person": {"id": "other"}}},
    ],
)
def test_ineligible_ticket_cannot_arm_editing(project: Path, change: Obj) -> None:
    register(project)
    simulate(project.parent, **change)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 3
    assert "refresh" in str(run("codex", project, "apply_patch"))


def test_registration_repair_and_removal(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setting = project.parent / ".claude/settings.json"
    original = b'{ "model":"kept" }\n'
    setting.write_bytes(original)
    args = register(project)
    installed = setting.read_bytes()
    assert harness_cli.main([*args, "--apply-sha256", "1" * 64]) == 3
    command = ["hooks", "ticket"]
    assert harness_cli.main([*command, "status", "--json"]) == 0
    setting.write_bytes(original)
    assert (
        harness_cli.main([*command, "status"]) == 3 and setting.read_bytes() == original
    )
    assert (
        harness_cli.main([*command, "sync"]) == 0 and setting.read_bytes() == installed
    )

    def unavailable(*_: Any) -> None:
        raise TimeoutError

    monkeypatch.setattr(codex, "listings", unavailable)
    assert harness_cli.main([*command, "status"]) == 3
    assert (
        harness_cli.main([*command, "remove", "--workspace", str(project), "--apply"])
        == 0
    )
    assert setting.read_bytes() == original
    assert not list((paths.resolve().config / gate.FEATURE).glob("*.json"))


@pytest.mark.parametrize(
    "cmd",
    [
        "cat file.txt",
        "git status --short",
        "rg -n term . | head -8",
        "timeout -k 2 10 git diff",
        "harness tk current",
        "harness tk refresh EX-1",
        "uv run --no-sync harness tk refresh EX-1",
        "kubectl logs -n demo service",
    ],
)
def test_inspection_stays_open(cmd: str) -> None:
    assert read_command(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "true > file",
        "cat a && rm b",
        "git add -- file",
        "git diff --output=x",
        "rg --pre tool x",
        "python3 update.py",
        "git checkout -- file",
        "sed -i s/a/b/ text",
        "unknown --save",
        "harness tk edit EX-1",
        "harness tk refresh EX-1; touch x",
        "curl -X POST example.org",
    ],
)
def test_writes_need_a_receipt(cmd: str) -> None:
    assert not read_command(cmd)


def test_native_writes_and_batched_calls() -> None:
    assert not read_only("apply_patch", {"command": "*** Begin Patch"})
    assert not read_only("mcp__mail__send", {})
    assert not read_only("Write", {"file_path": "demo"})
    assert read_only("write_stdin", {"chars": ""})
    assert not read_only("write_stdin", {"chars": "do the next operation"})


def test_out_of_order_results_and_duplicate_ids(project: Path) -> None:
    mock = project.parent / "client.py"
    source = (
        mock.read_text()
        .replace("for line in sys.stdin:", "waiting=None\nfor line in sys.stdin:")
        .replace(
            '    print(json.dumps({"jsonrpc":"2.0","id":call["id"],"result":answer}),flush=True)',
            """    frame=json.dumps({"jsonrpc":"2.0","id":call["id"],"result":answer})
    if call["params"].get("name")=="get_project":
        waiting=frame
        continue
    print(frame,flush=True)
    if waiting:
        print(waiting,flush=True)
        waiting=None""",
        )
    )
    mock.write_text(source)
    register(project)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    assert not run("codex", project, "apply_patch")
    mock.write_text(
        source.replace("print(waiting,flush=True)", "print(frame,flush=True)")
    )
    assert run("codex", project, "apply_patch") == inbox.deny(False, gate.UNAVAILABLE)


def test_wrong_key_never_leaves_previous_selection_active(project: Path) -> None:
    register(project)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    assert harness_cli.main(["tk", "refresh", "OTHER-2"]) == 3
    assert run("codex", project, "apply_patch") == inbox.deny(False, gate.MISSING)


def test_start_survives_resume_and_another_enrolled_workspace(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    register(project)
    other = project.parent / "unrelated"
    (other / "lib/.git").mkdir(parents=True)
    (other / ".git").mkdir()
    register(other)
    cfg = paths.resolve()
    first = gate.locate(cfg, project)
    second = gate.locate(cfg, other)

    def event(doc: Obj, directory: Path, kind: str) -> str | None:
        payload: Obj = {
            "cwd": str(directory),
            "hook_event_name": kind,
            "tool_name": "Edit",
            "tool_input": {"file_path": str(other / "lib/module.py")},
        }
        return gate.decide(payload, doc, cfg, False, time.monotonic() + 15)

    assert event(first, project, "SessionStart") == gate.MISSING
    assert event(second, other, "SessionStart") is None
    assert event(first, other, "PreToolUse") == gate.MISSING
    monkeypatch.chdir(other)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    before = gate.session(cfg)
    assert json.loads(before.read_text())["origin"] == gate.origin(first)
    calls = project.parent / "calls"
    calls.write_text("")
    assert event(second, other, "SessionStart") is None
    assert event(second, other, "PreToolUse") is None and not calls.read_text()
    assert event(first, other, "PreToolUse") is None
    assert len(calls.read_text().splitlines()) == 3
    simulate(project.parent, version=5)
    assert "changed since v4" in str(event(first, other, "PreToolUse"))
    assert harness_cli.main(["tk", "refresh", "--workspace", str(other), "EX-1"]) == 0
    assert json.loads(before.read_text())["origin"] == gate.origin(second)
    assert event(first, project, "PreToolUse") is None
    assert event(second, project, "PreToolUse") is None
