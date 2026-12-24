"""A work item reaches Colophon whatever its issue type requires, once, and never as a second ticket.

The stand-in ticket CLI below follows the Colophon server's rules as read on 2026-12-21: a type can require
fields, a refused create stores nothing under its idempotency key, the same key with the same request
returns the first answer, and the same key with a changed request is refused.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import colophon_tickets, leak, paths, radar, work
from harness_core.errors import HarnessError

FAKE_SECRET = "".join(["AK", "IA", "98765432", "10ABCDEF"])
DAY = 86400
# What the installed build writes for a pending create, key for key.
OLD_CREATE_KEYS = {
    "op_id",
    "op",
    "project_key",
    "colophon_workspace_id",
    "summary",
    "issue_type",
    "priority",
    "description",
    "ts",
}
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


def _old_build_pending(
    cfg: paths.HarnessPaths, ws: Path, actor: radar.Actor, *, ts: int = 1000
) -> tuple[str, dict[str, Any]]:
    """A pending create exactly as the installed build stores it: type and priority empty, nothing else."""
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="DEMO",
        offline=True,
        now=ts,
    )
    work_id = str(started["item"]["id"])
    (op,) = _pending_ops(cfg, ws, work_id)
    assert set(op) == OLD_CREATE_KEYS and op["op"] == "create"
    return work_id, op


def _sync_key(work_id: str, op: dict[str, Any]) -> str:
    """The key a create is sent under: the one recorded at its online attempt, else the one its ids give."""
    recorded = str(op.get("idempotency_key") or "")
    return recorded or work._idempotency_key(f"sync-create:{work_id}:{op['op_id']}")  # pyright: ignore[reportPrivateUsage]


# ---------------------------------------------------------------- input checks


def test_what_a_create_carries_is_checked_at_and_over_each_bound() -> None:
    make = colophon_tickets.create_fields
    at_limit = "v" * colophon_tickets.MAX_FIELD_VALUE_BYTES
    assert make(fields=[("severity", at_limit)]).fields == (("severity", at_limit),)
    many = [(f"f{i}", "x") for i in range(colophon_tickets.MAX_CREATE_FIELDS)]
    assert len(make(fields=many).fields) == colophon_tickets.MAX_CREATE_FIELDS
    assert make(labels=[f"l{i}" for i in range(colophon_tickets.MAX_LABELS)]).labels
    assert make(parent="demo-7").parent == "DEMO-7"

    refused: list[tuple[Callable[[], object], str, str]] = [
        (
            lambda: make(fields=[("severity", at_limit + "v")]),
            "work_field_invalid",
            "too_long",
        ),
        (
            lambda: make(fields=[*many, ("one_more", "x")]),
            "work_field_invalid",
            "too_many",
        ),
        (lambda: make(fields=[("severity", "")]), "work_field_invalid", "empty_value"),
        (lambda: make(fields=[("", "x")]), "work_field_invalid", "bad_id"),
        (lambda: make(fields=[("9lives", "x")]), "work_field_invalid", "bad_id"),
        (lambda: make(fields=[("a b", "x")]), "work_field_invalid", "bad_id"),
        (
            lambda: make(fields=[("a", "1"), ("a", "2")]),
            "work_field_invalid",
            "duplicate",
        ),
        (lambda: make(parent="not a key"), "work_parent_invalid", "expected_issue_key"),
        (
            lambda: make(
                labels=[f"l{i}" for i in range(colophon_tickets.MAX_LABELS + 1)]
            ),
            "work_labels_invalid",
            "too_many",
        ),
        (lambda: make(labels=["x" * 65]), "work_labels_invalid", "bad_label"),
        # The ticket CLI takes labels as one comma-separated value, so "a,b" would arrive as two labels.
        (lambda: make(labels=["a,b"]), "work_labels_invalid", "comma_in_label"),
    ]
    for call, code, reason in refused:
        with pytest.raises(HarnessError) as caught:
            call()
        assert (caught.value.code, caught.value.detail.get("reason")) == (code, reason)
    for call, code in (
        (lambda: make(assignee="two words"), "work_assignee_invalid"),
        (lambda: make(issue_type="t" * 81), "work_type_invalid"),
        (lambda: make(priority="line\nbreak"), "work_priority_invalid"),
    ):
        with pytest.raises(HarnessError) as caught:
            call()
        assert caught.value.code == code
    with pytest.raises(HarnessError) as caught:
        colophon_tickets.parse_field_pairs(["no-equals-sign"])
    assert caught.value.code == "work_field_invalid"
    assert colophon_tickets.parse_field_pairs(["note=a=b"]) == [("note", "a=b")]


def test_refusal_sentences_are_read_only_when_they_are_what_they_seem() -> None:
    names = colophon_tickets.required_names
    assert names("a Widget needs severity, parent") == ("severity", "parent")
    assert names("issues[0].a Group review needs source_tag") == ("source_tag",)
    assert names('"me" needs a person; this credential is a workspace key') == ()
    assert (
        names(
            "your role in DEMO (viewer) does not allow creating issues; it needs reporter"
        )
        == ()
    )
    assert names("a Widget needs severity, <script>") == ()
    assert colophon_tickets.key_was_reused(
        "this Idempotency-Key was used for a different request; use a new key for a new request"
    )
    assert not colophon_tickets.key_was_reused("a Widget needs severity")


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


def test_a_type_that_needs_nothing_costs_the_same_four_processes(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg, ws, actor, title="Tidy up", project_key="OTHER", colophon_bin=str(fake_bin)
    )
    assert started["item"]["id"] == "OTHER-1"
    state = _state(state_file)
    assert state["calls"] == [*CREATED, "issue edit"]
    args = state["creates"][0]["args"]
    assert "--field" not in args and "--parent" not in args and "--type" not in args


def test_an_unknown_project_key_still_lists_projects_to_match_the_folder(
    env: Env, tmp_path: Path
) -> None:
    cfg, _ws, actor, fake_bin, state_file = env
    named = tmp_path / "other_things"
    named.mkdir()
    subprocess.run(["git", "-C", str(named), "init", "-q"], check=True)
    started = work.start_work(
        cfg, named, actor, title="Tidy up", colophon_bin=str(fake_bin)
    )
    assert (
        started["project_source"] == "auto_matched"
        and started["item"]["id"] == "OTHER-1"
    )
    assert _state(state_file)["calls"] == [
        "whoami --json",
        "project list",
        "project export",
        "issue create",
        "issue edit",
    ]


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


def test_a_requirement_the_ticket_cli_cannot_send_is_said_plainly(env: Env) -> None:
    cfg, ws, actor, fake_bin, _state_file = env
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Sized",
            project_key="DEMO",
            issue_type="Sized",
            colophon_bin=str(fake_bin),
        )
    assert caught.value.reason == "Sized in DEMO needs estimate, labels, assignee"
    assert caught.value.hints[1] == (
        "estimate: `colophon issue create` has no option for it, so this type cannot be "
        "created from the command line"
    )
    assert caught.value.hints[2].startswith("labels: --labels a,b")
    assert caught.value.hints[3].startswith("assignee: --assignee me|<email>")


def test_option_ids_are_bounded_and_screened_before_they_are_shown(
    env: Env, tmp_path: Path
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    config = json.loads(json.dumps(WIDGET_CONFIG))
    config["fields"][0]["options"] = [{"id": f"opt{i}"} for i in range(30)]
    _set(state_file, config={"DEMO": config})
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Many",
            project_key="DEMO",
            issue_type="Widget",
            colophon_bin=str(fake_bin),
        )
    shown = caught.value.hints[1].split("one of: ")[1]
    assert shown == ", ".join(f"opt{i}" for i in range(12)) + " and 18 more"

    names = tmp_path / "private-names.txt"
    names.write_text("Zephyrine\n", encoding="utf-8")
    config["fields"][0]["options"] = [{"id": "zephyrine"}, {"id": "plain"}]
    _set(state_file, config={"DEMO": config})
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Private",
            project_key="DEMO",
            issue_type="Widget",
            ruleset=leak.Ruleset.local(leak.Denylist.load(names)),
            colophon_bin=str(fake_bin),
        )
    assert (
        "one of" not in caught.value.hints[1]
        and "zephyrine" not in caught.value.hints[1]
    )

    # A field's own id is the project's data too: one that matches a rule is never printed.
    config["issue_types"][1]["required"] = ["zephyrine_code"]
    config["fields"].append({"id": "zephyrine_code", "name": "Code", "type": "text"})
    _set(state_file, config={"DEMO": config})
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Private id",
            project_key="DEMO",
            issue_type="Widget",
            ruleset=leak.Ruleset.local(leak.Denylist.load(names)),
            colophon_bin=str(fake_bin),
        )
    shown = caught.value.reason + " ".join(caught.value.hints)
    assert caught.value.reason.startswith("(withheld:") and "zephyrine" not in shown
    assert caught.value.hints[1] == (
        "a required field whose name is withheld: read it with `colophon project export DEMO`"
    )


def test_an_unreadable_configuration_is_a_warning_and_colophon_decides(
    env: Env,
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    _set(state_file, refuse={"project export": "configs are closed to this key"})
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="DEMO",
        issue_type="Widget",
        parent="DEMO-7",
        fields=[("severity", "low")],
        colophon_bin=str(fake_bin),
    )
    assert started["item"]["id"] == "DEMO-1"
    assert started["ticket_warnings"] == [
        {
            "call": "project_export",
            "project": "DEMO",
            "code": "colophon_project_export_failed",
            "reason": "configs are closed to this key",
        }
    ]


def test_a_create_refused_after_it_was_sent_is_saved_with_its_key(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    _cfg, ws, _actor, _fake_bin, state_file = env
    # The configuration cannot be read, so the check cannot stop the create and Colophon refuses it.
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
    captured = capsys.readouterr()
    assert captured.err.strip() == "error code=colophon_create_failed"
    assert "[local/pending-sync]" in captured.out
    assert "  ! Colophon refused the create (colophon_create_failed)" in captured.out
    assert "    reason: a Widget needs severity, parent" in captured.out
    work_id = captured.out.split()[2]
    assert work_id.startswith("LOCAL-")
    assert f"harness work start --work {work_id} <flags>" in captured.out

    state = _state(state_file)
    assert state["issues"] == {} and len(state["creates"]) == 1
    sent_key = state["creates"][0]["key"]

    # Completing it and syncing sends the corrected request under the key the first attempt used.
    assert (
        harness_cli.main(
            ["work", "--workspace", str(ws), "start", "--work", work_id]
            + ["--field", "severity=high", "--parent", "DEMO-7"]
        )
        == 0
    )
    assert "pending create updated; its key is unchanged" in capsys.readouterr().out
    _set(state_file, refuse={})
    assert harness_cli.main(["work", "--workspace", str(ws), "sync", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["synced_items"] == 1
    state = _state(state_file)
    assert list(state["issues"]) == ["DEMO-1"]
    assert [c["key"] for c in state["creates"]] == [sent_key, sent_key]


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


# An invented number, in the form of T3's own.
DELEGATED = "thread:" + "delegated-task:command%3Amcp%3A1%3Adelegate-task%3Areader-1"


@pytest.mark.parametrize(
    ("ids", "machine", "sent"),
    [
        (
            {"T3CODE_THREAD_ID": "mcp:launch:0a1b"},
            "env-1",
            {"kind": "t3", "environment_id": "env-1", "thread_id": "mcp:launch:0a1b"},
        ),
        ({"T3CODE_THREAD_ID": DELEGATED}, "env-1", None),
        ({"T3CODE_THREAD_ID": "t" * 201}, "env-1", None),
        ({"T3CODE_THREAD_ID": "mcp:launch:0a1b"}, "", None),
        (
            {"CLAUDE_CODE_SESSION_ID": "s-1"},
            "",
            {"kind": "native", "provider": "claude", "session_id": "s-1"},
        ),
        ({"CODEX_THREAD_ID": "s/1"}, "env-1", None),
    ],
)
def test_a_ticket_names_where_it_was_made_only_as_the_client_takes_it(
    env: Env,
    tmp_path: Path,
    ids: dict[str, str],
    machine: str,
    sent: dict[str, str] | None,
) -> None:
    """The client refuses the whole command for any other. The ticket is made in every case."""
    cfg, ws, _actor, fake_bin, state_file = env
    _machine(tmp_path / "home/.t3", machine)
    started = work.start_work(
        cfg,
        ws,
        radar.current_actor(ids),
        title="Tidy up",
        project_key="OTHER",
        colophon_bin=str(fake_bin),
    )
    assert started["ok"] is True and started["item"]["colophon_key"] == "OTHER-1"
    ((create),) = _state(state_file)["creates"]
    told = create["request"]["created_in"]
    assert (json.loads(told) if told else None) == sent


@pytest.mark.parametrize(
    "said", ["no JSON", '{"kind":"native","provider":"claude","session_id":"s-9"}']
)
def test_a_place_that_the_shell_names_changes_no_ticket(
    env: Env, monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    """The client takes it where it is told no other. A wrong one would refuse the ticket, any would change a replay."""
    cfg, ws, _actor, fake_bin, state_file = env
    monkeypatch.setenv("COLOPHON_CONVERSATION", said)
    started = work.start_work(
        cfg,
        ws,
        radar.current_actor({"T3CODE_THREAD_ID": DELEGATED}),
        title="Tidy up",
        project_key="OTHER",
        colophon_bin=str(fake_bin),
    )
    assert started["item"]["colophon_key"] == "OTHER-1"
    ((create),) = _state(state_file)["creates"]
    assert not create["request"]["created_in"]


def test_a_create_that_waits_with_a_conversation_without_its_machine_goes_through(
    env: Env,
) -> None:
    """The version of 20 December left the machine out. The client refused that before it sent anything."""
    cfg, ws, actor, fake_bin, state_file = env
    title = "Tidy up"
    started = work.start_work(
        cfg, ws, actor, title=title, project_key="OTHER", offline=True, now=1000
    )
    work_id = str(started["item"]["id"])
    old = {
        "op_id": "op-old",
        "op": "create_v2",
        "project_key": "OTHER",
        "colophon_workspace_id": "ws-uuid-1",
        "summary": title,
        "issue_type": "",
        "priority": "",
        "description": "",
        "ts": 1000,
        "created_in": {"kind": "t3", "thread_id": "mcp:launch:0a1b"},
        "idempotency_key": "harness-first-key",
        "attempted_at": 1000,
    }
    with work.open_db(cfg, ws, write=True) as conn:
        conn.execute(
            "UPDATE work_items SET pending_sync_json=? WHERE id=?",
            (json.dumps([old]), work_id),
        )
    # The first answer is lost, so it is sent twice. Both are the same request under the first key.
    _set(state_file, lose_answer=True)
    assert work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)[
        "errors"
    ]
    _set(state_file, lose_answer=False)
    synced = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1200)
    assert synced["ok"] is True and synced["synced_items"] == 1
    first, second = _state(state_file)["creates"]
    assert first["key"] == second["key"] == "harness-first-key"
    assert first["request"] == second["request"] and not first["request"]["created_in"]
    item = _item(cfg, ws, work_id)
    assert item["colophon_key"] == "OTHER-1" and item["pending_sync_json"] == "[]"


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


def test_any_failure_after_the_send_keeps_the_item(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    real_run = colophon_tickets._run_colophon  # pyright: ignore[reportPrivateUsage]

    def after_the_send(failure: BaseException) -> Callable[..., Any]:
        def run(args: Any, **kwargs: Any) -> Any:
            done = real_run(args, **kwargs)
            if list(args[:2]) == ["issue", "create"]:
                raise failure
            return done

        return run

    # A failure of a kind nobody classified, for example the description file that cannot be removed
    # after the ticket CLI returned: the ticket exists, so the item is kept with its key.
    monkeypatch.setattr(
        colophon_tickets,
        "_run_colophon",
        after_the_send(HarnessError("tmp_remove_failed")),
    )
    unknown = work.start_work(
        cfg,
        ws,
        actor,
        title="Unclassified",
        project_key="OTHER",
        description="A longer text.",
        colophon_bin=str(fake_bin),
        now=1000,
    )
    assert unknown["item"]["synced"] is False
    assert "tmp_remove_failed" in unknown["warning"]
    assert "the ticket may already exist" in unknown["warning"]

    # The same for an error that is not the harness's own.
    monkeypatch.setattr(
        colophon_tickets, "_run_colophon", after_the_send(OSError("disk"))
    )
    with pytest.raises(OSError):
        work.start_work(
            cfg,
            ws,
            actor,
            title="Not ours",
            project_key="OTHER",
            colophon_bin=str(fake_bin),
            now=1100,
        )
    items = work.status_work(cfg, ws, actor, include_remote=False)["local_items"]
    assert sorted(item["title"] for item in items) == ["Not ours", "Unclassified"]
    assert all(_pending_ops(cfg, ws, item["id"])[0]["attempted_at"] for item in items)
    # Only the start that ended with the error had no result to carry a warning, so only it prints one.
    (not_ours,) = [item["id"] for item in items if item["title"] == "Not ours"]
    said = capsys.readouterr().err
    assert said.count("warning work_item_saved_before_stop") == 1
    assert f"warning work_item_saved_before_stop id={not_ours}: " in said
    assert len(_state(state_file)["issues"]) == 2

    monkeypatch.setattr(colophon_tickets, "_run_colophon", real_run)
    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1200)
    assert res["ok"] is True and res["synced_items"] == 2
    state = _state(state_file)
    # Each replay carried its item's key and got the ticket the first attempt made.
    assert len(state["issues"]) == 2 and len(state["creates"]) == 4
    assert len({create["key"] for create in state["creates"]}) == 2

    # A ticket CLI that could not be started sent nothing, so nothing is saved for it.
    def never_started(args: Any, **kwargs: Any) -> Any:
        if list(args[:2]) == ["issue", "create"]:
            raise HarnessError("colophon_exec_failed")
        return real_run(args, **kwargs)

    monkeypatch.setattr(colophon_tickets, "_run_colophon", never_started)
    with pytest.raises(HarnessError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Never started",
            project_key="OTHER",
            colophon_bin=str(fake_bin),
        )
    assert caught.value.code == "colophon_exec_failed"
    items = work.status_work(cfg, ws, actor, include_remote=False)["local_items"]
    assert sorted(item["title"] for item in items) == ["Not ours", "Unclassified"]


def test_a_description_file_that_cannot_be_removed_keeps_the_ticket(
    env: Env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End to end through the real code: the ticket CLI answers, then removing the description file is refused."""
    cfg, ws, actor, fake_bin, state_file = env
    area = tmp_path / "area"
    area.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(area))
    _set(state_file, swap_description=True)
    refused_tidy_up = "warning colophon_description_cleanup_failed\n"

    # Online: the key comes back and the item is saved as sent, with nothing left to replay.
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Online",
        project_key="OTHER",
        description="A longer text.",
        colophon_bin=str(fake_bin),
        now=1000,
    )
    assert capsys.readouterr().err == refused_tidy_up
    assert started["ok"] is True and started["create_failure"] is None
    assert started["item"]["colophon_key"] == "OTHER-1"
    assert started["item"]["synced"] is True and started["item"]["pending_sync"] == []
    sent = _state(state_file)["issues"]["OTHER-1"]["request"]["description"]
    assert sent == "A longer text."

    # A refusal keeps Colophon's own reason through the same refused tidy-up, and the item keeps its key.
    _set(state_file, refuse={"issue create": "a Task needs parent"})
    refused = work.start_work(
        cfg,
        ws,
        actor,
        title="Refused",
        project_key="OTHER",
        description="Another text.",
        colophon_bin=str(fake_bin),
        now=1100,
    )
    assert capsys.readouterr().err == refused_tidy_up
    assert refused["create_failure"]["reason"] == "a Task needs parent"
    refused_id = str(refused["item"]["id"])
    (op,) = _pending_ops(cfg, ws, refused_id)
    assert op["attempted_at"] == 1100

    # The replay: sync binds the key the ticket CLI returned, although the tidy-up was refused again.
    _set(state_file, refuse={})
    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1200)
    assert capsys.readouterr().err == refused_tidy_up
    assert res["ok"] is True and res["synced_items"] == 1
    assert _item(cfg, ws, refused_id)["colophon_key"] == "OTHER-2"
    assert _pending_ops(cfg, ws, refused_id) == []

    # Nothing is sent again: two tickets, one accepted create each.
    again = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1300)
    assert again["ok"] is True and capsys.readouterr().err == ""
    state = _state(state_file)
    assert sorted(state["issues"]) == ["OTHER-1", "OTHER-2"]
    assert len(state["creates"]) == 2
    # What the harness did not write is still there, in the three private folders it could not retire.
    kept = sorted(path.name for path in area.glob("harness-colophon-*/*"))
    assert kept == ["description.md"] * 3 + ["moved.md"] * 3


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


