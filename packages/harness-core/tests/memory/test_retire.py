"""Saying of one note that it no longer holds. Every note is invented."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any, cast

import pytest

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import ask, folders, notes, retire, stores


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(tmp_path: Path) -> stores.Store:
    folder = tmp_path / "memory"
    folder.mkdir()
    (folder / "plan.md").write_text("# The plan\n\norchard\n")
    return stores.Store("project", folder, True)


def past(config: paths.HarnessPaths, store: stores.Store) -> list[str]:
    return [seen.rel for seen in ask.look(config, store).notes if not seen.current]


def sha(store: stores.Store, rel: str) -> str:
    return folders.sha256((store.folder / rel).read_bytes())


def marks(store: stores.Store) -> list[Path]:
    return list((store.folder / folders.AREA / folders.MARKS).glob("*"))


def test_a_note_is_retired_and_taken_back_and_its_file_is_never_touched(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    path = store.folder / "plan.md"
    before = (path.read_bytes(), folders.signature(path.stat()))
    was = sha(store, "plan.md")
    assert not retire.take(store, "plan.md", was) and not marks(store)
    for _ in range(2):
        assert retire.put(store, "plan.md", was)
        assert not retire.put(store, "plan.md", was)  # it was retired already
        assert past(config, store) == ["plan.md"]
        (mark,) = marks(store)
        assert mark.stat().st_mode & 0o777 == 0o600
        assert retire.record(json.loads(mark.read_text())) == retire.Record()
        assert retire.take(store, "plan.md", was)
        assert not retire.take(store, "plan.md", was)
        assert past(config, store) == [] and not marks(store)
    assert (path.read_bytes(), folders.signature(path.stat())) == before


def test_it_is_about_this_name_with_this_content_and_about_nothing_else(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    path = store.folder / "plan.md"
    text = path.read_text()
    (store.folder / "copy.md").write_text(text)
    retire.put(store, "plan.md", sha(store, "plan.md"))
    assert past(config, store) == ["plan.md"]
    path.write_text(text.replace("orchard", "meadow"))
    assert past(config, store) == []
    # The same bytes under the same name are the same version.
    path.write_text(text)
    assert past(config, store) == ["plan.md"]
    # Without the mark there is a note too many, never one too few. So it is for a copy that has only the notes.
    marks(store)[0].unlink()
    assert past(config, store) == []


def test_many_at_once_retire_it_once(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    was = sha(store, "plan.md")
    with ThreadPoolExecutor(8) as pool:
        for change in (retire.put, retire.take):
            running = [pool.submit(change, store, "plan.md", was) for _ in range(8)]
            assert sorted(one.result() for one in running) == [False] * 7 + [True]
    assert past(config, store) == [] and not marks(store)


def test_who_retires_and_who_takes_back_at_once_do_not_disturb_each_other(
    store: stores.Store,
) -> None:
    was = sha(store, "plan.md")
    ends = time.monotonic() + 1

    def go(change: Any) -> int:
        done = 0
        while time.monotonic() < ends:
            done += change(store, "plan.md", was)
        return done

    with ThreadPoolExecutor(4) as pool:
        made = [pool.submit(go, one) for one in (retire.put, retire.take) * 2]
        put, taken, more, less = (one.result() for one in made)
    left = put + more - taken - less
    assert put + more > 10 and left == len(marks(store)) <= 1
    corner = store.folder / folders.AREA / folders.MARKS
    assert len([*corner.iterdir()]) == left, "something was left behind"


def test_one_caller_takes_it_back_where_every_deletion_succeeds(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS lets several callers delete one file, and tells each of them that it did. Here all eight have seen the mark
    before the first one goes on."""
    was = sha(store, "plan.md")
    assert retire.put(store, "plan.md", was)
    name, all_saw_it = marks(store)[0].name, Barrier(8, timeout=30)
    opens, unlink = os.open, os.unlink

    def seen(path: Any, *flags: Any, **how: Any) -> int:
        opened = opens(path, *flags, **how)
        if path == name:
            all_saw_it.wait()
        return opened

    def deleted(path: Any, **how: Any) -> None:
        try:
            unlink(path, **how)
        except FileNotFoundError:
            pass

    monkeypatch.setattr(os, "open", seen)
    monkeypatch.setattr(os, "unlink", deleted)
    with ThreadPoolExecutor(8) as pool:
        asked = [pool.submit(retire.take, store, "plan.md", was) for _ in range(8)]
        assert sorted(one.result() for one in asked) == [False] * 7 + [True]
    assert past(config, store) == [] and not marks(store)


