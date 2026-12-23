"""Which notes are retired: a small file in two places, and what happens when one of them, or both, is gone. Every note and
name here is synthetic."""

import json
import os
from pathlib import Path

import pytest

from harness_core import files, paths
from harness_core.clock import ManualClock
from harness_core.errors import HarnessError
from harness_core.memory import folders, record, stores

CLOCK = ManualClock(1_796_180_894_129_000_000)


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.Store("project", folder, True)


def note(store: stores.Store, name: str, text: str = "text\n") -> record.Version:
    (store.folder / name).write_text(text)
    return name, folders.sha256(text.encode())


def copies(config: paths.HarnessPaths, store: stores.Store) -> tuple[Path, Path]:
    first = config.config / "memory" / f"{store.id}.json"
    return first, config.memory_dir / "stores" / store.id / "retired.json"


def add(config: paths.HarnessPaths, store: stores.Store, *rows: record.Row) -> str:
    with record.writing(config, store, clock=CLOCK) as writer:
        writer.add(rows)
        return writer.half


def retired(config: paths.HarnessPaths, store: stores.Store) -> list[str]:
    return sorted(name for name, _ in record.load(config, store).retired)


def row(
    version: record.Version,
    run: str = "run-1",
    *,
    why: str = "status",
    by: str = "",
    by_sha: str = "",
) -> record.Row:
    return record.Row("retired", run, *version, why=why, by=by, by_sha=by_sha)


def test_a_store_without_a_record_has_nothing_retired_and_gets_no_file(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "a.md")
    known = record.load(config, store)
    assert known == record.Record() and not known.lost and not known.retired
    assert [p.name for p in store.folder.iterdir()] == ["a.md"]
    assert not config.memory_dir.exists() and not config.config.exists()
    add(config, store)  # nothing to say, nothing written
    assert [p.name for p in store.folder.iterdir()] == ["a.md"]


def test_no_note_is_touched_and_a_note_saved_again_is_current(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    a, b = note(store, "a.md"), note(store, "b.md")
    before = {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ctime_ns)
        for p in store.folder.iterdir()
    }
    add(config, store, row(a), row(b))
    assert retired(config, store) == ["a.md", "b.md"]
    after = {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ctime_ns)
        for p in store.folder.iterdir()
        if p.is_file()
    }
    assert after == before
    # The row is about what the note said then. Whoever asks has to compare, which `index.Index` does.
    known = record.load(config, store)
    assert note(store, "a.md", "said anew\n") not in known.retired
    # Going back is one more row, and going forward again another one.
    add(config, store, record.Row("undone", "run-1", *b))
    assert retired(config, store) == ["a.md"]
    add(config, store, row(b, "run-2"))
    known = record.load(config, store)
    assert known.retired[b].run == "run-2" and len(known.rows) == 4
    assert [r.n for r in known.rows] == [1, 2, 3, 4]


