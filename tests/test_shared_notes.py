"""What everybody should know is written once, and every machine has it. With invented machines and notes."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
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
from harness_core.memory import ask, folders, notice, stores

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


def ago(text: str) -> str:
    """The same however long this machine took."""
    return re.sub(r"\b\d+ min\b", "N min", text)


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


def gone(machine: Machine, name: str, why: str = "It is over", *more: str) -> int:
    return memory(machine, "retire", name, "--reason", why, *more)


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
    out = ago(capsys.readouterr().out)
    here = stores.copy_folder(notes.one.config) / "milestones.md"
    assert f"feedback  2026-09-21  {here}  (machine-wide, from place, N min ago)" in out
    # The line at the start of a session, and what a program gets.
    hint = notice.hint(notes.one.config, notes.one.root)
    assert hint.endswith(" 1 of them are for all machines, from place.")
    assert memory(notes.one, "find", "milestone", "--json") == 0
    item = json.loads(capsys.readouterr().out)["results"][0]
    assert item["from"] == "place" and time.time() - item["asked_at"] < 3600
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
    out = ago(capsys.readouterr().out)
    assert "  one has not asked yet\n  two has not asked yet\n" in out
    visit(notes)
    memory(notes.place, "status")
    out = ago(capsys.readouterr().out)
    assert "  one has all of them, N min ago\n  two has not asked yet\n" in out
    add(notes.place, "another")
    capsys.readouterr()
    memory(notes.place, "status")
    assert "  one has an earlier state, N min ago\n" in ago(capsys.readouterr().out)
    memory(notes.one, "status")
    out = ago(capsys.readouterr().out)
    assert "machine-wide notes from place: " in out
    assert "asked place successfully: N min ago" in out and "has not" not in out


def test_what_is_retired_replaced_or_no_longer_passes_goes_there_too(
    notes: World,
) -> None:
    for name in "old", "over", "partner":
        assert add(notes.place, name) == 0
    visit(notes)
    assert current(notes) == {"old.md": True, "over.md": True, "partner.md": True}
    assert gone(notes.place, "over") == 0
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
    for first in f"replaced: {here}.", "was recorded already":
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
    question: dict[str, Any] = about | {
        "have": [],
        "add": draft | {"body": text, "seen": ""},
    }
    call = ["env", f"HOME={notes.place.home}", sys.executable, "-c"]
    call += [test_shared_get.HARNESS, "commits", "notes"]
    raw = f"harness-commits {json.dumps(question)}\n".encode()
    done = subprocess.run(call, input=raw, capture_output=True, timeout=120)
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
    out = ago(capsys.readouterr().out)
    assert "first.md" in out and "second.md" not in out
    assert "place keeps the notes of all machines, and has given none for N min" in out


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


def test_a_visit_that_is_cut_off_anywhere_has_changed_nothing(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every step that writes fails once. Until the last one the copy is what it was, with its true age."""
    for name in "stays", "partner", "over", "good":
        add(notes.place, name)
    gone(notes.place, "over")
    visit(notes)
    was = {"stays.md": True, "partner.md": True, "over.md": False, "good.md": True}
    assert current(notes) == was
    # What comes now: one taken back, one retired, one that no longer passes, a new one, and one that took over from a good
    # one by mistake and was retired.
    memory(notes.place, "retire", "over", "--back")
    gone(notes.place, "stays")
    add(notes.place, "comes")
    add(notes.place, "a-mistake", "", "--replaces", "good")
    gone(notes.place, "a-mistake")
    notes.place.config.leak_denylist.write_text("partner\n")
    end = {"stays.md": False, "over.md": True, "comes.md": True, "good.md": True}
    end |= {"a-mistake.md": False}
    said = stores.copy_folder(notes.one.config).parent / "said.json"
    row = json.loads(said.read_text())
    said.write_text(json.dumps(row | {"at": row["at"] - 2 * 86400}))
    copied, saved = said.parent, said.parent.with_name("saved")
    shutil.copytree(copied, saved, symlinks=True)
    left, broke = [0], list[str]()

    def breaks(module: Any, name: str) -> None:
        real = getattr(module, name)

        def call(*a: Any, **k: Any) -> Any:
            left[0] -= 1
            if left[0] == 0:
                broke.append(name)
                raise OSError("no power")
            return real(*a, **k)

        notes.one.patch.setattr(module, name, call)

    breaks(files, "atomic_write")
    names = "link", "utime", "symlink", "replace", "fsync"
    for name in names:
        breaks(os, name)
    changed = 0
    for step in range(1, 60):
        shutil.rmtree(copied)
        shutil.copytree(saved, copied, symlinks=True)
        left[0] = step
        try:
            visit(notes)
        except OSError, HarnessError:
            left[0] = 0
        if left[0] > 0:
            break
        left[0] = 0
        now = json.loads(said.read_text())
        changed += now["notes"] != row["notes"]
        assert current(notes) == (end if changed else was)
        assert changed or now["at"] == row["at"] - 2 * 86400
        if step == 1:
            capsys.readouterr()
            assert memory(notes.one, "find", "good") == 0
            assert "has given none for 2 days" in capsys.readouterr().out
    else:
        pytest.fail("it never came through")
    left[0] = 0
    assert {*broke} == {"atomic_write", *names} and changed
    assert current(notes) == end and {*copy(notes)} == {*end}


