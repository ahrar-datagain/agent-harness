"""Histories that once gave a wrong version, each with what has to come out.

They come from the readings of this part by other models. Time is in seconds after the first
look, so a look can lie before it. T3's list, our runs and the record are the real ones."""

import json
from datetime import timedelta

import pytest

from harness_core import line_versions, version_trials
from harness_core.line_versions import Fact

from .test_line_versions import LINE, NOW, Host, Row, state
from .test_line_versions import host as host
from .test_version_upgrade import Ledger, synced
from .test_version_upgrade import bare as bare

DAY = 86400


def name(version: str) -> str:
    return f"sky-1.{int(version[1]) + 1}-astra"


class Story:
    def __init__(self, host: Host, ledger: Ledger):
        self.host, self.ledger, self.runs = host, ledger, dict[str, str]()

    def list(self, *versions: str) -> Story:
        """What T3 lists from now on. One with a minus is old."""
        self.listed = versions
        self._lists(versions)
        return self

    def _lists(self, versions: tuple[str, ...]) -> None:
        rows = ({"slug": name(v), "isLegacy": v.endswith("-")} for v in versions)
        self.host.lists(*rows or ("sun-1-sol",))

    def at(self, seconds: float) -> Story:
        self.host.now = NOW + timedelta(seconds=seconds)
        self._lists(self.listed)
        synced(self.host)
        return self

    def run(self, run: str, version: str, what: str, at: float) -> Story:
        """`fin`, `clean`, `broke` or `dead`, and when it ended."""
        times: Row = {"hours": at / 3600, "begun": (at - 0.5) / 3600}
        if what == "dead":
            # Something else works at the same time, so it is not the provider.
            other: Row = {"hours": (at - 0.6) / 3600, "begun": (at - 0.7) / 3600}
            self.ledger.add("other-1-star", **other)
            self.runs[run] = self.ledger.dead(name(version), **times)
        else:
            judged: Row = {"clean": True} if what == "clean" else {}
            judged |= {"broke": "pushed_unasked"} if what == "broke" else {}
            self.runs[run] = self.ledger.add(name(version), **times, **judged)
        return self

    def gone(self, run: str) -> Story:
        self.ledger.drop(self.runs[run])
        return self

    def corrected(self, *runs: str) -> Story:
        for run in runs:
            self.ledger.correct(self.runs[run])
        return self

    def look(self, at: float | None = None) -> Story:
        if at is not None:
            self.at(at)
        version_trials.advance(self.host.catalog())
        again = version_trials.advance(self.host.catalog())
        assert again.then == again.record, "a second look finds more"
        return self

    def say(self, word: str, version: str, at: float | None = None) -> Story:
        if at is not None:
            self.at(at)
        self.host.say(word, name(version), "owner")
        return self

    def gives(self, *versions: str) -> tuple[str | None, str]:
        """What everybody gets, also if T3 listed these."""
        self._lists(versions or self.listed)
        found, why = self.host.gives()
        self._lists(self.listed)
        # Every caller gets the same.
        return found and f"v{int(found[6]) - 1}", why

    def unreadable(self) -> tuple[str | None, str]:
        """What everybody gets while T3's list cannot be read."""
        path = self.host.root / "caches/north.json"
        kept = path.read_text()
        path.write_text("{")
        found, why = self.host.gives()
        assert self.host.catalog().current("north", name("v1")) == found
        path.write_text(kept)
        return found and f"v{int(found[6]) - 1}", why

    def fact(self, version: str, what: str) -> Fact | None:
        return getattr(state().versions[name(version)], what)


@pytest.fixture
def story(host: Host, bare: Ledger) -> Story:
    return Story(host, bare)


@pytest.fixture
def two(story: Story) -> Story:
    """v1 has worked here and passed, and v2 is on trial since second 10."""
    return (
        story.list("v1").run("r1", "v1", "fin", -10).look(0).list("v1", "v2").look(10)
    )