def test_a_replacement_counts_from_the_moment_the_new_note_is_there(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    """Whoever stops the command, and wherever: one of the two notes is current, never none."""
    old = note(store, "old.md")
    text = "the new one\n"
    sha = folders.sha256(text.encode())
    add(config, store, row(old, why=record.REPLACED, by="new.md", by_sha=sha))
    # Stopped before the new note: the old one is current. Something else under that name changes nothing.
    assert retired(config, store) == []
    note(store, "new.md", "not what was announced\n")
    assert retired(config, store) == []
    # Stopped after it: the new one took over, although no row says so yet.
    note(store, "new.md", text)
    assert retired(config, store) == ["old.md"]
    assert record.load(config, store).arrived == {"run-1"}
    # The next one who writes says so, and from then on the new note may be edited or retired itself.
    add(config, store, row(note(store, "other.md"), "run-2"))
    note(store, "new.md", "edited since\n")
    known = record.load(config, store)
    assert known.waiting == () and retired(config, store) == ["old.md", "other.md"]


def test_a_new_note_that_never_came_is_given_up_by_the_next_who_writes(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    old = note(store, "old.md")
    text = "late\n"
    sha = folders.sha256(text.encode())
    add(config, store, row(old, why=record.REPLACED, by="new.md", by_sha=sha))
    add(config, store, row(note(store, "other.md"), "run-2"))
    assert [r.op for r in record.load(config, store).rows][1] == "abandoned"
    # A file that appears there later is a new note like any other. The old one stays current.
    note(store, "new.md", text)
    assert retired(config, store) == ["other.md"]


@pytest.mark.parametrize("gone", [0, 1])
@pytest.mark.parametrize("how", ["removed", "damaged", "older"])
def test_one_of_the_two_files_is_enough(
    config: paths.HarnessPaths, store: stores.Store, gone: int, how: str
) -> None:
    a, b = note(store, "a.md"), note(store, "b.md")
    add(config, store, row(a))
    was = copies(config, store)[gone].read_bytes()
    add(config, store, row(b))
    file = copies(config, store)[gone]
    if how == "removed":
        file.unlink()
    else:
        file.write_bytes(b'{"format":1,"rows":[{"op' if how == "damaged" else was)
    known = record.load(config, store)
    assert sorted(known.retired) == [a, b] and not known.lost
    assert known.one_copy is (how != "older")
    # The next row makes both whole again. A damaged file is not written over.
    add(config, store, row(note(store, "c.md"), "run-2"))
    one, two = (path.read_bytes() for path in copies(config, store))
    assert one == two and retired(config, store) == ["a.md", "b.md", "c.md"]
    aside = [p for p in file.parent.iterdir() if ".damaged-" in p.name]
    assert len(aside) == (how == "damaged")
    for path in copies(config, store):
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("how", ["removed", "damaged"])
def test_lost_does_not_look_like_never_used(
    config: paths.HarnessPaths, store: stores.Store, how: str
) -> None:
    a = note(store, "a.md")
    add(config, store, row(a))
    for path in copies(config, store):
        path.unlink() if how == "removed" else path.write_bytes(b"\x00\x01")
    known = record.load(config, store)
    assert known.lost and not known.retired
    with pytest.raises(HarnessError) as caught:
        add(config, store, row(a, "run-2"))
    assert caught.value.code == "memory_record_lost"
    # Until somebody says that all notes count as current from here on.
    with record.writing(config, store, clock=CLOCK) as writer:
        writer.start_anew()
    known = record.load(config, store)
    assert not known.lost and not known.retired and len(known.rows) == 1
    add(config, store, row(a, "run-2"))
    assert retired(config, store) == ["a.md"]


def test_what_a_newer_build_wrote_is_neither_guessed_at_nor_written_over(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    add(config, store, row(note(store, "a.md")))
    rows = json.loads(copies(config, store)[0].read_text())["rows"]
    for newer in (
        {"format": 2, "rows": rows},
        {"format": 1, "rows": [*rows, {"op": "merged", "n": 2}]},
        {"format": 1, "rows": [{**rows[0], "reader": "x"}]},
    ):
        text = json.dumps(newer)
        for path in copies(config, store):
            path.write_text(text)
        for act in (
            lambda: record.load(config, store),
            lambda: add(config, store, row(("b.md", "0"))),
        ):
            with pytest.raises(HarnessError) as caught:
                act()
            assert caught.value.code == "memory_record_newer"
        assert {path.read_text() for path in copies(config, store)} == {text}


def test_a_row_counts_when_only_one_of_the_two_files_could_be_written(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = note(store, "a.md"), note(store, "b.md")
    add(config, store, row(a))
    real = files.atomic_write
    first, second = copies(config, store)

    def full(path: Path, data: bytes, **how: bool) -> bool:
        if path == second:
            raise HarnessError("file_no_space")
        return real(path, data, **how)  # pyright: ignore[reportArgumentType]

    with monkeypatch.context() as patched:
        patched.setattr(files, "atomic_write", full)
        assert add(config, store, row(b)) == "file_no_space"
    assert first.read_bytes() != second.read_bytes()
    assert retired(config, store) == ["a.md", "b.md"]

    def fuller(path: Path, data: bytes, **how: bool) -> bool:
        raise HarnessError("file_no_space")

    # Where neither can be written nothing counts, and that is an error.
    monkeypatch.setattr(files, "atomic_write", fuller)
    with pytest.raises(HarnessError):
        add(config, store, row(note(store, "c.md")))
    assert retired(config, store) == ["a.md", "b.md"]


def test_the_record_costs_the_same_files_for_one_note_and_for_a_thousand(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []
    real = os.open

    def counted(*args: object, **kwargs: object) -> int:
        opened.append(1)
        return real(*args, **kwargs)  # pyright: ignore[reportArgumentType, reportCallIssue]

    seen: list[tuple[int, int]] = []
    for size in (1, 1000):
        rows = [row((f"n-{size}-{i}.md", "0" * 64), f"run-{size}") for i in range(size)]
        with monkeypatch.context() as patched:
            patched.setattr(os, "open", counted)
            opened.clear()
            add(config, store, *rows)
            written = len(opened)
            opened.clear()
            record.load(config, store)
            seen.append((written, len(opened)))
        assert len(record.load(config, store).retired) >= size
    # The first time the two folders and the mark are made.
    assert seen[0][1] == seen[1][1] and seen[1][0] <= seen[0][0]
