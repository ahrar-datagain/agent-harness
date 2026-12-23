"""Which steps the rule may take: never against a person, and only back to what works here."""

from typing import Any

import pytest

from harness_core import selection, version_trials

from .test_line_versions import A, B, C, Host, cli, decided, state, steps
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
    assert advance(host, 24)[-1] == ("use", B, "conditions_met")
    breaks(ledger, B, 25, 26)
    made = advance(host, 27)
    if back:
        assert made == [("back", A, "breaks_rules")] and host.model() == A
        return
    assert made == [("trouble", B, "breaks_rules")] and host.model() == B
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
    assert host.model() == A and decided() == [A]


def test_what_only_stood_in_is_no_way_back(host: Host, ledger: Ledger) -> None:
    """B was used for an hour, because T3 did not list A. Nobody decided on it."""
    assert advance(host, 1, B) == [("stand_in", B, "no_longer_listed")]
    assert advance(host, 2, A, B) == [("stand_in", A, "listed_again")]
    ledger.add(B, hours=2.5)
    breaks(ledger, A, 3, 4)
    assert advance(host, 5) == [("trouble", A, "breaks_rules")]
    assert host.model() == A and decided() == [A]


def test_the_way_back_passes_over_what_nobody_tried(host: Host, ledger: Ledger) -> None:
    """Somebody chose C for a day and gave the line back. It has never finished a run."""
    ledger.add(A, hours=0.5)
    at(host, 1, A, B, C)
    act(host, "use", B)
    act(host, "release", "sky-astra")
    advance(host, 2, A, B, C)
    ledger.add(C, hours=3, clean=True)
    assert advance(host, 26, A, B, C) == [("use", C, "conditions_met")]
    assert decided() == [A, B, C]
    breaks(ledger, C, 27, 28)
    assert advance(host, 29, A, B, C) == [
        ("back", A, "breaks_rules"),
    ]
    # It does not come back by that when A is not listed either.
    assert host.model() == A and decided() == [A]


def test_the_way_back_to_what_a_person_once_chose(host: Host, ledger: Ledger) -> None:
    """After it was given back it is a decision like any other, by the same condition."""
    ledger.add(A, hours=0.5)
    at(host, 1, A, B, C)
    act(host, "use", B, "owner")
    ledger.add(B, hours=2)
    act(host, "release", "sky-astra", "owner")
    advance(host, 2.5, A, B, C)
    ledger.add(C, hours=3, clean=True)
    assert advance(host, 27, A, B, C) == [("use", C, "conditions_met")]
    breaks(ledger, C, 28, 29)
    assert advance(host, 30, A, B, C)[0] == ("back", B, "breaks_rules")
    # It has no privilege either. The rule leaves it for the same reasons.
    breaks(ledger, B, 31, 32)
    assert advance(host, 33, A, B, C) == [("back", A, "breaks_rules")]


# --- what a person chose --------------------------------------------------------------------


def test_the_rule_leaves_nothing_that_a_person_chose(
    host: Host, ledger: Ledger
) -> None:
    """Not the last choice only. B is in effect again while T3 does not list C."""
    ledger.add(A, hours=0.5)
    at(host, 1, A, B, C)
    act(host, "use", B, "owner")
    act(host, "use", C, "owner")
    breaks(ledger, B, 2, 3)
    assert advance(host, 4, A, B) == [
        ("stand_in", B, "no_longer_listed"),
        ("trouble", B, "breaks_rules"),
    ]
    assert advance(host, 5, A, B) == [] and host.model() == B
    # Every session start says so until somebody has settled it.
    for hour in (6, 30):
        at(host, hour, A, B)
        assert any(f"{B} broke one of our rules" in line for line in said(host))
        assert any("because the owner chose it" in line for line in said(host))
    host.lists(A, B, C)
    act(host, "back", C, "owner")
    assert host.model() == B and (held := state().held) and held.model == B
    assert state().sent_back == {C: "owner"}


