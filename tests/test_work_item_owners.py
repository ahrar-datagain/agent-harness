"""A work item is changed by one of its owners, or under the override, and the override leaves a record.

An owner is known under every id recorded for it. A caller with no thread id is nobody's owner. Two
commands are for open work only: a hand-in and the verification of a named item end at a closed item, for
every caller.

One state is kept as the installed build has it: a closed item is open to another thread in the commands
that close it, change its contract or record proof for it. Only the command that completes a pending
create, which is new, asks for the owner there too. The tests below pin that state as it is today.
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, radar, work
from harness_core.errors import HarnessError

Env = tuple[paths.HarnessPaths, Path, radar.Actor, Path]
CRITERION = [{"code": "AC-1", "text": "The page loads", "proof_class": "manual"}]
CLOSED = ("done", "landed", "closed_unverified")


def _fake_colophon(tmp_path: Path) -> tuple[Path, Path]:
    """A stand-in ticket CLI that is signed in and records every comment and move it is sent."""
    state_file = tmp_path / "ticket_state.json"
    state_file.write_text(
        json.dumps({"next_num": 1, "issues": {}, "comments": [], "moves": []}),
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

def save():
    STATE.write_text(json.dumps(db), encoding="utf-8")

if name == "whoami --json":
    print(json.dumps({{
        "workspace": {{"id": "ws-uuid-1", "subdomain": "example-cloud"}},
        "person": {{"id": "p-1", "name": "Test Owner", "role": "owner"}},
        "scopes": ["tickets", "projects"],
        "tickets": {{"contract": "1"}},
    }}))
elif name == "project list":
    print("DEMO       admin     Demo App")
elif name == "project export":
    print(json.dumps({{"project": {{"key": "DEMO"}}, "issue_types": [], "fields": []}}))
elif name == "issue list":
    print(json.dumps(list(db["issues"].values())))
elif name == "issue view":
    issue = db["issues"].get(args[2])
    if not issue:
        sys.stderr.write("error: No issue " + args[2] + " that you can see.\\n")
        sys.exit(1)
    print(json.dumps(issue))
elif name == "issue create":
    key = f"DEMO-{{db['next_num']}}"
    db["next_num"] += 1
    db["issues"][key] = {{
        "key": key, "project": "DEMO", "summary": args[args.index("--summary") + 1],
        "status": "in_progress", "status_category": "in_progress", "version": 1, "transitions": [],
    }}
    save()
    print(json.dumps(db["issues"][key]))
elif name == "issue comment":
    db["comments"].append(args[2])
    save()
    print(json.dumps({{"ok": True, "key": args[2]}}))
elif name == "issue move":
    db["moves"].append(args[2])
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
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread-owner-1")
    ws = tmp_path / "some_workspace"
    ws.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.com"),
    ):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)
    (ws / "note").write_text("the work\n", encoding="utf-8")
    for args in (("add", "--", "note"), ("commit", "-q", "-m", "the work")):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)
    return paths.resolve(), ws, radar.current_actor(), state_file


SOMEONE_ELSE = radar.Actor("someone-else", "codex", True)
NOBODY = radar.Actor("", "codex", False)


def _start(env: Env, *, waiting: bool, owner: radar.Actor | None = None) -> str:
    """An open item. `waiting`: its ticket is not made yet, so its create is queued."""
    cfg, ws, actor, _state_file = env
    started = work.start_work(
        cfg,
        ws,
        owner or actor,
        title="Whose is it",
        project_key="DEMO",
        offline=waiting,
        now=1000,
    )
    return str(started["item"]["id"])


# The commands that act on a criterion need the item to have one.
NEED_A_CONTRACT = ("prove", "waive_as_a_party")


def _contract(env: Env, work_id: str, *, owner: radar.Actor | None = None) -> None:
    cfg, ws, actor, _state_file = env
    work.define_contract(
        cfg, ws, owner or actor, work_id=work_id, criteria=CRITERION, now=1300
    )


def _hand_in(env: Env, work_id: str, *, owner: radar.Actor | None = None) -> None:
    """The owner's hand-in, with no comment asked for: a close needs the work it pins."""
    cfg, ws, actor, _state_file = env
    handed = work.submit_work(
        cfg,
        ws,
        owner or actor,
        work_id=work_id,
        raw_paths=["note"],
        publish_comment=False,
        now=1100,
    )
    assert handed["ok"] is True


def _close(env: Env, work_id: str, *, owner: radar.Actor | None = None) -> None:
    cfg, ws, actor, _state_file = env
    _hand_in(env, work_id, owner=owner)
    closed = work.done_work(
        cfg,
        ws,
        owner or actor,
        work_id=work_id,
        unverified_close=True,
        unverified_reason="closed for the test",
        release_resources=False,
        now=1200,
    )
    assert closed["ok"] is True and closed["status"] in CLOSED


