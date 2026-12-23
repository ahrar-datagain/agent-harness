"""What a look found out is said at each session start, until a person answers or a week is over."""

import os
from datetime import timedelta
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

import harness_cli
from harness_core import (
    line_versions,
    paths,
    radar,
    selection,
    version_news,
    version_trials,
)
from harness_core.errors import HarnessError

from .test_line_versions import NOW, A, B, C, Host, cli, state
from .test_line_versions import host as host
from .test_version_upgrade import (
    BROKE,
    DRAIN,
    PASSED,
    Ledger,
    advance,
    at,
    breaks,
    doctor,
    look,
    pasted,
    said,
    synced,
)
from .test_version_upgrade import _t3_run as run_in_t3  # pyright: ignore[reportPrivateUsage]
from .test_version_upgrade import bare as bare
from .test_version_upgrade import ledger as ledger
from .test_version_upgrade import read_only as read_only
from .test_version_upgrade import store as store

type Capture = pytest.CaptureFixture[str]


def news(host: Host) -> list[str]:
    return version_news.lines(version_trials.view(host.catalog()))


def _passes(host: Host, ledger: Ledger) -> str:
    """B passes its trial, and that is one line."""
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 31) == PASSED
    (line,) = news(host)
    return line


def _mark(line: str) -> str:
    return line.split("harness roster noted ")[1].rstrip(".")


def _brief(tmp_path: Path) -> str:
    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    return text


def test_a_version_that_passed(host: Host, ledger: Ledger, capsys: Capture) -> None:
    assert news(host) == []
    line = _passes(host, ledger)
    # What was found, what is in use now, and the way out of the line last.
    assert line == (
        f"Model version that passed its trial on 24 December: north/{B}. "
        f"In use now: {B}. Tell your user. "
        f"To go back: harness roster back north/{B} --by lead --reason WHY. "
        f"To take this line away: harness roster noted {_mark(line)}."
    )
    # The way back answers it by itself.
    pasted(capsys, line, "back")
    assert host.model() == A and news(host) == []


def test_a_version_that_failed(host: Host, ledger: Ledger, capsys: Capture) -> None:
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == BROKE
    (line,) = news(host)
    assert line == (
        f"Model version that failed on 23 December: north/{B}, because it broke the rule "
        f"pushed_unasked in two threads. In use now: {A}. Tell your user. "
        f"To use it all the same: harness roster use north/{B} --by lead --reason WHY. "
        f"To try it once more: harness roster allow north/{B} --by lead --reason WHY. "
        f"To take this line away: harness roster noted {_mark(line)}."
    )
    pasted(capsys, line, "use")
    assert host.model() == B and news(host) == []


def test_only_the_outcome_is_said(host: Host, ledger: Ledger) -> None:
    """Passed and failed before anybody answered."""
    _passes(host, ledger)
    ledger.dead(B, hours=32)
    ledger.add(A, hours=33)
    ledger.dead(B, hours=34)
    assert advance(host, 35) == [("failed", B, "does_not_start")]
    (line,) = news(host)
    assert f"north/{B}, because it does not start here. In use now: {A}." in line
    # Of two that passed only the one that is used is spoken of.
    host.say("allow", B)
    advance(host, 36, A, B, C)
    ledger.add(B, hours=37, clean=True)
    ledger.add(C, hours=38, clean=True)
    assert len(advance(host, 80, A, B, C)) == 2
    (line,) = news(host)
    assert f"24 December: north/{C}" not in line and f"north/{C}. In use now" in line


def test_what_worked_here_before_is_no_news(host: Host, bare: Ledger) -> None:
    bare.add(A, hours=-1)
    assert advance(host, 0, A, B)[1] == ("passed", A, "worked_here")
    assert news(host) == []


def test_it_is_said_for_a_week_and_no_longer(host: Host, ledger: Ledger) -> None:
    line = _passes(host, ledger)
    at(host, 31 + 7 * 24 - 1)
    assert news(host) == [line]
    at(host, 31 + 7 * 24 + 1)
    assert news(host) == []
    # A clock that was ahead does not hide it.
    at(host, 20)
    assert news(host) == [line]


