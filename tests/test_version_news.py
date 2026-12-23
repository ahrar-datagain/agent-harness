"""What the rule changed is said at each session start, until a person answers or a week is over."""

import json
import os
from datetime import timedelta
from pathlib import Path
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

from .test_line_versions import LINE, NOW, A, B, C, Host, cli, state
from .test_line_versions import host as host
from .test_version_upgrade import (
    Ledger,
    act,
    advance,
    at,
    look,
    pasted,
    synced,
)
from .test_version_upgrade import bare as bare
from .test_version_upgrade import ledger as ledger
from .test_version_upgrade import read_only as read_only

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
    # The change first, the reason in half a sentence, and the way out of the line last.
    assert line == (
        f"Model version changed on 24 December: {B} (north) is in use in place of {A}, "
        "because it passed its trial (31 hours, 2 finished runs, 1 of 1 hand-ins clean). "
        f"Tell your user. To go back: harness roster back north/{B} --by lead --reason WHY. "
        f"To take this line away: harness roster noted north/{B}."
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
    line = _passes(host, ledger)
    before = [path.read_bytes() for path in line_versions.places()]
    assert harness_cli.main(["roster", "noted", f"north/{A}"]) == 1
    assert "version_news_none" in capsys.readouterr().out
    assert len(pasted(capsys, line, "noted")["noted"]) == 1
    assert news(host) == [] and host.model() == B
    assert [path.read_bytes() for path in line_versions.places()] == before
    # The next change is another one, and what is over is not kept.
    _breaks(ledger, B, 40, 41)
    assert advance(host, 31 + 8 * 24)[0][0] == "back"
    (line,) = news(host)
    pasted(capsys, line, "noted")
    noted = paths.resolve().state / "model-versions-noted.json"
    assert len(json.loads(noted.read_text())) == 1
    # Whatever is lost or damaged there is only said again.
    for damage in ("{", '{"a": 1}', "[1, null]"):
        noted.write_text(damage)
        assert news(host) == [line]
    noted.unlink()
    assert news(host) == [line]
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
        f"pushed_unasked in two threads. {A} stays in use. Tell your user. "
        f"To use it all the same: harness roster use north/{B} --by owner --reason WHY. "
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
    assert f"{B} (north), because it does not start here. {A} is in use again." in line


def test_a_version_that_t3_dropped_was_not_judged(host: Host, ledger: Ledger) -> None:
    _passes(host, ledger)
    assert advance(host, 40, A) == [("stand_in", A, "no_longer_listed")]
    (line,) = news(host)
    assert line == (
        f"T3 no longer offers {B} (north) since 25 December. {A} is in use in its place, "
        f"until T3 offers {B} again. Tell your user. "
        f"To take this line away: harness roster noted north/{A}."
    )
    # The one that comes back is the one that was chosen, not the last one that stood in.
    assert advance(host, 41, C) == [
        ("stand_in", C, "no_longer_listed"),
        ("seen", C, "newer_listed"),
    ]
    (line,) = news(host)
    assert f"no longer offers {A} (north)" in line
    assert f"{C} is in use in its place, until T3 offers {B} again." in line
    assert advance(host, 42, A, B) == [("stand_in", B, "listed_again")]
    (line,) = news(host)
    assert line.startswith(f"T3 offers {B} (north) again since 25 December.")


def test_what_stood_in_and_passed_its_trial_changes_nothing_more(
    host: Host, ledger: Ledger
) -> None:
    assert advance(host, 1, B) == [("stand_in", B, "no_longer_listed")]
    before = news(host)
    ledger.add(B, hours=2, clean=True)
    assert advance(host, 24, B) == [("ready", B, "conditions_met")]
    assert news(host) == before and "T3 no longer offers" in before[0]


def test_a_version_that_is_ready_beside_what_a_person_chose(
    host: Host, ledger: Ledger, capsys: Capture
) -> None:
    act(host, "use", B, "owner")
    advance(host, 1, A, B, C)
    run = ledger.add(C, hours=2, clean=True)
    assert advance(host, 26, A, B, C) == [("ready", C, "conditions_met")]
    (line,) = news(host)
    assert line.startswith(
        f"A newer model version is ready since 24 December: {C} (north), because it passed "
        "its trial (25 hours, 1 finished run, 1 of 1 hand-ins clean). "
        f"Nothing changed, because the owner chose {B}. Tell your user. "
        f"To use it: harness roster use north/{C} --by owner --reason WHY. "
        "To let the rule decide: harness roster release north/sky-astra --by owner"
    )
    # It is said in one place, and `versions` goes on naming it after the week.
    waiting = version_trials.waiting(version_trials.view(host.catalog()))
    assert waiting == []
    assert "It is ready" in cli(capsys, "versions")["lines"][0]["why"]
    # A mark that is taken back takes it back, and what is missing is said in its place.
    selection.handback(run, clean=False)
    assert news(host) == []
    (waiting,) = version_trials.waiting(version_trials.view(host.catalog()))
    assert "it has no clean hand-in" in waiting
    selection.handback(run, clean=True)
    # While nobody can ask the runs, it is said as it was found.
    synced(host, pending=1)
    assert news(host) == [line]
    synced(host)
    pasted(capsys, line, "use")
    assert host.model() == C and news(host) == []


def test_one_line_for_the_same_change_at_several_providers(
    host: Host, bare: Ledger, capsys: Capture
) -> None:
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
    assert f"{B} (north, south) is in use in place of {A}" in line
    assert f"north: To go back: harness roster back north/{B}" in line
    assert f"south: To go back: harness roster back south/{B}" in line
    # Each is answered for itself.
    cli(capsys, "noted", f"south/{B}")
    (line,) = news(host)
    assert f"{B} (north) is in use" in line and "south" not in line


def _brief(tmp_path: Path) -> str:
    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    return text


def test_the_session_start_and_the_commands_say_the_same(
    host: Host, ledger: Ledger, tmp_path: Path, capsys: Capture
) -> None:
    from harness_cli import onboarding

    ledger.add(B, hours=2, clean=True)
    at(host, 25)
    # The session that takes the step is the first one to say it.
    assert "Model version changed" in _brief(tmp_path)
    (line,) = news(host)
    assert line in _brief(tmp_path)
    assert cli(capsys, "versions")["news"] == [line]
    assert harness_cli.main(["roster", "versions"]) == 0
    assert capsys.readouterr().out.startswith(line)
    check = onboarding.line_versions_check()
    assert (check.message, check.state, check.note) == (line, "you", True)
    assert harness_cli.main(["roster", "noted", f"north/{B}"]) == 0
    assert "No session speaks of this change any more." in capsys.readouterr().out
    assert B not in _brief(tmp_path)
    assert onboarding.line_versions_check().state == "ok"


def test_a_step_that_could_not_be_recorded_is_no_news(
    host: Host, ledger: Ledger, read_only: Any
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root may write everywhere")
    ledger.add(B, hours=2, clean=True)
    at(host, 25)
    read_only(False)
    found = version_trials.advance(host.catalog())
    assert [s["step"] for s in found.due] == ["use"]
    assert version_news.lines(found) == []
    read_only(True)
    line = version_news.lines(version_trials.advance(host.catalog()))
    read_only(False)
    assert news(host) == line != []
    with pytest.raises(Exception, match="line_versions_readonly"):
        version_news.note(version_trials.view(host.catalog()), f"north/{B}")


def test_only_lines_that_somebody_asks_for(host: Host, ledger: Ledger) -> None:
    _passes(host, ledger)
    config = paths.resolve().config / "roster-facts.toml"
    config.write_text(config.read_text().replace("north/sky-astra", "north/sun-sol"))
    with selection.store(write=True) as db:
        db.execute("DELETE FROM runs")
    assert news(host) == []


def test_a_damaged_record_speaks_for_itself(host: Host, ledger: Ledger) -> None:
    _passes(host, ledger)
    for path in line_versions.places():
        path.write_text("{")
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


def test_before_the_first_look_nobody_is_told_to_do_anything(
    host: Host, tmp_path: Path
) -> None:
    assert "odel version" not in _brief(tmp_path)
    assert "odel version" not in _brief(tmp_path)


def test_the_look_that_notices_says_nothing_yet(host: Host, ledger: Ledger) -> None:
    found = look(host, 2, A, B, C)
    assert [s["step"] for s in found.steps] == ["seen"]
    assert version_news.lines(found) == []
