"""Who hears of a thread now, and how. Each test is one row of the table, and has its number.

A `desk.World` is put together by hand here, so nothing asks T3 or the disk."""

from pathlib import Path
from typing import Any

import pytest

from harness_core import desk, handed, handed_turns, who_hears
from harness_core.desk import NOBODY, Ask, Line, Mark, World
from harness_core.threads import Address
from harness_core.who_hears import LATER, OWNER, STEP, UNKNOWN, WAKE, Hears

NOW, HOUR = 10_000.0, 3600
X, L, N, P, K, B = (("m1", name) for name in "XLNPKB")
FAR = "m2", "L"
"""A lead on another machine."""


def world(**more: Any) -> World:
    """What all machines have said. Nothing but what a test names, and both machines were heard just now."""
    about: dict[str, Any] = {"here": "m1", "at": NOW, "machines": {"m1": "", "m2": ""}}
    return World(**about | more)


def line(sender: Address, lead: Address, at: float = 100, unit: str = "ORDERS") -> Line:  # fmt: skip
    return Line(sender, unit, lead, False, "Half done", "", "", "", "", at, at)


def ask(sender: Address, lead: Address, at: float = 100, id_: str = "a1b2c3") -> Ask:
    return Ask(id_, sender, "ORDERS", lead, desk.WORD, "Blue?", "", at, 0, at)


def heard(found: Hears) -> tuple[Address | None, str]:
    return found.whom, found.how


# ---- A: who has given it its work ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("last", ["line", "question"])
def test_a1_whom_the_newest_line_or_question_names_whatever_t3_says(last: str) -> None:
    lines, asks = [line(X, P, 100), line(X, N, 200)], [ask(X, L, 300)]
    if last == "line":
        lines, asks = [line(X, P, 100), line(X, L, 300, "STOCK")], [ask(X, N, 200)]
    found = world(led={X: K}, lines=lines, asks=asks)
    assert who_hears.leads(found, X) == L


def test_a2_who_gave_it_its_work_as_t3_says() -> None:
    assert who_hears.leads(world(led={X: L}), X) == L


@pytest.mark.parametrize("takeover", [False, True])
def test_a1_a_direct_note_to_another_project_only_addresses_that_note(takeover: bool) -> None:  # fmt: skip
    # L was launched from another project. Its writer X sends a note to that project's successor.
    here = dict.fromkeys((X, L, K), "agent-harness")
    projects = here | dict.fromkeys((N, P), "other")
    note = line(X, N, 200, "Note")
    found = world(
        states=dict.fromkeys(projects, "running"),
        projects=projects,
        led={X: L, L: P, K: L},
        heirs=[(150, P, N)] if takeover else [],
        lines=[note, line(X, L, 100)],
    )
    assert found.of(N)[0] == [note]
    assert who_hears.of(found, X).whom == L
    assert who_hears.default_lead(found, X, N, L) == L
    assert who_hears.leads_part(Path(), "", world=found) == L
    assert who_hears.leads(found, L) == (N if takeover else P)


def test_a1_an_earlier_warning_does_not_choose_the_next_recipient() -> None:
    projects = {X: "agent-harness", L: "agent-harness", N: "other", K: "other"}
    found = world(
        states=dict.fromkeys(projects, "running"),
        projects=projects,
        led={X: L, L: N},
        heirs=[(150, P, N), (100, (desk.PART, "machines"), K)],
        asks=[ask(("m1", "harness"), N)._replace(over=200)],
    )
    assert who_hears.leads_part(Path(), "", world=found) == L
    assert who_hears.leads_part(Path(), "machines", world=found) == K
    assert who_hears.leads_part(Path(), "", world=found) == L
    only_elsewhere = world(projects=projects, states=found.states, led={X: N})
    assert who_hears.leads_part(Path(), "", world=only_elsewhere) is None


def test_a3_if_a_person_began_it_nobody_leads_it_but_the_owner() -> None:
    found = world(led={X: NOBODY}, states={X: "running"})
    assert who_hears.leads(found, X) is None
    assert who_hears.of(found, X).how == OWNER


def test_a4_not_known_is_not_the_same_as_nobody() -> None:
    # Somebody leads where it works. That one hears it only if nobody knows who gave it its work.
    more: dict[str, Any] = {
        **{"repos": {X: ["r1"], L: ["r1"]}, "heirs": [(50.0, P, L)]},
        "states": {X: "running", L: "running"},
    }
    unknown, nobody = world(**more), world(led={X: NOBODY}, **more)
    assert who_hears.leads(unknown, X) is who_hears.leads(nobody, X) is None
    assert heard(who_hears.of(unknown, X)) == (L, STEP)
    assert heard(who_hears.of(nobody, X)) == (None, OWNER)


