"""The generated start map: what it says, how much it may say, and that no file ever goes for it.
Every note and name here is synthetic."""

import dataclasses
import os
from pathlib import Path

import pytest

from harness_core import files, paths
from harness_core.clock import ManualClock
from harness_core.errors import HarnessError
from harness_core.memory import (
    folders,
    index,
    notes,
    policy,
    record,
    retire,
    startmap,
    stores,
    write,
)

T0 = 1_800_000_000
CLOCK = ManualClock(T0 * 10**9)
OPTED = policy.MemoryPolicy(generated_map=True)
HAND = "- [Build cache](build-cache.md) — written by hand\n"


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(config: paths.HarnessPaths, tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.Store("project", folder, True, rules=OPTED)


def note(
    store: stores.Store,
    name: str,
    kind: str,
    *,
    age: int = 0,
    links: int = 0,
    description: str = "",
) -> None:
    body = "\n".join(f"- [[topic-{n}]]" for n in range(links))
    path = store.folder / f"{name}.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description or 'About ' + name}\nmetadata:\n  type: {kind}\n"
        f"---\n\n{body}\n"
    )
    os.utime(path, (T0 - age, T0 - age))


def built(config: paths.HarnessPaths, store: stores.Store) -> tuple[str, int, int]:
    retired = record.load(config, store).retired
    with index.Index(config, store, retired=retired) as cache:
        cache.look()
        before = cache.statements
        text, named = startmap.build(cache, store.rules)
        return text, named, cache.statements - before


def test_the_map_says_how_to_ask_and_names_the_notes_to_start_from_in_order(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "older-feedback", "feedback", age=500)
    note(store, "newer-reference", "reference", age=100)
    note(store, "status-now", "project")
    note(store, "small-list", "project", links=10)
    note(store, "big-list", "reference", links=30)
    note(store, "who-they-are", "user", age=900, description="Prefers   short\tanswers")
    text, named, statements = built(config, store)
    lines = text.splitlines()
    assert notes.is_generated(text) and lines[0].startswith(notes.MAP_MARK)
    assert "`harness memory find WORDS`" in text and "`harness memory add " in text
    assert (
        "- 6 note(s): user 1, feedback 1, project 2, reference 2. Newest: 2027-01-15."
        in lines
    )
    start = lines.index("## A few to start from")
    assert lines[start + 2 :] == [
        "- [who-they-are](who-they-are.md) — Prefers short answers",
        "- [big-list](big-list.md) — About big-list",
        "- [small-list](small-list.md) — About small-list",
        "- [newer-reference](newer-reference.md) — About newer-reference",
        "- [older-feedback](older-feedback.md) — About older-feedback",
        "- … and 1 more: ask.",
    ]
    assert named == 5 and statements == 3


@pytest.mark.parametrize("budget", [512, 1024, 2048, 20_000])
def test_the_map_never_passes_its_budget_and_costs_the_same_at_any_size(
    config: paths.HarnessPaths, tmp_path: Path, budget: int
) -> None:
    rules = policy.MemoryPolicy(generated_map=True, map_bytes=budget)
    seen: list[int] = []
    for size in (0, 1, 600):
        folder = tmp_path / f"memory-{size}"
        folder.mkdir()
        store = stores.Store("project", folder, True, rules=rules)
        for n in range(size):
            note(store, f"rule-{n:04}", "feedback", age=n, description="é" * 300)
        if not size:
            note(store, "only", "project")
        text, named, statements = built(config, store)
        assert len(text.encode()) <= budget, (size, len(text.encode()))
        assert statements == 3 and notes.is_generated(text)
        assert "`harness memory find WORDS`" in text
        if size == 600:
            # The smallest budget holds little more than how to ask; a larger one names what fits.
            assert (named == 0) if budget == 512 else (0 < named < 600)
            if named:
                assert f"- … and {600 - named:,} more: ask." in text
        seen.append(named)
    assert seen[0] == 0 and seen[1] <= 1


