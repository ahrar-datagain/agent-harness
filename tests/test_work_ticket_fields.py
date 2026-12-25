"""A work item reaches Colophon whatever its issue type requires, once, and never as a second ticket.

The stand-in ticket CLI below follows the Colophon server's rules as read on 2026-12-21: a type can require
fields, a refused create stores nothing under its idempotency key, the same key with the same request
returns the first answer, and the same key with a changed request is refused.
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import colophon_tickets, paths, radar, work
from harness_core.errors import HarnessError

FAKE_SECRET = "".join(["AK", "IA", "98765432", "10ABCDEF"])
WIDGET_CONFIG: dict[str, Any] = {
    "project": {"key": "DEMO"},
    "issue_types": [
        {"id": "group", "name": "Group", "level": 1, "subtask": False, "required": []},
        {
            "id": "widget",
            "name": "Widget",
            "level": 0,
            "subtask": False,
            "required": ["severity", "parent"],
        },
        {"id": "chore", "name": "Chore", "level": 0, "subtask": False, "required": []},
        {
            "id": "sized",
            "name": "Sized",
            "level": 0,
            "subtask": False,
            "required": ["estimate", "labels", "assignee"],
        },
    ],
    "fields": [
        {
            "id": "severity",
            "name": "Severity",
            "type": "select",
            "options": [{"id": "low"}, {"id": "normal"}, {"id": "high"}],
        },
        {"id": "area", "name": "Area", "type": "text", "required_for": ["chore"]},
    ],
}
PLAIN_CONFIG: dict[str, Any] = {
    "project": {"key": "OTHER"},
    "issue_types": [
        {"id": "task", "name": "Task", "level": 0, "subtask": False, "required": []}
    ],
    "fields": [],
}


def _fake_colophon(tmp_path: Path) -> tuple[Path, Path]:
    state_file = tmp_path / "ticket_state.json"
    state_file.write_text(
        json.dumps(
            {
                "signed_out": "",
                "refuse": {},
                "lose_answer": False,
                "swap_description": False,
                "calls": [],
                "creates": [],
                "keys": {},
                "next_num": 1,
                "projects": [
                    {"key": "DEMO", "role": "admin", "name": "Demo App"},
                    {"key": "OTHER", "role": "admin", "name": "Other App"},
                ],
                "config": {"DEMO": WIDGET_CONFIG, "OTHER": PLAIN_CONFIG},
                "issues": {},
            }
        ),
        encoding="utf-8",
    )
    script = tmp_path / "fake-colophon"
    script.write_text(
        f"""#!{sys.executable}
import json, os, re, sys
from pathlib import Path

STATE = Path({str(state_file)!r})
db = json.loads(STATE.read_text(encoding="utf-8"))
args = sys.argv[1:]
name = " ".join(args[:2])
db["calls"].append(name)

def save():
    STATE.write_text(json.dumps(db), encoding="utf-8")

def refuse(sentence):
    save()
    sys.stderr.write("error: " + sentence + "\\n")
    sys.exit(1)

def flag(flag_name, default=""):
    return args[args.index(flag_name) + 1] if flag_name in args else default

def is_conversation(text):
    # As `isConversation` in the client's cli.ts, version 0.20.0.
    try:
        c = json.loads(text)
    except ValueError:
        return False
    if not isinstance(c, dict):
        return False
    segment = lambda x: isinstance(x, str) and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._:-]{{0,199}}", x)
    if c.get("kind") == "t3":
        return segment(c.get("environment_id")) and segment(c.get("thread_id")) and len(c) == 3
    provider = c.get("provider")
    return (c.get("kind") == "native" and isinstance(provider, str) and re.fullmatch("[a-z0-9][a-z0-9._-]{{0,39}}", provider)
            and segment(c.get("session_id")) and ("device" not in c or segment(c["device"]))
            and set(c) <= {{"kind", "provider", "session_id", "device"}})

save()
made_in = flag("--created-in") or os.environ.get("COLOPHON_CONVERSATION", "").strip()
if name == "issue create" and made_in and not is_conversation(made_in):
    # Before anything is sent: no key is used up by it.
    where = "--created-in" if "--created-in" in args else "COLOPHON_CONVERSATION"
    refuse(where + " needs T3 or native conversation JSON. See colophon help.")
