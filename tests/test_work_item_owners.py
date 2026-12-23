"""A work item is changed by one of its owners, or under the override, and another thread's change leaves a record.

An owner is known under every id recorded for it. A caller with no thread id changes no item and starts
none. Two commands are for open work only: a hand-in and the verification of a named item end at a closed
item, for every caller. A caller who is not an owner and changes an item that has one leaves a record,
whether it passed the override or met the one state where none is asked for.

One state is kept as the installed build has it: a closed item is open to another thread in the commands
that close it, change its contract or record proof for it. Only the command that completes a pending
create, which is new, asks for the owner there too. The tests below pin that state as it is today.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
import stat
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    colophon_tickets,
    locks,
    paths,
    radar,
    receipts,
    verify,
    work,
)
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


def _producers(env: Env) -> list[tuple[Any, ...]]:
    """Every party recorded for any item, and every item's owner: what a refused caller must not add to."""
    cfg, ws, _actor, _state_file = env
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        parties = conn.execute(
            "SELECT work_id, thread_id, role FROM work_producers ORDER BY 1, 2, 3"
        ).fetchall()
        owners = conn.execute(
            "SELECT id, thread_id, version FROM work_items ORDER BY 1"
        ).fetchall()
    return [tuple(r) for r in (*parties, *owners)]


def _others(command: str, *, override: bool) -> list[dict[str, Any]]:
    """The one record SOMEONE_ELSE leaves for a command."""
    return [{"command": command, "by": "someone-else", "override": override}]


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


@pytest.mark.parametrize("override", [False, True], ids=["plain", "with_the_override"])
@pytest.mark.parametrize("state", ["open", "closed", "with_no_owner"])
@pytest.mark.parametrize("command", CHANGING)
def test_a_caller_without_a_thread_id_changes_no_item(
    env: Env, command: str, state: str, override: bool
) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, command, closed=state == "closed")
    if state == "with_no_owner":
        with work.open_db(cfg, ws, write=True) as conn:
            assert conn is not None
            conn.execute("UPDATE work_items SET thread_id='' WHERE id=?", (work_id,))
    before, recorded = _everything(env, work_id), _producers(env)
    with pytest.raises(HarnessError) as caught:
        _run(env, command, NOBODY, work_id, override=override)
    # A code of its own: the override does not help this caller, so nothing may point it there.
    assert caught.value.code == "work_caller_unidentified"
    assert _everything(env, work_id) == before
    # The write sites, not only the check: no party was added, with an empty id or any other.
    assert _producers(env) == recorded


NOT_AN_ID = {
    "a_zero_width_space": "\u200b",
    "a_null": "\x00",
    "a_byte_order_mark": "\ufeff",
    "a_bell_inside": "thread\x07one",
    "a_zero_width_space_inside": "thread\u200bone",
    "padding_around_nothing_visible": " \u200b\t",
}


@pytest.mark.parametrize("command", ["start", *CHANGING])
def test_an_id_of_characters_nobody_can_see_is_no_id_in_any_command(
    env: Env, command: str
) -> None:
    cfg, ws, _actor, state_file = env
    unseen = radar.Actor(NOT_AN_ID["a_zero_width_space"], "codex", True)
    work_id = _item(env, "verify" if command == "start" else command)
    before, recorded = _everything(env, work_id), _producers(env)
    sent = state_file.read_text(encoding="utf-8")
    with pytest.raises(HarnessError) as caught:
        if command == "start":
            work.start_work(
                cfg, ws, unseen, title="By nobody", project_key="DEMO", now=3000
            )
        else:
            _run(env, command, unseen, work_id, override=True)
    assert caught.value.code == "work_caller_unidentified"
    assert _everything(env, work_id) == before
    assert _producers(env) == recorded
    assert state_file.read_text(encoding="utf-8") == sent


@pytest.mark.parametrize("raw", NOT_AN_ID.values(), ids=NOT_AN_ID.keys())
def test_what_is_not_a_usable_id(env: Env, raw: str) -> None:
    cfg, ws, _actor, _state_file = env
    _start(env, waiting=True)
    recorded = _producers(env)
    with pytest.raises(HarnessError) as caught:
        work.start_work(
            cfg,
            ws,
            radar.Actor(raw, "codex", True),
            title="By nobody",
            project_key="DEMO",
            offline=True,
            now=3000,
        )
    assert caught.value.code == "work_caller_unidentified"
    assert _producers(env) == recorded


def test_a_padded_id_is_read_in_one_cleaned_form_by_every_comparison(env: Env) -> None:
    cfg, ws, actor, _state_file = env
    work_id = _item(env, "prove")
    # The owner, with padding around its ID: still the owner, so no option is needed and no record is left.
    padded_owner = radar.Actor(
        f"  {actor.thread_id}\t", actor.provider, actor.steerable
    )
    _run(env, "prove", padded_owner, work_id)
    assert _overrides(env, work_id) == []
    # Another thread, padded: recorded under its cleaned ID.
    padded_other = radar.Actor("  someone-else \n", "codex", True)
    _run(env, "prove", padded_other, work_id, override=True)
    assert _overrides(env, work_id) == _others("prove", override=True)
    # A start stores the cleaned form as the owner, and as every party it notes.
    started = work.start_work(
        cfg,
        ws,
        radar.Actor("  a-new-thread  ", "codex", True),
        title="Started with padding",
        project_key="DEMO",
        offline=True,
        now=3000,
    )
    assert started["item"]["thread_id"] == "a-new-thread"
    stored = [str(row[1]) for row in _producers(env)]
    assert stored and all(one == one.strip() for one in stored)
    assert "a-new-thread" in stored


