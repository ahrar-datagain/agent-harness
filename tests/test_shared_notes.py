"""What everybody should know is written once, and every machine has it. With invented machines and notes."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any

import pytest
from tests import test_shared_get
from tests.test_neighbours import Machine
from tests.test_shared_get import World, hosts

import harness_cli
from harness_core import (
    files,
    paths,
    shared,
    shared_get,
    shared_notes,
    shared_send,
)
from harness_core.errors import HarnessError
from harness_core.memory import ask, folders, notice, retire, sharing, stores
from harness_core.memory import notes as reading

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
one, another, world = (
    test_shared_get.one,
    test_shared_get.another,
    test_shared_get.world,
)
NAME = "Zorblatt Industries"


@pytest.fixture
def notes(world: World) -> World:
    """The place has a private list."""
    config = world.place.config
    config.ensure_config_dir(config.config)
    config.leak_denylist.write_text(f"{NAME}\n")
    return world


def memory(machine: Machine, *words: str) -> int:
    machine.here()
    machine.patch.chdir(machine.root)
    return harness_cli.main(["memory", *words])


def add(machine: Machine, name: str, text: str = "", *more: str) -> int:
    words = ("--type", "feedback", "--name", name, "--description", f"About {name}")
    body = machine.home / "body.md"
    body.write_text(text or f"What {name} says\n")
    return memory(
        machine,
        *("add", *words, "--scope", "machine", "--body-file", str(body), *more),
    )


def visit(world: World) -> None:
    world.one.here()
    place = shared.place(world.one.config)
    assert place
    shared_notes.visit(world.one.config, place, wait=5)


def copy(world: World) -> dict[str, bytes]:
    folder = stores.copy_folder(world.one.config)
    return {x.name: x.read_bytes() for x in folder.glob("*.md")}


def current(world: World) -> dict[str, bool]:
    config = world.one.config
    looked = ask.look(config, stores.copy_store(config))
    assert not looked.withheld and looked.steady
    return {seen.rel: seen.current for seen in looked.notes}


def test_a_note_that_is_written_once_is_found_on_every_machine(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert add(notes.place, "milestones", "Work goes by milestone.\n") == 0
    there = notes.place.config.memory_dir / "machine/notes/milestones.md"
    os.utime(there, (1_790_000_000, 1_790_000_000))
    capsys.readouterr()
    visit(notes)
    assert copy(notes) == {"milestones.md": there.read_bytes()}
    assert memory(notes.one, "find", "milestone") == 0
    out = capsys.readouterr().out
    here = stores.copy_folder(notes.one.config) / "milestones.md"
    assert f"feedback  2026-09-21  {here}  (machine-wide, from place, 0 min ago)" in out
    # The line at the start of a session, and what a program gets.
    hint = notice.hint(notes.one.config, notes.one.root)
    assert hint.endswith(" 1 of them are for all machines, from place.")
    assert memory(notes.one, "find", "milestone", "--json") == 0
    item = json.loads(capsys.readouterr().out)["results"][0]
    assert item["from"] == "place" and time.time() - item["asked_at"] < 60
    assert item["number"] == folders.sha256(there.read_bytes())
    # Nothing on the other machine has a word of the list, or a list at all.
    assert not notes.one.config.leak_denylist.exists()
    state = [x for x in notes.one.config.state.rglob("*") if x.is_file()]
    assert not any(NAME.encode() in x.read_bytes() for x in state)


def test_the_place_says_which_machine_has_them(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "milestones")
    capsys.readouterr()
    assert memory(notes.place, "status") == 0
    out = capsys.readouterr().out
    assert "  one has not asked yet\n  two has not asked yet\n" in out
    visit(notes)
    memory(notes.place, "status")
    out = capsys.readouterr().out
    assert "  one has all of them, 0 min ago\n  two has not asked yet\n" in out
    add(notes.place, "another")
    capsys.readouterr()
    memory(notes.place, "status")
    assert "  one has an earlier state, 0 min ago\n" in capsys.readouterr().out
    memory(notes.one, "status")
    out = capsys.readouterr().out
    assert "machine-wide notes from place: " in out
    assert "asked place successfully: 0 min ago" in out and "has not" not in out


def test_what_is_retired_replaced_or_no_longer_passes_goes_there_too(
    notes: World,
) -> None:
    for name in "old", "over", "partner":
        assert add(notes.place, name) == 0
    visit(notes)
    assert current(notes) == {"old.md": True, "over.md": True, "partner.md": True}
    assert memory(notes.place, "retire", "over") == 0
    assert add(notes.place, "new", "", "--replaces", "old") == 0
    visit(notes)
    now = {"old.md": False, "over.md": False, "new.md": True, "partner.md": True}
    assert current(notes) == now
    # Taken back, and a name on the list that was not there yesterday.
    assert memory(notes.place, "retire", "over", "--back") == 0
    notes.place.config.leak_denylist.write_text(f"{NAME}\npartner\n")
    visit(notes)
    assert current(notes) == {"old.md": False, "over.md": True, "new.md": True}
    assert "partner.md" not in copy(notes)
    # Without its list it vouches for nothing new, and what it has vouched for stays.
    notes.place.config.leak_denylist.write_text("")
    with pytest.raises(shared.No, match="no private list"):
        visit(notes)
    assert current(notes) == {"old.md": False, "over.md": True, "new.md": True}


def test_a_note_from_another_machine_is_kept_at_the_place(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert add(notes.one, "milestones", "Work goes by milestone.\n") == 0
    out = capsys.readouterr().out
    here = stores.copy_folder(notes.one.config) / "milestones.md"
    assert f"recorded: {here}  (machine-wide, kept on place)" in out
    there = notes.place.config.memory_dir / "machine/notes"
    assert copy(notes) == {"milestones.md": (there / "milestones.md").read_bytes()}
    assert notes.lines == 1
    # The answer got lost, so somebody asks again. The same note is there once.
    assert add(notes.one, "milestones", "Work goes by milestone.\n") == 0
    assert "was recorded already" in capsys.readouterr().out
    assert add(notes.one, "milestones", "Something else.\n") == 1
    said = capsys.readouterr()
    assert "memory_note_exists" in said.out + said.err
    assert len([*there.glob("*.md")]) == 1
    # It takes over from the one whose path `find` has printed here, and is the same when it is sent twice.
    for first in "replaced: milestones.md", "was recorded already":
        assert add(notes.one, "newer", "", "--replaces", str(here)) == 0
        assert first in capsys.readouterr().out
    assert current(notes) == {"milestones.md": False, "newer.md": True}


def test_a_private_name_is_refused_without_a_word_of_the_list(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    text = f"\nFirst line\nAs {NAME} does it\n"
    assert add(notes.one, "their-way", text) == 1
    said = capsys.readouterr()
    said = said.out + said.err
    assert "memory_note_not_shareable" in said and "in=body line=3" in said
    assert "Zorblatt" not in said and "denylist" not in said
    # Not on the line either, whatever this machine makes of it.
    draft = {"name": "x", "description": "x", "type": "user", "replaces": ""}
    about = {"v": shared_notes.VERSION, "who": shared.me(notes.one.config)}
    question = about | {"have": {}, "add": draft | {"body": text}}
    call = ["env", f"HOME={notes.place.home}", sys.executable, "-c"]
    call += [test_shared_get.HARNESS, "commits", "notes"]
    raw = f"harness-commits {json.dumps(question)}\n".encode()
    done = subprocess.run(call, input=raw, capture_output=True, timeout=30)
    assert b"not_shareable" in done.stdout and b"denylist" not in done.stdout
    assert not copy(notes)
    assert not [*(notes.place.config.memory_dir / "machine/notes").glob("*.md")]
    capsys.readouterr()
    # What looks like a secret does not even leave this machine.
    lines = notes.lines
    assert add(notes.one, "the-login", "One\nThe password is hunter2-Xy9!\n") == 1
    said = capsys.readouterr()
    assert "memory_note_stays in=body line=2" in said.out + said.err
    assert notes.lines == lines


def test_a_note_with_a_line_like_a_secret_stays_at_the_place(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert add(notes.place, "door", "One\nThe password is hunter2-Xy9!\n") == 0
    add(notes.place, "window")
    visit(notes)
    assert [*copy(notes)] == ["window.md"]
    capsys.readouterr()
    memory(notes.place, "status")
    assert "1 note(s) stay here" in capsys.readouterr().out


@pytest.mark.parametrize("helper", [True, False])
def test_a_machine_that_is_not_one_of_ours_gets_nothing(
    notes: World, helper: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    add(notes.place, "second")
    if helper:
        hosts(notes.place, "two", "place", helper="one")
    else:
        notes.called(notes.one, "stranger")
    with pytest.raises(shared.No, match="is called"):
        visit(notes)
    assert add(notes.one, "third") == 1
    assert not (notes.place.config.memory_dir / "machine/notes/third.md").exists()
    # It keeps what it has. Somebody may only have forgotten it in a table.
    capsys.readouterr()
    assert memory(notes.one, "find", "first", "second") == 0
    out = capsys.readouterr().out
    assert "first.md" in out and "second.md" not in out
    assert "place keeps the notes of all machines, and has given none for 0 min" in out


def test_a_place_that_is_away_is_said_with_the_age_of_what_is_here(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    said = stores.copy_folder(notes.one.config).parent / "said.json"
    row = json.loads(said.read_text())
    said.write_text(json.dumps(row | {"at": row["at"] - 3 * 3600}))
    notes.reached("sh", "-c", "exit 255")
    capsys.readouterr()
    assert add(notes.one, "second") == 1
    err = capsys.readouterr()
    assert "no connection" in err.err and "Nothing is recorded twice" in err.err
    assert memory(notes.one, "find", "first") == 0
    out = capsys.readouterr().out
    assert "(machine-wide, from place, 3 h ago)" in out
    assert "has given none for 3 h: no connection" in out
    memory(notes.one, "status")
    assert "asked place successfully: 3 h ago" in capsys.readouterr().out


def test_nobody_changes_a_copy(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    folder = stores.copy_folder(notes.one.config)
    was = copy(notes)
    assert memory(notes.one, "retire", "first") == 1
    said = capsys.readouterr()
    assert "memory_note_elsewhere machine=place" in said.out + said.err
    assert "Retire it there" in said.err
    (folder / "first.md").write_text("Something else about first\n")
    (folder / "own.md").write_text("Somebody has put this here: first\n")
    capsys.readouterr()
    assert memory(notes.one, "find", "first") == 0
    said = capsys.readouterr()
    assert "No note matched" in said.out
    assert "2 note(s)" in said.err and "not as they came from place" in said.err
    visit(notes)
    # What was never a copy is not ours to delete, and is no note either.
    assert copy(notes) == was | {"own.md": b"Somebody has put this here: first\n"}
    (folder / "first.md").unlink()
    visit(notes)
    assert copy(notes)["first.md"] == was["first.md"]


def test_it_is_asked_every_few_minutes_and_not_more(notes: World) -> None:
    add(notes.place, "first")
    notes.one.here()
    place = shared.place(notes.one.config)
    assert place
    for _ in range(3):
        shared_notes.due(notes.one.config, place)
    assert notes.lines == 1 and [*copy(notes)] == ["first.md"]
    said = stores.copy_folder(notes.one.config).parent / "said.json"

    def later() -> None:
        row = json.loads(said.read_text())
        said.write_text(json.dumps(row | {"tried": time.time() - 301}))

    later()
    shared_notes.due(notes.one.config, place)
    assert notes.lines == 2
    # One that does not answer is left alone for as long, too.
    notes.reached("sh", "-c", "exit 255")
    later()
    for _ in range(3):
        shared_notes.due(notes.one.config, place)
    assert notes.lines == 3 and current(notes) == {"first.md": True}


def test_the_process_that_sends_the_commits_brings_them(notes: World) -> None:
    """A hook of an agent starts it, and nobody waits for it."""
    add(notes.place, "first")
    notes.one.here()

    def nothing(_: int) -> int:
        return 0

    # It would only make this very process slower, and end it some day.
    notes.one.patch.setattr(os, "nice", nothing)
    notes.one.patch.setattr(signal, "alarm", nothing)
    shared_send.reader()
    assert current(notes) == {"first.md": True}
    said = stores.copied(notes.one.config)
    assert said["from"] == "place" and not said["why"]


def test_a_visit_that_is_cut_off_anywhere_is_made_good_by_the_next(
    notes: World,
) -> None:
    """Every step that writes fails once. In between only what the place has vouched for is given."""
    add(notes.place, "stays")
    add(notes.place, "goes", "partner")
    add(notes.place, "over")
    memory(notes.place, "retire", "over")
    visit(notes)
    memory(notes.place, "retire", "over", "--back")
    memory(notes.place, "retire", "stays")
    add(notes.place, "comes")
    notes.place.config.leak_denylist.write_text("partner\n")
    end = {"stays.md": False, "over.md": True, "comes.md": True}
    write, put, take = (
        files.atomic_write,
        retire.put,
        retire.take,
    )
    left = [0]

    def breaks(real: Any) -> Any:
        def call(*a: Any, **k: Any) -> Any:
            left[0] -= 1
            if left[0] == 0:
                raise OSError("no power")
            return real(*a, **k)

        return call

    notes.one.patch.setattr(retire, "put", breaks(put))
    notes.one.patch.setattr(retire, "take", breaks(take))
    notes.one.patch.setattr(files, "atomic_write", breaks(write))
    for step in range(1, 20):
        left[0] = step
        try:
            visit(notes)
        except OSError:
            assert current(notes)["stays.md"] in (True, False)
            continue
        break
    else:
        pytest.fail("it never came through")
    assert step > 4 and current(notes) == end and {*copy(notes)} == {*end}


def test_whoever_asks_during_a_visit_gets_one_state_or_the_other(notes: World) -> None:
    config = notes.one.config
    there = notes.place.config.memory_dir / "machine/notes/first.md"
    add(notes.place, "first", "State 0\n")
    visit(notes)
    odd: list[str] = []
    ends = threading.Event()

    def reads() -> None:
        while not ends.is_set():
            looked = ask.look(config, stores.copy_store(config))
            if looked.withheld or looked.steady and len(looked.notes) != 1:
                odd.append(f"{looked.withheld} {len(looked.notes)}")

    readers = [threading.Thread(target=reads) for _ in range(2)]
    for reader in readers:
        reader.start()
    try:
        for n in range(1, 6):
            there.write_text(there.read_text().replace(f"State {n - 1}", f"State {n}"))
            visit(notes)
    finally:
        ends.set()
        for reader in readers:
            reader.join()
    assert not odd and b"State 5" in copy(notes)["first.md"]


@pytest.mark.parametrize(
    ("asked", "answer"),
    [
        ({"v": 99}, "has another version of this"),
        ({}, "the question can't be read"),
        ({"have": []}, "the question can't be read"),
        ({"have": {"a.md": 7}}, "the question can't be read"),
        ({"have": {}, "add": {"name": "x"}}, "the question can't be read"),
        ({"have": {}, "who": {"name": "stranger"}}, "is called 'stranger'"),
        ({"have": {}, "who": None}, "is called"),
    ],
)
def test_the_other_end_answers_only_this_question(
    notes: World, asked: dict[str, Any], answer: str
) -> None:
    add(notes.place, "first")
    call = ["env", f"HOME={notes.place.home}", sys.executable, "-c"]
    call += [test_shared_get.HARNESS, "commits", "notes"]
    question = {"v": shared_notes.VERSION, "who": shared.me(notes.one.config)} | asked
    said = f"harness-commits {json.dumps(question)}\n".encode()
    done = subprocess.run(call, input=said, capture_output=True, timeout=30)
    assert not done.returncode and answer in done.stdout.decode()
    assert b"first" not in done.stdout


@pytest.mark.parametrize(
    "change",
    [
        {"notes": [["../../x.md", "0" * 64, 1, 1, None]], "sends": []},
        {"notes": [["x.md", "no number", 1, 1, None]]},
        {"notes": [["x.md", "0" * 64, 1 << 40, 1, None]], "sends": ["x.md"]},
        {"notes": [["x.md", "0" * 64, -1, 1, None]], "sends": ["x.md"]},
        {"notes": [["x.md", "0" * 64, "1", 1, None]]},
        {"notes": 7},
        {"sends": ["not-listed.md"]},
        {"at": "yesterday"},
        {"added": {"code": "\x1b[31mred"}},
        {"added": {"name": "../x.md"}},
        {"added": {"name": "x.md", "beside": ["\x1b[31m.md"]}},
    ],
)
def test_nothing_that_the_place_says_is_taken_as_it_comes(
    notes: World, change: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    add(notes.place, "second")
    heard, was = shared_get.heard, copy(notes)

    def false(*asked: Any) -> Any:
        return heard(*asked) | json.loads(json.dumps(change))

    notes.one.patch.setattr("harness_core.shared_notes.heard", false)
    capsys.readouterr()
    assert add(notes.one, "third") == 1
    said = capsys.readouterr()
    assert "its answer can't be read" in said.err and "\x1b" not in said.err + said.out
    assert copy(notes) == was and current(notes) == {"first.md": True}


def test_only_the_very_text_that_was_screened_is_kept(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The number of a note and its text come one after the other, and somebody can have changed it in between."""
    add(notes.place, "first")
    heard = shared_get.heard

    def false(*asked: Any) -> Any:
        said = heard(*asked)
        said["notes"] = [[rel, "0" * 64, *more] for rel, _, *more in said["notes"]]
        return said

    notes.one.patch.setattr("harness_core.shared_notes.heard", false)
    with pytest.raises(shared.No, match="what came is not what it has screened"):
        visit(notes)
    assert not copy(notes)
    capsys.readouterr()
    assert memory(notes.one, "find", "first") == 0
    assert "No note matched" in capsys.readouterr().out