HOST_ID = {"T3CODE_THREAD_ID": "host-thread-1"}
NATIVE_ID = {"CLAUDE_CODE_SESSION_ID": "native-session-1"}


def test_a_second_start_under_the_callers_other_id_finds_the_saved_item(
    env: Env,
) -> None:
    cfg, ws, _fixture_actor, fake_bin, state_file = env
    both = radar.current_actor({**HOST_ID, **NATIVE_ID})
    native_alone = radar.current_actor(NATIVE_ID)
    host_alone = radar.current_actor(HOST_ID)
    assert (both.thread_id, native_alone.thread_id) == (
        "host-thread-1",
        "native-session-1",
    )

    def start(actor: radar.Actor, title: str, now: int) -> dict[str, Any]:
        return work.start_work(
            cfg, ws, actor, title=title, project_key="OTHER", offline=True, now=now
        )

    # Known under two IDs at the first start, under the second alone at the next: still one item.
    first = start(both, "Fix the login form", 1000)
    again = start(native_alone, "Fix the login form", 1100)
    assert again["resumed"] is True and again["item"]["id"] == first["item"]["id"]
    # And back under the first ID alone, after the item's stored thread moved to the second.
    back = start(host_alone, "Fix the login form", 1200)
    assert back["resumed"] is True and back["item"]["id"] == first["item"]["id"]

    # The other way round: started under one ID, started again when both are known.
    solo = start(
        radar.current_actor({"CLAUDE_CODE_SESSION_ID": "native-session-2"}),
        "Tidy up",
        1300,
    )
    paired = start(
        radar.current_actor(
            {
                "T3CODE_THREAD_ID": "host-thread-2",
                "CLAUDE_CODE_SESSION_ID": "native-session-2",
            }
        ),
        "Tidy up",
        1400,
    )
    assert paired["resumed"] is True and paired["item"]["id"] == solo["item"]["id"]

    # Someone else with the same title is other work.
    stranger = start(
        radar.current_actor({"T3CODE_THREAD_ID": "someone-else"}),
        "Fix the login form",
        1500,
    )
    assert stranger["resumed"] is False
    assert stranger["item"]["id"] != first["item"]["id"]

    listed = work.status_work(cfg, ws, both, include_remote=False)["local_items"]
    assert len(listed) == 3
    res = work.sync_work(cfg, ws, both, colophon_bin=str(fake_bin), now=1600)
    assert res["ok"] is True and res["synced_items"] == 3
    assert len(_state(state_file)["issues"]) == 3


def test_the_lookups_owner_is_the_owner_among_the_items_parties(env: Env) -> None:
    """One idea with two readers. `_item_parties` lists every ID recorded for one item with its role; the
    saved-item lookup and `--work` search by the owner among them. A change to how an owner is recorded
    that reaches only one of the two fails here."""
    cfg, ws, _fixture_actor, _fake_bin, _state_file = env

    def start(actor: radar.Actor, now: int) -> str:
        res = work.start_work(
            cfg, ws, actor, title="Parties", project_key="OTHER", offline=True, now=now
        )
        return str(res["item"]["id"])

    # Owned under two IDs; the stored thread then moves to the second, and the first stays recorded.
    work_id = start(radar.current_actor({**HOST_ID, **NATIVE_ID}), 1000)
    assert start(radar.current_actor(NATIVE_ID), 1100) == work_id
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        # Two parties with a hand in the item that never owned it.
        conn.execute(
            "INSERT INTO work_producers(work_id, thread_id, provider, model, role) "
            "VALUES (?, 'verifier-thread', 'example', 'example-model', 'verifier')",
            (work_id,),
        )
        conn.execute(
            "INSERT INTO work_contracts(work_id, generation, author_thread, created_at) "
            "VALUES (?, 1, 'author-thread', 1200)",
            (work_id,),
        )
        # Each ID with its role, the way every reader of the parties takes them.
        parties = work._hands(work._item_parties(conn, work_id))  # pyright: ignore[reportPrivateUsage]
        owners = {thread for thread, role in parties if role == "owner"}
        hands = {thread for thread, _ in parties}
        assert owners == {"host-thread-1", "native-session-1"}
        assert hands - owners == {"verifier-thread", "author-thread"}
        for thread in sorted(hands | {"someone-else"}):
            caller = radar.current_actor({"T3CODE_THREAD_ID": thread})
            owns = work._caller_owns(conn, work_id, caller)  # pyright: ignore[reportPrivateUsage]
            found = work._saved_start(conn, caller, "Parties")  # pyright: ignore[reportPrivateUsage]
            assert owns is (thread in owners), thread
            assert (found is not None and found["id"] == work_id) is owns, thread


def test_a_store_only_the_older_build_wrote_is_still_read(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="OTHER",
        offline=True,
        now=1000,
    )
    work_id = str(started["item"]["id"])

    def as_the_older_build_left_it() -> None:
        # That build keeps no table of recorded owners, and a read-only open does not add one.
        raw = sqlite3.connect(work.db_path(cfg, ws))
        raw.execute("DROP TABLE work_producers")
        raw.commit()
        raw.close()

    as_the_older_build_left_it()
    again = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="OTHER",
        offline=True,
        now=1100,
    )
    assert again["resumed"] is True and again["item"]["id"] == work_id

    as_the_older_build_left_it()
    done = work.complete_pending_create(
        cfg, ws, actor, work_id=work_id, labels=["web"], now=1200
    )
    assert done["action"] == "updated"
    as_the_older_build_left_it()
    with pytest.raises(HarnessError) as caught:
        work.complete_pending_create(
            cfg,
            ws,
            radar.current_actor({"T3CODE_THREAD_ID": "lead-thread-9"}),
            work_id=work_id,
            labels=["late"],
        )
    assert caught.value.code == "work_item_thread_mismatch"

    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1300)
    assert res["ok"] is True and res["synced_items"] == 1
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]


