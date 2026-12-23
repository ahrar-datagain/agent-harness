"""Saying of one note that it no longer holds. Every note is invented."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
        assert mark.stat().st_size == 0 and mark.stat().st_mode & 0o777 == 0o600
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


def test_only_its_own_empty_file_is_ever_removed(store: stores.Store) -> None:
    was = sha(store, "plan.md")
    retire.put(store, "plan.md", was)
    (mark,) = marks(store)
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
