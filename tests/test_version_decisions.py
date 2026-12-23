"""Which steps the rule may take: never against a person, and only back to what works here."""

from datetime import timedelta
from typing import Any

import pytest

import harness_cli
from harness_core import selection, version_news, version_trials

from .test_line_versions import A, B, C, Host, cli, in_use, state, steps
from .test_line_versions import host as host
from .test_version_upgrade import (
    Ledger,
    act,
    advance,
    at,
    look,
    said,
    synced,
)
from .test_version_upgrade import bare as bare
from .test_version_upgrade import ledger as ledger

type Capture = pytest.CaptureFixture[str]


def breaks(ledger: Ledger, model: str, *hours: float) -> None:
    for hour in hours:
        ledger.add(model, hours=hour, broke="pushed_unasked")


def passes(host: Host, ledger: Ledger) -> None:
    """B goes into use after its trial."""
    ledger.add(B, hours=1, clean=True)
    assert advance(host, 24) == [("use", B, "conditions_met")]


# --- where the rule may go back to --------------------------------------------------------


@pytest.mark.parametrize(
    ("runs", "back"),
    [
        ([], False),
        ([{"hours": -5}], True),
        ([{"hours": 5}], True),
        # It ran, and that shows nothing: it did not finish, or it was not alone.
        ([{"hours": 5, "status": "interrupted"}], False),
        ([{"hours": 5, "answered": [A, C]}], False),
        ([{"hours": 5, "answered": None}], False),
        # It works, and it broke a rule twice.
        (
            [{"hours": 5}, *({"hours": h, "broke": "pushed_unasked"} for h in (6, 7))],
            False,
        ),
    ],
)
def test_a_beginning_is_a_way_back_once_it_is_known_to_work(
    host: Host, ledger: Ledger, runs: list[dict[str, Any]], back: bool
) -> None:
    """A new machine has nothing that worked. It uses what the first look found."""
    for run in runs:
        ledger.add(A, **run)
    ledger.add(B, hours=1, clean=True)
    assert ("use", B, "conditions_met") in advance(host, 24)
    breaks(ledger, B, 25, 26)
    if back:
        assert advance(host, 27) == [("back", A, "breaks_rules")]
        assert host.model() == A and in_use() == (A, "rule", False)
        return
    assert advance(host, 27) == [] and host.model() == B
    assert any("no earlier version is known to work here" in x for x in said(host))
    # As soon as the other one has worked, the rule goes on by itself.
    if not any("broke" in run for run in runs):
        ledger.add(A, hours=28)
        assert advance(host, 29) == [("back", A, "breaks_rules")]


def test_the_first_look_decides_what_a_new_machine_begins_with(
    host: Host, bare: Ledger
) -> None:
    assert advance(host, 0, A) == [("start", A, "newest_listed")]
    # Newer ones that appear before it has done anything are tried beside it.
    assert advance(host, 1, A, B) == [("seen", B, "newer_listed")]
    assert advance(host, 2, A, B, C) == [("seen", C, "newer_listed")]
    assert advance(host, 30, A, B, C) == []
    assert host.model() == A and in_use()[0] == A


def test_the_way_back_is_never_a_newer_one(host: Host, ledger: Ledger) -> None:
    """B stood in for an hour and has worked. A fails. B has not passed its trial."""
    assert advance(host, 1, B) == [] and host.model() == B
    ledger.add(B, hours=1.5)
    assert advance(host, 2, A, B) == [] and host.model() == A
    breaks(ledger, A, 3, 4)
    assert advance(host, 5) == [] and host.model() == A


def test_the_way_back_passes_over_what_nobody_tried(host: Host, ledger: Ledger) -> None:
    """Somebody chose C for a day and gave the line back. It has never finished a run."""
    ledger.add(A, hours=0.5)
    at(host, 1, A, B, C)
    act(host, "use", B)
    act(host, "release", "sky-astra")
    advance(host, 2, A, B, C)
    assert set(state().worked) == {A}
    ledger.add(C, hours=3, clean=True)
    assert advance(host, 26, A, B, C) == [("use", C, "conditions_met")]
    breaks(ledger, C, 27, 28)
    # What is written is what everybody then gets, also with T3's next list.
    assert advance(host, 29, A, B, C) == [("back", A, "breaks_rules")]
    assert host.model() == A and in_use() == (A, "rule", False)
    assert advance(host, 30, A, B, C) == [] and host.model() == A


