"""A refused ticket call shows Colophon's own reason, screened and bounded, in text and under --json."""

from __future__ import annotations

import ast
import json
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

import harness_cli
from harness_cli import onboarding, workflow
from harness_core import (
    colophon_tickets,
    leak,
    paths,
    radar,
    selection,
    unit_board,
    work,
)
from harness_core.errors import HarnessError

REFUSAL = "a Widget needs severity, parent"
FAKE_SECRET = "".join(["AK", "IA", "98765432", "10ABCDEF"])


def _fake_colophon(tmp_path: Path) -> tuple[Path, Path]:
    """A stand-in ticket CLI. ``refuse`` maps "issue create" style names to the sentence it fails with."""
    state_file = tmp_path / "ticket_state.json"
    state_file.write_text(
        json.dumps(
            {
                "signed_out": "",
                "refuse": {},
                "calls": [],
                "next_num": 1,
                "projects": [{"key": "DEMO", "role": "admin", "name": "Demo App"}],
                "issues": {},
                "comments": [],
                "moves": [],
            }
        ),
        encoding="utf-8",
    )
    script = tmp_path / "fake-colophon"
    script.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

STATE = Path({str(state_file)!r})
db = json.loads(STATE.read_text(encoding="utf-8"))
args = sys.argv[1:]
name = " ".join(args[:2])
db["calls"].append(name)
STATE.write_text(json.dumps(db), encoding="utf-8")

def save():
    STATE.write_text(json.dumps(db), encoding="utf-8")

if name=="mcp --workspace":
    for line in sys.stdin:
        request=json.loads(line)
        if "id" not in request:
            continue
        result={{}}
        if request["method"]=="tools/call":
            params=request["params"]
            if params["name"]=="whoami":
                result={{"workspace":{{"id":"ws-uuid-1"}}}}
            else:
                assert params["name"]=="list_issue_comments"
                cursor=params["arguments"]["cursor"]
                result=db["pages"][cursor]
                db["calls"].append(cursor)
                save()
        print(json.dumps({{"id":request["id"],"result":{{"structuredContent":result}}}}),flush=True)
    sys.exit(0)
if db["signed_out"]:
    sys.stderr.write("error: " + db["signed_out"] + "\\n")
    sys.exit(1)
if name in db["refuse"]:
    sys.stderr.write("error: " + db["refuse"][name] + "\\n")
    sys.exit(1)
if db.get("remember") and name in ("issue move", "issue comment"):
    key = args[2]
    request = [args, sys.stdin.read() if name == "issue comment" else ""]
    idem = args[args.index("--idempotency-key")+1]
    seen = db.setdefault("answers", {{}})
    if idem in seen:
        assert request == seen[idem]
    else:
        issue = db["issues"][key]
        body = request[1].strip()
        if name == "issue move":
            body = args[args.index("--comment")+1]
            if int(args[args.index("--if-version")+1]) != issue["version"]:
                sys.stderr.write("error: " + key + " changed since you read it (version changed)")
                sys.exit(1)
            assert args[3] == issue["transitions"][0]["id"]
            issue.update(status="done", transitions=[])
        page = issue.setdefault("comments", {{"items": [], "total": 0, "next": None}})
        page["items"].insert(0, {{"body":body, "created_at":"1970-01-01T00:16:40Z"}})
        page["total"] += 1
        seen[idem] = request
        issue["version"] += 1
        save()
        if db.get("lost"):
            sys.stderr.write("error: could not reach the service — connection reset")
            sys.exit(1)
    print(json.dumps(db["issues"][key] if name == "issue move" else {{"id": "comment-1"}}))
elif name == "whoami --json":
    print(json.dumps({{
        "workspace": {{"id": "ws-uuid-1", "subdomain": "example-cloud"}},
        "person": {{"id": db.get("person", "p-1"), "name": "Test Owner", "role": "owner"}},
        "scopes": ["tickets", "projects"],
        "tickets": {{"contract": "1"}},
    }}))
elif name == "project list":
    for p in db["projects"]:
        print(f"{{p['key']:<10}} {{p['role']:<9}} {{p['name']}}")
elif name == "issue list":
    proj = args[args.index("--project") + 1] if "--project" in args else ""
    print(json.dumps([v for v in db["issues"].values() if not proj or v["project"] == proj]))
elif name == "issue history":
    print(json.dumps(db.get("history", [])))
elif name == "issue edit":
    print(json.dumps(db["issues"][args[2]]))
elif name == "issue view":
    issue = db["issues"].get(args[2])
    if not issue:
        sys.stderr.write("error: No issue " + args[2] + " that you can see.\\n")
        sys.exit(1)
    print(json.dumps(issue))
elif name == "issue create":
    if db.get("remember_create"):
        key = args[args.index("--idempotency-key")+1]
        if key in db.setdefault("creates",{{}}):
            print(json.dumps(db["creates"][key]))
            sys.exit(0)
    proj = args[args.index("--project") + 1]
    key = f"{{proj}}-{{db['next_num']}}"
    db["next_num"] += 1
    db["issues"][key] = {{
        "key": key, "project": proj, "summary": args[args.index("--summary") + 1],
        "status": "in_progress", "status_category": "in_progress", "version": 1,
        "comments": {{"items": [], "total": 0, "next": None}},
        "transitions": [{{"id": "done", "name": "Done", "to": "done", "to_category": "done"}}],
    }}
    if db.get("remember_create"):
        db["creates"][args[args.index("--idempotency-key")+1]] = db["issues"][key]
    save()
    print(json.dumps(db["issues"][key]))
elif name == "issue comment":
    db["comments"].append({{"key": args[2], "body": sys.stdin.read().strip()}})
    save()
    print(json.dumps({{"ok": True, "key": args[2]}}))
elif name == "issue move":
    db["moves"].append({{"key": args[2], "transition": args[3]}})
    save()
    print(json.dumps({{"ok": True, "key": args[2]}}))
else:
    sys.stderr.write("unsupported\\n")
    sys.exit(2)
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, state_file


def _state(state_file: Path) -> dict[str, Any]:
    return json.loads(state_file.read_text(encoding="utf-8"))


def _set(state_file: Path, **changes: Any) -> None:
    state_file.write_text(
        json.dumps({**_state(state_file), **changes}), encoding="utf-8"
    )


@pytest.fixture
def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path]:
    fake_bin, state_file = _fake_colophon(tmp_path)
    for name, folder in (
        ("HOME", "home"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CACHE_HOME", "cache"),
    ):
        monkeypatch.setenv(name, str(tmp_path / folder))
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(fake_bin))
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-reasons-1")
    ws = tmp_path / "demo_workspace"
    ws.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.com"),
        ("commit", "-q", "--allow-empty", "-m", "init"),
    ):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)
    return paths.resolve(), ws, radar.current_actor(), fake_bin, state_file


def _pending(cfg: paths.HarnessPaths, ws: Path, actor: radar.Actor, title: str) -> str:
    started = work.start_work(
        cfg, ws, actor, title=title, project_key="DEMO", offline=True
    )
    assert started["item"]["synced"] is False
    return str(started["item"]["id"])


def test_reason_is_one_bounded_printable_line() -> None:
    rules = leak.Ruleset.local()
    assert colophon_tickets.ticket_reason(f"error: {REFUSAL}\n", rules) == REFUSAL
    assert colophon_tickets.ticket_reason("  \n", rules) == ""
    coloured = "\x1b[31merror:\x1b[0m first\r\nsecond\x07\u202e line"
    assert colophon_tickets.ticket_reason(coloured, rules) == "first second line"

    at_limit = "x" * colophon_tickets.REASON_MAX_CHARS
    assert colophon_tickets.ticket_reason(at_limit, rules) == at_limit
    over = colophon_tickets.ticket_reason(at_limit + "y", rules)
    assert len(over) == colophon_tickets.REASON_MAX_CHARS and over.endswith("…")


def test_reason_is_withheld_when_the_screen_matches_or_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules = leak.Ruleset.local()
    echoed = colophon_tickets.ticket_reason(f"summary holds {FAKE_SECRET}", rules)
    assert echoed.startswith("(withheld:") and FAKE_SECRET not in echoed

    # A secret that straddles the cut is still seen: the screen reads past what is kept.
    straddling = "x" * (colophon_tickets.REASON_MAX_CHARS - 8) + " " + FAKE_SECRET
    cut = colophon_tickets.ticket_reason(straddling, rules)
    assert cut.startswith("(withheld:") and FAKE_SECRET[:8] not in cut

    def broken(*_args: object, **_kwargs: object) -> None:
        raise OSError("rules unreadable")

    monkeypatch.setattr(leak, "scan_text", broken)
    unchecked = colophon_tickets.ticket_reason(REFUSAL, rules)
    assert unchecked.startswith("(withheld:") and "needs" not in unchecked