def _item(
    env: Env,
    command: str,
    *,
    closed: bool = False,
    handed_in: bool = False,
    owner: radar.Actor | None = None,
) -> str:
    """An item in the state a test needs for `command`, made by its owner."""
    work_id = _start(env, waiting=command == "complete_create", owner=owner)
    if closed:
        _close(env, work_id, owner=owner)
    elif handed_in or command in ("land", "done"):
        _hand_in(env, work_id, owner=owner)
    if command in NEED_A_CONTRACT:
        _contract(env, work_id, owner=owner)
    return work_id


def _everything(env: Env, work_id: str) -> tuple[Any, ...]:
    """The item, its contracts, its whole history and what the ticket system was sent."""
    cfg, ws, _actor, state_file = env
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        item = dict(
            conn.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
        )
        contracts = conn.execute(
            "SELECT COUNT(*) FROM work_contracts WHERE work_id=?", (work_id,)
        ).fetchone()[0]
        events = [
            str(r[0])
            for r in conn.execute(
                "SELECT kind FROM work_events WHERE work_id=? ORDER BY id", (work_id,)
            )
        ]
    sent = json.loads(state_file.read_text(encoding="utf-8"))
    return item, contracts, events, sent["comments"], sent["moves"]


def _overrides(env: Env, work_id: str) -> list[dict[str, Any]]:
    cfg, ws, _actor, _state_file = env
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        rows = conn.execute(
            "SELECT meta_json FROM work_events WHERE work_id=? AND kind='cross_thread' ORDER BY id",
            (work_id,),
        ).fetchall()
    return [json.loads(str(r[0])) for r in rows]


def _run(
    env: Env, command: str, caller: radar.Actor, work_id: str, *, override: bool = False
) -> Any:
    """One changing command on a named item. The override is passed only when the test means it."""
    cfg, ws, _actor, _state_file = env
    more: dict[str, Any] = {"allow_cross_thread": True} if override else {}
    if command == "complete_create":
        return work.complete_pending_create(
            cfg, ws, caller, work_id=work_id, labels=["changed"], now=2000, **more
        )
    if command == "verify":
        return work.verify_work(
            cfg,
            ws,
            caller,
            work_id=work_id,
            raw_paths=["note"],
            run_tests=False,
            now=2000,
            **more,
        )
    if command == "submit":
        return work.submit_work(
            cfg, ws, caller, work_id=work_id, raw_paths=["note"], now=2000, **more
        )
    if command in ("land", "done"):
        close = work.land_work if command == "land" else work.done_work
        return close(
            cfg,
            ws,
            caller,
            work_id=work_id,
            unverified_close=True,
            unverified_reason="closed for the test",
            release_resources=False,
            now=2000,
            **more,
        )
    if command == "spec":
        return work.define_contract(
            cfg,
            ws,
            caller,
            work_id=work_id,
            criteria=[
                {"code": "AC-2", "text": "A second thing", "proof_class": "manual"}
            ],
            now=2000,
            **more,
        )
    if command == "prove":
        return work.record_proof_attempt(
            cfg,
            ws,
            caller,
            work_id=work_id,
            criterion_codes=["AC-1"],
            evidence_kind="manual",
            note="looked at it",
            ok=True,
            now=2000,
            **more,
        )
    assert command == "waive_as_a_party"
    # A waiver is another party's by design; asked for as a party's own, it is a change like the others.
    return work.grant_waiver(
        cfg,
        ws,
        caller,
        work_id=work_id,
        criterion_code="AC-1",
        reason="Exception",
        approved_by=caller.thread_id,
        require_independent=False,
        allow_cross_thread=override,
        now=2000,
    )


CHANGING = [
    "complete_create",
    "verify",
    "submit",
    "land",
    "done",
    "spec",
    "prove",
    "waive_as_a_party",
]
# The same, less the one that is another party's by design: these take the override and record it.
WITH_OVERRIDE = [c for c in CHANGING if c != "waive_as_a_party"]


def _refused(env: Env, command: str, caller: radar.Actor, work_id: str) -> None:
    before = _everything(env, work_id)
    with pytest.raises(HarnessError) as caught:
        _run(env, command, caller, work_id)
    assert caught.value.code == "work_item_thread_mismatch"
    assert _everything(env, work_id) == before


def _typed(command: str) -> str:
    """The command as a person types it, which is how a record names it."""
    return {"complete_create": "start --work"}.get(command, command)


@pytest.mark.parametrize("command", CHANGING)
def test_another_thread_is_refused_on_an_open_item(env: Env, command: str) -> None:
    _refused(env, command, SOMEONE_ELSE, _item(env, command))


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
@pytest.mark.parametrize("command", CHANGING)
def test_a_caller_without_a_thread_id_owns_no_item(
    env: Env, command: str, closed: bool
) -> None:
    _refused(env, command, NOBODY, _item(env, command, closed=closed))


