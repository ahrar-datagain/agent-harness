"""Which version everybody gets, what people say about it, and how both are kept."""

import json
import os
import shutil
import signal
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import (
    catalog,
    files,
    line_versions,
    paths,
    roster_contract,
    selection,
    version_trials,
)
from harness_core.errors import HarnessError
from harness_core.line_versions import Answer, Fact, Line, Record, Version, Word

type Row = dict[str, Any]
type Capture = pytest.CaptureFixture[str]
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
A, B, C = "sky-1.1-astra", "sky-1.2-astra", "sky-1.3-astra"
LINE = ("north", "sky-astra")


NAMES = {"a": A, "b": B, "c": C}


def known(words: str = "", at: float = 1, **found: str) -> Line:
    """A line as a look and people left it: `a="passed", b=""` in the order of the first
    sight, and `"use b, back b"` as the lead said it."""
    facts = {
        "passed": Fact(at, "trial", (("r", "finished"), ("r", "clean"))),
        "failed": Fact(at, "breaks_rules", (("r", "broke x"), ("s", "broke x"))),
    }
    versions = {
        NAMES[name]: Version(
            place=place,
            begun=at,
            passed=facts["passed"] if "passed" in what else None,
            failed=facts["failed"] if "failed" in what else None,
        )
        for place, (name, what) in enumerate(found.items(), 1)
    }
    said = (part.split() for part in words.split(", ") if part)
    return Line(
        versions, tuple(Word(at, NAMES[m], w, "lead", "", "x") for w, m in said)
    )


class Host:
    """T3's own lists, as this machine sees them. The clock moves by hand."""

    def __init__(self, root: Path):
        self.root = root
        self.now = NOW

    def lists(
        self,
        *models: str | Row,
        name: str = "north",
        driver: str = "lab",
        **changes: Any,
    ) -> None:
        rows: list[Row] = [{"slug": m} if isinstance(m, str) else m for m in models]
        effort = {
            "type": "select",
            "id": "effort",
            "options": [{"id": "high"}, {"id": "xhigh"}],
        }
        for row in rows:
            row.setdefault("capabilities", {"optionDescriptors": [effort]})
        settings = self.root / "userdata/settings.json"
        known = json.loads(settings.read_text())["providerInstances"]
        known[name] = {"driver": driver, "enabled": True}
        settings.write_text(json.dumps({"providerInstances": known}))
        (self.root / f"caches/{name}.json").write_text(
            json.dumps(
                {
                    "instanceId": name,
                    "driver": driver,
                    "enabled": True,
                    "installed": True,
                    "status": "ready",
                    "checkedAt": self.now.isoformat(),
                    "models": rows,
                    **changes,
                }
            )
        )

    def catalog(self) -> catalog.Catalog:
        return catalog.Catalog(now=self.now)

    def model(self, line: str = "sky-astra", *, trial: bool = False) -> str:
        result = self.catalog().resolve("north", line, "xhigh", trial=trial)
        return result["target"]["model"] if result["ok"] else result["code"]

    def knows(self, words: str = "", **found: str) -> None:
        self.keep(known(words, self.now.timestamp(), **found))

    def keep(self, line: Line, key: Any = LINE) -> None:
        def change(record: Record) -> Record:
            return replace(record, lines={**record.lines, key: line})

        line_versions.write(change)

    def say(self, word: str, target: str, by: str = "lead") -> version_trials.Said:
        return version_trials.say(
            self.catalog(), word, f"north/{target}", by=by, reason="it was asked for"
        )

    def refused(self, word: str, target: str, by: str = "lead") -> str:
        before = line_versions.load()
        with pytest.raises(HarnessError) as error:
            self.say(word, target, by)
        assert before == line_versions.load()
        return error.value.code.removeprefix("line_versions_")

    def gives(self) -> Answer:
        """What everybody gets, and why."""
        return state().answer(self.catalog().listed(*LINE))


def synced_well(*_: int) -> Row:
    return {"pages": 1, "error": None}


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    root = tmp_path / "t3"
    (root / "userdata").mkdir(parents=True)
    (root / "caches").mkdir()
    off = {key: {"driver": key, "enabled": False} for key in ("codex", "claudeAgent")}
    (root / "userdata/settings.json").write_text(json.dumps({"providerInstances": off}))
    monkeypatch.setenv("T3CODE_HOME", str(root))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    host = Host(root)
    monkeypatch.setattr(line_versions, "now", lambda: host.now)
    monkeypatch.setattr(catalog, "clock", lambda: host.now)
    monkeypatch.setattr(selection, "drain", synced_well)
    config = tmp_path / "config/agent-harness"
    config.mkdir(parents=True)
    kinds = json.dumps(list(roster_contract.KINDS))
    (config / "host.toml").write_text("[model_versions]\non = true\n")
    (config / "roster-facts.toml").write_text(f"""
[[preferences]]
kinds = {kinds}
lines = ["north/sky-astra"]
effort = "xhigh"
observed_at = 2026-12-22
review_by = 2027-01-20
""")
    host.lists(A)
    return host