def test_a_first_visit_that_is_cut_off_shows_nothing_and_goes_on_where_it_was(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "a-old")
    add(notes.place, "z-new", "", "--replaces", "a-old")
    exactly, got = shared_notes._exactly, list[int]()  # pyright: ignore[reportPrivateUsage]

    def breaks(fd: int, size: int) -> bytes:
        got.append(size)
        if len(got) == 2:
            raise shared.No("the line broke off")
        return exactly(fd, size)

    notes.one.patch.setattr(shared_notes, "_exactly", breaks)
    with pytest.raises(shared.No):
        visit(notes)
    assert not copy(notes)
    capsys.readouterr()
    # Nothing is known here yet, and nobody may take that for a no.
    assert memory(notes.one, "find", "old") == 1
    out = capsys.readouterr().out
    assert "No full answer." in out and "has given none ever: the line broke" in out
    visit(notes)
    assert len(got) == 3, "the first text came twice"
    assert current(notes) == {"a-old.md": False, "z-new.md": True}


def test_whoever_asks_during_a_visit_gets_one_whole_state(notes: World) -> None:
    config, place = notes.one.config, notes.place
    first = place.config.memory_dir / "machine/notes/n00.md"
    add(place, "n00", "State 0\n")
    for n in range(1, 25):
        (first.parent / f"n{n:02}.md").write_bytes(first.read_bytes())
    odd, seen, ends = list[Any](), set[int](), threading.Event()

    def reads() -> None:
        while not ends.wait(0.002):
            store = stores.copy_store(config)
            looked = ask.look(config, store)
            if not store.present:
                continue
            seen.add(len(looked.notes))
            good = looked.steady and not looked.withheld and len(looked.notes) >= 25
            wrong = [x.rel for x in looked.notes if x.current is (x.rel[0] == "a")]
            texts = {x.sha for x in looked.notes if x.rel[0] == "n"}
            if not good or wrong or len(texts) != 1:
                odd.append((good, wrong, len(texts)))

    readers = [threading.Thread(target=reads) for _ in range(2)]
    for reader in readers:
        reader.start()
    try:
        visit(notes)
        for n in range(1, 4):
            for file in first.parent.glob("n*.md"):
                text = file.read_text()
                file.write_text(text.replace(f"State {n - 1}", f"State {n}"))
            # New, and already retired when it comes.
            add(place, f"a{n}")
            gone(place, f"a{n}")
            visit(notes)
    finally:
        ends.set()
        for reader in readers:
            reader.join()
    assert not odd and seen <= {25, 26, 27, 28}
    assert b"State 3" in copy(notes)["n24.md"]


def test_what_somebody_has_found_can_still_be_read_after_the_next_visit(
    notes: World,
) -> None:
    """A long search began before two visits, and a path was printed yesterday."""
    config = notes.one.config
    add(notes.place, "first", "One state\n")
    visit(notes)
    store, path = stores.copy_store(config), stores.copy_folder(config) / "first.md"
    there = notes.place.config.memory_dir / "machine/notes/first.md"
    for old_, new in ("One", "Two"), ("Two", "Three"):
        there.write_text(there.read_text().replace(old_, new))
        visit(notes)
    assert "Three state" in path.read_text()
    old = ask.look(config, store)
    assert old.steady and not old.withheld and "One state" in old.notes[0].note.body
    assert old.notes[0].path == path and path.read_bytes() == there.read_bytes()
    # Only for so long as somebody can still be at it.
    folders_ = [x for x in path.parent.parent.glob("state-*") if x.is_dir()]
    assert len(folders_) == 3
    for folder in folders_:
        os.utime(folder, (1, 1))
    visit(notes)
    left = [x for x in path.parent.parent.glob("state-*")]
    assert left == [path.parent.resolve()] and path.exists()


