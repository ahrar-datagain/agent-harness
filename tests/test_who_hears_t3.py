"""Who hears of a thread: what asks T3, wakes somebody, or goes from one machine to the other. Rows H of the table.

The threads, the machines and T3 are invented."""

import json
import os
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from tests.test_desk import Desk, launched, slow
from tests.test_desk import later as later
from tests.test_desk import lead as lead
from tests.test_desk import writer as writer
from tests.test_neighbours import Machine, stamp
from tests.test_neighbours import another as another
from tests.test_neighbours import ends as ends
from tests.test_neighbours import one as one
from tests.test_waiting import ME, MIN
from tests.test_waiting import queue as queue

from harness_core import desk, move, move_there, threads, who_hears
from harness_core.desk import NOBODY
from harness_core.threads import Address
from harness_core.who_hears import WAKE

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


class Program:
    """A command that notes how it was called, in place of T3's own or the one that reaches the owner."""

    def __init__(self, on: Machine, name: str) -> None:
        self.at, self.log = on.home / ".local/bin" / name, on.home / f"{name}.log"
        self.works(True)

    def works(self, does: bool) -> None:
        self.at.write_text(
            f'#!/bin/sh\n{{ printf "%s|" "$@"; [ "$1" = thread ] && cat; echo; echo ==; }} >> "{self.log}"\nexit {0 if does else 1}\n'
        )
        self.at.chmod(0o755)

    def calls(self) -> list[str]:
        said = self.log.read_text() if self.log.exists() else ""
        return [one.strip() for one in said.split("==\n") if one.strip()]


@pytest.fixture
def t3(lead: Desk, monkeypatch: pytest.MonkeyPatch) -> Program:
    found = Program(lead.on, "t3")
    monkeypatch.setenv("PATH", f"{found.at.parent}{os.pathsep}{os.environ['PATH']}")
    return found


def seen(on: Machine) -> desk.World:
    on.here()
    return desk.world(on.config.state, on.id)


def wakes(on: Machine, name: str = "alpha", *keys: str, head: str = "") -> bool:
    lines = {key: f"This is {key}." for key in keys or ("a", "b")}
    more = {"head": head} if head else {}
    whom = on.id, f"mcp:{name}"
    return who_hears.wake(on.config.state, seen(on), whom, lines, time.time(), **more)


def moves(on: Machine, name: str, to: Machine, new: str) -> None:
    """T3 takes the messages of a thread along. There it says that a person has begun it."""
    gone: dict[str, Any] = {"state": "departed", "environmentId": to.id, "threadId": f"thread:import:{new}"}  # fmt: skip
    # When a thread was changed last is when it left.
    on.thread(name, own=False, handoff=gone, updatedAt="2026-12-25T01:00:00.000Z")
    on.sql("DELETE FROM orchestration_v2_projection_messages WHERE thread_id = ?", f"mcp:{name}")  # fmt: skip
    to.sql("INSERT OR IGNORE INTO orchestration_v2_projection_threads VALUES(?, 'project', 'Moved', '{}')", f"thread:import:{new}")  # fmt: skip
    first = {"createdBy": "user", "creationSource": "server"}
    to.sql("INSERT INTO orchestration_v2_projection_messages VALUES(?, ?, 'user', '2026-12-25T01:00:00.000Z', ?)", f"first-{new}", f"thread:import:{new}", json.dumps(first))  # fmt: skip


def test_h1_h2_one_message_with_all_of_it_and_each_key_once(lead: Desk, t3: Program) -> None:  # fmt: skip
    lead.on.runs("alpha", "completed")
    lead.on.look()
    assert wakes(lead.on)
    assert wakes(lead.on), "they have it"
    [call] = t3.calls()
    assert call.startswith(f"thread|send|{ME}|-|From the harness, not from your user.")
    assert call.endswith("This is a.\nThis is b.")
    assert wakes(lead.on, "alpha", "b", "c")
    assert t3.calls()[1].endswith("(`harness desk` has all of it):\nThis is c.")