description_path = flag("--description-file")
description_text = Path(description_path).read_text(encoding="utf-8") if description_path else ""
if description_path and db["swap_description"]:
    # Leaves another file where the description was. The harness removes only the file it wrote, so
    # its tidy-up is refused after this program has answered.
    Path(description_path).rename(Path(description_path).with_name("moved.md"))
    Path(description_path).write_text("not the harness's file", encoding="utf-8")
if db["signed_out"]:
    refuse(db["signed_out"])
if name in db["refuse"]:
    refuse(db["refuse"][name])
if name == "whoami --json":
    print(json.dumps({{
        "workspace": {{"id": db.get("workspace_id", "ws-uuid-1"), "subdomain": "example-cloud"}},
        "person": {{"id": "p-1", "name": "Test Owner", "role": "owner"}},
        "scopes": ["tickets", "projects"],
        "tickets": {{"contract": "1"}},
    }}))
elif name == "project list":
    for p in db["projects"]:
        print(f"{{p['key']:<10}} {{p['role']:<9}} {{p['name']}}")
elif name == "project export":
    config = db["config"].get(args[2])
    if config is None:
        refuse("No project " + args[2] + " that you can see.")
    print(json.dumps(config))
elif name == "issue list":
    proj = flag("--project")
    print(json.dumps([v for v in db["issues"].values() if not proj or v["project"] == proj]))
elif name == "issue edit":
    print(json.dumps(db["issues"][args[2]]))
elif name == "issue view":
    issue = db["issues"].get(args[2])
    if not issue:
        refuse("No issue " + args[2] + " that you can see.")
    print(json.dumps(issue))
elif name == "issue create":
    proj = flag("--project")
    fields = {{}}
    for i, a in enumerate(args):
        if a == "--field":
            key, _, value = args[i + 1].partition("=")
            fields[key] = value
    request = {{
        "project": proj, "summary": flag("--summary"), "type": flag("--type"),
        "priority": flag("--priority"), "parent": flag("--parent"), "assignee": flag("--assignee"),
        "labels": flag("--labels"), "fields": fields, "created_in": made_in,
        "description": description_text,
    }}
    key = flag("--idempotency-key")
    db["creates"].append({{"key": key, "request": request, "args": [a for a in args if a != description_path]}})
    stored = db["keys"].get(key)
    if stored is not None:
        if stored["request"] != request:
            refuse("this Idempotency-Key was used for a different request; use a new key for a new request")
        save()
        print(json.dumps(stored["answer"]))
        sys.exit(0)
    config = db["config"].get(proj)
    if config is not None:
        types = config["issue_types"]
        wanted = request["type"]
        kind = next((t for t in types if wanted and (t["id"] == wanted or t["name"].lower() == wanted.lower())), None)
        if not wanted:
            kind = next((t for t in types if t["level"] == 0 and not t["subtask"]), None)
        if kind is None:
            refuse("type: no " + json.dumps(wanted))
        known = {{f["id"] for f in config["fields"]}}
        for field_id in fields:
            if field_id not in known:
                refuse(proj + " has no field " + json.dumps(field_id))
        required = list(kind["required"]) + [f["id"] for f in config["fields"] if kind["id"] in f.get("required_for", [])]
        builtin = {{"parent": request["parent"], "assignee": request["assignee"], "labels": request["labels"],
                   "priority": request["priority"], "description": request["description"].strip()}}
        missing = [r for r in required if not (builtin[r] if r in builtin else fields.get(r))]
        if missing:
            refuse("a " + kind["name"] + " needs " + ", ".join(missing))
    issue_key = f"{{proj}}-{{db['next_num']}}"
    db["next_num"] += 1
    answer = {{"key": issue_key, "project": proj, "summary": request["summary"], "status": "in_progress",
              "status_category": "in_progress", "version": 1, "transitions": []}}
    db["issues"][issue_key] = dict(answer, request=request)
    if key:
        db["keys"][key] = {{"request": request, "answer": answer}}
    save()
    if db.get("answer_delay"):
        # The ticket is made and recorded; the answer comes late.
        import time
        time.sleep(db["answer_delay"])
    if not db["lose_answer"]:
        print(json.dumps(answer))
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


Env = tuple[paths.HarnessPaths, Path, radar.Actor, Path, Path]

# What a start that makes a ticket asks. After that it says who works on it.
CREATED = ["whoami --json", "project export", "issue create"]


def _machine(t3_home: Path, number: str) -> None:
    (t3_home / "userdata").mkdir(parents=True, exist_ok=True)
    (t3_home / "userdata/environment-id").write_text(number, encoding="utf-8")