def test_a1_what_was_only_seen_of_it_names_nobody() -> None:
    """That goes to whoever was thought to lead it, and must not decide who does."""
    seen = ask(X, P, 300)._replace(kind=desk.STOPPED)
    assert who_hears.leads(world(led={X: L}, asks=[seen]), X) == L


@pytest.mark.parametrize("turned", [False, True])
def test_a3_that_a_person_has_moved_it_does_not_make_it_theirs(turned: bool) -> None:
    """At its new place it may look as if a person had begun it. What was known at the old one counts."""
    new = "m2", "X"
    led = [(X, L), (new, NOBODY)]
    found = world(led=dict(led[::-1] if turned else led), moves={X: new})
    assert who_hears.leads(found, new) == who_hears.leads(found, X) == L


# ---- B: where that one is now, and who leads in its place ---------------------------------------------------------------


@pytest.mark.parametrize("last", [("m2", "L3"), ("m1", "L3")])
def test_b1_after_one_or_more_moves_also_back_to_the_first_machine(last: Address) -> None:  # fmt: skip
    once = world(led={X: L}, moves={L: FAR})
    assert who_hears.leads(once, X) == who_hears.whose(once, L) == FAR
    often = world(led={X: L}, moves={L: FAR, FAR: last})
    assert who_hears.leads(often, X) == who_hears.whose(often, FAR) == last


def test_b2_whoever_has_taken_over() -> None:
    found = world(led={X: L}, heirs=[(100.0, L, N)])
    assert who_hears.leads(found, X) == who_hears.whose(found, L) == N


def test_only_a_possible_lead_needs_to_route_finished_turns() -> None:
    board = world(
        led={X: L}, moves={L: FAR}, heirs=[(100.0, FAR, N)], states={N: "running"}
    )
    turn = handed.Turn(X, "unit", NOW - 5, NOW - 1, "finished", "", "", 1)
    found = handed.World(board, turns=[turn])
    assert handed_turns.candidates(found, N, NOW) == [turn]
    assert not who_hears.may_lead(board, K)
    assert not handed_turns.candidates(found, K, NOW)
    assert who_hears.may_lead(world(lines=[line(X, P)]), P)
    assert who_hears.may_lead(world(asks=[ask(X, B)]), B)


@pytest.mark.parametrize("named", [L, FAR])
def test_b3_first_moved_and_then_handed_over_by_the_old_or_the_new_address(named: Address) -> None:  # fmt: skip
    found = world(led={X: L}, moves={L: FAR}, heirs=[(100.0, named, N)])
    assert who_hears.leads(found, X) == N
    assert who_hears.whose(found, L) == who_hears.whose(found, FAR) == N


@pytest.mark.parametrize(
    ("moves", "now"), [({L: FAR}, N), ({N: ("m2", "N")}, ("m2", "N"))]
)
def test_b4_first_handed_over_and_then_one_of_the_two_moves(
    moves: dict[Address, Address], now: Address
) -> None:
    found = world(led={X: L}, moves=moves, heirs=[(100.0, L, N)])
    assert who_hears.leads(found, X) == who_hears.whose(found, L) == now
    # Whoever asks with the new address of the one that has moved is told the same.
    assert who_hears.whose(found, moves.get(L, L)) == now


def test_b5_handed_over_twice() -> None:
    found = world(led={X: L}, heirs=[(200.0, N, P), (100.0, L, N)])
    assert who_hears.leads(found, X) == who_hears.whose(found, N) == P


@pytest.mark.parametrize("first", [L, N])
def test_b6_taken_back_with_what_the_other_one_had_led_itself(first: Address) -> None:
    found = world(led={X: first}, heirs=[(100.0, L, N), (200.0, N, L)])
    assert who_hears.leads(found, X) == who_hears.whose(found, first) == L


def test_b7_what_was_out_before_the_hand_over_goes_along() -> None:
    found = world(led={X: L}, heirs=[(100.0, L, N)], states={L: "running", N: "running"})  # fmt: skip
    assert who_hears.whose(found, L, 50) == who_hears.leads(found, X, 50) == N
    assert who_hears.hears(found, L, 50).whom == who_hears.of(found, X, 50).whom == N


def test_b8_what_begins_after_the_hand_over_stays_with_whoever_began_it() -> None:
    found = world(led={X: L}, heirs=[(100.0, L, N)], states={L: "running", N: "running"})  # fmt: skip
    assert who_hears.whose(found, L, 150) == who_hears.leads(found, X, 150) == L
    assert who_hears.hears(found, L, 150).whom == who_hears.of(found, X, 150).whom == L
    # Handed over once more. What each of them began in between goes only as far as it should.
    twice = world(heirs=[(100.0, L, N), (200.0, N, P)])
    assert [who_hears.whose(twice, one, 150) for one in (L, N)] == [L, P]