def test_the_way_back_beside_a_choice_that_t3_does_not_list(
    host: Host, ledger: Ledger
) -> None:
    """The owner chose C, and T3 has dropped it. B stands in, and it fails."""
    ledger.add(A, hours=0.5)
    ledger.add(B, hours=0.6)
    at(host, 1, A, B, C)
    act(host, "use", C, "owner")
    assert advance(host, 2, A, B, C) == []
    breaks(ledger, B, 3, 4)
    assert advance(host, 5, A, B) == [("back", A, "breaks_rules")]
    assert host.model() == A and in_use() == (C, "owner", True)
    assert steps()[-1]["facts"]["served"] is True
    # Nothing else moves, and the choice is back with the list.
    assert advance(host, 6, A, B) == [] and host.model() == A
    assert advance(host, 7, A, B, C) == [] and host.model() == C


def test_it_goes_back_only_to_what_everybody_then_gets(
    host: Host, ledger: Ledger
) -> None:
    """D is chosen and not listed. C stands in and fails. That B has worked is long ago."""
    d = "sky-1.4-astra"
    for hour, model in ((0.4, A), (0.6, C)):
        ledger.add(model, hours=hour)
    old = ledger.add(B, hours=0.5)
    at(host, 1, A, B, C, d)
    act(host, "use", d, "owner")
    assert advance(host, 2, A, B, C, d) == []
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs WHERE run_id=?", (old,))
    breaks(ledger, C, 5, 6)
    # A is known to work now. But B would be served, so nothing is claimed about A.
    assert advance(host, 7, A, B, C) == [] and host.model() == C
    assert any(f"{C} broke one of our rules" in line for line in said(host))
    # Without B in the list there is nothing between them.
    assert advance(host, 8, A, C) == [("back", A, "breaks_rules")]
    assert host.model() == A


def test_all_that_failed_is_sent_back_beside_one_that_passes(
    host: Host, ledger: Ledger
) -> None:
    """In one look. Each target is what everybody gets after that very step."""
    advance(host, 1, A, B, C)
    ledger.add(A, hours=1.5)
    breaks(ledger, B, 2, 3)
    ledger.add(C, hours=4, clean=True)
    assert advance(host, 26, A, B, C) == [
        ("back", A, "breaks_rules"),
        ("use", C, "conditions_met"),
    ]
    assert state().sent_back == {B: "rule"} and host.model() == C
    # So B does not stand in when T3 drops C.
    assert advance(host, 27, A, B) == [] and host.model() == A


@pytest.mark.parametrize("listed", [True, False])
def test_one_that_was_passed_over_is_judged_too(
    host: Host, ledger: Ledger, listed: bool
) -> None:
    """B was seen and never finished anything. C has passed it. Then B does not start."""
    advance(host, 1, A, B, C)
    ledger.add(C, hours=4, clean=True)
    assert advance(host, 26, A, B, C) == [("use", C, "conditions_met")]
    ledger.dead(B, hours=27)
    ledger.add(C, hours=28)
    ledger.dead(B, hours=29)
    # Also if T3 does not list it at this moment.
    now = (A, B, C) if listed else (A, C)
    assert advance(host, 30, *now) == [("back", C, "does_not_start")]
    assert state().sent_back == {B: "rule"} and host.model() == C
    # So it is not what everybody gets when it is the only one that is listed.
    assert advance(host, 31, B) == []
    assert host.model() == "line_versions_sent_back"


def test_a_line_does_not_begin_with_one_that_failed(host: Host, bare: Ledger) -> None:
    """Nothing has worked here yet, and the newest one plainly does not."""
    breaks(bare, C, -3, -2)
    host.lists(A, B, C)
    # Before the first look nobody knows it, and the newest one answers.
    assert host.model() == C
    found = look(host, 1, A, B, C)
    begun = [(s["step"], s["model"], s["before"]) for s in found.steps]
    assert begun[0] == ("start", B, "") and begun[-1] == ("back", B, C)
    assert host.model() == B and state().sent_back == {C: "rule"}


def test_a_line_begins_rather_with_an_old_one_than_with_one_that_failed(
    host: Host, bare: Ledger
) -> None:
    """T3 calls A old and still lists it. Nobody has tried it here, and C has failed."""
    breaks(bare, C, -3, -2)
    look(host, 1, {"slug": A, "isLegacy": True}, C)
    assert in_use()[0] == host.model() == A and state().sent_back == {C: "rule"}