def test_noted_takes_the_line_away_and_changes_nothing(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    line = _passes(host, ledger)
    before = state()
    assert harness_cli.main(["roster", "noted", "0123abcd"]) == 1
    assert "version_news_none" in capsys.readouterr().out
    assert pasted(capsys, line, "noted")["noted"] == [_mark(line)]
    assert news(host) == [] and host.model() == B
    noted = state().versions[B]
    assert noted.noted == host.now.timestamp()
    assert (noted.passed, state().words) == (before.versions[B].passed, before.words)
    # What it does later is another matter, and an old command takes nothing newer away.
    breaks(ledger, B, 40, 41)
    assert advance(host, 42) == BROKE
    (now,) = news(host)
    assert cli(capsys, "noted", _mark(line), rc=1)["error"] == "version_news_none"
    assert news(host) == [now]
    pasted(capsys, now, "noted")
    assert news(host) == []
    # Not even if the same happens once more.
    host.say("allow", B)
    breaks(ledger, B, 50, 51)
    assert advance(host, 52) == BROKE
    (again,) = news(host)
    assert again != now
    assert cli(capsys, "noted", _mark(now), rc=1)["error"] == "version_news_none"


@pytest.mark.parametrize("word", ["use", "pin", "back", "allow"])
def test_any_decision_about_the_line_answers_it(
    host: Host, ledger: Ledger, word: str
) -> None:
    breaks(ledger, B, 1, 2)
    advance(host, 3, A, B, C)
    assert len(news(host)) == 1
    host.say(word, {"use": A, "pin": A, "back": C, "allow": B}[word], "owner")
    assert news(host) == []


def test_what_lasts_is_quiet_for_a_week_and_then_there_again(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    host.say("use", B, "owner")
    breaks(ledger, B, 1, 2)
    assert advance(host, 3) == BROKE
    # It is no news beside that. One line says it, for as long as it lasts.
    (line,) = said(host)
    assert news(host) == [] and "because the owner chose it" in line
    assert f"To hear of it again in a week: harness roster noted {_mark(line)}." in line
    pasted(capsys, line, "noted")
    assert said(host) == []
    at(host, 3 + 7 * 24 - 1)
    assert said(host) == [] and host.model() == B
    # The doctor and whoever asks for the versions hear of it all the same.
    assert "the owner chose it" in doctor().message
    assert "the owner chose it" in cli(capsys, "versions")["lines"][0]["trouble"]
    at(host, 3 + 7 * 24 + 1)
    assert said(host) == [line]
    # The same goes for a choice that T3 does not list.
    at(host, 3 + 7 * 24 + 1, A)
    (line,) = said(host)
    assert f"T3 does not list {B}, which the owner chose. {A} is used until" in line
    pasted(capsys, line, "noted")
    assert said(host) == []


@pytest.mark.parametrize("how", ["decided", "noted"])
def test_what_was_said_by_a_clock_that_was_ahead_silences_nothing(
    host: Host,
    ledger: Ledger,
    capsys: Capture,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    if how == "decided":
        at(host, 30 * 24)
        host.say("use", A)
        at(host, 1)
        host.say("release", "sky-astra")
    else:
        line = _passes(host, ledger)
        at(host, 30 * 24)
        monkeypatch.setattr(version_news, "WEEK", 40 * 86400)
        pasted(capsys, line, "noted")
    # The clock is right again.
    breaks(ledger, B, 32, 33)
    assert advance(host, 34) == BROKE
    (line,) = news(host)
    assert f"failed on 24 December: north/{B}" in line


def test_a_line_with_every_version_left_cannot_be_quieted(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """Every launch on it is refused, so it is said until somebody has settled it."""
    host.say("back", A)
    at(host, 1, A)
    assert host.model() == "line_versions_all_left"
    (line,) = said(host)
    assert "A person left every version of sky-astra that T3 lists" in line
    assert "noted" not in line
    assert cli(capsys, "noted", "", rc=1)["error"] == "version_news_none"
    pasted(capsys, line, "use")
    assert host.model() == A and said(host) == []


def test_what_is_in_use_is_what_everybody_gets(
    host: Host, ledger: Ledger, capsys: Capture, tmp_path: Path, read_only: Any
) -> None:
    """T3 has dropped the version that passed. Every reader sees at once that it is not used."""
    line = _passes(host, ledger)
    at(host, 32, A)
    assert host.model() == cli(capsys, "versions")["lines"][0]["in_use"] == A
    assert news(host) == [] and B not in doctor().message
    read_only(False)
    assert B not in _brief(tmp_path)
    read_only(True)
    at(host, 33, A, B)
    assert news(host) == [line]


def test_a_failure_that_is_only_due_has_not_happened(
    host: Host, ledger: Ledger, capsys: Capture, tmp_path: Path, read_only: Any
) -> None:
    line = _passes(host, ledger)
    breaks(ledger, B, 32, 33)
    at(host, 34)
    shown = cli(capsys, "versions")
    assert shown["lines"][0]["in_use"] == host.model() == B
    assert [found["what"] for found in shown["due"]] == ["failed"]
    # Its commands are those that work now, before anybody has written the failure.
    assert shown["news"] == [line]
    read_only(False)
    text = _brief(tmp_path)
    # It may not write, so it names no command.
    assert line.partition(" To go back: ")[0] in text and "harness roster" not in text
    read_only(True)
    assert "Model version that failed" in _brief(tmp_path) and host.model() == A


def test_a_version_that_passed_beside_what_a_person_chose(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    host.say("use", B, "owner")
    advance(host, 1, A, B, C)
    run = ledger.add(C, hours=2, clean=True)
    assert advance(host, 26, A, B, C) == [("passed", C, "trial")]
    (line,) = news(host)
    assert line.startswith(
        f"Model version that passed its trial on 24 December: north/{C}. "
        f"In use now: {B}, because the owner chose it. Tell your user. "
        f"To use it: harness roster use north/{C} --by owner --reason WHY. "
        "To let the rule decide: harness roster release north/sky-astra --by owner"
    )
    # It is said in one place.
    assert said(host) == []
    # A mark that is taken back takes it back, and what is missing is said in its place.
    cli(capsys, "handback", "--clean", "no", "--", run)
    assert news(host) == []
    (waiting,) = said(host)
    assert "it has no clean hand-in" in waiting
    cli(capsys, "handback", "--clean", "yes", "--", run)
    (line,) = news(host)
    pasted(capsys, line, "use")
    assert host.model() == C and news(host) == []


def test_a_pin_wants_to_hear_of_nothing_newer(host: Host, ledger: Ledger) -> None:
    ledger.add(B, hours=2, clean=True)
    host.say("pin", A, "owner")
    # Whether it works is found out all the same, so a release goes to it at once.
    assert advance(host, 31) == PASSED
    assert news(host) == said(host) == [] and host.model() == A
    assert host.say("release", "sky-astra", "owner").line.answer(None).model == B


def test_two_lines_are_answered_each_for_itself(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    host.say("use", A, "owner")
    advance(host, 1, A, B, C)
    breaks(ledger, B, 2, 3)
    ledger.add(C, hours=4, clean=True)
    assert len(advance(host, 26, A, B, C)) == 2
    failed, passed = news(host)
    assert (
        f"north/{B}, because" in failed and f"trial on 24 December: north/{C}" in passed
    )
    # Taking note is no decision, so it answers only the line that it names.
    pasted(capsys, failed, "noted")
    assert news(host) == [passed]
    pasted(capsys, passed, "use")
    assert news(host) == [] and host.model() == C


def test_two_that_take_note_at_once_lose_nothing(
    host: Host, bare: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same version passes at two providers. Each has a line of its own."""
    config = paths.resolve().config / "roster-facts.toml"
    both = '["north/sky-astra", "south/sky-astra"]'
    config.write_text(config.read_text().replace('["north/sky-astra"]', both))
    for name in ("north", "south"):
        bare.add(A, hours=-1, instance=name)
        bare.add(B, hours=2, clean=True, instance=name)
    for hours, *models in ((0.0, A), (0.0, A, B), (25.0, A, B)):
        at(host, hours, *models)
        host.lists(*models, name="south")
        version_trials.advance(host.catalog())
    look = version_trials.view(host.catalog())
    lines = version_news.lines(look)
    assert [
        f"{name}/{B}. In use now" in x
        for name, x in zip(("north", "south"), lines, strict=True)
    ] == [True, True]
    north, south = map(_mark, lines)
    write = line_versions.write
    second: list[Thread] = []

    def slow(*args: Any, **more: Any) -> line_versions.Record:
        """The second one comes while the first one is about to write."""
        if not second:
            second.append(Thread(target=version_news.note, args=(look, [south])))
            second[0].start()
            second[0].join(0.2)
        return write(*args, **more)

    monkeypatch.setattr(line_versions, "write", slow)
    assert version_news.note(look, [north]) == [north]
    second[0].join()
    assert news(host) == []


def test_the_session_start_and_the_commands_say_the_same(
    host: Host, ledger: Ledger, tmp_path: Path, capsys: Capture
) -> None:
    ledger.add(B, hours=2, clean=True)
    at(host, 25)
    # The session that finds it is the first one to say it.
    assert "Model version that passed" in _brief(tmp_path)
    (line,) = news(host)
    assert line in _brief(tmp_path)
    assert cli(capsys, "versions")["news"] == [line]
    assert harness_cli.main(["roster", "versions"]) == 0
    assert capsys.readouterr().out.startswith(line)
    check = doctor()
    assert (check.message, check.state, check.note) == (line, "you", True)
    # Something that is wrong does not hide it.
    host.lists(A, B, status="error")
    check = doctor()
    assert "Until then no new version is noticed." in check.message and not check.note
    assert line in check.message
    host.lists(A, B)
    assert harness_cli.main(["roster", "noted", _mark(line)]) == 0
    assert capsys.readouterr().out == f"Noted: {_mark(line)}.\n"
    assert B not in _brief(tmp_path) and doctor().state == "ok"


def test_what_could_not_be_written_is_no_news(
    host: Host, ledger: Ledger, read_only: Any
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root may write everywhere")
    ledger.add(B, hours=2, clean=True)
    at(host, 25)
    read_only(False)
    found = version_trials.advance(host.catalog())
    assert [c.what for c in found.due] == ["passed"] and found.changes == []
    assert version_news.lines(found) == []
    read_only(True)
    (line,) = version_news.lines(version_trials.advance(host.catalog()))
    read_only(False)
    # It says the same, without a command that would be refused.
    assert news(host) == [line.partition(" To go back: ")[0]]
    with pytest.raises(HarnessError, match="line_versions_readonly"):
        version_news.note(version_trials.view(host.catalog()), [_mark(line)])


def test_what_was_found_is_said_also_if_nobody_asks_for_the_line_any_more(
    host: Host, ledger: Ledger
) -> None:
    line = _passes(host, ledger)
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(config.read_text().replace("north/sky-astra", "north/sun-sol"))
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs")
    assert news(host) == [line]


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"hours": 23}, ""),
        ({"hours": 25}, "The last sync of our own runs was 25h 0m ago."),
        ({"hours": -1}, "lies in the future"),
        ({"synced": None}, "never read in"),
        ({"pending": 1}, ""),
        ({"pending": 1, "hours": 25}, "not read in completely, for 25h 0m now."),
    ],
)
def test_when_no_sync_has_worked_for_a_day_the_session_start_says_so(
    host: Host, ledger: Ledger, tmp_path: Path, change: dict[str, Any], says: str
) -> None:
    """Without one no version is noticed, tried or sent back, and nobody would know."""
    host.say("pin", A, "owner")  # so no trial speaks of it
    host.now = NOW + timedelta(hours=60)
    host.lists(A, B)
    synced(host, **change)
    text = _brief(tmp_path)
    assert ("No model version is judged now." in text) is bool(says)
    assert says in text
    assert host.gives() == (A, "chosen")


def test_a_page_of_a_sync_is_no_sync(
    host: Host, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every page is recorded with its time. What is too old is the last complete one."""
    monkeypatch.setattr(selection, "drain", DRAIN)
    host.lists(A, B)
    selection.drain()
    version_trials.advance(host.catalog())
    host.say("pin", A, "owner")
    host.now = NOW + timedelta(hours=25)
    host.lists(A, B)
    old = "The last sync of our own runs was 25h 0m ago."
    says = "Our own runs are not read in completely, for 25h 0m now."
    assert old in _brief(tmp_path)
    for i in range(3):
        run_in_t3(store, f"job{i}-1", A, A, [A], hours=i + 1)
    assert selection.sync(size=1)["more"]
    assert says in _brief(tmp_path)
    # Not even when T3 itself is gone. Without any record nobody hears of it.
    settings = host.root / "userdata/settings.json"
    kept = settings.read_text()
    settings.unlink()
    assert says in _brief(tmp_path)
    settings.write_text(kept)
    selection.drain()
    assert "is judged now" not in _brief(tmp_path)


def test_a_first_sync_that_never_ends_is_as_old_as_its_beginning(
    host: Host, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record of the versions is there, and that of our runs has to begin anew."""
    monkeypatch.setattr(selection, "drain", DRAIN)
    host.lists(A, B)
    selection.drain()
    version_trials.advance(host.catalog())
    host.say("pin", A, "owner")
    selection.db_path().unlink()
    for i in range(4):
        run_in_t3(store, f"job{i}-1", A, A, [A], hours=i - 5)
    assert selection.sync(size=1)["more"]
    assert "is judged now" not in _brief(tmp_path)
    host.now = NOW + timedelta(hours=25)
    host.lists(A, B)
    says = "Our own runs are not read in completely, for 25h 0m now."
    assert says in _brief(tmp_path)
    assert selection.sync(size=1)["more"] and says in _brief(tmp_path)
    selection.drain()
    assert "is judged now" not in _brief(tmp_path)


def test_a_line_that_t3_lists_nothing_of(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """Nobody says that a version is in use that nobody can get."""
    breaks(ledger, B, 1, 2)
    advance(host, 3)
    host.lists("moon-1-luna")
    (line,) = news(host)
    assert "None is used now. Tell your user." in line and "roster use" not in line
    shown = cli(capsys, "versions")["lines"][0]
    assert (shown["in_use"], shown["why"], shown["trouble"]) == (None, "left", "")
    assert host.model() == "line_not_found"
    # That its list cannot be read is something else. The record still holds.
    host.lists(A, B, status="error")
    assert f"In use now: {A}." in news(host)[0]


def test_the_look_that_notices_says_nothing_yet(host: Host, ledger: Ledger) -> None:
    found = look(host, 2, A, B, C)
    assert [c.what for c in found.changes] == ["listed"]
    assert version_news.lines(found) == []
