"""One recorded version in use per line, in two files that everybody reads together."""

import json
import os
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import catalog, files, line_versions, paths, roster_contract
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Capture = pytest.CaptureFixture[str]
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
A, B, C = "sky-1.1-astra", "sky-1.2-astra", "sky-1.3-astra"
LINE = ("north", "sky-astra")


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
        return self.look(
            line_versions.row(key, step, model, before, "rule", "due")
        ).steps

    def look(self, *due: Row) -> line_versions.Taken:
        """A look that finds these steps due, whatever it reads."""

        def decide(_: object, __: object) -> list[Row]:
            return list(due)

        return line_versions.follow(self.catalog(), decide)

    def act(self, step: str, target: str, by: str = "lead") -> list[str]:
        """What a person decided, and the steps of theirs that it made."""
        taken = line_versions.act(
            self.catalog(), step, f"north/{target}", by=by, reason="it was asked for"
        )
        assert taken.short == []
        return [s["step"] for s in taken.steps if s["by"] == by]

    def refused(self, step: str, target: str, by: str = "lead") -> str:
        before = [f.read_bytes() for f in line_versions.places() if f.exists()]
        with pytest.raises(HarnessError) as error:
            self.act(step, target, by)
        assert before == [f.read_bytes() for f in line_versions.places() if f.exists()]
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
    return line_versions.load().steps


def state(key: tuple[str, str] = LINE) -> line_versions.State:
    return line_versions.load().lines[key]


def saved() -> list[bytes]:
    return [path.read_bytes() for path in line_versions.places()]


def write(path: Path, rows: Sequence[Row]) -> None:
    path.write_text(json.dumps({"steps": list(rows)}))


# --- which version is in effect -------------------------------------------------------


def test_without_a_record_the_newest_listed_one_answers(host: Host) -> None:
    assert host.model() == A
    host.lists(A, B)
    assert host.model() == B and host.model(trial=True) == B
    assert not any(path.exists() for path in line_versions.places())


def test_a_newer_version_waits_and_the_small_work_gets_it(host: Host) -> None:
    host.rule("start", A)
    host.lists(A, B)
    # Before anybody noticed it, it is already held.
    assert host.model() == A and host.model(trial=True) == A
    host.now += timedelta(hours=1)
    host.rule("seen", B, A)
    assert host.model() == A and host.model(trial=True) == B
    assert state().known[B] == host.now.timestamp()
    host.rule("use", B, A)
    assert host.model() == B and state().earlier == (A,)
    # A still newer one is the only one that is tried.
    host.lists(A, B, C)
    assert host.model(trial=True) == B
    host.rule("seen", C, B)
    assert host.model() == B and host.model(trial=True) == C


def test_the_version_in_use_is_not_listed_any_more(tried: Host) -> None:
    tried.rule("use", B, A)
    tried.lists(A, C)
    # Everybody gets the one before, also before a step says so. Not the untried one.
    result = tried.catalog().resolve("north", "sky-astra", "xhigh")
    assert result["target"]["model"] == A and result["matched_via"] == "stand_in"
    assert f"{B} is no longer listed. {A} is used instead." in result["warnings"]
    tried.rule("stand_in", A, B)
    assert tried.model() == A and state().chosen == state().used
    assert (used := state().used) and used.model == B
    # It comes back by itself.
    tried.lists(A, B, C)
    assert tried.model() == B
    # None that was in use here is left, so another one is taken.
    tried.lists(C)
    assert tried.model() == C