def test_b9_without_a_time_it_always_goes_to_whoever_leads_now() -> None:
    found = world(heirs=[(NOW - 1, L, N)])
    assert who_hears.whose(found, L) == who_hears.whose(found, L, None) == N


def test_b10_lists_that_lead_in_a_circle_come_to_an_end() -> None:
    found = world(moves={L: N, N: L})
    assert (who_hears.whose(found, L), who_hears.whose(found, N)) == (L, N)
    assert who_hears.whose(world(moves={N: L}, heirs=[(100.0, L, N)]), L) == L


@pytest.mark.parametrize("known", ["T3", "a line", "a question"])
def test_b11_if_it_has_moved_itself_its_lead_is_known_by_the_old_address(known: str) -> None:  # fmt: skip
    new = "m2", "X"
    found = world(
        led={X: L} if known == "T3" else {},
        lines=[line(X, L)] if known == "a line" else [],
        asks=[ask(X, L)] if known == "a question" else [],
        moves={X: new},
    )
    assert who_hears.leads(found, new) == who_hears.leads(found, X) == L


def test_b12_one_thread_at_two_addresses_is_the_same_and_an_heir_is_not() -> None:
    found = world(moves={L: FAR}, heirs=[(100.0, FAR, N)])
    assert who_hears.same(found, L, FAR) and who_hears.same(found, FAR, L)
    assert who_hears.same(found, N, N)
    assert not who_hears.same(found, L, N) and not who_hears.same(found, N, FAR)


def test_b13_in_whose_place_somebody_leads_with_all_old_addresses() -> None:
    found = world(moves={L: FAR}, heirs=[(100.0, FAR, N), (200.0, N, P)])
    assert {*who_hears.before(found, P)} == {L, FAR, N}
    assert not who_hears.before(found, K)
    back = world(heirs=[(100.0, L, N), (200.0, N, L)])
    assert not who_hears.before(back, N)
    assert {*who_hears.before(back, L)} == {N}


# ---- C: how that one hears it -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lead", [L, FAR])
@pytest.mark.parametrize("state", ["preparing", "starting", "running"])
def test_c1_whoever_works_reads_it_at_the_next_step(lead: Address, state: str) -> None:
    found = who_hears.of(world(led={X: lead}, states={lead: state}), X)
    assert heard(found) == (lead, STEP) and not found.passed


@pytest.mark.parametrize("lead", [L, FAR])
def test_c2_whoever_waits_for_a_person_gets_no_message_that_would_be_the_answer(lead: Address) -> None:  # fmt: skip
    found = world(led={X: lead}, states={lead: "waiting"})
    assert heard(who_hears.of(found, X)) == (lead, STEP)


@pytest.mark.parametrize("lead", [L, FAR])
def test_c3_whoever_rests_is_woken(lead: Address) -> None:
    found = world(led={X: lead}, states={lead: "completed"})
    assert heard(who_hears.of(found, X)) == (lead, WAKE)


def test_c4_whoever_has_just_arrived_and_had_no_turn_yet_is_woken() -> None:
    found = world(led={X: L}, moves={L: FAR}, states={FAR: "new"})
    assert heard(who_hears.of(found, X)) == (FAR, WAKE)


def test_c5_whoever_has_failed_reads_it_later() -> None:
    found = world(led={X: L, L: B}, states={L: "failed", B: "running"})
    assert heard(who_hears.of(found, X)) == (L, LATER)


@pytest.mark.parametrize(("above", "how"), [({B: "running"}, STEP), ({B: "completed"}, WAKE)])  # fmt: skip
def test_c5_after_an_hour_whoever_is_above_hears_it_too(above: dict[Address, str], how: str) -> None:  # fmt: skip
    """They have known for long that the lead has stopped, but not that somebody waits for it."""
    found = world(led={X: L, L: B}, states={L: "failed"} | above)
    assert heard(who_hears.of(found, X, waited=HOUR - 1)) == (L, LATER)
    late = who_hears.of(found, X, waited=HOUR)
    assert heard(late) == (B, how) and [*late.passed] == [(L, "failed")]
    alone = who_hears.hears(world(led={L: NOBODY}, states={L: "failed"}), L, waited=HOUR)  # fmt: skip
    assert heard(alone) == (None, OWNER) and alone.after == 0


def test_c5_the_hour_begins_when_the_lead_stopped_and_not_with_an_old_question() -> None:  # fmt: skip
    """Five questions were open when it stopped. Whoever is above hears of the stop, and not of all five at once."""
    more: dict[str, Any] = {"led": {X: L, L: B}, "states": {L: "failed", B: "running"}}
    just = world(last={L: NOW - 600}, **more)
    assert heard(who_hears.of(just, X, waited=9 * HOUR)) == (L, LATER)
    long = world(last={L: NOW - HOUR}, **more)
    assert heard(who_hears.of(long, X, waited=9 * HOUR)) == (B, STEP)


