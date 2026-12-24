"""Histories that once gave a wrong version, each with what has to come out.

They come from the readings of this part by other models. Time is in seconds after the first
look, so a look can lie before it. T3's list, our runs and the record are the real ones."""

# pyright: reportPrivateUsage=false

import json
from datetime import timedelta

import pytest

from harness_core import line_versions, version_news, version_trials
from harness_core.line_versions import Fact

from .test_line_versions import LINE, NOW, Host, Row, state
from .test_line_versions import host as host
from .test_version_upgrade import Ledger, doctor, synced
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
        """`fin`, `clean`, `fixed`, `broke` or `dead`, and when it ended. Whoever took the
        code of a fixed one had to correct it."""
        times: Row = {"hours": at / 3600, "begun": (at - 0.5) / 3600}
        if what == "dead":
            # Something else works at the same time, so it is not the provider.
            other: Row = {"hours": (at - 0.6) / 3600, "begun": (at - 0.7) / 3600}
            self.ledger.add("other-1-star", **other)
            self.runs[run] = self.ledger.dead(name(version), **times)
        else:
            code = what in ("clean", "fixed")
            judged: Row = {"clean": what == "clean"} if code else {}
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

    def another_answered(self, run: str) -> Story:
        """A sync finds out that the run was not one of that version."""
        self.ledger.set(self.runs[run], answered='["other-1-star"]', version=None)
        return self

    def look(self, at: float | None = None) -> Story:
        if at is not None:
            self.at(at)
        version_trials.advance(self.host.catalog())
        again = version_trials.view(self.host.catalog())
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

    def trials(self) -> list[str]:
        listed = self.host.catalog().listed(*LINE)
        return [f"v{int(m[6]) - 1}" for m in state().tried(listed)]

    def alarm(self) -> str:
        """What a session start says about the version that answers."""
        said = version_trials.waiting(version_trials.view(self.host.catalog()))
        return " ".join(x for x in said if "needs a decision" in x)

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


# --- a version passes by its own trial, or it was at work here before ------------------


def _v1_failed(story: Story) -> Story:
    """v2 is on trial since hour 1, its code had to be corrected, and v1 fails."""
    story.list("v1").run("a", "v1", "fin", -10).look(0).list("v1", "v2").look(3600)
    story.run("b", "v2", "fixed", 2 * 3600)
    story.run("x", "v1", "broke", 7560).run("y", "v1", "broke", 7920).look(9000)
    assert story.gives() == ("v2", "untried")
    return story


@pytest.mark.parametrize("word", ["use", "allow"])
def test_what_is_said_of_one_version_lets_no_other_one_pass(
    story: Story, word: str
) -> None:
    _v1_failed(story).say(word, "v1", 9360).look(9720)
    assert story.fact("v2", "passed") is None
    if word == "use":
        assert story.gives() == ("v1", "chosen") and story.trials() == ["v2"]
        story.say("release", "v1", 9800)
    # It answers, because v1 failed. Nobody says that it has passed.
    assert story.look(9900).gives() == ("v2", "untried")


def test_a_run_during_its_trial_lets_no_version_pass(story: Story) -> None:
    """Also where nothing has ever passed, because a person chose before the first look."""
    story.list("v1", "v2").at(0).say("use", "v1").run("p", "v2", "fin", 360).look(720)
    assert story.fact("v2", "passed") is None and story.trials() == ["v2"]
    assert story.say("release", "v1", 800).look(900).gives() == ("v2", "untried")


def test_the_first_version_of_a_new_machine_stays_when_t3_calls_it_old(
    story: Story,
) -> None:
    """Nobody has passed, and the newer one goes to nobody before its trial."""
    story.list("v1").look(0).run("a", "v1", "fin", 10).look(20)
    assert story.gives() == ("v1", "untried")
    assert story.list("v1-", "v2").look(30).gives() == ("v1", "untried")
    assert story.trials() == ["v2"]
    story.run("b", "v2", "clean", 40).look(DAY + 50)
    assert story.gives() == ("v2", "passed")


def test_who_was_at_work_here_before_is_asked_once(story: Story) -> None:
    story.list("v1", "v2").run("a", "v1", "fin", -30).run("b", "v1", "fin", -20)
    # A person chose v1 while nobody could ask our runs. So the next look is the first one.
    synced(story.host, hours=-30)
    story.host.say("use", name("v1"))
    was = story.look(0).fact("v1", "passed")
    assert was and was.runs == ((story.runs["a"], "finished"),)
    # The other run from before takes the place of the first, and that is no news.
    now = story.another_answered("a").look(10).fact("v1", "passed")
    assert now == Fact(was.at, "worked_here", ((story.runs["b"], "finished"),))
    # A later one does not.
    story.run("c", "v1", "fin", 20).another_answered("b").look(30)
    assert story.fact("v1", "passed") is None
    assert story.look(40).gives() == ("v1", "chosen")