def test_error_text_stays_value_free_and_the_reason_travels_beside_it(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    _cfg, _ws, _actor, fake_bin, state_file = env
    calls = {
        "issue create": lambda: colophon_tickets.create_issue(
            "DEMO", "A title", binary=str(fake_bin)
        ),
        "issue comment": lambda: colophon_tickets.comment_issue(
            "DEMO-1", "body", binary=str(fake_bin)
        ),
        "issue edit": lambda: colophon_tickets.edit_issue(
            "DEMO-1", sets={"priority": "high"}, binary=str(fake_bin)
        ),
        "issue move": lambda: colophon_tickets.move_issue(
            "DEMO-1", "done", binary=str(fake_bin)
        ),
    }
    for name, call in calls.items():
        _set(state_file, refuse={name: f"{name}: {REFUSAL}"})
        with pytest.raises(colophon_tickets.TicketCallError) as caught:
            call()
        assert caught.value.reason == f"{name}: {REFUSAL}"
        assert "needs" not in str(caught.value) and "redacted" not in str(caught.value)
        assert str(caught.value) == f"error code={caught.value.code}"


def test_a_refused_read_raises_with_its_reason(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    _cfg, _ws, _actor, fake_bin, state_file = env
    _set(
        state_file,
        refuse={
            "project list": "projects are closed",
            "issue list": "listing is closed",
            "issue view": "viewing is closed",
        },
    )
    binary = str(fake_bin)
    for call, code, reason in (
        (
            lambda: colophon_tickets.list_projects(binary=binary),
            "colophon_project_list_failed",
            "projects are closed",
        ),
        (
            lambda: colophon_tickets.list_issues("DEMO", binary=binary),
            "colophon_issue_list_failed",
            "listing is closed",
        ),
        (
            lambda: colophon_tickets.view_issue("DEMO-1", binary=binary),
            "colophon_issue_view_failed",
            "viewing is closed",
        ),
    ):
        with pytest.raises(colophon_tickets.TicketCallError) as caught:
            call()
        assert (caught.value.code, caught.value.reason) == (code, reason)


def test_sign_in_reason_passes_the_screen(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    _cfg, _ws, _actor, fake_bin, state_file = env
    _set(state_file, signed_out="your session has expired")
    assert (
        colophon_tickets.whoami(binary=str(fake_bin)).reason
        == "your session has expired"
    )
    _set(state_file, signed_out=f"token {FAKE_SECRET} is not valid")
    reason = colophon_tickets.whoami(binary=str(fake_bin)).reason
    assert reason.startswith("(withheld:") and FAKE_SECRET not in reason
    # The line is screened whole and cut afterwards, so the cut cannot leave half of a secret.
    _set(state_file, signed_out="x" * 130 + " " + FAKE_SECRET)
    reason = colophon_tickets.whoami(binary=str(fake_bin)).reason
    assert reason.startswith("(withheld:") and FAKE_SECRET[:8] not in reason


def test_sync_reports_the_reason_for_a_refused_create(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work_id = _pending(cfg, ws, actor, "Needs more fields")
    _set(state_file, refuse={"issue create": REFUSAL})

    res = work.sync_work(cfg, ws, actor)
    assert res["ok"] is False and res["synced_items"] == 0
    assert res["errors"] == [f"{work_id}: colophon_create_failed"]
    (detail,) = res["error_details"]
    assert (detail["scope"], detail["op"]) == (work_id, "create")
    assert (detail["code"], detail["reason"]) == ("colophon_create_failed", REFUSAL)
    assert detail["hints"][0].endswith(f"harness work start --work {work_id} <flags>")

    assert harness_cli.main(["work", "--workspace", str(ws), "sync"]) == 3
    text = capsys.readouterr().out
    assert f"  ! {work_id}: colophon_create_failed\n    reason: {REFUSAL}\n" in text
    assert harness_cli.main(["work", "--workspace", str(ws), "sync", "--json"]) == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["errors"] == [f"{work_id}: colophon_create_failed"]
    assert doc["error_details"][0]["reason"] == REFUSAL

    # Nothing was created, the item is still pending, and the next sync delivers it once.
    assert _state(state_file)["issues"] == {}
    _set(state_file, refuse={})
    assert work.sync_work(cfg, ws, actor)["synced_items"] == 1
    assert list(_state(state_file)["issues"]) == ["DEMO-1"]


def test_sync_withholds_an_answer_that_echoes_a_secret(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _pending(cfg, ws, actor, "Echo test")
    _set(state_file, refuse={"issue create": f"summary holds {FAKE_SECRET}"})
    assert harness_cli.main(["work", "--workspace", str(ws), "sync", "--json"]) == 3
    captured = capsys.readouterr()
    assert FAKE_SECRET not in captured.out + captured.err
    assert json.loads(captured.out)["error_details"][0]["reason"].startswith(
        "(withheld:"
    )


def test_sync_reports_refused_comment_move_and_transition_read(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg, ws, actor, title="Bound item", project_key="DEMO", now=1000
    )
    key = str(started["item"]["id"])
    assert key == "DEMO-1"
    with work.open_db(cfg, ws, write=True) as conn:
        conn.execute(
            "UPDATE work_items SET synced=0, pending_sync_json=? WHERE id=?",
            (
                json.dumps(
                    [{"op_id": "c-1", "op": "comment", "body": "a note", "ts": 1}]
                ),
                key,
            ),
        )
    assert work.done_work(cfg, ws, actor, work_id=key, transition="done", now=1500)[
        "queued_sync"
    ]

    _set(state_file, refuse={"issue comment": "comments are closed"})
    res = work.sync_work(cfg, ws, actor, refresh_remote=False, now=2000)
    assert res["errors"] == [f"{key}: colophon_comment_failed"]
    assert res["error_details"][0]["reason"] == "comments are closed"
    assert res["error_details"][0]["op"] == "comment"

    # A refused read before a transition is reported as that read, not as a missing transition.
    _set(state_file, refuse={"issue view": "the ticket cannot be read"})
    res = work.sync_work(cfg, ws, actor, refresh_remote=False, now=2100)
    assert res["errors"] == [f"{key}: colophon_issue_view_failed"]
    assert res["error_details"][0]["reason"] == "the ticket cannot be read"
    assert res["error_details"][0]["op"] == "land"

    _set(state_file, refuse={"issue move": "the move is not open to you"})
    res = work.sync_work(cfg, ws, actor, refresh_remote=False, now=2200)
    assert res["errors"] == [f"{key}: colophon_move_failed"]
    assert res["error_details"][0]["reason"] == "the move is not open to you"
    notice = work.status_work(cfg, ws, actor, include_remote=False)["waiting_tickets"][
        0
    ]
    assert (
        "closed here" in notice
        and "refused" in notice
        and "harness work sync" in notice
    )

    _set(state_file, refuse={})
    res = work.sync_work(cfg, ws, actor, refresh_remote=False, now=2300)
    assert res["ok"] is True and res["errors"] == [] and res["error_details"] == []
    assert _state(state_file)["moves"] == [{"key": key, "transition": "done"}]
    assert colophon_tickets.view_issue(key, binary=str(fake_bin)) is not None


def test_a_read_reason_is_screened_again_with_the_workspace_rules(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    tmp_path: Path,
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work.start_work(cfg, ws, actor, title="Refresh me", project_key="DEMO", now=1000)
    _set(state_file, refuse={"issue list": "project Zephyrine is closed"})
    names = tmp_path / "private-names.txt"
    names.write_text("Zephyrine\n", encoding="utf-8")
    rules = leak.Ruleset.local(leak.Denylist.load(names))

    plain = work.sync_work(cfg, ws, actor, project_key="DEMO", now=2000)
    assert plain["ticket_warnings"][0]["reason"] == "project Zephyrine is closed"
    screened = work.sync_work(
        cfg, ws, actor, project_key="DEMO", ruleset=rules, now=2100
    )
    reason = screened["ticket_warnings"][0]["reason"]
    assert reason.startswith("(withheld:") and "Zephyrine" not in reason


def test_a_refused_refresh_is_a_warning_and_keeps_the_exit_status(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work.start_work(cfg, ws, actor, title="Refresh me", project_key="DEMO", now=1000)
    _set(
        state_file,
        refuse={
            "issue list": "listing is closed",
            "project list": "projects are closed",
        },
    )

    res = work.sync_work(cfg, ws, actor, project_key="DEMO", now=2000)
    assert res["ok"] is True and res["errors"] == [] and res["refreshed"] == 0
    assert res["ticket_warnings"] == [
        {
            "call": "project_list",
            "code": "colophon_project_list_failed",
            "reason": "projects are closed",
        },
        {
            "call": "issue_list",
            "project": "DEMO",
            "code": "colophon_issue_list_failed",
            "reason": "listing is closed",
        },
    ]
    assert (
        harness_cli.main(["work", "--workspace", str(ws), "--project", "DEMO", "sync"])
        == 0
    )
    text = capsys.readouterr().out
    assert "work sync: OK" in text
    assert (
        "  ~ issue_list project=DEMO: colophon_issue_list_failed — listing is closed"
        in text
    )


def test_status_does_not_say_none_when_the_listing_was_refused(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _cfg, ws, _actor, _fake_bin, state_file = env
    argv = ["work", "--workspace", str(ws), "--project", "DEMO", "status"]
    assert harness_cli.main(argv) == 0
    assert "Colophon open issues: none" in capsys.readouterr().out

    _set(state_file, refuse={"issue list": "listing is closed"})
    assert harness_cli.main(argv) == 0
    text = capsys.readouterr().out
    assert "Colophon open issues: none" not in text
    assert "Colophon open issues: not read" in text
    assert "colophon_issue_list_failed — listing is closed" in text
    assert harness_cli.main([*argv, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["remote_open_issues"] == []
    assert doc["ticket_warnings"][0]["reason"] == "listing is closed"


def test_start_prints_the_reason_keeps_exit_status_and_saves_the_item_it_sent(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    _set(state_file, refuse={"issue create": REFUSAL})
    refused = work.start_work(
        cfg, ws, actor, title="Refused online", colophon_bin=str(fake_bin)
    )
    # The create was sent, so the item is kept with its key; the refusal is the result, not an exception.
    assert refused["ok"] is False and refused["item"]["synced"] is False
    assert refused["create_failure"]["code"] == "colophon_create_failed"
    assert refused["create_failure"]["reason"] == REFUSAL

    argv = ["work", "--workspace", str(ws), "--project", "DEMO", "start", "Refused"]
    assert harness_cli.main(argv) == 1
    captured = capsys.readouterr()
    assert "[local/pending-sync]" in captured.out
    assert (
        f"  ! Colophon refused the create (colophon_create_failed)\n    reason: {REFUSAL}\n"
        in captured.out
    )
    assert captured.err.strip() == "error code=colophon_create_failed"

    argv[-1] = "Refused again"
    assert harness_cli.main([*argv, "--json"]) == 1
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["ok"] is False and doc["create_failure"]["reason"] == REFUSAL
    assert captured.err.strip() == "error code=colophon_create_failed"
    items = work.status_work(cfg, ws, actor, include_remote=False)["local_items"]
    assert len(items) == 3 and all(not item["synced"] for item in items)


def test_start_says_why_a_ticket_could_not_be_read_or_projects_listed(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    bound = work.start_work(
        cfg, ws, actor, ticket_key="DEMO-41", colophon_bin=str(fake_bin)
    )
    assert bound["ticket_warnings"] == [
        {
            "call": "issue_view",
            "ticket": "DEMO-41",
            "code": "colophon_issue_view_failed",
            "reason": "No issue DEMO-41 that you can see.",
        }
    ]

    # A project list that cannot be read is not reported as a missing project setting.
    _set(state_file, refuse={"project list": "projects are closed"})
    other = ws.parent / "unrelated_folder"
    other.mkdir()
    subprocess.run(["git", "-C", str(other), "init", "-q"], check=True)
    assert harness_cli.main(["work", "--workspace", str(other), "start", "A"]) == 0
    text = capsys.readouterr().out
    assert "the Colophon project list could not be read" in text
    assert "no Colophon project key configured" not in text
    assert "colophon_project_list_failed — projects are closed" in text


def test_land_says_why_the_transition_was_not_applied(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    work.start_work(cfg, ws, actor, title="Land me", project_key="DEMO", now=1000)
    work.start_work(cfg, ws, actor, title="Land me too", project_key="DEMO", now=1100)
    _set(state_file, refuse={"issue view": "the ticket cannot be read"})

    landed = work.land_work(
        cfg,
        ws,
        actor,
        work_id="DEMO-1",
        transition="done",
        colophon_bin=str(fake_bin),
        now=2000,
    )
    # Keep the requested move until the ticket can be read and its version frozen.
    assert landed["ok"] is True and landed["transitioned_to"] == ""
    assert landed["queued_sync"] and not landed["comment_posted"]
    assert _state(state_file)["moves"] == _state(state_file)["comments"] == []
    assert landed["ticket_warnings"] == [
        {
            "call": "issue_view",
            "ticket": "DEMO-1",
            "transition_not_applied": "done",
            "code": "colophon_issue_view_failed",
            "reason": "the ticket cannot be read",
        }
    ]

    argv = ["work", "--workspace", str(ws), "land", "DEMO-2", "--transition", "done"]
    assert harness_cli.main(argv) == 0
    text = capsys.readouterr().out
    assert "work land (DEMO-2): OK" in text
    assert (
        "  ~ issue_view ticket=DEMO-2 transition_not_applied=done: "
        "colophon_issue_view_failed — the ticket cannot be read"
    ) in text


def _closing(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> tuple[Callable[[], dict[str, Any]], Callable[[], dict[str, Any]]]:
    """A started item with a ticket and a claimed file: how to close it, and how to read it."""
    cfg, ws, actor, fake_bin, _state_file = env
    work.start_work(cfg, ws, actor, title="Close me", project_key="DEMO")
    radar.claim_paths(cfg, ws, actor, ["app.py"])

    def close() -> dict[str, Any]:
        return work.land_work(
            cfg,
            ws,
            actor,
            work_id="DEMO-1",
            transition="done",
            colophon_bin=str(fake_bin),
        )

    def item() -> dict[str, Any]:
        return work.get_contract_spec(cfg, ws, actor, work_id="DEMO-1")["item"]

    return close, item


def test_an_item_is_closed_before_its_ticket_moves_and_its_claims_go(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    close, item = _closing(env)
    seen: list[tuple[str, str, int, int]] = []
    for module, name in ((colophon_tickets, "move_issue"), (radar, "release_paths")):
        real = getattr(module, name)

        def watched(
            *given: Any, _real: Any = real, _name: str = name, **named: Any
        ) -> Any:
            now, (held, _) = item(), radar.active_claims(cfg, ws)
            seen.append((_name, now["status"], len(now["pending_sync"]), len(held)))
            return _real(*given, **named)

        monkeypatch.setattr(module, name, watched)
    landed = close()
    assert landed["ok"] and landed["comment_posted"] and not landed["queued_sync"]
    # While the call is made it waits in the queue, so a command that dies there loses
    # nothing. The claims are held until it went through.
    assert seen == [("move_issue", "landed", 1, 1), ("release_paths", "landed", 0, 1)]
    assert item()["synced"] and not item()["pending_sync"]
    assert _state(state_file)["moves"] == [{"key": "DEMO-1", "transition": "done"}]


def test_a_refused_ticket_call_leaves_the_item_as_it_was(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    close, item = _closing(env)
    before = item()
    _set(state_file, refuse={"issue move": "that status is not allowed here"})
    with pytest.raises(colophon_tickets.TicketCallError):
        close()
    after = item()
    changed = {key for key in before if before[key] != after[key]}
    assert changed <= {"version", "updated_at"}
    assert len(radar.active_claims(cfg, ws)[0]) == 1
    with work.open_db(cfg, ws, write=False) as db:
        kinds = db.execute("SELECT kind, summary FROM work_events ORDER BY id")
        assert [tuple(row) for row in kinds][-1] == (
            "close_taken_back",
            "the ticket call did not go through: colophon_move_failed",
        )
    # Once Colophon takes it, the same command closes the item.
    _set(state_file, refuse={})
    assert close()["ok"] and item()["status"] == "landed"


def test_a_ticket_call_that_was_never_answered_is_sent_again_as_the_same_call(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, ws, actor, fake_bin, _state_file = env
    close, item = _closing(env)
    keys: list[str] = []
    move = colophon_tickets.move_issue

    def dies(*_given: Any, idempotency_key: str, **_named: Any) -> None:
        keys.append(idempotency_key)
        # Somebody notes something on the item in that moment, so it is not put back.
        with work.open_db(cfg, ws, write=True) as db:
            db.execute("UPDATE work_items SET version=version+1")
        raise KeyboardInterrupt

    monkeypatch.setattr(colophon_tickets, "move_issue", dies)
    with pytest.raises(KeyboardInterrupt):
        close()
    assert item()["status"] == "landed" and len(item()["pending_sync"]) == 1

    def sends(*given: Any, idempotency_key: str, **named: Any) -> None:
        keys.append(idempotency_key)
        move(*given, idempotency_key=idempotency_key, **named)

    monkeypatch.setattr(colophon_tickets, "move_issue", sends)
    assert work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin))["ok"]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert item()["synced"] and not item()["pending_sync"]


def test_submit_prints_the_reason_for_a_refused_comment(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    (ws / "app.py").write_text("def double(x: int) -> int:\n    return x * 2\n")
    subprocess.run(["git", "-C", str(ws), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "app"], check=True)
    work.start_work(
        cfg, ws, actor, title="Submit me", project_key="DEMO", raw_files=["app.py"]
    )
    assert work.verify_work(cfg, ws, actor, work_id="DEMO-1", run_tests=False)["ok"]
    _set(state_file, refuse={"issue comment": "comments are closed"})
    argv = ["work", "--workspace", str(ws), "submit", "DEMO-1", "--json"]
    assert harness_cli.main(argv) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "ok": False,
        "action": "submit",
        "code": "colophon_comment_failed",
        "reason": "comments are closed",
        "hints": [],
    }
    assert captured.err.strip() == "error code=colophon_comment_failed"


# ---- A refused answer is read whole by the workspace's rules before a command shows any of it -------

DENIED = "Zephyrine"
WHERE_THE_NAME_STANDS = {
    "inside_what_is_kept": f"not visible for {DENIED}",
    # It begins before the bound and ends after it: a cut made first would leave its first letters.
    "across_the_cut": "x" * (colophon_tickets.REASON_MAX_CHARS - 8) + " " + DENIED,
    # A cut made first would drop it, and the rules would never read it.
    "after_the_cut": "x" * (colophon_tickets.REASON_MAX_CHARS + 50) + " " + DENIED,
}


def _deny_on_this_machine(cfg: paths.HarnessPaths) -> None:
    """The list of private names every command loads for a workspace on this machine."""
    cfg.leak_denylist.parent.mkdir(parents=True, exist_ok=True)
    cfg.leak_denylist.write_text(DENIED + "\n", encoding="utf-8")


def _workspace_rules(tmp_path: Path) -> leak.Ruleset:
    names = tmp_path / "private-names.txt"
    names.write_text(DENIED + "\n", encoding="utf-8")
    return leak.Ruleset.local(leak.Denylist.load(names))


def _doctor_says(cfg: paths.HarnessPaths, ws: Path) -> str:
    (check,) = [
        check
        for check in onboarding.workspace_checks(ws, cfg)
        if check.code == "workspace.colophon"
    ]
    return check.message


@pytest.mark.parametrize("where", WHERE_THE_NAME_STANDS)
@pytest.mark.parametrize("as_json", [False, True])
def test_binding_a_ticket_that_cannot_be_read_shows_no_name_the_workspace_protects(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
    where: str,
    as_json: bool,
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _deny_on_this_machine(cfg)
    work_id = _pending(cfg, ws, actor, "Bind me")
    _set(state_file, refuse={"issue view": WHERE_THE_NAME_STANDS[where]})
    capsys.readouterr()
    argv = ["work", "--workspace", str(ws), "start", "--work", work_id]
    assert harness_cli.main([*argv, "--ticket", "DEMO-9", *(["--json"] * as_json)]) == 1
    captured = capsys.readouterr()
    assert DENIED[:5] not in captured.out + captured.err
    # The person is told the code and what to do, never the code alone.
    assert captured.err.strip() == "error code=colophon_issue_view_failed"
    if as_json:
        assert json.loads(captured.out) == {
            "ok": False,
            "action": "start",
            "code": "colophon_issue_view_failed",
            "reason": colophon_tickets.WITHHELD,
            "hints": [],
        }
    else:
        assert captured.out == (
            "work start: FAILED (colophon_issue_view_failed)\n"
            f"  reason: {colophon_tickets.WITHHELD}\n"
        )


def test_binding_a_ticket_that_cannot_be_read_still_says_why_when_no_name_is_in_it(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _deny_on_this_machine(cfg)
    work_id = _pending(cfg, ws, actor, "Bind me")
    long_answer = "y" * (colophon_tickets.REASON_MAX_CHARS + 300)
    argv = ["work", "--workspace", str(ws), "start", "--work", work_id]
    for answer, shown in (
        ("viewing is closed", "viewing is closed"),
        (long_answer, "y" * (colophon_tickets.REASON_MAX_CHARS - 1) + "…"),
    ):
        _set(state_file, refuse={"issue view": answer})
        capsys.readouterr()
        assert harness_cli.main([*argv, "--ticket", "DEMO-9"]) == 1
        assert capsys.readouterr().out == (
            f"work start: FAILED (colophon_issue_view_failed)\n  reason: {shown}\n"
        )


# What a board answers when a create lacks something its issue type requires. It holds no name a workspace
# protects: it is the sentence a person has to read to go on, and the reason the answer is shown at all.
A_BOARD_REFUSAL = "a Bug needs assignee"


def test_a_create_the_board_refuses_for_a_missing_field_says_which(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    # The workspace protects a name and the answer does not hold it. Its rules read all of the answer and
    # withhold none of it: in words, under --json, and again when a later sync sends the create.
    _deny_on_this_machine(cfg)
    _set(state_file, refuse={"issue create": A_BOARD_REFUSAL})
    argv = ["work", "--workspace", str(ws), "--project", "DEMO", "start"]
    assert harness_cli.main([*argv, "Needs an assignee"]) == 1
    captured = capsys.readouterr()
    assert (
        "  ! Colophon refused the create (colophon_create_failed)\n"
        f"    reason: {A_BOARD_REFUSAL}\n"
    ) in captured.out
    assert "    assignee: --assignee me|<email> (default: " in captured.out
    assert "(withheld" not in captured.out
    assert captured.err.strip() == "error code=colophon_create_failed"

    assert harness_cli.main([*argv, "Needs one too", "--json"]) == 1
    failure = json.loads(capsys.readouterr().out)["create_failure"]
    assert (failure["code"], failure["reason"]) == (
        "colophon_create_failed",
        A_BOARD_REFUSAL,
    )
    assert [hint for hint in failure["hints"] if hint.startswith("assignee: ")]

    assert harness_cli.main(["work", "--workspace", str(ws), "sync", "--json"]) == 3
    details = json.loads(capsys.readouterr().out)["error_details"]
    assert [(d["code"], d["reason"]) for d in details] == [
        ("colophon_create_failed", A_BOARD_REFUSAL)
    ] * 2


@pytest.mark.parametrize("where", WHERE_THE_NAME_STANDS)
def test_the_doctor_shows_no_name_the_workspace_protects(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path], where: str
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    # The doctor is given no rules, so it has to read the ones this machine keeps for every workspace.
    _deny_on_this_machine(cfg)
    _set(state_file, refuse={"project list": WHERE_THE_NAME_STANDS[where]})
    said = _doctor_says(cfg, ws)
    assert DENIED[:5] not in said
    assert said == (
        "Colophon signed in, but its project list could not be read "
        f"(colophon_project_list_failed: {colophon_tickets.WITHHELD})."
    )


def test_the_doctor_still_says_why_a_project_list_was_refused_when_no_name_is_in_it(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    _deny_on_this_machine(cfg)
    _set(state_file, refuse={"project list": "projects are closed"})
    assert _doctor_says(cfg, ws) == (
        "Colophon signed in, but its project list could not be read "
        "(colophon_project_list_failed: projects are closed)."
    )


def test_the_doctor_runs_and_shows_no_answer_when_the_workspace_rules_cannot_be_read(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    # A list that is there and cannot be used.
    cfg.leak_denylist.parent.mkdir(parents=True, exist_ok=True)
    cfg.leak_denylist.write_bytes(b"\xff\xfe not text \x00")
    _set(state_file, refuse={"project list": "projects are closed"})
    said = _doctor_says(cfg, ws)
    assert "projects are closed" not in said
    assert said == (
        "Colophon signed in, but its project list could not be read "
        f"(colophon_project_list_failed: {colophon_tickets.WITHHELD})."
    )


@pytest.mark.parametrize("where", ["across_the_cut", "after_the_cut"])
def test_a_first_cut_cannot_hide_the_end_of_a_name_from_the_workspace_rules(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
    tmp_path: Path,
    where: str,
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    rules = _workspace_rules(tmp_path)
    answer = WHERE_THE_NAME_STANDS[where]
    # A read holds no workspace rules. Its answer reaches the function that holds them before the cut, so
    # a protected name is seen whole wherever it stands, and none of the answer is shown.
    _set(state_file, refuse={"project list": answer, "issue view": answer})
    status = work.status_work(cfg, ws, actor, ruleset=rules)
    (warned,) = status["ticket_warnings"]
    assert (warned["code"], warned["reason"]) == (
        "colophon_project_list_failed",
        colophon_tickets.WITHHELD,
    )
    assert DENIED[:5] not in json.dumps(status)
    bound = work.start_work(
        cfg,
        ws,
        actor,
        ticket_key="DEMO-41",
        ruleset=rules,
        colophon_bin=str(fake_bin),
    )
    (warned,) = bound["ticket_warnings"]
    assert (warned["code"], warned["reason"]) == (
        "colophon_issue_view_failed",
        colophon_tickets.WITHHELD,
    )
    assert DENIED[:5] not in json.dumps(bound)


def test_a_handler_that_shows_a_refused_reads_reason_itself_sees_no_more_than_before(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    _cfg, _ws, _actor, fake_bin, state_file = env
    binary = str(fake_bin)
    reads = {
        "project list": lambda: colophon_tickets.list_projects(binary=binary),
        "issue list": lambda: colophon_tickets.list_issues("DEMO", binary=binary),
        "issue view": lambda: colophon_tickets.view_issue("DEMO-1", binary=binary),
    }
    after_the_cut = WHERE_THE_NAME_STANDS["after_the_cut"]
    for name, read in reads.items():
        # The built-in rules do not know this workspace's names. `reason` is what such a handler shows:
        # the first 499 characters and the mark of a cut, as before the error carried anything else.
        _set(state_file, refuse={name: after_the_cut})
        with pytest.raises(colophon_tickets.TicketCallError) as caught:
            read()
        assert caught.value.reason == (
            "x" * (colophon_tickets.REASON_MAX_CHARS - 1) + "…"
        )
        # The rest travels in a field of its own, for the places that hold the workspace's rules.
        assert caught.value.uncut == after_the_cut
        assert colophon_tickets.ticket_reason(caught.value.uncut) == caught.value.reason


def test_only_the_places_that_hold_the_workspace_rules_read_the_answer_before_its_cut() -> (
    None
):
    readers: set[tuple[str, str]] = set()
    for file in sorted(
        Path(__file__).resolve().parents[1].glob("packages/*/src/**/*.py")
    ):
        for outer in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(outer, ast.FunctionDef) and any(
                isinstance(node, ast.Attribute) and node.attr == "uncut"
                for node in ast.walk(outer)
            ):
                readers.add((file.name, outer.name))
    assert readers == {
        ("colophon_tickets.py", "__init__"),  # where the error keeps it
        ("colophon_tickets.py", "workspace_reason"),
        ("work.py", "_ticket_failure"),
        ("workflow.py", "_ticket_answer"),
    }


def test_a_command_that_holds_no_rules_shows_no_answer(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def refused() -> None:
        raise colophon_tickets.TicketCallError(
            "colophon_issue_view_failed", "viewing is closed"
        )

    def gave_none() -> None:
        raise colophon_tickets.TicketCallError("colophon_issue_view_failed")

    show = workflow._ticket_call  # pyright: ignore[reportPrivateUsage]
    for as_json in (False, True):
        with pytest.raises(colophon_tickets.TicketCallError):
            show("start", as_json, None, refused)
        out = capsys.readouterr().out
        assert "viewing is closed" not in out
        assert "colophon_issue_view_failed" in out
        assert (json.loads(out)["reason"] if as_json else out).count(
            colophon_tickets.WITHHELD
        ) == 1
    # With the rules it is shown; and an answer that was empty was not withheld.
    with pytest.raises(colophon_tickets.TicketCallError):
        show("start", False, _workspace_rules(tmp_path), refused)
    assert "  reason: viewing is closed\n" in capsys.readouterr().out
    with pytest.raises(colophon_tickets.TicketCallError):
        show("start", False, None, gave_none)
    assert "  reason: (Colophon gave none)\n" in capsys.readouterr().out


def test_a_withheld_answer_is_one_sentence_that_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    said = colophon_tickets.WITHHELD
    assert said.startswith("(withheld: ") and "\n" not in said
    assert "run the same colophon command yourself" in said
    # Whatever the cause: a built-in rule, a name of the workspace's, a screen that could not run.
    assert colophon_tickets.ticket_reason(f"summary holds {FAKE_SECRET}") == said
    rules = _workspace_rules(tmp_path)
    assert colophon_tickets.ticket_reason(f"closed for {DENIED}", rules) == said
    # Screened a second time by a place that holds other rules, it is still that sentence.
    assert colophon_tickets.ticket_reason(said, rules) == said

    def broken(*_args: object, **_kwargs: object) -> None:
        raise OSError("rules unreadable")

    monkeypatch.setattr(leak, "scan_text", broken)
    assert colophon_tickets.ticket_reason(REFUSAL, rules) == said


def test_the_sign_in_line_keeps_the_withheld_sentence_whole(
    env: tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path],
) -> None:
    _cfg, _ws, _actor, fake_bin, state_file = env
    # The line is bounded at 140 characters, which is shorter than the sentence. The bound is for
    # Colophon's words: a sentence cut before it says what to do would tell the person nothing.
    _set(state_file, signed_out=f"token {FAKE_SECRET} is not valid")
    reason = colophon_tickets.whoami(binary=str(fake_bin)).reason
    assert reason == colophon_tickets.WITHHELD and len(reason) > 140
    _set(state_file, signed_out="z" * 400)
    assert colophon_tickets.whoami(binary=str(fake_bin)).reason == "z" * 140


type AnswerEnv = tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path]


def _answer_item(env: AnswerEnv, *, lost: bool = True) -> None:
    cfg, ws, actor, _, state_file = env
    work.start_work(cfg, ws, actor, title="Task", project_key="DEMO")
    radar.claim_paths(cfg, ws, actor, ["app.py"])
    issues = _state(state_file)["issues"]
    issues["DEMO-1"].update(version=8, transitions=[dict(id="finish-id", to="done")])
    _set(
        state_file,
        issues=issues,
        remember=True,
        lost=lost,
        history=[dict(version=8, kind="commented", at="1970-01-01T00:00:10Z")],
    )


@pytest.mark.parametrize("transition", ["done", ""])
def test_ticket_answer_lost_after_commit_replays_exact_request(
    env: AnswerEnv, transition: str
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env)
    answer = work.done_work(
        cfg,
        ws,
        actor,
        work_id="DEMO-1",
        transition=transition,
        note="private payload",
        now=1000,
    )
    assert answer["ok"] and answer["queued_sync"] and not answer["comment_posted"]
    assert answer["released"]["radar_claims"] == 1
    assert not radar.active_claims(cfg, ws)[0]
    saved = work.get_contract_spec(cfg, ws, actor, work_id="DEMO-1")["item"]
    assert saved["status"] == "done" and not saved["synced"]
    before = _state(state)
    assert len(before["answers"]) == 1
    idem = next(iter(before["answers"]))
    assert idem not in str(answer) and "private payload" not in str(
        saved["pending_sync"]
    )
    assert "waiting for the ticket service" in str(saved)
    sync = work.sync_work(cfg, ws, actor, refresh_remote=False, now=1001)
    assert sync["ok"] and sync["synced_items"] == 1
    after = _state(state)
    assert after["answers"] == before["answers"]
    # The request is the same. Whether another item has the ticket's contract by now is asked before each one.
    assert after["calls"].count("issue view") - before["calls"].count("issue view") == 1
    assert after["issues"]["DEMO-1"]["version"] == 9
    assert not work.get_contract_spec(cfg, ws, actor, work_id="DEMO-1")["item"][
        "pending_sync"
    ]


def test_ticket_answer_interrupted_ack(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env, lost=False)

    def stop(*args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(work, "_drop_op", stop)
        with pytest.raises(KeyboardInterrupt):
            work.done_work(
                cfg, ws, actor, work_id="DEMO-1", transition="done", now=1000
            )
    assert work.sync_work(cfg, ws, actor, refresh_remote=False, now=1005)["ok"]
    assert _state(state)["calls"].count("issue move") == 2
    assert len(_state(state)["answers"]) == 1
    assert not radar.active_claims(cfg, ws)[0]


@pytest.mark.parametrize("change", ["expiry", "person", "program", "reopened", "clock"])
def test_ticket_answer_unprovable_replay_stays_local(
    env: AnswerEnv, change: str
) -> None:
    cfg, ws, actor, binary, state = env
    _answer_item(env)
    work.done_work(cfg, ws, actor, work_id="DEMO-1", transition="done", now=1000)
    # No positive evidence. A missing history row cannot disprove the first request.
    issues = _state(state)["issues"]
    issues["DEMO-1"]["comments"] = {"items": [], "total": 0, "next": None}
    if change == "expiry":
        # A fresh move would be needed. History cannot account for this later version.
        issues["DEMO-1"].update(
            status="in_progress",
            version=11,
            transitions=[dict(id="finish-id", to="done")],
        )
    _set(state, issues=issues)
    if change == "person":
        _set(state, person="another")
    if change == "program":
        binary.write_text(binary.read_text() + "\n# changed\n")
    if change == "reopened":
        actor = radar.Actor("new-owner", "codex", True)
        work.start_work(cfg, ws, actor, ticket_key="DEMO-1", offline=True, now=1001)
    previous = _state(state)["calls"].copy()
    clock = {"expiry": 90000, "clock": 800}.get(change, 1002)
    result = work.sync_work(cfg, ws, actor, refresh_remote=False, now=clock)
    assert not result["ok"] and "DEMO-1" in str(result) and "finish-id" in str(result)
    assert not {"issue move", "issue comment"}.intersection(
        _state(state)["calls"][len(previous) :]
    )
    item = work.get_contract_spec(cfg, ws, actor, work_id="DEMO-1")["item"]
    assert item["status"] == ("in_progress" if change == "reopened" else "done")
    assert item["pending_sync"] and not item["synced"]


def test_ticket_answer_timeout_remains_visible_until_confirmed(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env, lost=False)
    move = colophon_tickets.move_issue

    def timed_out(*args: Any, **kw: Any) -> None:
        move(*args, **kw)
        raise HarnessError("colophon_timeout")

    with monkeypatch.context() as m:
        m.setattr(colophon_tickets, "move_issue", timed_out)
        result = work.done_work(
            cfg, ws, actor, work_id="DEMO-1", transition="done", release_resources=False
        )
    assert result["queued_sync"] and not result["released"]["radar_claims"]
    with pytest.raises(work.LocalRefusal, match="work_ticket_pending"):
        work.done_work(cfg, ws, actor, work_id="DEMO-1", transition="done")
    assert _state(state)["calls"].count("issue move") == 1
    monkeypatch.setattr(selection, "read_unit_runs", Mock(return_value=(0, {}, {}, [])))
    board = unit_board.observe(cfg, ws)
    brief, data = radar.build_brief(cfg, ws, shm_root=ws / "scratch")
    assert not data["work"].get("active_count")
    for shown in (unit_board.render(board), brief, result["ticket_delivery"]):
        assert "waiting for the ticket service" in shown and "DEMO-1" in shown
        assert "harness work sync" in shown
    assert work.sync_work(cfg, ws, actor, refresh_remote=False)["ok"]
    assert not work.read_summary(cfg, ws)
    assert len(radar.active_claims(cfg, ws)[0]) == 1


@pytest.mark.parametrize("refusal", [True, False])
def test_ticket_answer_late_reply_cannot_close_a_new_owners_item(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch, refusal: bool
) -> None:
    cfg, ws, actor, _, _ = env
    _answer_item(env, lost=False)
    other = radar.Actor("next-owner", "codex", True)
    move = colophon_tickets.move_issue

    def during_move(*args: Any, **kw: Any) -> None:
        if not refusal:
            move(*args, **kw)
        work.start_work(cfg, ws, other, ticket_key="DEMO-1", offline=True)
        radar.claim_paths(cfg, ws, other, ["app.py"])
        if refusal:
            raise colophon_tickets.TicketCallError(
                "colophon_move_failed", "move refused"
            )

    monkeypatch.setattr(colophon_tickets, "move_issue", during_move)
    result = work.done_work(cfg, ws, actor, work_id="DEMO-1", transition="done")
    assert result["released"]["radar_claims"] == 1
    assert [r.thread_id for r in radar.active_claims(cfg, ws)[0]] == [other.thread_id]
    item = work.get_contract_spec(cfg, ws, other, work_id="DEMO-1")["item"]
    assert item["status"] == "in_progress" and item["thread_id"] == other.thread_id
    assert bool(item["pending_sync"]) == refusal


def test_ticket_answer_offline_create_precedes_the_frozen_move(env: AnswerEnv) -> None:
    cfg, ws, actor, _, state = env
    start = work.start_work(
        cfg, ws, actor, title="Offline", project_key="DEMO", offline=True
    )
    wid = start["item"]["id"]
    work.done_work(cfg, ws, actor, work_id=wid, transition="done")
    _set(state, remember=True, lost=True)
    first = work.sync_work(cfg, ws, actor, refresh_remote=False)
    assert not first["ok"] and "colophon_answer_unknown" in str(first)
    item = work.get_contract_spec(cfg, ws, actor, work_id=wid)["item"]
    assert item["colophon_key"] == "DEMO-1" and len(item["pending_sync"]) == 1
    assert work.sync_work(cfg, ws, actor, refresh_remote=False)["ok"]
    saved = _state(state)
    assert len(saved["answers"]) == 1
    assert [op for op in saved["calls"] if op.startswith("issue ")] == [
        "issue create",
        "issue view",
        "issue move",
        "issue view",
        "issue move",
    ]


def test_ticket_answer_legacy_operation_stops_only_its_item(env: AnswerEnv) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env)
    legacy = [
        {"op": "land", "body": "old payload", "transition": "done"},
        {"op": "comment", "body": "next payload"},
    ]
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE work_items SET status='done',pending_sync_json=?,synced=0",
            (json.dumps(legacy),),
        )
    res = work.sync_work(cfg, ws, actor, refresh_remote=False)
    assert not res["ok"] and "DEMO-1" in str(res["error_details"][0]["hints"])
    assert "payload" not in str(res) and not _state(state).get("answers")
    with work.open_db(cfg, ws) as db:
        assert (
            json.loads(
                db.execute("SELECT pending_sync_json FROM work_items").fetchone()[0]
            )
            == legacy
        )


def test_ticket_answer_lost_access_does_not_block_another_close(env: AnswerEnv) -> None:
    cfg, ws, actor, _, state = env
    for title in ("First", "Second"):
        work.start_work(cfg, ws, actor, title=title, project_key="DEMO")
    _set(state, signed_out="unavailable")
    for key in ("DEMO-1", "DEMO-2"):
        assert work.done_work(cfg, ws, actor, work_id=key, transition="done")[
            "queued_sync"
        ]
    issues = _state(state)["issues"]
    del issues["DEMO-1"]
    _set(state, issues=issues, signed_out="")
    result = work.sync_work(cfg, ws, actor, refresh_remote=False)
    assert result["synced_items"] == 1 and not result["ok"]
    error = result["error_details"][0]
    assert error["scope"] == "DEMO-1" and "No issue DEMO-1" in error["reason"]
    assert "done" in str(error["hints"])
    assert _state(state)["moves"] == [{"key": "DEMO-2", "transition": "done"}]
    assert not _state(state)["comments"]


@pytest.mark.parametrize(
    "reply", ['{"key":"DEMO-1","ok":false}', "truncated DEMO-1", "[]"]
)
def test_ticket_answer_invalid_confirmation_is_unknown(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    monkeypatch.setattr(
        colophon_tickets,
        "_run_colophon",
        Mock(return_value=subprocess.CompletedProcess([], 0, reply, "")),
    )
    with pytest.raises(HarnessError, match="colophon_answer_unknown"):
        colophon_tickets.move_issue("DEMO-1", "done", idempotency_key="test-key")


def test_ticket_answer_one_sql_batch_per_page(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _, _ = env
    original = sqlite3.connect
    statements: list[str] = []

    def trace(*args: Any, **kw: Any) -> sqlite3.Connection:
        conn = original(*args, **kw)
        conn.set_trace_callback(statements.append)
        return conn

    def count(size: int) -> int:
        with work.open_db(cfg, ws, write=True) as db:
            db.execute("DELETE FROM meta WHERE key LIKE 'pending_cursor_%'")
            db.execute("DELETE FROM work_items")
            db.execute(
                """WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<?)
                   INSERT INTO work_items(id,title,status,judged_version,colophon_key,pending_sync_json,created_at,updated_at)
                   SELECT 'id-'||i,'Local','done',1,'DEMO-'||i,
                   json_array(json_object('op','land_v2','op_id','id-'||i,'body','ok','transition','','close_version',1)),1,1
                   FROM n""",
                (size,),
            )
            statements.clear()
            db.set_trace_callback(statements.append)
            assert len(work.waiting_tickets(db, 25)) == min(25, size)
            (query,) = statements
            plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + query)]
            assert any("work_items_pending_queue" in step for step in plan), plan
            assert not any("TEMP B-TREE" in step for step in plan), plan

        with monkeypatch.context() as m:
            m.setattr(sqlite3, "connect", trace)
            m.setattr(colophon_tickets, "comment_issue", Mock(return_value={}))
            m.setattr(colophon_tickets, "view_issue", Mock(return_value={}))
            statements.clear()
            result = work.sync_work(cfg, ws, actor, refresh_remote=False)
        assert result["ok"] and result["synced_items"] == min(size, 50)
        writes = [
            s for s in statements if s.lstrip().startswith("UPDATE work_items AS w")
        ]
        return len(writes)

    assert count(1) == count(1000) == 2  # Reserve, then acknowledge the bounded page.


def test_ticket_answer_another_persons_move_is_no_confirmation(env: AnswerEnv) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env)
    _set(
        state,
        refuse={"issue move": "could not reach the service, connection not allowed"},
    )
    result = work.done_work(
        cfg, ws, actor, work_id="DEMO-1", transition="done", now=1000
    )
    assert result["queued_sync"] and not _state(state).get("answers")
    issues = _state(state)["issues"]
    issues["DEMO-1"].update(version=9, status="done", transitions=[])
    _set(
        state,
        issues=issues,
        refuse={
            "issue move": "DEMO-1 changed since you read it (version 9, you sent 8)"
        },
    )
    sync = work.sync_work(cfg, ws, actor, refresh_remote=False, now=1001)
    assert not sync["ok"] and not sync["synced_items"]
    assert "colophon_move_failed" in str(sync)
    notice = work.status_work(cfg, ws, actor, include_remote=False)["waiting_tickets"][
        0
    ]
    assert "DEMO-1" in notice and "finish-id" in notice and "closed here" in notice
    assert "refused" in notice and "harness work sync" in notice
    before = _state(state)["calls"].count("issue move")
    _set(state, lost=False, refuse={})
    # The version refusal proves the old request did nothing. Only our note remains.
    settled = work.sync_work(cfg, ws, actor, refresh_remote=False, now=44200)
    assert settled["ok"] and settled["synced_items"] == 1
    assert before == 2 == _state(state)["calls"].count("issue move")
    assert _state(state)["calls"].count("issue comment") == 1


def test_ticket_answer_sync_wins_the_race_to_acknowledge(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env, lost=False)
    move = colophon_tickets.move_issue

    def before_ack(*args: Any, **kw: Any) -> None:
        move(*args, **kw)
        monkeypatch.setattr(colophon_tickets, "move_issue", move)
        assert work.sync_work(cfg, ws, actor, refresh_remote=False)["synced_items"] == 1

    monkeypatch.setattr(colophon_tickets, "move_issue", before_ack)
    result = work.done_work(cfg, ws, actor, work_id="DEMO-1", transition="done")
    assert result["comment_posted"] and result["released"]["radar_claims"] == 1
    assert _state(state)["calls"].count("issue move") == 2
    assert len(_state(state)["answers"]) == 1
    assert not work.read_summary(cfg, ws)


def test_ticket_answer_second_close_supersedes_unsent_offline_close(
    env: AnswerEnv,
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env, lost=False)
    _set(state, signed_out="unavailable")
    work.land_work(cfg, ws, actor, work_id="DEMO-1", note="First")
    work.done_work(cfg, ws, actor, work_id="DEMO-1", transition="done")
    _set(state, signed_out="")
    assert work.sync_work(cfg, ws, actor, refresh_remote=False)["ok"]
    assert work.sync_work(cfg, ws, actor, refresh_remote=False)["ok"]
    assert not work.read_summary(cfg, ws)
    assert _state(state)["calls"].count("issue move") == 1
    assert "issue comment" not in _state(state)["calls"]
    with work.open_db(cfg, ws) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM work_events WHERE kind='ticket_superseded'"
            ).fetchone()[0]
            == 1
        )


def _sync(env: AnswerEnv, now: int = 1960) -> dict[str, Any]:
    cfg, ws, actor, _, _ = env
    return work.sync_work(cfg, ws, actor, refresh_remote=False, now=now)


def _closed(env: AnswerEnv) -> dict[str, Any]:
    cfg, ws, actor, _, _ = env
    return work.done_work(cfg, ws, actor, work_id="DEMO-1", transition="done", now=1000)


@pytest.mark.parametrize(
    "reason",
    [
        "Done: a verdict comment is needed",
        "a Task needs priority",
        "DEMO-1 was deleted; ask an admin",
        "No issue DEMO-1 that you can see.",
        "DEMO is archived; an admin can restore it",
        "this workspace's plan does not include tickets",
    ],
)
def test_recovery_refusal_shows_the_services_sentence(
    env: AnswerEnv, reason: str
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env)
    _set(state, refuse={"issue move": reason})
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        _closed(env)
    assert caught.value.reason == reason
    assert (
        work.get_contract_spec(cfg, ws, actor, work_id="DEMO-1")["item"]["status"]
        == "in_progress"
    )
    assert radar.active_claims(cfg, ws)[0]


def test_recovery_already_there_posts_only_the_comment(env: AnswerEnv) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    issues = _state(state)["issues"]
    issues["DEMO-1"].update(status="done", transitions=[])
    _set(state, issues=issues)
    result = _closed(env)
    assert result["comment_posted"] and not result["transitioned_to"]
    saved = _state(state)
    assert "issue move" not in saved["calls"]
    text = saved["issues"]["DEMO-1"]["comments"]["items"][0]["body"]
    assert re.search(r"\bRef [a-f0-9]{12}\b", text)
    assert next(iter(saved["answers"])) not in text


def test_recovery_version_refusal_permits_a_fresh_move(env: AnswerEnv) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    _set(state, refuse={"issue move": "could not reach the service"})
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    issues["DEMO-1"].update(version=9)
    _set(state, issues=issues, refuse={}, history=[dict(version=9, kind="commented")])
    first = _sync(env, 1001)
    assert not first["ok"] and "changed since" in str(first)
    # History proves the newer version was a comment. A stale refusal needs no comment lookup.
    del issues["DEMO-1"]["comments"]
    _set(state, issues=issues)
    assert _sync(env, 1002)["ok"]
    assert len(_state(state)["answers"]) == 1
    assert _state(state)["issues"]["DEMO-1"]["version"] == 10


def test_recovery_deleted_comment_and_deliberate_reopen_stay_open(
    env: AnswerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, _, _, state = env
    _answer_item(env)
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    assert issues["DEMO-1"]["version"] == 9
    issues["DEMO-1"].update(
        version=11,
        status="in_progress",
        transitions=[dict(id="finish-id", to="done")],
        comments={"items": [], "total": 0, "next": None},
    )
    history = [
        {
            "version": 11,
            "kind": "transitioned",
            "changes": {"transition": {"to": "reopen"}},
        },
        {"version": 10, "kind": "comment_deleted", "changes": {"comment": {"id": "c"}}},
        {
            "version": 9,
            "kind": "transitioned",
            "changes": {"transition": {"to": "finish-id"}, "comment": {"id": "c"}},
        },
    ]
    _set(state, person="other", issues=issues, history=history)
    assert not _sync(env, 1001)["ok"]
    assert "issue history" not in _state(state)["calls"]
    blocked = _sync(env)
    assert not blocked["ok"] and "in_progress" in str(blocked)
    saved = _state(state)
    assert (
        saved["calls"].count("issue history") == 1
        and saved["calls"].count("issue move") == 1
    )
    assert saved["issues"]["DEMO-1"]["status"] == "in_progress"
    notice = (work.read_summary(cfg, ws) or {})["waiting_tickets"][0]
    found = re.search(r"--settle ([a-f0-9]{12})", notice)
    assert found and found.group(1) in str(blocked)
    _set(state, signed_out="unavailable")
    calls = _state(state)["calls"]
    command = [
        "work",
        "--workspace",
        str(ws),
        "sync",
        "--settle",
        found.group(1),
        "--note",
        "Checked the reopen",
        "--json",
    ]
    assert harness_cli.main(command) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert _state(state)["calls"] == calls
    assert not work.read_summary(cfg, ws)
    with work.open_db(cfg, ws) as db:
        event = dict(
            db.execute("SELECT * FROM work_events ORDER BY id DESC LIMIT 1").fetchone()
        )
        assert "Checked the reopen" in str(event) and "thread-reasons-1" in str(event)


@pytest.mark.parametrize(
    "change", ["same", "other_change", "history_missing", "found", "comment_deleted"]
)
def test_recovery_other_sender_after_sixteen_minutes(
    env: AnswerEnv, change: str
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env, lost=change in ("found", "comment_deleted"))
    if change not in ("found", "comment_deleted"):
        _set(state, refuse={"issue move": "could not reach service"})
    if change == "comment_deleted":
        work.done_work(cfg, ws, actor, work_id="DEMO-1", now=1000)
    else:
        _closed(env)
    issues = _state(state)["issues"]
    if change in ("other_change", "history_missing"):
        issues["DEMO-1"].update(version=9)
    if change == "comment_deleted":
        issues["DEMO-1"].update(
            version=10, comments={"items": [], "total": 0, "next": None}
        )
    _set(
        state,
        issues=issues,
        person="other",
        refuse={},
        lost=False,
        history=[
            {"version": 9, "kind": "commented", "changes": {"comment": {"id": "other"}}}
        ]
        if change == "other_change"
        else [],
    )
    if change != "found":
        assert not _sync(env, 1001)["ok"]
        assert not _state(state)["calls"].count("issue history")
    result = _sync(env)
    assert result["ok"] is (change != "history_missing")
    saved = _state(state)
    assert len(saved.get("answers", {})) == (
        0 if change == "history_missing" else 2 if change == "comment_deleted" else 1
    )
    assert saved["calls"].count("issue history") == int(
        change in ("other_change", "history_missing")
    )
    if change == "found":
        assert saved["calls"].count("issue move") == 1


@pytest.mark.parametrize("found", [True, False])
def test_recovery_older_land_uses_exact_text(env: AnswerEnv, found: bool) -> None:
    cfg, ws, _, _, state = env
    _answer_item(env, lost=False)
    issues = _state(state)["issues"]
    issues["DEMO-1"]["comments"].update(
        items=[
            {
                "body": "old close" if found else "old close for another item",
                "created_at": "1970-01-01T00:16:41Z",
            }
        ],
        total=1,
    )
    _set(state, issues=issues)
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE work_items SET status='done',pending_sync_json=?,synced=0",
            (
                json.dumps(
                    [
                        {
                            "op": "land",
                            "op_id": "older",
                            "transition": "done",
                            "body": "old close",
                            "ts": 1000,
                        }
                    ]
                ),
            ),
        )
    assert _sync(env)["ok"]
    assert _state(state)["calls"].count("issue move") == int(not found)
    assert not work.read_summary(cfg, ws)


def test_recovery_no_ticket_no_session_reminder(env: AnswerEnv) -> None:
    cfg, ws, actor, _, _ = env
    item = work.start_work(cfg, ws, actor, title="Local", offline=True)["item"]
    assert not work.done_work(cfg, ws, actor, work_id=item["id"])["ticket_delivery"]
    assert not work.read_summary(cfg, ws)
    assert not work.status_work(cfg, ws, actor, include_remote=False)["waiting_tickets"]


@pytest.mark.parametrize("lost", [True, False])
def test_recovery_reopen_then_close_does_not_send_the_old_move(
    env: AnswerEnv, lost: bool
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env)
    if not lost:
        _set(state, signed_out="unavailable")
    _closed(env)
    _set(state, signed_out="", lost=False)
    work.start_work(cfg, ws, actor, ticket_key="DEMO-1", offline=True, now=1001)
    work.done_work(cfg, ws, actor, work_id="DEMO-1", transition="done", now=1002)
    assert _sync(env)["ok"]
    assert _sync(env, 1961)["ok"]
    assert not work.read_summary(cfg, ws)
    calls = _state(state)["calls"]
    assert calls.count("issue move") == 1 and calls.count("issue comment") == int(lost)
    if not lost:
        with work.open_db(cfg, ws) as db:
            assert db.execute(
                "SELECT 1 FROM work_events WHERE kind LIKE '%superseded%'"
            ).fetchone()


def test_recovery_cli_pages_only_until_first_attempt(
    env: AnswerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, _, _, state = env
    cfg.home.mkdir(exist_ok=True)  # The stdio client starts in the caller's home.
    _answer_item(env)
    _closed(env)
    issues = _state(state)["issues"]
    page = issues["DEMO-1"]["comments"]
    saved = page["items"][0]
    page.update(
        items=[{"body": "a more recent comment", "created_at": "1970-01-02T00:00:00Z"}]
        * 10,
        total=13,
        next="older",
    )
    _set(
        state,
        person="other",
        issues=issues,
        pages={
            "older": {"comments": [saved], "next": "too-far"},
            "too-far": {"comments": [], "next": None},
        },
    )
    assert harness_cli.main(["work", "sync", "--workspace", str(ws), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["synced_items"] == 1
    assert not work.read_summary(cfg, ws)
    calls = _state(state)["calls"]
    assert calls.count("older") == 1 and "too-far" not in calls
    assert calls.count("issue move") == 1 and "issue history" not in calls


def test_recovery_settle_is_local_owned_and_exact(env: AnswerEnv) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env)
    _closed(env)
    with work.open_db(cfg, ws, write=True) as db:
        ops = json.loads(
            db.execute("SELECT pending_sync_json FROM work_items").fetchone()[0]
        )
        ref = ops[0]["ref"]
        ops.append({"op": "comment", "body": "other"})
        db.execute("UPDATE work_items SET pending_sync_json=?", (json.dumps(ops),))
    before = _state(state)["calls"]
    for owner, key, note in [
        (radar.Actor("someone", "codex", True), ref, "checked"),
        (actor, ref, ""),
        (actor, "missing", "x"),
        (actor, ref, FAKE_SECRET),
    ]:
        with pytest.raises(HarnessError):
            work.sync_work(cfg, ws, owner, settle=key, note=note)
    assert work.sync_work(cfg, ws, actor, settle=ref, note="checked")["ok"]
    assert _state(state)["calls"] == before
    with work.open_db(cfg, ws) as db:
        row = db.execute("SELECT pending_sync_json,synced FROM work_items").fetchone()
        assert json.loads(row[0]) == ops[1:] and not row[1]
    with pytest.raises(HarnessError):
        work.sync_work(cfg, ws, actor, settle=ref, note="again")


def _transition(
    version: int, before: str, after: str, at: str = "1970-01-01T00:16:42Z"
) -> dict[str, Any]:
    return dict(
        version=version,
        kind="transitioned",
        at=at,
        changes={
            "status": {"from": before, "to": after},
            "transition": {"to": "finish-id" if after == "done" else after},
        },
    )


def _old_close(env: AnswerEnv) -> None:
    cfg, ws, *_ = env
    op = dict(
        op="land", op_id="legacy-close", ts=1000, transition="done", body="same words"
    )
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE work_items SET status='done',pending_sync_json=?,synced=0",
            (json.dumps([op]),),
        )


@pytest.mark.parametrize("case", ["u2", "u3", "u5", "u6"])
def test_late_close_never_overrides_reopening(env: AnswerEnv, case: str) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    issues = _state(state)["issues"]
    if case == "u2":
        issues["DEMO-1"].update(status="done", status_category="done", transitions=[])
        _set(
            state,
            issues=issues,
            refuse={"issue comment": "could not reach the service"},
        )
    elif case == "u3":
        _old_close(env)
    elif case == "u5":
        _set(state, refuse={"issue move": "could not reach the service"})
    else:
        _set(state, signed_out="unavailable")
    if case != "u3":
        assert _closed(env)["queued_sync"]
    history = [
        _transition(10, "done", "in_progress"),
        _transition(9, "in_progress", "done"),
    ]
    if case == "u3":
        history.insert(0, _transition(11, "done", "in_progress"))
        history[1] = dict(version=10, kind="comment_deleted", at="1970-01-01T00:16:41Z")
    issues["DEMO-1"].update(
        version=history[0]["version"],
        status="in_progress",
        status_category="in_progress",
        transitions=[dict(id="finish-id", to="done")],
    )
    _set(
        state,
        issues=issues,
        history=history,
        signed_out="",
        refuse={},
        person="other" if case == "u2" else "p-1",
    )
    if case == "u5":
        assert "changed since" in str(_sync(env, 1003))
    before = len(_state(state)["calls"])
    result = _sync(env)
    saved = _state(state)
    assert saved["issues"]["DEMO-1"]["status"] == "in_progress"
    assert "issue move" not in saved["calls"][before:]
    if case == "u2":
        assert result["ok"] and saved["calls"].count("issue comment") == 2
        assert "issue history" not in saved["calls"]
    else:
        assert (
            not result["ok"]
            and "--settle" in str(result)
            and "done to in_progress" in str(result)
        )
        assert saved["calls"].count("issue history") == 1


def test_late_close_u4_old_text_before_this_close_is_not_evidence(
    env: AnswerEnv,
) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    _old_close(env)
    issues = _state(state)["issues"]
    issues["DEMO-1"]["comments"].update(
        items=[dict(body="same words", created_at="1970-01-01T00:16:39Z")], total=1
    )
    _set(
        state,
        issues=issues,
        history=[_transition(8, "done", "in_progress", "1970-01-01T00:16:39Z")],
    )
    assert _sync(env)["ok"]
    assert _state(state)["issues"]["DEMO-1"]["status"] == "done"
    assert _state(state)["calls"].count("issue move") == 1


def test_late_close_u10_nonowner_gets_an_audited_command(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env)
    _closed(env)
    notice = (work.read_summary(cfg, ws) or {})["waiting_tickets"][0]
    assert actor.thread_id in notice
    match = re.search(r"--settle ([a-f0-9]{12})", notice)
    assert match
    monkeypatch.setenv("T3CODE_THREAD_ID", "other-thread")
    example = shlex.split(
        notice[notice.index("harness work sync --settle") :].removesuffix(".")
    )
    assert example[-2:] == ["--note", "reason"]
    cmd = [*example[1:-1], "Reviewed by hand", "--workspace", str(ws)]
    calls = _state(state)["calls"]
    assert harness_cli.main(cmd) != 0
    printed = capsys.readouterr().out
    for part in (
        "harness work sync",
        actor.thread_id,
        match.group(1),
        "--allow-cross-thread",
        "--note",
        "Reviewed by hand",
    ):
        assert part in printed
    with work.open_db(cfg, ws) as db:
        assert not db.execute(
            "SELECT id FROM work_events WHERE kind='cross_thread'"
        ).fetchone()
    printed_command = shlex.split(printed[printed.index("harness work sync") :])
    assert harness_cli.main(printed_command[1:]) == 0
    assert _state(state)["calls"] == calls
    with work.open_db(cfg, ws) as db:
        assert tuple(
            db.execute("SELECT status,thread_id,synced FROM work_items").fetchone()
        ) == ("done", actor.thread_id, 1)
        record = json.loads(
            db.execute(
                "SELECT meta_json FROM work_events WHERE kind='cross_thread'"
            ).fetchone()[0]
        )
        assert record == {
            "by": "other-thread",
            "command": "sync --settle",
            "override": True,
        }
        note = db.execute(
            "SELECT summary FROM work_events WHERE kind='ticket_settled'"
        ).fetchone()[0]
        assert note == "Reviewed by hand"


@pytest.mark.parametrize(
    "event", ["u8", "u11", "gap", "invalid", "unknown", "timeout", "truncated"]
)
def test_late_close_checks_the_entire_interval_once(env: AnswerEnv, event: str) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    _set(state, refuse={"issue move": "could not reach the service"})
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    rows: list[dict[str, Any]] = [
        dict(version=10, kind="linked"),
        _transition(9, "todo", "in_progress"),
    ]
    if event == "u8":
        rows[1] = dict(version=9, kind="linked")
    elif event == "gap":
        rows[1]["version"] = 8
    elif event == "invalid":
        del rows[1]["changes"]["status"]["from"]
    elif event == "unknown":
        del rows[1]["changes"]["status"]
    elif event == "truncated":
        rows = [dict(version=version, kind="linked") for version in range(209, 9, -1)]
    issues["DEMO-1"].update(version=rows[0]["version"])
    _set(
        state,
        person="other",
        issues=issues,
        history=rows,
        refuse={"issue history": "could not reach the service"}
        if event == "timeout"
        else {},
    )
    before = _state(state)["calls"].count("issue move")
    result = _sync(env)
    sent = event == "u8"
    assert result["ok"] == sent
    assert _state(state)["calls"].count("issue move") == before + int(sent)
    assert _state(state)["calls"].count("issue history") == 1
    if not sent:
        assert "--settle" in str(result)
        assert ("todo to in_progress" if event == "u11" else "history") in str(result)


@pytest.mark.parametrize("date", [None, "", "1970-01-01", "bad"])
def test_late_close_an_undated_old_comment_proves_nothing(
    env: AnswerEnv, date: str | None
) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    _old_close(env)
    issues = _state(state)["issues"]
    comment = {"body": "same words"}
    if date is not None:
        comment["created_at"] = date
    issues["DEMO-1"]["comments"].update(items=[comment], total=1)
    _set(state, issues=issues)
    result = _sync(env)
    assert not result["ok"] and "--settle legacy-close" in str(result)
    assert "issue move" not in _state(state)["calls"]
    assert not result["synced_items"]


@pytest.mark.parametrize("event", ["changed_destination", "earlier_reopen"])
def test_late_close_checks_the_resolved_destination(env: AnswerEnv, event: str) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    _set(state, refuse={"issue move": "could not reach the service"})
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    rows = [
        dict(version=11, kind="linked"),
        _transition(10, "done", "in_progress"),
        _transition(9, "in_progress", "done"),
    ]
    if event == "changed_destination":
        issues["DEMO-1"].update(
            transitions=[dict(id="finish-id", to="archived", to_category="done")]
        )
        rows = []
    else:
        issues["DEMO-1"].update(version=11)
    _set(state, person="other", issues=issues, history=rows, refuse={})
    result = _sync(env)
    assert not result["ok"] and "--settle" in str(result)
    assert (
        "destination changed"
        if event == "changed_destination"
        else "done to in_progress"
    ) in str(result)
    assert _state(state)["calls"].count("issue move") == 1
    assert _state(state)["calls"].count("issue history") == int(
        event == "earlier_reopen"
    )


@pytest.mark.parametrize("stop", ["none", "after_create", "between_pages"])
def test_status_policy_offline_start_then_close(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    cfg, ws, actor, _, state = env
    started = work.start_work(
        cfg, ws, actor, title="Offline", project_key="DEMO", offline=True, now=990
    )
    wid = started["item"]["id"]
    work.done_work(cfg, ws, actor, work_id=wid, transition="done", now=1000)
    _set(state, remember_create=True, remember=True)
    if stop == "after_create":
        with monkeypatch.context() as patch:
            patch.setattr(
                colophon_tickets, "view_issue", Mock(side_effect=KeyboardInterrupt)
            )
            with pytest.raises(KeyboardInterrupt):
                _sync(env, 1001)
    if stop == "between_pages":
        assert work.sync_work(cfg, ws, actor, limit=1, now=1001, refresh_remote=False)[
            "ok"
        ]
    assert _sync(env, 1002)["ok"]
    saved = _state(state)
    assert len(saved["creates"]) == len(saved["issues"]) == 1
    assert saved["issues"]["DEMO-1"]["status"] == "done"
    assert saved["calls"].count("issue create") == 1 + int(stop == "after_create")
    assert saved["calls"].count("issue move") == 1
    assert not work.read_summary(cfg, ws)


@pytest.mark.parametrize("offered", [True, False])
def test_status_policy_u14_hold_requires_a_new_decision(
    env: AnswerEnv, offered: bool
) -> None:
    cfg, ws, actor, _, state = env
    _answer_item(env, lost=False)
    _set(state, signed_out="unavailable")
    _closed(env)
    issues = _state(state)["issues"]
    issues["DEMO-1"].update(version=9, status="on_hold")
    if not offered:
        issues["DEMO-1"]["transitions"] = []
    _set(
        state,
        issues=issues,
        signed_out="",
        history=[
            _transition(9, "in_progress", "on_hold"),
            dict(version=8, kind="linked", at="1970-01-01T00:16:39Z"),
        ],
    )
    result = _sync(env)
    assert not result["ok"] and not _state(state).get("answers")
    notice = result["error_details"][0]["hints"][0]
    for part in (
        "in_progress to on_hold" if offered else "move unavailable",
        "ticket now on_hold",
        "by hand",
        "--settle",
        "close again",
    ):
        assert part in notice
    assert notice in (work.read_summary(cfg, ws) or {})["waiting_tickets"]
    ref = re.search(r"--settle ([a-f0-9]{12})", notice)
    assert ref
    assert work.sync_work(
        cfg, ws, actor, settle=ref.group(1), note="Reviewed the hold"
    )["ok"]
    if not offered:
        assert not work.read_summary(cfg, ws)
        return
    again = work.done_work(
        cfg, ws, actor, work_id="DEMO-1", transition="done", now=2000
    )
    assert again["transitioned_to"] == "finish-id"
    assert _state(state)["calls"].count("issue move") == 1


@pytest.mark.parametrize("gap", [True, False])
def test_status_policy_u16_decision_batch_does_not_move_the_ticket(
    env: AnswerEnv, gap: bool
) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    _set(state, refuse={"issue move": "could not reach the service"})
    _closed(env)
    issues = _state(state)["issues"]
    issues["DEMO-1"]["version"] = 13
    history = [
        dict(
            version=i,
            kind=f"decision_{name}",
            changes={"decision": {"id": "a", "version": i - 8}},
        )
        for i, name in enumerate(
            ("requested", "answered", "cancelled", "superseded", "acknowledged"), 9
        )
    ]
    if gap:
        del history[2]
    _set(state, issues=issues, refuse={}, person="other", history=history[::-1])
    result = _sync(env)
    assert result["ok"] is not gap
    assert _state(state)["calls"].count("issue history") == 1
    assert _state(state)["calls"].count("issue move") == 1 + int(not gap)


@pytest.mark.parametrize("case", ["u21", "u17", "expired"])
def test_followup_done_only_replaces_the_missing_comment(
    env: AnswerEnv, case: str
) -> None:
    cfg, ws, _, _, state = env
    _answer_item(env, lost=case != "u21")
    if case == "u21":
        _set(state, refuse={"issue move": "could not reach the service"})
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    ticket = issues["DEMO-1"]
    history = [_transition(9, "in_progress", "done")]
    if case != "u21":
        # Our move arrived at v9, then its comment was deleted at v10.
        assert ticket["status"] == "done" and len(ticket["comments"]["items"]) == 1
        ticket.update(version=10, comments=dict(items=[], total=0, next=None))
        history.insert(0, dict(version=10, kind="comment_deleted"))
    else:
        # The request never arrived. A person moved the ticket to Done instead.
        assert not _state(state).get("answers")
        ticket.update(status="done", status_category="done", version=9, transitions=[])
    _set(state, issues=issues, history=history, refuse={}, lost=False)
    if case != "expired":
        _set(state, person="other")
        assert not _sync(env, 1001)["ok"]
        assert "issue comment" not in _state(state)["calls"]
    now = 44200 if case == "expired" else 1960
    result = _sync(env, now)
    assert result["ok"] and result["synced_items"] == 1 and "by hand" not in str(result)
    assert _sync(env, now + 1)["synced_items"] == 0 and not work.read_summary(cfg, ws)
    saved = _state(state)
    assert saved["calls"].count("issue move") == 1
    assert saved["calls"].count("issue comment") == 1
    assert "issue history" not in saved["calls"]
    assert len(saved["issues"]["DEMO-1"]["comments"]["items"]) == 1


@pytest.mark.parametrize(
    "status, version", [("cancelled", 9), (None, 9), ("done", 7), ("done", None)]
)
def test_followup_an_unclear_answer_does_not_prove_the_saved_destination(
    env: AnswerEnv, status: str | None, version: int | None
) -> None:
    *_, state = env
    _answer_item(env, lost=False)
    _set(state, refuse={"issue move": "could not reach the service"})
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    issues["DEMO-1"].update(
        status=status, status_category="done", transitions=[], version=version
    )
    _set(state, issues=issues, refuse={}, person="other")
    result = _sync(env)
    assert not result["ok"] and "--settle" in str(result)
    assert _state(state)["calls"].count("issue move") == 1
    assert "issue comment" not in _state(state)["calls"]


@pytest.mark.parametrize("gap", [True, False])
def test_followup_u22_original_sender_does_not_inherit_the_last_instruction(
    env: AnswerEnv, gap: bool
) -> None:
    cfg, ws, _, _, state = env
    _answer_item(env, lost=False)
    _set(state, refuse={"issue move": "could not reach the service"})
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    issues["DEMO-1"]["version"] = 9
    _set(
        state,
        issues=issues,
        person="other",
        history=[],
        refuse={} if gap else {"issue history": "could not reach the service"},
    )
    blocked = _sync(env)
    assert not blocked["ok"]
    if gap:
        assert "by hand" in str(blocked)
    _set(state, person="p-1", refuse={}, history=[dict(version=9, kind="commented")])
    result = _sync(env, 1961)
    assert not result["ok"] and "changed since" in str(result)
    notice = (work.read_summary(cfg, ws) or {})["waiting_tickets"][0]
    assert "by hand" not in str(result) and "by hand" not in notice
    assert "Run harness work sync." in notice and "refused" in notice
    assert _sync(env, 1962)["ok"]
    assert not work.read_summary(cfg, ws)


@pytest.mark.parametrize("timeout", [False, True])
def test_followup_u18_failed_history_read_only_asks_for_retry(
    env: AnswerEnv, monkeypatch: pytest.MonkeyPatch, timeout: bool
) -> None:
    cfg, ws, _, _, state = env
    _answer_item(env, lost=False)
    _set(state, signed_out="unavailable")
    assert _closed(env)["queued_sync"]
    issues = _state(state)["issues"]
    issues["DEMO-1"]["version"] = 9
    history = [
        dict(version=9, kind="commented", at="1970-01-01T00:16:42Z"),
        *_state(state)["history"],
    ]
    _set(
        state,
        issues=issues,
        history=history,
        signed_out="",
        refuse={"issue history": "could not reach the service"},
    )
    run = colophon_tickets._run_colophon  # pyright: ignore[reportPrivateUsage]

    def limited(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["issue", "history"]:
            raise HarnessError("colophon_timeout")
        return run(args, **kwargs)

    with monkeypatch.context() as patch:
        if timeout:
            patch.setattr(colophon_tickets, "_run_colophon", limited)
        first = _sync(env)
    assert not first["ok"] and "issue move" not in _state(state)["calls"]
    notice = (work.read_summary(cfg, ws) or {})["waiting_tickets"][0]
    assert "by hand" not in str(first) and "by hand" not in notice
    assert "history" in notice and "Run harness work sync." in notice
    _set(state, refuse={})
    assert _sync(env, 1961)["ok"]
    assert _state(state)["calls"].count("issue move") == 1


def test_followup_u25_offline_close_prints_the_same_notice_as_the_brief(
    env: AnswerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _, state = env
    work.start_work(cfg, ws, actor, title="Online", project_key="DEMO")
    _set(state, signed_out="unavailable")
    wid = work.start_work(
        cfg, ws, actor, title="Offline", offline=True, project_key="DEMO"
    )["item"]["id"]
    assert harness_cli.main(["work", "done", wid, "--workspace", str(ws)]) == 0
    printed = capsys.readouterr().out
    notice = (work.read_summary(cfg, ws) or {})["waiting_tickets"][0]
    assert wid in notice and "waiting for the ticket service" in notice
    assert notice in printed
    assert (
        notice
        in work.status_work(cfg, ws, actor, include_remote=False)["waiting_tickets"]
    )