# A stored owner, and whether SOMEONE_ELSE needs the option to change the item. No command stores an owner
# in the last three forms; code outside the commands could have, before IDs were cleaned on the way in.
STORED_OWNERS = {
    "none": ("", False),
    "only_spaces": ("   ", False),
    "the_callers_own_id": ("someone-else", False),
    "the_callers_id_with_padding": ("  someone-else  ", True),
    "only_a_tab": ("\t", True),
    "a_zero_width_space": ("\u200b", True),
}


@pytest.mark.parametrize(
    ("stored", "needs_the_option"), STORED_OWNERS.values(), ids=STORED_OWNERS.keys()
)
@pytest.mark.parametrize("command", ["prove", "spec"])
def test_who_is_let_in_and_who_is_recorded_never_disagree(
    env: Env, command: str, stored: str, needs_the_option: bool
) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, command)
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        conn.execute("UPDATE work_items SET thread_id=? WHERE id=?", (stored, work_id))
    # The owner is compared as stored, by the check that lets a caller in and by the record alike: nobody
    # comes in without the option and is then recorded as a stranger, and nobody needs it and leaves none.
    if needs_the_option:
        with pytest.raises(HarnessError) as caught:
            _run(env, command, SOMEONE_ELSE, work_id)
        assert caught.value.code == "work_item_thread_mismatch"
        assert _overrides(env, work_id) == []
        _run(env, command, SOMEONE_ELSE, work_id, override=True)
        assert _overrides(env, work_id) == _others(command, override=True)
    else:
        _run(env, command, SOMEONE_ELSE, work_id)
        assert _overrides(env, work_id) == []


@pytest.mark.parametrize(
    "how",
    [
        "a_new_item",
        "a_new_item_offline",
        "the_ticket_of_an_open_item",
        "the_ticket_of_a_closed_item",
        "a_ticket_no_item_holds",
    ],
)
def test_a_caller_without_a_thread_id_starts_nothing_and_takes_nothing_over(
    env: Env, how: str
) -> None:
    cfg, ws, _actor, state_file = env
    work_id = _item(env, "verify", closed=how == "the_ticket_of_a_closed_item")
    before, recorded = _everything(env, work_id), _producers(env)
    sent = state_file.read_text(encoding="utf-8")
    with pytest.raises(HarnessError) as caught:
        if how.startswith("a_new_item"):
            work.start_work(
                cfg,
                ws,
                NOBODY,
                title="Started by nobody",
                project_key="DEMO",
                offline=how.endswith("offline"),
                now=3000,
            )
        else:
            key = str(before[0]["colophon_key"]) if "item" in how else "DEMO-99"
            work.start_work(cfg, ws, NOBODY, ticket_key=key, now=3000)
    assert caught.value.code == "work_caller_unidentified"
    assert _everything(env, work_id) == before
    assert _producers(env) == recorded
    # Refused before anything was asked of the ticket system.
    assert state_file.read_text(encoding="utf-8") == sent