def test_h3_whoever_takes_over_is_woken_for_it_as_well(lead: Desk, writer: Desk, t3: Program) -> None:  # fmt: skip
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    lead.on.look()
    assert wakes(lead.on, "alpha", "a") and wakes(lead.on, "beta", "a")
    assert [call.split("|")[2] for call in t3.calls()] == [ME, "mcp:beta"]


@pytest.mark.parametrize("how", ["running", "waiting", "cancelled", "failed", "settled", "archived", "done", "left"])  # fmt: skip
def test_h4_what_t3_says_now_counts_and_not_the_last_look(
    how: str, lead: Desk, t3: Program, another: Callable[[str], Machine]
) -> None:
    lead.on.runs("alpha", "completed")
    lead.on.look()
    whom = lead.on.id, ME
    assert who_hears.reach(seen(lead.on), whom).how == WAKE
    child = {"parentThreadId": "mcp:beta", "relationshipToParent": "subagent"}
    changes: dict[str, dict[str, Any]] = {
        "settled": {"settledOverride": "settled"},
        "archived": {"archivedAt": "2026-12-25T01:00:00.000Z"},
        "done": {"lineage": child},
    }
    if how in changes:
        lead.on.thread("alpha", own=False, **changes[how])
        lead.on.runs("alpha", "completed")
    elif how == "left":
        moves(lead.on, "alpha", another("two"), "alpha")
    else:
        lead.on.runs("alpha", how)
    assert not wakes(lead.on) and not t3.calls()


def leaves(on: Machine, name: str, stage: str, since: float = 0) -> None:
    """How far a move of this thread has come, as `harness move` writes it down."""
    record = {"move": "0" * 12, "thread": f"mcp:{name}", "at": time.time() - since}
    move.save(on.config, record, stage)


@pytest.mark.parametrize("how", ["card", "leaving", "pending", "departing"])
def test_h4_whoever_is_about_to_leave_is_not_woken_here(how: str, lead: Desk, t3: Program) -> None:  # fmt: skip
    """T3 says that they rest, and knows nothing of a card before a person has pressed it. A message after that keeps the
    thread here."""
    lead.on.runs("alpha", "completed")
    lead.on.look()
    if how in ("card", "leaving"):
        leaves(lead.on, "alpha", how)
    else:
        lead.on.thread("alpha", own=False, handoff={"state": how, "environmentId": "two"})  # fmt: skip
        lead.on.runs("alpha", "completed")
    assert not wakes(lead.on) and not t3.calls()
    lead.on.look()
    # Whoever wants to write to them reads that they wait for a person.
    assert seen(lead.on).states[lead.on.id, ME] == "waiting"


@pytest.mark.parametrize("how", ["asked", "stayed", "back", "done", "forgotten"])
def test_h4_whoever_stays_after_all_is_woken_as_always(how: str, lead: Desk, t3: Program) -> None:  # fmt: skip
    lead.on.runs("alpha", "completed")
    lead.on.look()
    leaves(lead.on, "alpha", "card" if how == "forgotten" else how, 90_000 if how == "forgotten" else 0)  # fmt: skip
    assert wakes(lead.on) and len(t3.calls()) == 1


def test_whoever_asks_for_a_card_works_until_its_turn_is_over(lead: Desk) -> None:
    leaves(lead.on, "alpha", "card")
    lead.on.look()
    assert seen(lead.on).states[lead.on.id, ME] == "running"


def asked(on: Machine, name: str, type_: str, ago: float = 0, kind: str = "user_input", status: str = "pending") -> None:  # fmt: skip
    """A question of this thread, as T3 lists it. With `live` the turn waits for the answer. With `message` it goes on, and
    may be over long before the answer comes."""
    add = (
        "INSERT INTO orchestration_v2_projection_runtime_requests(runtime_request_id, thread_id, node_id, kind, status,"
        " created_at, payload_json) VALUES(?, ?, 'node', ?, ?, ?, ?)"
    )
    how = json.dumps({"responseCapability": {"type": type_}})
    on.sql(add, f"q:{name}:{ago}", f"mcp:{name}", kind, status, stamp(time.time() - ago), how)  # fmt: skip