def test_the_saved_item_lookup_stays_on_the_active_items_index(env: Env) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    work.start_work(
        cfg, ws, actor, title="Seed", project_key="OTHER", offline=True, now=1000
    )
    with work.open_db(cfg, ws, write=True) as conn:
        conn.executemany(
            "INSERT INTO work_items(id, title, status, thread_id, created_at, updated_at) "
            "VALUES(?, ?, 'done', ?, ?, ?)",
            [(f"OLD-{i}", f"Old {i}", f"t{i % 40}", i, i) for i in range(5000)],
        )
        conn.execute("ANALYZE")
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", traced)
        work.start_work(
            cfg, ws, actor, title="Seed", project_key="OTHER", offline=True, now=1100
        )
    asks_who_owns = [text for text in statements if "work_producers p" in text]
    lookups = [text for text in asks_who_owns if text.lstrip().startswith("SELECT")]
    # One statement however many IDs the caller has, and it walks active items only: history is not read.
    assert len(lookups) == 1
    with work.open_db(cfg, ws, write=False) as conn:
        plan = [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + lookups[0])]
    assert plan[0] == "SCAN w USING INDEX work_active_summary", plan
    assert not any("TEMP B-TREE" in step for step in plan), plan

    # A start that finds its item again also asks once whether the caller is another thread taking it
    # over. That statement reads the one item by its id, whatever the history holds, and writes a row
    # only then: the owner starting its own item again leaves none.
    (record,) = [text for text in statements if "'cross_thread'" in text]
    with work.open_db(cfg, ws, write=False) as conn:
        plan = [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + record)]
        recorded = conn.execute(
            "SELECT COUNT(*) FROM work_events WHERE kind='cross_thread'"
        ).fetchone()[0]
    assert plan[0].startswith("SEARCH w USING") and "(id=?)" in plan[0], plan
    assert recorded == 0


def test_only_the_owner_changes_a_pending_create_unless_asked_across_threads(
    env: Env,
) -> None:
    cfg, ws, _fixture_actor, fake_bin, state_file = env
    owner = radar.current_actor({**HOST_ID, **NATIVE_ID})
    lead = radar.current_actor({"T3CODE_THREAD_ID": "lead-thread-9"})
    started = work.start_work(
        cfg,
        ws,
        owner,
        title="Fix the login form",
        project_key="DEMO",
        offline=True,
        now=1000,
    )
    work_id = str(started["item"]["id"])
    (untouched,) = _pending_ops(cfg, ws, work_id)

    # Changing it, binding it and giving it a new key are all the owner's, whoever knows the item's ID.
    refusals: list[Callable[[], object]] = [
        lambda: work.complete_pending_create(
            cfg, ws, lead, work_id=work_id, fields=[("severity", "high")]
        ),
        lambda: work.complete_pending_create(
            cfg, ws, lead, work_id=work_id, ticket_key="DEMO-41"
        ),
        lambda: work.complete_pending_create(
            cfg, ws, lead, work_id=work_id, new_ticket=True
        ),
    ]
    for call in refusals:
        with pytest.raises(HarnessError) as caught:
            call()
        assert caught.value.code == "work_item_thread_mismatch"
    assert _pending_ops(cfg, ws, work_id) == [untouched]
    assert _item(cfg, ws, work_id)["colophon_key"] == ""

    # The owner is the owner under either of its IDs.
    by_owner = work.complete_pending_create(
        cfg,
        ws,
        radar.current_actor(NATIVE_ID),
        work_id=work_id,
        labels=["web"],
        now=1100,
    )
    assert by_owner["action"] == "updated"

    # A lead completes a writer's item on purpose, and the event says who did it.
    by_lead = work.complete_pending_create(
        cfg,
        ws,
        lead,
        work_id=work_id,
        issue_type="Widget",
        parent="DEMO-7",
        fields=[("severity", "high")],
        allow_cross_thread=True,
        now=1200,
    )
    assert by_lead["action"] == "updated"
    with work.open_db(cfg, ws, write=False) as conn:
        events = [
            json.loads(row["meta_json"])
            for row in conn.execute(
                "SELECT meta_json FROM work_events WHERE work_id=? AND kind='pending_create' ORDER BY id",
                (work_id,),
            )
        ]
    assert events == [
        {"action": "updated", "by": "native-session-1", "cross_thread": False},
        {"action": "updated", "by": "lead-thread-9", "cross_thread": True},
    ]
    (op,) = _pending_ops(cfg, ws, work_id)
    assert op["op_id"] == untouched["op_id"] and op["labels"] == ["web"]
    res = work.sync_work(cfg, ws, lead, colophon_bin=str(fake_bin), now=1300)
    assert res["ok"] is True and res["synced_items"] == 1
    state = _state(state_file)
    assert list(state["issues"]) == ["DEMO-1"]
    assert state["creates"][0]["key"] == _sync_key(work_id, untouched)


def test_the_command_says_how_to_complete_another_threads_item(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    base = ["work", "--workspace", str(ws), "--project", "DEMO"]
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer-thread-1")
    assert harness_cli.main([*base, "start", "Fix the login form", "--offline"]) == 0
    work_id = capsys.readouterr().out.split()[2]

    # Another thread syncs: the refusal's command is the one that thread has to type.
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead-thread-9")
    assert harness_cli.main([*base, "sync"]) == 3
    refused = capsys.readouterr().out
    assert (
        f"harness work start --work {work_id} --allow-cross-thread <flags>" in refused
    )

    flags = ["--field", "severity=high", "--parent", "DEMO-7"]
    assert harness_cli.main([*base, "start", "--work", work_id, *flags]) == 1
    blocked = capsys.readouterr()
    # The same shape as every other action: the error line on standard error, the way on in words.
    assert blocked.err.strip().startswith("error code=work_item_thread_mismatch")
    assert "belongs to another thread" in blocked.out
    here = shlex.quote(f"--workspace={ws}")
    assert f"harness work {here} start --work {work_id} --allow-cross-thread" in (
        blocked.out
    )
    assert "error code=" not in blocked.out and "writer-thread-1" not in blocked.out
    assert "fields" not in _pending_ops(cfg, ws, work_id)[0]

    argv = [*base, "start", "--work", work_id, "--allow-cross-thread", *flags]
    assert harness_cli.main(argv) == 0
    assert "pending create updated; its key is unchanged" in capsys.readouterr().out
    assert harness_cli.main([*base, "sync"]) == 0
    capsys.readouterr()
    assert list(_state(state_file)["issues"]) == ["DEMO-1"]

    # The option is for an item that exists; a new start has no other thread to cross to.
    assert harness_cli.main([*base, "start", "New work", "--allow-cross-thread"]) == 2


def test_a_check_that_did_not_run_says_so(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    checked = work.start_work(
        cfg, ws, actor, title="Checked", project_key="OTHER", colophon_bin=str(fake_bin)
    )
    assert checked["field_check"] == {"state": "checked"}
    offline = work.start_work(
        cfg, ws, actor, title="Offline", project_key="OTHER", offline=True
    )
    assert offline["field_check"] == {"state": "not_needed"}

    _set(state_file, refuse={"project export": "configs are closed to this key"})
    unreadable = work.start_work(
        cfg,
        ws,
        actor,
        title="Unreadable",
        project_key="OTHER",
        colophon_bin=str(fake_bin),
    )
    assert unreadable["field_check"] == {
        "state": "unreadable",
        "reason": "colophon_project_export_failed",
    }
    _set(state_file, refuse={})
    unknown = work.start_work(
        cfg,
        ws,
        actor,
        title="Unknown type",
        project_key="OTHER",
        issue_type="Nonesuch",
        colophon_bin=str(fake_bin),
    )
    assert unknown["field_check"]["state"] == "skipped"
    assert unknown["create_failure"]["reason"] == 'type: no "Nonesuch"'

    # A sign-in that names no binary (a test double, here) cannot be asked for the configuration.
    real_whoami = colophon_tickets.whoami

    def no_binary(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        status = real_whoami(binary=binary)
        return colophon_tickets.ColophonStatus(
            True, True, True, workspace_id=status.workspace_id, scopes=status.scopes
        )

    monkeypatch.setattr(colophon_tickets, "whoami", no_binary)
    before = _state(state_file)["calls"].count("project export")
    skipped = work.start_work(cfg, ws, actor, title="Skipped", project_key="OTHER")
    assert skipped["item"]["synced"] is True
    assert skipped["field_check"] == {
        "state": "skipped",
        "reason": "no ticket CLI answered sign-in",
    }
    assert _state(state_file)["calls"].count("project export") == before
    assert (
        harness_cli.main(
            [
                "work",
                "--workspace",
                str(ws),
                "--project",
                "OTHER",
                "start",
                "Said aloud",
            ]
        )
        == 0
    )
    assert (
        "  note: required fields were not checked before the create (no ticket CLI answered sign-in)."
        in capsys.readouterr().out
    )


# ------------------------------------------------------- the pending operation


def test_a_plain_pending_create_keeps_the_format_older_builds_read(env: Env) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    plain = work.start_work(
        cfg,
        ws,
        actor,
        title="Plain",
        project_key="DEMO",
        issue_type="Chore",
        priority="high",
        offline=True,
    )
    (op,) = _pending_ops(cfg, ws, str(plain["item"]["id"]))
    assert set(op) == OLD_CREATE_KEYS and op["op"] == "create"
    assert (op["issue_type"], op["priority"]) == ("Chore", "high")

    # Anything an older build would drop makes the operation a kind it does not send.
    def offline(title: str, **extra: Any) -> dict[str, Any]:
        return work.start_work(
            cfg, ws, actor, title=title, project_key="DEMO", offline=True, **extra
        )

    for started in (
        offline("With a parent", parent="DEMO-7"),
        offline("With an assignee", assignee="me"),
        offline("With labels", labels=["triage"]),
        offline("With a field", fields=[("severity", "low")]),
    ):
        (op,) = _pending_ops(cfg, ws, str(started["item"]["id"]))
        assert op["op"] == "create_v2", started["item"]["title"]
        assert OLD_CREATE_KEYS < set(op)


def test_offline_start_stores_the_fields_and_sync_sends_them_once(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="DEMO",
        issue_type="Widget",
        parent="DEMO-7",
        fields=[("severity", "normal")],
        offline=True,
        now=1000,
    )
    work_id = str(started["item"]["id"])
    assert _state(state_file)["calls"] == []
    (op,) = _pending_ops(cfg, ws, work_id)
    assert op["fields"] == {"severity": "normal"} and op["parent"] == "DEMO-7"
    assert "attempted_at" not in op

    first = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)
    second = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1200)
    assert first["synced_items"] == 1 and second["ok"] is True
    state = _state(state_file)
    assert list(state["issues"]) == ["DEMO-1"] and len(state["creates"]) == 1
    assert state["creates"][0]["key"] == _sync_key(work_id, op)
    assert state["issues"]["DEMO-1"]["request"]["fields"] == {"severity": "normal"}


def test_an_old_pending_create_is_replayed_unchanged_and_now_says_what_to_add(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started_at = int(time.time())
    work_id, op = _old_build_pending(cfg, ws, actor, ts=started_at)

    res = work.sync_work(
        cfg, ws, actor, colophon_bin=str(fake_bin), now=started_at + 100
    )
    assert res["errors"] == [f"{work_id}: colophon_create_failed"]
    detail = res["error_details"][0]
    assert detail["reason"] == "a Widget needs severity, parent"
    assert detail["hints"] == [
        f"Add what is missing, then run `harness work sync`: harness work start --work {work_id} <flags>",
        "severity: --field severity=<value> (default: harness work config --project DEMO "
        "--default-field severity=<value>); one of: low, normal, high",
        "parent: --parent <KEY> (default: harness work config --project DEMO --default-parent <KEY>)",
    ]
    state = _state(state_file)
    sent = state["creates"][0]
    # The same request the installed build sends: project, summary and key, and nothing it did not send.
    assert sent["args"] == [
        "issue",
        "create",
        "--project",
        "DEMO",
        "--summary",
        "Fix the login form",
        "--idempotency-key",
        _sync_key(work_id, op),
    ]
    assert state["issues"] == {}
    (after,) = _pending_ops(cfg, ws, work_id)
    # A refused plain create is left exactly as it was written.
    assert after == op

    assert harness_cli.main(["work", "--workspace", str(ws), "sync"]) == 3
    text = capsys.readouterr().out
    assert (
        f"  ! {work_id}: colophon_create_failed\n    reason: a Widget needs severity, parent\n"
        in text
    )
    assert "    severity: --field severity=<value>" in text


def test_workspace_defaults_complete_an_old_pending_create_under_its_own_key(
    env: Env,
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    work_id, op = _old_build_pending(cfg, ws, actor)
    assert (
        work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)["ok"]
        is False
    )

    work.configure(
        cfg,
        ws,
        project_key="DEMO",
        create_defaults=colophon_tickets.create_fields(
            issue_type="Widget", parent="DEMO-7", fields=[("severity", "normal")]
        ),
    )
    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1200)
    assert res["ok"] is True and res["synced_items"] == 1
    assert (
        work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1300)["ok"]
        is True
    )
    state = _state(state_file)
    assert list(state["issues"]) == ["DEMO-1"]
    # The earlier attempt was refused and stored nothing, so the corrected request ran under the same key.
    assert [c["key"] for c in state["creates"]] == [_sync_key(work_id, op)] * 2
    assert state["issues"]["DEMO-1"]["request"]["fields"] == {"severity": "normal"}
    assert state["issues"]["DEMO-1"]["request"]["parent"] == "DEMO-7"