def test_a_caller_without_a_thread_id_who_names_no_item_reaches_none(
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
    # With no item named, a command acts on the caller's own latest open item. A caller with no id has
    # none and is told what it lacks, before any item is looked for.
    for attempt in attempts:
        with pytest.raises(HarnessError) as caught:
            attempt()
        assert caught.value.code == "work_caller_unidentified"
    assert _everything(env, work_id) == before


def test_a_check_of_paths_alone_is_refused_to_a_caller_without_a_thread_id(
    env: Env,
) -> None:
    cfg, ws, actor, _state_file = env
    # No item is written, but a receipt is, and it names its author: an owner's later hand-in of the same
    # tree would rest on it and record a party with no id.
    with pytest.raises(HarnessError) as caught:
        work.verify_work(cfg, ws, NOBODY, raw_paths=["note"], run_tests=False, now=2000)
    assert caught.value.code == "work_caller_unidentified"
    # The same check by a caller that has an id runs.
    assert "ok" in work.verify_work(
        cfg, ws, actor, raw_paths=["note"], run_tests=False, now=2000
    )


@pytest.mark.parametrize("command", WITH_OVERRIDE)
def test_under_the_override_the_command_runs_and_the_history_says_who_used_it(
    env: Env, command: str
) -> None:
    work_id = _item(env, command)
    before = _everything(env, work_id)
    assert _overrides(env, work_id) == []

    _run(env, command, SOMEONE_ELSE, work_id, override=True)
    assert _everything(env, work_id) != before
    assert _overrides(env, work_id) == _others(_typed(command), override=True)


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
    assert _overrides(env, work_id) == _others("start --work", override=True)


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
    # No option was asked for, and the change is another thread's all the same: the record says both.
    # A waiver is another party's by design and is its own record.
    assert _overrides(env, work_id) == (
        [] if command == "waive_as_a_party" else _others(command, override=False)
    )


@pytest.mark.parametrize("command", ["land", "done", "spec", "prove"])
def test_the_override_on_a_closed_item_is_recorded_like_any_other(
    env: Env, command: str
) -> None:
    work_id = _item(env, command, closed=True)
    _run(env, command, SOMEONE_ELSE, work_id, override=True)
    assert _overrides(env, work_id) == _others(command, override=True)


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


# ---- The record follows the fact, not the option


def _version(env: Env, work_id: str) -> int:
    return int(_everything(env, work_id)[0]["version"])


@pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
def test_a_hand_in_that_stops_has_changed_nothing_on_the_item(
    env: Env, strict: bool
) -> None:
    cfg, ws, _actor, _state_file = env
    # A contract with an unproven criterion: the hand-in stops at it. The check of the files that it
    # looked at was made by somebody the item does not know, and does not make them a party of it.
    work_id = _item(env, "prove")
    if not strict:
        # A plain hand-in makes no check of its own: it rests on one the caller ran before, on no item.
        work.verify_work(
            cfg, ws, SOMEONE_ELSE, raw_paths=["note"], run_tests=False, now=1400
        )
    before, recorded = _version(env, work_id), _producers(env)
    stopped = work.submit_work(
        cfg,
        ws,
        SOMEONE_ELSE,
        work_id=work_id,
        raw_paths=["note"],
        strict=strict,
        allow_cross_thread=True,
        now=2000,
    )
    assert stopped["ok"] is False
    assert _everything(env, work_id)[0]["status"] == "in_progress"
    assert (_version(env, work_id), _producers(env)) == (before, recorded)
    assert _overrides(env, work_id) == []


def test_one_check_leaves_one_record_whatever_it_attaches(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws, actor, _state_file = env
    work_id = _start(env, waiting=False)
    work.define_contract(
        cfg,
        ws,
        actor,
        work_id=work_id,
        criteria=[{"code": "AC-1", "text": "The tests pass", "proof_class": "test"}],
        now=1300,
    )
    # A check that failed: the command attaches a failing proof attempt for every `test` criterion itself.
    failed: dict[str, Any] = {
        "receipt_id": "rcpt-made-up-1",
        "repo": ".",
        "tree_sha": "2" * 40,
        "ok": False,
        "run_tests": True,
        "author_model": "some-model",
        "author_provider": "codex",
        "author_ids": ["someone-else"],
    }

    def the_check(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return {
            "ok": False,
            "receipt_id": failed["receipt_id"],
            "tree_sha": failed["tree_sha"],
            "targets": ["note"],
            "cached": False,
            "duration_ms": 1,
            "receipt": failed,
        }

    def its_receipt(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return failed

    monkeypatch.setattr(verify, "verify_changed", the_check)
    monkeypatch.setattr(receipts, "get_receipt", its_receipt)
    checked = work.verify_work(
        cfg, ws, SOMEONE_ELSE, work_id=work_id, allow_cross_thread=True, now=2000
    )
    assert len(checked["auto_proof_attempts"]) == 1
    assert _everything(env, work_id)[2].count("proof_attempt") == 1
    # One command, one record, named after the command that was typed.
    assert _overrides(env, work_id) == _others("verify", override=True)


def test_a_hand_in_that_goes_through_leaves_one_record_not_two(env: Env) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, "submit")
    recorded = _producers(env)
    handed = work.submit_work(
        cfg,
        ws,
        SOMEONE_ELSE,
        work_id=work_id,
        raw_paths=["note"],
        publish_comment=False,
        allow_cross_thread=True,
        now=2000,
    )
    assert handed["ok"] is True
    assert _producers(env) != recorded
    assert _overrides(env, work_id) == _others("submit", override=True)


@pytest.mark.parametrize("closed", [False, True], ids=["an_open_item", "a_closed_item"])
def test_starting_from_the_ticket_of_another_threads_item_takes_it_over_and_says_so(
    env: Env, closed: bool
) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, "verify", closed=closed)
    key = str(_everything(env, work_id)[0]["colophon_key"])
    # Kept for this install: starting an item again is a used road, so a thread with an id is let through.
    taken = work.start_work(cfg, ws, SOMEONE_ELSE, ticket_key=key, now=3000)
    assert taken["ok"] is True
    item = _everything(env, work_id)[0]
    assert (item["thread_id"], item["status"]) == ("someone-else", "in_progress")
    assert _overrides(env, work_id) == _others("start --ticket", override=False)


def test_an_owner_starting_its_own_item_again_leaves_no_record(env: Env) -> None:
    cfg, ws, actor, _state_file = env
    work_id = _item(env, "verify", closed=True)
    key = str(_everything(env, work_id)[0]["colophon_key"])
    again = work.start_work(cfg, ws, actor, ticket_key=key, now=3000)
    assert again["ok"] is True
    assert _everything(env, work_id)[0]["status"] == "in_progress"
    assert _overrides(env, work_id) == []


# ---- A takeover moves ownership


def _party(main: str, *more: str) -> radar.Actor:
    """A caller known under several IDs at once, as a session with a host's ID and a provider's own."""
    return radar.Actor(main, "codex", True, observed=frozenset({main, *more}))


def _taken_over(
    env: Env, command: str, *, by: radar.Actor = SOMEONE_ELSE, at: int = 1500
) -> tuple[str, str]:
    """An item ready for `command`, started again from its ticket by a thread that did not own it."""
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, command)
    key = str(_everything(env, work_id)[0]["colophon_key"])
    assert work.start_work(cfg, ws, by, ticket_key=key, now=at)["ok"] is True
    return work_id, key


def _owner_marks(env: Env, work_id: str) -> dict[str, int]:
    """Each owner row of the item, and when another thread took the item over from it (0: it owns)."""
    cfg, ws, _actor, _state_file = env
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        rows = conn.execute(
            "SELECT thread_id, displaced_at FROM work_producers WHERE work_id=? AND role='owner'",
            (work_id,),
        ).fetchall()
    return {str(row[0]): int(row[1]) for row in rows}


@pytest.mark.parametrize(
    "command", ["verify", "submit", "spec", "prove", "land", "done"]
)
def test_after_a_takeover_the_earlier_owner_is_another_thread(
    env: Env, command: str
) -> None:
    _cfg, _ws, actor, _state_file = env
    work_id, _key = _taken_over(env, command)
    recorded = _overrides(env, work_id)
    # No option, no change and no record: what any other thread gets.
    _refused(env, command, actor, work_id)
    assert _overrides(env, work_id) == recorded


@pytest.mark.parametrize("command", ["verify", "submit", "spec", "prove"])
def test_after_a_takeover_the_earlier_owners_change_is_recorded_like_any_other_threads(
    env: Env, command: str
) -> None:
    _cfg, _ws, actor, _state_file = env
    work_id, _key = _taken_over(env, command)
    _run(env, command, actor, work_id, override=True)
    assert _overrides(env, work_id) == [
        {"command": "start --ticket", "by": "someone-else", "override": False},
        {"command": command, "by": actor.thread_id, "override": True},
    ]


@pytest.mark.parametrize("taken", [True, False])
def test_a_close_releases_what_its_own_owner_holds_and_nothing_of_a_later_one(
    env: Env, monkeypatch: pytest.MonkeyPatch, taken: bool
) -> None:
    """The ticket call of a close can take long. Somebody can take the item over until it answers."""
    cfg, ws, _actor, _state_file = env
    (ws / "migrations/versions").mkdir(parents=True)
    names = ("owner", "owner-before", "next-owner")
    owner, before, later = (radar.Actor(name, "codex", True) for name in names)
    work_id = _start(env, waiting=False, owner=_party("owner", "owner-before"))
    key = str(_everything(env, work_id)[0]["colophon_key"])

    def takes(who: radar.Actor) -> None:
        radar.claim_paths(cfg, ws, who, ["note"])
        locks.acquire_lock(cfg, ws, who, f"deploy-{who.thread_id}")
        locks.allocate_migration(cfg, ws, who, versions_dir="migrations/versions")

    def held() -> dict[str, tuple[bool, bool, bool]]:
        """For each of them whether they have a claim, a lock and a reserved migration number."""
        claims = {c.thread_id for c in radar.active_claims(cfg, ws)[0]}
        has = {lock["owner_thread"] for lock in locks.list_locks(cfg, ws)}
        slots = {slot["owner_thread"] for slot in locks.list_migrations(cfg, ws)}
        return {name: (name in claims, name in has, name in slots) for name in names}

    for who in (owner, before):
        takes(who)
    said = colophon_tickets.comment_issue

    def meanwhile(*given: Any, **named: Any) -> Any:
        if taken:
            assert work.start_work(cfg, ws, later, ticket_key=key)["ok"]
        takes(later)
        return said(*given, **named)

    monkeypatch.setattr(colophon_tickets, "comment_issue", meanwhile)
    closed = work.done_work(cfg, ws, owner, work_id=work_id)
    assert closed["ok"] and closed["comment_posted"], closed
    assert closed["released"] == {"radar_claims": 2, "locks": 2, "migrations": 2}
    nothing, everything = (False,) * 3, (True,) * 3
    assert held() == dict(zip(names, (nothing, nothing, everything), strict=True))
    if taken:
        assert _owner_marks(env, work_id)["next-owner"] == 0


def test_the_earlier_owner_stays_a_party_and_its_mark_is_the_instant_of_the_record(
    env: Env,
) -> None:
    cfg, ws, actor, _state_file = env
    work_id, _key = _taken_over(env, "prove", at=1500)
    # Still an owner row, so every reader of the item's parties reads what it read before.
    assert _owner_marks(env, work_id) == {actor.thread_id: 1500, "someone-else": 0}
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        (recorded_at,) = conn.execute(
            "SELECT created_at FROM work_events WHERE work_id=? AND kind='cross_thread'",
            (work_id,),
        ).fetchone()
    assert recorded_at == 1500
    generation = int(_everything(env, work_id)[0]["active_contract_gen"])
    parties = {
        (str(row["thread_id"]), str(row["role"]))
        for row in work.producer_history(cfg, ws, work_id, generation)
    }
    assert {(actor.thread_id, "owner"), ("someone-else", "owner")} <= parties


def test_an_earlier_owner_that_takes_its_item_back_owns_it_again_and_is_recorded(
    env: Env,
) -> None:
    cfg, ws, actor, _state_file = env
    work_id, key = _taken_over(env, "prove", at=1500)
    assert work.start_work(cfg, ws, actor, ticket_key=key, now=1600)["ok"] is True
    took = {"command": "start --ticket", "override": False}
    assert _overrides(env, work_id) == [
        {**took, "by": "someone-else"},
        {**took, "by": actor.thread_id},
    ]
    assert _owner_marks(env, work_id) == {actor.thread_id: 0, "someone-else": 1600}
    # Its own again: no option and no record. The thread it took the item back from is the other one now.
    _run(env, "prove", actor, work_id)
    _refused(env, "prove", SOMEONE_ELSE, work_id)
    assert len(_overrides(env, work_id)) == 2
    # Taken a second time: marked again, with nothing left over from the first time.
    assert work.start_work(cfg, ws, SOMEONE_ELSE, ticket_key=key, now=1700)["ok"]
    assert _owner_marks(env, work_id) == {actor.thread_id: 1700, "someone-else": 0}
    _refused(env, "prove", actor, work_id)
    _run(env, "prove", SOMEONE_ELSE, work_id)
    assert len(_overrides(env, work_id)) == 3


def test_every_id_of_the_earlier_owner_stops_owning_and_comes_back_together(
    env: Env,
) -> None:
    cfg, ws, _actor, _state_file = env
    first = _party("host-1", "native-1")
    work_id = _item(env, "prove", owner=first)
    key = str(_everything(env, work_id)[0]["colophon_key"])
    assert work.start_work(cfg, ws, SOMEONE_ELSE, ticket_key=key, now=1500)["ok"]
    assert _owner_marks(env, work_id) == {
        "host-1": 1500,
        "native-1": 1500,
        "someone-else": 0,
    }
    for one in ("host-1", "native-1"):
        _refused(env, "prove", _party(one), work_id)
    # Taken back under one of its IDs: the row its thread wrote for the other comes back with it.
    assert work.start_work(cfg, ws, _party("host-1"), ticket_key=key, now=1600)["ok"]
    assert _owner_marks(env, work_id) == {
        "host-1": 0,
        "native-1": 0,
        "someone-else": 1600,
    }
    _run(env, "prove", _party("native-1"), work_id)
    assert len(_overrides(env, work_id)) == 2


def test_the_same_party_under_a_new_id_and_an_old_one_takes_nothing_over(
    env: Env,
) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, "prove", owner=_party("host-1", "native-1"))
    key = str(_everything(env, work_id)[0]["colophon_key"])
    again = work.start_work(
        cfg, ws, _party("host-2", "native-1"), ticket_key=key, now=1500
    )
    assert again["ok"] is True
    assert _everything(env, work_id)[0]["thread_id"] == "host-2"
    # Known through the ID it kept, so it is the owner arriving, not another thread: no record, and every
    # ID it ever had goes on owning.
    for one in ("host-1", "native-1", "host-2"):
        _run(env, "prove", _party(one), work_id)
    assert _overrides(env, work_id) == []