@pytest.fixture
def tried(host: Host) -> Host:
    """A passed, and B is on trial."""
    host.lists(A, B)
    host.knows(a="passed", b="")
    return host


def cli(cap: Capture, *args: str, rc: int = 0) -> Row:
    status = harness_cli.main(["roster", *args[:1], "--json", *args[1:]])
    out, err = cap.readouterr()
    assert (status, err) == (rc, ""), out
    return json.loads(out)


def state(key: tuple[str, str] = LINE) -> Line:
    return line_versions.load().lines[key]


# --- which version everybody gets -------------------------------------------------------


def test_without_a_record_the_newest_listed_one_answers(host: Host) -> None:
    assert host.model() == A
    host.lists(A, B)
    assert host.model() == B and host.model(trial=True) == B
    assert not line_versions.store().parent.exists()


ANSWERS: list[tuple[dict[str, str], str, str, str, str]] = [
    # What a look found, what people said, what T3 lists, the answer, what is on trial.
    ({"a": "passed", "b": ""}, "", "ab", "a passed", "b"),
    ({"a": "passed", "b": "passed", "c": ""}, "", "abc", "b passed", "c"),
    ({"a": "passed", "b": "passed failed", "c": ""}, "", "abc", "a passed", "c"),
    ({"a": "passed failed", "b": ""}, "", "ab", "b untried", ""),
    # Another one that nobody tried is no better than the one that everybody has.
    ({"b": "", "c": ""}, "", "bc", "b untried", "c"),
    # Something has to answer, also if all of them failed.
    ({"a": "failed", "b": "failed"}, "", "ab", "b failed", ""),
    ({"a": "failed", "b": "failed"}, "back b", "ab", "a failed", ""),
    # A person's choice, also of one that failed, for as long as T3 lists it.
    ({"a": "passed", "b": ""}, "use b", "ab", "b chosen", ""),
    ({"a": "passed", "b": "failed"}, "use b", "ab", "b chosen", ""),
    ({"a": "passed", "b": "failed"}, "use b", "a", "a passed", ""),
    ({"a": "passed", "b": "", "c": ""}, "use a", "abc", "a chosen", "cb"),
    # A pin tries nothing newer, but only while its version answers.
    ({"a": "passed", "b": "", "c": ""}, "pin a", "abc", "a chosen", ""),
    ({"a": "passed", "b": "", "c": ""}, "pin b", "ac", "a passed", "c"),
    # What a person left is given to nobody.
    ({"a": "passed", "b": "passed"}, "back b", "ab", "a passed", ""),
    ({"a": "passed", "b": ""}, "back a", "a", "None left", ""),
    ({"a": "passed", "b": "passed"}, "use b, back b", "ab", "a passed", ""),
    ({"a": "passed", "b": "", "c": ""}, "back b", "abc", "a passed", "c"),
    # The choice before the last one does not come back with it.
    ({"a": "", "b": "passed", "c": ""}, "use a, use c, back c", "abc", "b passed", ""),
    ({"a": "", "b": "passed", "c": ""}, "use a, back c", "abc", "a chosen", ""),
    ({"a": "passed", "b": "passed"}, "use a, release a", "ab", "b passed", ""),
]


@pytest.mark.parametrize(("found", "words", "listed", "answer", "trial"), ANSWERS)
def test_the_answer(
    host: Host, found: dict[str, str], words: str, listed: str, answer: str, trial: str
) -> None:
    host.lists(*(NAMES[name] for name in listed))
    line, now = known(words, 1, **found), host.catalog().listed(*LINE)
    model, _, why = answer.partition(" ")
    assert line.answer(now) == (NAMES.get(model), why)
    assert line.tried(now) == (
        [NAMES[m] for m in trial] if "passed" not in trial else []
    )


def test_newer_means_one_thing(host: Host) -> None:
    """T3 moves the name without a date along, so it is newer than each build with one."""
    rolling, *builds = A, f"{A}-20261202", f"{A}-20261201"
    assert catalog.newest_first([*builds, rolling, B]) == [B, rolling, *builds]
    row = [B, rolling, *builds]
    for i, one in enumerate(row):
        assert [catalog.is_newer(one, other) for other in row] == [
            i < j for j in range(len(row))
        ]
    # A date without a year orders nothing, but the name without a date is newer all the same.
    odd = f"{A}-12-01"
    assert not catalog.is_newer(odd, builds[0]) and not catalog.is_newer(builds[0], odd)
    assert catalog.is_newer(rolling, odd) and not catalog.is_newer(odd, rolling)
    # So it is tried when T3 lists it beside a build that has passed.
    at = NOW.timestamp()
    passed = Fact(at, "trial", (("r", "finished"),))
    host.keep(
        Line({builds[0]: Version(place=1, passed=passed), rolling: Version(place=2)})
    )
    host.lists(builds[0], rolling)
    assert host.model() == builds[0] and host.model(trial=True) == rolling