def test_the_completion_command_adds_to_the_pending_create_and_keeps_its_key(
    env: Env,
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    work_id, op = _old_build_pending(cfg, ws, actor)
    done = work.complete_pending_create(
        cfg,
        ws,
        actor,
        work_id=work_id,
        issue_type="Widget",
        parent="DEMO-7",
        fields=[("severity", "high")],
        now=1050,
    )
    assert done["action"] == "updated" and done["next"] == "harness work sync"
    (after,) = _pending_ops(cfg, ws, work_id)
    assert after["op_id"] == op["op_id"] and after["op"] == "create_v2"
    assert after["fields"] == {"severity": "high"} and after["ts"] == op["ts"]
    # A second call adds to the first: nothing given before is lost, and there is still one work item.
    work.complete_pending_create(
        cfg, ws, actor, work_id=work_id, labels=["triage"], now=1060
    )
    (after,) = _pending_ops(cfg, ws, work_id)
    assert after["fields"] == {"severity": "high"} and after["labels"] == ["triage"]
    assert (
        len(work.status_work(cfg, ws, actor, include_remote=False)["local_items"]) == 1
    )

    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)
    assert res["ok"] is True and res["synced_items"] == 1
    state = _state(state_file)
    assert list(state["issues"]) == ["DEMO-1"]
    assert state["creates"][0]["key"] == _sync_key(work_id, op)

    with pytest.raises(HarnessError) as caught:
        work.complete_pending_create(cfg, ws, actor, work_id=work_id, labels=["late"])
    assert caught.value.code == "work_item_has_ticket"
    refusals: list[tuple[Callable[[], object], str]] = [
        (
            lambda: work.complete_pending_create(
                cfg, ws, actor, work_id="LOCAL-none-00000000", labels=["x"]
            ),
            "work_item_not_found",
        ),
        (
            lambda: work.complete_pending_create(cfg, ws, actor, work_id=work_id),
            "work_nothing_to_change",
        ),
        (
            lambda: work.complete_pending_create(
                cfg, ws, actor, work_id=work_id, ticket_key="DEMO-1", labels=["x"]
            ),
            "work_bind_takes_no_fields",
        ),
        (
            lambda: work.complete_pending_create(
                cfg, ws, actor, work_id=work_id, ticket_key="not a key"
            ),
            "work_ticket_invalid",
        ),
    ]
    for call, code in refusals:
        with pytest.raises(HarnessError) as caught:
            call()
        assert caught.value.code == code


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


def test_changing_a_create_that_already_went_through_is_refused_and_bound_by_hand(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg, ws, actor, title="Tidy up", project_key="OTHER", offline=True, now=1000
    )
    work_id = str(started["item"]["id"])
    _set(state_file, lose_answer=True)
    work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1100)
    _set(state_file, lose_answer=False)

    work.complete_pending_create(
        cfg, ws, actor, work_id=work_id, labels=["late"], now=1150
    )
    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1200)
    assert res["errors"] == [f"{work_id}: colophon_create_failed"]
    assert res["error_details"][0]["hints"] == [
        "An earlier attempt probably created this ticket: Colophon already answered this key "
        "for a different request.",
        f"Find the ticket and bind it: harness work start --work {work_id} --ticket <KEY>",
        "If that ticket is other work that only shares this title, confirm a ticket of its own: "
        f"harness work start --work {work_id} --new-ticket",
    ]
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]

    argv = [
        "work",
        "--workspace",
        str(ws),
        "start",
        "--work",
        work_id,
        "--ticket",
        "OTHER-1",
    ]
    assert harness_cli.main(argv) == 0
    assert f"work start ({work_id}): bound to OTHER-1" in capsys.readouterr().out
    bound = _item(cfg, ws, work_id)
    assert bound["colophon_key"] == "OTHER-1" and bound["synced"] == 1
    assert bound["project_key"] == "OTHER"
    assert bound["pending_sync_json"] == "[]"
    creates_before = len(_state(state_file)["creates"])
    assert (
        work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1300)["ok"]
        is True
    )
    assert len(_state(state_file)["creates"]) == creates_before
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]


def test_binding_reads_the_ticket_and_refuses_one_another_item_holds(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    held = work.start_work(
        cfg, ws, actor, title="First", project_key="OTHER", colophon_bin=str(fake_bin)
    )
    assert held["item"]["id"] == "OTHER-1"
    waiting = work.start_work(
        cfg, ws, actor, title="Second", project_key="OTHER", offline=True
    )
    work_id = str(waiting["item"]["id"])

    with pytest.raises(HarnessError) as caught:
        work.complete_pending_create(
            cfg,
            ws,
            actor,
            work_id=work_id,
            ticket_key="OTHER-1",
            colophon_bin=str(fake_bin),
        )
    assert caught.value.code == "work_ticket_already_bound"
    with pytest.raises(colophon_tickets.TicketCallError) as refused:
        work.complete_pending_create(
            cfg,
            ws,
            actor,
            work_id=work_id,
            ticket_key="OTHER-99",
            colophon_bin=str(fake_bin),
        )
    assert refused.value.reason == "No issue OTHER-99 that you can see."
    assert _item(cfg, ws, work_id)["colophon_key"] == ""

    _set(state_file, signed_out="your session has expired")
    offline = work.complete_pending_create(
        cfg,
        ws,
        actor,
        work_id=work_id,
        ticket_key="OTHER-99",
        colophon_bin=str(fake_bin),
    )
    assert offline["action"] == "bound" and "without reading it" in offline["warning"]


def test_a_create_is_not_sent_again_once_colophon_may_have_forgotten_its_key(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    window = (colophon_tickets.IDEMPOTENCY_KEY_DAYS - 1) * DAY
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Tidy up",
        project_key="OTHER",
        labels=["web"],
        offline=True,
        now=1000,
    )
    work_id = str(started["item"]["id"])
    _set(state_file, lose_answer=True)
    work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=5000)
    _set(state_file, lose_answer=False)
    assert len(_state(state_file)["creates"]) == 1

    # It carries labels, so its first send is on record: the guard measures from that, not from its age.
    late = work.sync_work(
        cfg, ws, actor, colophon_bin=str(fake_bin), now=5000 + window + 1
    )
    assert late["errors"] == [f"{work_id}: work_create_key_expired"]
    assert late["error_details"][0]["hints"] == [
        "Not sent: this create is more than 6 days old and may have reached Colophon before. "
        "Colophon forgets a create's key after 7 days, so sending it again could make a second ticket.",
        f"If the ticket exists, bind it: harness work start --work {work_id} --ticket <KEY>",
        f"If it does not, confirm a new create: harness work start --work {work_id} --new-ticket",
    ]
    assert len(_state(state_file)["creates"]) == 1

    # Confirming a new create gives it a new key; only then is a second ticket possible, on purpose.
    argv = ["work", "--workspace", str(ws), "start", "--work", work_id, "--new-ticket"]
    assert harness_cli.main(argv) == 0
    assert "will be sent as a new create under a new key" in capsys.readouterr().out
    (op,) = _pending_ops(cfg, ws, work_id)
    assert "attempted_at" not in op
    assert harness_cli.main(["work", "--workspace", str(ws), "sync"]) == 0
    capsys.readouterr()
    state = _state(state_file)
    assert sorted(state["issues"]) == ["OTHER-1", "OTHER-2"]
    assert state["creates"][0]["key"] != state["creates"][1]["key"]


def test_the_key_window_is_measured_at_and_over_its_edge(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    window = (colophon_tickets.IDEMPOTENCY_KEY_DAYS - 1) * DAY
    # A plain create can be sent by a build that records nothing, so its own age is what counts.
    at_edge = work.start_work(
        cfg, ws, actor, title="At the edge", project_key="OTHER", offline=True, now=1000
    )
    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1000 + window)
    assert res["ok"] is True and res["synced_items"] == 1

    over = work.start_work(
        cfg,
        ws,
        actor,
        title="Over the edge",
        project_key="OTHER",
        offline=True,
        now=2000,
    )
    res = work.sync_work(
        cfg, ws, actor, colophon_bin=str(fake_bin), now=2000 + window + 1
    )
    assert res["errors"] == [f"{over['item']['id']}: work_create_key_expired"]

    # A create with fields that was never sent has no key on record anywhere: its age does not matter.
    never_sent = work.start_work(
        cfg,
        ws,
        actor,
        title="Never sent",
        project_key="OTHER",
        labels=["web"],
        offline=True,
        now=3000,
    )
    assert at_edge["item"]["id"] != never_sent["item"]["id"]
    with work.open_db(cfg, ws, write=True) as conn:
        conn.execute("DELETE FROM work_items WHERE id=?", (over["item"]["id"],))
    res = work.sync_work(
        cfg, ws, actor, colophon_bin=str(fake_bin), now=3000 + 30 * DAY
    )
    assert res["ok"] is True and res["synced_items"] == 1
    assert len(_state(state_file)["issues"]) == 2


def test_the_send_is_recorded_before_it_happens(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Tidy up",
        project_key="OTHER",
        labels=["web"],
        offline=True,
        now=1000,
    )
    work_id = str(started["item"]["id"])
    real_run = colophon_tickets._run_colophon  # pyright: ignore[reportPrivateUsage]

    def process_dies(args: Any, **kwargs: Any) -> Any:
        done = real_run(args, **kwargs)
        if list(args[:2]) == ["issue", "create"]:
            raise RuntimeError("the process stopped here")
        return done

    monkeypatch.setattr(colophon_tickets, "_run_colophon", process_dies)
    with pytest.raises(RuntimeError):
        work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=5000)
    # The ticket exists and nothing was acknowledged, but the create is on record as possibly sent.
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]
    (op,) = _pending_ops(cfg, ws, work_id)
    assert op["attempted_at"] == 5000 and _item(cfg, ws, work_id)["colophon_key"] == ""

    monkeypatch.setattr(colophon_tickets, "_run_colophon", real_run)
    window = (colophon_tickets.IDEMPOTENCY_KEY_DAYS - 1) * DAY
    late = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=5001 + window)
    assert late["errors"] == [f"{work_id}: work_create_key_expired"]
    assert len(_state(state_file)["creates"]) == 1


@pytest.mark.parametrize("way", ["with_the_work_option", "with_a_second_start"])
def test_adding_to_a_plain_create_does_not_restart_the_days_its_key_is_safe(
    env: Env, way: str
) -> None:
    """A plain create that gains a label changes its format. It must keep its key and the age of its key:
    Colophon made a ticket under that key, has forgotten the key since, and would make a second one."""
    cfg, ws, actor, fake_bin, state_file = env
    window = (colophon_tickets.IDEMPOTENCY_KEY_DAYS - 1) * DAY
    started = work.start_work(
        cfg, ws, actor, title="Tidy up", project_key="OTHER", offline=True, now=1000
    )
    work_id = str(started["item"]["id"])
    (plain,) = _pending_ops(cfg, ws, work_id)
    assert plain["op"] == "create" and "attempted_at" not in plain

    # Sent once, as any build may have sent it: the ticket was made and the answer was lost.
    _set(state_file, lose_answer=True)
    work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=2000)
    assert list(_state(state_file)["issues"]) == ["OTHER-1"]
    # More than the window later, Colophon has forgotten the key.
    _set(state_file, lose_answer=False, keys={})
    late = 1000 + window + 1

    if way == "with_the_work_option":
        work.complete_pending_create(
            cfg,
            ws,
            actor,
            work_id=work_id,
            labels=["web"],
            colophon_bin=str(fake_bin),
            now=late,
        )
    else:
        again = work.start_work(
            cfg,
            ws,
            actor,
            title="Tidy up",
            project_key="OTHER",
            labels=["web"],
            offline=True,
            now=late,
        )
        assert again["resumed"] is True and again["item"]["id"] == work_id
    (changed,) = _pending_ops(cfg, ws, work_id)
    assert changed["op"] == "create_v2" and changed["labels"] == ["web"]

    # Not sent: one ticket, and one create ever sent.
    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=late + 1)
    state = _state(state_file)
    assert list(state["issues"]) == ["OTHER-1"] and len(state["creates"]) == 1
    assert res["errors"] == [f"{work_id}: work_create_key_expired"]
    # The create kept its key, and the age of its key is the plain create's own age.
    (op,) = _pending_ops(cfg, ws, work_id)
    assert op["op_id"] == plain["op_id"] and op["attempted_at"] == 1000

    # The ticket that exists is bound, as the refusal says.
    work.complete_pending_create(
        cfg,
        ws,
        actor,
        work_id=work_id,
        ticket_key="OTHER-1",
        colophon_bin=str(fake_bin),
        now=late + 2,
    )
    assert _item(cfg, ws, work_id)["colophon_key"] == "OTHER-1"
    assert _pending_ops(cfg, ws, work_id) == []