def test_a_caller_without_a_thread_id_who_names_no_item_reaches_no_owned_one(
    env: Env,
) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, "prove")  # the only item there is, and it has an owner
    before = _everything(env, work_id)
    attempts = (
        lambda: work.record_proof_attempt(
            cfg,
            ws,
            NOBODY,
            criterion_codes=["AC-1"],
            evidence_kind="manual",
            note="looked at it",
            ok=True,
            now=2000,
        ),
        lambda: work.define_contract(cfg, ws, NOBODY, criteria=CRITERION, now=2000),
        lambda: work.done_work(
            cfg,
            ws,
            NOBODY,
            unverified_close=True,
            unverified_reason="not mine",
            release_resources=False,
            now=2000,
        ),
    )
    # With no item named, a command acts on the caller's own latest open item. Nobody's is none.
    for attempt in attempts:
        with pytest.raises(HarnessError) as caught:
            attempt()
        assert caught.value.code == "work_item_not_found"
    assert _everything(env, work_id) == before


@pytest.mark.parametrize("command", WITH_OVERRIDE)
def test_under_the_override_the_command_runs_and_the_history_says_who_used_it(
    env: Env, command: str
) -> None:
    work_id = _item(env, command)
    before = _everything(env, work_id)
    assert _overrides(env, work_id) == []

    _run(env, command, SOMEONE_ELSE, work_id, override=True)
    assert _everything(env, work_id) != before
    assert _overrides(env, work_id) == [
        {"command": _typed(command), "by": "someone-else"}
    ]


@pytest.mark.parametrize("command", WITH_OVERRIDE)
def test_the_owner_leaves_no_such_record_with_or_without_the_option(
    env: Env, command: str
) -> None:
    _cfg, _ws, actor, _state_file = env
    work_id = _item(env, command)
    before = _everything(env, work_id)
    # A lead's tooling passes the option always; on its own item that is not an override.
    _run(env, command, actor, work_id, override=True)
    assert _everything(env, work_id) != before
    assert _overrides(env, work_id) == []


HOST_ID = {"T3CODE_THREAD_ID": "host-thread-1"}
NATIVE_ID = {"CLAUDE_CODE_SESSION_ID": "native-session-1"}


@pytest.mark.parametrize("command", WITH_OVERRIDE)
def test_an_owner_known_under_an_id_recorded_earlier_needs_no_override(
    env: Env, command: str
) -> None:
    # Started while the host's thread and the session's own id were both known; back under the second alone.
    both = radar.current_actor({**HOST_ID, **NATIVE_ID})
    native_alone = radar.current_actor(NATIVE_ID)
    assert (both.thread_id, native_alone.thread_id) == (
        "host-thread-1",
        "native-session-1",
    )
    work_id = _item(env, command, owner=both)
    before = _everything(env, work_id)
    _run(env, command, native_alone, work_id)
    assert _everything(env, work_id) != before
    assert _overrides(env, work_id) == []


# ---- A closed item


def test_the_pending_create_of_a_closed_item_is_still_its_owners(env: Env) -> None:
    work_id = _item(env, "complete_create", closed=True)
    _refused(env, "complete_create", SOMEONE_ELSE, work_id)
    _run(env, "complete_create", SOMEONE_ELSE, work_id, override=True)
    assert _overrides(env, work_id) == [
        {"command": "start --work", "by": "someone-else"}
    ]


@pytest.mark.parametrize(
    "caller",
    ["the_owner", "another_thread", "another_thread_with_the_override"],
)
@pytest.mark.parametrize("command", ["submit", "verify"])
def test_a_hand_in_and_a_named_verification_end_at_a_closed_item(
    env: Env, command: str, caller: str
) -> None:
    _cfg, _ws, actor, _state_file = env
    work_id = _item(env, command, closed=True)
    before = _everything(env, work_id)
    with pytest.raises(HarnessError) as caught:
        if caller == "the_owner":
            _run(env, command, actor, work_id)
        else:
            _run(
                env,
                command,
                SOMEONE_ELSE,
                work_id,
                override=caller.endswith("override"),
            )
    assert caught.value.code == "work_item_closed"
    # Nothing ran and nothing was sent.
    assert _everything(env, work_id) == before


# The state kept from the installed build, pinned so that a change to it shows.
AS_BEFORE_ON_A_CLOSED_ITEM = ["land", "done", "spec", "prove", "waive_as_a_party"]


@pytest.mark.parametrize("command", AS_BEFORE_ON_A_CLOSED_ITEM)
def test_a_closed_item_is_as_open_to_another_thread_as_on_the_installed_build(
    env: Env, command: str
) -> None:
    work_id = _item(env, command, closed=True)
    before = _everything(env, work_id)
    _run(env, command, SOMEONE_ELSE, work_id)
    assert _everything(env, work_id) != before
    # The override was not passed, so there is none to record.
    assert _overrides(env, work_id) == []