def test_what_a_person_chose_is_not_on_trial_either(host: Host, ledger: Ledger) -> None:
    """B was the owner's choice, and then an older one is. B stays the owner's."""
    ledger.add(A, hours=0.5)
    act(host, "use", B, "owner")
    act(host, "use", A, "owner")
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == [] and state().sent_back == {}
    assert host.model() == A and host.model(trial=True) == A
    act(host, "back", A, "owner")
    assert host.model() == B


@pytest.mark.parametrize("step", ["back", "use"])
def test_a_step_of_the_rule_against_a_person_has_no_effect(
    host: Host, ledger: Ledger, step: str
) -> None:
    """Wherever such a step comes from, whoever reads it goes by the same rule."""
    act(host, "use", B, "owner")
    host.rule(step, A, B)
    assert steps()[-1]["step"] == step
    assert host.model() == B and state().sent_back == {} and decided() == [A, B]


def test_allow_opens_a_new_trial_and_brings_nothing_back(
    host: Host, ledger: Ledger
) -> None:
    act(host, "use", A, "owner")
    act(host, "use", B, "owner")
    act(host, "back", B, "owner")
    act(host, "allow", B, "owner")
    assert host.model() == A and decided() == [A, A]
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
    assert advance(host, 1, B) == [("stand_in", B, "no_longer_listed")]
    assert advance(host, 2, B, C) == [("seen", C, "newer_listed")]
    assert host.model() == B and host.model(trial=True) == C
    # The newer one passes. That is the first decision after A.
    ledger.add(C, hours=3, clean=True)
    assert advance(host, 27, B, C) == [("use", C, "conditions_met")]
    assert decided() == [A, C]


def test_what_stands_in_and_fails_is_trouble_and_not_sent_back(
    host: Host, ledger: Ledger
) -> None:
    ledger.add(A, hours=0.5)
    assert advance(host, 1, B) == [("stand_in", B, "no_longer_listed")]
    breaks(ledger, B, 2, 3)
    assert advance(host, 4, B) == [("trouble", B, "breaks_rules")]
    assert host.model() == B and state().sent_back == {}
    # There is something else again. Then B is only on trial, and it has failed.
    assert advance(host, 5, A, B) == [
        ("stand_in", A, "listed_again"),
        ("back", A, "breaks_rules"),
    ]
    assert host.model() == A and state().trouble is None


def test_what_stands_in_for_a_choice_of_a_person_is_never_a_decision(
    host: Host, ledger: Ledger
) -> None:
    act(host, "use", A, "owner")
    assert advance(host, 1, B) == [("stand_in", B, "no_longer_listed")]
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 26, B) == [("ready", B, "conditions_met")]
    assert advance(host, 27, B) == [] and decided() == [A, A]
    assert advance(host, 28, A, B) == [("stand_in", A, "listed_again")]


def test_everything_that_was_decided_on_was_sent_back(
    host: Host, ledger: Ledger
) -> None:
    """The owner leaves the only one. What is used then has to pass a trial first."""
    act(host, "back", A, "owner")
    assert host.model() == B and decided() == []
    result = host.catalog().resolve("north", "sky-astra")
    assert result["matched_via"] == "stand_in"
    says = f"Every version that was decided on was sent back. {B} is used instead."
    assert says in result["warnings"]
    assert advance(host, 2) == []
    ledger.add(B, hours=3, clean=True)
    assert advance(host, 25) == [("use", B, "conditions_met")]
    assert decided() == [B]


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
        return cli(capsys, "versions")["lines"][0]["ready"]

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
    line = cli(capsys, "versions")["lines"][0]
    assert (line["ready"], line["facts"]["clean_count"]) == (True, 1)
    line = cli(capsys, "versions")["lines"][0]
    assert (line["ready"], line["facts"]["returned_count"]) == (False, 1)


def test_a_look_says_what_it_wrote_and_not_what_was_wrong_before(
    host: Host, ledger: Ledger
) -> None:
    """The first look of a machine creates both files. Nothing was missing."""
    found = look(host, 1, A, B, C)
    assert [s["step"] for s in found.steps] == ["seen"]
    assert found.mended == found.record.notes() == []
