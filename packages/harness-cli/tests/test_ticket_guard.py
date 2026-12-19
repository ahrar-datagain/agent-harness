"""One private service fixture, three provider adapters, no live writes."""

import io
import json
import os
import shlex
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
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


def test_brief_is_available_to_a_reader_and_never_arms_a_hook(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    register(project)
    home = project.parent
    data = delivery(home)
    data["project"]["permissions"]["edit"] = False
    data["row"]["permissions"]["edit"] = False
    data["row"]["assignee"] = None
    (home / "server").write_text(json.dumps(data))
    capsys.readouterr()
    assert harness_cli.main(["tk", "brief", "EX-1"]) == 0
    out = capsys.readouterr().out
    assert "Check the rounded total" in out and "Approved example" in out
    assert "older comment" not in out and '"more"' in out
    assert "private-thread" not in out
    assert "get_issue_context" in (home / "calls").read_text()
    assert "refresh" in str(run("claude", project, "Edit"))
    assert harness_cli.main(["tk", "brief", "EX-1", "--full"]) == 0
    assert "older comment" in capsys.readouterr().out
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 3
    assert read_command("harness tk brief EX-1")
    assert not read_command(
        "harness tk brief EX-1 --mcp-client /tmp/program --tenant example"
    )
    assert read_only("mcp__test__get_issue_context", {}) and read_only(
        "mcp__test__list_issue_work", {}
    )
    assert not read_only("mcp__test__update_issue_context", {})
    assert not read_command("harness tk handoff EX-1 --version 4")


@pytest.mark.parametrize(
    "reason",
    [
        "version",
        "scope",
        "revoked",
        "short",
        "duplicate",
        "loop",
        "work_count",
        "link",
        "hidden",
        "omitted",
        "capability",
        "partial_rollout",
        "unknown",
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


def test_feedback_and_history_keep_independent_positions(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    register(project)
    home = project.parent
    data = delivery(home)
    note = {
        "id": ticket_id(91),
        "artifact_id": ticket_id(2),
        "version_id": ticket_id(4),
        "kind": "comment",
        "body": "Not a decision",
        "current": True,
        "private": "private-thread",
    }
    first = data["get_issue_context"]["first"]
    first.update(
        feedback=[note],
        feedback_next="feedback-2",
        history=[{"issue_version": 4, "context": None}],
        history_next="history-2",
    )
    data["feedback"] = {
        "feedback-2": {
            "items": [
                dict(
                    note,
                    id=ticket_id(92),
                    kind="finding",
                    body="Check the original row",
                    current=False,
                    version_id=ticket_id(56),
                )
            ],
            "next": "feedback-3",
        },
        "feedback-3": {
            "items": [
                dict(
                    note,
                    id=ticket_id(93),
                    kind="instruction",
                    body="Review the example",
                )
            ],
            "next": None,
        },
    }
    data["history"] = {
        "history-2": {
            "items": [
                {
                    "issue_version": 3,
                    "context": {
                        "objective": "Previous handoff",
                        "source": "internal-source",
                    },
                }
            ],
            "next": None,
        }
    }
    (home / "server").write_text(json.dumps(data))
    capsys.readouterr()
    assert harness_cli.main(["tk", "brief", "EX-1", "--history", "--full"]) == 0
    out = capsys.readouterr().out
    rows = [json.loads(line) for line in out.splitlines()]
    assert len([r for r in rows if "artifact" in r]) == 2
    assert [r["feedback"]["kind"] for r in rows if "feedback" in r] == [
        "comment",
        "finding",
        "instruction",
    ]
    assert [
        r["previous_change"]["issue_version"] for r in rows if "previous_change" in r
    ] == [4, 3]
    assert (
        "Previous handoff" in out
        and "internal-source" not in out
        and "private-thread" not in out
    )
    assert (home / "calls").read_text().splitlines().count("get_issue_context") == 3
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    assert "Previous handoff" not in capsys.readouterr().out


def test_artifact_picker_is_read_only_scoped_and_omits_service_extras(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    register(project)
    home = project.parent
    data = delivery(home)
    data["who"]["can_call"].append("find_issue_artifacts")
    data["targets"] = {
        "targets": [
            {
                "site_id": ticket_id(3),
                "version_id": ticket_id(4),
                "path": "report/index.html",
                "visibility": "private",
                "opaque": "private-link",
            }
        ],
        "next": None,
    }
    (home / "server").write_text(json.dumps(data))
    capsys.readouterr()
    assert harness_cli.main(["tk", "artifacts", "EX-1", "--query", "plan"]) == 0
    a = capsys.readouterr().out
    assert ticket_id(4) in a and "private-link" not in a
    monkeypatch.setattr(sys, "stdin", io.StringIO("https://example.org/plan/"))
    assert harness_cli.main(["tk", "artifacts", "EX-1", "--link"]) == 0
    assert capsys.readouterr().out == a
    monkeypatch.setattr(
        sys, "stdin", io.StringIO("https://example.org/plan/?token=private-input")
    )
    assert harness_cli.main(["tk", "artifacts", "EX-1", "--link"]) == 2
    assert "private-input" not in str(capsys.readouterr())
    assert (home / "calls").read_text().splitlines().count("find_issue_artifacts") == 2
    assert not (home / "sent").exists()
    assert not read_command("harness tk artifacts EX-1 --mcp-client=/tmp/bad")
    assert read_only("mcp__test__find_issue_artifacts", {})


@pytest.mark.parametrize(
    "body",
    [
        {"context": {"conversation": "private-input"}},
        {"context": {"update": "https://example.org/?sig=private-input"}},
        {"context": {"next_owner": "not-an-id"}},
        {
            "artifacts": [
                {
                    "site_id": ticket_id(3),
                    "version_id": ticket_id(4),
                    "path": "../other",
                    "purpose": "private-input",
                }
            ]
        },
        {
            "artifacts": [
                {"id": ticket_id(2), "remove": True, "purpose": "private-input"}
            ]
        },
        {"artifacts": [{"id": ticket_id(2), "remove": True}] * 2},
        {
            "feedback": [
                {
                    "version_id": ticket_id(9),
                    "artifact_id": ticket_id(2),
                    "kind": "instruction",
                    "body": "private-input",
                }
            ]
        },
        {
            "feedback": [{"id": ticket_id(9), "action": "recheck"}],
            "artifacts": [{"id": ticket_id(2), "remove": True}],
        },
        {"feedback": [{"action": "resolve"}]},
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


def test_legacy_and_read_only_session_can_see_a_brief_without_approval(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = project.parent
    args = ["--tenant", "example", "--mcp-client", str(home / "reader")]
    assert harness_cli.main(["tk", "brief", "EX-1", *args]) == 0
    out = capsys.readouterr().out
    assert (
        "feature_unavailable" in out and PRIVATE in out and "private-thread" not in out
    )
    assert (
        harness_cli.main(
            ["tk", "brief", "EX-1", "--full", "--zone", "Asia/Kolkata", *args]
        )
        == 0
    )
    details = capsys.readouterr().out
    assert "feature_unavailable" in details and "2031-02-02T03:30:00+05:30" in details
    assert read_command("harness tk brief EX-1 --zone Asia/Kolkata")
    assert not gate.session(paths.resolve()).exists()
    assert (
        harness_cli.main(
            [
                "tk",
                "brief",
                "EX-1",
                "--tenant",
                "elsewhere",
                "--mcp-client",
                str(home / "reader"),
            ]
        )
        == 3
    )
    assert "get_issue_context" not in (home / "calls").read_text()


@pytest.mark.parametrize(
    "provider,tool",
    [("codex", "apply_patch"), ("claude", "Edit"), ("antigravity", "write_file")],
)
def test_provider_deadline_notice_never_overrides_another_check(
    project: Path, provider: str, tool: str, capsys: pytest.CaptureFixture[str]
) -> None:
    register(project)
    home = project.parent
    simulate(home, due_at="2025-03-10T00:01:00Z", due="2025-03-10")
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    assert '"state": "overdue"' in capsys.readouterr().out
    calls = (home / "calls").read_text().splitlines()
    result = run(provider, project, tool)
    assert (
        "Overdue" in str(result)
        and "deny" not in str(result)
        and "permissionDecision" not in str(result)
    )
    assert ("injectSteps" in result) == (provider == "antigravity")
    assert (home / "calls").read_text().splitlines()[len(calls) :] == [
        "whoami",
        "get_project",
        "get_issue",
    ]
    assert not run(provider, project, tool)
    simulate(home, version=5, due_at=None, due=None)
    assert "changed since v4" in str(run(provider, project, tool))
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    assert "No deadline" in str(run(provider, project, tool))
    assert not run(provider, project, tool)
    simulate(home, version=6, assignee=None)
    assert "deny" in str(run(provider, project, tool))


def test_deadlines_in_one_workspace_across_pages(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = project.parent
    data = simulate(home)
    data["who"]["tickets"]["features"].append("tql")
    row = {
        "project": "EX",
        "status_category": "todo",
        "status": "backlog",
        "version": 2,
    }
    data["issues"] = {
        "first": {
            "issues": [
                dict(row, key="EX-1", due_at="2025-03-16T18:35:00Z", due="2025-03-16")
            ],
            "next": "page2",
        },
        "page2": {"issues": [dict(row, key="EX-2", due=None)], "next": None},
    }
    (home / "server").write_text(json.dumps(data))
    args = [
        "tk",
        "deadlines",
        "EX",
        "--tenant",
        "example",
        "--mcp-client",
        str(home / "reader"),
        "--mine",
        "--zone",
        "Asia/Kolkata",
        "--include-unscheduled",
    ]
    assert harness_cli.main(args) == 0
    out = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert out[0]["deadline"]["display"] == "2025-03-17T00:05:00+05:30"
    assert out[-1]["counts"] == {"overdue": 1, "unscheduled": 1}
    assert (home / "calls").read_text().splitlines() == [
        "whoami",
        "search_issues",
        "search_issues",
    ]
    assert not gate.session(paths.resolve()).exists()
    data["issues"]["page2"] = {
        "issues": [dict(row, key="EX-2", project="OTHER", due=None)],
        "next": None,
    }
    (home / "server").write_text(json.dumps(data))
    assert harness_cli.main(args) == 3
    assert "EX-2" not in capsys.readouterr().out
    assert read_command("harness tk deadlines EX --mine")


def test_configured_warning_windows_are_bound_to_plan_and_deduplicated(
    project: Path,
) -> None:
    home = project.parent
    cfg = paths.resolve()
    settings = ticket_hooks.plan(
        cfg, project, [], "EX", "example", ["working"], home / "reader", [120, 15, 120]
    )
    assert settings["warning_minutes"] == [15, 120]
    with pytest.raises(ValueError):
        ticket_hooks.plan(
            cfg, project, [], "EX", "example", ["working"], home / "reader", [-1]
        )
    slot = gate.session(cfg)
    cfg.ensure_state_dir(slot.parent)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    saved = {
        "scope": "scope",
        "key": "EX-1",
        "due_instant": (now + timedelta(hours=2)).isoformat(),
    }
    slot.write_text(json.dumps(saved))
    for minutes, expected in [
        (-1, None),
        (0, "Due at"),
        (1, None),
        (105, "Due at"),
        (106, None),
        (120, None),
        (121, "Overdue"),
        (122, None),
    ]:
        shown = gate.notice(slot, saved, settings, now + timedelta(minutes=minutes))
        assert expected in shown if expected and shown else shown == expected
    assert slot.read_text() == json.dumps(saved)
    assert all(
        value not in slot.with_suffix(".notice").read_text()
        for value in ["EX-1", "scope", "2026"]
    )


def test_teams_and_personal_deadline_inboxes_are_distinct(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = project.parent
    data = simulate(home)
    start = [
        "tk",
        "inbox",
        "EX",
        "--tenant",
        "example",
        "--mcp-client",
        str(home / "reader"),
    ]
    assert harness_cli.main(start) == 3
    assert "feature_unavailable" in capsys.readouterr().err
    data["who"]["tickets"]["features"] += ["deadlines", "delivery"]
    data["who"]["can_call"] = ["list_delivery", "list_todos", "list_deadline_reminders"]
    row: Obj = {
        "key": "EX-1",
        "project": "EX",
        "agent": {"name": "QA", "model": "standard", "session": "internal-source"},
        "title": "Verify the totals",
        "hidden": "private-thread",
    }
    data["list_delivery"] = {
        "issues": [dict(row, stale=True, needs_input=True)],
        "next": None,
        "view": "attention",
    }
    data["list_todos"] = {
        "todos": [dict(row, issue_version=4, blocked_reason="Waiting for QA")],
        "next": None,
        "view": "blocked",
    }
    data["list_deadline_reminders"] = {
        "first": {"reminders": [], "next": "newer"},
        "newer": {
            "reminders": [dict(row, key=None, kind="milestone", reason="escalation")],
            "next": None,
        },
    }
    (home / "server").write_text(json.dumps(data))
    for opts, term in [
        (["--mine"], "needs_input"),
        (["--kind", "todos", "--mine", "--view", "blocked"], "Waiting for QA"),
        (["--kind", "reminders"], "newer"),
        (["--kind", "reminders", "--cursor", "newer"], "escalation"),
    ]:
        assert harness_cli.main([*start, *opts]) == 0
        out = capsys.readouterr().out
        assert (
            term in out and "private-thread" not in out and "internal-source" not in out
        )
    assert harness_cli.main([*start, "--kind", "todos", "--view", "attention"]) == 2
    assert harness_cli.main([*start, "--kind", "reminders", "--mine"]) == 2
    row["project"] = "XX"
    (home / "server").write_text(
        json.dumps(
            data
            | {"list_delivery": {"issues": [row], "next": None, "view": "attention"}}
        )
    )
    assert harness_cli.main([*start, "--mine"]) == 3
    assert "Verify the totals" not in str(capsys.readouterr())
    assert read_command("harness tk inbox EX --mine")
    assert not read_command("harness tk inbox EX --mcp-client=/tmp/program")
    assert not gate.session(paths.resolve()).exists()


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


def test_start_rechecks_due_work_and_hides_a_revoked_ticket(project: Path) -> None:
    import time

    register(project)
    home = project.parent
    doc = delivery(home)
    doc["list_issue_work"]["second"]["items"][0]["due"] = "2025-03-16T18:35:00Z"
    (home / "server").write_text(json.dumps(doc))
    cfg = paths.resolve()
    policy = gate.locate(cfg, project)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    event = {"hook_event_name": "SessionStart", "cwd": str(project)}
    warnings: list[str] = []
    assert (
        gate.decide(event, policy, cfg, False, time.monotonic() + 15, warnings) is None
    )
    assert (
        len(warnings) == 1
        and "unfinished to-do" in warnings[0]
        and "Check invoice" not in warnings[0]
    )
    assert not run("codex", project, "apply_patch")
    doc["row"]["version"] = 5
    doc["row"]["assignee"] = None
    (home / "server").write_text(json.dumps(doc))
    warnings.clear()
    assert "changed" in str(
        gate.decide(event, policy, cfg, False, time.monotonic() + 15, warnings)
    )
    assert not warnings
    assert "deny" in str(run("codex", project, "apply_patch"))


def test_progress_is_one_parent_and_child_batch_and_never_approves_outcomes(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = project.parent
    data = delivery(home)
    data["who"]["tickets"]["features"].append("issues.work.sync")
    data["who"]["can_call"].append("update_issue_work")
    (home / "server").write_text(json.dumps(data))
    steps = [
        {
            "ref": "local-lead-ref",
            "revision": 2,
            "title": "Verify the batch",
            "state": "in_progress",
        },
        {
            "ref": "local-child-ref",
            "parent_ref": "local-lead-ref",
            "revision": 1,
            "title": "Check rounding",
            "state": "blocked",
            "blocked_reason": "Waiting for QA",
            "due": "2031-02-01",
        },
    ]
    args = [
        "tk",
        "progress",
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
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"items": steps})))
    assert harness_cli.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    wire = json.loads((home / "sent").read_bytes())
    first, last = wire["items"]
    assert out["ids"] == [first["id"], last["id"]]
    assert out["issue_version"] == 5
    assert last["source"]["parent_id"] == first["source"]["id"]
    assert all(r["kind"] == "todo" for r in wire["items"])
    assert "local-lead-ref" not in str(wire) and "local-child-ref" not in str(wire)
    assert (home / "calls").read_text().splitlines().count("update_issue_work") == 1
    assert not read_command("harness tk progress EX-1 --version 5")
    assert not read_only("mcp__test__update_issue_work", {})


@pytest.mark.parametrize(
    "reason",
    [
        "cycle",
        "same",
        "repeat",
        "approval",
        "met",
        "owner",
        "omit",
        "missing_reason",
        "raw_target",
        "bool_revision",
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
    "provider,tool",
    [("codex", "apply_patch"), ("claude", "Edit"), ("antigravity", "write_file")],
)
def test_refresh_is_explicit_and_per_agent(
    project: Path,
    provider: str,
    tool: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register(project)
    home = project.parent

    def check() -> Obj:
        return run(provider, project / "lib", tool, content="private-input")

    assert check() == inbox.deny(provider == "antigravity", gate.MISSING)
    assert not (home / "calls").exists()
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    read = capsys.readouterr().out
    assert "private-thread" not in read
    for field in (
        PRIVATE,
        "older comment",
        "Revised owner",
        "first instruction",
        "2031-02-01T22:00:00Z",
    ):
        assert field in read
    assert not check()
    config = paths.resolve()
    slot = gate.session(config)
    saved = slot.read_text()
    assert (
        PRIVATE not in saved
        and "first instruction" not in saved
        and "private-thread" not in saved
    )
    assert not slot.stat().st_mode & 0o077
    simulate(home, version=5, description="corrected recipient")
    assert "changed since v4" in str(check())
    assert harness_cli.main(["tk", "current"]) == 0
    assert "changed since v4" in str(check())
    assert harness_cli.main(["tk", "refresh"]) == 0
    assert "corrected recipient" in capsys.readouterr().out and not check()
    monkeypatch.setenv("T3CODE_THREAD_ID", "another-agent")
    assert check() == inbox.deny(provider == "antigravity", gate.MISSING)
    assert run(provider, home, "Edit") == inbox.deny(
        provider == "antigravity", gate.MISSING
    )
    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-lead")
    monkeypatch.setenv("CODEX_SUBAGENT_ID", "child")
    assert check() == inbox.deny(provider == "antigravity", gate.MISSING)


@pytest.mark.parametrize(
    "change",
    [
        {"assignee": None},
        {"assignee": {"person": {"id": "other"}}},
        {"permissions": {"edit": False}},
        {"status": "blocked"},
        {"status_category": "done"},
        {"key": "EX-2"},
        {"project": "XX"},
    ],
)
def test_ineligible_ticket_cannot_arm_editing(project: Path, change: Obj) -> None:
    register(project)
    simulate(project.parent, **change)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 3
    assert "refresh" in str(run("codex", project, "apply_patch"))


def test_private_status_and_unavailable_service(project: Path) -> None:
    args = register(project)
    assert harness_cli.main(args) == 0
    assert harness_cli.main(["tk", "refresh", "XX-1"]) == 3
    assert harness_cli.main(["tk", "refresh", "EX-LOCAL-" + "1" * 32 + "-1"]) == 3
    assert not (project.parent / "calls").exists()
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    (project.parent / "server").unlink()
    assert run("codex", project, "Bash", command="git commit -m x") == inbox.deny(
        False, gate.UNAVAILABLE
    )
    assert run("codex", project, "mcp__api__assign_case") == inbox.deny(
        False, gate.UNAVAILABLE
    )
    assert not run("codex", project, "Bash", command="harness tk refresh EX-1")
    assert not run("claude", project, "Read", file_path="sample.py")
    assert not run(
        "antigravity", project, "run_command", CommandLine="git status --short"
    )
    assert not run("codex", project, "mcp__api__get_issue")
    assert harness_cli.main(["tk", "refresh"]) == 3
    simulate(project.parent)
    assert "refresh" in str(run("codex", project, "apply_patch"))


def test_change_during_refresh_and_access_drift(project: Path) -> None:
    register(project)
    home = project.parent
    data = simulate(home)
    data["race"] = True
    (home / "server").write_text(json.dumps(data))
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 3
    assert "refresh" in str(run("claude", project, "Edit"))
    simulate(home)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    data = simulate(home, description="new visibility")
    assert "changed" in str(run("claude", project, "Edit"))
    data["who"]["person"]["id"] = "other"
    (home / "server").write_text(json.dumps(data))
    assert "account" in str(run("codex", project, "apply_patch"))
    data["who"]["workspace"]["subdomain"] = "different"
    (home / "server").write_text(json.dumps(data))
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 3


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


def test_one_ticket_follows_the_starting_agent_across_projects(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(project)
    other = project.parent / "other"
    (other / ".git").mkdir(parents=True)
    file = other / "message.py"
    assert not run("claude", other, "Write", file_path=str(project / "file"))
    assert run(
        "codex", project, "apply_patch", command=f"*** Update File: {file}\n"
    ) == inbox.deny(False, gate.MISSING)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    assert not run(
        "codex", project, "apply_patch", command=f"*** Update File: {file}\n"
    )
    assert not run("codex", project, "Bash", workdir=str(other), command="make install")
    assert not run("claude", other, "Edit", file_path=str(file))
    simulate(project.parent, version=5)
    assert "changed since v4" in str(
        run("antigravity", other, "write_file", Path=str(file))
    )
    monkeypatch.chdir(other)
    assert harness_cli.main(["tk", "refresh"]) == 0
    assert not run("claude", other, "Edit", file_path=str(file))
    monkeypatch.setenv("T3CODE_THREAD_ID", "unrelated")
    assert not run("claude", other, "Edit", file_path=str(file))


def test_child_refresh_does_not_replace_the_parent(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(project)
    cfg = paths.resolve()
    doc = gate.locate(cfg, project)
    monkeypatch.setenv("CODEX_THREAD_ID", "parent")
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    parent = gate.session(cfg)
    before = parent.read_bytes()
    monkeypatch.setenv("CODEX_THREAD_ID", "native-child")
    assert gate.session(cfg) != parent
    assert run("codex", project, "apply_patch") == inbox.deny(False, gate.MISSING)
    assert harness_cli.main(["tk", "refresh", "EX-2"]) == 3
    assert parent.read_bytes() == before
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "native-acp")
    event: Obj = {
        "cwd": str(project),
        "hookEventName": "PreToolUse",
        "rootConversationId": "parent",
        "conversationId": "native-acp",
        "toolCall": {"name": "write_file", "args": {"Path": "test"}},
    }
    assert gate.decide(event, doc, cfg, True, 0.0) == gate.MISSING
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    import time

    assert gate.decide(event, doc, cfg, True, time.monotonic() + 15) is None
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    event["toolCall"] = {
        "name": "run_command",
        "args": {"CommandLine": "harness tk refresh EX-1"},
    }
    assert "verifiable session" in str(gate.decide(event, doc, cfg, True, 0.0))
    assert parent.read_bytes() == before


@pytest.mark.parametrize(
    "discussion",
    [
        {"total": 5, "items": [], "next": None},
        {"total": 2, "items": [{"id": "same"}, {"id": "same"}], "next": None},
        {"total": 1, "items": [{"body": "missing ID"}], "next": None},
        {"total": 2, "items": [{"id": "old"}], "next": "older"},
    ],
)
def test_refresh_needs_every_comment_once(project: Path, discussion: Obj) -> None:
    register(project)
    simulate(project.parent, comments=discussion)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 3
    assert run("codex", project, "apply_patch") == inbox.deny(False, gate.MISSING)


def test_rollout_observation_and_file_inspection() -> None:
    assert not read_command("file -C -m demo.magic")
    assert read_command("file -b name.txt")
    assert read_command("kubectl rollout status deployment/web")
    assert read_command("kubectl --context demo -n apps get pods")
    assert not read_command("kubectl --context demo rollout restart deployment/web")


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


def test_independent_roots_share_one_selection_and_check_once(project: Path) -> None:
    roots = [project / "lib", project / "frontend", project / "ops/deploy"]
    for folder in roots:
        (folder / ".git").mkdir(exist_ok=True, parents=True)
    cfg = paths.resolve()
    doc = ticket_hooks.plan(
        cfg, project, roots, "EX", "example", ["working"], project.parent / "reader"
    )
    report, _ = ticket_hooks.registered(cfg, doc, "add")
    assert len(report) == 3 and all(c.state == "ok" for c in report)
    assert harness_cli.main(["tk", "refresh", "EX-1"]) == 0
    for folder in [project, *roots]:
        assert not run("codex", folder, "apply_patch", command="proposed")
    simulate(project.parent, version=5)
    assert "changed since v4" in str(run("claude", roots[-1], "Edit"))


def test_coverage_and_local_references_are_scoped_read_only(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = project.parent
    monkeypatch.setenv("T3CODE_THREAD_ID", "audit")
    data = simulate(home)
    data["who"]["tickets"]["features"] += ["delivery", "milestones"]
    data["who"]["can_call"] = ["list_delivery", "list_milestones"]
    ticket: Obj = {
        "key": "EX-9",
        "version": 4,
        "project": "EX",
        "status_category": "in_progress",
        "context_preview": PRIVATE,
        "work": {
            "todo_done": 1,
            "todo_count": 2,
            "criterion_met": 0,
            "criterion_count": 3,
            "proof_missing": 2,
            "approval_pending": 1,
            "todo_blocked": 0,
            "failed_count": 0,
            "missing_definition": False,
        },
        "needs_input": True,
        "overdue": False,
        "blocked": False,
        "stale": False,
    }
    data["list_delivery"] = {"issues": [ticket], "view": "recent", "next": "more"}
    data["list_milestones"] = {
        "milestones": [
            {"project": "EX", "id": ticket_id(1), "title": "Launch", "hidden": PRIVATE}
        ],
        "next": None,
    }
    (home / "server").write_text(json.dumps(data))

    def call(*args: str) -> Obj:
        assert harness_cli.main(list(args)) == 0
        out = capsys.readouterr().out
        assert PRIVATE not in out
        return json.loads(out)

    options = [
        "EX",
        "--tenant",
        "example",
        "--mcp-client",
        str(home / "reader"),
        "--page-size",
        "50",
    ]
    call("team", "init", "--name", "test")
    task = call(
        "team",
        "work",
        "test",
        "--generation",
        "1",
        "--objective",
        "Test release",
        "--done-when",
        "Confirmed",
        "--owner",
        "self",
    )
    assert (
        call("tk", "inbox", *options, "--kind", "milestones")["milestones"][0]["title"]
        == "Launch"
    )
    first = call("tk", "coverage", *options, "--team")
    assert (
        "local_reference" in first["issues"][0]["missing"]
        and first["attention"]["proof_missing"] == 1
        and first["next"] == "more"
    )
    reference = first["issues"][0]["reference"]
    linked = call(
        "team",
        "reference",
        "test",
        "--generation",
        "1",
        "--version",
        str(task["version"]),
        "--reference",
        json.dumps(reference),
    )
    row = call("team", "brief", "test")["task"]
    assert (
        row["linked_revision"] == 4
        and not row["ticket"]
        and row["version"] == linked["version"]
    )
    assert call("tk", "coverage", *options, "--team")["issues"][0]["team"] == {
        "linked": 1,
        "matching_version": 1,
        "observed_references": 1,
        "configured_ticket_checks": 0,
    }
    ticket["version"] = 5
    (home / "server").write_text(json.dumps(data))
    assert (
        call("tk", "coverage", *options, "--team")["attention"]["reference_changed"]
        == 1
    )
    data["who"]["workspace"]["id"] = "elsewhere"
    (home / "server").write_text(json.dumps(data))
    assert (
        call("tk", "coverage", *options, "--team")["issues"][0]["team"]["linked"] == 0
    )
    assert not gate.session(paths.resolve()).exists()
    assert set((home / "calls").read_text().splitlines()) == {
        "whoami",
        "list_delivery",
        "list_milestones",
    }
    data["who"]["workspace"]["id"] = "ws"
    ticket["key"] = "EX-10"
    ticket["due"] = "2031-02-01"
    (home / "server").write_text(json.dumps(data))
    register(project)
    capsys.readouterr()
    call(
        "team",
        "work",
        "guarded",
        "--generation",
        "1",
        "--objective",
        "Guarded",
        "--done-when",
        "Closed",
        "--ticket",
        "EX-10",
    )
    guarded = call("tk", "coverage", *options, "--team")["issues"][0]
    assert (
        guarded["team"]["configured_ticket_checks"] == 1
        and guarded["team"]["observed_references"] == 0
    )
    assert (
        "local_reference" not in guarded["missing"]
        and "deadline" not in guarded["missing"]
    )
    assert "reference_changed" not in guarded["alerts"]
    assert guarded["due"] == "2031-02-01"


def test_investigation_inspection_only_uses_authorized_metadata(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = project.parent
    data = simulate(home)
    args = [
        "tk",
        "investigation",
        "EX-1",
        "--tenant",
        "example",
        "--mcp-client",
        str(home / "reader"),
        "--version",
        "4",
    ]
    assert harness_cli.main(args) == 3
    assert "feature_unavailable" in capsys.readouterr().err
    assert "get_issue_investigation" not in (home / "calls").read_text()
    data["who"]["tickets"]["features"].append("issues.investigations")
    data["who"]["can_call"] = ["get_issue_investigation"]
    scope: Obj = {
        "id": ticket_id(3),
        "version": 2,
        "source": {"first": 7, "last": 9, "thread_id": PRIVATE},
        "checked_through": 8,
        "stored": 1,
        "omitted": 0,
        "gaps": 1,
        "mode": "snapshot",
        "paused": False,
    }
    page: Obj = {
        "key": "EX-1",
        "issue_version": 4,
        "ranges": [scope],
        "items": [],
        "next": None,
    }
    data["get_issue_investigation"] = page
    (home / "server").write_text(json.dumps(data))
    assert harness_cli.main(args) == 0
    assert PRIVATE not in capsys.readouterr().out
    args += ["--range-id", ticket_id(3), "--range-version", "2"]
    entry: Obj = {
        "item_id": "a" * 64,
        "revision": 2,
        "changed_version": 2,
        "position": 7,
        "kind": "counter",
        "actor": "assistant",
        "state": "recorded",
        "at": "2026-01-01T10:00:00Z",
    }
    page["next"] = "continue"
    (home / "server").write_text(json.dumps(data))
    assert (
        harness_cli.main(args) == 0
        and json.loads(capsys.readouterr().out)["next"] == "continue"
    )
    page["items"] = [entry]
    page["next"] = None
    (home / "server").write_text(json.dumps(data))
    assert harness_cli.main(args + ["--cursor", "continue"]) == 0
    got = capsys.readouterr().out
    assert "counter" in got and "item_id" not in got and PRIVATE not in got
    rejected: tuple[Obj, ...] = (
        {"text": PRIVATE},
        {"output": {}},
        {"decision": {}},
        {"position": 9},
        {"changed_version": 3},
        {"kind": "visible_note"},
    )
    for extra in rejected:
        page["items"] = [entry | extra]
        (home / "server").write_text(json.dumps(data))
        assert harness_cli.main(args) == 3
        assert PRIVATE not in str(capsys.readouterr())
    assert set((home / "calls").read_text().splitlines()) == {
        "whoami",
        "get_issue_investigation",
    }