@pytest.fixture
def env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_agent_environment: None,
) -> Env:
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
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-fields-1")
    _machine(tmp_path / "home/.t3", "env-1")
    ws = tmp_path / "some_workspace"
    ws.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.com"),
        ("commit", "-q", "--allow-empty", "-m", "init"),
    ):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)
    return paths.resolve(), ws, radar.current_actor(), fake_bin, state_file


def _pending_ops(
    cfg: paths.HarnessPaths, ws: Path, work_id: str
) -> list[dict[str, Any]]:
    with work.open_db(cfg, ws, write=False) as conn:
        row = conn.execute(
            "SELECT pending_sync_json FROM work_items WHERE id=?", (work_id,)
        ).fetchone()
    return json.loads(row["pending_sync_json"])


def _item(cfg: paths.HarnessPaths, ws: Path, work_id: str) -> dict[str, Any]:
    with work.open_db(cfg, ws, write=False) as conn:
        row = conn.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
    return dict(row)


# ---------------------------------------------------------------- input checks


# ------------------------------------------------------------------ work start


def test_start_sends_what_the_type_requires_in_four_ticket_processes(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="DEMO",
        issue_type="Widget",
        parent="demo-7",
        fields=[("severity", "high")],
        labels=["triage", "web"],
        assignee="me",
        colophon_bin=str(fake_bin),
    )
    assert started["ok"] is True and started["item"]["id"] == "DEMO-1"
    assert started["item"]["synced"] is True and started["ticket_warnings"] == []
    state = _state(state_file)
    # The project key is known, so the project list is not read: sign-in, configuration, create.
    assert state["calls"] == [*CREATED, "issue edit"]
    request = state["issues"]["DEMO-1"]["request"]
    assert request["type"] == "Widget" and request["parent"] == "DEMO-7"
    assert request["fields"] == {"severity": "high"}
    assert request["labels"] == "triage,web" and request["assignee"] == "me"


def test_missing_required_fields_are_named_before_anything_is_sent_or_saved(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Fix the login form",
            project_key="DEMO",
            issue_type="widget",
            colophon_bin=str(fake_bin),
        )
    assert caught.value.code == "work_fields_required"
    assert caught.value.reason == "Widget in DEMO needs severity, parent"
    assert caught.value.hints == (
        "Nothing was sent or saved. Run the command again with:",
        "severity: --field severity=<value> (default: harness work config --project DEMO "
        "--default-field severity=<value>); one of: low, normal, high",
        "parent: --parent <KEY> (default: harness work config --project DEMO --default-parent <KEY>)",
    )
    state = _state(state_file)
    assert "issue create" not in state["calls"] and state["issues"] == {}
    assert work.status_work(cfg, ws, actor, include_remote=False)["local_items"] == []

    argv = ["work", "--workspace", str(ws), "--project", "DEMO", "start", "Fix it"]
    assert harness_cli.main([*argv, "--type", "Widget", "--json"]) == 1
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["code"] == "work_fields_required" and len(doc["hints"]) == 3
    assert captured.err.strip() == "error code=work_fields_required"
    assert harness_cli.main([*argv, "--type", "Widget"]) == 1
    text = capsys.readouterr().out
    assert "work start: FAILED (work_fields_required)" in text
    assert "    parent: --parent <KEY>" in text

    # With no --type Colophon uses the first level-0 type that is not a sub-task; so does the check.
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="No type",
            project_key="DEMO",
            colophon_bin=str(fake_bin),
        )
    assert caught.value.reason == "Widget in DEMO needs severity, parent"

    # A field given by its name counts, as it does for Colophon.
    by_name = work.start_work(
        cfg,
        ws,
        actor,
        title="Named field",
        project_key="DEMO",
        issue_type="Chore",
        fields=[("area", "sign-in")],
        colophon_bin=str(fake_bin),
    )
    assert by_name["item"]["synced"] is True