def test_a_note_that_is_taken_back_leaves_the_disk_at_once(notes: World) -> None:
    """Somebody has put a name on the private list, and one note has it. Who is still reading the old state gets the rest."""
    for name in "general", "partner":
        add(notes.place, name)
    visit(notes)
    config = notes.one.config
    top, store = stores.copy_folder(config).parent, stores.copy_store(config)
    add(notes.place, "another")
    visit(notes)
    assert len([*top.glob("state-*/partner.md")]) == 2
    own = stores.copy_folder(config) / "own.md"
    own.write_text("Somebody has put this here\n")
    notes.place.config.leak_denylist.write_text("partner\n")
    since = int(time.time()) - 300
    os.utime(store.folder, (since, since))
    visit(notes)
    assert not [*top.rglob("partner.md")]
    # What is taken out does not keep the rest there any longer.
    assert store.folder.stat().st_mtime == since
    looked = ask.look(config, store)
    assert looked.steady and [x.rel for x in looked.notes] == ["general.md"]
    assert {*copy(notes)} == {"another.md", "general.md", "own.md"}


def test_as_much_as_there_is_comes_with_one_visit(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """More than goes in one answer. A note that is recorded meanwhile is there when the command says so."""
    for n in range(5):
        add(notes.place, f"a{n}", f"{n} " * 400)
    add(notes.place, "x")
    launcher = notes.place.home / ".local/bin/harness"
    small = "from harness_core import shared_notes; shared_notes.MOST = 1500; "
    launcher.write_text(
        launcher.read_text().replace("import sys", f"{small}import sys")
    )
    capsys.readouterr()
    assert add(notes.one, "z-decision") == 0
    here = stores.copy_folder(notes.one.config) / "z-decision.md"
    assert f"recorded: {here}" in capsys.readouterr().out and here.exists()
    assert len(copy(notes)) == 7 and notes.lines > 3
    memory(notes.place, "status")
    assert "  one has all of them" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("change", "why", "lines"),
    [
        ({"more": True}, "sends nothing new", 2),
        ({"sends": []}, "has not sent all", 1),
    ],
)
def test_a_place_that_does_not_send_what_it_names_is_left(
    notes: World, change: dict[str, Any], why: str, lines: int
) -> None:
    add(notes.place, "first")
    heard = shared_get.heard

    def false(*asked: Any) -> Any:
        return heard(*asked) | change

    notes.one.patch.setattr("harness_core.shared_notes.heard", false)
    with pytest.raises(shared.No, match=why):
        visit(notes)
    assert notes.lines == lines and not copy(notes)


def test_nobody_replaces_what_they_have_not_seen(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "deploy")
    visit(notes)
    there = notes.place.config.memory_dir / "machine/notes/deploy.md"
    there.write_text(there.read_text() + "Never on a Friday.\n")
    here = stores.copy_folder(notes.one.config) / "deploy.md"
    capsys.readouterr()
    assert add(notes.one, "deploy-2", "", "--replaces", str(here)) == 1
    said = capsys.readouterr()
    assert "memory_note_changed" in said.out + said.err
    # It came with the answer, so it can be looked at now. Then the same command is right.
    assert "Never on a Friday" in here.read_text()
    assert current(notes) == {"deploy.md": True}
    assert add(notes.one, "deploy-2", "", "--replaces", str(here)) == 0
    assert current(notes) == {"deploy.md": False, "deploy-2.md": True}
    # One that is so new that it has not come yet is fetched first. One that is nowhere is said.
    add(notes.place, "newest")
    assert add(notes.one, "newer", "", "--replaces", "newest") == 0
    capsys.readouterr()
    assert add(notes.one, "newer-2", "", "--replaces", "nowhere") == 1
    said = capsys.readouterr()
    assert "memory_note_not_found" in said.out + said.err