def test_how_to_ask_fits_the_smallest_budget_and_an_impossible_one_is_said_not_cut() -> (
    None
):
    kinds = ("user", "feedback", "project", "reference", "unknown")
    huge: dict[str, int] = {kind: 9_999_999 for kind in kinds}
    smallest = policy.MAP_BYTES[0]
    text, named = startmap.compose(huge, "2026-12-21", [], budget=smallest)
    assert len(text.encode()) <= smallest and named == 0
    with pytest.raises(HarnessError) as caught:
        startmap.compose(huge, "2026-12-21", [], budget=100)
    assert caught.value.code == "memory_map_over_budget"


def test_an_edited_map_counts_as_hand_written() -> None:
    text = notes.sealed("# Notes\n\n- one line\n")
    assert notes.is_generated(text)
    assert not notes.is_generated(text + "- a line added by hand\n")
    assert not notes.is_generated(text.replace("one line", "another"))
    assert not notes.is_generated("# An index kept by hand\n")
    assert not notes.is_generated("")


def put(config: paths.HarnessPaths, store: stores.Store) -> startmap.Written:
    """What `harness memory map --write` does, each time a second later."""
    CLOCK.advance(1)
    with record.writing(config, store) as writer:
        return startmap.write(config, writer, clock=CLOCK)


def follow(config: paths.HarnessPaths, store: stores.Store) -> startmap.Written | None:
    """What `add` and `retire` do once their own work is done."""
    with record.writing(config, store) as writer:
        return startmap.follow(config, writer, clock=CLOCK)


def restore(config: paths.HarnessPaths, store: stores.Store) -> startmap.Restored:
    with record.writing(config, store):
        return startmap.restore(store, clock=CLOCK)


def beside(store: stores.Store, where: str) -> list[str]:
    """What the files in one part of the harness's corner say."""
    folder = store.folder / folders.AREA / where
    return [p.read_text() for p in sorted(folder.iterdir())] if folder.is_dir() else []