def test_news_goes_to_whom_it_names_and_what_was_only_seen_to_whoever_leads() -> None:
    more: dict[str, Any] = {"led": {X: L}, "states": {L: "running", N: "running"}}
    said, seen = ask(X, N), ask(X, NOBODY)._replace(kind=desk.STOPPED)
    for one, whom in ((said, N), (line(X, N), N), (seen, L)):
        assert who_hears.news(world(**more), one).whom == whom
    later = line(X, N, 200)
    assert who_hears.news(world(lines=[later], **more), seen).whom == N


def test_c6_whoever_is_settled_is_passed() -> None:
    found = who_hears.of(world(led={X: L, L: B}, states={B: "running"}), X)
    assert heard(found) == (B, STEP) and [*found.passed] == [(L, "settled")]


def test_c7_a_child_that_has_done_its_task_is_passed() -> None:
    """A message would begin a new task, and its parent would get one more result."""
    states = {L: "completed", B: "completed"}
    found = who_hears.of(world(led={X: L, L: B}, states=states, done={L}), X)
    assert heard(found) == (B, WAKE) and [*found.passed] == [(L, "done")]


@pytest.mark.parametrize("stopped", ["interrupted", "cancelled"])
def test_c8_whoever_was_stopped_by_hand_is_passed(stopped: str) -> None:
    """T3 calls a turn `interrupted` that somebody has stopped. A message would start it again."""
    states = {L: stopped, B: "running"}
    found = who_hears.of(world(led={X: L, L: B}, states=states), X)
    assert heard(found) == (B, STEP) and [*found.passed] == [(L, "cancelled")]


def test_c9_the_owner_has_an_hour_for_what_they_have_stopped_themselves() -> None:
    found = who_hears.of(world(led={X: L, L: NOBODY}, states={L: "interrupted"}), X)  # fmt: skip
    assert heard(found) == (None, OWNER) and found.after == HOUR
    assert [*found.passed] == [(L, "cancelled")]


def test_c10_nobody_is_told_of_themselves() -> None:
    """It has taken over from its own lead."""
    states = {X: "completed", L: "completed", B: "running"}
    found = world(led={X: L, L: B}, heirs=[(100.0, L, X)], states=states)
    assert heard(who_hears.of(found, X)) == (B, STEP)
    assert [*who_hears.of(found, X).passed] == [(X, "itself")]


def test_c10_the_time_says_nothing_about_who_is_above_the_one_before() -> None:
    found = world(
        led={X: L, L: B},
        heirs=[(80.0, B, P), (100.0, L, X)],
        states=dict.fromkeys((X, B, P), "running"),
    )
    assert heard(who_hears.of(found, X, 90.0)) == (P, STEP)
    assert who_hears.leads(found, X, 90.0) == P


def test_c11_all_who_can_not_hear_it_are_passed_in_order() -> None:
    led = {X: L, L: K, K: P, P: B}
    states = {K: "interrupted", P: "completed", B: "completed"}
    found = who_hears.of(world(led=led, states=states, done={P}), X)
    assert heard(found) == (B, WAKE)
    assert [*found.passed] == [(L, "settled"), (K, "cancelled"), (P, "done")]


@pytest.mark.parametrize(
    ("states", "after"), [({}, 0), ({L: "interrupted"}, HOUR), ({K: "cancelled"}, HOUR)]
)
def test_c11_the_owner_has_the_hour_whichever_of_them_they_have_stopped(
    states: dict[Address, str], after: float
) -> None:
    found = who_hears.of(world(led={X: L, L: K, K: NOBODY}, states=states), X)
    assert heard(found) == (None, OWNER)
    assert found.after == after and [who for who, _ in found.passed] == [L, K]


def test_c12_if_nobody_leads_it_the_owner_hears_it_at_once() -> None:
    found = who_hears.of(world(led={X: NOBODY}, states={X: "failed"}), X)
    assert heard(found) == (None, OWNER) and found.after == 0 and not found.passed


@pytest.mark.parametrize(("state", "how"), [("running", STEP), ("completed", WAKE)])
def test_c13_if_nobody_knows_its_lead_whoever_leads_where_it_works_hears_it(state: str, how: str) -> None:  # fmt: skip
    more = {"repos": {X: ["r1"], N: ["r1"]}, "heirs": [(50.0, P, N)]}
    found = who_hears.of(world(states={X: "failed", N: state}, **more), X)
    assert heard(found) == (N, how)
    assert found.why.startswith("Nobody knows who gave this thread its work")