def test_one_that_somebody_else_takes_back_at_that_moment_is_no_fault(
    store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    was = sha(store, "plan.md")
    assert retire.put(store, "plan.md", was)
    inside = cast(Any, retire)
    read, mine = inside._read, marks(store)[0]

    def late(where: int, name: str) -> Any:
        mine.unlink()
        return read(where, name)

    monkeypatch.setattr(retire, "_read", late)
    assert not retire.take(store, "plan.md", was) and not marks(store)


def test_one_that_is_taken_back_and_retired_again_at_that_moment_is_no_fault(
    store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three at once: this one takes it back, another one was quicker, and a third one retires it anew."""
    was = sha(store, "plan.md")
    assert retire.put(store, "plan.md", was)
    mine, opens = marks(store)[0], os.open

    def late(path: Any, *flags: Any, **how: Any) -> int:
        if path != mine.name:
            return opens(path, *flags, **how)
        monkeypatch.setattr(os, "open", opens)
        mine.unlink()
        try:
            return opens(path, *flags, **how)
        finally:
            assert retire.put(store, "plan.md", was, retire.Record(by="the third"))

    monkeypatch.setattr(os, "open", late)
    assert not retire.take(store, "plan.md", was)
    assert retire.record(json.loads(mine.read_text())) == retire.Record("the third")


def test_a_link_a_folder_or_a_pipe_in_place_of_a_mark_is_not_taken_away(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    was = sha(store, "plan.md")
    assert retire.put(store, "plan.md", was)
    (mine,) = marks(store)
    real = mine.rename(mine.with_name("real"))
    foreign: tuple[tuple[Callable[[], None], Callable[[], None]], ...] = (
        (lambda: mine.symlink_to(real), mine.unlink),
        (mine.mkdir, mine.rmdir),
        (lambda: os.mkfifo(mine), mine.unlink),
    )
    for makes, removes in foreign:
        makes()
        with pytest.raises(HarnessError, match="memory_mark_not_ours"):
            retire.take(store, "plan.md", was)
        assert not retire.put(store, "plan.md", was) and mine in marks(store)
        assert ask.look(config, store).steady
        removes()
    # An older harness made it empty, and that is one of ours.
    mine.touch()
    assert retire.take(store, "plan.md", was) and marks(store) == [real]


def test_what_a_killed_command_leaves_is_no_mark_and_goes_with_the_next_one(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    killed = """
import os, sys
from pathlib import Path
from harness_core.memory import retire, stores
os.unlink = lambda *_, **__: os._exit(9)
retire.take(stores.Store("project", Path(sys.argv[1]), True), "plan.md", sys.argv[2])
"""
    was = sha(store, "plan.md")
    for left in (1, 2):
        assert retire.put(store, "plan.md", was)
        command = [sys.executable, "-c", killed, str(store.folder), was]
        assert subprocess.run(command, check=False, timeout=60).returncode == 9
        # It is taken back, and nobody is told that he did it a second time.
        assert past(config, store) == [] and len(marks(store)) == left
        assert not retire.take(store, "plan.md", was)
    assert retire.put(store, "plan.md", was) and past(config, store) == ["plan.md"]
    assert retire.take(store, "plan.md", was) and not marks(store)


def test_somebody_else_may_delete_what_is_left_first(
    store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever takes another note back at the same moment deletes every renamed file, this one too."""
    was, unlink = sha(store, "plan.md"), os.unlink
    assert retire.put(store, "plan.md", was)

    def second(path: Any, **how: Any) -> None:
        unlink(path, **how)
        unlink(path, **how)

    monkeypatch.setattr(os, "unlink", second)
    assert retire.take(store, "plan.md", was) and not marks(store)


def test_what_stands_in_a_mark_is_only_shown_as_far_as_it_fits_a_line() -> None:
    said = {"by": "claude", "environment": "e-1", "thread": "mcp:1", "machine": "one"}
    found = retire.record({**said, "why": "It is\x1b[31m over", "later": 1})
    assert found and found.why == "It is [31m over" and found.thread == "mcp:1"
    assert found.said == " by claude on one, because: It is [31m over"
    # What could end the command that is made of an address is no address.
    odd = retire.record({**said, "why": "", "thread": '1", x="'})
    assert odd and not odd.thread and not odd.environment
    many: list[object] = [7, [], {}, {**said, "why": 7}, {**said, "why": "x" * 401}]
    for wrong in many:
        assert retire.record(wrong) is None
    assert retire.Record().said == ""


def test_only_its_own_file_is_ever_removed(store: stores.Store) -> None:
    was = sha(store, "plan.md")
    retire.put(store, "plan.md", was)
    (mark,) = marks(store)
    others = [mark.with_name("empty"), mark.with_name(f"{mark.name}.{'0' * 16}")]
    others[0].touch()
    others[1].write_text("somebody's words\n")
    assert retire.take(store, "plan.md", was)
    assert sorted(marks(store)) == sorted(others)
    retire.put(store, "plan.md", was)
    mark.write_text("somebody's words\n")
    with pytest.raises(HarnessError) as caught:
        retire.take(store, "plan.md", was)
    assert caught.value.code == "memory_mark_not_ours" and mark.exists()


def test_a_long_name_and_a_name_of_odd_bytes_can_be_retired(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    (store.folder / ("n" * 251 + ".md")).write_text("long\n")
    with open(os.fsencode(store.folder) + b"/caf\xe9 [1].md", "wb") as handle:
        handle.write(b"odd\n")
    seen = ask.look(config, store).notes
    assert len(seen) == 3
    for one in seen:
        assert retire.put(store, one.rel, one.sha)
    assert len(past(config, store)) == 3


def test_something_else_in_place_of_the_corner_is_left_alone(
    config: paths.HarnessPaths, store: stores.Store, tmp_path: Path
) -> None:
    was = sha(store, "plan.md")
    (tmp_path / "elsewhere").mkdir()
    (store.folder / folders.AREA).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(HarnessError) as caught:
        retire.put(store, "plan.md", was)
    assert caught.value.code == "memory_corner_unusable"
    assert not list((tmp_path / "elsewhere").iterdir()) and past(config, store) == []


@pytest.mark.parametrize("given", ["plan", "plan.md", "./plan.md", "{folder}/plan.md"])
def test_a_note_is_named_by_its_path_or_its_file_name(
    config: paths.HarnessPaths, store: stores.Store, given: str
) -> None:
    rel, file = retire.inside(config, store, given.format(folder=store.folder))
    assert rel == "plan.md" and file.sha == sha(store, "plan.md")
    assert retire.stands(config, store, rel, file.sha)
    assert not retire.stands(config, store, rel, "x")


@pytest.mark.parametrize(
    ("given", "reason"),
    [
        ("../outside", "outside_store"),
        ("/tmp/outside.md", "outside_store"),
        ("MEMORY.md", "not_a_plain_note"),
        (".harness/retired/x", "not_a_plain_note"),
        ("api-token-rotation", "not_a_plain_note"),
        ("linked", "no_such_note"),
        ("folder", "no_such_note"),
        ("missing", "no_such_note"),
    ],
)
def test_what_is_not_a_plain_note_in_the_store_is_not_found(
    config: paths.HarnessPaths, store: stores.Store, given: str, reason: str
) -> None:
    (store.folder / "linked.md").symlink_to(store.folder / "plan.md")
    (store.folder / "folder.md").mkdir()
    with pytest.raises(HarnessError) as caught:
        retire.inside(config, store, given)
    assert caught.value.code == "memory_note_not_found"
    assert caught.value.detail["reason"] == reason


def test_the_lines_of_an_index_that_lead_to_a_note(store: stores.Store) -> None:
    assert retire.pointing(store, ["plan.md"]) == ()
    (store.folder / notes.INDEX_NAME).write_text(
        "# Index\n- [the plan](plan.md)\n- [[plan]] and [[other]]\n- [other](other.md)\n"
    )
    assert retire.pointing(store, ["plan.md"]) == (2, 3)
    assert retire.pointing(store, []) == ()