def test_two_threads_taking_an_item_over_at_once_leave_one_owner(env: Env) -> None:
    cfg, ws, actor, _state_file = env
    work_id = _item(env, "prove")
    key = str(_everything(env, work_id)[0]["colophon_key"])
    rivals = [_party("rival-one"), _party("rival-two")]
    together = threading.Barrier(len(rivals))
    failed: list[BaseException] = []

    def take(who: radar.Actor) -> None:
        try:
            together.wait(timeout=60)
            work.start_work(cfg, ws, who, ticket_key=key, now=1500)
        except BaseException as exc:  # reported below, in the test's own thread
            failed.append(exc)

    running = [threading.Thread(target=take, args=(who,)) for who in rivals]
    for one in running:
        one.start()
    for one in running:
        one.join(timeout=240)
    assert failed == [] and not any(one.is_alive() for one in running)
    # The store's write lock put them in an order. Each was another thread when its turn came, so each
    # is recorded, and the second took the item from the first.
    owner_now = str(_everything(env, work_id)[0]["thread_id"])
    last, first = sorted(rivals, key=lambda who: who.thread_id != owner_now)
    assert [str(record["by"]) for record in _overrides(env, work_id)] == [
        first.thread_id,
        last.thread_id,
    ]
    assert _owner_marks(env, work_id) == {
        actor.thread_id: 1500,
        first.thread_id: 1500,
        last.thread_id: 0,
    }
    # The first holds an answer that is no longer true, and is refused at its next command.
    _refused(env, "prove", first, work_id)
    _refused(env, "prove", actor, work_id)
    _run(env, "prove", last, work_id)
    assert len(_overrides(env, work_id)) == 2