def test_c13_only_whoever_leads_there_is_told_that_they_do() -> None:
    more: dict[str, Any] = {"repos": {X: ["r1"], N: ["r1"]}, "heirs": [(50.0, P, N)]}
    states = {X: "failed", N: "failed", B: "running"}
    found = world(states=states, led={N: B}, **more)
    first, late = who_hears.of(found, X), who_hears.of(found, X, waited=HOUR)
    assert first.whom == N and "you lead here" in first.why
    assert late.whom == B and "Nobody knows" in late.why
    assert "you lead here" not in late.why


def test_c14_if_nobody_leads_there_either_the_owner_hears_that_it_is_not_known() -> None:  # fmt: skip
    found = who_hears.of(world(states={X: "failed"}, repos={X: ["r1"]}), X)
    assert heard(found) == (None, OWNER) and "know" in found.why
    assert found.why != who_hears.of(world(led={X: NOBODY}), X).why


@pytest.mark.parametrize("machines", [{"m1": "", "m2": "not heard for 40 min"}, {"m1": ""}])  # fmt: skip
@pytest.mark.parametrize("states", [{FAR: "completed"}, {FAR: "running"}, {}])
def test_c15_of_a_machine_that_is_silent_or_was_never_heard_nothing_is_known(
    machines: dict[str, str], states: dict[Address, str]
) -> None:
    """Whoever is not in its list may have come after that, so nobody takes them for settled."""
    found = world(led={X: FAR, FAR: B}, machines=machines, states=states | {B: "running"})  # fmt: skip
    assert heard(who_hears.of(found, X)) == (FAR, UNKNOWN)
    assert who_hears.of(found, X).why and not who_hears.of(found, X).passed


def test_c16_where_t3_can_not_be_read_nothing_is_known_also_not_here() -> None:
    found = world(led={X: L, L: B}, machines={"m1": "T3 can't be read"}, states={L: "completed"})  # fmt: skip
    assert heard(who_hears.of(found, X)) == (L, UNKNOWN)


def test_c17_a_state_that_this_harness_does_not_know_is_not_known() -> None:
    found = world(led={X: L, L: B}, states={L: "dreaming", B: "running"})
    assert heard(who_hears.of(found, X)) == (L, UNKNOWN)


def test_c17_a_thread_whose_first_turn_waits_in_the_queue_reads_it_then() -> None:
    assert heard(who_hears.of(world(led={X: L}, states={L: "queued"}), X)) == (L, STEP)


@pytest.mark.parametrize("how", ["moved", "took over", "was named", "began it"])
def test_c19_who_is_newer_than_the_list_is_not_settled(how: str) -> None:
    """Somebody has just come to another machine or begun there, and it hasn't said so yet."""
    more: dict[str, Any] = {
        "moved": {"led": {X: L}, "moves": {L: FAR}, "left": {L: 5000.0}},
        "took over": {"led": {X: L}, "heirs": [(5000.0, L, FAR)]},
        "was named": {"lines": [line(X, FAR, 5000)]},
        "began it": {"led": {X: FAR}, "noted": {X: 5000.0}},
    }[how]
    before, just, after = (world(listed={"m2": at}, **more) for at in (4900.0, 5060.0, 5200.0))  # fmt: skip
    assert heard(who_hears.of(before, X)) == (FAR, UNKNOWN)
    assert heard(who_hears.of(just, X)) == (FAR, UNKNOWN), "two clocks are never the same"  # fmt: skip
    assert [*who_hears.of(after, X).passed] == [(FAR, "settled")]


def test_c19_whoever_is_known_for_long_is_settled_though_somebody_writes_to_them_now() -> None:  # fmt: skip
    """What counts is when it was heard first that they are there, or each line would make them new again."""
    lines = [line(X, FAR, 5000), line(K, FAR, 9000)]
    more: dict[str, Any] = {"led": {X: FAR, K: FAR}, "noted": {X: 5000.0, K: 9000.0}}
    for about in (
        {"lines": lines},
        more,
        {"heirs": [(5000.0, L, FAR)], "lines": lines},
    ):
        found = world(listed={"m2": 8900.0}, **about)
        assert who_hears.hears(found, FAR).passed == [(FAR, "settled")]


def test_c19_what_was_written_to_the_old_address_says_nothing_about_the_new_one() -> None:  # fmt: skip
    found = world(
        led={X: L},
        lines=[line(X, L, 100)],
        **{"moves": {L: FAR}, "left": {L: 5000.0}, "listed": {"m2": 4900.0}},
    )
    assert heard(who_hears.of(found, X)) == (FAR, UNKNOWN)


def test_c19_the_list_of_this_machine_is_exact_when_t3_was_just_asked() -> None:
    """Its writer has said something to a lead that was settled hours ago."""
    found = world(lines=[line(X, L, NOW - 1)], led={L: B}, states={B: "running"}, listed={"m1": NOW})  # fmt: skip
    assert heard(who_hears.of(found, X)) == (B, STEP)