def test_a_visit_between_reading_and_judging_hides_no_note(notes: World) -> None:
    add(notes.place, "first", "One state\n")
    visit(notes)
    config = notes.one.config
    gate = sharing.screen(config, stores.copy_store(config))
    old = copy(notes)["first.md"]
    there = notes.place.config.memory_dir / "machine/notes/first.md"
    there.write_bytes(old.replace(b"One", b"Another"))
    visit(notes)
    new = copy(notes)["first.md"]
    assert old != new
    note = reading.read(old.decode(), file="first.md").note
    assert [gate.passes("first.md", x, note) for x in (old, new, old + b"x")] == [
        *(True, True),
        False,
    ]


def test_the_place_leaves_a_secret_the_first_time(notes: World) -> None:
    add(notes.place, "first")
    heard, times = shared_get.heard, [1]

    def first(*asked: Any) -> Any:
        times[0] -= 1
        if times[0] >= 0:
            raise shared.Again("it has just left a new secret on one")
        return heard(*asked)

    notes.one.patch.setattr("harness_core.shared_notes.heard", first)
    visit(notes)
    assert current(notes) == {"first.md": True}
    times[0] = 9
    with pytest.raises(shared.Again):
        visit(notes)
    assert times[0] == 7


def test_without_a_place_nothing_is_different(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.one.config.host_toml.unlink()
    assert add(world.one, "first") == 1
    said = capsys.readouterr()
    assert "memory_private_list_required" in said.out + said.err
    assert memory(world.one, "status") == 0
    out = capsys.readouterr().out
    assert "from place" not in out and "asked" not in out and not world.lines
    assert not paths.resolve().memory_dir.joinpath("machine/copy").exists()
    with pytest.raises(HarnessError):
        stores.usable(stores.copy_store(world.one.config))