def test_a_line_begins_with_the_newest_one_if_all_of_them_failed(
    host: Host, bare: Ledger
) -> None:
    """Something has to answer. It is said, and nothing better is known."""
    breaks(bare, B, -3, -2)
    breaks(bare, C, -3, -2)
    found = look(host, 1, B, C)
    assert found.steps[0]["model"] == C and host.model() == C
    assert state().sent_back == {B: "rule"}


@pytest.mark.parametrize("while_", ["judged", "no list", "old list", "old sync"])
def test_a_person_does_not_land_on_one_that_failed(
    host: Host, ledger: Ledger, while_: str
) -> None:
    """B worked, and it has failed since the last look. Then a person leaves C, also while
    the rule itself decides nothing."""
    for model in (A, B):
        ledger.add(model, hours=-1)
    advance(host, 0.5, A, B)
    act(host, "use", B)
    advance(host, 2, A, B, C)
    act(host, "use", C)
    breaks(ledger, B, 3, 4)
    at(host, 5, A, B, C)
    if while_ == "no list":
        (host.root / "caches/north.json").write_text("{")
    elif while_ != "judged":
        host.now += timedelta(days=3)
        synced(host) if while_ == "old list" else host.lists(A, B, C)
    look_now = version_trials.view(host.catalog())
    assert bool(look_now.due) == (while_ == "judged")
    assert state().sent_back == {}
    assert act(host, "back", C) == ["back"]
    assert in_use() == (A, "lead", False)
    # The same step says what it passed over, so nothing is left for the next look.
    assert steps()[-1]["facts"] == {"failed": [B]}
    assert state().sent_back == {B: "rule", C: "lead"}
    assert advance(host, 90, A, B, C) == [] and host.model() == A


def test_a_person_leaves_one_before_any_look(
    host: Host, bare: Ledger, capsys: Capture
) -> None:
    """There is no version in use yet, and what stands in next has failed."""
    breaks(bare, B, -3, -2)
    at(host, 1, A, B, C)
    command = ("back", f"north/{C}", "--by", "owner", "--reason", "no")
    assert harness_cli.main(["roster", *command]) == 0
    assert f"also left because it fails here: {B}" in capsys.readouterr().out
    assert host.model() == steps()[-1]["model"] == A


def test_one_that_failed_does_not_stand_in_because_it_once_worked(
    host: Host, bare: Ledger
) -> None:
    """The same look finds that B has worked and that it broke a rule twice."""
    advance(host, 0, A)
    advance(host, 1, A, B, C)
    act(host, "use", C)
    breaks(bare, B, 2, 3)
    host.lists(A, B)
    assert host.model() == A
    assert advance(host, 4, A, B) == [("back", A, "breaks_rules")]
    assert host.model() == A and state().sent_back == {B: "rule"}


def test_the_one_in_use_that_failed_unlisted_is_sent_back_once_it_is_left(
    host: Host, ledger: Ledger
) -> None:
    """A fails and T3 stops to list it. C passes. Then T3 lists A again, and C no more."""
    advance(host, 1, A, B, C)
    breaks(ledger, A, 2, 3)
    ledger.add(C, hours=4, clean=True)
    assert advance(host, 26, B, C) == [
        ("use", C, "conditions_met"),
        ("back", C, "breaks_rules"),
    ]
    assert state().sent_back == {A: "rule"}
    host.lists(A, B)
    assert host.model() == B


def test_one_that_failed_is_sent_back_also_while_nothing_answers(
    host: Host, ledger: Ledger
) -> None:
    """T3 lists nothing for a moment but one that the owner sent back."""
    advance(host, 1, A, B, C)
    act(host, "back", C, "owner")
    breaks(ledger, B, 2, 3)
    *_, step = look(host, 4, C).steps
    assert (step["step"], step["before"], step["model"]) == ("back", B, "")
    assert host.model() == "line_versions_sent_back"
    (left,) = version_news.lines(version_trials.view(host.catalog()))
    assert f"sent back on 23 December: {B}" in left and "It was not in use." in left
    # So it answers nobody when it is listed again without the one in use.
    host.lists(B)
    assert host.model() == "line_versions_sent_back"