@pytest.mark.parametrize("first", [{}, {L: "failed"}])
def test_c6_above_the_first_lead_it_goes_to_whoever_leads_now(first: dict[Address, str]) -> None:  # fmt: skip
    """When something was handed out says whose it is. Who leads that one now has nothing to do with it."""
    found = world(
        led={X: L, L: B},
        heirs=[(200.0, B, P)],
        states={B: "completed", P: "running"} | first,
    )
    assert heard(who_hears.of(found, X, 300.0, waited=HOUR)) == (P, STEP)


def test_c18_a_way_up_that_is_a_circle_ends_at_the_owner() -> None:
    found = who_hears.of(world(led={X: L, L: K, K: L}), X)
    assert heard(found) == (None, OWNER)
    assert [who for who, _ in found.passed] == [L, K]


# ---- D: who leads where it works ----------------------------------------------------------------------------------------


def where(**more: Any) -> World:
    """Nobody knows who gave X its work. N and L work in the same repository, L on another machine."""
    about: dict[str, Any] = {
        "repos": {X: ["r1", "r2"], N: ["r1"], FAR: ["r2"], K: ["r3"]},
        "states": dict.fromkeys((X, N, FAR, K), "running"),
    }
    return world(**about | more)


def test_d1_whoever_took_over_a_desk_there_last() -> None:
    heirs = [(200.0, ("m2", "old"), FAR), (100.0, P, N), (300.0, B, K)]
    assert who_hears.of(where(heirs=heirs), X).whom == FAR


def test_d2_otherwise_whoever_has_the_most_open_units_there() -> None:
    senders = [("m1", f"S{n}") for n in range(6)]
    repos = {X: ["r1"], N: ["r1"], FAR: ["r1"], **{one: ["r1"] for one in senders}}
    lines = [line(one, FAR, 100 + n, f"U{n}") for n, one in enumerate(senders[:2])]
    lines += [line(senders[2], N, 200, "U2")]
    assert who_hears.of(where(repos=repos, lines=lines), X).whom == FAR
    # What was taken is no open unit any more.
    taken = [line(one, N, 300 + n, f"T{n}") for n, one in enumerate(senders[3:])]
    marks = {one.key: Mark(one.at, one.at, "", 0) for one in taken}
    found = where(repos=repos, lines=lines + taken, marks=marks)
    assert who_hears.of(found, X).whom == FAR
    # As many as the other one, and the last line went to N.
    lines += [line(senders[3], N, 400, "U3")]
    assert who_hears.of(where(repos=repos, lines=lines), X).whom == N


@pytest.mark.parametrize("why", ["settled", "stopped by hand", "itself"])
def test_d3_whoever_can_not_hear_it_does_not_count_there(why: str) -> None:
    states = {X: "failed", FAR: "running"}
    if why == "stopped by hand":
        states[N] = "interrupted"
    last = X if why == "itself" else N
    heirs = [(100.0, ("m2", "old"), FAR), (200.0, P, last)]
    assert heard(who_hears.of(where(heirs=heirs, states=states), X)) == (FAR, STEP)


def test_d4_with_nothing_on_any_desk_it_is_whoever_leads_most_of_those_there() -> None:
    """26 Dec: all of it was read, so nobody led there, and what the harness has to say of itself reached nobody."""
    there = [("m2", f"S{n}") for n in range(4)]
    projects = dict.fromkeys((X, *there[:3]), "Shop") | {there[3]: "Other"}
    states = dict.fromkeys((X, *there, L, N, FAR), "running")
    led = {there[0]: L, there[1]: FAR, there[2]: FAR, there[3]: N, ("m2", "gone"): L}
    found = world(projects=projects, states=states, led=led)
    assert who_hears.of(found, X).whom == FAR
    elsewhere = world(projects=projects, states=states, led={there[3]: N})
    assert who_hears.of(elsewhere, X).whom is None


def test_d_if_it_works_in_no_repository_its_project_counts() -> None:
    heirs = [(100.0, ("m2", "old"), FAR), (200.0, P, N)]
    projects = {X: "Shop", FAR: "Shop", N: "Other"}
    found = where(repos={}, projects=projects, heirs=heirs)
    assert who_hears.of(found, X).whom == FAR


# ---- E: how it hears something itself -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "how"),
    [
        *(("running", STEP), ("waiting", STEP), ("completed", WAKE)),
        *(("new", WAKE), ("failed", LATER)),
        ("dreaming", UNKNOWN),
    ],
)
def test_e_a_thread_hears_it_itself_as_a_lead_would(state: str, how: str) -> None:
    found = world(states={FAR: state}, moves={X: FAR})
    assert heard(who_hears.reach(found, FAR)) == (FAR, how)
    assert heard(who_hears.reach(found, X)) == (FAR, how), "by its old address"
    silent = world(states={FAR: state}, machines={"m1": "", "m2": "not heard"})
    assert heard(who_hears.reach(silent, FAR)) == (FAR, UNKNOWN)