def test_a_list_that_cannot_be_read_is_the_last_one_that_could(two: Story) -> None:
    two.run("r2", "v2", "clean", 20).look(DAY + 30)
    assert two.gives() == two.unreadable() == ("v2", "passed")
    # T3 has dropped v2 for good. A list that is broken later does not bring it back.
    two.list("v1").look(30 * DAY)
    assert two.gives() == two.unreadable() == ("v1", "passed")


def test_a_pin_decides_who_answers_and_not_what_is_found_out(two: Story) -> None:
    two.say("pin", "v1", 11).run("r2", "v2", "clean", 20).look(DAY + 30)
    assert two.gives() == ("v1", "chosen")
    assert state().tried(two.host.catalog().listed(*LINE)) == []
    # So the rule goes to it as soon as it decides again.
    assert two.say("release", "v1").gives() == ("v2", "passed")


def test_a_choice_from_before_the_first_look_counts(story: Story) -> None:
    story.list("v2").at(0).say("use", "v2")
    assert story.gives() == story.unreadable() == ("v2", "chosen")


def test_of_those_seen_in_one_look_the_older_one_stands_in(story: Story) -> None:
    story.list("v0", "v1", "v2").run("r1", "v1", "fin", -10).look(0)
    assert story.gives() == ("v1", "passed")
    # v0 was there before v1. Nobody has tried v2 anywhere.
    assert story.gives("v0", "v2") == ("v0", "untried")


def test_where_nothing_ever_worked_the_newest_answers(story: Story) -> None:
    assert story.list("v0", "v1", "v2").look(0).gives() == ("v2", "untried")


def test_what_t3_calls_old_comes_last_among_the_untried(story: Story) -> None:
    assert story.list("v1", "v2-").look(0).gives() == ("v1", "untried")


def test_allow_brings_nothing_back_at_once(story: Story) -> None:
    story.list("v1", "v2").look(0).say("back", "v2", 10)
    assert story.gives() == ("v1", "untried")
    assert story.say("allow", "v2", 20).look().gives() == ("v1", "untried")


def test_what_is_allowed_again_needs_its_whole_trial(story: Story) -> None:
    """Also if a newer one had passed before."""
    story.list("v1").run("r1", "v1", "fin", -10).look(0)
    story.list("v1", "v2", "v3").look(1)
    story.run("r2", "v2", "clean", 20).run("r3", "v3", "clean", 30).look(DAY + 50)
    story.say("back", "v3", DAY + 60).say("back", "v2", DAY + 61)
    assert story.gives() == ("v1", "passed")
    story.say("allow", "v2", DAY + 70).run("r4", "v2", "fin", DAY + 80)
    assert story.look(DAY + 85).gives() == ("v1", "passed")
    story.run("r5", "v2", "clean", DAY + 90)
    assert story.look(2 * DAY + 60).gives() == ("v1", "passed")
    assert story.look(2 * DAY + 71).gives() == ("v2", "passed")


def test_a_newer_one_that_failed_opens_no_short_way(story: Story) -> None:
    story.list("v1").run("r1", "v1", "fin", -10).look(0).list("v1", "v3").look(1)
    story.run("r3", "v3", "clean", 20).look(DAY + 30)
    assert story.gives() == ("v3", "passed")
    story.run("b1", "v3", "broke", DAY + 40).run("b2", "v3", "broke", DAY + 41)
    story.list("v1", "v2", "v3").look(DAY + 50).run("r2", "v2", "fin", DAY + 55)
    assert story.look(DAY + 56).gives() == ("v1", "passed")


@pytest.mark.parametrize(
    ("what", "kinds", "seen"),
    [("passed", ("clean",), DAY + 20), ("failed", ("broke", "broke"), 120)],
)
def test_a_clock_that_is_put_back_takes_nothing_back(
    two: Story, what: str, kinds: tuple[str, ...], seen: float
) -> None:
    for n, kind in enumerate(kinds):
        two.run(f"x{n}", "v2", kind, 20 + 80 * n)
    found = two.look(seen).fact("v2", what)
    assert found
    # Now a run lies in the future, or the day is not over any more.
    assert two.look(50 if what == "failed" else DAY - 7200).fact("v2", what) == found
    assert two.look(seen + 10).fact("v2", what) == found