@pytest.mark.parametrize(
    ("turn", "type_", "ago", "state"),
    [
        ("running", "live", 60, "waiting"),
        ("running", "message", 60, "running"),
        ("completed", "message", 60, "waiting"),
        ("interrupted", "message", 60, "waiting"),
        ("completed", "message", 600, "completed"),
        ("failed", "message", 60, "failed"),
    ],
)
def test_h4_whoever_has_asked_a_person_is_not_woken(
    turn: str, type_: str, ago: float, state: str, lead: Desk, t3: Program
) -> None:
    """T3 has no word for it at the turn, and `t3 thread send` gives whatever it sends as the answer to an open question. So
    nobody is woken as long as there is one, also if it is of an earlier turn and its thread has gone on since."""
    lead.on.runs("alpha", turn, ago=300)
    asked(lead.on, "alpha", type_, ago)
    lead.on.look()
    assert seen(lead.on).states[lead.on.id, ME] == state
    assert not wakes(lead.on) and not t3.calls()


def test_h4_nobody_is_woken_if_t3_cannot_say_whether_a_question_is_open(
    lead: Desk, t3: Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead.on.runs("alpha", "completed")
    lead.on.look()

    def cannot(_: str) -> bool:
        raise move_there.No("T3's list of open questions can't be read.")

    monkeypatch.setattr(move_there, "asks", cannot)
    assert not wakes(lead.on) and not t3.calls()


@pytest.mark.parametrize("more", [{"status": "resolved"}, {"kind": "command"}])
def test_h4_an_answered_question_and_an_approval_keep_nobody_asleep(
    more: dict[str, str], lead: Desk, t3: Program
) -> None:
    lead.on.runs("alpha", "completed", ago=300)
    asked(lead.on, "alpha", "live", 60, **more)
    lead.on.look()
    assert wakes(lead.on) and len(t3.calls()) == 1


def test_h4_a_question_that_comes_while_it_is_claimed_is_not_answered(
    lead: Desk, t3: Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    """To claim it can take seconds, and it is the harness that would answer the person's question."""
    lead.on.runs("alpha", "completed", ago=300)
    lead.on.look()
    real = who_hears.claim

    def claims(state: Path, who: str, way: str, keys: Collection[str], now: float) -> list[str]:  # fmt: skip
        found = real(state, who, way, keys, now)
        asked(lead.on, "alpha", "message", 1)
        return found

    monkeypatch.setattr(who_hears, "claim", claims)
    assert not wakes(lead.on) and not t3.calls()


@pytest.mark.parametrize("at", [None, "2026-12-25", [], {}])
def test_h4_a_damaged_note_of_a_move_hides_nobody_else(at: object, lead: Desk) -> None:
    """One look has all threads of this machine, and the other machines hear of them by it."""
    lead.on.thread("beta", own=False)
    for name in ("alpha", "beta"):
        lead.on.runs(name, "completed")
    leaves(lead.on, "beta", "card")
    folder = lead.on.config.state / "moves"
    text = json.dumps({"stage": "card", "thread": ME, "at": at})
    for n in range(8):
        (folder / f"{n}{n}.json").write_text(text)
        # It is gone before it could be read.
        (folder / f"a{n}.json").symlink_to(folder / "gone")
    lead.on.look()
    found = seen(lead.on)
    assert not found.trouble and not found.machines[lead.on.id]
    states = [found.states[lead.on.id, f"mcp:{name}"] for name in ("alpha", "beta")]
    assert states == ["completed", "waiting"]


def test_h4_without_its_index_of_questions_t3_counts_as_unread(lead: Desk) -> None:
    """Each thread would cost a look at all questions that were ever asked, in every hook, and nobody would notice."""
    index = "orchestration_v2_projection_runtime_requests_thread_status_idx"
    lead.on.here()
    assert (found := threads.look(time.time())) and not found.trouble
    lead.on.sql(f"DROP INDEX {index}")
    assert (found := threads.look(time.time())) and found.trouble


def test_a_child_that_has_got_a_new_task_is_no_longer_done(lead: Desk) -> None:
    child = {"parentThreadId": ME, "relationshipToParent": "subagent"}
    lead.on.thread("child", own=False, lineage=child)
    lead.on.runs("child", "completed")
    lead.on.look()
    whom, found = (lead.on.id, "mcp:child"), seen(lead.on)
    assert who_hears.hears(found, whom).passed == [(whom, "done")]
    lead.on.runs("child", "running")
    assert who_hears.fresh(found) and who_hears.reach(found, whom).how == "step"


def test_h4_whoever_is_new_here_after_a_move_is_woken(lead: Desk, t3: Program, another: Callable[[str], Machine]) -> None:  # fmt: skip
    """It has had no turn here, and all that it had out before waits for it."""
    moves(another("two"), "alpha", lead.on, "7")
    whom = lead.on.id, "thread:import:7"
    assert who_hears.wake(lead.on.config.state, seen(lead.on), whom, {"a": "Now."}, 9)
    assert t3.calls()[0].endswith("Now.")


def test_h5_h6_nobody_is_woken_blindly_or_from_another_machine(
    lead: Desk, t3: Program, another: Callable[[str], Machine]
) -> None:
    lead.on.runs("alpha", "completed")
    lead.on.look()
    two = another("two")
    two.thread("alpha", own=False)
    two.runs("alpha", "completed")
    two.look()
    lead.on.meets(two)
    far: Address = (two.id, ME)
    found = seen(lead.on)
    assert who_hears.reach(found, far).how == WAKE
    assert not who_hears.wake(lead.on.config.state, found, far, {"a": "Now."}, 9)
    lead.on.sql("DROP TABLE orchestration_v2_projection_runs")
    found = seen(lead.on)
    assert not who_hears.fresh(found) and found.machines[lead.on.id]
    assert who_hears.reach(found, (lead.on.id, ME)).how == "unknown"
    assert not wakes(lead.on) and not t3.calls()


def test_h7_what_t3_did_not_take_is_tried_again_after_a_while(
    lead: Desk, t3: Program, later: Callable[[float], None]
) -> None:
    lead.on.runs("alpha", "completed")
    lead.on.look()
    t3.works(False)
    assert not wakes(lead.on) and not wakes(lead.on)
    assert len(t3.calls()) == 1 and not who_hears.woken(lead.on.config.state, (lead.on.id, ME))  # fmt: skip
    later(11 * MIN)
    t3.works(True)
    assert wakes(lead.on) and len(t3.calls()) == 2


def test_h8_h9_the_first_line_is_up_to_whoever_asks_and_the_time_is_known(
    lead: Desk, t3: Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    spread: list[object] = []
    monkeypatch.setattr(desk, "spread", lambda state, _: spread.append(state))  # pyright: ignore
    lead.on.runs("alpha", "completed")
    lead.on.look()
    assert who_hears.woken(lead.on.config.state, (lead.on.id, ME)) == 0
    assert wakes(lead.on, head="What you handed out has come back:")
    assert "|-|What you handed out has come back:\nThis is a." in t3.calls()[0]
    assert lead.on.config.state in spread, "or a move right after it wakes them again"
    assert time.time() - who_hears.woken(lead.on.config.state, (lead.on.id, ME)) < 60


def test_h10_whoever_moves_after_that_is_not_woken_again(
    lead: Desk, t3: Program, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    two.thread("alpha", own=False)
    two.runs("alpha", "completed")
    two.look()
    assert who_hears.wake(two.config.state, seen(two), (two.id, ME), {"a": "Now."}, time.time())  # fmt: skip
    moves(two, "alpha", lead.on, "7")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    whom = lead.on.id, "thread:import:7"
    found, state = seen(lead.on), lead.on.config.state
    assert who_hears.whose(found, (two.id, ME)) == whom
    assert who_hears.wake(state, found, whom, {"a": "Now."}, time.time())
    assert len(t3.calls()) == 1, "it was told there"
    assert who_hears.wake(state, found, whom, {"b": "More."}, time.time())
    assert t3.calls()[1].endswith("More.") and "Now." not in t3.calls()[1]


def test_h11_a_look_that_began_a_moment_earlier_sends_no_second_one(lead: Desk, t3: Program) -> None:  # fmt: skip
    """Whoever has claimed it first may have read the clock last."""
    state = lead.on.config.state
    lead.on.here()
    assert who_hears.claim(state, ME, "woke", ["a"], 1000.0) == ["a"]
    assert who_hears.claim(state, ME, "woke", ["a"], 999.9) == []
    assert who_hears.claim(state, ME, "woke", ["a"], 1000.0 + 9 * MIN) == []
    assert who_hears.claim(state, ME, "woke", ["a"], 1000.0 + 11 * MIN) == ["a"]
    # Somebody has put the clock back by a day.
    assert who_hears.claim(state, ME, "woke", ["a"], 1000.0 - 86_400) == ["a"]


def test_h11_two_at_the_same_moment_send_one_message(lead: Desk, t3: Program) -> None:
    lead.on.runs("alpha", "completed")
    lead.on.look()
    state, whom = lead.on.config.state, (lead.on.id, ME)
    worlds = [seen(lead.on) for _ in range(6)]

    def wakes_(found: desk.World) -> bool:
        return who_hears.wake(state, found, whom, {"a": "Now."}, time.time())

    with ThreadPoolExecutor(6) as pool:
        assert any(pool.map(wakes_, worlds))
    assert len(t3.calls()) == 1


# ---- What the machines tell each other ----------------------------------------------------------------------------------


def test_who_gave_it_its_work_is_known_everywhere_also_after_it_has_moved(
    lead: Desk, writer: Desk, another: Callable[[str], Machine]
) -> None:
    lead.on.look()
    two, x, l = another("two"), (lead.on.id, "mcp:beta"), (lead.on.id, ME)  # noqa: E741
    assert who_hears.leads(seen(lead.on), x) == l
    moves(lead.on, "beta", two, "beta")
    lead.on.look()
    two.look()
    two.meets(lead.on)
    new = two.id, "thread:import:beta"
    for on in (lead.on, two):
        found = seen(on)
        assert who_hears.whose(found, x) == new and who_hears.leads(found, new) == l
        assert found.left[x] and who_hears.same(found, x, new)


def test_whoever_is_above_a_lead_that_is_settled_is_known_on_other_machines(
    lead: Desk,
    writer: Desk,
    another: Callable[[str], Machine],
    later: Callable[[float], None],
) -> None:
    """Of threads that are settled a machine says nothing more, unless somebody still works below them."""
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:epsilon", lead.on.id)
    launched(lead.on, "epsilon", "STOCK, all of it", "mcp:beta")
    launched(lead.on, "delta", "Something else", ME)
    two.look()
    lead.on.look()
    lead.on.meets(two)
    for name in ("beta", "epsilon", "delta"):
        lead.on.thread(name, own=False, settledOverride="settled")
    # Within two minutes it could still be new there.
    later(5 * MIN)
    slow(two, 5 * MIN)
    lead.on.look()
    lead.on.meets(two)
    two.here()
    found = who_hears.of(seen(two), (two.id, "mcp:gamma"))
    assert found.whom == (lead.on.id, ME)
    ids = [(lead.on.id, f"mcp:{name}") for name in ("epsilon", "beta")]
    assert found.passed == [(id_, "settled") for id_ in ids]
    assert (lead.on.id, "mcp:delta") not in seen(two).led


def test_who_is_above_a_lead_that_was_settled_before_anybody_looked(
    lead: Desk, writer: Desk, another: Callable[[str], Machine]
) -> None:
    """T3 still has it. Of each one above, on this machine and for threads of another one."""
    two = another("two")
    launched(two, "gamma", "STOCK: counts", "mcp:epsilon", lead.on.id)
    launched(lead.on, "epsilon", "STOCK, all of it", "mcp:beta")
    launched(lead.on, "delta", "ORDERS, a part", "mcp:beta")
    for name in ("beta", "epsilon"):
        lead.on.thread(name, own=False, settledOverride="settled")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    for on in (lead.on, two):
        assert who_hears.leads(seen(on), (lead.on.id, "mcp:beta")) == (lead.on.id, ME)
    lead.on.look()
    for on in (lead.on, two):
        lead.on.meets(two)
        assert who_hears.leads(seen(on), (lead.on.id, "mcp:epsilon")) == (lead.on.id, "mcp:beta")  # fmt: skip


def test_a_thread_that_has_left_before_anybody_looked_keeps_what_t3_still_says(
    lead: Desk, another: Callable[[str], Machine]
) -> None:
    two, by = another("two"), {"environmentId": "environment-one", "threadId": ME}
    gone = {"state": "departed", "environmentId": two.id, "threadId": "thread:import:5"}
    lead.on.thread("five", own=False, delegatedFrom=by, handoff=gone)
    lead.on.look()
    assert who_hears.leads(seen(lead.on), (two.id, "thread:import:5")) == ("environment-one", ME)  # fmt: skip


def test_when_somebody_was_heard_of_first_is_known_on_all_machines(
    lead: Desk, writer: Desk, another: Callable[[str], Machine]
) -> None:
    lead.on.look()
    two = another("two")
    two.look()
    two.meets(lead.on)
    x = lead.on.id, "mcp:beta"
    assert abs(seen(two).noted[x] - seen(lead.on).noted[x]) < 5


def test_a_person_a_move_and_what_nobody_knows_are_told_apart(lead: Desk, another: Callable[[str], Machine]) -> None:  # fmt: skip
    first = "INSERT INTO orchestration_v2_projection_messages VALUES(?1, 'mcp:' || ?1, 'user', '2026-12-25T01:00:00.000Z', ?2)"
    names: dict[str, tuple[dict[str, str] | None, dict[str, Any]]] = {
        "person": ({"createdBy": "user"}, {}),
        "odd": ({"createdBy": "user"}, {"createdBy": "agent"}),
        "silent": (None, {}),
    }
    for name, (said, of) in names.items():
        lead.on.thread(name, own=False, **of)
        if said:
            lead.on.sql(first, name, json.dumps(said))
    moves(another("two"), "alpha", lead.on, "9")
    lead.on.here()
    begun = desk.begun([*(f"mcp:{name}" for name in names), "thread:import:9"])
    assert {name.rpartition(":")[2]: who for name, (_, who) in begun.items()} == {
        **{"person": NOBODY, "odd": None, "silent": None, "9": None}
    }
    assert desk.about((lead.on.id, "mcp:person"))[1] is None


def test_what_an_older_or_a_damaged_list_leaves_out_takes_nothing_else_away(
    lead: Desk, another: Callable[[str], Machine], later: Callable[[float], None]
) -> None:
    two = another("two")
    two.look()
    lead.on.look()
    lead.on.meets(two)
    found = seen(lead.on)
    assert found.machines == {lead.on.id: "", two.id: ""}
    later(31 * MIN)
    lead.on.look()
    found = seen(lead.on)
    assert "31 min ago" in found.machines[two.id] and not found.machines[lead.on.id]
    assert who_hears.reach(found, (two.id, ME)).how == "unknown"
