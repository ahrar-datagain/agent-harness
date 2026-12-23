"""One recorded version in use per line, in one store with one copy that no code reads."""

import json
import os
import shutil
import sqlite3
from contextlib import closing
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
    version_news,
    version_trials,
)
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Capture = pytest.CaptureFixture[str]
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
A, B, C = "sky-1.1-astra", "sky-1.2-astra", "sky-1.3-astra"
LINE = ("north", "sky-astra")


def due(step: str, model: str, before: str | None = None, key: Any = LINE) -> Row:
    """A step of the rule, with what is said of it later."""
    counts = {"finished_count": 1, "clean_count": 1, "returned_count": 0}
    facts = {"hours": 24.0, **counts, "served": True, "rule": ""}
    return line_versions.row(key, step, model, before, "rule", "due", facts)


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

    def rule(
        self, step: str, model: str, before: str | None = None, key: Any = LINE
    ) -> list[Row]:
        """A step that the rule found due."""
        return self.look(due(step, model, before, key)).steps

    def look(self, *due: Row) -> line_versions.Taken:
        """A look that finds these steps due, whatever it reads."""
        taken = line_versions.write(lambda _, __: due)
        assert taken.trouble == ""
        return taken

    def act(self, step: str, target: str, by: str = "lead") -> list[str]:
        """What a person decided, and the steps that it made."""
        taken = version_trials.act(
            self.catalog(), step, f"north/{target}", by=by, reason="it was asked for"
        )
        assert taken.trouble == "" and {s["by"] for s in taken.steps} <= {by}
        return [s["step"] for s in taken.steps]

    def refused(self, step: str, target: str, by: str = "lead") -> str:
        before = steps()
        with pytest.raises(HarnessError) as error:
            self.act(step, target, by)
        assert before == steps()
        shown = line_versions.works(
            line_versions.load(), self.catalog(), step, f"north/{target}", by
        )
        assert not shown
        return error.value.code.removeprefix("line_versions_")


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


def worked(model: str, run: str, key: tuple[str, str] = LINE) -> Row:
    """That a version is known to work here, as a look finds it."""
    return line_versions.row(
        key, "worked", "", "", "rule", "ran", {"worked": {model: run}}
    )


def state_of(record: line_versions.Record) -> line_versions.State:
    return record.lines[LINE]


@pytest.fixture
def tried(host: Host) -> Host:
    """A is in use, and B is on trial."""
    host.rule("start", A)
    host.lists(A, B)
    host.rule("seen", B, A)
    return host


def cli(cap: Capture, *args: str, rc: int = 0) -> Row:
    status = harness_cli.main(["roster", *args[:1], "--json", *args[1:]])
    out, err = cap.readouterr()
    assert (status, err) == (rc, ""), out
    return json.loads(out)


def steps() -> list[Row]:
    """Every row, also the silent ones that no reader takes."""
    if not line_versions.store().exists():
        return []
    with closing(files.open_sqlite(line_versions.store())) as db:
        found = db.execute("SELECT step FROM steps ORDER BY n")
        return [json.loads(text) for (text,) in found]


def state(key: tuple[str, str] = LINE) -> line_versions.State:
    return line_versions.load().lines[key]


def in_use() -> tuple[str, str, bool]:
    """What stands in the last row: the version, who put it there, and whether it is held."""
    found = state()
    return found.in_use, found.by, found.held


# --- which version is in effect -------------------------------------------------------


def test_without_a_record_the_newest_listed_one_answers(host: Host) -> None:
    assert host.model() == A
    host.lists(A, B)
    assert host.model() == B and host.model(trial=True) == B
    assert not line_versions.store().parent.exists()


def test_a_newer_version_waits_and_the_small_work_gets_it(host: Host) -> None:
    host.rule("start", A)
    host.lists(A, B)
    # Before anybody noticed it, it is already held.
    assert host.model() == A and host.model(trial=True) == A
    host.now += timedelta(hours=1)
    host.rule("seen", B, A)
    assert host.model() == A and host.model(trial=True) == B
    assert state().seen[B] == host.now.timestamp()
    host.rule("use", B, A)
    assert host.model() == B and in_use() == (B, "rule", False)
    # A still newer one is the only one that is tried.
    host.lists(A, B, C)
    assert host.model(trial=True) == B
    host.rule("seen", C, B)
    assert host.model() == B and host.model(trial=True) == C