def test_a_version_on_trial_that_lacks_the_effort_leaves_the_line_working(
    tried: Host, capsys: Capture
) -> None:
    deep = {"type": "select", "id": "effort", "options": [{"id": "deep"}]}
    tried.lists(A, {"slug": B, "capabilities": {"optionDescriptors": [deep]}})
    says = (
        f"{B} is on trial and does not offer the effort xhigh, so {A} does this work."
    )
    for kind in ("writer", "docs", "review"):
        advice = cli(capsys, "advise", "--kind", kind)
        assert advice["target"]["model"] == A, kind
        given = advice["candidates"][0]["warnings"]
        assert given == ([] if kind == "review" else [says])
    assert harness_cli.main(["roster", "advise", "--kind", "writer"]) == 0
    assert says in capsys.readouterr().out
    # Without an effort it can be tried.
    assert tried.catalog().resolve(*LINE, trial=True)["target"]["model"] == B


def test_a_newer_version_waits_and_the_small_work_gets_it(host: Host) -> None:
    host.knows(a="passed")
    host.lists(A, B)
    # Before anybody noticed it, it is already held.
    assert host.model() == A and host.model(trial=True) == A
    host.knows(a="passed", b="")
    assert host.model() == A and host.model(trial=True) == B
    result = host.catalog().resolve(*LINE, trial=True)
    assert result["matched_via"] == "trial"
    assert result["version"] == {
        "in_use": A,
        "why": "passed",
        "trial": B,
        "pinned": False,
    }
    host.knows(a="passed", b="passed")
    result = host.catalog().resolve(*LINE)
    assert (result["target"]["model"], result["matched_via"]) == (B, "passed")


def test_nothing_that_a_person_left_is_served_by_any_name(tried: Host) -> None:
    tried.say("back", B, "owner")
    assert tried.model() == A and tried.model(trial=True) == A
    tried.lists({"slug": B, "aliases": ["astra", "sky-1.2"], "isDefault": True})
    names = ("sky-astra", "default", "astra")
    results = [tried.catalog().resolve("north", name) for name in names]
    assert {r["code"] for r in results} == {"line_versions_all_left"}
    (hint,) = {r["hint"] for r in results}
    assert B in hint and "harness roster use north/VERSION --by WHO" in hint
    # Its exact name is no way past that, for nobody.
    for name in (B, "sky-1.2"):
        assert tried.model(name) == "version_id_not_line"
    assert tried.gives() == (None, "left")
    # Both ways out work while nothing is served.
    assert tried.refused("use", B) == tried.refused("allow", B) == "owner"
    assert tried.say("allow", B, "owner").line.left == {} and tried.model() == B
    tried.lists(A, B)
    tried.say("back", B, "owner")
    tried.lists(B)
    tried.say("use", B, "owner")
    assert tried.model() == B


def test_a_version_that_is_called_like_its_line(host: Host, capsys: Capture) -> None:
    """T3 can list a name without a number in a line that has numbers too."""
    host.lists(A, "sky-astra")
    host.knows(a="passed")
    # Asked for by that name, the line answers with what is used, and never by its name.
    assert host.model() == A
    for word in ("use", "pin", "back", "allow"):
        assert host.refused(word, "sky-astra", "owner") == "two_readings"
    # One that is alone in its line is no question.
    host.lists("sky-astra")
    host.say("use", "sky-astra")
    assert host.model() == "sky-astra"
    left = Word(1, "sky-astra", "back", "owner", "", "no")
    host.keep(replace(state(), words=(*state().words, left)))
    assert host.model() == "line_versions_all_left"
    # No kind of asking takes the name for permission to use that very version.
    for kind in ("review", "docs"):
        advice = cli(capsys, "advise", "--kind", kind, rc=1)
        assert advice["candidates"][0]["reason"] == "line_versions_all_left"
    with pytest.raises(HarnessError, match="line_versions_all_left"):
        host.catalog().current("north", "sky-astra")


def test_a_version_that_was_left_before_the_first_look(host: Host) -> None:
    host.lists(A, B, C)
    host.say("back", C)
    # That look has seen all of them, so the newest one that nobody left answers.
    assert host.model() == B and host.model(trial=True) == B


# --- what people say --------------------------------------------------------------------