def test_a_create_that_times_out_is_saved_and_sync_finds_the_same_ticket(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    real_run = colophon_tickets._run_colophon  # pyright: ignore[reportPrivateUsage]

    def answer_lost(args: Any, **kwargs: Any) -> Any:
        done = real_run(args, **kwargs)
        if list(args[:2]) == ["issue", "create"]:
            raise HarnessError("colophon_timeout")
        return done

    monkeypatch.setattr(colophon_tickets, "_run_colophon", answer_lost)
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Tidy up",
        project_key="OTHER",
        colophon_bin=str(fake_bin),
        now=1000,
    )
    assert started["ok"] is True and started["create_failure"] is None
    assert started["item"]["synced"] is False and started["item"]["id"].startswith(
        "LOCAL-"
    )
    assert "the ticket may already exist" in started["warning"]
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]
    work_id = str(started["item"]["id"])
    (op,) = _pending_ops(cfg, ws, work_id)
    assert op["attempted_at"] == 1000 and op["op"] == "create_v2" and op["created_in"]

    monkeypatch.setattr(colophon_tickets, "_run_colophon", real_run)
    synced = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)
    assert synced["ok"] is True and synced["synced_items"] == 1
    state = _state(state_file)
    # One ticket: the replay carried the same key and the same request, and got the first answer.
    assert list(state["issues"]) == ["OTHER-1"]
    assert state["creates"][0]["key"] == state["creates"][1]["key"]
    assert state["creates"][0]["request"] == state["creates"][1]["request"]
    assert _item(cfg, ws, work_id)["colophon_key"] == "OTHER-1"


def test_a_leaking_field_value_is_refused_by_name_before_it_is_stored_or_sent(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    for offline in (True, False):
        with pytest.raises(HarnessError) as caught:
            work.start_work(
                cfg,
                ws,
                actor,
                title="Rotate",
                project_key="DEMO",
                fields=[("severity", f"see {FAKE_SECRET}")],
                offline=offline,
            )
        assert caught.value.code == "work_leak_detected"
        assert caught.value.detail["field"] == "field:severity"
        assert FAKE_SECRET not in str(caught.value)
    assert (
        harness_cli.main(
            ["work", "--workspace", str(ws), "--project", "DEMO", "config"]
            + ["--default-field", f"note=see {FAKE_SECRET}"]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert (
        "field=field:note" in captured.err
        and FAKE_SECRET not in captured.out + captured.err
    )
    with pytest.raises(HarnessError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Rotate",
            project_key="DEMO",
            fields=[(FAKE_SECRET, "x")],
            offline=True,
        )
    assert caught.value.code == "work_leak_detected"
    assert caught.value.detail["field"] == "field_id"
    assert "issue create" not in _state(state_file)["calls"]
    assert work.status_work(cfg, ws, actor, include_remote=False)["local_items"] == []
    assert not any(
        key.startswith("create_defaults:") for key in work.configure(cfg, ws)
    )


def test_an_interrupt_while_the_create_is_out_keeps_the_item(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    real_run = colophon_tickets._run_colophon  # pyright: ignore[reportPrivateUsage]

    def interrupted(args: Any, **kwargs: Any) -> Any:
        done = real_run(args, **kwargs)
        if list(args[:2]) == ["issue", "create"]:
            raise KeyboardInterrupt
        return done

    monkeypatch.setattr(colophon_tickets, "_run_colophon", interrupted)
    with pytest.raises(KeyboardInterrupt):
        work.start_work(
            cfg,
            ws,
            actor,
            title="Tidy up",
            project_key="OTHER",
            colophon_bin=str(fake_bin),
            now=1000,
        )
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]
    (saved,) = work.status_work(cfg, ws, actor, include_remote=False)["local_items"]
    assert saved["synced"] is False and saved["pending_sync"][0]["attempted_at"] == 1000
    # The command returns nothing, so it says on its way out that the item is kept and what settles it.
    assert capsys.readouterr().err == (
        f"warning work_item_saved_before_stop id={saved['id']}: its create may have reached Colophon. "
        "`harness work sync` settles it under the same key.\n"
    )

    # Starting it again finds the saved item and sends nothing; sync then finds the ticket that was made.
    monkeypatch.setattr(colophon_tickets, "_run_colophon", real_run)
    again = work.start_work(
        cfg, ws, actor, title="Tidy up", project_key="OTHER", colophon_bin=str(fake_bin)
    )
    assert again["resumed"] is True and again["item"]["id"] == saved["id"]
    assert len(_state(state_file)["creates"]) == 1
    assert work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)["ok"]
    state = _state(state_file)
    assert list(state["issues"]) == ["OTHER-1"]
    assert state["creates"][0]["key"] == state["creates"][1]["key"]


def test_starting_the_same_work_again_finds_the_saved_item(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _set(state_file, refuse={"project export": "configs are closed to this key"})
    argv = [
        "work",
        "--workspace",
        str(ws),
        "--project",
        "DEMO",
        "start",
        "Fix the login form",
    ]
    assert harness_cli.main(argv) == 1
    first = capsys.readouterr().out
    work_id = first.split()[2]
    # The line the refusal printed is the documented next step.
    assert f"harness work start --work {work_id} <flags>" in first
    creates = len(_state(state_file)["creates"])

    # The same thread starts the same work again: the saved item is found and nothing is sent.
    assert harness_cli.main(argv) == 0
    again = capsys.readouterr().out
    assert f"Started work {work_id} [local/pending-sync]" in again
    assert (
        f"already started as {work_id}" in again
        and "no second work item was made" in again
    )
    assert "For separate work, start it under a different title." in again
    assert len(_state(state_file)["creates"]) == creates
    assert (
        len(work.status_work(cfg, ws, actor, include_remote=False)["local_items"]) == 1
    )

    # Starting it again with what was missing adds to the saved create, under its key.
    assert (
        harness_cli.main([*argv, "--field", "severity=high", "--parent", "DEMO-7"]) == 0
    )
    assert (
        "Its pending create now carries what was given here" in capsys.readouterr().out
    )
    (op,) = _pending_ops(cfg, ws, work_id)
    assert op["fields"] == {"severity": "high"} and op["parent"] == "DEMO-7"
    _set(state_file, refuse={})
    assert harness_cli.main(["work", "--workspace", str(ws), "sync"]) == 0
    capsys.readouterr()
    state = _state(state_file)
    assert list(state["issues"]) == ["DEMO-1"]
    assert len({create["key"] for create in state["creates"]}) == 1

    # The same title in another project, or from another thread, is other work.
    other = work.start_work(
        cfg, ws, actor, title="Fix the login form", project_key="OTHER", offline=True
    )
    assert other["resumed"] is False and other["item"]["id"] != work_id


# ------------------------------------------------------- the pending operation


def test_a_lost_answer_is_replayed_and_never_becomes_a_second_ticket(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg, ws, actor, title="Tidy up", project_key="OTHER", offline=True, now=1000
    )
    work_id = str(started["item"]["id"])
    _set(state_file, lose_answer=True)
    lost = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)
    assert lost["errors"] == [f"{work_id}: colophon_create_no_key"]
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]

    _set(state_file, lose_answer=False)
    again = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1200)
    assert again["ok"] is True and again["synced_items"] == 1
    state = _state(state_file)
    assert list(state["issues"]) == ["OTHER-1"] and len(state["creates"]) == 2
    assert _item(cfg, ws, work_id)["colophon_key"] == "OTHER-1"


