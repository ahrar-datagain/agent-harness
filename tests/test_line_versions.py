"""One recorded version in use per line, and one history of it that stands in two files."""

import json
import os
from collections.abc import Callable, Sequence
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
    version_files,
)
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
        assert taken.record.notes() == []
        return [s["step"] for s in taken.steps if s["by"] == by]

    def refused_to_write(self, step: str, target: str, by: str = "lead") -> str:
        def content() -> list[bytes | None]:
            """None for a file that cannot be opened."""
            return [
                f.read_bytes() if os.access(f, os.R_OK) else None
                for f in version_files.places()
            ]

        before = content()
        with pytest.raises(HarnessError) as error:
            self.act(step, target, by)
        assert before == content()
        return error.value.code.removeprefix("line_versions_")

    def refused(self, step: str, target: str, by: str = "lead") -> str:
        code = self.refused_to_write(step, target, by)
        shown = line_versions.works(
            line_versions.load(), self.catalog(), step, f"north/{target}", by
        )
        assert not shown
        return code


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
    return [path.read_bytes() for path in version_files.places()]


def restore(content: Sequence[bytes]) -> None:
    for path, data in zip(version_files.places(), content, strict=True):
        path.write_bytes(data)


def decided() -> list[str]:
    """The versions that can be in effect, oldest decision first."""
    return [choice.model for choice in state().choices]


# --- which version is in effect -------------------------------------------------------


def test_without_a_record_the_newest_listed_one_answers(host: Host) -> None:
    assert host.model() == A
    host.lists(A, B)
    assert host.model() == B and host.model(trial=True) == B
    assert not any(path.exists() for path in version_files.places())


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
    assert host.model() == B and decided() == [A, B]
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
    # That is no decision.
    assert tried.model() == A and decided() == [A, B]
    # It comes back by itself.
    tried.lists(A, B, C)
    assert tried.model() == B
    # None that was decided on is left, so another one stands in. It stays until one is.
    tried.lists(C)
    assert tried.model() == C
    tried.rule("stand_in", C, B)
    tried.lists(C, "sky-1.4-astra")
    assert tried.model() == C and decided() == [A, B]
    tried.lists(A, C)
    assert tried.model() == A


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
    tried.lists(B)
    tried.rule("stand_in", B, A)
    # It passed its trial. From here on it is decided on, and not only standing in.
    tried.rule("use", B, B)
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


# --- one history in two files --------------------------------------------------------------


def _changed(old: str, new: str) -> Callable[[bytes, bytes], bytes]:
    """The last line that names the old text says something else."""

    def change(_: bytes, whole: bytes) -> bytes:
        before, after = whole.rsplit(old.encode(), 1)
        return before + new.encode() + after

    return change


def _without_before(_: bytes, whole: bytes) -> bytes:
    """A step that lacks a field, with a checksum that is right."""
    path = version_files.places()[0].with_name("made")
    path.write_bytes(whole)
    rows = [json.loads(line) for line in whole.splitlines()]
    del rows[-1]["before"]
    made: list[Row] = []
    for step in rows:
        made.append(version_files.sealed(made, step))
    version_files.write(path, made)
    return path.read_bytes()