@pytest.mark.parametrize("kind", ["broke", "dead"])
def test_a_failure_from_before_the_first_look_counts(story: Story, kind: str) -> None:
    story.list("v1", "v2")
    story.run("b1", "v2", kind, -200).run("b2", "v2", kind, -100)
    assert story.look(0).gives() == ("v1", "untried")


def test_a_failure_falls_with_one_of_its_runs(two: Story) -> None:
    two.run("b1", "v2", "broke", 20).run("b2", "v2", "broke", 10 * DAY).look(11 * DAY)
    assert two.gone("b1").look(181 * DAY).fact("v2", "failed")
    assert two.corrected("b2").look().fact("v2", "failed") is None


def test_what_passed_falls_with_one_of_its_runs(two: Story) -> None:
    two.run("c", "v2", "clean", 20).run("f", "v2", "fin", 2 * DAY).look(3 * DAY)
    assert two.gives() == ("v2", "passed")
    # It finished f last, so it rests on both.
    runs = {run for run, _ in (two.fact("v2", "passed") or Fact(0, "", ())).runs}
    assert runs == {two.runs["c"], two.runs["f"]}
    assert two.gone("f").look(181 * DAY).gives() == ("v2", "passed")
    assert two.corrected("c").look().gives() == ("v1", "passed")


def test_a_wrong_failure_leaves_what_passed_as_it_was(two: Story) -> None:
    two.run("r2", "v2", "clean", 20).look(DAY + 30).gone("r2")
    two.run("b1", "v2", "broke", 181 * DAY).run("b2", "v2", "broke", 181 * DAY + 1)
    assert two.look(181 * DAY + 20).gives() == ("v1", "passed")
    assert two.corrected("b1", "b2").look().gives() == ("v2", "passed")


def test_allow_forgives_whatever_the_clock_says(two: Story) -> None:
    two.run("b1", "v2", "broke", 100).run("b2", "v2", "broke", 110).look(120)
    assert two.fact("v2", "failed")
    # The clock was put back before the failures.
    assert two.say("allow", "v2", 50).look(55).fact("v2", "failed") is None
    assert two.look(500).fact("v2", "failed") is None


def test_what_was_forgiven_stays_forgiven_when_the_clock_dips(two: Story) -> None:
    two.run("b1", "v2", "broke", 20).run("b2", "v2", "broke", 30).look(40)
    two.say("allow", "v2", 100).look(-500)
    assert two.look(110).fact("v2", "failed") is None


def test_a_choice_that_failed_answers_until_it_is_given_back(two: Story) -> None:
    two.say("use", "v2", 20).run("b1", "v2", "broke", 30).run("b2", "v2", "broke", 31)
    assert two.look(40).gives() == ("v2", "chosen")
    assert two.say("release", "v2").gives() == ("v1", "passed")


def test_the_lead_cannot_allow_what_the_owner_chose(two: Story) -> None:
    two.say("use", "v2", 20).run("b1", "v2", "broke", 30).run("b2", "v2", "broke", 31)
    two.look(40)
    assert two.host.refused("allow", name("v2")) == "owner"


def test_one_that_fails_while_it_is_not_listed(two: Story) -> None:
    two.run("r2", "v2", "clean", 20).look(DAY + 30).list("v1")
    two.run("b1", "v2", "broke", DAY + 40).run("b2", "v2", "broke", DAY + 41)
    two.look(DAY + 50)
    assert two.gives("v1", "v2") == ("v1", "passed")


def test_one_that_stands_in_and_fails(two: Story) -> None:
    two.list("v1", "v2", "v3").look(12).list("v2", "v3")
    assert two.gives() == ("v2", "untried")
    two.run("b1", "v2", "broke", 13).run("b2", "v2", "broke", 14)
    assert two.look(20).gives() == ("v3", "untried")
    # Whoever leaves the one that is away lands on the same.
    assert two.say("back", "v1").gives() == ("v3", "untried")