def test_the_one_that_is_left_for_a_better_one_is_judged_too(
    host: Host, ledger: Ledger
) -> None:
    """A is in use and fails, B is older and works, and C passes."""
    b, c = B, C
    ledger.add(A, hours=0.5)
    ledger.add(b, hours=1, clean=True)
    advance(host, 24, A, b, c)
    breaks(ledger, b, 25, 26)
    ledger.add(c, hours=27, clean=True)
    assert advance(host, 50, A, b, c) == [
        ("use", c, "conditions_met"),
        ("back", c, "breaks_rules"),
    ]
    assert in_use() == (c, "rule", False) and state().sent_back == {b: "rule"}
    # What everybody got changed once, and that is what is said of it.
    changed, left = version_news.lines(version_trials.view(host.catalog()))
    assert f"{c} (north) replaced {b}" in changed
    assert f"sent back on 25 December: {b}" in left and "It was not in use." in left
    assert advance(host, 51, A, b) == [] and host.model() == A


# --- what a person chose --------------------------------------------------------------------


def test_the_rule_leaves_nothing_that_a_person_chose(
    host: Host, ledger: Ledger
) -> None:
    ledger.add(A, hours=0.5)
    at(host, 1, A, B, C)
    act(host, "use", B, "owner")
    act(host, "use", C, "owner")
    breaks(ledger, B, 2, 3)
    # A never became a way back: what stands in is newer, and it is the owner's too.
    assert advance(host, 4, B) == [] and host.model() == B
    # Every session start says so until somebody has settled it.
    for hour in (6, 30):
        at(host, hour, B)
        assert any(f"{B} broke one of our rules" in line for line in said(host))
    host.lists(B, C)
    act(host, "use", B, "owner")
    assert advance(host, 31, A, B, C) == [] and in_use() == (B, "owner", True)
    assert any("because the owner chose it" in line for line in said(host))
    # With A listed there is a way back, and only the owner can take it.
    assert host.refused("back", B) == "owner"
    act(host, "back", B, "owner")
    assert host.model() == A and state().sent_back == {B: "owner"}


def test_an_older_choice_gives_no_right_any_more(host: Host, ledger: Ledger) -> None:
    """B was the owner's choice, and then A is. From then on B is one like any other."""
    ledger.add(A, hours=0.5)
    act(host, "use", B, "owner")
    act(host, "use", A, "owner")
    assert host.model(trial=True) == B
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == [("back", A, "breaks_rules")]
    assert in_use() == (A, "owner", True) and state().sent_back == {B: "rule"}
    assert steps()[-1]["facts"]["served"] is False


def test_allow_opens_a_new_trial_and_brings_nothing_back(
    host: Host, ledger: Ledger
) -> None:
    ledger.add(A, hours=0.5)
    advance(host, 1)
    act(host, "use", B, "owner")
    act(host, "back", B, "owner")
    act(host, "allow", B, "owner")
    assert host.model() == A and in_use() == (A, "owner", False)
    assert host.model(trial=True) == B


def test_the_owner_can_leave_what_the_rule_had_left(host: Host, ledger: Ledger) -> None:
    """From then on it is the owner's word, and nobody else takes it back."""
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == [("back", A, "breaks_rules")]
    assert act(host, "back", B, "owner") == ["back"]
    assert state().sent_back == {B: "owner"}
    assert host.refused("allow", B) == "owner"
    assert host.refused("back", B, "owner") == "never_here"
    assert host.refused("back", B, "lead") == "never_here"


# --- what stands in ------------------------------------------------------------------------


def test_what_stands_in_is_not_changed_with_each_new_version(
    host: Host, ledger: Ledger
) -> None:
    assert advance(host, 1, B) == []
    assert advance(host, 2, B, C) == [("seen", C, "newer_listed")]
    assert host.model() == B and host.model(trial=True) == C
    # The newer one passes. That is the first decision after A.
    ledger.add(C, hours=3, clean=True)
    assert advance(host, 27, B, C) == [("use", C, "conditions_met")]
    assert in_use() == (C, "rule", False)


def test_what_stands_in_and_fails_is_said_and_not_sent_back(
    host: Host, ledger: Ledger
) -> None:
    ledger.add(A, hours=0.5)
    breaks(ledger, B, 2, 3)
    assert advance(host, 4, B) == [] and host.model() == B
    assert state().sent_back == {}
    assert any(f"{B} broke one of our rules" in line for line in said(host))
    # There is something else again. Then B is only on trial, and it has failed.
    assert advance(host, 5, A, B) == [("back", A, "breaks_rules")]
    assert host.model() == A and said(host) == []