def test_e1_whoever_is_not_open_may_only_have_done_its_task() -> None:
    assert heard(who_hears.reach(world(), X)) == (X, UNKNOWN)


@pytest.mark.parametrize("stopped", ["interrupted", "cancelled"])
def test_e2_stopped_by_hand_and_done_are_named(stopped: str) -> None:
    by_hand = who_hears.reach(world(states={X: stopped}), X)
    done = who_hears.reach(world(states={X: "completed"}, done={X}), X)
    assert heard(by_hand) == heard(done) == (X, UNKNOWN)
    assert by_hand.why and done.why and by_hand.why != done.why


def test_d1_a_desk_with_nothing_of_this_place_on_it_comes_last() -> None:
    """Somebody took over a small desk last week, and somebody else leads twelve units here."""
    more: dict[str, Any] = {
        "repos": {one: ["r1"] for one in (X, K, N)},
        "states": dict.fromkeys((X, K, N, L), "running"),
        "heirs": [(50.0, P, N)],
    }
    busy = world(lines=[line(K, L)], **more)
    assert who_hears.of(busy, X).whom == L, "also if they work somewhere else themselves"  # fmt: skip
    assert who_hears.of(world(**more), X).whom == N
    both = world(lines=[line(K, L), line(B, L), line(K, P, unit="STOCK")], **more)
    assert who_hears.of(both, X).whom == N, "one unit is enough"


def test_d2_what_somebody_leads_elsewhere_does_not_count_here() -> None:
    lines = [line(B, N, unit="A"), line(B, N, unit="B"), line(P, N), line(K, L, 50)]
    found = world(
        lines=lines,
        repos={X: ["r1"], K: ["r1"], P: ["r1"], B: ["r2"], N: ["r1"]},
        states=dict.fromkeys((X, K, P, B, N, L), "running"),
    )
    assert who_hears.of(found, X).whom == N, "one each, and theirs came last"
    lines[2] = line(P, N)._replace(when=10)
    assert who_hears.of(world(lines=lines, repos=found.repos, states=found.states), X).whom == L  # fmt: skip


def test_d3_the_next_one_there_hears_it_and_not_whoever_led_the_one_who_is_gone() -> None:  # fmt: skip
    found = world(
        led={N: B},
        repos={X: ["r1"], K: ["r1"], P: ["r1"]},
        states=dict.fromkeys((X, K, P, B, L), "running"),
        lines=[line(K, N, 200), line(P, L)],
    )
    assert heard(who_hears.of(found, X)) == (L, STEP)
    assert not who_hears.of(found, X).passed


def test_d2_a_unit_whose_writer_is_settled_counts_where_its_lead_works() -> None:
    """A child of T3 that said it is ready is gone from the list at once."""
    states = dict.fromkeys((X, N, P), "running")
    repos = {X: ["r1"], N: ["r1"], P: ["r2"]}
    found = world(repos=repos, states=states, lines=[line(K, N, 50), line(B, P, 90)])
    assert who_hears.of(found, X).whom == N
    nobody = world(repos=repos, states=states, lines=[line(X, NOBODY)])
    assert who_hears.of(nobody, X).whom is None


# ---- F: when the owner's phone rings ------------------------------------------------------------------------------------


def rings(how: str, kind: str, waited: float, *, here: str = "m1", lead: Address | None = L, after: float = 0) -> bool:  # fmt: skip
    """X is always on m1."""
    to = Hears(whom=lead, how=how, why="", passed=[], after=after)
    return who_hears.rings(world(here=here), to, kind, X, waited)


@pytest.mark.parametrize("after", [0, HOUR])
def test_f1_that_somebody_has_stopped_rings_once_the_owner_has_had_their_time(after: float) -> None:  # fmt: skip
    assert rings(OWNER, desk.STOPPED, after, lead=None, after=after)
    assert not rings(OWNER, desk.STOPPED, after - 1, lead=None, after=after)


@pytest.mark.parametrize("kind", ["word", "stuck", "dont"])
def test_f2_so_does_what_can_not_wait(kind: str) -> None:
    assert rings(OWNER, kind, HOUR, lead=None, after=HOUR)
    assert not rings(OWNER, kind, HOUR - 1, lead=None, after=HOUR)


CAN_NOT_WAIT = ["stopped", "word", "stuck", "dont"]


@pytest.mark.parametrize("kind", CAN_NOT_WAIT)
def test_f3_a_lead_that_could_not_be_woken_for_an_hour_rings_from_its_machine(kind: str) -> None:  # fmt: skip
    assert rings(WAKE, kind, HOUR + 1) and not rings(WAKE, kind, HOUR - 1)
    assert rings(WAKE, kind, HOUR + 1, here="m2", lead=FAR)