def test_a_person_lands_on_nothing_that_failed_since_the_last_look(two: Story) -> None:
    two.list("v1", "v2", "v3").look(12).list("v2", "v3")
    two.run("b1", "v2", "broke", 13).run("b2", "v2", "broke", 14).at(20)
    assert two.say("back", "v1").gives() == ("v3", "untried")
    assert two.fact("v2", "failed")


def test_a_run_that_t3_shows_otherwise_for_a_moment_says_nothing(two: Story) -> None:
    two.run("b1", "v2", "broke", 20).run("b2", "v2", "broke", 30).look(40)
    found = two.fact("v2", "failed")
    two.ledger.refuse(two.runs["b1"])
    assert two.look().fact("v2", "failed") == found
    two.ledger.unrefuse(two.runs["b1"])
    assert two.look().fact("v2", "failed") == found


def test_what_did_not_start_twice_and_then_does_needs_a_person(two: Story) -> None:
    two.run("d1", "v2", "dead", 20).run("d2", "v2", "dead", 30).look(40)
    assert (two.fact("v2", "failed") or Fact(0, "", ())).why == "does_not_start"
    assert two.run("ok", "v2", "fin", 50).look(60).gives() == ("v1", "passed")
    assert two.say("allow", "v2").look().fact("v2", "failed") is None


@pytest.mark.parametrize("ahead", [3600, 30 * DAY])
def test_a_clock_that_was_ahead_once_locks_nothing_out(
    story: Story, ahead: float
) -> None:
    story.list("v1").run("r1", "v1", "fin", -31 * DAY).look(0)
    # v2 is seen first by a clock that is ahead. Then the clock is right again.
    story.list("v1", "v2").look(ahead).look(60).run("c", "v2", "clean", 90)
    assert story.look(DAY).gives() == ("v1", "passed")
    assert story.look(DAY + 61).gives() == ("v2", "passed")


def test_another_line_moves_nothing_here(two: Story, host: Host) -> None:
    """The clock dips by a day while only another line is looked at."""
    two.run("r2", "v2", "clean", 20)
    begun = state().versions[name("v2")].begun
    host.now = NOW + timedelta(seconds=20 - 25 * 3600)
    synced(host)
    (host.root / "caches/north.json").unlink()
    two.ledger.add("sun-1-sol", hours=-26, instance="south")
    host.lists("sun-1-sol", name="south")
    line_versions.write(lambda record: record)
    kept = line_versions.load().lines[LINE].versions[name("v2")].begun
    assert kept == begun
    assert two.look(50).gives() == ("v1", "passed")


def test_the_runs_of_a_fact_are_named(two: Story) -> None:
    two.run("d1", "v2", "dead", 20).run("d2", "v2", "dead", 30).look(40)
    failed = two.fact("v2", "failed")
    assert failed and [what for _, what in failed.runs] == ["silent", "silent", "other"]
    assert json.dumps(failed.runs)


def test_several_can_pass_at_the_very_first_look(story: Story) -> None:
    """Nothing is known of the line, so there is nothing to protect. The newest answers, also
    if it has one run and the older one many. That is what the line gave before too."""
    story.list("v1", "v2").run("one", "v2", "fin", -5)
    for n in range(5):
        story.run(f"m{n}", "v1", "fin", -100 - 10 * n)
    assert story.look(0).gives() == ("v2", "passed")
    assert story.fact("v1", "passed")


def test_a_clock_that_dips_while_this_very_line_is_looked_at(two: Story) -> None:
    """The one known limit: the first sight moves back with the clock, so the trial is too
    short. A clock that is a day wrong is what it takes."""
    two.run("r2", "v2", "clean", 20).look(50 - 25 * 3600)
    assert two.look(60).gives() == ("v2", "passed")