EARLIER_STORES = {
    "with_no_parties_table": "",
    "as_the_installed_build_made_it": "",
    "without_the_mark": ", actor_thread TEXT NOT NULL DEFAULT '', seen_json TEXT NOT NULL DEFAULT '[]'",
}


def _parties_columns(env: Env) -> list[str]:
    cfg, ws, _actor, _state_file = env
    with closing(sqlite3.connect(work.db_path(cfg, ws))) as db:
        return [str(row[1]) for row in db.execute("PRAGMA table_info(work_producers)")]


def _reads_as_an_owner(env: Env, work_id: str, caller: radar.Actor) -> bool:
    """Whether a command that only reads the store takes `caller` for an owner of the item."""
    cfg, ws, _actor, _state_file = env
    try:
        work.evaluate_completion_decision(cfg, ws, caller, work_id=work_id, now=1400)
    except HarnessError as refused:
        assert refused.code == "work_item_thread_mismatch"
        return False
    return True


def _as_an_earlier_build_left_it(env: Env, store: str) -> None:
    """The parties table as an earlier build left it, with the rows it could hold."""
    cfg, ws, _actor, _state_file = env
    more = EARLIER_STORES[store]
    names = "work_id,thread_id,provider,model,role" + "".join(
        "," + column.split()[0] for column in more.split(",") if column.strip()
    )
    with closing(sqlite3.connect(work.db_path(cfg, ws))) as db, db:
        if store == "with_no_parties_table":
            db.execute("DROP TABLE work_producers")
            return
        db.executescript(
            f"""CREATE TABLE earlier(work_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                  provider TEXT NOT NULL, model TEXT NOT NULL, role TEXT NOT NULL{more},
                  PRIMARY KEY(work_id,thread_id,provider,model,role)) STRICT;
                INSERT INTO earlier SELECT {names} FROM work_producers;
                DROP TABLE work_producers;
                ALTER TABLE earlier RENAME TO work_producers;"""
        )