def test_a_changed_create_may_have_been_sent_exactly_when_it_could_before() -> None:
    """Every kind of stored create through the one function that changes it."""
    change = work._change_stored_create  # pyright: ignore[reportPrivateUsage]
    first_send = work._first_possible_send  # pyright: ignore[reportPrivateUsage]
    make = colophon_tickets.create_fields
    plain: dict[str, Any] = {
        "op_id": "id-1",
        "op": "create",
        "project_key": "DEMO",
        "colophon_workspace_id": "",
        "summary": "Fix the login form",
        "issue_type": "",
        "priority": "",
        "description": "",
        "ts": 1000,
    }
    with_fields = {**plain, "op": "create_v2", "labels": ["web"]}
    cases: list[tuple[str, dict[str, Any], colophon_tickets.CreateFields, str, int]] = [
        (
            "a type alone keeps the plain format",
            plain,
            make(issue_type="Chore"),
            "create",
            1000,
        ),
        (
            "a plain create takes its age along",
            plain,
            make(labels=["web"]),
            "create_v2",
            1000,
        ),
        (
            "its age, not a later recorded send",
            {**plain, "attempted_at": 4000},
            make(labels=["web"]),
            "create_v2",
            1000,
        ),
        (
            "never sent stays never sent",
            with_fields,
            make(parent="DEMO-7"),
            "create_v2",
            0,
        ),
        (
            "a recorded send stays",
            {**with_fields, "attempted_at": 5000},
            make(parent="DEMO-7"),
            "create_v2",
            5000,
        ),
    ]
    for name, stored, added, kind, sent in cases:
        op = dict(stored)
        assert first_send(op) == sent, name
        change(op, added.over(colophon_tickets.CreateFields.from_json(op)))
        assert (op["op"], first_send(op), op["op_id"]) == (kind, sent, "id-1"), name
    # The plain format is exactly what it was: nothing an older build would have to ignore.
    only_type = dict(plain)
    change(only_type, make(issue_type="Chore"))
    assert set(only_type) == OLD_CREATE_KEYS


@pytest.mark.parametrize("in_one_command", [False, True])
def test_an_old_create_past_its_window_is_sent_once_under_a_confirmed_new_key(
    env: Env, in_one_command: bool
) -> None:
    """The installed build's pending create, completed too late: adding what the type requires does not
    send it, and confirming a new key sends it once with everything it carries."""
    cfg, ws, actor, fake_bin, state_file = env
    window = (colophon_tickets.IDEMPOTENCY_KEY_DAYS - 1) * DAY
    work_id, plain = _old_build_pending(cfg, ws, actor, ts=1000)
    late = 1000 + window + 1

    work.complete_pending_create(
        cfg,
        ws,
        actor,
        work_id=work_id,
        parent="DEMO-7",
        fields=[("severity", "normal")],
        new_ticket=in_one_command,
        colophon_bin=str(fake_bin),
        now=late,
    )
    if not in_one_command:
        res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=late + 1)
        assert res["errors"] == [f"{work_id}: work_create_key_expired"]
        assert _state(state_file)["creates"] == []
        assert res["error_details"][0]["hints"][2] == (
            f"If it does not, confirm a new create: harness work start --work {work_id} --new-ticket"
        )
        work.complete_pending_create(
            cfg,
            ws,
            actor,
            work_id=work_id,
            new_ticket=True,
            colophon_bin=str(fake_bin),
            now=late + 2,
        )

    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=late + 3)
    assert res["ok"] is True and res["synced_items"] == 1
    state = _state(state_file)
    assert list(state["issues"]) == ["DEMO-1"] and len(state["creates"]) == 1
    assert state["creates"][0]["key"] != _sync_key(work_id, plain)
    request = state["issues"]["DEMO-1"]["request"]
    assert request["fields"] == {"severity": "normal"}
    assert request["parent"] == "DEMO-7"