# What can be wrong with one of the files. What it was before the last step, and what it is.
HARM: dict[str, Callable[[bytes, bytes], bytes | None]] = {
    "missing": lambda _, __: None,
    "older": lambda before, _: before,
    "empty": lambda _, __: b"",
    "no_json": lambda _, __: b"{",
    "no_object": lambda _, __: b"false\n",
    "cut": lambda _, whole: whole[:-9],
    "one_more": lambda _, whole: whole + b"and more\n",
    "a_line_is_gone": lambda _, whole: b"".join(whole.splitlines(keepends=True)[1:]),
    "another_name": _changed(B, C),
    "another_author": _changed("owner", "lead"),
    "a_field_is_missing": _without_before,
}


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("how", HARM)
def test_a_file_proves_itself_and_one_is_enough(
    tried: Host, which: int, how: str
) -> None:
    before = saved()
    tried.act("back", B, "owner")
    whole = steps()
    path = version_files.places()[which]
    broken = HARM[how](before[which], saved()[which])
    path.unlink() if broken is None else path.write_bytes(broken)

    def right() -> bool:
        """Whatever the other one says, nobody hears of it."""
        assert tried.model() == A and tried.model(trial=True) == A
        return state().sent_back == {B: "owner"} and not state().paused

    assert steps() == whole and right()
    (note,) = line_versions.load().notes()
    problem = {"missing": "is missing", "older": "lacks the last 1 change"}.get(how)
    assert str(path) in note and (problem or "is damaged") in note
    lost = "A later one that stood only here is gone." in note
    assert lost is (how != "older")
    # Any look completes it, also one that finds nothing else to do. Then all is well.
    taken = tried.look()
    assert taken.steps == [] and taken.record.notes() == []
    assert saved()[0] == saved()[1] and steps() == whole and right()
    kept = [f.read_bytes() for f in path.parent.glob("*.kept-*")]
    assert kept == ([broken] if how not in ("missing", "older") else [])
    # What was wrong is said once, with what may be lost.
    assert len(taken.mended) == int(how != "older")
    assert all("has been written anew" in text for text in taken.mended)
    assert tried.look().mended == []


def test_without_either_file_it_is_as_before_the_first_look(tried: Host) -> None:
    for path in version_files.places():
        path.unlink()
    record = line_versions.load()
    assert (record.lines, record.health, record.notes()) == ({}, "", [])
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
    full = version_files.places()[which]
    with monkeypatch.context() as patch:
        _no_room(patch, full)
        taken = line_versions.act(
            tried.catalog(), "back", f"north/{B}", by="owner", reason="worse"
        )
        # It counts, and nobody is told that it is done.
        assert [s["step"] for s in taken.steps] == ["back"]
        (note,) = taken.record.notes()
        assert str(full) in note and "lacks the last 1 change" in note
        assert tried.model(trial=True) == A
        assert tried.look().record.notes() == [note]
    taken = tried.look()
    assert taken.steps == taken.record.notes() == taken.mended == []
    assert saved()[0] == saved()[1]