def test_an_index_kept_by_hand_is_the_very_file_that_is_kept_and_comes_back(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.folder / notes.INDEX_NAME
    index_file.write_bytes(HAND.encode() + b"\r\n\xff")
    index_file.chmod(0o640)
    was = index_file.stat()
    done = put(config, store)
    assert done.changed and done.was == "by_hand" and done.kept is not None
    assert notes.is_generated(index_file.read_text())
    assert index_file.stat().st_mode & 0o777 == 0o640
    # Not a copy: the same file under another name, so there is no moment and no way to lose a byte of it.
    assert (done.kept.stat().st_ino, done.kept.stat().st_mtime_ns) == (
        was.st_ino,
        was.st_mtime_ns,
    )
    assert done.kept.parent == store.folder / index.KEPT
    assert not put(config, store).changed
    back = restore(config, store)
    assert index_file.read_bytes() == HAND.encode() + b"\r\n\xff"
    assert (back.source, back.until, back.kept) == (done.kept, "2027-01-15", None)
    assert restore(config, store).source == done.kept  # once more changes nothing
    assert put(config, store).changed and len(list(done.kept.parent.iterdir())) == 2


def test_a_save_through_a_file_that_was_open_all_the_while_is_not_lost(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.folder / notes.INDEX_NAME
    index_file.write_text(HAND)
    with open(index_file, "a") as handle:
        put(config, store)
        handle.write("lateviolet\n")
        handle.flush()
        os.fsync(handle.fileno())
    assert beside(store, "kept") == [HAND + "lateviolet\n"]
    # The same for a map that somebody has open: no map is ever removed either.
    with open(index_file, "a") as handle:
        note(store, "another", "feedback")
        assert follow(config, store) and handle.write("latewombat\n")
    (kept,) = beside(store, "maps")
    assert kept.endswith("latewombat\n")
    assert restore(config, store) and index_file.read_text() == HAND + "lateviolet\n"


def test_a_kept_file_that_somebody_damaged_costs_no_other_version(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.folder / notes.INDEX_NAME
    index_file.write_text(HAND)
    first = put(config, store).kept
    restore(config, store)
    assert first is not None
    first.write_text("damaged\n")
    # The same original still stands there. It is kept again, beside the damaged file, not taken for it.
    second = put(config, store).kept
    assert second is not None and second.read_text() == HAND
    assert first.read_text() == "damaged\n"
    assert restore(config, store).source == second and index_file.read_text() == HAND


def test_the_map_follows_only_while_nobody_edited_it(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    index_file = store.folder / notes.INDEX_NAME
    draft = write.Draft("who", "Prefers tea", "user")
    first = write.add(config, store, draft, clock=CLOCK)
    assert first.map and first.map.changed and "Prefers tea" in index_file.read_text()
    # Claude Code tells its sessions to add a line there.
    edited = index_file.read_text() + "- [My topic](my-topic.md) — by a session\n"
    index_file.write_text(edited)
    second = write.add(config, store, dataclasses.replace(draft, name="who-2"))
    assert second.path.is_file() and index_file.read_text() == edited
    assert second.map == startmap.Written(
        False, was="edited", failed="memory_map_edited"
    )
    # Whoever asks for the map gets it, and is told where the edited one is.
    done = put(config, store)
    assert done.changed and done.was == "edited" and done.kept is not None
    assert done.kept.read_text() == edited and "who-2" in index_file.read_text()
    index_file.write_text(HAND)
    third = write.add(config, store, dataclasses.replace(draft, name="who-3"))
    assert third.map and third.map.failed == "memory_map_by_hand"
    assert index_file.read_text() == HAND


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize("theirs", [HAND, "edited"])
def test_a_save_between_the_look_and_the_exchange(
    config: paths.HarnessPaths,
    store: stores.Store,
    monkeypatch: pytest.MonkeyPatch,
    asked: bool,
    theirs: str,
) -> None:
    """Whoever asked for the map gets it. A command that only follows puts theirs back."""
    note(store, "build-cache", "feedback")
    put(config, store)
    index_file = store.folder / notes.INDEX_NAME
    said = theirs if theirs == HAND else index_file.read_text() + "- a line\n"
    note(store, "another", "feedback")
    real = files.atomic_write

    def meanwhile(path: Path, data: bytes, **how: int) -> bool:
        done = real(path, data, **how)  # pyright: ignore[reportArgumentType]
        if folders.AREA in path.parts:
            index_file.write_text(said)
        return done

    monkeypatch.setattr(files, "atomic_write", meanwhile)
    if asked:
        done = put(config, store)
        assert done.changed and done.kept and done.kept.read_text() == said
        assert notes.is_generated(index_file.read_text())
        # An index kept by hand is found among those, whatever stood there a moment before.
        assert beside(store, "kept") == ([HAND] if said == HAND else [])
    else:
        done = follow(config, store)
        assert done == startmap.Written(
            False, was=done.was if done else "missing", failed="memory_map_changed"
        )
        assert index_file.read_text() == said


def test_the_map_is_made_from_what_is_there_when_it_is_written(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two commands at once: the later one sees the note of the other, because it looks after it has the lock."""
    note(store, "first", "user")
    real = files.exclusive_lock
    done: list[bool] = []

    def other_first(path: Path, **how: float) -> object:
        if not done:
            done.append(True)
            write.add(config, store, write.Draft("garden", "violetpearl", "user"))
        return real(path, **how)

    monkeypatch.setattr(files, "exclusive_lock", other_first)
    put(config, store)
    text = (store.folder / notes.INDEX_NAME).read_text()
    assert "violetpearl" in text and text == built(config, store)[0]


@pytest.mark.parametrize("kind", ["link", "folder", "large"])
def test_an_index_file_that_is_no_plain_file_is_left_alone(
    config: paths.HarnessPaths, store: stores.Store, tmp_path: Path, kind: str
) -> None:
    rules = dataclasses.replace(OPTED, max_note_bytes=4096)
    store = dataclasses.replace(store, rules=rules)
    index_file = store.folder / notes.INDEX_NAME
    if kind == "link":
        (tmp_path / "elsewhere.md").write_text(HAND)
        index_file.symlink_to(tmp_path / "elsewhere.md")
    elif kind == "folder":
        index_file.mkdir()
    else:
        index_file.write_text("x" * 5000)
    before = index_file.lstat()
    for act in (put, restore):
        with pytest.raises(HarnessError) as caught:
            act(config, store)
        assert caught.value.code in ("memory_map_unwritable", "memory_map_no_history")
    # The note is recorded all the same.
    done = write.add(config, store, write.Draft("pool", "The pool is 20", "feedback"))
    assert done.path.is_file() and done.map
    assert done.map.failed == "memory_map_unwritable"
    assert index_file.lstat() == before


def test_a_link_put_there_in_the_same_moment_is_not_followed(
    config: paths.HarnessPaths,
    store: stores.Store,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note(store, "build-cache", "feedback")
    put(config, store)
    note(store, "another", "feedback")
    outside = tmp_path / "outside.md"
    outside.write_text("somebody else's\n")
    index_file = store.folder / notes.INDEX_NAME
    real = files.atomic_write

    def meanwhile(path: Path, data: bytes, **how: int) -> bool:
        done = real(path, data, **how)  # pyright: ignore[reportArgumentType]
        if folders.AREA in path.parts:
            index_file.unlink()
            index_file.symlink_to(outside)
        return done

    monkeypatch.setattr(files, "atomic_write", meanwhile)
    done = follow(config, store)
    assert done and done.failed == "memory_map_changed" and index_file.is_symlink()
    assert outside.read_text() == "somebody else's\n"


def test_an_index_kept_by_hand_since_is_never_replaced_by_an_older_one(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.folder / notes.INDEX_NAME
    index_file.write_text(HAND)
    put(config, store)
    index_file.write_text("- a newer one\n")
    with pytest.raises(HarnessError) as caught:
        restore(config, store)
    assert caught.value.code == "memory_map_not_generated"
    assert index_file.read_text() == "- a newer one\n"
    # Where none stands there any more, the kept one comes back.
    index_file.unlink()
    assert restore(config, store).kept is None and index_file.read_text() == HAND


def test_going_back_never_returns_a_map_and_keeps_an_edited_one(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.folder / notes.INDEX_NAME
    index_file.write_text(HAND)
    put(config, store)
    edited = index_file.read_text() + "- a line\n"
    index_file.write_text(edited)
    # A command that was stopped before the exchange leaves its map among the kept files.
    stray = store.folder / index.KEPT / "99991231T000000.000Z-0a0a0a0a.txt"
    stray.write_text(notes.sealed("a map\n"))
    back = restore(config, store)
    assert index_file.read_text() == HAND and back.kept is not None
    assert back.kept.read_text() == edited


def test_nothing_is_written_without_the_opt_in_and_nothing_comes_from_nothing(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.folder / notes.INDEX_NAME
    index_file.write_text(HAND)
    plain = dataclasses.replace(store, rules=policy.MemoryPolicy())
    assert follow(config, plain) is None
    with pytest.raises(HarnessError) as caught:
        put(config, plain)
    assert caught.value.code == "memory_map_not_opted_in"
    with pytest.raises(HarnessError) as caught:
        restore(config, store)
    assert caught.value.code == "memory_map_no_history"
    # Machine-wide notes have no start map, whatever the workspace says that asks for them.
    assert follow(config, dataclasses.replace(store, scope="machine")) is None
    assert index_file.read_text() == HAND and not (store.folder / folders.AREA).exists()


def test_a_folder_with_no_index_gets_one_and_a_full_disk_fails_no_note(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_file = store.folder / notes.INDEX_NAME
    real = files.atomic_write

    def full(path: Path, data: bytes, **how: int) -> bool:
        if path == index_file:
            raise HarnessError("file_no_space")
        return real(path, data, **how)  # pyright: ignore[reportArgumentType]

    with monkeypatch.context() as patched:
        patched.setattr(files, "atomic_write", full)
        draft = write.Draft("pool", "The pool is 20", "feedback")
        done = write.add(config, store, draft)
    assert done.path.is_file() and done.map and done.map.failed == "file_no_space"
    assert not index_file.exists()
    assert put(config, store).changed and "The pool is 20" in index_file.read_text()


def test_a_retired_note_is_not_on_the_map(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "old-rule", "feedback")
    note(store, "new-rule", "feedback")
    with record.writing(config, store) as writer:
        retire.apply(writer, "run-1", [retire.one(store, "old-rule")])
    text, named, statements = built(config, store)
    assert "old-rule" not in text and "- 1 note(s): feedback 1." in text
    assert (named, statements) == (1, 3)
