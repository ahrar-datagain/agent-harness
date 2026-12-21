"""A work item reaches Colophon whatever its issue type requires, once, and never as a second ticket.

The stand-in ticket CLI below follows the Colophon server's rules as read on 2026-12-21: a type can require
fields, a refused create stores nothing under its idempotency key, the same key with the same request
returns the first answer, and the same key with a changed request is refused.
"""

from __future__ import annotations

import json
import re
import sqlite3
import stat
import subprocess
import sys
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
import json, sys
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

save()
if db["signed_out"]:
    refuse(db["signed_out"])
if name in db["refuse"]:
    refuse(db["refuse"][name])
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
elif name == "project export":
    config = db["config"].get(args[2])
    if config is None:
        refuse("No project " + args[2] + " that you can see.")
    print(json.dumps(config))
elif name == "issue list":
    proj = flag("--project")
    print(json.dumps([v for v in db["issues"].values() if not proj or v["project"] == proj]))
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
    desc_file = flag("--description-file")
    request = {{
        "project": proj, "summary": flag("--summary"), "type": flag("--type"),
        "priority": flag("--priority"), "parent": flag("--parent"), "assignee": flag("--assignee"),
        "labels": flag("--labels"), "fields": fields, "created_in": flag("--created-in"),
        "description": Path(desc_file).read_text(encoding="utf-8") if desc_file else "",
    }}
    key = flag("--idempotency-key")
    db["creates"].append({{"key": key, "request": request, "args": [a for a in args if a != desc_file]}})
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


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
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
    return work._idempotency_key(f"sync-create:{work_id}:{op['op_id']}")  # pyright: ignore[reportPrivateUsage]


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


def test_start_sends_what_the_type_requires_in_three_ticket_processes(env: Env) -> None:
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
    assert state["calls"] == ["whoami --json", "project export", "issue create"]
    request = state["issues"]["DEMO-1"]["request"]
    assert request["type"] == "Widget" and request["parent"] == "DEMO-7"
    assert request["fields"] == {"severity": "high"}
    assert request["labels"] == "triage,web" and request["assignee"] == "me"


def test_a_type_that_needs_nothing_costs_the_same_three_processes(env: Env) -> None:
    cfg, ws, actor, fake_bin, state_file = env
    started = work.start_work(
        cfg, ws, actor, title="Tidy up", project_key="OTHER", colophon_bin=str(fake_bin)
    )
    assert started["item"]["id"] == "OTHER-1"
    state = _state(state_file)
    assert state["calls"] == ["whoami --json", "project export", "issue create"]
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
    env: Env, monkeypatch: pytest.MonkeyPatch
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
    assert shown["create_defaults:DEMO"] == {
        "issue_type": "Widget",
        "parent": "DEMO-7",
        "assignee": "(set)",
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
    assert "create_defaults:DEMO" not in json.loads(capsys.readouterr().out)["settings"]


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
    assert doc["item"]["pending_sync"][0]["assignee"] == "(set)"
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