def test_when_neither_can_be_written_nothing_counts(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = saved()
    with monkeypatch.context() as patch:
        _no_room(patch, *version_files.places())
        with pytest.raises(HarnessError, match="file_io_error"):
            tried.act("back", B)
    assert saved() == before and tried.model(trial=True) == B


def test_a_write_that_fails_after_it_took_place_counts(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new file is there, and nobody knows whether it is safe on the disk."""
    write = files.atomic_write

    def late(path: Path, *args: Any, **more: Any) -> None:
        write(path, *args, **more)
        raise HarnessError("file_io_error")

    with monkeypatch.context() as patch:
        patch.setattr(files, "atomic_write", late)
        assert tried.act("back", B, "owner") == ["back"]
    assert tried.model(trial=True) == A


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write everywhere")
@pytest.mark.parametrize("closed", [(0,), (1,), (0, 1)])
def test_a_folder_that_may_not_be_written(tried: Host, closed: tuple[int, ...]) -> None:
    """Whoever may write one of them only would leave them different each time."""
    folders = [version_files.places()[i].parent for i in closed]
    for folder in folders:
        folder.chmod(0o500)
    try:
        assert tried.refused_to_write("back", B) == "readonly"
        assert tried.model() == A and tried.model(trial=True) == B
    finally:
        for folder in folders:
            folder.chmod(0o700)


def test_a_crash_between_the_two_files(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = version_files.places()
    write = files.atomic_write

    def stop(path: Path, *args: Any, **more: Any) -> None:
        if path == second:
            raise KeyboardInterrupt
        write(path, *args, **more)

    def crash() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(files, "atomic_write", stop)
            with pytest.raises(KeyboardInterrupt):
                tried.act("back", B, "owner")
        assert tried.model(trial=True) == A
        assert "lacks the last 1 change." in line_versions.load().notes()[0]

    crash()
    # While somebody is writing them one after the other there is nothing to say.
    with files.exclusive_lock(version_files.lock(), timeout_s=0):
        assert line_versions.load().notes() == []
    tried.act("allow", B, "owner")
    assert saved()[0] == saved()[1] and tried.model(trial=True) == B
    # The one limit: the only file with the step is lost before anybody looks. The command
    # had not said that it was done, and the message says what may be gone.
    crash()
    first.unlink()
    assert tried.model(trial=True) == B
    (note,) = line_versions.load().notes()
    assert str(first) in note and "A later one that stood only here is gone." in note


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read everything")
@pytest.mark.parametrize("which", [0, 1])
def test_while_one_file_cannot_be_opened(tried: Host, which: int) -> None:
    """It may hold a decision that the other one lacks. So nothing new happens."""
    path = version_files.places()[which]
    before = saved()
    tried.act("back", B, "owner")
    # The other one is put back to the day before, and shows nothing of it.
    other = version_files.places()[1 - which]
    other.write_bytes(before[1 - which])
    path.chmod(0o000)
    os.close(os.open(other, os.O_RDONLY))
    try:
        assert tried.model() == A and tried.model(trial=True) == A
        assert tried.refused("pin", A, "owner") == "closed"
        due = line_versions.row(LINE, "use", B, A, "rule", "due")
        assert tried.look(due).steps == []
        with pytest.raises(HarnessError, match="line_versions_closed"):
            line_versions.rebuild(tried.catalog(), by="owner", reason="x")
        (note,) = line_versions.load().notes()
        assert f"{path} cannot be opened." in note and "nothing is recorded" in note
        assert note in tried.catalog().resolve("north", "sky-astra")["warnings"]
        other.chmod(0o000)
        assert tried.model() == "line_versions_unreadable"
        assert line_versions.REBUILD not in line_versions.load().notes()[0]
    finally:
        for file in (path, other):
            file.chmod(0o600)
    # As soon as it opens the two are compared, before anything else.
    assert tried.look().record.notes() == [] and state().sent_back == {B: "owner"}


def test_a_file_that_is_closed_for_a_moment(
    tried: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    read, refused = files.read_bytes, [1, 1]

    def sometimes(path: Path, **more: Any) -> Any:
        if path in version_files.places() and refused:
            refused.pop()
            raise HarnessError("state_permission_denied")
        return read(path, **more)

    monkeypatch.setattr(files, "read_bytes", sometimes)
    assert line_versions.load().health == "" and not refused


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
    assert [s["n"] for s in steps()] == [1, 2, 3, 4]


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
    for path in version_files.places():
        assert path.stat().st_mode & 0o777 == 0o600
    read = files.read_bytes
    paths_read: list[Path] = []

    def counted(path: Path, **more: Any) -> Any:
        paths_read.append(path)
        return read(path, **more)

    monkeypatch.setattr(files, "read_bytes", counted)
    snapshot = host.catalog()
    for i in range(0, 1000, 50):
        assert snapshot.resolve("north", f"sky{i}-astra")["matched_via"] == "in_use"
    assert sum(path in version_files.places() for path in paths_read) == 2


# --- the two files go apart, or none is whole --------------------------------------------


D = "sun-1-sol"
OTHER = ("north", "sun-sol")
type Decision = tuple[str, str, str]  # the step, the version or the line, and who


def _do(host: Host, *made: Decision) -> None:
    for step, name, by in made:
        host.now += timedelta(minutes=1)
        if by != "rule":
            assert host.act(step, name, by)[-1:] == [step]
        elif step == "back":
            host.rule(step, A, name)
        else:
            host.rule(step, name, A)


def _apart(host: Host, one: Sequence[Decision], two: Sequence[Decision]) -> None:
    """What each file has after the same beginning, and the other one does not know."""
    common = saved()
    _do(host, *one)
    left = saved()[0]
    restore(common)
    _do(host, *two)
    restore([left, saved()[1]])


@pytest.fixture
def two(tried: Host) -> Host:
    """Another line beside it, so everybody sees that it goes on."""
    tried.lists(A, B, C, D)
    tried.rule("start", D, key=OTHER)
    return tried


@pytest.mark.parametrize(
    ("one", "other"),
    [
        # The same version and another author. Whose word it is decides who can end it.
        (("use", B, "owner"), ("use", B, "lead")),
        (("back", B, "owner"), ("back", B, "lead")),
        # The rule leaves what the owner chose in the other file.
        (("use", B, "owner"), ("back", B, "rule")),
        (("back", B, "owner"), ("use", B, "rule")),
        (("pin", A, "owner"), ("use", C, "lead")),
        # Even what both of them noticed. One of them is not what happened here.
        (("seen", C, "rule"), ("seen", C, "rule")),
    ],
)
def test_two_files_that_go_apart_are_never_joined(
    two: Host, capsys: Capture, one: Decision, other: Decision
) -> None:
    _apart(two, [one], [other])
    before = saved()
    # The line they differ in gives no version, so nothing is served that one of them left.
    assert two.model() == two.model(trial=True) == "line_versions_paused"
    hint = cli(capsys, "resolve", "north/sky-astra", rc=1)["hint"]
    for step, name, by in (one, other):
        assert f"“{step} {name}” by the {by}" in hint
    assert line_versions.REBUILD in hint and two.model(C) == C
    with pytest.raises(HarnessError, match="line_versions_paused"):
        two.catalog().current("north", C)
    # Every other line is served as ever. Nothing is recorded about any of them.
    assert two.model("sun-sol") == D
    due = line_versions.row(OTHER, "seen", "sun-2-sol", D, "rule", "due")
    assert two.look(due).steps == []
    assert two.refused("pin", D, "owner") == two.refused("back", B, "owner") == "split"
    (note,) = line_versions.load().notes()
    assert "go apart after change 4" in note and "themselves: north/sky-astra." in note
    assert saved() == before


REBUILT: dict[str, tuple[list[Decision], ...]] = {
    # What both had, what one has besides, what the other has, and what has to be repeated.
    "a_pin_is_decided_again": (
        [],
        [("back", B, "owner")],
        [("pin", A, "lead")],
        [("pin", A, "lead")],
    ),
    "the_rule_had_left_it": (
        [],
        [("back", B, "rule")],
        [("use", C, "owner")],
        [("use", C, "owner")],
    ),
    "lifted_before": (
        [("back", B, "lead"), ("allow", B, "lead")],
        [("use", A, "lead")],
        [("pin", A, "owner")],
        [("use", A, "lead"), ("pin", A, "owner")],
    ),
    "lifted_in_one": (
        [("back", B, "owner")],
        [("allow", B, "owner")],
        [("use", A, "lead")],
        [("allow", B, "owner"), ("use", A, "lead")],
    ),
    "both_left_it": ([], [("back", B, "lead")], [("back", B, "owner")], []),
    "the_owner_after_the_rule": (
        [("back", B, "rule")],
        [("back", B, "owner")],
        [("seen", C, "rule")],
        [],
    ),
    "the_person_had_chosen_it_before": (
        [("use", B, "owner")],
        [("back", B, "owner"), ("allow", B, "owner"), ("back", B, "rule")],
        [("release", "sky-astra", "owner")],
        [("back", B, "owner"), ("allow", B, "owner"), ("release", B, "owner")],
    ),
    "none_of_them_is_left": ([], [("back", B, "owner")], [("back", A, "lead")], []),
}
LEFT: dict[str, dict[str, str]] = {
    "the_rule_had_left_it": {B: "rule"},
    "lifted_before": {},
    "the_person_had_chosen_it_before": {B: "rule"},
    "none_of_them_is_left": {A: "lead", B: "owner"},
}


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize("case", REBUILT)
def test_going_on_with_what_both_files_have(two: Host, case: str, turned: bool) -> None:
    both, one, other, repeat = REBUILT[case]
    _do(two, *both)
    common = steps()
    _apart(two, *((other, one) if turned else (one, other)))
    broken = saved()
    taken, lost = line_versions.rebuild(two.catalog(), by="lead", reason="disk")
    assert steps()[: len(common) + 1] == [*common, taken.steps[0]]
    assert (steps()[len(common)]["step"], steps()[len(common)]["by"]) == (
        "rebuilt",
        "lead",
    )
    # Whatever is sent back in either file stays sent back, with whoever did it.
    assert state().sent_back == LEFT.get(case, {B: "owner"})
    model = C if case == "none_of_them_is_left" else A
    assert two.model() == model
    said = [(s["step"], line_versions.about(s), s["by"]) for s in lost]
    assert sorted(said) == sorted(repeat)
    # Both files are the same again, and what they were is kept.
    assert saved()[0] == saved()[1] and line_versions.load().notes() == []
    kept = [
        next(path.parent.glob("*.kept-*")).read_bytes()
        for path in version_files.places()
    ]
    assert kept == broken
    assert two.model("sun-sol") == D
    # No step has to be taken because of it, and the next look finds all in order.
    assert state().serving == two.model() and two.look().steps == []


def test_one_that_was_never_decided_on_only_stands_in(two: Host) -> None:
    """Each file left another version. Only one is left that neither of them used."""
    _apart(two, [("back", B, "owner")], [("back", A, "lead")])
    line_versions.rebuild(two.catalog(), by="lead", reason="disk")
    result = two.catalog().resolve("north", "sky-astra")
    assert (result["target"]["model"], result["matched_via"]) == (C, "stand_in")
    assert decided() == []
    two.lists(A, B, D)
    assert two.model() == "line_versions_sent_back"


def test_a_damaged_file_that_goes_further(two: Host) -> None:
    """The whole one is from an older day. Nobody can tell what else had happened."""
    before = saved()
    _do(two, ("back", B, "owner"))
    whole = steps()
    restore([saved()[0] + b"{", before[1]])
    assert two.model() == "line_versions_paused" and two.model("sun-sol") == D
    taken, lost = line_versions.rebuild(two.catalog(), by="lead", reason="disk")
    # What it proves is taken as it is.
    assert steps()[:-1] == whole and taken.steps[0]["step"] == "rebuilt" and lost == []
    assert two.model() == A and state().sent_back == {B: "owner"}


@pytest.mark.parametrize("again", [("back", B), ("release", "sky-astra"), ("allow", B)])
def test_what_can_be_read_and_proves_nothing_is_only_a_question(
    two: Host, again: tuple[str, str]
) -> None:
    before = saved()
    _do(two, ("back", B, "owner"))
    lines = saved()[0].splitlines(keepends=True)
    lines[2] = lines[2].replace(b"seen", b"seem")
    restore([b"".join(lines), before[1]])
    assert two.model() == "line_versions_paused"
    line_versions.rebuild(two.catalog(), by="lead", reason="disk")
    # Nobody has left it. The line waits for somebody who knows, and says what it is about.
    assert state().sent_back == {} and line_versions.load().notes() == []
    hint = two.catalog().resolve("north", "sky-astra")["hint"]
    assert f"“back {B}” by the owner (it was asked for)" in hint
    assert two.model() == "line_versions_paused" and two.model("sun-sol") == D
    assert two.act(*again) == [again[0]]
    assert not state().paused and two.model() == A


def test_with_two_damaged_files_no_line_gives_a_version(
    tried: Host, capsys: Capture
) -> None:
    tried.act("back", B, "owner")
    for path in version_files.places():
        path.write_text("{")
    result = cli(capsys, "resolve", "north/sky-astra", "--effort", "xhigh", rc=1)
    assert result["code"] == "line_versions_unreadable"
    assert line_versions.REBUILD in result["hint"]
    for path in version_files.places():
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
    # One that is there and empty is no new machine either, whatever happened to the other.
    first, second = version_files.places()
    first.write_text("")
    second.unlink()
    assert tried.model() == "line_versions_unreadable" and tried.look().steps == []


def test_going_on_with_what_two_damaged_files_prove(
    tried: Host, capsys: Capture
) -> None:
    with pytest.raises(HarnessError, match="line_versions_sound"):
        line_versions.rebuild(tried.catalog(), by="lead", reason="x")
    tried.lists(A, B, C)
    tried.act("back", B, "owner")
    tried.act("pin", A, "owner")
    whole = steps()
    # One lost its third step, and the other its end. The longer beginning counts.
    first, second = version_files.places()
    lines = first.read_text().splitlines(keepends=True)
    first.write_text("".join([*lines[:2], *lines[3:]]))
    second.write_text(second.read_text()[:-9])
    broken = saved()
    assert line_versions.load().health == "unreadable"
    args = ("rebuild", "--by", "owner", "--reason", "the disk was full")
    result = cli(capsys, *args)
    assert [s["step"] for s in result["steps"]] == ["rebuilt", "ask"]
    assert steps()[:-2] == whole[:4]
    # What the owner had left is proven. Of the pin there is only a text, so it is asked.
    assert state().sent_back == {B: "owner"} and not state().pinned
    (asks,) = result["asks"]
    assert (
        asks["line"] == "north/sky-astra" and f"“pin {A}” by the owner" in asks["text"]
    )
    assert tried.model() == "line_versions_paused"
    kept = [next(p.parent.glob("*.kept-*")).read_bytes() for p in (first, second)]
    assert kept == broken
    # With nothing that proves anything it begins anew.
    restore([b"{", b""])
    cli(capsys, *args)
    assert [s["step"] for s in steps()] == ["began", "rebuilt"]
    assert tried.model() == C


def test_each_lost_decision_is_named_with_its_command(
    two: Host, capsys: Capture
) -> None:
    lost = [("use", C, "owner"), ("release", "sky-astra", "owner")]
    _apart(two, [("back", B, "owner")], [*lost, ("pin", A, "owner")])
    args = ("--by", "owner", "--reason", "x")
    result = cli(capsys, "rebuild", *args)
    commands = [step["again"] for step in result["lost"]]
    assert commands == [
        f"harness roster use north/{C} --by owner --reason WHY",
        "",  # nothing is held now, so there is nothing to let go of
        f"harness roster pin north/{A} --by owner --reason WHY",
    ]
    cli(capsys, *commands[-1].split()[2:])
    assert two.model() == A and state().pinned and state().sent_back == {B: "owner"}


def test_a_step_of_a_newer_harness(tried: Host) -> None:
    """One of the rule is kept and has no effect. A decision pauses its line."""
    tried.rule("measured", B)
    assert tried.model() == A and tried.model(trial=True) == B
    decision = line_versions.row(LINE, "borrow", C, A, "lead", "for a week")
    tried.look(decision | {"until": "Friday"})
    assert tried.model() == "line_versions_paused"
    hint = tried.catalog().resolve("north", "sky-astra")["hint"]
    assert f"“borrow {C}” by the lead (for a week)" in hint and "Update it" in hint
    # Nothing of it is lost when this one writes, and deciding again goes on.
    tried.act("use", B)
    assert steps()[-2]["until"] == "Friday" and tried.model() == B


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
    for path in version_files.places():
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
    for path in version_files.places():
        path.write_text("{")
    with pytest.raises(HarnessError, match="line_versions_unreadable"):
        current(B)