def test_nothing_that_was_sent_back_is_served_by_itself(tried: Host) -> None:
    tried.act("back", B)
    assert tried.model() == A and tried.model(trial=True) == A
    aliases = {"slug": B, "aliases": ["astra", "sky-1.2"], "isDefault": True}
    tried.lists(aliases)
    names = ("sky-astra", "default", "astra")
    results = [tried.catalog().resolve("north", name) for name in names]
    assert {r["code"] for r in results} == {"line_versions_sent_back"}
    (hint,) = {r["hint"] for r in results}
    # Not to the rule either, when it finds that nothing else is left.
    assert state().current(tried.catalog().listed(*LINE)) is None
    # One named by hand works, and so does the command that lets it be used again.
    assert f"harness roster resolve north/{B}" in hint
    assert tried.model(B) == B
    assert f"harness roster allow north/{B} --by lead" in hint
    assert tried.act("allow", B) == ["allow"]
    assert tried.model() == B
    # Who said it decides who can take it back, and the command says so.
    tried.lists(A, B)
    tried.act("back", B, "owner")
    tried.lists(B)
    hint = tried.catalog().resolve("north", "sky-astra")["hint"]
    assert f"harness roster allow north/{B} --by owner" in hint


def test_a_refusal_from_before_the_first_look_counts_too(host: Host) -> None:
    host.lists(A, B, C)
    assert host.act("back", C) == ["back"]
    assert host.model() == B and host.model(trial=True) == B
    host.rule("start", A)
    assert host.model() == A
    listed = host.catalog().listed(*LINE)
    assert listed and state().newer(listed) == B


def test_what_a_person_chose_stays(tried: Host) -> None:
    assert tried.act("use", B, "owner") == ["use"]
    assert tried.model() == B
    # Nothing that the rule does takes it away.
    tried.lists(A, B, C)
    tried.rule("seen", C, B)
    tried.rule("ready", C, B)
    tried.rule("use", C, B)
    assert tried.model() == B and tried.model(trial=True) == C
    # While T3 does not list it another one stands in. Then it applies again.
    tried.lists(A)
    assert tried.model() == A
    tried.rule("stand_in", A, B)
    tried.lists(A, B, C)
    assert tried.model() == B
    # The same decision again is nothing new. By somebody else it is.
    assert tried.act("use", B, "owner") == []
    assert tried.refused("use", B, "lead") == "owner"
    assert tried.act("release", "sky-astra", "owner") == ["release"]
    assert tried.model() == B and state().held is None


def test_it_is_recorded_when_a_person_takes_over_what_the_rule_chose(
    tried: Host,
) -> None:
    tried.rule("use", B, A)
    assert tried.act("use", B) == ["use"]
    assert state().held and tried.act("use", B) == []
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
    # One word of the owner's does both.
    assert tried.act("use", B, "owner") == ["allow", "use"]
    assert tried.model() == B


def test_going_back_names_the_model(tried: Host) -> None:
    """Whatever put it there, so a loss of steps cannot make it mean another one."""
    tried.lists(B)
    tried.rule("stand_in", B, A)
    tried.rule("ready", B, A)
    tried.lists(A, B)
    assert tried.model() == B
    tried.act("back", B, "owner")
    assert tried.model() == A and tried.model(trial=True) == A
    # The choice of a person before it counts again.
    tried.lists(A, B, C)
    tried.act("use", A)
    tried.act("use", C)
    assert tried.act("back", C) == ["back"]
    assert tried.model() == A and (held := state().held) and held.model == A
    assert tried.refused("back", C) == "never_here"
    assert tried.refused("back", "sky-9-astra") == "never_here"
    assert tried.refused("back", A) == "nothing_left"


def test_a_pin(tried: Host) -> None:
    tried.act("pin", A, "owner")
    assert tried.model() == A and tried.model(trial=True) == A
    result = tried.catalog().resolve("north", "sky-astra")
    assert result["matched_via"] == "pinned" and result["version"]["pinned"]
    # Ending it never jumps, and the day of the newer one begins only then.
    tried.now += timedelta(days=3)
    tried.act("release", "sky-astra", "owner")
    assert tried.model() == A and B not in state().known
    assert tried.refused("release", "sky-astra") == "not_held"