def test_the_version_in_use_is_not_listed_any_more(tried: Host) -> None:
    tried.rule("use", B, A)
    tried.look(worked(A, "r1"))
    before = steps()
    tried.lists(A, C)
    # Everybody gets the older one that has worked, not the untried one. Nobody writes that.
    result = tried.catalog().resolve("north", "sky-astra", "xhigh")
    assert result["target"]["model"] == A and result["matched_via"] == "stand_in"
    assert result["warnings"] == [] and steps() == before
    # It comes back by itself.
    tried.lists(A, B, C)
    assert tried.model() == B and in_use()[0] == B
    # The one that worked is newer than another one that did.
    tried.lists("sky-1-astra", A)
    tried.look(worked("sky-1-astra", "r0"))
    assert tried.model() == A


def test_what_stands_in_stays_when_another_one_appears(tried: Host) -> None:
    """None that has worked is left. It is the one that was seen here first."""
    tried.lists(B, C)
    assert tried.model() == B
    tried.now += timedelta(hours=1)
    tried.rule("seen", C, B)
    # Also if it works meanwhile: that is what a trial is for.
    tried.look(worked(C, "r1"))
    assert tried.model() == B and tried.model(trial=True) == C
    tried.lists(C)
    assert tried.model() == C


def test_a_version_on_trial_that_has_worked_does_not_stand_in(tried: Host) -> None:
    """A trial has worked after its first run. Everybody would get it without one."""
    tried.rule("use", B, A)
    tried.look(worked(A, "r1"))
    tried.lists(A, B, C)
    tried.rule("seen", C, B)
    tried.look(worked(C, "r2"))
    tried.lists(A, C)
    assert tried.model() == A


def test_nothing_that_was_sent_back_is_served_by_any_name(tried: Host) -> None:
    tried.act("back", B, "owner")
    assert tried.model() == A and tried.model(trial=True) == A
    tried.lists({"slug": B, "aliases": ["astra", "sky-1.2"], "isDefault": True})
    names = ("sky-astra", "default", "astra")
    results = [tried.catalog().resolve("north", name) for name in names]
    assert {r["code"] for r in results} == {"line_versions_sent_back"}
    (hint,) = {r["hint"] for r in results}
    assert B in hint and "harness roster use north/VERSION --by WHO" in hint
    # Its exact name is no way past that, for nobody.
    for name in (B, "sky-1.2"):
        assert tried.model(name) == "version_id_not_line"
    assert state().served(tried.catalog().listed(*LINE)) is None
    # Both ways out work while nothing is served.
    assert tried.refused("use", B) == tried.refused("allow", B) == "owner"
    assert tried.act("allow", B, "owner") == ["allow"] and tried.model() == B
    tried.lists(A, B)
    tried.act("back", B, "owner")
    tried.lists(B)
    assert tried.act("use", B, "owner") == ["use"] and tried.model() == B


def test_a_version_that_is_called_like_its_line(host: Host, capsys: Capture) -> None:
    """T3 can list a name without a number in a line that has numbers too."""
    host.lists(A, "sky-astra")
    host.rule("start", A)
    # Asked for by that name, the line answers with what is in use, and never by its name.
    assert host.model() == A
    for step in ("use", "pin", "back", "allow"):
        assert host.refused(step, "sky-astra", "owner") == "two_readings"
    # One that is alone in its line is no question.
    host.lists("sky-astra")
    assert host.act("use", "sky-astra") == ["use"] and host.model() == "sky-astra"
    host.lists(A, "sky-astra")
    host.act("release", "sky-astra")
    left = {"failed": list[str]()}
    host.look(line_versions.row(LINE, "back", A, "sky-astra", "owner", "no", left))
    host.lists("sky-astra")
    assert host.model() == "line_versions_sent_back"
    # No kind of asking takes the name for permission to use that very version.
    for kind in ("review", "docs"):
        advice = cli(capsys, "advise", "--kind", kind, rc=1)
        assert advice["candidates"][0]["reason"] == "line_versions_sent_back"
    with pytest.raises(HarnessError, match="line_versions_sent_back"):
        host.catalog().current("north", "sky-astra")


def test_a_refusal_from_before_the_first_look_counts_too(host: Host) -> None:
    host.lists(A, B, C)
    assert host.act("back", C) == ["back"]
    assert host.model() == B and host.model(trial=True) == B
    assert in_use() == ("", "", False)
    host.rule("start", A)
    assert host.model() == A
    listed = host.catalog().listed(*LINE)
    assert listed and listed.newer_than(A, state().sent_back) == [B]