@pytest.mark.parametrize("store", EARLIER_STORES)
def test_a_store_an_earlier_build_left_is_read_as_it_is_and_marked_from_the_next_write(
    env: Env, store: str
) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, "prove", owner=_party("host-1", "native-1"))
    key = str(_everything(env, work_id)[0]["colophon_key"])
    _as_an_earlier_build_left_it(env, store)
    before = _parties_columns(env)
    assert "displaced_at" not in before
    # A read changes no store and answers with what this one holds. Without the table the stored thread
    # is all there is; with it, no owner in it was ever displaced, so every owner row counts.
    assert _reads_as_an_owner(env, work_id, _party("host-1")) is True
    assert _reads_as_an_owner(env, work_id, _party("native-1")) is bool(before)
    assert _reads_as_an_owner(env, work_id, SOMEONE_ELSE) is False
    assert _parties_columns(env) == before
    # The first write adds the column at the end, and a takeover in that same store is marked.
    assert work.start_work(cfg, ws, SOMEONE_ELSE, ticket_key=key, now=1500)["ok"]
    assert _parties_columns(env)[-3:] == ["actor_thread", "seen_json", "displaced_at"]
    marks = _owner_marks(env, work_id)
    assert marks["someone-else"] == 0
    assert all(at == 1500 for thread, at in marks.items() if thread != "someone-else")
    for one in ("host-1", "native-1"):
        _refused(env, "prove", _party(one), work_id)


def _work_store_statements(env: Env, run: Callable[[], object]) -> list[str]:
    """Every statement `run` sends to this workspace's work store, in order."""
    cfg, ws, _actor, _state_file = env
    store = str(work.db_path(cfg, ws))
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real_connect(*args, **kwargs)
        if store in str(args[0]):
            connection.set_trace_callback(statements.append)
        return connection

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", traced)
        run()
    return statements


@pytest.mark.parametrize(
    "store", ["as_the_installed_build_made_it", "without_the_mark", "current"]
)
def test_one_listing_of_the_parties_table_answers_for_every_column_an_open_adds(
    env: Env, store: str
) -> None:
    cfg, ws, _actor, _state_file = env
    _item(env, "prove")
    if store != "current":
        _as_an_earlier_build_left_it(env, store)

    def write_open() -> None:
        with work.open_db(cfg, ws, write=True):
            pass

    sent = _work_store_statements(env, write_open)
    listings = [text for text in sent if "table_info(work_producers)" in text]
    added = [
        text.split("ADD COLUMN ")[1].split()[0]
        for text in sent
        if "ALTER TABLE work_producers" in text
    ]
    assert len(listings) == 1
    missing = {
        "as_the_installed_build_made_it": ["actor_thread", "seen_json", "displaced_at"],
        "without_the_mark": ["displaced_at"],
        "current": [],
    }
    assert added == missing[store]
    # Nothing is left to add: the next open adds no column, lists the table once, and sends what every
    # open after it sends. For a store that was current already, that is what the first one sent.
    again = _work_store_statements(env, write_open)
    assert not any("ALTER TABLE" in text for text in again)
    assert len([text for text in again if "table_info(work_producers)" in text]) == 1
    assert len(_work_store_statements(env, write_open)) == len(again)
    if store == "current":
        assert len(again) == len(sent)


def test_a_takeover_costs_one_statement_more_than_a_start_however_many_parties_there_are(
    env: Env,
) -> None:
    cfg, ws, actor, _state_file = env
    work_id = _item(env, "prove")
    key = str(_everything(env, work_id)[0]["colophon_key"])

    def started_by(who: radar.Actor, at: int) -> list[str]:
        return _work_store_statements(
            env, lambda: work.start_work(cfg, ws, who, ticket_key=key, now=at)
        )

    def proved_by(who: radar.Actor) -> int:
        return len(
            _work_store_statements(env, lambda: _run(env, "prove", who, work_id))
        )

    # One party on the item: its owner starts it again, then another thread takes it over.
    own, taken, proving = started_by(actor, 1400), started_by(SOMEONE_ELSE, 1500), 0
    proving = proved_by(SOMEONE_ELSE)
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        conn.executemany(
            "INSERT INTO work_producers(work_id,thread_id,provider,model,role,actor_thread) "
            "VALUES(?,?,'codex','some-model','owner',?)",
            [(work_id, f"earlier-{n}", f"earlier-{n}") for n in range(1000)],
        )
    # A thousand more: the same two starts, by the owner there is now and by a third thread.
    own_many, taken_many = (
        started_by(SOMEONE_ELSE, 1600),
        started_by(_party("a-third-thread"), 1700),
    )
    assert len(taken) == len(own) + 1
    assert (len(own_many), len(taken_many)) == (len(own), len(taken))
    assert proved_by(_party("a-third-thread")) == proving
    # No statement runs another inside it. A trace shows such a one as a comment line of its own, and a
    # command that asks who owns an item would send one statement more than it did before the mark.
    assert [text for text in (*own, *taken, *taken_many) if text.startswith("--")] == []
    # The one statement more is the mark, and it reads the rows of that item by the key's first column.
    assert [text for text in own if "SET displaced_at" in text] == []
    (mark,) = [text for text in taken_many if "SET displaced_at" in text]
    with work.open_db(cfg, ws, write=False) as conn:
        assert conn is not None
        plan = [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + mark)]
        displaced = conn.execute(
            "SELECT COUNT(*) FROM work_producers WHERE work_id=? AND role='owner' AND displaced_at=1700",
            (work_id,),
        ).fetchone()[0]
    assert any(
        step.startswith("SEARCH work_producers USING") and "(work_id=?)" in step
        for step in plan
    ), plan
    assert not any(step.startswith("SCAN work_producers") for step in plan), plan
    # Every owner row but the new owner's own: the first owner, the second, and the thousand.
    assert displaced == 1002


