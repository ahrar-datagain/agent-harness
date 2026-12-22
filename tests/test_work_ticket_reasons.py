"""A refused ticket call shows Colophon's own reason, screened and bounded, in text and under --json."""

from __future__ import annotations

import ast
import json
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import onboarding, workflow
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
from collections.abc import Callable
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