def test_what_a_person_chose_stays(tried: Host) -> None:
    assert tried.act("use", B, "owner") == ["use"]
    assert tried.model() == B
    # Nothing that the rule does takes it away, and it may not even write that.
    tried.lists(A, B, C)
    tried.rule("seen", C, B)
    tried.rule("ready", C, B)
    for step, model, before in (("use", C, B), ("back", A, B), ("start", C, None)):
        with pytest.raises(HarnessError, match="line_versions_owner"):
            tried.rule(step, model, before)
    assert tried.model() == B and tried.model(trial=True) == C
    # While T3 does not list it another one stands in. Then it applies again.
    tried.lists(A)
    assert tried.model() == A and in_use() == (B, "owner", True)
    tried.lists(A, B, C)
    assert tried.model() == B
    # The same decision again is nothing new. By somebody else it is.
    assert tried.act("use", B, "owner") == []
    assert tried.refused("use", B, "lead") == "owner"
    assert tried.act("release", "sky-astra", "owner") == ["release"]
    assert tried.model() == B and in_use() == (B, "owner", False)


def test_it_is_recorded_when_a_person_takes_over_what_the_rule_chose(
    tried: Host,
) -> None:
    tried.rule("use", B, A)
    assert tried.act("use", B) == ["use"]
    assert in_use() == (B, "lead", True) and tried.act("use", B) == []
    assert tried.act("use", B, "owner") == ["use"]


def test_what_the_owner_decided_only_the_owner_takes_back(tried: Host) -> None:
    tried.lists(A, B, C)
    tried.act("use", B, "owner")
    for step, name in (
        ("use", C),
        ("pin", B),
        ("back", B),
        ("release", "sky-astra"),
    ):
        assert tried.refused(step, name) == "owner"
    # Another version is another matter.
    assert tried.act("back", C) == ["back"]
    tried.act("allow", C)
    tried.act("back", B, "owner")
    assert tried.refused("allow", B) == "owner"
    assert tried.refused("use", B) == "owner"
    # One word of the owner's is enough.
    assert tried.act("use", B, "owner") == ["use"]
    assert tried.model() == B and state().sent_back == {}