def test_one_guarded_item_does_not_stop_the_rest_of_the_page(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    window = (colophon_tickets.IDEMPOTENCY_KEY_DAYS - 1) * DAY
    old = work.start_work(
        cfg, ws, actor, title="Old one", project_key="OTHER", offline=True, now=1000
    )
    fresh = work.start_work(
        cfg,
        ws,
        actor,
        title="Fresh one",
        project_key="OTHER",
        offline=True,
        now=1000 + window,
    )
    res = work.sync_work(cfg, ws, actor, colophon_bin=str(fake_bin), now=1002 + window)
    assert res["errors"] == [f"{old['item']['id']}: work_create_key_expired"]
    assert res["synced_items"] == 1
    assert res["error_details"][0]["hints"][0] == (
        "Not sent: this create is more than 6 days old and may have reached Colophon before. "
        "Colophon forgets a create's key after 7 days, so sending it again could make a second ticket."
    )
    assert _item(cfg, ws, str(fresh["item"]["id"]))["colophon_key"] == "OTHER-1"
    assert len(_state(state_file)["creates"]) == 1


def test_a_missing_project_says_when_the_project_list_was_not_read(
    env: Env, tmp_path: Path
) -> None:
    cfg, _ws, actor, fake_bin, state_file = env
    elsewhere = tmp_path / "unmatched_folder"
    elsewhere.mkdir()
    subprocess.run(["git", "-C", str(elsewhere), "init", "-q"], check=True)
    started = work.start_work(
        cfg, elsewhere, actor, title="No project yet", offline=True, now=1000
    )
    work_id = str(started["item"]["id"])

    plain = work.sync_work(cfg, elsewhere, actor, colophon_bin=str(fake_bin), now=1100)
    assert plain["errors"] == [f"{work_id}: missing_project_key"]
    assert plain["error_details"][0]["reason"] == ""

    _set(state_file, refuse={"project list": "projects are closed"})
    unread = work.sync_work(cfg, elsewhere, actor, colophon_bin=str(fake_bin), now=1200)
    assert unread["errors"] == [f"{work_id}: missing_project_key"]
    assert unread["error_details"][0]["reason"] == (
        "the Colophon project list could not be read, so no project could be matched to this workspace"
    )


# -------------------------------------------------------------------- defaults


def test_defaults_belong_to_a_project_and_never_reach_another(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    config_argv = ["work", "--workspace", str(ws), "--project", "DEMO", "config"]
    assert (
        harness_cli.main(
            ["work", "--workspace", str(ws), "--project", "OTHER", "config"]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        harness_cli.main(
            [*config_argv, "--default-type", "Widget", "--default-parent", "demo-7"]
            + ["--default-field", "severity=normal", "--default-labels", "triage"]
            + ["--default-assignee", "someone@example.com", "--json"]
        )
        == 0
    )
    shown = json.loads(capsys.readouterr().out)["settings"]
    # Naming a project with a default flag changes that project's defaults, not the workspace's project.
    assert shown["project_key"] == "OTHER"
    assert shown["create_defaults:ws-uuid-1:DEMO"] == {
        "issue_type": "Widget",
        "parent": "DEMO-7",
        "assignee": work.ASSIGNEE_SHOWN,
        "labels": ["triage"],
        "fields": {"severity": "normal"},
    }
    assert harness_cli.main(["work", "--workspace", str(ws), "config"]) == 0
    assert "someone@example.com" not in capsys.readouterr().out

    in_demo = work.start_work(
        cfg, ws, actor, title="In demo", project_key="DEMO", colophon_bin=str(fake_bin)
    )
    in_other = work.start_work(
        cfg, ws, actor, title="In other", colophon_bin=str(fake_bin)
    )
    assert (in_demo["item"]["id"], in_other["item"]["id"]) == ("DEMO-1", "OTHER-2")
    issues = _state(state_file)["issues"]
    assert issues["DEMO-1"]["request"]["fields"] == {"severity": "normal"}
    assert issues["DEMO-1"]["request"]["assignee"] == "someone@example.com"
    other = issues["OTHER-2"]["request"]
    assert (
        other["type"],
        other["parent"],
        other["assignee"],
        other["labels"],
        other["fields"],
    ) == (
        "",
        "",
        "",
        "",
        {},
    )

    # A flag wins over a default, per field; a default started offline is written into the operation.
    flagged = work.start_work(
        cfg,
        ws,
        actor,
        title="Flag wins",
        project_key="DEMO",
        fields=[("severity", "high")],
        offline=True,
    )
    (op,) = _pending_ops(cfg, ws, str(flagged["item"]["id"]))
    assert op["op"] == "create_v2" and op["fields"] == {"severity": "high"}
    assert op["issue_type"] == "Widget" and op["parent"] == "DEMO-7"

    assert harness_cli.main([*config_argv, "--clear-defaults", "--json"]) == 0
    settings = json.loads(capsys.readouterr().out)["settings"]
    assert not [key for key in settings if key.startswith("create_defaults")]


def test_an_assignee_is_stored_and_sent_and_never_printed(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    person = "someone@example.com"
    base = ["work", "--workspace", str(ws), "--project", "OTHER"]
    assert (
        harness_cli.main(
            [*base, "start", "Offline one", "--offline", "--assignee", person, "--json"]
        )
        == 0
    )
    started = capsys.readouterr()
    doc = json.loads(started.out)
    work_id = doc["item"]["id"]
    assert doc["item"]["pending_sync"][0]["assignee"] == work.ASSIGNEE_SHOWN
    (stored,) = _pending_ops(cfg, ws, work_id)
    assert stored["assignee"] == person

    assert harness_cli.main([*base, "status", "--local-only", "--json"]) == 0
    listed = capsys.readouterr()
    assert (
        harness_cli.main(
            [*base, "start", "--work", work_id, "--labels", "web", "--json"]
        )
        == 0
    )
    changed = capsys.readouterr()
    assert harness_cli.main([*base, "status", "--local-only"]) == 0
    text = capsys.readouterr()

    # Colophon's own answer can repeat what it was sent; the assignee is taken out of it first.
    _set(
        state_file,
        refuse={"issue create": f"assignee: nobody here is {person.upper()}"},
    )
    assert harness_cli.main([*base, "sync", "--json"]) == 3
    refused = capsys.readouterr()
    assert json.loads(refused.out)["error_details"][0]["reason"] == (
        "assignee: nobody here is (not shown)"
    )
    for output in (started, listed, changed, text, refused):
        assert person not in (output.out + output.err).lower()

    _set(state_file, refuse={})
    assert work.sync_work(cfg, ws, actor)["synced_items"] == 1
    assert _state(state_file)["issues"]["OTHER-1"]["request"]["assignee"] == person


def test_no_work_command_prints_an_assignee(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every `work` subcommand, as text and as JSON, on items whose pending create carries an assignee.

    The subcommands come from the command's own help, so a new one fails here until it is given a walk.
    """
    cfg, ws, _actor, _fake_bin, state_file = env
    person = "someone@example.com"
    (ws / "app.py").write_text("def double(x: int) -> int:\n    return x * 2\n")
    subprocess.run(["git", "-C", str(ws), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "app"], check=True)
    base = ["work", "--workspace", str(ws), "--project", "OTHER"]

    def run(*args: str) -> str:
        harness_cli.main([*base, *args])
        shown = capsys.readouterr()
        return shown.out + shown.err

    def started(title: str) -> str:
        text = run(
            "start", title, "--offline", "--assignee", person, "--files", "app.py"
        )
        return text.split()[2]

    first, second = started("Assigned work"), started("More assigned work")
    assert _pending_ops(cfg, ws, first)[0]["assignee"] == person
    run("config", "--default-assignee", person)

    walks: dict[str, list[list[str]]] = {
        "status": [["status", "--local-only"]],
        "list": [["list", "--local-only"]],
        "start": [
            ["start", "Assigned work", "--offline"],
            ["start", "--work", first, "--labels", "web"],
        ],
        "config": [["config"]],
        "place": [["place"], ["place", "Totals per year", "--files", "app.py"]],
        "verify": [["verify", first, "--no-tests"]],
        "spec": [["spec", first, "--ac", "test: the form submits"], ["spec", first]],
        "prove": [["prove", first, "--manual", "--ac", "AC-1"]],
        "waive": [["waive", first, "--ac", "AC-1", "--reason", "walker"]],
        "context": [["context", "--work", first]],
        "handoff": [["handoff", first]],
        "submit": [["submit", first, "--no-comment"]],
        "land": [["land", first, "--unverified-close", "--reason", "walker"]],
        "done": [["done", second, "--unverified-close", "--reason", "walker"]],
        "sync": [["sync"]],
    }
    listed = re.search(r"\{([a-z,]+)\}", run("--help"))
    assert listed is not None
    assert set(listed.group(1).split(",")) == set(walks), (
        "a work subcommand has no walk here: add one"
    )

    printed: list[str] = []
    for argvs in walks.values():
        for argv in argvs:
            # JSON first: it is the fuller output, and some of these commands change the item.
            for form in (["--json"], []):
                if person in run(*argv, *form).lower():
                    printed.append(" ".join([*argv[:1], *form]))
    for other in (["brief"], ["radar"], ["radar", "--json"]):
        harness_cli.main([*other, "--workspace", str(ws)])
        shown = capsys.readouterr()
        if person in (shown.out + shown.err).lower():
            printed.append(" ".join(other))
    assert printed == []

    # It was stored and sent all along: the sync above created both tickets with it.
    requests = [issue["request"] for issue in _state(state_file)["issues"].values()]
    assert [request["assignee"] for request in requests] == [person, person]


def test_a_shown_operation_cannot_be_stored_or_sent(env: Env) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Assigned work",
        project_key="OTHER",
        assignee="someone@example.com",
        offline=True,
    )
    (shown,) = started["item"]["pending_sync"]
    assert shown["assignee"] == work.ASSIGNEE_SHOWN
    # What a result holds is a view. Writing it back is refused, and so is building a create from it,
    # so a view that reaches the wrong place stops instead of replacing the stored assignee.
    with pytest.raises(HarnessError) as caught:
        work._ops_json([shown])  # pyright: ignore[reportPrivateUsage]
    assert caught.value.code == "work_shown_operation_not_storable"
    with pytest.raises(HarnessError) as caught:
        colophon_tickets.CreateFields.from_json(shown)
    assert caught.value.code == "work_assignee_invalid"
    with pytest.raises(HarnessError) as caught:
        colophon_tickets.create_fields(assignee=work.ASSIGNEE_SHOWN)
    assert caught.value.code == "work_assignee_invalid"
    (stored,) = _pending_ops(cfg, ws, str(started["item"]["id"]))
    assert stored["assignee"] == "someone@example.com"


def test_defaults_need_a_project(env: Env, tmp_path: Path) -> None:
    cfg, _ws, _actor, _fake_bin, _state_file = env
    elsewhere = tmp_path / "unconfigured"
    elsewhere.mkdir()
    with pytest.raises(HarnessError) as caught:
        work.configure(
            cfg,
            elsewhere,
            create_defaults=colophon_tickets.create_fields(issue_type="Widget"),
        )
    assert caught.value.code == "work_defaults_need_project"


# ----------------------------------------------------------------------- scale


def test_sync_cost_per_item_does_not_grow_and_the_hint_read_happens_once(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    calls: list[str] = []

    def in_process(args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        name = " ".join(args[:2])
        calls.append(name)
        if name == "whoami --json":
            out = json.dumps({"workspace": {"id": "ws-uuid-1"}, "scopes": ["tickets"]})
            return subprocess.CompletedProcess(args, 0, out, "")
        if name == "project list":
            return subprocess.CompletedProcess(args, 0, "DEMO admin Demo App\n", "")
        if name == "project export":
            return subprocess.CompletedProcess(args, 0, json.dumps(WIDGET_CONFIG), "")
        if name == "issue create":
            return subprocess.CompletedProcess(
                args, 1, "", "error: a Widget needs severity, parent\n"
            )
        return subprocess.CompletedProcess(args, 0, "[]", "")

    monkeypatch.setattr(colophon_tickets, "_run_colophon", in_process)

    def resolved(explicit: str | None = None) -> str:
        return explicit or "in-process"

    monkeypatch.setattr(colophon_tickets, "resolve_binary", resolved)

    def measure(
        count: int, limit: int, *, carries_fields: bool = False
    ) -> tuple[dict[str, int], int, dict[str, Any]]:
        extra: dict[str, Any] = (
            {"op": "create_v2", "labels": ["web"]} if carries_fields else {}
        )
        with work.open_db(cfg, ws, write=True) as conn:
            conn.execute("DELETE FROM work_items")
            conn.execute("DELETE FROM meta")
            conn.executemany(
                "INSERT INTO work_items(id, project_key, title, synced, pending_sync_json, created_at, updated_at) "
                "VALUES(?, 'DEMO', ?, 0, ?, ?, ?)",
                [
                    (
                        f"LOCAL-item-{i:04d}",
                        f"Item {i}",
                        json.dumps(
                            [
                                {
                                    "op_id": f"op-{i}",
                                    "op": "create",
                                    "project_key": "DEMO",
                                    "colophon_workspace_id": "",
                                    "summary": f"Item {i}",
                                    "issue_type": "",
                                    "priority": "",
                                    "description": "",
                                    "ts": 1000,
                                    **extra,
                                }
                            ]
                        ),
                        1000,
                        1000 + i,
                    )
                    for i in range(count)
                ],
            )
        calls.clear()
        statements: list[str] = []
        real_connect = sqlite3.connect

        def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            connection = real_connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", traced)
            res = work.sync_work(
                cfg, ws, actor, limit=limit, refresh_remote=False, now=2000
            )
        per_call = {name: calls.count(name) for name in sorted(set(calls))}
        # The trace shows each statement with its values filled in; compare the statements, not the values.
        shapes = len(
            {
                re.sub(r"'(?:[^']|'')*'|\b\d+\b", "?", " ".join(text.split()))
                for text in statements
            }
        )
        return per_call, shapes, res

    # The first run also creates the telemetry store; measure once it exists.
    measure(1, 200)
    one_calls, one_shapes, one = measure(1, 200)
    many_calls, many_shapes, many = measure(1000, 200)
    assert len(one["errors"]) == 1 and len(many["errors"]) == 200
    # One ticket process per create and nothing else per item; the page holds 200 of the 1,000.
    assert one_calls == {
        "issue create": 1,
        "project export": 1,
        "project list": 1,
        "whoami --json": 1,
    }
    assert many_calls == {
        "issue create": 200,
        "project export": 1,
        "project list": 1,
        "whoami --json": 1,
    }
    assert one_shapes == many_shapes
    assert all(detail["hints"] for detail in many["error_details"])

    # A create that carries fields has its send recorded first: one more write for the page, not one per item.
    v2_one_calls, v2_one_shapes, _ = measure(1, 200, carries_fields=True)
    v2_many_calls, v2_many_shapes, v2_many = measure(1000, 200, carries_fields=True)
    assert (v2_one_calls, v2_many_calls) == (one_calls, many_calls)
    assert v2_one_shapes == v2_many_shapes and len(v2_many["errors"]) == 200
    with work.open_db(cfg, ws, write=False) as conn:
        recorded = conn.execute(
            "SELECT count(*) FROM work_items WHERE pending_sync_json LIKE '%\"attempted_at\": 2000%'"
        ).fetchone()[0]
    assert recorded == 200

    # With nothing refused the configuration is not read at all.
    def accepts(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if list(args[:2]) != ["issue", "create"]:
            return in_process(args, **kwargs)
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"key": f"DEMO-{len(calls)}"}), ""
        )

    monkeypatch.setattr(colophon_tickets, "_run_colophon", accepts)
    quiet_calls, _shapes, quiet = measure(50, 200)
    assert quiet["ok"] is True and quiet["synced_items"] == 50
    assert "project export" not in quiet_calls and quiet_calls.get("project list") == 1


# ------------------------------------------------------------------ the command


def test_the_completion_flags_are_refused_when_they_do_not_fit(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    _cfg, ws, _actor, _fake_bin, _state_file = env
    base = ["work", "--workspace", str(ws), "start"]
    for argv in (
        [*base, "A new title", "--work", "LOCAL-x-00000000", "--field", "a=b"],
        [*base, "A new title", "--new-ticket"],
    ):
        assert harness_cli.main(argv) == 2
    capsys.readouterr()
    assert harness_cli.main([*base, "Bad field", "--offline", "--field", "9=x"]) == 1
    assert "error code=work_field_invalid reason=bad_id" in capsys.readouterr().err


# ------------------------------------------------------------------ a start repeated within the minute

# Run in a process of its own, because the case needs a process that ends: nothing after the send runs.
_A_START = """
import os, sys
from pathlib import Path
from harness_core import colophon_tickets, paths, radar, work

real = colophon_tickets.create_issue

def then_end(*args, **kwargs):
    real(*args, **kwargs)
    os._exit(73)  # the ticket exists, and this process saves nothing after it

if sys.argv[3] == "after_the_answer":
    colophon_tickets.create_issue = then_end
work.start_work(paths.resolve(), Path(sys.argv[1]), radar.current_actor(), title="Fix the login form",
                project_key="OTHER", now=int(sys.argv[2]))
"""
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


def _first_attempt_that_never_returns(env: Env, how: str) -> None:
    _cfg, ws, _actor, _fake_bin, state_file = env
    argv = [sys.executable, "-c", _A_START, str(ws), str(FIRST_ATTEMPT), how]
    if how == "after_the_answer":
        ended = subprocess.run(argv, capture_output=True, timeout=120)
        assert ended.returncode == 73, ended.stderr
    else:
        # A caller's time limit: the server has made the ticket, the ticket program has not answered yet.
        _set(state_file, answer_delay=120)
        waiting = subprocess.Popen(
            argv,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and not _made(state_file):
                time.sleep(0.05)
        finally:
            os.killpg(
                waiting.pid, signal.SIGKILL
            )  # the waiting ticket program goes with it
            waiting.wait(timeout=30)
        _set(state_file, answer_delay=0)
    assert _made(state_file) == ["OTHER-1"]
    assert not work.db_path(env[0], ws).exists()  # nothing was saved


def _items(cfg: paths.HarnessPaths, ws: Path) -> list[tuple[str, int]]:
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        rows = conn.execute(
            "SELECT colophon_key, synced FROM work_items ORDER BY created_at, id"
        ).fetchall()
    return [(str(r["colophon_key"]), int(r["synced"])) for r in rows]


@pytest.mark.parametrize("how", ["after_the_answer", "while_waiting"])
@pytest.mark.parametrize(
    "later", [0, 15], ids=["the_same_second", "fifteen_seconds_later"]
)
def test_a_start_repeated_within_the_minute_gets_the_first_ticket(
    env: Env, how: str, later: int
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _first_attempt_that_never_returns(env, how)

    again = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="OTHER",
        now=FIRST_ATTEMPT + later,
    )
    assert again["ok"] is True and again["item"]["colophon_key"] == "OTHER-1"
    state = _state(state_file)
    assert sorted(state["issues"]) == ["OTHER-1"]
    # One key, the one the installed build gives the same start: project, title and the minute.
    minute_key = work._idempotency_key(  # pyright: ignore[reportPrivateUsage]
        f"create:OTHER:Fix the login form:{FIRST_ATTEMPT // 60}"
    )
    assert {c["key"] for c in state["creates"]} == {minute_key}
    assert _items(cfg, ws) == [("OTHER-1", 1)]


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


def test_two_owners_starting_one_title_in_one_minute_make_one_ticket(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    someone_else = radar.current_actor({"T3CODE_THREAD_ID": "someone-else"})
    real = colophon_tickets.create_issue
    other: list[Any] = []

    def another_owner_starts_meanwhile(*args: Any, **kwargs: Any) -> Any:
        if not other:
            other.append(None)
            other[0] = work.start_work(
                cfg,
                ws,
                someone_else,
                title="Fix the login form",
                project_key="OTHER",
                now=FIRST_ATTEMPT + 1,
            )
        return real(*args, **kwargs)

    monkeypatch.setattr(
        colophon_tickets, "create_issue", another_owner_starts_meanwhile
    )
    # As on the installed build: the second request under the minute's key is another request, Colophon
    # refuses it, and the refused start ends with nothing made and nothing saved.
    with pytest.raises(colophon_tickets.TicketCallError) as caught:
        work.start_work(
            cfg,
            ws,
            actor,
            title="Fix the login form",
            project_key="OTHER",
            now=FIRST_ATTEMPT,
        )
    assert caught.value.code == "colophon_create_failed"
    assert "used for a different request" in caught.value.reason
    assert any("--ticket <KEY>" in hint for hint in caught.value.hints)
    assert other[0]["item"]["colophon_key"] == "OTHER-1"
    assert _made(state_file) == ["OTHER-1"]
    assert _items(cfg, ws) == [("OTHER-1", 1)]


def test_a_confirmed_new_ticket_leaves_the_key_of_the_first_attempt(env: Env) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _set(state_file, lose_answer=True)
    started = work.start_work(
        cfg,
        ws,
        actor,
        title="Fix the login form",
        project_key="OTHER",
        now=FIRST_ATTEMPT,
    )
    _set(state_file, lose_answer=False)
    work_id = str(started["item"]["id"])
    (op,) = _pending_ops(cfg, ws, work_id)
    first_key = _state(state_file)["creates"][0]["key"]
    assert op["idempotency_key"] == first_key and op["op"] == "create_v2"

    work.complete_pending_create(
        cfg, ws, actor, work_id=work_id, new_ticket=True, now=FIRST_ATTEMPT + 30
    )
    (again,) = _pending_ops(cfg, ws, work_id)
    assert "idempotency_key" not in again
    work.sync_work(cfg, ws, actor, refresh_remote=False, now=FIRST_ATTEMPT + 31)
    keys = [c["key"] for c in _state(state_file)["creates"]]
    # Asked for by name, so it is a second ticket under a key of its own.
    assert keys == [first_key, _sync_key(work_id, again)] and keys[0] != keys[1]
    assert _made(state_file) == ["OTHER-1", "OTHER-2"]


def test_a_start_in_the_next_minute_is_sent_under_its_own_key(env: Env) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    for now in (FIRST_ATTEMPT, FIRST_ATTEMPT + 15, MINUTE_START + 60):
        _set(state_file, lose_answer=True)
        # Each is a different title, so none resumes another; only the minute and the title make the key.
        work.start_work(
            cfg, ws, actor, title=f"Started at {now}", project_key="OTHER", now=now
        )
    keys = [c["key"] for c in _state(state_file)["creates"]]
    assert len(set(keys)) == 3
    assert keys[2] == work._idempotency_key(  # pyright: ignore[reportPrivateUsage]
        f"create:OTHER:Started at {MINUTE_START + 60}:{(MINUTE_START + 60) // 60}"
    )


# ------------------------------ create defaults belong to one ticket workspace and one project

A_PERSON = "someone@example.com"
FIRST_WS, SECOND_WS = "ws-uuid-1", "ws-uuid-2"
FOR_THE_FIRST = f"create_defaults:{FIRST_WS}:OTHER"
WITHOUT_ONE = "create_defaults:OTHER"


def _settings(cfg: paths.HarnessPaths, ws: Path) -> dict[str, str]:
    """The settings as they are stored, not as a command shows them."""
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        return {
            str(r[0]): str(r[1]) for r in conn.execute("SELECT key, value FROM meta")
        }


def _an_earlier_build_saved(cfg: paths.HarnessPaths, ws: Path) -> None:
    """Defaults of OTHER as a build from before they had a ticket workspace stored them."""
    held = colophon_tickets.create_fields(assignee=A_PERSON, labels=["triage"])
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?)",
            (WITHOUT_ONE, json.dumps(held.to_json(), sort_keys=True)),
        )


def _sent(state_file: Path) -> list[tuple[str, str]]:
    """The assignee and the labels of every create the ticket program was given, in order."""
    return [
        (c["request"]["assignee"], c["request"]["labels"])
        for c in _state(state_file)["creates"]
    ]


def _typed(
    ws: Path, capsys: pytest.CaptureFixture[str], *argv: str, status: int = 0
) -> str:
    capsys.readouterr()
    base = ["work", "--workspace", str(ws), "--project", "OTHER"]
    assert harness_cli.main([*base, *argv]) == status
    printed = capsys.readouterr()
    assert A_PERSON not in printed.out + printed.err
    return printed.out


SAVE_OTHER_AGAIN = "harness work config --project OTHER --default-assignee me|<email> --default-labels a,b"
NO_CREATE_USES_THEM = (
    "The create defaults saved for OTHER have no Colophon workspace on them, so no create uses them. "
    f"Save them again while signed in to Colophon (`colophon login`): {SAVE_OTHER_AGAIN}"
)
NOT_THIS_CREATES = (
    "The create defaults saved for OTHER were not applied: they belong to another Colophon workspace "
    "than the one this create goes to."
)
NOW_SAVED = (
    f"The create defaults of OTHER are now saved for Colophon workspace {FIRST_WS} and are used for "
    "creates there."
)


def test_a_default_saved_under_one_ticket_workspace_is_never_sent_to_another(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    assert NOT_THIS_CREATES not in _typed(ws, capsys, "start", "Binds the folder")
    _typed(ws, capsys, "config", "--default-assignee", A_PERSON)
    # A create queued while the first is signed in, and one started and one sent while the second is.
    _set(state_file, workspace_id=SECOND_WS)
    said = _typed(ws, capsys, "start", "Elsewhere")
    assert f"  note: {NOT_THIS_CREATES}\n" in said
    told = json.loads(_typed(ws, capsys, "start", "Elsewhere too", "--json"))
    assert told["defaults_not_applied"] == {
        "project": "OTHER",
        "reason": "saved_for_another_workspace",
    }
    work.sync_work(cfg, ws, actor, refresh_remote=False)
    assert _sent(state_file) == [("", "")] * 3
    # Back in the first, its own default is used and nothing is said.
    _set(state_file, workspace_id=FIRST_WS)
    assert "The create defaults saved for" not in _typed(ws, capsys, "start", "Back")
    assert _sent(state_file)[-1] == (A_PERSON, "")


def test_a_queued_create_takes_the_defaults_of_the_ticket_workspace_it_is_sent_to(
    env: Env,
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    # Nothing is bound yet and the start is offline, so it cannot say where its create goes.
    queued = work.start_work(
        cfg, ws, actor, title="Queued", project_key="OTHER", offline=True, now=100
    )
    assert "defaults_not_applied" not in queued
    work.configure(
        cfg,
        ws,
        project_key="OTHER",
        create_defaults=colophon_tickets.create_fields(assignee=A_PERSON),
    )
    assert FOR_THE_FIRST in _settings(cfg, ws)
    also = work.start_work(
        cfg, ws, actor, title="Queued too", project_key="OTHER", offline=True, now=200
    )
    assert "defaults_not_applied" not in also
    _set(state_file, workspace_id=SECOND_WS)
    work.sync_work(cfg, ws, actor, refresh_remote=False, now=300)
    assert _sent(state_file) == [("", "")] * 2


def test_defaults_with_no_ticket_workspace_on_them_are_used_by_no_create_and_both_commands_say_so(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _an_earlier_build_saved(cfg, ws)
    # The first start binds the folder to a ticket workspace. The second must not take that for an answer
    # to whose these defaults are: both leave them out, and both say the same.
    for title in ("First", "Second"):
        assert f"  note: {NO_CREATE_USES_THEM}\n" in _typed(ws, capsys, "start", title)
    assert _settings(cfg, ws)["colophon_workspace_id"] == FIRST_WS
    assert f"  note: {NO_CREATE_USES_THEM}\n" in _typed(
        ws, capsys, "start", "Third", "--offline"
    )
    work.sync_work(cfg, ws, actor, refresh_remote=False)
    assert _sent(state_file) == [("", "")] * 3
    assert f"  ! {NO_CREATE_USES_THEM}\n" in _typed(ws, capsys, "config")
    # The line can be pasted anywhere: which options were saved, and no value of any.
    assert "triage" not in NO_CREATE_USES_THEM and A_PERSON not in NO_CREATE_USES_THEM
    told = json.loads(_typed(ws, capsys, "start", "Fourth", "--json"))
    assert told["defaults_not_applied"] == {
        "project": "OTHER",
        "reason": "saved_without_workspace",
        "command": SAVE_OTHER_AGAIN,
    }
    listed = json.loads(_typed(ws, capsys, "config", "--json"))["settings"]
    assert listed[work.DEFAULTS_NOT_USED] == {"OTHER": SAVE_OTHER_AGAIN}


@pytest.mark.parametrize(
    "saved",
    [
        ("--default-labels", "triage", "--default-assignee", A_PERSON),
        ("--default-labels", "triage"),
        ("--default-labels", "web"),
    ],
    ids=["the_same_values", "one_of_the_same_values", "another_value"],
)
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "only_signed_in"])
def test_any_save_gives_defaults_with_no_ticket_workspace_to_the_one_that_is_known(
    env: Env, capsys: pytest.CaptureFixture[str], saved: tuple[str, ...], bound: bool
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    _an_earlier_build_saved(cfg, ws)
    if bound:
        _typed(ws, capsys, "start", "Binds the folder")
    now = _typed(ws, capsys, "config", *saved)
    assert f"  {NOW_SAVED}\n" in now and "no create uses" not in now
    stored = _settings(cfg, ws)
    assert WITHOUT_ONE not in stored
    # What the save did not name came along.
    labels = saved[1]
    assert json.loads(stored[FOR_THE_FIRST]) == {
        "assignee": A_PERSON,
        "labels": [labels],
    }
    # Said by the save that did it, and by nothing after it.
    after = _typed(ws, capsys, "config")
    assert "are now saved for" not in after and "no create uses" not in after
    again = _typed(ws, capsys, "config", *saved)
    assert "are now saved for" not in again and "no create uses" not in again
    assert "The create defaults" not in _typed(ws, capsys, "start", "Uses them")
    assert _sent(state_file)[-1] == (A_PERSON, labels)


def test_defaults_saved_while_no_ticket_workspace_is_known_are_kept_and_not_used(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    _set(state_file, signed_out="you are not signed in")
    save = ("config", "--default-assignee", A_PERSON, "--default-labels", "triage")
    said = _typed(ws, capsys, *save)
    assert f"  ! {NO_CREATE_USES_THEM}\n" in said and "are now saved for" not in said
    assert WITHOUT_ONE in _settings(cfg, ws)
    _set(state_file, signed_out="")
    assert f"  note: {NO_CREATE_USES_THEM}\n" in _typed(
        ws, capsys, "start", "Signed in"
    )
    assert _sent(state_file) == [("", "")]
    # The same command again, now that one is known, is all it takes.
    assert f"  {NOW_SAVED}\n" in _typed(ws, capsys, *save)
    _typed(ws, capsys, "start", "Uses them")
    assert _sent(state_file)[-1] == (A_PERSON, "triage")


def test_defaults_are_saved_for_the_ticket_workspace_the_folder_is_bound_to(
    env: Env,
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work.start_work(cfg, ws, actor, title="Binds", project_key="OTHER", now=100)
    asked = _state(state_file)["calls"].count("whoami --json")
    # Signed in to another one by now: the folder's own is what counts, and nothing has to be asked.
    _set(state_file, workspace_id=SECOND_WS)
    fields = colophon_tickets.create_fields(labels=["triage"])
    shown = work.configure(cfg, ws, project_key="OTHER", create_defaults=fields)
    assert shown[FOR_THE_FIRST] == {"labels": ["triage"]}
    assert _state(state_file)["calls"].count("whoami --json") == asked


def test_only_a_save_of_defaults_in_an_unbound_folder_asks_who_is_signed_in(
    env: Env,
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    work.configure(cfg, ws)
    work.configure(cfg, ws, project_key="OTHER", land_transition="Done")
    work.configure(cfg, ws, project_key="OTHER", clear_create_defaults=True)
    assert _state(state_file)["calls"] == []
    fields = colophon_tickets.create_fields(labels=["triage"])
    work.configure(cfg, ws, project_key="OTHER", create_defaults=fields)
    assert _state(state_file)["calls"] == ["whoami --json"]


def test_clearing_removes_every_default_a_project_has_in_the_folder(env: Env) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    fields = colophon_tickets.create_fields(labels=["triage"])
    work.configure(cfg, ws, project_key="OTHER", create_defaults=fields)
    work.configure(cfg, ws, project_key="DEMO", create_defaults=fields)
    # The folder is then bound to another ticket workspace, so no save here reaches the first one's again.
    _set(state_file, workspace_id=SECOND_WS)
    work.start_work(cfg, ws, actor, title="Binds", project_key="OTHER", now=100)
    work.configure(cfg, ws, project_key="OTHER", create_defaults=fields)
    _an_earlier_build_saved(cfg, ws)
    kept = f"create_defaults:{FIRST_WS}:DEMO"
    assert {k for k in _settings(cfg, ws) if k.startswith("create_defaults:")} == {
        FOR_THE_FIRST,
        f"create_defaults:{SECOND_WS}:OTHER",
        WITHOUT_ONE,
        kept,
    }
    shown = work.configure(cfg, ws, project_key="OTHER", clear_create_defaults=True)
    assert {k for k in shown if k.startswith("create_defaults")} == {kept}
    # Cleared and given a new value in one command: only the new value is left, and nothing was taken along.
    _an_earlier_build_saved(cfg, ws)
    shown = work.configure(
        cfg,
        ws,
        project_key="OTHER",
        clear_create_defaults=True,
        create_defaults=colophon_tickets.create_fields(labels=["web"]),
    )
    assert {k: v for k, v in shown.items() if k.startswith("create_defaults")} == {
        f"create_defaults:{SECOND_WS}:OTHER": {"labels": ["web"]},
        kept: {"labels": ["triage"]},
    }


def test_a_start_reads_the_settings_as_often_with_a_thousand_defaults_as_with_none(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    def started(title: str, now: int) -> tuple[int, int]:
        statements.clear()
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", traced)
            work.start_work(cfg, ws, actor, title=title, project_key="OTHER", now=now)
        reads = [text for text in statements if text == "SELECT key, value FROM meta"]
        return len(statements), len(reads)

    work.start_work(cfg, ws, actor, title="Binds", project_key="OTHER", now=100)
    none = started("With none", 200)
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES(?, ?)",
            [
                (f"create_defaults:{FIRST_WS}:P{n}", '{"labels": ["triage"]}')
                for n in range(1000)
            ],
        )
    work.configure(
        cfg,
        ws,
        project_key="OTHER",
        create_defaults=colophon_tickets.create_fields(labels=["triage"]),
    )
    assert started("With a thousand", 300) == none


# ------------------------------ what a start is given reaches its create, or is refused by name

NEEDS_EVERYTHING: dict[str, Any] = {
    "project": {"key": "OTHER"},
    "issue_types": [
        {"id": "task", "name": "Task", "level": 0, "subtask": False, "required": []},
        {
            "id": "report",
            "name": "Report",
            "level": 0,
            "subtask": False,
            "required": ["description"],
        },
        {
            "id": "all",
            "name": "All",
            "level": 0,
            "subtask": False,
            "required": ["description", "parent", "assignee", "labels", "priority"]
            + ["severity"],
        },
    ],
    "fields": [{"id": "severity", "name": "Severity", "type": "text"}],
}


def _request(state_file: Path) -> dict[str, Any]:
    return dict(_state(state_file)["creates"][-1]["request"])


def _waits(
    cfg: paths.HarnessPaths,
    ws: Path,
    actor: radar.Actor,
    now: int | None = 1000,
    **given: Any,
) -> str:
    """An item of this caller that waits for its ticket, started offline as ``Later``.

    ``now=None`` for one that a typed command sends: a create from 1970 is too old for it to send again.
    """
    started = work.start_work(
        cfg, ws, actor, title="Later", offline=True, now=now, **given
    )
    return str(started["item"]["id"])


def test_a_missing_description_is_completed_with_the_command_the_hint_names(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _set(state_file, config={"OTHER": NEEDS_EVERYTHING})
    work_id = _waits(cfg, ws, actor, None, project_key="OTHER", issue_type="Report")
    out = _typed(ws, capsys, "sync", status=3)
    assert "reason: a Report needs description\n" in out
    assert "    description: --description <text>\n" in out
    (before,) = _pending_ops(cfg, ws, work_id)
    _typed(ws, capsys, "start", "--work", work_id, "--description", "What was seen")
    (after,) = _pending_ops(cfg, ws, work_id)
    # The same request to Colophon, completed: its identity and its age did not move.
    assert after == {**before, "description": "What was seen"}
    _typed(ws, capsys, "sync")
    assert _request(state_file)["description"] == "What was seen"
    assert _made(state_file) == ["OTHER-1"]


def test_a_repeated_start_gives_its_description_to_the_create_that_waits(
    env: Env,
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work_id = _waits(cfg, ws, actor, project_key="OTHER", description="First words")
    again = work.start_work(
        cfg, ws, actor, title="Later", description="Better words", now=1100
    )
    assert again["resumed"] is True and again["item"]["id"] == work_id
    assert "now carries what was given here" in again["warning"]
    # A start that gives none, or only spaces, leaves the one there is and claims nothing.
    for nothing in ("", "  \n"):
        repeated = work.start_work(
            cfg, ws, actor, title="Later", description=nothing, now=1200
        )
        assert "now carries" not in repeated["warning"]
    work.sync_work(cfg, ws, actor, refresh_remote=False, now=1300)
    assert _request(state_file)["description"] == "Better words"
    assert _made(state_file) == ["OTHER-1"]


@pytest.mark.parametrize("road", ["the_same_title_again", "start_work_id"])
def test_a_project_named_for_an_item_saved_without_one_is_the_items_and_its_creates(
    env: Env, capsys: pytest.CaptureFixture[str], road: str
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work_id = _waits(cfg, ws, actor)
    assert _item(cfg, ws, work_id)["project_key"] == ""
    which = ("Later",) if road == "the_same_title_again" else ("--work", work_id)
    _typed(ws, capsys, "start", *which)
    (op,) = _pending_ops(cfg, ws, work_id)
    assert (_item(cfg, ws, work_id)["project_key"], op["project_key"]) == ("OTHER",) * 2
    # The folder's own project changes later; the item goes where it was told to go.
    work.configure(cfg, ws, project_key="DEMO")
    work.sync_work(cfg, ws, actor, refresh_remote=False, now=1300)
    assert _made(state_file) == ["OTHER-1"]


def test_another_project_than_the_waiting_item_has_is_refused_by_name(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    work_id = _waits(cfg, ws, actor, project_key="DEMO")
    before = _item(cfg, ws, work_id)
    argv = ["work", "--workspace", str(ws), "--project", "OTHER", "start"]
    assert harness_cli.main([*argv, "--work", work_id, "--labels", "web"]) == 1
    error = capsys.readouterr().err
    assert "code=work_item_has_project" in error
    assert "project=DEMO" in error and "given=OTHER" in error
    # The item's own project named again is no change, and with nothing else there is nothing to do.
    with pytest.raises(HarnessError) as caught:
        work.complete_pending_create(
            cfg, ws, actor, work_id=work_id, project_key="demo"
        )
    assert caught.value.code == "work_nothing_to_change"
    with pytest.raises(HarnessError) as caught:
        work.complete_pending_create(
            cfg, ws, actor, work_id=work_id, project_key="not a key"
        )
    assert caught.value.code == "invalid_project_key"
    assert _item(cfg, ws, work_id) == before


def test_a_description_for_a_pending_create_passes_the_leak_screen(env: Env) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    work_id = _waits(cfg, ws, actor, project_key="OTHER")
    before = _item(cfg, ws, work_id)
    with pytest.raises(HarnessError) as caught:
        work.complete_pending_create(
            cfg, ws, actor, work_id=work_id, description=f"holds {FAKE_SECRET}"
        )
    assert caught.value.code == "work_leak_detected"
    assert caught.value.detail["field"] == "description"
    # A bind uses the ticket as it is, so a description has nowhere to go there either.
    with pytest.raises(HarnessError) as caught:
        work.complete_pending_create(
            cfg, ws, actor, work_id=work_id, ticket_key="OTHER-9", description="Words"
        )
    assert caught.value.code == "work_bind_takes_no_fields"
    assert _item(cfg, ws, work_id) == before


ANOTHER_THREAD = radar.Actor("another-thread", "codex", True)


def _the_ticket_is_made_meanwhile(
    env: Env, monkeypatch: pytest.MonkeyPatch, *, taken_over: bool
) -> str:
    """A waiting item whose create a sync sends between the next start's read of it and that start's write.

    With ``taken_over`` another thread also starts it from its new ticket in that moment.
    """
    cfg, ws, actor, _fake_bin, _state_file = env
    work_id = _waits(cfg, ws, actor, None, project_key="OTHER")
    real_whoami = colophon_tickets.whoami

    def others_run_first(
        *, binary: str | None = None
    ) -> colophon_tickets.ColophonStatus:
        monkeypatch.setattr(colophon_tickets, "whoami", real_whoami)
        work.sync_work(cfg, ws, actor, refresh_remote=False)
        if taken_over:
            work.start_work(cfg, ws, ANOTHER_THREAD, ticket_key="OTHER-1")
        return real_whoami(binary=binary)

    monkeypatch.setattr(colophon_tickets, "whoami", others_run_first)
    return work_id


def _all_of(env: Env, work_id: str) -> tuple[Any, ...]:
    """The item, its history and its parties: what a start that writes nothing leaves as it is."""
    cfg, ws, _actor, _fake_bin, _state_file = env
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        history = conn.execute(
            "SELECT kind, summary, meta_json, created_at FROM work_events WHERE work_id=? ORDER BY id",
            (work_id,),
        ).fetchall()
        parties = conn.execute(
            "SELECT * FROM work_producers WHERE work_id=? ORDER BY thread_id, role",
            (work_id,),
        ).fetchall()
    return (
        _item(cfg, ws, work_id),
        [tuple(row) for row in history],
        [tuple(row) for row in parties],
    )


@pytest.mark.parametrize("taken_over", [False, True], ids=["still_mine", "taken_over"])
@pytest.mark.parametrize(
    "given",
    [("--description", "Too late"), ("--labels", "web"), ("--files", "later.py")],
    ids=["description", "labels", "files"],
)
def test_a_start_whose_saved_create_was_sent_meanwhile_does_not_drop_what_it_was_given(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    given: tuple[str, str],
    taken_over: bool,
) -> None:
    cfg, ws, _actor, _fake_bin, state_file = env
    work_id = _the_ticket_is_made_meanwhile(env, monkeypatch, taken_over=taken_over)
    left: list[tuple[Any, ...]] = []
    seen = colophon_tickets.whoami

    def and_look(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        status = seen(binary=binary)
        left.append(_all_of(env, work_id))
        return status

    monkeypatch.setattr(colophon_tickets, "whoami", and_look)
    argv = ["work", "--workspace", str(ws), "start", "Later", *given]
    assert harness_cli.main(argv) == 1
    printed = capsys.readouterr()
    # Refused by name, with the ticket the work goes on from, and nothing else is said.
    assert "error code=work_no_pending_create" in printed.err
    assert f"work_id={work_id}" in printed.err and "ticket=OTHER-1" in printed.err
    assert "waiting for its ticket" not in printed.out + printed.err
    # The sync's ticket stands, and the start wrote nothing: not on the item, and no claim on the file.
    assert _made(state_file) == ["OTHER-1"]
    assert _all_of(env, work_id) == left[0]
    assert radar.active_claims(cfg, ws)[0] == []


@pytest.mark.parametrize("as_json", [False, True], ids=["words", "json"])
@pytest.mark.parametrize("taken_over", [False, True], ids=["still_mine", "taken_over"])
def test_a_start_that_gives_nothing_to_a_create_sent_meanwhile_changes_nothing_and_names_the_ticket(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    taken_over: bool,
    as_json: bool,
) -> None:
    _cfg, ws, _actor, _fake_bin, state_file = env
    work_id = _the_ticket_is_made_meanwhile(env, monkeypatch, taken_over=taken_over)
    left: list[tuple[Any, ...]] = []
    seen = colophon_tickets.whoami

    def and_look(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        status = seen(binary=binary)
        left.append(_all_of(env, work_id))
        return status

    monkeypatch.setattr(colophon_tickets, "whoami", and_look)
    argv = ["work", "--workspace", str(ws), "start", "Later"]
    status = harness_cli.main([*argv, *(["--json"] * as_json)])
    printed = capsys.readouterr()
    assert _all_of(env, work_id) == left[0]
    owner = "another-thread" if taken_over else "thread-fields-1"
    assert left[0][0]["thread_id"] == owner
    assert _made(state_file) == ["OTHER-1"]

    # Nothing was given, so nothing is lost: plain words with the ticket. A thread that no longer has the
    # item is told so, and does not end as if it could go on.
    words = (
        f"This work was already started as {work_id}, and its ticket exists now: OTHER-1. "
        "This start changed nothing."
    )
    if taken_over:
        words += (
            " Another thread has taken the item over. To take it back: "
            "harness work start --ticket OTHER-1"
        )
    assert status == (1 if taken_over else 0)
    assert printed.err.strip() == (
        "error code=work_item_taken_over" if taken_over else ""
    )
    if as_json:
        told = json.loads(printed.out)
        assert told["ok"] is not taken_over
        assert told["not_started"] == {
            "reason": "taken_over" if taken_over else "ticket_exists",
            "ticket": "OTHER-1",
        }
        assert told["warning"] == words and told["item"]["thread_id"] == owner
    else:
        assert printed.out == f"work start ({work_id}): {words}\n"


@pytest.mark.parametrize("offline", [False, True], ids=["online", "offline"])
@pytest.mark.parametrize("saved", [False, True], ids=["fresh", "repeated"])
def test_a_named_project_that_is_no_key_is_refused_before_anything_is_read_or_stored(
    env: Env, saved: bool, offline: bool
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work_id = _waits(cfg, ws, actor) if saved else ""
    before = _all_of(env, work_id) if saved else None
    for bad in ("not a key", "My App", "O", "OTHER-1", "A" * 17):
        with pytest.raises(HarnessError) as caught:
            work.start_work(
                cfg, ws, actor, title="Later", project_key=bad, offline=offline
            )
        assert caught.value.code == "invalid_project_key"
    assert _state(state_file)["calls"] == []
    if saved:
        assert _all_of(env, work_id) == before
        # Nothing is stamped on the item, so the right project can still be given.
        work.start_work(cfg, ws, actor, title="Later", project_key="OTHER", now=1100)
        assert _item(cfg, ws, work_id)["project_key"] == "OTHER"
    else:
        assert not work.db_path(cfg, ws).exists()


def test_a_named_project_is_read_as_a_person_types_it(env: Env) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    work.start_work(cfg, ws, actor, title="Small letters", project_key=" other ")
    assert _made(state_file) == ["OTHER-1"]


def test_every_flag_a_hint_names_is_one_the_named_command_takes(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, ws, actor, _fake_bin, state_file = env
    _set(state_file, config={"OTHER": NEEDS_EVERYTHING})
    work_id = _waits(cfg, ws, actor, None, project_key="OTHER", issue_type="All")
    out = _typed(ws, capsys, "sync", status=3)
    hints = [line.strip() for line in out.splitlines() if ": --" in line]
    assert len(hints) == 6
    values = {"<KEY>": "OTHER-7", "me|<email>": "me", "<name>": "high"} | {
        "<text>": "Words",
        "a,b": "a,b",
        "severity=<value>": "severity=low",
    }
    for hint in hints:
        # "parent: --parent <KEY> (default: harness work config --project OTHER --default-parent <KEY>)"
        flag, _, value = hint.split(": ", 1)[1].split(" (default: ")[0].partition(" ")
        _typed(ws, capsys, "start", "--work", work_id, flag, values[value])
        if " (default: " in hint:
            command = hint.split(" (default: ")[1].split(")")[0]
            assert command.startswith("harness work config --project OTHER --default-")
            option, _, value = command.split("--project OTHER ")[1].partition(" ")
            _typed(ws, capsys, "config", option, values[value])
    _typed(ws, capsys, "sync")
    sent = _request(state_file)
    assert (sent["parent"], sent["assignee"], sent["labels"]) == (
        "OTHER-7",
        "me",
        "a,b",
    )
    assert (sent["priority"], sent["description"]) == ("high", "Words")
    assert sent["fields"] == {"severity": "low"}


@pytest.mark.parametrize(
    ("given", "named"),
    [
        (("A title",), "a title"),
        (("--files", "a.py"), "--files"),
        (("--offline",), "--offline"),
    ],
    ids=["title", "files", "offline"],
)
def test_what_start_work_id_does_not_take_is_refused_by_name(
    env: Env,
    capsys: pytest.CaptureFixture[str],
    given: tuple[str, ...],
    named: str,
) -> None:
    cfg, ws, actor, _fake_bin, _state_file = env
    work_id = _waits(cfg, ws, actor, project_key="OTHER")
    argv = ["work", "--workspace", str(ws), "start", "--work", work_id, *given]
    assert harness_cli.main(argv) == 2
    assert f"does not take {named}. It takes" in capsys.readouterr().err