def test_a_second_answer_says_all_that_the_first_one_would_have_said(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two replace the same note, and the answer to the second one gets lost."""
    add(notes.place, "base")
    visit(notes)
    folder = stores.copy_folder(notes.one.config)
    add(notes.place, "from-two", "", "--replaces", "base")
    capsys.readouterr()
    for first in "recorded: ", "was recorded already: ":
        assert add(notes.one, "from-one", "", "--replaces", "base") == 0
        out = capsys.readouterr().out
        assert out.startswith(first + str(folder / "from-one.md"))
        assert f"replaced: {folder / 'base.md'}." in out
        assert f"note: {folder / 'from-two.md'} had already taken over" in out
    # The old one was changed afterwards, so it is current again, and nobody hears that it was replaced.
    there = notes.place.config.memory_dir / "machine/notes/base.md"
    there.write_text(there.read_text() + "One more thing.\n")
    assert add(notes.one, "from-one", "", "--replaces", "base") == 1
    out = capsys.readouterr().out
    assert "was recorded already" in out and "not replaced: one of the two" in out


def test_what_would_not_go_to_all_is_not_recorded_for_another_machine(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    there = notes.place.config.memory_dir / "machine/notes"
    draft = {"name": "x", "description": "x", "type": "user", "replaces": ""}
    draft |= {"seen": "", "body": "The password is hunter2-Xy9!\n"}
    place = shared.place(notes.one.config)
    assert place
    # An older harness does not know yet that such a line stays, and sends it.
    said = shared_notes.visit(notes.one.config, place, wait=5, add=draft)
    assert said["added"]["code"] == "memory_note_stays"
    # Two words of the list with something between them that the line only shows when it is read.
    notes.place.config.leak_denylist.write_text("Zorblatt Industries\n")
    draft |= {"body": "", "description": "About Zorblatt\tIndustries"}
    said = shared_notes.visit(notes.one.config, place, wait=5, add=draft)
    assert said["added"]["code"] == "memory_note_not_shareable"
    assert said["added"]["detail"] == {"in": "description"}
    assert not [*there.glob("*.md")]
    # A list that can't be read is not told by its line.
    notes.place.config.leak_denylist.write_text("\n" * 16 + "re:({w}\n")
    with pytest.raises(shared.No, match="can't answer \\(leak_") as caught:
        shared_notes.visit(
            notes.one.config, place, wait=5, add={**draft, "description": "x"}
        )
    assert "17" not in str(caught.value)


def test_a_note_that_was_recorded_and_is_held_back_is_said(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its list can have got a new line between the two steps."""
    heard = shared_get.heard

    def false(*asked: Any) -> Any:
        nothing: dict[str, Any] = {"notes": [], "sends": []}
        return heard(*asked) | nothing

    notes.one.patch.setattr("harness_core.shared_notes.heard", false)
    assert add(notes.one, "first") == 1
    said = capsys.readouterr()
    assert "memory_note_withheld machine=place" in said.out + said.err
    assert "recorded:" not in said.out


def test_of_two_names_that_are_one_file_elsewhere_only_one_goes(notes: World) -> None:
    add(notes.place, "rules")
    there = notes.place.config.memory_dir / "machine/notes"
    (there / "RULES.md").write_text((there / "rules.md").read_text())
    visit(notes)
    assert [*copy(notes)] == ["RULES.md"]


def marks(world: World) -> list[Path]:
    return [*world.place.config.memory_dir.glob("machine/notes/.harness/retired/*")]


def test_a_note_is_retired_and_taken_back_from_any_machine(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in "first", "second":
        add(notes.place, name)
    visit(notes)
    there = notes.place.config.memory_dir / "machine/notes/first.md"
    here, was = stores.copy_folder(notes.one.config) / "first.md", there.read_bytes()
    notes.one.patch.setenv("T3CODE_THREAD_ID", "mcp:the-one")
    notes.one.patch.setenv("CLAUDECODE", "1")
    capsys.readouterr()
    assert gone(notes.one, str(here), "The server is another one now") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [
        f"retired: {here}. It stays there and is no longer given as current",
        f"to take it back: harness memory retire {here} --back",
    ]
    assert "The other machines get it within 5 minutes" in lines[2]
    assert current(notes) == {"first.md": False, "second.md": True}
    assert there.read_bytes() == was and there.stat().st_mtime_ns
    # Who it was, from where and why stands with the note on every machine, for whoever misses it.
    who = " by claude on one, because: The server is another one now"
    way = 't3_thread_send(threadId="mcp:the-one", environmentId="environment-one")'
    for machine in notes.place, notes.one:
        memory(machine, "find", "first", "--archived")
        out = capsys.readouterr().out
        assert re.search(rf"retired on \d{{4}}-\d\d-\d\d{who}\n", out), out
        assert f"whoever retired it can be asked: `{way}`" in out
        memory(machine, "status")
        assert f"{who}: " in capsys.readouterr().out
    assert memory(notes.one, "find", "first", "--archived", "--json") == 0
    row = json.loads(capsys.readouterr().out)["results"][0]["retired"]
    assert row["machine"] == "one" and row["thread"] == "mcp:the-one"
    # A second one hears who was first, and nothing changes.
    assert gone(notes.place, "first", "For another reason") == 0
    out = capsys.readouterr().out
    assert out.startswith(f"was retired already{who}: {there}.") and way in out
    assert memory(notes.one, "retire", "first", "--back") == 0
    assert f"taken back: {here}. It is current\n" in capsys.readouterr().out
    assert current(notes) == {"first.md": True, "second.md": True}
    assert not marks(notes) and there.read_bytes() == was
    assert memory(notes.one, "retire", "first", "--back") == 0
    assert "was not retired by name" in capsys.readouterr().out


def test_a_machine_wide_note_is_retired_with_a_reason_that_all_may_read(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    lines = notes.lines
    capsys.readouterr()
    for machine in notes.place, notes.one:
        assert memory(machine, "retire", "first") == 1
        said = capsys.readouterr()
        assert "memory_reason_missing" in said.err and "--reason TEXT" in said.err
        for why, code in (
            ("One line\nand another", "memory_reason_invalid"),
            ("x" * 201, "memory_reason_invalid"),
            ("The password is hunter2-Xy9!", "memory_reason_has_credential"),
        ):
            assert gone(machine, "first", why) == 1
            assert code in capsys.readouterr().err
    assert notes.lines == lines, "nothing of it has left this machine"
    for machine in notes.place, notes.one:
        assert gone(machine, "first", f"{NAME} wants it so") == 1
        said = capsys.readouterr()
        assert "memory_reason_not_shareable" in said.err
        assert "Zorblatt" not in said.out + said.err
    assert not marks(notes) and current(notes) == {"first.md": True}
    # A name that comes on the list later is in no answer any more. The note stays retired.
    assert gone(notes.one, "first", "The partner is gone") == 0
    notes.place.config.leak_denylist.write_text(f"{NAME}\npartner\n")
    visit(notes)
    capsys.readouterr()
    for machine in notes.place, notes.one:
        memory(machine, "find", "first", "--archived")
        out = capsys.readouterr().out
        assert "retired on" in out and "partner" not in out
    copied = stores.copy_folder(notes.one.config).parent
    newest = [x for x in copied.glob("notes/.harness/retired/*") if x.is_file()]
    assert newest and b"partner" not in newest[0].read_bytes()


def test_what_somebody_has_changed_since_is_not_retired(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "deploy")
    visit(notes)
    there = notes.place.config.memory_dir / "machine/notes/deploy.md"
    there.write_text(there.read_text() + "Never on a Friday.\n")
    capsys.readouterr()
    lines = notes.lines
    assert gone(notes.one, "deploy") == 1
    assert notes.lines == lines + 1, "it knew after the first visit"
    said = capsys.readouterr()
    assert "memory_note_changed" in said.err and "retired: " not in said.out
    # What it says now is here to be read, and holds. Then the same command is right.
    assert b"Never on a Friday" in copy(notes)["deploy.md"]
    assert not marks(notes) and current(notes) == {"deploy.md": True}
    assert gone(notes.one, "deploy") == 0
    there.write_text(there.read_text() + "Nor on a Sunday.\n")
    # Saved again it is current again. Then there is nothing to take back.
    assert memory(notes.one, "retire", "deploy", "--back") == 1
    assert "memory_note_changed" in capsys.readouterr().err
    assert current(notes) == {"deploy.md": True}


@pytest.mark.parametrize("back", [False, True])
def test_a_place_that_is_away_has_retired_nothing_and_that_is_said(
    notes: World, back: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    if back:
        gone(notes.place, "first")
    visit(notes)
    asked = ("--back",) if back else ("--reason", "It is over")
    seen = folders.sha256(copy(notes)["first.md"])[:12]
    notes.reached("sh", "-c", "exit 255")
    lines = notes.lines
    capsys.readouterr()
    assert memory(notes.one, "retire", "first", *asked) == 1
    said = capsys.readouterr()
    what = "taken back" if back else "retired"
    known = (
        f"no connection. So nothing was {what}. Run it again later, with --seen {seen}."
    )
    assert known in said.err
    assert "memory_place_no_answer" in said.err and not said.out
    assert notes.lines == lines + 1, "it was asked for nothing after that"
    assert current(notes) == {"first.md": not back}


def test_an_answer_that_gets_lost_is_no_success_and_the_next_one_says_it(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    heard = shared_get.heard

    def lost(line: Any, config: Any, place: Any, question: Any) -> Any:
        said = heard(line, config, place, question)
        if question.get("retire"):
            raise shared.No("the line broke off")
        return said

    notes.one.patch.setattr("harness_core.shared_notes.heard", lost)
    capsys.readouterr()
    assert gone(notes.one, "first") == 1
    said = capsys.readouterr()
    assert "So nobody knows whether the note was retired" in said.err and not said.out
    notes.one.patch.setattr("harness_core.shared_notes.heard", heard)
    assert gone(notes.one, "first") == 0
    out = capsys.readouterr().out
    assert out.startswith("was retired already by a person at a terminal on one, bec")


def test_a_change_between_the_two_visits_is_seen_by_the_place(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "deploy")
    visit(notes)
    there = notes.place.config.memory_dir / "machine/notes/deploy.md"
    heard = shared_get.heard

    def busy(line: Any, config: Any, place: Any, question: Any) -> Any:
        if question.get("retire"):
            there.write_text(there.read_text() + "Never on a Friday.\n")
        return heard(line, config, place, question)

    notes.one.patch.setattr("harness_core.shared_notes.heard", busy)
    capsys.readouterr()
    assert gone(notes.one, "deploy") == 1
    said = capsys.readouterr()
    assert "memory_note_changed" in said.err and not said.out
    assert not marks(notes) and current(notes) == {"deploy.md": True}


@pytest.mark.parametrize("what", ["retire", "replace"])
def test_a_command_that_is_repeated_is_about_the_text_that_was_seen(
    notes: World, what: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """It fails, somebody changes the note, and the copy has that by the time it is run again. Nobody here has read it."""
    add(notes.place, "deploy")
    visit(notes)
    seen = folders.sha256(copy(notes)["deploy.md"])[:12]

    def again(*more: str) -> int:
        if what == "retire":
            return gone(notes.one, "deploy", "It is over", *more)
        return add(notes.one, "deploy-2", "", "--replaces", "deploy", *more)

    heard = shared_get.heard

    def lost(line: Any, config: Any, place: Any, question: Any) -> Any:
        if question.get("retire") or question.get("add"):
            raise shared.No("the line broke off")
        return heard(line, config, place, question)

    notes.one.patch.setattr("harness_core.shared_notes.heard", lost)
    capsys.readouterr()
    assert again() == 1
    assert f"with --seen {seen}." in capsys.readouterr().err
    notes.one.patch.setattr("harness_core.shared_notes.heard", heard)
    there = notes.place.config.memory_dir / "machine/notes/deploy.md"
    there.write_text(there.read_text() + "Never on a Friday.\n")
    visit(notes)
    assert again("--seen", seen) == 1
    assert "memory_note_changed" in capsys.readouterr().err
    assert current(notes) == {"deploy.md": True} and not marks(notes)
    # Whoever has read the new one says so, by the number that `find` gives.
    memory(notes.one, "find", "deploy", "--json")
    number = json.loads(capsys.readouterr().out)["results"][0]["number"]
    assert again("--seen", number[:8]) == 0
    assert current(notes)["deploy.md"] is False


def test_what_others_do_meanwhile_is_not_said_to_be_the_work_of_this_command(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in "good", "other", "early":
        add(notes.place, name)
    add(notes.place, "wrong", "", "--replaces", "good")
    add(notes.place, "late", "", "--replaces", "early")
    visit(notes)
    heard, first = shared_get.heard, list[str]()

    def busy(line: Any, config: Any, place: Any, question: Any) -> Any:
        if question.get("retire") and first:
            gone(notes.place, first.pop())
            notes.one.here()
        return heard(line, config, place, question)

    notes.one.patch.setattr("harness_core.shared_notes.heard", busy)
    folder = stores.copy_folder(notes.one.config)
    # Between the first visit and the request somebody retires another note.
    first.append("other")
    capsys.readouterr()
    assert gone(notes.one, "wrong", "It was a mistake") == 0
    out = capsys.readouterr().out.split("retired: ")[-1]
    assert out.startswith(str(folder / "wrong.md"))
    assert (
        f"current again, because nothing takes its place now: {folder}/good.md" in out
    )
    assert "other.md" not in out and "no longer current" not in out
    # Or this very one: then it was their work that the old one holds again.
    first.append("late")
    assert gone(notes.one, "late", "It was a mistake", "--json") == 0
    said = json.loads("{" + capsys.readouterr().out.split("\n{", 1)[1])
    assert said["changed"] is False and said["current_again"] == []
    assert current(notes)["early.md"] is True


def test_no_older_state_keeps_what_may_not_be_said_any_more(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in "first", "second", "third":
        add(notes.place, name)
    gone(notes.place, "first", "The partner stopped using this")
    gone(notes.place, "second", "The partner moved on")
    gone(notes.place, "third", "The partner knows better")
    visit(notes)
    config = notes.one.config
    top, old = stores.copy_folder(config).parent, stores.copy_store(config)
    notes.place.config.leak_denylist.write_text(f"{NAME}\npartner\n")
    # The place knows at once that the other machine still has it, although no note has changed.
    capsys.readouterr()
    memory(notes.place, "status")
    assert "  one has an earlier state" in capsys.readouterr().out
    # One of them says something else by now, and so it holds.
    third = notes.place.config.memory_dir / "machine/notes/third.md"
    third.write_text(third.read_text() + "And more.\n")
    visit(notes)
    held = [x for x in top.rglob("*") if x.is_file() and b"partner" in x.read_bytes()]
    assert not held
    memory(notes.place, "status")
    assert "  one has all of them" in capsys.readouterr().out
    # Whoever still reads the older state finds the same notes retired as before.
    looked = ask.look(config, old)
    assert looked.steady and not any(x.current for x in looked.notes)
    assert {x.rel for x in looked.notes} == {"first.md", "second.md", "third.md"}
    assert current(notes)["third.md"] is True


def test_a_reason_that_a_later_rule_takes_for_a_credential_is_not_given(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    gone(notes.place, "first")
    [mark] = marks(notes)
    row = json.loads(mark.read_text())
    mark.write_text(json.dumps(row | {"why": "The password is hunter2-Xy9!"}))
    visit(notes)
    [copied] = stores.copy_folder(notes.one.config).glob(".harness/retired/*")
    assert "hunter2" not in copied.read_text() and copied.read_text() != ""
    for machine in notes.place, notes.one:
        memory(machine, "find", "first", "--archived")
        out = capsys.readouterr().out
        assert "retired on" in out and "hunter2" not in out


def test_of_two_machines_at_the_same_moment_one_retires_it(notes: World) -> None:
    add(notes.place, "first")
    visit(notes)
    sha = folders.sha256(copy(notes)["first.md"])
    call = ["env", f"HOME={notes.place.home}", sys.executable, "-c"]
    call += [test_shared_get.HARNESS, "commits", "notes"]

    def asks(machine: Machine) -> Any:
        name = machine.name
        form = {"name": "first.md", "seen": sha, "back": "", "why": f"By {name}"}
        form |= {"by": name, "thread": f"t-{name}", "environment": f"e-{name}"}
        about = {"v": shared_notes.VERSION, "who": shared.me(machine.config)}
        # Which machine it is, nobody can say of themselves.
        question: dict[str, Any] = {**about, "have": [], "retire": form}
        raw = f"harness-commits {json.dumps(question)}\n".encode()
        done = subprocess.run(call, input=raw, capture_output=True, timeout=120)
        said, _ = json.JSONDecoder().raw_decode(done.stdout.decode()[16:])
        # An older harness over here knows five things of a note, and passes over what stands beside them.
        assert {len(row) for row in said["notes"]} == {5}
        return said["retired"]["changed"], said["marks"]["first.md"]

    with ThreadPoolExecutor(2) as pool:
        said = [*pool.map(asks, (notes.one, notes.two))]
    assert sorted(changed for changed, _ in said) == [False, True]
    won = next(row for changed, row in said if changed)
    assert all(row == won for _, row in said) and len(marks(notes)) == 1
    name = won["machine"]
    assert won == {
        **{"by": name, "machine": name, "why": f"By {name}"},
        **{"thread": f"t-{name}", "environment": f"e-{name}"},
    }


def test_the_way_back_after_somebody_has_replaced_it_meanwhile(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "good")
    visit(notes)
    assert gone(notes.one, "good") == 0
    assert add(notes.place, "other") == 0
    assert add(notes.place, "wrong", "", "--replaces", "good") == 0
    visit(notes)
    # What somebody else does in the meantime is not said to be the work of this command.
    assert gone(notes.place, "other") == 0
    capsys.readouterr()
    assert memory(notes.one, "retire", "good", "--back") == 0
    out = capsys.readouterr().out
    assert "other.md" not in out
    folder = stores.copy_folder(notes.one.config)
    assert f"It is still not current: replaced by {folder / 'wrong.md'}" in out
    assert "to make it current: harness memory retire --reason WHY, for wrong.md" in out
    # That is how an agent makes its own mistake good, on whichever machine it is.
    assert gone(notes.one, "wrong", "It was a mistake") == 0
    out = capsys.readouterr().out
    assert (
        f"current again, because nothing takes its place now: {folder / 'good.md'}"
        in out
    )
    assert current(notes) == {"good.md": True, "wrong.md": False, "other.md": False}


def test_a_place_with_an_older_harness_is_no_success(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    add(notes.place, "over")
    gone(notes.place, "over")
    # That one made its marks empty.
    for mark in marks(notes):
        mark.write_bytes(b"")
    heard = shared_get.heard

    def older(line: Any, config: Any, place: Any, question: Any) -> Any:
        known = {k: v for k, v in question.items() if k != "retire"}
        said = heard(line, config, place, known)
        return {k: v for k, v in said.items() if k != "marks"}

    notes.one.patch.setattr("harness_core.shared_notes.heard", older)
    visit(notes)
    capsys.readouterr()
    assert gone(notes.one, "first") == 1
    said = capsys.readouterr()
    assert "memory_place_too_old machine=place" in said.err and not said.out
    assert "so nothing was retired or taken back" in said.err
    assert current(notes) == {"first.md": True, "over.md": False}
    for machine in notes.place, notes.one:
        memory(machine, "find", "over", "--archived")
        assert re.search(r"retired on [\d-]+\n", capsys.readouterr().out)
    # An empty one is taken back like any other.
    notes.one.patch.setattr("harness_core.shared_notes.heard", heard)
    assert memory(notes.one, "retire", "over", "--back") == 0
    assert current(notes) == {"first.md": True, "over.md": True}


def test_without_a_place_nothing_is_retired_in_a_copy(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    toml = notes.one.config.host_toml
    toml.write_text(toml.read_text().replace("commits = true\n", ""))
    capsys.readouterr()
    assert gone(notes.one, "first") == 1
    said = capsys.readouterr()
    assert "memory_note_elsewhere machine=place" in said.err
    assert "nothing was retired or taken back" in said.err
    assert current(notes) == {"first.md": True}


def test_a_machine_that_becomes_the_place_has_every_note_once(
    notes: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add(notes.place, "first")
    visit(notes)
    copied = copy(notes)
    toml = notes.one.config.host_toml
    was = toml.read_text()
    # Nobody keeps them any more: what is here is given, and it is said that nothing new comes.
    toml.write_text(was.replace("commits = true\n", ""))
    capsys.readouterr()
    assert memory(notes.one, "find", "first") == 0
    assert "no machine is set any more to keep them" in capsys.readouterr().out
    toml.write_text(was.replace("[machines.place]", "[machines.hub]"))
    capsys.readouterr()
    assert memory(notes.one, "find", "first") == 0
    out = capsys.readouterr().out
    assert "from place" in out and "now hub is set to keep them, and has not" in out
    # This machine does it now, and has them all itself.
    toml.write_text(was)
    notes.called(notes.one, "place")
    own = notes.one.config.memory_dir / "machine/notes"
    own.mkdir(parents=True, mode=0o700)
    (own / "first.md").write_bytes(copied["first.md"])
    notes.one.config.ensure_config_dir(notes.one.config.config)
    notes.one.config.leak_denylist.write_text(f"{NAME}\n")
    capsys.readouterr()
    assert memory(notes.one, "find", "first", "--json") == 0
    results = json.loads(capsys.readouterr().out)["results"]
    assert [one["path"] for one in results] == [str(own / "first.md")]


def test_the_doctor_says_when_nothing_has_come_for_days(notes: World) -> None:
    add(notes.place, "first")
    visit(notes)
    config, root = notes.one.config, notes.one.root
    said = stores.copy_folder(config).parent / "said.json"
    row = json.loads(said.read_text()) | {"why": "no connection"}
    for days, good in (0, True), (3, False):
        old = {"at": time.time() - days * 86400 - 60}
        said.write_text(json.dumps(row | old))
        found = notice.health(config, root, "claude")
        assert found and found.good is good
        assert ("has given none for 3 days: no connection" in found.message) is not good


@pytest.mark.parametrize(
    ("asked", "answer"),
    [
        ({"v": 99}, "has another version of this"),
        ({}, "the question can't be read"),
        ({"have": {}}, "the question can't be read"),
        ({"have": [7]}, "the question can't be read"),
        ({"have": [], "add": {"name": "x"}}, "the question can't be read"),
        ({"have": [], "add": 7}, "the question can't be read"),
        ({"have": [], "who": {"name": "stranger"}}, "is called 'stranger'"),
        ({"have": [], "who": None}, "is called"),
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
    done = subprocess.run(call, input=said, capture_output=True, timeout=120)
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
        {"added": {"name": "../x.md", "again": False}},
        {"added": {"name": "x.md"}},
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
    assert memory(notes.one, "find", "first") == 1
    assert "No full answer." in capsys.readouterr().out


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