def test_who_said_it_and_from_where_stands_beside_it(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--by` is the word of whoever runs the command. The thread is a record, no proof."""
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread:of-the-lead")
    tried.act("use", B, "owner")
    step, found = steps()[-1], state()
    assert (step["by"], step["thread"]) == ("owner", "thread:of-the-lead")
    assert (found.by, found.thread) == ("owner", "thread:of-the-lead")


def test_going_back_names_the_model(tried: Host) -> None:
    tried.lists(A, B, C)
    tried.act("use", A)
    tried.act("use", C)
    # Not what was chosen before it, but the newest older one that has worked.
    tried.look(worked(A, "r1"))
    assert tried.act("back", C) == ["back"]
    assert (steps()[-1]["model"], steps()[-1]["before"]) == (A, C)
    assert tried.model() == A and in_use() == (A, "lead", False)
    assert tried.refused("back", C) == "never_here"
    assert tried.refused("back", "sky-9-astra") == "never_here"
    # Leaving one that is only on trial changes nothing else.
    tried.act("back", B, "owner")
    assert in_use() == (A, "lead", False)
    assert tried.refused("back", A) == "nothing_left"


def test_a_pin(tried: Host) -> None:
    tried.act("pin", A, "owner")
    assert tried.model() == A and tried.model(trial=True) == A
    result = tried.catalog().resolve("north", "sky-astra")
    assert result["matched_via"] == "pinned" and result["version"]["pinned"]
    # Ending it never jumps, and the day of the newer one begins only then.
    tried.now += timedelta(days=3)
    tried.act("release", "sky-astra", "owner")
    assert tried.model() == A and B not in state().seen
    assert tried.refused("release", "sky-astra") == "not_held"


def test_what_is_in_use_can_be_counted_anew(tried: Host) -> None:
    tried.act("use", B, "owner")
    tried.look(worked(B, "r1"))
    tried.now += timedelta(hours=1)
    assert tried.act("allow", B) == ["allow"]
    assert tried.model() == B and in_use() == (B, "owner", True)
    assert state().allowed[B] == state().seen[B] == tried.now.timestamp()
    assert state().worked == {}
    tried.lists(A, B, C)
    assert tried.refused("allow", C) == "not_sent_back"


def test_another_spelling_is_the_same_version(tried: Host) -> None:
    tried.act("back", B.upper())
    # T3 writes the name in another way. It was sent back all the same.
    tried.lists(A.upper(), B.upper())
    assert tried.model(trial=True) == A.upper()
    # A launch gets it as T3 writes it.
    assert tried.model() == A.upper()
    assert tried.act("allow", B.title()) == ["allow"]
    assert tried.model(trial=True) == B.upper()


def test_a_legacy_mark_does_not_take_a_version_away(
    host: Host, capsys: Capture
) -> None:
    """Codex marks the old version as soon as the new one appears."""
    host.rule("start", A)
    host.lists({"slug": A, "isLegacy": True})
    assert host.model() == A
    inventory = cli(capsys)["providers"]
    line = next(p for p in inventory if p["providerInstanceId"] == "north")["lines"][0]
    assert line["target"]["model"] == A
    host.lists({"slug": A, "isLegacy": True}, B)
    host.rule("seen", B, A)
    assert host.model() == A and host.model(trial=True) == B
    # A line that was never in use keeps its old answer.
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


# --- what a person can do when T3's list cannot be read or is another one ----------------


def test_a_person_decides_while_the_list_cannot_be_read(tried: Host) -> None:
    tried.lists(A, B, C, status="error")
    assert tried.act("back", B, "owner") == ["back"]
    assert tried.act("allow", B, "owner") == ["allow"]
    assert tried.act("pin", A, "owner") == ["pin"]
    assert tried.act("release", "sky-astra", "owner") == ["release"]
    # What needs the list says so, and is never offered.
    for step, name in (("use", B), ("pin", B), ("back", A)):
        assert tried.refused(step, name, "owner") == "no_list"
    # What is known to work is on record, so it can be gone back to.
    tried.rule("use", B, A)
    tried.look(worked(A, "r1"))
    assert tried.act("back", B) == ["back"] and in_use()[0] == A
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
    before = steps()
    with pytest.raises(HarnessError, match="line_versions_reason"):
        version_trials.act(
            tried.catalog(), "use", f"north/{B}", by="lead", reason=reason
        )
    with pytest.raises(HarnessError, match="line_versions_by"):
        version_trials.act(
            tried.catalog(), "use", f"north/{B}", by="somebody", reason="x"
        )
    assert steps() == before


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
    assert state().served(listed) is None and tried.model() == "line_not_found"
    tried.lists(A, B, status="error")
    assert tried.catalog().listed(*LINE) is None
    assert state().served(None) == A


# --- one store, one transaction for each step ------------------------------------------


def test_every_row_holds_the_whole_line(tried: Host) -> None:
    """So nobody works anything out from older rows."""
    tried.act("back", B, "owner")
    with closing(sqlite3.connect(line_versions.store())) as db:
        db.execute("DELETE FROM steps WHERE n<(SELECT max(n) FROM steps)")
        db.commit()
    assert tried.model() == A and state().sent_back == {B: "owner"}
    assert [s["n"] for s in steps()] == [3]
    # A field that only a newer harness knows does no harm.
    with closing(sqlite3.connect(line_versions.store())) as db:
        (text,) = db.execute("SELECT step FROM steps").fetchone()
        text = text.replace('"in_use"', '"moon": 1, "in_use"')
        db.execute("UPDATE steps SET step=?", (text,))
        db.commit()
    assert tried.model() == A


def test_the_last_row_counts_whatever_the_clock_says(tried: Host) -> None:
    for days, model in ((-400, B), (800, A), (-600, B)):
        tried.now += timedelta(days=days)
        tried.lists(A, B)
        tried.act("use", model, "owner")
        assert tried.model() == model


@pytest.mark.parametrize("wins", ["owner", "rule"])
def test_two_sessions_at_the_same_moment(
    tried: Host, monkeypatch: pytest.MonkeyPatch, wins: str
) -> None:
    """The rule has read A. Then the owner pins A, or another look has done the same."""
    from contextlib import nullcontext

    from harness_core import selection, version_trials

    looked: list[int] = []

    def look(record: line_versions.Record, snapshot: catalog.Catalog, *_: Any) -> Any:
        found = version_trials.Look(
            snapshot, record, record, version_trials.Plan({LINE}, 24)
        )
        if state_of(record).in_use == A and not state_of(record).held:
            found.due = [due("use", B, A)]
        if not looked:
            looked.append(1)
            if wins == "owner":
                tried.act("pin", A, "owner")
            else:
                tried.rule("use", B, A)
        return found

    monkeypatch.setattr(version_trials, "_look", look)

    def nobody(**_: Any) -> Any:
        return nullcontext()

    monkeypatch.setattr(selection, "store", nobody)
    assert version_trials.advance(tried.catalog()).steps == [] and looked
    assert in_use() == ((A, "owner", True) if wins == "owner" else (B, "rule", False))
    assert [s["n"] for s in steps()] == [1, 2, 3]


def test_the_last_row_is_read_inside_the_transaction(tried: Host) -> None:
    """Whoever comes second waits, and then decides from what the first one wrote."""
    with closing(sqlite3.connect(line_versions.store(), isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(HarnessError, match="line_versions_busy"):
            line_versions.write(lambda _, __: pytest.fail("read too early"), wait=0)
        # A reader sees the state before it, and never the newest version instead.
        assert tried.model() == A and line_versions.load().broken == ""
        other.execute("ROLLBACK")
    tried.act("use", B)
    assert tried.model() == B


def test_a_refused_step_leaves_nothing_of_the_others(tried: Host) -> None:
    tried.act("pin", A, "owner")
    before = steps()
    seen = line_versions.row(LINE, "seen", C, A, "rule", "newer_listed")
    use = due("use", C, A)
    with pytest.raises(HarnessError, match="line_versions_owner"):
        tried.look(seen, use)
    assert steps() == before


# --- the copy --------------------------------------------------------------------------


def test_after_each_step_there_is_one_whole_copy(tried: Host) -> None:
    for step, model in (("use", B), ("back", B), ("allow", B)):
        tried.act(step, model)
        with closing(sqlite3.connect(line_versions.copy())) as db:
            rows = [
                json.loads(text)
                for (text,) in db.execute("SELECT step FROM steps ORDER BY n")
            ]
        assert rows == steps()
    folder = line_versions.copy().parent
    assert [f.name for f in folder.glob("model-versions*.sqlite3*")] == [
        "model-versions-copy.sqlite3"
    ]
    for path in (line_versions.store(), line_versions.copy()):
        assert path.stat().st_mode & 0o777 == 0o600
    assert line_versions.store().parent.stat().st_mode & 0o777 == 0o700


def test_a_copy_that_cannot_be_written(
    tried: Host, monkeypatch: pytest.MonkeyPatch, capsys: Capture
) -> None:
    """The step counts all the same, that is said, and the next step tries again."""
    write = files.atomic_write

    def full(*_: Any, **__: Any) -> None:
        raise HarnessError("file_io_error")

    kept = line_versions.copy().read_bytes()
    monkeypatch.setattr(files, "atomic_write", full)
    made = cli(capsys, "back", f"north/{B}", "--by", "owner", "--reason", "no", rc=1)
    assert [s["step"] for s in made["steps"]] == ["back"]
    assert "The step counts" in made["trouble"] and "file_io_error" in made["trouble"]
    assert state().sent_back == {B: "owner"}
    assert line_versions.copy().read_bytes() == kept
    monkeypatch.setattr(files, "atomic_write", write)
    tried.act("allow", B, "owner")
    assert line_versions.copy().read_bytes() != kept


def test_a_python_that_cannot_copy_a_store_loses_no_step(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python has `serialize` only if its SQLite was built with it."""
    opened = files.open_sqlite

    class Without:
        def __init__(self, db: sqlite3.Connection):
            self.db = db

        def __getattr__(self, name: str) -> Any:
            if name == "serialize":
                raise AttributeError(name)
            return getattr(self.db, name)

    def without(*args: Any, **more: Any) -> Any:
        return Without(opened(*args, **more))

    monkeypatch.setattr(files, "open_sqlite", without)
    taken = version_trials.act(
        tried.catalog(), "back", f"north/{B}", by="owner", reason="no"
    )
    assert [s["step"] for s in taken.steps] == ["back"]
    assert "The step counts" in taken.trouble and "AttributeError" in taken.trouble
    assert state().sent_back == {B: "owner"}


def _with_an_old_long_step(host: Host) -> None:
    much = line_versions.row(LINE, "seen", B, A, "rule", "x", {"y": "y" * 20000})
    host.look(much, line_versions.row(LINE, "seen", B, A, "rule", "x"))


def _old_page_damaged(whole: bytes) -> bytes:
    """A page with nothing but the text of an older step, which nobody reads any more."""
    page = whole.index(b"y" * 4000) // 4096 * 4096
    return whole[:page] + b"\xff" * 4 + whole[page + 4 :]


def test_no_copy_of_a_store_with_a_damaged_page_takes_the_place_of_a_whole_one(
    tried: Host,
) -> None:
    _with_an_old_long_step(tried)
    with closing(sqlite3.connect(line_versions.store())) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    whole = _old_page_damaged(line_versions.store().read_bytes())
    line_versions.store().write_bytes(whole)
    assert tried.model() == A and line_versions.load().broken == ""
    kept = line_versions.copy().read_bytes()
    taken = line_versions.write(
        lambda _, __: [line_versions.row(LINE, "seen", C, A, "rule", "newer_listed")]
    )
    assert "The step counts" in taken.trouble
    assert line_versions.copy().read_bytes() == kept


# --- the store cannot be read ----------------------------------------------------------


def _damaged(how: str) -> None:
    store = line_versions.store()
    if how == "gone":
        store.unlink()
    elif how == "folder":
        shutil.rmtree(store.parent)
    elif how == "empty":
        store.write_bytes(b"")
    elif how == "no database":
        store.write_bytes(b"{" * 5000)
    else:
        what, _, value = how.partition("=")
        with closing(sqlite3.connect(store)) as db:
            row = json.loads(db.execute("SELECT step FROM steps").fetchall()[-1][0])
            where = row["after"] if what in row["after"] else row
            if value:
                where[what] = json.loads(value)
            else:
                del where[what]
            db.execute(
                "UPDATE steps SET step=? WHERE n=(SELECT max(n) FROM steps)",
                (value if what == "all" else json.dumps(row),),
            )
            db.commit()


HARM = (
    "gone",
    "folder",
    "empty",
    "no database",
    'all="{"',
    "all=[]",
    "after=1",
    "sent_back=null",
    "sent_back",
    'sent_back={"sky-1.2-astra": "nobody"}',
    'seen={"sky-1.2-astra": "x"}',
    "in_use=null",
    "facts=null",
    'at="now"',
)


@pytest.mark.parametrize("how", HARM)
def test_while_it_cannot_be_read_it_is_as_before_there_was_one_and_that_is_said(
    tried: Host, tmp_path: Path, capsys: Capture, how: str
) -> None:
    tried.act("back", B, "owner")
    before = steps()
    _log_away()
    _damaged(how)
    # What the owner sent back is served, and whoever asks is told so.
    result = tried.catalog().resolve("north", "sky-astra", trial=True)
    assert result["target"]["model"] == B
    (warning,) = result["warnings"]
    assert "also one that the owner sent back" in warning
    assert tried.catalog().current("north", B) == B
    assert _brief(tmp_path) == [warning]
    assert cli(capsys, "versions")["notes"] == cli(capsys)["warnings"] == [warning]
    assert harness_cli.main(["roster"]) == 0
    assert f"Warning: {warning}" in capsys.readouterr().out
    # Nothing is written, and no new record is begun beside the lost one.
    with pytest.raises(HarnessError, match="line_versions_unreadable"):
        tried.act("back", B, "owner")
    # The command in it puts the copy in place, and keeps what was there.
    assert warning.endswith("To go on with the last copy: harness roster restore.")
    there = line_versions.store().parent.exists()
    result = cli(capsys, "restore")
    assert result["change"] == 3 and bool(result["kept"]) == there
    assert not there or Path(result["kept"]).is_dir()
    assert steps() == before
    assert tried.model() == A and state().sent_back == {B: "owner"}
    assert tried.catalog().resolve("north", "sky-astra")["warnings"] == []
    tried.act("allow", B, "owner")


SAID = {
    "use": ("hours", "finished_count", "clean_count", "returned_count"),
    "ready": ("hours", "finished_count", "clean_count", "returned_count"),
    "back": ("served", "rule"),
    "left": ("failed",),
    "noted": ("noted",),
}


@pytest.mark.parametrize("step", SAID)
def test_a_step_without_what_is_said_of_it_is_damage(
    tried: Host, tmp_path: Path, step: str
) -> None:
    """Whoever tells of it would end with an error, or say something that is not true."""
    tried.act("use", A, "owner") if step == "ready" else None
    if step == "noted":
        (used,) = tried.rule("use", B, A)
        version_news.note(version_trials.view(tried.catalog()), [used["id"]])
    elif step == "left":
        tried.act("back", B, "owner")
    else:
        tried.rule(step, *((A, B) if step == "back" else (B, A)))
    at = steps()[-1]["n"]
    tried.rule("seen", C, A)
    assert line_versions.load().broken == ""
    for name in SAID[step]:
        with closing(sqlite3.connect(line_versions.store())) as db:
            where = "WHERE n=?"
            (kept,) = db.execute(f"SELECT step FROM steps {where}", (at,)).fetchone()
            row = json.loads(kept)
            wrong: list[Row] = [{name: None}, {name: {}}, {}]
            for facts in wrong:
                rest = {k: v for k, v in row["facts"].items() if k != name}
                row["facts"] = rest | facts
                db.execute(f"UPDATE steps SET step=? {where}", (json.dumps(row), at))
                db.commit()
                assert (
                    line_versions.load().broken
                    == "is damaged (a step has another form)"
                )
            db.execute(f"UPDATE steps SET step=? {where}", (kept, at))
            db.commit()


@pytest.mark.parametrize("step", ["use", "ready", "back"])
def test_a_step_that_would_be_damage_is_not_written(tried: Host, step: str) -> None:
    """Else the rule itself would make the record one that nobody can read."""
    for name in SAID[step]:
        wrong = due(step, *((A, B) if step == "back" else (B, A)))
        del wrong["facts"][name]
        before = steps()
        with pytest.raises(HarnessError, match="line_versions_wrong_step"):
            tried.look(wrong)
        assert steps() == before and line_versions.load().broken == ""


def _log_away() -> None:
    for name in ("steps.sqlite3-wal", "steps.sqlite3-shm"):
        (line_versions.store().parent / name).unlink(missing_ok=True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read everything")
def test_one_that_can_be_read_again_is_never_replaced(
    tried: Host, monkeypatch: pytest.MonkeyPatch, capsys: Capture
) -> None:
    """The owner sends B back, the copy fails, and for a moment nobody can open the store.

    Whoever was told to restore does it later. The copy does not know what the owner said."""
    full = HarnessError("file_no_space")

    def no_room(*_: Any, **__: Any) -> None:
        raise full

    with monkeypatch.context() as patch:
        patch.setattr(files, "atomic_write", no_room)
        assert (
            "The step counts"
            in version_trials.act(
                tried.catalog(), "back", f"north/{B}", by="owner", reason="no"
            ).trouble
        )
    before = steps()
    line_versions.store().parent.chmod(0)
    try:
        (note,) = line_versions.load().notes()
        # Nobody is told to replace what only cannot be opened.
        assert "rights of its folder" in note and "restore" not in note
        assert cli(capsys, "restore", rc=1)["error"] == "line_versions_closed"
    finally:
        line_versions.store().parent.chmod(0o700)
    assert cli(capsys, "restore", rc=1)["error"] == "line_versions_sound"
    assert steps() == before and state().sent_back == {B: "owner"}
    folder = line_versions.store().parent
    assert [f.name for f in folder.parent.glob("model-versions*")] == [folder.name]


@pytest.mark.parametrize(
    "copy", ["none", "no database", "short", "page", "old page", "form"]
)
def test_a_copy_that_is_damaged_too_goes_nowhere(
    tried: Host, capsys: Capture, copy: str
) -> None:
    _with_an_old_long_step(tried)
    path = line_versions.copy()
    whole = path.read_bytes()
    if copy == "none":
        path.unlink()
    elif copy == "no database":
        path.write_bytes(b"x" * 5000)
    elif copy == "short":
        path.write_bytes(whole[:5000])
    elif copy == "form":
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE steps SET step=json_remove(step,'$.after.sent_back')")
            db.commit()
    elif copy == "old page":
        path.write_bytes(_old_page_damaged(whole))
    else:
        path.write_bytes(whole[:4096] + b"\xff" * 200 + whole[4296:])
    line_versions.store().write_bytes(b"{" * 5000)
    found = cli(capsys, "restore", rc=1)
    assert found["error"] == "line_versions_no_copy" and "begin anew" in found["hint"]
    assert line_versions.store().read_bytes() == b"{" * 5000


def _brief(tmp_path: Path) -> list[str]:
    from harness_core import radar

    text, _ = radar.build_brief(paths.resolve(), tmp_path, shm_root=tmp_path / "no")
    return [line for line in text.splitlines() if "odel version" in line]


def test_without_a_copy_the_way_out_is_to_begin_anew(tried: Host) -> None:
    line_versions.copy().unlink()
    line_versions.store().write_bytes(b"{" * 5000)
    (note,) = line_versions.load().notes()
    folder = line_versions.store().parent
    assert note.endswith(
        f"There is no copy. To begin anew, move this folder away: {folder}."
    )
    folder.rename(folder.with_name("away"))
    assert line_versions.load().notes() == [] and tried.model() == B
    tried.rule("start", A)
    assert tried.model() == A


def test_a_look_without_a_step_begins_no_record(host: Host) -> None:
    """The first look found one due, and under the lock there is none any more."""
    taken = line_versions.write(lambda _, __: [])
    assert taken.steps == [] and taken.trouble == ""
    assert not line_versions.copy().exists()
    assert line_versions.load() == line_versions.Record()
    host.rule("start", A)
    assert host.model() == A
    # A table without a row is what is left of a record, if there was one.
    with closing(sqlite3.connect(line_versions.store())) as db:
        db.execute("DELETE FROM steps")
        db.commit()
    assert line_versions.load().broken == "is empty"
    line_versions.copy().unlink()
    assert line_versions.load().broken == ""


def test_the_same_command_once_more_makes_the_copy_that_failed(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session was ended between the step and its copy."""

    def ended(*_: Any) -> str:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(line_versions, "_copied", ended)
        with pytest.raises(KeyboardInterrupt):
            tried.act("pin", A, "owner")
    kept = line_versions.copy().read_bytes()
    assert in_use() == (A, "owner", True)
    assert tried.act("pin", A, "owner") == []
    assert line_versions.copy().read_bytes() != kept


def test_many_lines_cost_two_statements(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"sky{i}-1-astra" for i in range(1000)]
    host.lists(*names)
    host.look(
        *(
            line_versions.row(
                ("north", f"sky{i}-astra"), "start", name, None, "rule", "x"
            )
            for i, name in enumerate(names)
        )
    )
    opened = files.open_sqlite
    asked: list[str] = []

    def traced(*args: Any, **more: Any) -> sqlite3.Connection:
        db = opened(*args, **more)
        db.set_trace_callback(asked.append)
        return db

    monkeypatch.setattr(files, "open_sqlite", traced)
    snapshot = host.catalog()
    for i in range(0, 1000, 50):
        assert snapshot.resolve("north", f"sky{i}-astra")["matched_via"] == "in_use"
    assert len([text for text in asked if "FROM steps" in text]) == 2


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

    def pick() -> Row:
        return consult.pick_reviewer_target(
            workspace, author_provider="claude", lookup_author=False
        )

    # Only the version that was sent back is left. The review goes to the next one.
    tried.act("back", B)
    tried.lists(B)
    result = pick()
    assert result["target"]["model"] == "sun-4-neon"
    assert "north/sky-astra (line_versions_sent_back)" in result["warning"]


def test_a_copied_model_follows_the_record_and_a_written_one_does_not(
    tried: Host,
) -> None:
    tried.lists(A, {"slug": B, "aliases": ["astra"], "isDefault": True})
    tried.act("back", B)

    def current(model: str) -> str:
        return tried.catalog().current("north", model)

    for name in (A, B, B.upper(), "astra", "default", "sky-astra"):
        assert current(name) == A, name
    # Nothing recorded or no T3: the name stays as it is.
    assert current("other-1-star") == "other-1-star"
    assert tried.catalog().current("nowhere", B) == B
    # T3's list cannot be read. The record still knows what is in use.
    tried.lists(A, B, status="error")
    assert current(B) == A
    assert catalog.Catalog(home=tried.root / "none").current("north", B) == A
    # Only the version that was sent back is left, or T3 lists nothing of the line. The
    # copied name may be the very one that was sent back, so it is never handed on.
    tried.lists(B)
    with pytest.raises(HarnessError, match="line_versions_sent_back"):
        current(B)
    tried.lists("sun-1-sol")
    with pytest.raises(HarnessError, match="line_not_found"):
        current(B)
    # The record cannot be read. Then it is as before there was one.
    tried.lists(A, B)
    line_versions.store().write_bytes(b"{" * 5000)
    assert current(B) == B


def test_a_team_launch_is_told_that_the_copied_model_may_be_one_that_was_left(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.coordination import threads

    def text(*_: Any) -> str:
        return "task"

    def target(*_: Any, **__: Any) -> Row:
        return {"options": {"a": 1}}

    monkeypatch.setattr(threads, "_prompt", text)
    monkeypatch.setattr(threads, "role_target", target)

    def launch() -> tuple[str, list[str]]:
        meta = {"model_options": "{}", "provider": None, "model": None}
        slot = {"id": "one", "role": "writer", "effect": "x", "read_only": False}
        host = {"provider": "north", "model": B}
        store: Any = None
        request = threads._request  # pyright: ignore[reportPrivateUsage]
        _, call, warnings = request(store, meta, [slot], host)
        return call["modelSelection"]["model"], warnings

    tried.act("back", B, "owner")
    assert launch() == (A, [])
    line_versions.store().write_bytes(b"{" * 5000)
    model, warnings = launch()
    assert model == B and "also one that the owner sent back" in warnings[0]
