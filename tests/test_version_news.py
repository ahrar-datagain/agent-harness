"""What the rule changed is said at each session start, until a person answers or a week is over."""

import os
from datetime import timedelta
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

import harness_cli
from harness_core import (
    files,
    line_versions,
    paths,
    radar,
    selection,
    version_news,
    version_trials,
)
from harness_core.errors import HarnessError

from .test_line_versions import LINE, NOW, A, B, C, Host, cli, state, steps
from .test_line_versions import host as host
from .test_version_upgrade import (
    Ledger,
    act,
    advance,
    at,
    doctor,
    look,
    pasted,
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
    """B goes into use after its trial, and that is one line."""
    ledger.add(B, hours=2, clean=True)
    ledger.add(B, hours=3)
    assert advance(host, 31) == [("use", B, "conditions_met")]
    (line,) = news(host)
    return line


def _breaks(ledger: Ledger, model: str, *hours: float) -> None:
    for at_hour in hours:
        ledger.add(model, hours=at_hour, broke="pushed_unasked")


def test_a_version_that_was_put_into_use(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    assert news(host) == []
    line = _passes(host, ledger)
    # What happened, why, what is in use now, and the way out of the line last.
    assert line == (
        f"Model version changed on 24 December: {B} (north) replaced {A}, "
        "because it passed its trial (31 hours, 2 finished runs, 1 of 1 hand-ins clean). "
        f"In use now: {B}. "
        f"Tell your user. To go back: harness roster back north/{B} --by lead --reason WHY. "
        f"To take this line away: harness roster noted {steps()[-1]['id']}."
    )
    # The way back answers it by itself.
    pasted(capsys, line, "back")
    assert host.model() == A and news(host) == []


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
    ledger.add(A, hours=1)
    line = _passes(host, ledger)
    before = state()
    assert harness_cli.main(["roster", "noted", "0123abcd"]) == 1
    assert "version_news_none" in capsys.readouterr().out
    mark = steps()[-1]["id"]
    assert pasted(capsys, line, "noted")["noted"] == [mark]
    assert news(host) == [] and host.model() == B and state() == before
    assert steps()[-1]["facts"] == {"noted": [mark]}
    # The next change is another one.
    _breaks(ledger, B, 40, 41)
    assert advance(host, 31 + 8 * 24)[0][0] == "back"
    (line,) = news(host)
    pasted(capsys, line, "noted")
    assert news(host) == []


@pytest.mark.parametrize("step", ["use", "pin", "back", "allow"])
def test_any_decision_about_the_line_answers_it(
    host: Host, ledger: Ledger, step: str
) -> None:
    _breaks(ledger, B, 1, 2)
    assert advance(host, 3) == [("back", A, "breaks_rules")]
    assert len(news(host)) == 1
    host.lists(A, B, C)
    target = {"use": A, "pin": A, "back": C, "allow": B}[step]
    assert act(host, step, target, "owner") == [step]
    assert news(host) == []


def test_a_version_that_was_sent_back_from_its_trial(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    _breaks(ledger, B, 1, 2)
    assert advance(host, 3) == [("back", A, "breaks_rules")]
    (line,) = news(host)
    assert line.startswith(
        f"Model version sent back on 23 December: {B} (north), because it broke the rule "
        f"pushed_unasked in two threads. It was not in use. In use now: {A}. Tell your user. "
        f"To use it all the same: harness roster use north/{B} --by lead --reason WHY. "
        f"To try it once more: harness roster allow north/{B} --by lead"
    )
    pasted(capsys, line, "use")
    assert host.model() == B and news(host) == []


def test_only_the_outcome_is_said(host: Host, ledger: Ledger) -> None:
    """Put into use and gone back before anybody answered."""
    _passes(host, ledger)
    ledger.dead(B, hours=32)
    ledger.add(A, hours=33)
    ledger.dead(B, hours=34)
    assert advance(host, 35) == [("back", A, "does_not_start")]
    (line,) = news(host)
    says = f"{B} (north), because it does not start here. It had been in use."
    assert f"{says} In use now: {A}." in line


def test_what_only_stands_in_is_no_change(host: Host, ledger: Ledger) -> None:
    """Nobody decided anything, so there is nothing to answer or to undo."""
    line = _passes(host, ledger)
    ledger.add(A, hours=31.5)
    assert advance(host, 40, A) == []
    (now,) = news(host)
    assert now.partition(" In use now: ")[0] == line.partition(" In use now: ")[0]
    assert f"In use now: {A}, until T3 lists {B} again." in now
    assert advance(host, 42, A, B) == [] and news(host) == [line]


def test_what_stood_in_and_passed_its_trial_is_decided_on(
    host: Host, ledger: Ledger
) -> None:
    """Nothing else is in use after it. But it stays now when the older one comes back."""
    assert advance(host, 1, B) == [] and news(host) == []
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 24, B) == [("use", B, "conditions_met")]
    (line,) = news(host)
    assert f"{B} (north) had only stood in, and it passed its trial" in line
    assert f"In use now: {B}. Tell your user." in line and "To go back" not in line
    # Now there is something to go back to, and the line says how.
    assert advance(host, 25, A, B) == []
    (now,) = news(host)
    assert f"In use now: {B}. " in now
    assert f"To go back: harness roster back north/{B}" in now


def test_what_is_in_use_is_what_everybody_gets(
    host: Host, ledger: Ledger, capsys: Capture, tmp_path: Path, read_only: Any
) -> None:
    """T3 has dropped the new version. Every reader sees that at once."""
    _passes(host, ledger)
    at(host, 32, A)
    shown = cli(capsys, "versions")
    says = f"{B} (north) replaced {A}"
    now = f"In use now: {A}, until T3 lists {B} again."
    assert host.model() == shown["lines"][0]["served"] == A
    assert says in shown["news"][0] and now in shown["news"][0]
    assert now in doctor().message
    read_only(False)
    assert says in _brief(tmp_path) and now in _brief(tmp_path)
    read_only(True)
    assert now in _brief(tmp_path)


def test_a_way_back_that_is_only_due_has_not_happened(
    host: Host, ledger: Ledger, capsys: Capture, tmp_path: Path, read_only: Any
) -> None:
    ledger.add(A, hours=1)
    line = _passes(host, ledger)
    _breaks(ledger, B, 32, 33)
    at(host, 34)
    shown = cli(capsys, "versions")
    assert shown["lines"][0]["in_use"] == host.model() == B
    assert [step["step"] for step in shown["due"]] == ["back"]
    # Its commands are those that work now, before anybody has recorded the way back.
    assert shown["news"] == [line] and "To go back: harness roster back" in line
    read_only(False)
    text = _brief(tmp_path)
    # It may not write, so it names no command.
    assert line.partition(" To go back: ")[0] in text and "roster back" not in text
    assert (
        f"It is left by the next session that can record it. Then {A} is used." in text
    )
    read_only(True)
    assert "Model version sent back" in _brief(tmp_path) and host.model() == A


def test_a_version_that_is_ready_beside_what_a_person_chose(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    act(host, "use", B, "owner")
    advance(host, 1, A, B, C)
    run = ledger.add(C, hours=2, clean=True)
    assert advance(host, 26, A, B, C) == [("ready", C, "conditions_met")]
    (line,) = news(host)
    assert line.startswith(
        f"A newer model version was ready on 24 December: {C} (north) passed "
        "its trial (25 hours, 1 finished run, 1 of 1 hand-ins clean). "
        f"Nothing changed, because the owner chose {B}. In use now: {B}. Tell your user. "
        f"To use it: harness roster use north/{C} --by owner --reason WHY. "
        "To let the rule decide: harness roster release north/sky-astra --by owner"
    )
    # It is said in one place, and `versions` goes on naming it after the week.
    waiting = version_trials.waiting(version_trials.view(host.catalog()))
    assert waiting == []
    assert "It is ready" in cli(capsys, "versions")["lines"][0]["trials"][0]["why"]
    # A mark that is taken back takes it back, and what is missing is said in its place.
    selection.handback(run, clean=False)
    assert news(host) == []
    (waiting,) = version_trials.waiting(version_trials.view(host.catalog()))
    assert "it has no clean hand-in" in waiting
    selection.handback(run, clean=True)
    assert news(host) == [line]
    # While nobody can ask the runs, nobody is told to switch, and it is said why.
    synced(host, pending=1)
    (waits,) = news(host)
    assert "Nobody can judge now whether it still is." in waits
    assert "not read in completely" in waits and "roster use" not in waits
    synced(host)
    pasted(capsys, line, "use")
    assert host.model() == C and news(host) == []


def test_ready_again_after_a_correction_is_said_again(
    host: Host, ledger: Ledger
) -> None:
    """The first time was a week ago, and its line is over."""
    act(host, "use", A, "owner")
    run = ledger.add(B, hours=2, clean=True)
    assert advance(host, 25) == [("ready", B, "conditions_met")]
    assert advance(host, 25 + 8 * 24) == [] and news(host) == []
    selection.handback(run, clean=False)
    assert advance(host, 220) == [("unready", B, "conditions_lost")]
    selection.handback(run, clean=True)
    assert advance(host, 221) == [("ready", B, "conditions_met")]
    (line,) = news(host)
    assert f"{B} (north) passed its trial" in line
    assert advance(host, 222) == [] and len(news(host)) == 1


def test_what_waits_for_a_person_is_said_beside_what_changed(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """The owner holds A. B fails its trial, and C passes."""
    act(host, "use", A, "owner")
    advance(host, 1, A, B, C)
    _breaks(ledger, B, 2, 3)
    ledger.add(C, hours=4, clean=True)
    assert advance(host, 26, A, B, C) == [
        ("back", A, "breaks_rules"),
        ("ready", C, "conditions_met"),
    ]
    back, ready = news(host)
    assert f"{C} (north) passed" in ready and f"sent back on 24 December: {B}" in back
    # Taking note is no decision, so it answers only the line that it names.
    pasted(capsys, back, "noted")
    assert news(host) == [ready]
    pasted(capsys, ready, "use")
    assert news(host) == [] and host.model() == C


def test_what_waits_for_a_person_is_the_one_that_passed(
    host: Host, ledger: Ledger
) -> None:
    act(host, "use", A, "owner")
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 25) == [("ready", B, "conditions_met")]
    # T3's list cannot be read. Nobody is told to switch, and it is said why.
    host.lists(A, B, status="error")
    (line,) = news(host)
    assert "Nobody can judge now whether it still is. T3's list for north" in line
    assert "roster use" not in line and f"In use now: {A}." in line
    # A newer one is tried beside it. Only when that has passed too, it takes its place.
    assert advance(host, 26, A, B, C) == [("seen", C, "newer_listed")]
    assert len(news(host)) == 1
    ledger.add(C, hours=27, clean=True)
    assert advance(host, 51, A, B, C) == [("ready", C, "conditions_met")]
    (line,) = news(host)
    assert f"{C} (north) passed" in line and B not in line


def test_an_old_command_takes_nothing_newer_away(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    ledger.add(A, hours=1)
    old = _passes(host, ledger)
    command = old[old.index("harness roster noted") :].rstrip(".").split()[2:]
    _breaks(ledger, B, 32, 33)
    assert advance(host, 34) == [("back", A, "breaks_rules")]
    (line,) = news(host)
    assert cli(capsys, *command, rc=1)["error"] == "version_news_none"
    assert news(host) == [line]
    pasted(capsys, line, "noted")
    assert news(host) == []


def test_two_that_take_note_at_once_lose_nothing(
    host: Host, bare: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = _at_two_providers(host, bare)
    look = version_trials.view(host.catalog())
    north, south = (s["id"] for s in steps()[-2:])
    write = line_versions.write
    second: list[Thread] = []

    def slow(*args: Any, **more: Any) -> line_versions.Taken:
        """The second one comes while the first one is about to write."""
        if not second:
            second.append(Thread(target=version_news.note, args=(look, [south])))
            second[0].start()
            second[0].join(0.2)
        return write(*args, **more)

    monkeypatch.setattr(line_versions, "write", slow)
    assert version_news.note(look, [north]) == ([north], "")
    second[0].join()
    assert both and news(host) == []


def test_a_mark_is_never_given_twice(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy did not have the promotion. After it was restored, the next step has the
    same number, and the command of the promotion must not hide it."""
    ledger.add(A, hours=0.5)
    ledger.add(B, hours=2, clean=True)

    def full(*_: Any, **__: Any) -> None:
        raise HarnessError("file_no_space")

    with monkeypatch.context() as patch:
        patch.setattr(files, "atomic_write", full)
        at(host, 31)
        assert "The step counts" in version_trials.advance(host.catalog()).trouble
    (old,) = news(host)
    number = steps()[-1]["n"]
    line_versions.store().write_bytes(b"{" * 5000)
    cli(capsys, "restore")
    _breaks(ledger, B, 32, 33)
    advance(host, 34)
    assert steps()[-1]["n"] == number and steps()[-1]["step"] == "back"
    mark = old.split("harness roster noted ")[1].rstrip(".")
    assert cli(capsys, "noted", mark, rc=1)["error"] == "version_news_none"
    assert len(news(host)) == 1


def test_noted_says_when_the_copy_could_not_be_written(
    host: Host, ledger: Ledger, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = _passes(host, ledger)

    def full(*_: Any, **__: Any) -> None:
        raise HarnessError("file_no_space")

    monkeypatch.setattr(files, "atomic_write", full)
    mark = line.split("harness roster noted ")[1].rstrip(".")
    assert harness_cli.main(["roster", "noted", mark]) == 1
    text = capsys.readouterr().out
    assert text.startswith("Noted.") and "file_no_space" in text
    assert news(host) == []


def test_silent_steps_push_nothing_out(host: Host, ledger: Ledger) -> None:
    line = _passes(host, ledger)
    many = [
        line_versions.row(
            ("other", f"z{i}"), "worked", "", "", "rule", "ran", {"worked": {"a": "r"}}
        )
        for i in range(300)
    ]
    line_versions.write(lambda _, __: many)
    assert news(host) == [line]


def _at_two_providers(host: Host, bare: Ledger) -> str:
    """B goes into use after the same trial at two of them, and that is one line."""
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(
        config.read_text().replace(
            '["north/sky-astra"]', '["north/sky-astra", "south/sky-astra"]'
        )
    )
    for hours, *models in ((0.0, A), (0.0, A, B), (25.0, A, B)):
        at(host, hours, *models)
        host.lists(*models, name="south")
        if hours:
            for name in ("north", "south"):
                bare.add(B, hours=2, clean=True, instance=name)
        version_trials.advance(host.catalog())
    (line,) = news(host)
    return line


def test_one_line_for_the_same_change_at_several_providers(
    host: Host, bare: Ledger, capsys: Capture
) -> None:
    line = _at_two_providers(host, bare)
    north, south = (step["id"] for step in steps()[-2:])
    assert f"{B} (north, south) replaced {A}" in line
    for name, mark in (("north", north), ("south", south)):
        back = f"{name}: To go back: harness roster back {name}/{B} --by lead"
        away = f"To take this line away: harness roster noted {mark}."
        assert f"{back} --reason WHY. {away}" in line
    # Each is answered for itself.
    cli(capsys, "noted", south)
    (line,) = news(host)
    assert f"{B} (north) replaced" in line and "south" not in line


def _brief(tmp_path: Path) -> str:
    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    return text


def test_the_session_start_and_the_commands_say_the_same(
    host: Host, ledger: Ledger, tmp_path: Path, capsys: Capture
) -> None:
    ledger.add(B, hours=2, clean=True)
    at(host, 25)
    # The session that takes the step is the first one to say it.
    assert "Model version changed" in _brief(tmp_path)
    (line,) = news(host)
    assert line in _brief(tmp_path)
    assert cli(capsys, "versions")["news"] == [line]
    assert harness_cli.main(["roster", "versions"]) == 0
    assert capsys.readouterr().out.startswith(line)
    check = doctor()
    assert (check.message, check.state, check.note) == (line, "you", True)
    # Something that is wrong does not hide it.
    host.lists(A)
    check = doctor()
    assert check.message.startswith(f"T3 does not list {B} now.") and not check.note
    assert f"{B} (north) replaced {A}" in check.message
    host.lists(A, B)
    assert harness_cli.main(["roster", "noted", steps()[-1]["id"]]) == 0
    assert "No session speaks of this change any more." in capsys.readouterr().out
    assert B not in _brief(tmp_path) and doctor().state == "ok"


def test_a_step_that_could_not_be_recorded_is_no_news(
    host: Host, ledger: Ledger, read_only: Any
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root may write everywhere")
    ledger.add(B, hours=2, clean=True)
    at(host, 25)
    read_only(False)
    found = version_trials.advance(host.catalog())
    assert [s["step"] for s in found.due] == ["worked", "use"]
    assert version_news.lines(found) == []
    read_only(True)
    (line,) = version_news.lines(version_trials.advance(host.catalog()))
    assert "harness roster" in line
    read_only(False)
    # It says the same, without a command that would be refused.
    assert news(host) == [line.partition(" To go back: ")[0]]
    with pytest.raises(Exception, match="line_versions_readonly"):
        version_news.note(version_trials.view(host.catalog()), [steps()[-1]["id"]])


def test_only_lines_that_somebody_asks_for(host: Host, ledger: Ledger) -> None:
    _passes(host, ledger)
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(config.read_text().replace("north/sky-astra", "north/sun-sol"))
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs")
    assert news(host) == []


def test_a_damaged_record_speaks_for_itself(host: Host, ledger: Ledger) -> None:
    _passes(host, ledger)
    line_versions.store().write_bytes(b"{" * 5000)
    assert news(host) == []


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"hours": 23}, ""),
        ({"hours": 25}, "The last sync of our own runs was 25h 0m ago."),
        ({"hours": -1}, "lies in the future"),
        ({"synced": None}, "never read in"),
        ({"pending": 1}, ""),
    ],
)
def test_when_no_sync_has_worked_for_a_day_the_session_start_says_so(
    host: Host, ledger: Ledger, tmp_path: Path, change: dict[str, Any], says: str
) -> None:
    """Without one no version is noticed, tried or sent back, and nobody would know."""
    act(host, "pin", A, "owner")  # so no trial speaks of it
    host.now = NOW + timedelta(hours=60)
    host.lists(A, B)
    synced(host, **change)
    text = _brief(tmp_path)
    assert ("No model version is judged now." in text) is bool(says)
    assert says in text
    assert state(LINE).pinned


def test_a_page_of_a_sync_is_no_sync(
    host: Host, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every page is recorded with its time. What is too old is the last complete one."""
    host.lists(A, B)
    selection.drain()
    version_trials.advance(host.catalog())
    act(host, "pin", A, "owner")
    host.now = NOW + timedelta(hours=25)
    host.lists(A, B)
    says = "The last sync of our own runs was 25h 0m ago."
    assert says in _brief(tmp_path)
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
    host: Host, store: Path, tmp_path: Path
) -> None:
    """The record of the versions is there, and that of our runs has to begin anew."""
    host.lists(A, B)
    selection.drain()
    version_trials.advance(host.catalog())
    act(host, "pin", A, "owner")
    selection.db_path().unlink()
    for i in range(4):
        run_in_t3(store, f"job{i}-1", A, A, [A], hours=i - 5)
    assert selection.sync(size=1)["more"]
    assert "is judged now" not in _brief(tmp_path)
    host.now = NOW + timedelta(hours=25)
    host.lists(A, B)
    says = "The last sync of our own runs was 25h 0m ago."
    assert says in _brief(tmp_path)
    assert selection.sync(size=1)["more"] and says in _brief(tmp_path)
    selection.drain()
    assert "is judged now" not in _brief(tmp_path)


def test_a_line_that_t3_lists_nothing_of(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    """Nobody says that a version is in use that nobody can get."""
    _passes(host, ledger)
    host.lists("moon-1-luna")
    (line,) = news(host)
    assert "None is given out now. Tell your user." in line
    shown = cli(capsys, "versions")["lines"][0]
    assert (shown["in_use"], shown["served"]) == (B, None)
    assert "It lists no other version of sky-astra either." in shown["standing_in"]
    assert host.model() == "line_not_found"
    # That its list cannot be read is something else. The record still holds.
    host.lists(A, B, status="error")
    assert "In use now: " + B in news(host)[0]


def test_before_the_first_look_nobody_is_told_to_do_anything(
    host: Host, tmp_path: Path
) -> None:
    assert "odel version" not in _brief(tmp_path)
    assert "odel version" not in _brief(tmp_path)


def test_the_look_that_notices_says_nothing_yet(host: Host, ledger: Ledger) -> None:
    found = look(host, 2, A, B, C)
    assert [s["step"] for s in found.steps] == ["seen"]
    assert version_news.lines(found) == []