def test_what_a_person_chose_stays(tried: Host) -> None:
    tried.say("use", B, "owner")
    # Nothing that a look finds takes it away.
    for found in ("", "failed", "passed failed"):
        tried.keep(replace(known(a="passed", b=found, c="passed"), words=state().words))
        tried.lists(A, B, C)
        assert tried.model() == B
    # While T3 does not list it another one answers. Then it does again.
    tried.lists(A)
    assert tried.model() == A
    tried.lists(A, B, C)
    assert tried.model() == B
    # Given back, the newest one that passed answers at once.
    assert tried.say("release", "sky-astra", "owner").model == B
    assert tried.model() == C


def test_the_same_decision_once_more_is_nothing_new(tried: Host) -> None:
    assert not tried.say("use", B).already
    said = tried.say("use", B)
    assert said.already and len(said.line.words) == len(state().words) == 1
    # By somebody else it is, and so is a pin of it.
    assert not tried.say("use", B, "owner").already
    assert not tried.say("pin", B, "owner").already
    # If it has failed meanwhile it is a new decision too. It takes nothing back.
    tried.now += timedelta(seconds=2)
    failed = known(at=tried.now.timestamp() - 1, a="passed", b="failed")
    tried.keep(replace(failed, words=state().words))
    assert not tried.say("pin", B, "owner").already
    assert state().versions[B].failed and tried.model() == B
    assert tried.say("pin", B, "owner").already


def test_what_the_owner_decided_only_the_owner_takes_back(tried: Host) -> None:
    tried.lists(A, B, C)
    tried.say("use", B, "owner")
    for word, name in (("use", C), ("pin", B), ("back", B), ("release", "sky-astra")):
        assert tried.refused(word, name) == "owner"
    # Another version is another matter.
    tried.say("back", C)
    tried.say("allow", C)
    tried.say("back", B, "owner")
    assert tried.refused("allow", B) == tried.refused("use", B) == "owner"
    # One word of the owner's is enough. That it was left stays on record.
    tried.say("use", B, "owner")
    assert tried.model() == B and [*state().left] == [B]
    tried.say("allow", B, "owner")
    assert tried.model() == B and state().left == {}


def test_the_owner_can_leave_what_the_lead_had_left(tried: Host) -> None:
    """From then on it is the owner's word, and nobody else takes it back."""
    tried.say("back", B)
    assert tried.refused("back", B) == "never_here"
    tried.say("back", B, "owner")
    assert tried.refused("allow", B) == tried.refused("back", B) == "owner"
    assert tried.refused("back", B, "owner") == "never_here"