# ---- An item nobody is recorded as owning


def test_an_item_with_no_stored_owner_is_open_to_any_caller_that_has_an_id(
    env: Env,
) -> None:
    cfg, ws, _actor, _state_file = env
    work_id = _item(env, "prove")
    with work.open_db(cfg, ws, write=True) as conn:
        assert conn is not None
        conn.execute("UPDATE work_items SET thread_id='' WHERE id=?", (work_id,))
    before = _everything(env, work_id)
    _run(env, "prove", SOMEONE_ELSE, work_id)
    # With the option too: there is no owner whose item this would be, so there is nothing to record.
    _run(env, "prove", SOMEONE_ELSE, work_id, override=True)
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
    monkeypatch.chdir(ws)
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
    # One shape for every action: the error line on standard error, the way on in words on standard output.
    assert said.err.strip().startswith("error code=work_item_thread_mismatch")
    assert "belongs to another thread" in said.out
    named = f"--work {work_id}" if action == "start" else work_id
    command = f"harness work {action} {named} --allow-cross-thread"
    assert command in said.out
    # What else was typed is not repeated: a command line can hold a person's address or private text.
    assert "rivate" not in said.out + said.err
    # Nor is anyone's thread id, or the error as it came, on standard output.
    for raw in ("thread-owner-1", "someone-else", "owner_thread", "error code="):
        assert raw not in said.out, raw

    assert harness_cli.main(["work", "--workspace", str(ws), *typed, "--json"]) == 1
    refusal = json.loads(capsys.readouterr().out)
    assert sorted(refusal) == ["code", "command", "hint", "ok"]
    assert (refusal["ok"], refusal["code"], refusal["command"]) == (
        False,
        "work_item_thread_mismatch",
        command,
    )

    # The printed command is one the command line takes.
    again = ["work", "--workspace", str(ws), *typed, "--allow-cross-thread"]
    capsys.readouterr()
    harness_cli.main(again)
    assert "work_item_thread_mismatch" not in "".join(capsys.readouterr())


@pytest.mark.parametrize(
    "typed_before, typed_after",
    [
        (["--project", "start"], []),
        ([], ["--note", "verify"]),
        (["--project", "done"], ["--note", "start"]),
    ],
    ids=["an_option_value_before_it", "an_option_value_after_it", "both"],
)
def test_the_printed_command_names_the_action_that_was_parsed(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    typed_before: list[str],
    typed_after: list[str],
) -> None:
    _cfg, ws, _actor, _state_file = env
    work_id = _start(env, waiting=False)
    monkeypatch.setenv("T3CODE_THREAD_ID", "someone-else")
    capsys.readouterr()
    typed = [*typed_before, "submit", work_id, *typed_after]
    assert harness_cli.main(["work", "--workspace", str(ws), *typed]) == 1
    said = capsys.readouterr().out
    # A word that is the value of an option is not the action, wherever it stands.
    here = shlex.quote(f"--workspace={ws}")
    assert f"harness work {here} submit {work_id} --allow-cross-thread" in said
    for other in ("start", "verify", "done"):
        assert f" {other} {work_id}" not in said


@pytest.mark.parametrize("as_json", [False, True], ids=["in_words", "as_json"])
@pytest.mark.parametrize("revoking", [False, True], ids=["granting", "revoking"])
def test_a_waiver_refuses_the_override_out_loud(
    env: Env, capsys: pytest.CaptureFixture[str], revoking: bool, as_json: bool
) -> None:
    _cfg, ws, _actor, _state_file = env
    work_id = _item(env, "waive_as_a_party")
    before = _everything(env, work_id)
    capsys.readouterr()
    typed = (
        ["waive", "--revoke", "waiver-1"]
        if revoking
        else ["waive", work_id, "--ac", "AC-1", "--reason", "An exception"]
    )
    typed = [*typed, "--allow-cross-thread", *(["--json"] if as_json else [])]
    assert harness_cli.main(["work", "--workspace", str(ws), *typed]) == 2
    said = capsys.readouterr()
    # An option that is accepted is honoured or refused; it is never taken and ignored.
    if as_json:
        # Under --json a refusal is one object, like every other refusal of these commands.
        refusal = json.loads(said.out)
        assert sorted(refusal) == ["code", "hint", "ok"]
        assert (refusal["ok"], refusal["code"]) == (
            False,
            "work_waive_takes_no_override",
        )
        words = str(refusal["hint"])
    else:
        words = said.out
    assert "--allow-cross-thread" in words and "waiver" in words
    assert _everything(env, work_id) == before


CLOSED_STATES = [
    "with_a_ticket_and_a_contract",
    "with_a_ticket_and_no_contract",
    "waiting_for_its_ticket",
    "with_no_ticket_and_no_create",
]