def test_what_stands_in_and_fails_is_nowhere_said_to_be_ready(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """It has a clean hand-in and its day. And it broke the same rule twice."""
    act(host, "use", A, "owner")
    ledger.add(B, hours=1, clean=True)
    breaks(ledger, B, 2, 3)
    assert advance(host, 25, B) == [] and host.model() == B
    (trial,) = cli(capsys, "versions")["lines"][0]["trials"]
    assert trial["ready"] is False
    assert (
        trial["why"] == "It broke one of our rules in two threads, so it is not taken."
    )
    trouble, stands = said(host)
    assert f"{B} broke one of our rules" in trouble and "stands in" in stands
    assert "ready" not in trouble + stands


def test_what_stands_in_for_a_choice_of_a_person_is_never_a_decision(
    host: Host, ledger: Ledger
) -> None:
    act(host, "use", A, "owner")
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 26, B) == [("ready", B, "conditions_met")]
    assert advance(host, 27, B) == [] and in_use() == (A, "owner", True)
    assert advance(host, 28, A, B) == [] and host.model() == A


def test_a_person_leaves_the_only_one_that_was_in_use(
    host: Host, ledger: Ledger
) -> None:
    """Nothing older is there. The step writes what everybody gets from then on."""
    act(host, "back", A, "owner")
    assert host.model() == B and in_use() == (B, "owner", False)
    assert host.catalog().resolve("north", "sky-astra")["matched_via"] == "in_use"
    assert advance(host, 2) == [] and said(host) == []


def test_a_run_that_counts_no_longer_takes_the_fact_back(
    host: Host, ledger: Ledger
) -> None:
    run = ledger.add(A, hours=0.5)
    advance(host, 1)
    assert state().worked == {A: run}
    before = len(steps())
    # Another one takes its place without a word, and only the last one takes it back.
    other = ledger.add(A, hours=1.5)
    ledger.refuse(run)
    advance(host, 2)
    assert A in state().worked and len(steps()) == before
    ledger.refuse(other)
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs WHERE run_id=?", (other,))
    advance(host, 3)
    assert state().worked == {}
    # One that is only too old to be kept takes nothing back.
    ledger.add(A, hours=3.5)
    advance(host, 4)
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs")
    advance(host, 5)
    assert set(state().worked) == {A}
    # And it stays the way back.
    ledger.add(B, hours=6, clean=True)
    assert advance(host, 30) == [("use", B, "conditions_met")]
    breaks(ledger, B, 31, 32)
    assert advance(host, 33) == [("back", A, "breaks_rules")]


# --- whether one is ready is asked of the runs each time ---------------------------------------


@pytest.fixture
def held(host: Host, ledger: Ledger) -> Ledger:
    """The owner holds A, and B has passed."""
    act(host, "use", A, "owner")
    ledger.add(B, hours=1, clean=True)
    assert advance(host, 24) == [("ready", B, "conditions_met")]
    return ledger


def test_ready_ends_with_the_mark_and_is_said_anew(
    host: Host, held: Ledger, capsys: Capture
) -> None:
    def shown() -> object:
        return cli(capsys, "versions")["lines"][0]["trials"][0]["ready"]

    assert shown() is True
    selection.handback("r1", clean=False)
    # Nobody has to take a step first.
    assert shown() is False and state().ready == B
    assert advance(host, 25) == [("unready", B, "conditions_lost")]
    assert advance(host, 26) == [] and shown() is False
    selection.handback("r1", clean=True)
    assert advance(host, 27) == [("ready", B, "conditions_met")]
    assert advance(host, 28) == [] and shown() is True
    # While nobody can ask the runs nobody knows, and nothing is concluded from that.
    synced(host, pending=1)
    assert shown() is None
    assert version_trials.advance(host.catalog()).steps == [] and state().ready == B


def test_the_counts_come_from_the_same_reading_as_the_rest(
    host: Host, held: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody takes a mark back while the versions are being shown."""
    stopped = selection.stopped

    def corrected(db: Any) -> Any:
        found = stopped(db)
        monkeypatch.setattr(selection, "stopped", stopped)
        selection.handback("r1", clean=False)
        return found

    monkeypatch.setattr(selection, "stopped", corrected)
    trial = cli(capsys, "versions")["lines"][0]["trials"][0]
    assert (trial["ready"], trial["facts"]["clean_count"]) == (True, 1)
    trial = cli(capsys, "versions")["lines"][0]["trials"][0]
    assert (trial["ready"], trial["facts"]["returned_count"]) == (False, 1)