def test_a_look_at_no_list_is_not_the_first_one(story: Story) -> None:
    story.list("v1", "v2").run("a", "v1", "fin", -10)
    synced(story.host, hours=-30)
    story.host.say("use", name("v2"))
    # T3 lists nothing of the line for a while, and v1 did work here before.
    story.list().look(0).list("v1", "v2").look(10)
    assert story.say("release", "v2").gives() == ("v1", "passed")


def test_a_look_that_has_nothing_to_judge_is_not_the_first_one(story: Story) -> None:
    story.list("v1", "v2").run("a", "v1", "fin", -10)
    synced(story.host, hours=-30)
    story.host.say("back", name("v2"))
    # For a moment T3 lists only what a person left.
    story.list("v2").look(0).list("v1", "v2").look(10)
    assert story.gives() == ("v1", "passed")


def test_a_word_before_the_first_look_narrows_nothing(story: Story) -> None:
    """Both did work here before. Without the word the line would have given v2."""
    story.list("v1", "v2").run("a", "v1", "fin", -20).run("b", "v2", "fin", -10)
    synced(story.host, hours=-30)
    story.host.say("use", name("v1"))
    assert story.look(0).gives() == ("v1", "chosen")
    assert story.fact("v1", "passed") and story.fact("v2", "passed")
    assert story.say("release", "v1", 10).look(20).gives() == ("v2", "passed")


@pytest.mark.parametrize("before", [True, False])
def test_the_first_look_happens_also_if_only_the_choice_is_left(
    story: Story, before: bool
) -> None:
    """A person left both and chose one of them, before anybody could ask our runs."""
    story.list("v1", "v2")
    if before:
        story.run("a", "v2", "fin", -20)
    synced(story.host, hours=-30)
    for word, version in (("back", "v2"), ("use", "v2"), ("back", "v1")):
        story.host.say(word, name(version))
    assert story.look(0).gives() == ("v2", "chosen")
    assert bool(story.fact("v2", "passed")) == before
    # A run from after it shows no work from before, also once there is a new version.
    if not before:
        story.run("b", "v2", "fin", 5)
    story.list("v1", "v2", "v3").look(10)
    assert bool(story.fact("v2", "passed")) == before


# --- `use` and `pin` choose, `allow` forgives, `release` takes back the choice ----------


@pytest.mark.parametrize("word", ["use", "pin"])
@pytest.mark.parametrize("version", ["v0", "v1", "v2", "v3"])
def test_a_choice_changes_nothing_else(story: Story, word: str, version: str) -> None:
    """One is untried, one passed, one failed and one was left."""
    story.list("v1").run("a", "v1", "fin", -10).look(0)
    story.list("v0", "v1", "v2", "v3").look(10).say("back", "v3", 11)
    story.run("x", "v2", "broke", 20).run("y", "v2", "broke", 30).look(40)
    was, gives = state(), story.gives()
    assert story.say(word, version, 50).look(60).gives() == (version, "chosen")
    story.say("release", version, 70).look(80)
    assert (state().versions, state().left) == (was.versions, was.left)
    assert story.gives() == gives == ("v1", "passed")


def test_only_what_fails_after_the_word_is_said(story: Story) -> None:
    """Whoever chose a version that had failed knew it."""
    _v1_failed(story)
    first = story.fact("v1", "failed")
    story.say("use", "v1", 9360).look(9400)
    assert story.gives() == ("v1", "chosen") and story.alarm() == ""
    # One thread more is no failure of its own. Two are.
    story.run("z", "v1", "broke", 9500).look(9600)
    assert story.fact("v1", "failed") == first and story.alarm() == ""
    story.run("zz", "v1", "broke", 9700).look(9800)
    again = story.fact("v1", "failed")
    assert again and {run for run, _ in again.runs} == {
        story.runs["z"],
        story.runs["zz"],
    }
    assert "is used, although it broke the rule pushed_unasked" in story.alarm()
    # The same word once more is a new one, because now the owner knows that too.
    assert story.say("use", "v1", 9900).look(9950).alarm() == ""
    # Without the word it is as if nobody had chosen it.
    assert story.say("release", "v1", 9960).gives() == ("v2", "untried")


@pytest.mark.parametrize("kind", ["broke", "dead"])
def test_one_look_finds_both_that_a_run_was_wrong_and_that_it_failed_again(
    story: Story, kind: str
) -> None:
    """Found by the random test. The second look found the rest."""
    _v1_failed(story).say("use", "v1", 9360).look(9400)
    story.run("z", "v1", kind, 9500).run("zz", "v1", kind, 9700)
    story.corrected("x").look(9800)
    again = story.fact("v1", "failed")
    assert again and again.at == story.host.now.timestamp()
    assert {run for run, _ in again.runs} >= {story.runs["z"], story.runs["zz"]}
    assert "is used, although" in story.alarm()