def _closed_item(env: Env, state: str) -> tuple[str, str]:
    """A closed item in one of the states the refusal has to tell apart, and its ticket key if it has one."""
    cfg, ws, _actor, _state_file = env
    work_id = _start(env, waiting=not state.startswith("with_a_ticket"))
    _close(env, work_id)
    if state == "with_a_ticket_and_a_contract":
        # Given after the close, as `_item` does: a criterion nobody has proved stops the hand-in a close needs.
        _contract(env, work_id)
    if state == "with_no_ticket_and_no_create":
        with work.open_db(cfg, ws, write=True) as conn:
            assert conn is not None
            conn.execute(
                "UPDATE work_items SET pending_sync_json='[]' WHERE id=?", (work_id,)
            )
    return work_id, str(_everything(env, work_id)[0]["colophon_key"])


def _ways_on(work_id: str, key: str, state: str) -> list[str]:
    """The commands the refusal prints for an item in that state, in the order it prints them."""
    first = (
        f"harness work prove {work_id} --criterion=CODE"
        if state == "with_a_ticket_and_a_contract"
        else f'harness work spec {work_id} --ac "CODE|CLASS|TEXT"'
    )
    if key:
        return [first, f"harness work start --ticket {key}"]
    if state == "waiting_for_its_ticket":
        return [
            first,
            f"harness work start --work {work_id} --ticket KEY",
            "harness work start --ticket KEY",
        ]
    return [first, 'harness work start "TITLE"']


@pytest.mark.parametrize("as_json", [False, True], ids=["in_words", "as_json"])
@pytest.mark.parametrize("state", CLOSED_STATES)
@pytest.mark.parametrize("action", ["submit", "verify"])
def test_the_refusal_at_a_closed_item_says_the_ways_on_that_are_true_for_it(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    state: str,
    as_json: bool,
) -> None:
    _cfg, ws, _actor, _state_file = env
    monkeypatch.chdir(ws)
    work_id, key = _closed_item(env, state)
    assert bool(key) is state.startswith("with_a_ticket")
    capsys.readouterr()
    typed = [action, work_id, *(["--json"] if as_json else [])]
    assert harness_cli.main(["work", "--workspace", str(ws), *typed]) == 1
    said = capsys.readouterr()
    assert said.err.strip().startswith("error code=work_item_closed")
    commands = _ways_on(work_id, key, state)
    if as_json:
        refusal = json.loads(said.out)
        assert sorted(refusal) == ["code", "commands", "hint", "ok"]
        assert (refusal["ok"], refusal["code"]) == (False, "work_item_closed")
        assert refusal["commands"] == commands
        words = str(refusal["hint"])
    else:
        assert all(command in said.out for command in commands)
        words = said.out
    assert "closed" in words
    # Proof needs a criterion: an item with no contract is told how to give it one, not to prove.
    assert ("harness work prove" in words) is (state == "with_a_ticket_and_a_contract")
    # Starting from the ticket hands the item to whoever does it. An item whose create still waits gets
    # its ticket first; only one with neither cannot be started again.
    assert ("makes you its owner" in words) is (state != "with_no_ticket_and_no_create")
    assert ("start a new item" in words) is (state == "with_no_ticket_and_no_create")


def test_the_ways_on_from_a_closed_item_are_commands_that_work(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    _cfg, ws, _actor, state_file = env

    def typed(*argv: str) -> int:
        return harness_cli.main(["work", "--workspace", str(ws), *argv])

    def status(work_id: str) -> str:
        return str(_everything(env, work_id)[0]["status"])

    # With a contract: proof is added to the closed item, and starting from its ticket reopens it.
    work_id, key = _closed_item(env, "with_a_ticket_and_a_contract")
    proof = ("--ac", "AC-1", "--manual", "--note", "seen again")
    assert typed("prove", work_id, *proof) == 0
    assert status(work_id) in CLOSED
    assert typed("start", "--ticket", key) == 0
    assert status(work_id) == "in_progress"

    # With no contract: the first way gives it one, and then there is something to prove.
    bare, _bare_key = _closed_item(env, "with_a_ticket_and_no_contract")
    assert typed("spec", bare, "--ac", "AC-1|manual|The page loads") == 0
    assert typed("prove", bare, *proof) == 0
    assert status(bare) in CLOSED

    # Waiting for its ticket: bound to the ticket it was made for, then started again from it.
    waiting, _none = _closed_item(env, "waiting_for_its_ticket")
    sent = json.loads(state_file.read_text(encoding="utf-8"))
    sent["issues"]["DEMO-90"] = {
        "key": "DEMO-90",
        "project": "DEMO",
        "summary": "Whose is it",
        "status": "in_progress",
        "status_category": "in_progress",
        "version": 1,
        "transitions": [],
    }
    state_file.write_text(json.dumps(sent), encoding="utf-8")
    assert typed("start", "--work", waiting, "--ticket", "DEMO-90") == 0
    assert status(waiting) in CLOSED
    assert typed("start", "--ticket", "DEMO-90") == 0
    reopened = _everything(env, waiting)[0]
    assert (reopened["status"], reopened["colophon_key"]) == ("in_progress", "DEMO-90")
    capsys.readouterr()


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
    # is told so with the command to run, for this workspace: they are in another folder.
    criterion = ("--ac", "AC-1|manual|The page loads")
    refused = typed("spec", work_id, *criterion)
    assert refused.returncode == 1
    assert "error code=work_item_thread_mismatch" in refused.stderr
    here = shlex.quote(f"--workspace={ws}")
    assert f"harness work {here} spec {work_id} --allow-cross-thread" in refused.stdout
    accepted = typed("spec", work_id, *criterion, "--allow-cross-thread")
    assert accepted.returncode == 0, accepted.stderr