@pytest.mark.parametrize("command", ["land", "done", "spec", "prove"])
def test_the_override_on_a_closed_item_is_recorded_like_any_other(
    env: Env, command: str
) -> None:
    work_id = _item(env, command, closed=True)
    _run(env, command, SOMEONE_ELSE, work_id, override=True)
    assert _overrides(env, work_id) == [{"command": command, "by": "someone-else"}]


def test_the_road_from_landed_to_done_stays_open_to_the_owner(env: Env) -> None:
    cfg, ws, actor, _state_file = env
    work_id = _item(env, "land")
    landed = work.land_work(
        cfg,
        ws,
        actor,
        work_id=work_id,
        unverified_close=True,
        unverified_reason="landed for the test",
        release_resources=False,
        now=1200,
    )
    assert landed["ok"] is True
    _contract(env, work_id)
    before = _everything(env, work_id)
    # Proof gathered after landing, on the deployed revision, is how a landed item becomes done.
    _run(env, "prove", actor, work_id)
    assert _everything(env, work_id)[2] == [*before[2], "proof_attempt"]


# ---- An item nobody is recorded as owning


def test_an_item_with_no_stored_owner_is_open_to_any_caller(env: Env) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, "prove")
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        conn.execute("UPDATE work_items SET thread_id='' WHERE id=?", (work_id,))
    before = _everything(env, work_id)
    _run(env, "prove", SOMEONE_ELSE, work_id)
    _run(env, "prove", NOBODY, work_id)
    assert len(_everything(env, work_id)[2]) == len(before[2]) + 2
    assert _overrides(env, work_id) == []


# ---- What the command line says


@pytest.mark.parametrize(
    "action", ["start", "verify", "submit", "spec", "prove", "land", "done"]
)
def test_the_refusal_prints_the_command_with_the_override(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    _cfg, ws, _actor, _state_file = env
    work_id = _start(env, waiting=action == "start")
    monkeypatch.setenv("T3CODE_THREAD_ID", "someone-else")
    typed = {
        "start": ["start", "--work", work_id, "--labels", "a-private-label"],
        "spec": ["spec", work_id, "--ac", "AC-2|manual|A private remark"],
        "prove": [
            "prove",
            work_id,
            "--ac",
            "AC-1",
            "--manual",
            "--note",
            "A private remark",
        ],
        "submit": ["submit", work_id, "--note", "A private remark"],
    }.get(action, [action, work_id])
    capsys.readouterr()
    assert harness_cli.main(["work", "--workspace", str(ws), *typed]) == 1
    said = capsys.readouterr()
    assert "error code=work_item_thread_mismatch" in said.out + said.err
    assert "belongs to another thread" in said.out
    named = f"--work {work_id}" if action == "start" else work_id
    assert f"harness work {action} {named} --allow-cross-thread" in said.out
    # What else was typed is not repeated: a command line can hold a person's address or private text.
    assert "rivate" not in said.out + said.err

    # The printed command is one the command line takes.
    again = ["work", "--workspace", str(ws), *typed, "--allow-cross-thread"]
    capsys.readouterr()
    harness_cli.main(again)
    assert "work_item_thread_mismatch" not in "".join(capsys.readouterr())


_ONE_COMMAND = "import sys, harness_cli; sys.exit(harness_cli.main(sys.argv[1:]))"


def test_each_command_at_a_plain_terminal_has_an_id_of_its_own_and_none_is_empty(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, _actor, _state_file = env
    monkeypatch.delenv(
        "T3CODE_THREAD_ID"
    )  # no session of any kind: a person at a terminal

    def typed(*argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", _ONE_COMMAND, "work", "--workspace", str(ws), *argv],
            capture_output=True,
            text=True,
            timeout=120,
        )

    started = typed("start", "Typed by hand", "--project", "DEMO", "--offline")
    assert started.returncode == 0, started.stderr
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        work_id, owner = conn.execute("SELECT id, thread_id FROM work_items").fetchone()
    assert owner.startswith("shell:") and owner != "shell:"

    # The person's next command is another process, so another id: as before, it needs the option, and
    # is told so with the command to run.
    criterion = ("--ac", "AC-1|manual|The page loads")
    refused = typed("spec", work_id, *criterion)
    assert refused.returncode == 1
    assert "error code=work_item_thread_mismatch" in refused.stderr
    assert f"harness work spec {work_id} --allow-cross-thread" in refused.stdout
    accepted = typed("spec", work_id, *criterion, "--allow-cross-thread")
    assert accepted.returncode == 0, accepted.stderr