def test_a_version_that_does_not_work_is_said_until_it_is_settled(tried: Host) -> None:
    tried.act("use", B, "owner")
    due = line_versions.row(LINE, "trouble", B, None, "rule", "does_not_start")
    tried.look(due)
    says = f"{B} does not start here. It stays in use, because the owner chose it."
    assert says in tried.catalog().resolve("north", "sky-astra")["warnings"]
    # Allowed again it is counted anew, whether it was sent back or not.
    tried.now += timedelta(hours=1)
    assert tried.act("allow", B) == ["allow"]
    assert state().trouble is None and tried.model() == B
    assert state().allowed[B] == tried.now.timestamp()
    assert tried.refused("allow", B) == "not_sent_back"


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
    before = saved()
    with pytest.raises(HarnessError, match="line_versions_reason"):
        line_versions.act(
            tried.catalog(), "use", f"north/{B}", by="lead", reason=reason
        )
    with pytest.raises(HarnessError, match="line_versions_by"):
        line_versions.act(
            tried.catalog(), "use", f"north/{B}", by="somebody", reason="x"
        )
    assert saved() == before


def test_a_decision_reads_the_list_again_under_the_lock(host: Host) -> None:
    """A session that started before the version was listed must not undo it."""
    host.rule("start", A)
    older = host.catalog()
    assert older.listed(*LINE) is not None
    host.lists(A, B)
    host.act("use", B, "owner")
    seen: list[bool] = []

    def decide(_: object, snapshot: catalog.Catalog) -> list[Row]:
        listed = snapshot.listed(*LINE)
        seen.append(listed is not None and B in listed)
        gone = line_versions.row(LINE, "stand_in", A, B, "rule", "no_longer_listed")
        return [] if seen[-1] else [gone]

    assert line_versions.follow(older, decide).steps == []
    assert seen == [False, True] and host.model() == B


def test_a_list_that_t3_renews_meanwhile_is_not_from_the_future(host: Host) -> None:
    """Each list is read when it is needed, which can be long after the command began."""
    snapshot = catalog.Catalog()
    host.now += timedelta(minutes=2)
    host.lists(A, B)
    assert snapshot.resolve(*LINE)["ok"]


# --- the two files ----------------------------------------------------------------------


@pytest.mark.parametrize("turned", [False, True])
def test_each_file_has_steps_that_the_other_one_lacks(
    tried: Host, turned: bool
) -> None:
    """The order comes from the steps alone, never from the file that they stood in."""
    first, second = line_versions.places()
    start = saved()
    tried.act("back", B, "owner")
    one = json.loads(first.read_text())["steps"]
    for path, content in zip((first, second), start, strict=True):
        path.write_bytes(content)
    # The same number, at another time, and one step more.
    tried.now += timedelta(minutes=1)
    tried.rule("use", B, A)
    tried.rule("trouble", B)
    two = json.loads(first.read_text())["steps"]
    assert one[-1]["n"] == two[-2]["n"]
    write(first, two if turned else one)
    write(second, one if turned else two)
    record = line_versions.load()
    kinds = ["began", "start", "seen", "back", "use", "trouble"]
    assert [s["step"] for s in record.steps] == kinds
    assert [s["n"] for s in record.steps] == [1, 2, 3, 4, 4, 5]
    # Every reader gets the same, and what the owner refused stays refused.
    assert tried.model() == A and tried.model(trial=True) == A
    assert len(record.notes()) == 2
    # The next one that writes completes both, and says so in the record.
    tried.lists(A, B, C)
    tried.rule("seen", C, A)
    assert saved()[0] == saved()[1]
    assert [s["step"] for s in steps()] == [*kinds, "repaired", "repaired", "seen"]
    assert line_versions.load().notes() == []


HARM: dict[str, Callable[[Path, bytes], object]] = {
    "older": lambda path, before: path.write_bytes(before),
    "missing": lambda path, before: path.unlink(),
    "no_json": lambda path, before: path.write_text("{"),
    "another_shape": lambda path, before: path.write_text('{"steps": [{"n": 1}]}'),
    "no_object": lambda path, before: path.write_text("false"),
}


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("how", HARM)
def test_one_file_is_enough(tried: Host, which: int, how: str) -> None:
    before = saved()
    tried.act("back", B, "owner")
    whole = steps()
    path = line_versions.places()[which]
    HARM[how](path, before[which])
    broken = path.read_bytes() if path.exists() else None
    assert steps() == whole
    assert tried.model() == A and tried.model(trial=True) == A
    (note,) = line_versions.load().notes()
    assert str(path) in note and "The other file has everything" in note
    # Any look completes it, also one that finds nothing else to do. Nothing is lost.
    taken = tried.look()
    assert [s["step"] for s in taken.steps] == ["repaired"] and taken.short == []
    assert saved()[0] == saved()[1] and steps()[:-1] == whole
    kept = [f.read_bytes() for f in path.parent.glob("model-versions.json.damaged-*")]
    assert kept == (
        [broken] if how in ("no_json", "another_shape", "no_object") else []
    )
    assert tried.look().steps == []