def test_who_said_it_and_from_where_stands_beside_it(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--by` is the word of whoever runs the command. The thread is a record, no proof."""
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread:of-the-lead")
    tried.say("use", B, "owner")
    now, why = NOW.timestamp(), "it was asked for"
    assert state().words == (Word(now, B, "use", "owner", "thread:of-the-lead", why),)


def test_leaving_one(tried: Host) -> None:
    tried.lists(A, B, C)
    tried.say("use", C)
    assert tried.refused("back", "sky-9-astra") == "never_here"
    # Leaving one that is only on trial changes nothing else.
    tried.say("back", B, "owner")
    assert tried.gives() == (C, "chosen")
    tried.say("back", C)
    assert tried.gives() == (A, "passed")
    assert tried.refused("back", A) == "nothing_left"


def test_a_pin(tried: Host) -> None:
    tried.say("pin", A, "owner")
    assert tried.model() == A and tried.model(trial=True) == A
    result = tried.catalog().resolve("north", "sky-astra")
    assert result["matched_via"] == "chosen" and result["version"]["pinned"]
    tried.say("release", "sky-astra", "owner")
    assert tried.model() == A and tried.model(trial=True) == B
    assert tried.refused("release", "sky-astra") == "not_held"


def test_allow_begins_anew(tried: Host) -> None:
    assert tried.refused("allow", B) == tried.refused("allow", C) == "not_sent_back"
    tried.knows(a="failed", b="failed", c="")
    tried.now += timedelta(hours=1)
    tried.lists(A, B, C)
    tried.say("allow", A)
    now = tried.now.timestamp()
    # Also its place among those that nobody tried.
    assert state().versions[A] == Version(place=4, begun=now, forgiven=now)
    assert tried.gives() == (C, "untried")


def test_another_spelling_is_the_same_version(tried: Host) -> None:
    tried.say("back", B.upper())
    # T3 writes the name in another way. It was left all the same.
    tried.lists(A.upper(), B.upper())
    assert tried.model(trial=True) == A.upper()
    # A launch gets it as T3 writes it.
    assert tried.model() == A.upper()
    tried.say("allow", B.title())
    assert tried.model(trial=True) == B.upper()


def test_a_legacy_mark_does_not_take_a_version_away(
    host: Host, capsys: Capture
) -> None:
    """Codex marks the old version as soon as the new one appears."""
    host.knows(a="passed")
    host.lists({"slug": A, "isLegacy": True})
    assert host.model() == A
    inventory = cli(capsys)["providers"]
    line = next(p for p in inventory if p["providerInstanceId"] == "north")["lines"][0]
    assert line["target"]["model"] == A
    host.lists({"slug": A, "isLegacy": True}, B)
    host.knows(a="passed", b="")
    assert host.model() == A and host.model(trial=True) == B
    # A line that has no record keeps its old answer.
    host.lists({"slug": "old-1-star", "isLegacy": True}, A)
    assert host.model("old-star") == "line_legacy"


def test_every_way_to_ask_gets_the_same_version(tried: Host, capsys: Capture) -> None:
    tried.lists(A, {"slug": B, "aliases": ["astra"], "isDefault": True})
    for name in ("sky-astra", "astra", "default"):
        assert tried.model(name) == A
        assert tried.model(name, trial=True) == B
    exact = tried.catalog().resolve("north", B)
    assert exact["code"] == "version_id_not_line" and exact["current_model"] == A
    assert cli(capsys, "resolve", "north/sky-astra")["target"]["model"] == A
    listed = cli(capsys)["providers"]
    lines = next(p for p in listed if p["providerInstanceId"] == "north")["lines"]
    assert [x["target"]["model"] for x in lines] == [A]
    for kind in roster_contract.KINDS:
        result = cli(capsys, "advise", "--kind", kind)
        expected = B if kind in ("writer", "research", "docs", "probe") else A
        assert result["target"]["model"] == expected, kind
    assert harness_cli.main(["roster", "advise", "--kind", "docs"]) == 0
    assert f"on trial, {A} is in use" in capsys.readouterr().out


def test_which_kinds_take_part_is_a_setting(tried: Host, capsys: Capture) -> None:
    config = paths.resolve().config / "roster-facts.toml"
    text = config.read_text()
    config.write_text('[trial]\nkinds = ["docs"]\n' + text)
    assert cli(capsys, "advise", "--kind", "docs")["target"]["model"] == B
    assert cli(capsys, "advise", "--kind", "writer")["target"]["model"] == A
    for wrong in ('["review"]', '["hard_change"]', '["docs", "docs"]', '"docs"'):
        config.write_text(f"[trial]\nkinds = {wrong}\n" + text)
        result = cli(capsys, "advise", "--kind", "docs", rc=1)
        assert result["code"] == "roster_config_invalid"


def test_a_person_decides_while_the_list_cannot_be_read(tried: Host) -> None:
    tried.lists(A, B, C, status="error")
    tried.say("back", B, "owner")
    tried.say("allow", B, "owner")
    # The last list that could be read held both of them.
    tried.say("pin", B, "owner")
    tried.say("release", "sky-astra", "owner")
    # What only a list could tell says so.
    for word in ("use", "pin"):
        assert tried.refused(word, C, "owner") == "no_list"
    tried.say("back", A)
    assert state().answer(None) == (B, "untried")
    assert tried.refused("use", "sun-1-sol") == "unknown_line"


@pytest.mark.parametrize(
    ("target", "code"),
    [
        ("sky-9-astra", "not_listed"),
        ("", "unknown_line"),
        ("moon-1-luna", "unknown_line"),
    ],
)
def test_what_cannot_be_used(tried: Host, target: str, code: str) -> None:
    assert tried.refused("use", target) == code


@pytest.mark.parametrize("reason", ["", "  ", "two\nlines", "x" * 501])
def test_a_decision_has_a_reason_and_somebody_who_made_it(
    tried: Host, reason: str
) -> None:
    before = line_versions.load()
    for by, why, code in (("lead", reason, "reason"), ("somebody", "x", "by")):
        with pytest.raises(HarnessError, match=f"line_versions_{code}"):
            version_trials.say(tried.catalog(), "use", f"north/{B}", by=by, reason=why)
    assert line_versions.load() == before


def test_a_list_that_t3_renews_meanwhile_is_not_from_the_future(host: Host) -> None:
    """Each list is read when it is needed, which can be long after the command began."""
    snapshot = catalog.Catalog()
    host.now += timedelta(minutes=2)
    host.lists(A, B)
    assert snapshot.resolve(*LINE)["ok"]


def test_no_list_and_an_empty_one_are_two_things(tried: Host) -> None:
    tried.lists("moon-1-luna")
    listed = tried.catalog().listed(*LINE)
    assert listed is not None and listed.models == ()
    assert state().answer(listed) == (None, "left")
    assert tried.model() == "line_not_found"
    tried.lists(A, B, status="error")
    assert tried.catalog().listed(*LINE) is None
    assert state().answer(None) == (A, "passed")


# --- how it is kept ---------------------------------------------------------------------


def test_what_was_written_is_read_again_exactly(tried: Host) -> None:
    line = known("use b, back b, allow b, pin a", 1.5, a="passed", b="passed failed")
    odd = replace(line.versions[B], offered="old", forgiven=7.25, noted=9)
    line = replace(line, versions={**line.versions, B: odd})
    tried.keep(line, ("south", "sun-sol"))
    assert state(("south", "sun-sol")) == line
    assert state() == known(a="passed", b="", at=NOW.timestamp())
    for path in line_versions.store().parent.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600
    assert line_versions.store().parent.stat().st_mode & 0o777 == 0o700


def test_the_last_word_counts_whatever_the_clock_says(tried: Host) -> None:
    for days, model in ((-400, B), (800, A), (-600, B)):
        tried.now += timedelta(days=days)
        tried.lists(A, B)
        tried.say("use", model, "owner")
        assert tried.model() == model


def test_whoever_comes_second_decides_from_what_the_first_one_wrote(
    tried: Host,
) -> None:
    with closing(sqlite3.connect(line_versions.store(), isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(HarnessError, match="line_versions_busy"):
            line_versions.write(lambda _: pytest.fail("read too early"), wait=0)
        # A reader sees the state before it, and never the newest version instead.
        assert tried.model() == A and line_versions.load().broken == ""
        other.execute("ROLLBACK")
    tried.say("use", B)
    assert tried.model() == B


def _child(do: Callable[[], object]) -> int:
    """A process of its own that does this and ends."""
    if pid := os.fork():
        return pid
    try:
        do()
    except BaseException as exc:
        os.write(2, repr(exc).encode())
        os._exit(1)
    os._exit(0)


@pytest.mark.parametrize("new", [True, False])
def test_two_processes_lose_nothing_of_each_other(host: Host, new: bool) -> None:
    """Also when all of them make the first record at the same moment. Each decides from what
    the last one wrote: here each raises one number that they share."""
    if not new:
        host.knows(a="passed")
    start = time.time() + 0.2

    def count(record: Record, line: str, n: int) -> Record:
        lines = _with_word(record, line, n).lines
        shared = record.line(("north", "all")).versions.get("m", Version())
        after = Line({"m": replace(shared, place=shared.place + 1)})
        return replace(record, lines={**lines, ("north", "all"): after})

    def many(line: str) -> None:
        time.sleep(max(0, start - time.time()))
        for n in range(10):
            line_versions.write(lambda record: count(record, line, n), wait=20)

    children = [_child(lambda name=name: many(name)) for name in ("one", "two", "six")]
    assert [os.waitpid(pid, 0)[1] for pid in children] == [0, 0, 0]
    for line in ("one", "two", "six"):
        words = state(("north", line)).words
        assert [word.why for word in words] == [f"{line} {n}" for n in range(10)]
    assert state(("north", "all")).versions["m"].place == 30
    assert new or host.model() == A


def _with_word(record: Record, line: str, n: int) -> Record:
    key = ("north", line)
    word = Word(n, "m", "use", "lead", "", f"{line} {n}")
    known = record.line(key)
    line_now = replace(known, words=(*known.words, word))
    return replace(record, lines={**record.lines, key: line_now})


@pytest.mark.parametrize("new", [True, False])
def test_whoever_is_killed_leaves_all_of_it_or_nothing(
    host: Host, monkeypatch: pytest.MonkeyPatch, new: bool
) -> None:
    """At every single line that writes something, with the first record and a later one."""

    def nothing(_: int) -> None:
        """This is about a process that ends, not about a machine that loses its power."""

    monkeypatch.setattr(os, "fsync", nothing)
    writes = {"write", "_begin", "_put", "atomic_write", "write_all"}
    writes |= {"ensure_private_dir", "_create_parent"}
    if not new:
        host.knows(a="passed")
    folder = line_versions.store().parent
    before, kept = line_versions.load(), folder.with_name("kept")
    if folder.exists():
        shutil.copytree(folder, kept)
    ours = {line_versions.__file__, files.__file__}
    seen: set[bool] = set()
    last = ended = 0

    def ends_at(last: int) -> None:
        left = last

        def step(frame: Any, event: str, _: object) -> Any:
            nonlocal left
            if frame.f_code.co_filename not in ours:
                return None
            left -= event == "line" and frame.f_code.co_name in writes
            if not left:
                os.kill(os.getpid(), signal.SIGKILL)
            return step

        sys.settrace(step)
        line_versions.write(lambda record: _with_word(record, "one", 1))

    for last in range(1, 5000):
        pid = _child(lambda last=last: ends_at(last))
        ended = os.waitpid(pid, 0)[1]
        after = line_versions.load()
        assert not after.broken, last
        done = "one" in {line for _, line in after.lines}
        assert done or after == before, last
        seen.add(done)
        # The next one can write at once.
        line_versions.write(lambda record: _with_word(record, "two", 2))
        shutil.rmtree(folder)
        if kept.exists():
            shutil.copytree(kept, folder)
        if not ended:
            break
    assert seen == {True, False} and last > 20 and ended == 0


# --- the record cannot be read ----------------------------------------------------------


def _damaged(how: str) -> None:
    store = line_versions.store()
    if how == "empty":
        store.write_bytes(b"")
    elif how == "no database":
        store.write_bytes(b"{" * 5000)
    elif how == "short":
        store.write_bytes(store.read_bytes()[:9000])
    elif how == "a word less":
        # One byte in the head of its page, and SQLite gives one row less without a word.
        with closing(sqlite3.connect(store)) as db:
            root = "SELECT rootpage FROM sqlite_schema WHERE name='words'"
            page = db.execute(root).fetchone()[0]
        whole = bytearray(store.read_bytes())
        whole[(page - 1) * 4096 + 4] -= 1
        store.write_bytes(whole)
        with closing(sqlite3.connect(store)) as db:
            assert db.execute("SELECT * FROM words").fetchall() == []
    else:
        with closing(sqlite3.connect(store, isolation_level=None)) as db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute(how)
            db.execute("PRAGMA journal_mode=DELETE")


HARM = (
    "empty",
    "no database",
    "short",
    "a word less",
    "DROP TABLE words",
    "DELETE FROM began",
    "UPDATE began SET at=-1",
    "ALTER TABLE versions DROP COLUMN noted",
    "ALTER TABLE words DROP COLUMN thread",
    "UPDATE versions SET offered='perhaps'",
    "UPDATE versions SET place=-1",
    "UPDATE versions SET begun=1e300",
    "UPDATE versions SET passed_why='luck'",
    "UPDATE versions SET passed_at=NULL",
    "UPDATE versions SET passed_runs='{'",
    "UPDATE versions SET passed_runs='[1]' WHERE passed_at",
    """UPDATE versions SET passed_runs='["ab"]' WHERE passed_at""",
    """UPDATE versions SET passed_runs='[["a",1]]' WHERE passed_at""",
    "UPDATE words SET word='maybe'",
    "UPDATE words SET by='somebody'",
    "UPDATE words SET model=''",
)


@pytest.mark.parametrize("how", HARM)
def test_while_it_cannot_be_read_it_is_as_before_there_was_one_and_that_is_said(
    tried: Host, tmp_path: Path, capsys: Capture, how: str
) -> None:
    tried.say("back", B, "owner")
    with closing(sqlite3.connect(line_versions.store())) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for name in ("-wal", "-shm"):
        Path(f"{line_versions.store()}{name}").unlink(missing_ok=True)
    _damaged(how)
    # What the owner left is served, and whoever asks is told so.
    result = tried.catalog().resolve("north", "sky-astra", trial=True)
    assert result["target"]["model"] == B
    (warning,) = result["warnings"]
    assert "is damaged" in warning and "also one that the owner left" in warning
    assert tried.catalog().current("north", B) == B
    assert _brief(tmp_path) == [warning]
    assert cli(capsys, "versions")["notes"] == cli(capsys)["warnings"] == [warning]
    assert harness_cli.main(["roster"]) == 0
    assert f"Warning: {warning}" in capsys.readouterr().out
    # Nothing is written, and no new record is begun over the damaged one.
    with pytest.raises(HarnessError, match="line_versions_unreadable"):
        tried.say("back", B, "owner")
    # What it says to do works.
    folder = line_versions.store().parent
    assert f"To begin anew, move this folder away: {folder}." in warning
    folder.rename(folder.with_name("away"))
    assert line_versions.load() == Record() and tried.model() == B
    tried.say("back", B, "owner")
    assert tried.model() == A


def _brief(tmp_path: Path) -> list[str]:
    from harness_core import radar

    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    return [line for line in text.splitlines() if "odel version" in line]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read everything")
def test_one_that_only_cannot_be_opened_is_no_damaged_one(tried: Host) -> None:
    folder = line_versions.store().parent
    before = line_versions.load()
    folder.chmod(0)
    try:
        (note,) = line_versions.load().notes()
        # Nobody is told to put aside what may well be whole.
        assert "rights of its folder" in note and "move this folder" not in note
        with pytest.raises(HarnessError, match="line_versions_unreadable"):
            tried.say("back", B)
    finally:
        folder.chmod(0o700)
    assert line_versions.load() == before


def test_a_record_of_the_shape_before_is_neither_read_nor_touched(host: Host) -> None:
    """It was never switched on on any machine, so nothing is taken over from it."""
    older = line_versions.store().parent / "steps.sqlite3"
    older.parent.mkdir(parents=True)
    older.write_bytes(b"whatever it holds")
    host.lists(A, B)
    assert host.model() == B and line_versions.load() == Record()
    host.say("back", B)
    assert host.model() == A and older.read_bytes() == b"whatever it holds"


def test_many_lines_are_read_at_once(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"sky{i}-1-astra" for i in range(1000)]
    host.lists(*names)
    lines = {
        ("north", f"sky{i}-astra"): Line({name: Version(place=1)})
        for i, name in enumerate(names)
    }
    line_versions.write(lambda _: Record(lines))
    opened = files.open_sqlite
    asked: list[str] = []

    def traced(*args: Any, **more: Any) -> sqlite3.Connection:
        db = opened(*args, **more)
        db.set_trace_callback(asked.append)
        return db

    monkeypatch.setattr(files, "open_sqlite", traced)
    snapshot = host.catalog()
    for i in range(0, 1000, 50):
        found = snapshot.resolve("north", f"sky{i}-astra")
        assert found["matched_via"] == "untried"
    assert asked == [
        "BEGIN",
        "PRAGMA quick_check(1)",
        *(
            f"SELECT * FROM {name} ORDER BY 1"
            for name in ("began", "versions", "words")
        ),
    ]


# --- who asks by another way -------------------------------------------------------------


def test_a_review_goes_to_the_next_reviewer(tried: Host, tmp_path: Path) -> None:
    from harness_core import consult

    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / ".harness.toml").write_text("""
[review]
cross_provider_review = false
[[review.allowed_models]]
providerInstanceId = "north"
line = "sky-astra"
effort = "xhigh"
[[review.allowed_models]]
providerInstanceId = "south"
line = "sun-neon"
effort = "xhigh"
""")
    tried.lists("sun-4-neon", name="south")
    # Only the version that a person left is there. The review goes to the next one.
    tried.say("back", B)
    tried.lists(B)
    result = consult.pick_reviewer_target(
        workspace, author_provider="claude", lookup_author=False
    )
    assert result["target"]["model"] == "sun-4-neon"
    assert "north/sky-astra (line_versions_all_left)" in result["warning"]


def test_a_copied_model_follows_the_record_and_a_written_one_does_not(
    tried: Host,
) -> None:
    tried.lists(A, {"slug": B, "aliases": ["astra"], "isDefault": True})
    tried.say("back", B)

    def current(model: str) -> str:
        return tried.catalog().current("north", model)

    for name in (A, B, B.upper(), "astra", "default", "sky-astra"):
        assert current(name) == A, name
    # Nothing recorded or no T3: the name stays as it is.
    assert current("other-1-star") == "other-1-star"
    assert tried.catalog().current("nowhere", B) == B
    # T3's list cannot be read. The record still knows what is used.
    tried.lists(A, B, status="error")
    assert current(B) == A
    assert catalog.Catalog(home=tried.root / "none").current("north", B) == A
    # Only the version that a person left is there, or T3 lists nothing of the line. The
    # copied name may be the very one that was left, so it is never handed on.
    tried.lists(B)
    with pytest.raises(HarnessError, match="line_versions_all_left"):
        current(B)
    tried.lists("sun-1-sol")
    with pytest.raises(HarnessError, match="line_not_found"):
        current(B)
    # The record cannot be read. Then it is as before there was one.
    tried.lists(A, B)
    line_versions.store().write_bytes(b"{" * 5000)
    assert current(B) == B


@pytest.mark.parametrize("threads", [1, 3])
def test_a_team_launch_never_copies_a_model_that_was_left(
    tried: Host, monkeypatch: pytest.MonkeyPatch, threads: int
) -> None:
    """One thread or several at once. If the record cannot be read, that is said."""
    from harness_core.coordination import threads as launches

    def text(*_: Any) -> str:
        return "task"

    def target(*_: Any, **__: Any) -> Row:
        return {"options": {"a": 1}}

    monkeypatch.setattr(launches, "_prompt", text)
    monkeypatch.setattr(launches, "role_target", target)

    def launch() -> tuple[set[str], list[str]]:
        meta = {"model_options": "{}", "provider": None, "model": None}
        slots = [
            {"id": f"n{i}", "role": "writer", "effect": "x", "read_only": False}
            for i in range(threads)
        ]
        host = {"provider": "north", "model": B}
        store: Any = None
        request = launches._request  # pyright: ignore[reportPrivateUsage]
        _, call, warnings = request(store, meta, slots, host)
        given = [call["modelSelection"]] if threads == 1 else call["threads"]
        found = {(t.get("target") or t)["model"] for t in given}
        return found, warnings

    tried.say("back", B, "owner")
    assert launch() == ({A}, [])
    line_versions.store().write_bytes(b"{" * 5000)
    models, warnings = launch()
    assert models == {B} and "also one that the owner left" in warnings[0]
    line_versions.store().parent.rename(tried.root / "away")
    tried.say("back", B, "owner")
    tried.lists(B)
    with pytest.raises(HarnessError, match="team_model_refused"):
        launch()