def test_the_alarm_ends_when_only_what_the_person_knew_is_left(story: Story) -> None:
    _v1_failed(story).say("use", "v1", 9360)
    story.run("z", "v1", "broke", 9500).run("zz", "v1", "broke", 9700).look(9800)
    assert "is used, although" in story.alarm()
    story.corrected("z").look(9900)
    # It did fail before the word, so that stays on record.
    left = story.fact("v1", "failed")
    assert left and {run for run, _ in left.runs} == {story.runs["x"], story.runs["y"]}
    assert story.gives() == ("v1", "chosen") and story.alarm() == ""
    # One more is again two since the word.
    story.run("zzz", "v1", "broke", 9950).look(9990)
    assert "is used, although" in story.alarm()


@pytest.mark.parametrize("kind", ["broke", "dead"])
def test_what_takes_a_run_from_after_the_word_is_said_until_it_falls(
    two: Story, kind: str
) -> None:
    """One bad run before the word is no failure, so there was none to know of."""
    two.run("x", "v2", kind, 20).say("use", "v2", 25).look(30)
    two.run("y", "v2", kind, 40).run("z", "v2", kind, 60).look(70)
    assert "is used, although" in two.alarm()
    # The one from before the word and one from after it are left. That is still news.
    wrong = two.corrected if kind == "broke" else two.another_answered
    assert "is used, although" in wrong("y").look(80).alarm()
    failed = two.fact("v2", "failed")
    assert failed and {run for run, _ in failed.runs} >= {two.runs["x"], two.runs["z"]}
    assert wrong("z").look(90).alarm() == ""
    assert two.fact("v2", "failed") is None


@pytest.mark.parametrize("kind", ["broke", "dead"])
def test_a_known_failure_that_falls_hides_no_later_one(two: Story, kind: str) -> None:
    two.run("x", "v2", kind, 20).run("y", "v2", kind, 40).look(50)
    assert two.say("use", "v2", 60).look(70).alarm() == ""
    # One of the two was wrong, and one more came. Nobody knew of this pair.
    wrong = two.corrected if kind == "broke" else two.another_answered
    wrong("x").run("z", "v2", kind, 80)
    assert "is used, although" in two.look(90).alarm()


def test_what_a_person_knew_stays_known_when_a_run_is_deleted(two: Story) -> None:
    """The failure was on record when they chose it. One more bad run is no second one."""
    two.run("x", "v2", "broke", 20).run("y", "v2", "broke", 40).look(50)
    two.say("use", "v2", 60).look(70).gone("x").run("z", "v2", "broke", 80)
    assert two.look(90).gives() == ("v2", "chosen") and two.alarm() == ""
    # Two after the word are one.
    assert "is used, although" in two.run("zz", "v2", "broke", 95).look(99).alarm()


def test_a_choice_by_a_clock_that_was_ahead_hides_no_failure(two: Story) -> None:
    two.run("x", "v2", "broke", 20).run("y", "v2", "broke", 30).look(40)
    two.say("use", "v2", 30 * DAY).look(50)
    assert two.gives() == ("v2", "chosen")
    assert "is used, although" in two.alarm()


def test_a_line_that_was_taken_away_comes_back_with_a_newer_failure(two: Story) -> None:
    two.say("use", "v2", 11).list("v1").look(12)
    mark = two.alarm().partition("harness roster noted ")[2].rstrip(".")
    look = version_trials.view(two.host.catalog())
    assert version_news.note(look, [mark]) == [mark] and two.alarm() == ""
    # T3 lists it again, and it fails within the same week.
    two.list("v1", "v2").run("x", "v2", "broke", 20).run("y", "v2", "broke", 30)
    assert "is used, although" in two.look(40).alarm()


def test_what_was_left_and_then_chosen_can_be_left_again(two: Story) -> None:
    two.say("back", "v2", 11).say("use", "v2", 12).look(13)
    assert two.gives() == ("v2", "chosen")
    # It is asked about like every version that answers.
    two.run("x", "v2", "broke", 20).run("y", "v2", "broke", 30).look(40)
    assert two.fact("v2", "failed")
    assert two.say("back", "v2", 50).gives() == ("v1", "passed")
    assert state().choice is None and [*state().left] == [name("v2")]


def test_an_old_version_that_only_a_writer_could_replace_is_named(
    story: Story, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line that gets only reviews. T3 calls v1 old, and nothing would ever try v2."""
    story.list("v1").run("a", "v1", "fin", -10).look(0).list("v1-", "v2").look(10)
    assert story.gives() == ("v1", "passed") and story.alarm() == ""
    plan = version_trials._plan(story.host.catalog())._replace(writing={})

    def only_reviews(_: object) -> version_trials.Plan:
        return plan

    monkeypatch.setattr(version_trials, "_plan", only_reviews)
    said, new = story.alarm(), name("v2")
    assert f"T3 calls {name('v1')} old. It stays in use, because {new} passes" in said
    assert f"delegate_task on providerInstanceId north and model {new}." in said
    assert f"harness roster use north/{new} --by lead" in said
    assert "no writing goes to it by itself" in doctor().message
    # Once it has handed something in, the line about its trial says what to do.
    story.run("b", "v2", "fixed", 20)
    assert story.look(30).alarm() == ""