def test_without_either_file_it_is_as_before_the_first_look(tried: Host) -> None:
    for path in line_versions.places():
        path.unlink()
    record = line_versions.load()
    assert (record.lines, record.unreadable, record.notes()) == ({}, False, [])
    assert tried.model() == B


def _no_room(monkeypatch: pytest.MonkeyPatch, *full: Path) -> None:
    write = files.atomic_write

    def limited(path: Path, *args: Any, **more: Any) -> None:
        if path in full:
            raise HarnessError("file_io_error")
        write(path, *args, **more)

    monkeypatch.setattr(files, "atomic_write", limited)


@pytest.mark.parametrize("which", [0, 1])
def test_a_folder_that_is_full_does_not_stop_the_other_one(
    tried: Host, which: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = line_versions.places()[which]
    with monkeypatch.context() as patch:
        _no_room(patch, full)
        taken = line_versions.act(
            tried.catalog(), "back", f"north/{B}", by="owner", reason="worse"
        )
        # It counts, and nobody is told that it is done.
        assert [s["step"] for s in taken.steps] == ["back"]
        (short,) = taken.short
        assert str(full) in short and "The step stands in the other file" in short
        assert tried.model(trial=True) == A
    taken = tried.look()
    assert [s["step"] for s in taken.steps] == ["repaired"] and taken.short == []
    assert saved()[0] == saved()[1]


def test_when_neither_can_be_written_nothing_counts(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = saved()
    with monkeypatch.context() as patch:
        _no_room(patch, *line_versions.places())
        with pytest.raises(HarnessError, match="file_io_error"):
            tried.act("back", B)
    assert saved() == before and tried.model(trial=True) == B


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write everywhere")
@pytest.mark.parametrize("closed", [(0,), (1,), (0, 1)])
def test_a_folder_that_may_not_be_written(tried: Host, closed: tuple[int, ...]) -> None:
    places = [line_versions.places()[i] for i in closed]
    for path in places:
        path.with_suffix(".lock").chmod(0o400)
        path.parent.chmod(0o500)
    try:
        if len(closed) == 2:
            with pytest.raises(HarnessError, match="line_versions_readonly"):
                tried.act("back", B)
            assert tried.model(trial=True) == B
        else:
            taken = line_versions.act(
                tried.catalog(), "back", f"north/{B}", by="lead", reason="x"
            )
            assert str(places[0]) in taken.short[0]
            assert tried.model(trial=True) == A
    finally:
        for path in places:
            path.parent.chmod(0o700)
            path.with_suffix(".lock").chmod(0o600)


def test_a_crash_between_the_two_files(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = line_versions.places()[1]
    write = files.atomic_write

    def stop(path: Path, *args: Any, **more: Any) -> None:
        if path == second:
            raise KeyboardInterrupt
        write(path, *args, **more)

    with monkeypatch.context() as patch:
        patch.setattr(files, "atomic_write", stop)
        with pytest.raises(KeyboardInterrupt):
            tried.act("back", B, "owner")
    assert tried.model(trial=True) == A
    assert "lacks 1 step." in line_versions.load().notes()[0]
    # While somebody is writing them one after the other there is nothing to say.
    with files.exclusive_lock(second.with_suffix(".lock"), timeout_s=0):
        assert line_versions.load().notes() == []
    tried.act("allow", B, "owner")
    assert saved()[0] == saved()[1] and tried.model(trial=True) == B


def test_two_at_the_same_moment(tried: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """What the first look found was old by the time of the lock."""
    tried.lists(A, B, C)
    writing = line_versions.writing
    raced: list[int] = []

    def late(**more: Any) -> Any:
        if not raced:
            raced.append(1)
            tried.rule("seen", C, A)
        return writing(**more)

    def decide(record: line_versions.Record, _: object) -> list[Row]:
        known = C in record.lines[LINE].known
        due = line_versions.row(LINE, "seen", C, A, "rule", "newer_listed")
        return [] if known else [due]

    monkeypatch.setattr(line_versions, "writing", late)
    assert line_versions.follow(tried.catalog(), decide).steps == [] and raced
    assert [s["step"] for s in steps()] == ["began", "start", "seen", "seen"]


def test_the_files_are_private_and_the_number_of_lines_costs_no_reads(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.lists(*[f"sky{i}-1-astra" for i in range(1000)])
    due = [
        line_versions.row(
            ("north", f"sky{i}-astra"), "start", f"sky{i}-1-astra", None, "rule", "x"
        )
        for i in range(1000)
    ]
    host.look(*due)
    for path in line_versions.places():
        assert path.stat().st_mode & 0o777 == 0o600
    read = files.read_state
    paths_read: list[Path] = []

    def counted(path: Path, **more: Any) -> Any:
        paths_read.append(path)
        return read(path, **more)

    monkeypatch.setattr(files, "read_state", counted)
    snapshot = host.catalog()
    for i in range(0, 1000, 50):
        assert snapshot.resolve("north", f"sky{i}-astra")["matched_via"] == "in_use"
    assert sum(path in line_versions.places() for path in paths_read) == 2


# --- both files damaged, and decisions that do not know of each other -----------------------


def test_with_two_damaged_files_no_line_gives_a_version(
    tried: Host, capsys: Capture
) -> None:
    tried.act("back", B, "owner")
    for path in line_versions.places():
        path.write_text("{")
    result = cli(capsys, "resolve", "north/sky-astra", "--effort", "xhigh", rc=1)
    assert result["code"] == "line_versions_unreadable"
    assert line_versions.REBUILD in result["hint"]
    for path in line_versions.places():
        assert str(path) in result["hint"]
    # The command it names works, and only here is an exact version accepted.
    assert f"harness roster resolve north/{B}" in result["hint"]
    goes_on = cli(capsys, "resolve", f"north/{B}", "--effort", "xhigh")
    assert goes_on["target"] == {
        "providerInstanceId": "north",
        "model": B,
        "options": {"effort": "xhigh"},
    }
    assert tried.refused("use", B) == "unreadable"
    # Nobody writes over them.
    before = saved()
    assert tried.look().steps == []
    assert saved() == before


def test_going_on_with_what_can_still_be_read(tried: Host) -> None:
    with pytest.raises(HarnessError, match="line_versions_sound"):
        line_versions.rebuild(by="lead", reason="x")
    tried.lists(A, B, C)
    tried.act("back", B, "owner")
    tried.act("pin", A, "owner")
    tried.act("back", C, "owner")
    # The first file lost its fifth step, and both the end.
    first, second = line_versions.places()
    lines = first.read_text().split("\n")
    lines[5] = "}" + lines[5][9:]
    first.write_text("\n".join(lines))
    text = second.read_text()
    second.write_text(text[: text.index('"pin"')])
    broken = saved()
    assert line_versions.load().unreadable
    taken, record, gone = line_versions.rebuild(by="owner", reason="the disk was full")
    assert [s["step"] for s in taken.steps] == ["rebuilt"] and taken.short == []
    assert gone == [5]
    assert [s["step"] for s in record.steps] == [
        "began",
        "start",
        "seen",
        "back",
        "back",
        "rebuilt",
    ]
    # What a person had refused stays refused. The pin has to be decided again.
    assert state().sent_back == {B: "owner", C: "owner"} and state().held is None
    assert saved()[0] == saved()[1] and not line_versions.load().notes()
    kept = [next(p.parent.glob("*.damaged-*")).read_bytes() for p in (first, second)]
    assert kept == broken


def _split(host: Host, one: tuple[str, str, str], two: tuple[str, str, str]) -> None:
    """Two decisions, each in one file only, that knew nothing of each other."""
    first, second = line_versions.places()
    before = saved()
    host.act(*one)
    left = json.loads(first.read_text())["steps"]
    for path, content in zip((first, second), before, strict=True):
        path.write_bytes(content)
    host.now += timedelta(minutes=1)
    host.act(*two)
    write(first, left)


def test_decisions_that_contradict_each_other_pause_the_line(
    tried: Host, capsys: Capture
) -> None:
    tried.lists(A, B, C)
    tried.act("use", B)
    _split(tried, ("release", "sky-astra", "lead"), ("use", C, "owner"))
    assert state().paused == "contradiction"
    # Both stay, and nobody but a person says which one holds.
    assert tried.model() == tried.model(trial=True) == "line_versions_paused"
    result = cli(capsys, "resolve", "north/sky-astra", rc=1)
    assert f"“release {B}” by the lead" in result["hint"]
    assert f"“use {C}” by the owner" in result["hint"]
    assert tried.model(C) == C
    with pytest.raises(HarnessError, match="line_versions_paused"):
        tried.catalog().current("north", C)
    # A look completes the files and changes nothing about it.
    tried.look()
    assert state().paused == "contradiction"
    # The owner has a part in it, so the owner settles it.
    assert tried.refused("use", C) == "owner"
    assert tried.act("use", C, "owner") == ["use"]
    assert not state().paused and tried.model() == C


@pytest.mark.parametrize("again", [("back", B), ("release", "sky-astra"), ("allow", B)])
def test_each_of_the_two_can_be_the_one_that_holds(
    tried: Host, again: tuple[str, str]
) -> None:
    _split(tried, ("back", B, "lead"), ("use", B, "lead"))
    tried.look()
    assert state().paused
    assert tried.act(*again) == [again[0]]
    assert not state().paused
    # Ending the choice does not take back that it was left.
    assert tried.model() == (B if again[0] == "allow" else A)


def test_what_both_hold_is_no_contradiction(tried: Host) -> None:
    tried.lists(A, B, C)
    _split(tried, ("back", B, "lead"), ("back", C, "owner"))
    assert not state().paused and state().sent_back == {B: "lead", C: "owner"}
    _split(tried, ("use", A, "lead"), ("use", A, "lead"))
    assert not state().paused and tried.model() == A


def test_a_step_of_a_newer_harness(tried: Host) -> None:
    """One of the rule is kept and has no effect. A decision pauses its line."""
    tried.rule("measured", B)
    assert tried.model() == A and tried.model(trial=True) == B
    known = steps()
    decision = line_versions.row(LINE, "borrow", C, A, "lead", "for a week")
    for path in line_versions.places():
        write(path, [*known, decision | {"n": 9}])
    assert state().paused == "newer"
    assert tried.model() == "line_versions_paused"
    hint = tried.catalog().resolve("north", "sky-astra")["hint"]
    assert f"“borrow {C}” by the lead (for a week)" in hint and "Update it" in hint
    # Nothing of it is lost when this one writes, and deciding again goes on.
    tried.act("use", B)
    assert decision["id"] in [s["id"] for s in steps()] and tried.model() == B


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
    # Nobody can tell anything. The way out is named, and it works.
    for path in line_versions.places():
        path.write_text("{")
    with pytest.raises(consult.ReviewerUnavailable) as refused:
        pick()
    assert "line_versions_unreadable" in refused.value.hint
    policy = (workspace / ".harness.toml").read_text()
    named = policy.replace(
        'line = "sun-neon"\neffort = "xhigh"', 'model = "sun-4-neon"'
    )
    (workspace / ".harness.toml").write_text(named)
    assert pick()["target"]["model"] == "sun-4-neon"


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
    tried.lists(A, B)
    for path in line_versions.places():
        path.write_text("{")
    with pytest.raises(HarnessError, match="line_versions_unreadable"):
        current(B)