# -------------------------------------------------------------------- defaults


# ----------------------------------------------------------------------- scale


# ------------------------------------------------------------------ the command


# ------------------------------------------------------------------ a start repeated within the minute

# Second 40 of a minute, so that fifteen seconds later is the same minute and two minutes later is not.
MINUTE_START = 60_000
FIRST_ATTEMPT = MINUTE_START + 40


def _made(state_file: Path) -> list[str]:
    """The tickets the stand-in holds. It rewrites its state in place, so a read can land inside a write."""
    for _ in range(100):
        try:
            return sorted(_state(state_file)["issues"])
        except ValueError:
            time.sleep(0.02)
    return sorted(_state(state_file)["issues"])


def _items(cfg: paths.HarnessPaths, ws: Path) -> list[tuple[str, int]]:
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        rows = conn.execute(
            "SELECT colophon_key, synced FROM work_items ORDER BY created_at, id"
        ).fetchall()
    return [(str(r["colophon_key"]), int(r["synced"])) for r in rows]


def test_two_starts_of_the_same_work_at_once_make_one_ticket(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    real = colophon_tickets.create_issue
    other: list[Any] = []

    def another_session_starts_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # The first start has looked for a saved item, found none, and is about to send.
        if not other:
            other.append(None)
            other[0] = work.start_work(
                cfg,
                ws,
                actor,
                title="Fix the login form",
                project_key="OTHER",
                now=FIRST_ATTEMPT + 1,
            )
        return real(*args, **kwargs)

    monkeypatch.setattr(
        colophon_tickets, "create_issue", another_session_starts_meanwhile
    )
    mine = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="OTHER",
        now=FIRST_ATTEMPT,
    )
    assert mine["item"]["colophon_key"] == other[0]["item"]["colophon_key"] == "OTHER-1"
    assert _made(state_file) == ["OTHER-1"]
    assert _items(cfg, ws) == [("OTHER-1", 1)]


# ------------------------------ create defaults belong to one ticket workspace and one project


# ------------------------------ what a start is given reaches its create, or is refused by name
