"""A refused ticket call shows Colophon's own reason, screened and bounded, in text and under --json."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import colophon_tickets, leak, paths, radar, work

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

if db["signed_out"]:
    sys.stderr.write("error: " + db["signed_out"] + "\\n")
    sys.exit(1)
if name in db["refuse"]:
    sys.stderr.write("error: " + db["refuse"][name] + "\\n")
    sys.exit(1)
if name == "whoami --json":
    print(json.dumps({{
        "workspace": {{"id": "ws-uuid-1", "subdomain": "example-cloud"}},
        "person": {{"id": "p-1", "name": "Test Owner", "role": "owner"}},
        "scopes": ["tickets", "projects"],
        "tickets": {{"contract": "1"}},
    }}))
elif name == "project list":
    for p in db["projects"]:
        print(f"{{p['key']:<10}} {{p['role']:<9}} {{p['name']}}")
elif name == "issue list":
    proj = args[args.index("--project") + 1] if "--project" in args else ""
    print(json.dumps([v for v in db["issues"].values() if not proj or v["project"] == proj]))
elif name == "issue view":
    issue = db["issues"].get(args[2])
    if not issue:
        sys.stderr.write("error: No issue " + args[2] + " that you can see.\\n")
        sys.exit(1)
    print(json.dumps(issue))
elif name == "issue create":
    proj = args[args.index("--project") + 1]
    key = f"{{proj}}-{{db['next_num']}}"
    db["next_num"] += 1
    db["issues"][key] = {{
        "key": key, "project": proj, "summary": args[args.index("--summary") + 1],
        "status": "in_progress", "status_category": "in_progress", "version": 1,
        "transitions": [{{"id": "done", "name": "Done", "to": "done", "to_category": "done"}}],
    }}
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
                    [
                        {"op_id": "c-1", "op": "comment", "body": "a note", "ts": 1},
                        {
                            "op_id": "l-1",
                            "op": "land",
                            "body": "landed",
                            "transition": "done",
                            "ts": 2,
                        },
                    ]
                ),
                key,
            ),
        )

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
    # As before, the land goes through with a plain comment; now it says the move was not made, and why.
    assert landed["ok"] is True and landed["transitioned_to"] == ""
    assert landed["comment_posted"] is True and _state(state_file)["moves"] == []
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