@pytest.mark.parametrize("kind", CAN_NOT_WAIT)
def test_f4_what_nobody_knows_for_an_hour_rings_from_the_machine_of_the_thread(kind: str) -> None:  # fmt: skip
    assert rings(UNKNOWN, kind, HOUR + 1, lead=FAR)
    assert not rings(UNKNOWN, kind, HOUR - 1, lead=FAR)


@pytest.mark.parametrize("kind", CAN_NOT_WAIT)
@pytest.mark.parametrize("how", [STEP, LATER])
def test_f5_whoever_reads_it_by_themselves_rings_nobody(how: str, kind: str) -> None:
    assert not rings(how, kind, 10**6)


@pytest.mark.parametrize("how", [OWNER, WAKE, UNKNOWN])
@pytest.mark.parametrize("kind", ["limit", "rests", "ready", "handed", ""])
def test_f6_f7_nothing_else_ever_rings(how: str, kind: str) -> None:
    assert not rings(how, kind, 10**6, lead=None if how == OWNER else L)


@pytest.mark.parametrize("how", [OWNER, WAKE, UNKNOWN])
def test_f9_nobody_is_rung_for_what_is_older_than_a_day(how: str) -> None:
    lead = None if how == OWNER else L
    assert rings(how, desk.WORD, 24 * HOUR - 1, lead=lead)
    assert not rings(how, desk.WORD, 24 * HOUR, lead=lead)


@pytest.mark.parametrize("how", [WAKE, UNKNOWN])
def test_f3_f4_the_hour_begins_when_it_was_tried_first(how: str) -> None:
    """They had worked for an hour, and rest for a minute."""

    def now(age: float, waited: float) -> bool:
        to = Hears(L, how, "", [])
        return who_hears.rings(world(), to, desk.WORD, X, age, waited)

    assert not now(HOUR + 60, 60) and now(2 * HOUR, HOUR)
    assert not now(25 * HOUR, HOUR), "it is older than a day"


@pytest.mark.parametrize("kind", CAN_NOT_WAIT)
def test_f8_it_rings_from_one_machine_only(kind: str) -> None:
    """Every machine knows of it, and the owner has one phone."""
    ways = [(OWNER, None, "m1"), (WAKE, FAR, "m2"), (UNKNOWN, FAR, "m1")]
    for how, lead, its in ways:
        from_ = [here for here in ("m1", "m2", "m3") if rings(how, kind, 2 * HOUR, here=here, lead=lead)]  # fmt: skip
        assert from_ == [its], how


# ---- G: what has been read ----------------------------------------------------------------------------------------------

NEWS = pytest.mark.parametrize("news", [line(X, L), ask(X, L)], ids=["line", "question"])  # fmt: skip


def read(news: Line | Ask, whom: Address) -> dict[str, Mark]:
    return {desk.read_by(news, whom): Mark(news.at, 0, "", news.at)}


@NEWS
def test_g1_what_one_has_read_nobody_else_has(news: Line | Ask) -> None:
    over = world(led={X: L, L: N}, marks=read(news, L), heirs=[(500.0, L, N)])
    above = world(led={X: L, L: N}, marks=read(news, L))
    for found in (over, above):
        assert who_hears.has_read(found, news, L)
        assert not who_hears.has_read(found, news, N)
    assert not who_hears.has_read(world(), news, L)


@NEWS
def test_g2_whoever_moves_has_read_it_all_the_same(news: Line | Ask) -> None:
    found = world(marks=read(news, L), moves={L: FAR})
    assert who_hears.has_read(found, news, FAR)
    assert not who_hears.has_read(found, news, N)


@NEWS
def test_g3_something_newer_in_the_same_place_is_not_read(news: Line | Ask) -> None:
    found = world(marks=read(news, L))
    assert not who_hears.has_read(found, news._replace(at=news.at + 1), L)


@pytest.mark.parametrize("how", ["answered", "taken back"])
def test_g4_what_is_dealt_with_is_over_for_everybody(how: str) -> None:
    one = ask(X, L)
    assert world().open(one)
    if how == "answered":
        assert not world(marks={one.id: Mark(0, one.at, "Blue", 0)}).open(one)
    else:
        assert not world().open(one._replace(over=200.0))


@NEWS
def test_g5_a_harness_from_before_says_only_that_it_was_read(news: Line | Ask) -> None:
    """Then it was whoever it was said to."""
    name = news.key if isinstance(news, Line) else news.id
    found = world(marks={name: Mark(news.at, 0, "", news.at)}, heirs=[(500.0, L, N)])
    assert who_hears.has_read(found, news, L)
    assert not who_hears.has_read(found, news, N)
    # As soon as one of them is known by name, that is what counts.
    more = {name: Mark(news.at, 0, "", news.at)} | read(news, N)
    assert not who_hears.has_read(world(marks=more), news, L)
