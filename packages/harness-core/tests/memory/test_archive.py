"""A file is removed only while it is still the one that was seen. Every file here is synthetic."""

import ast
import os
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import archive, policy, retire, startmap, stores

RULES = policy.MemoryPolicy(generated_map=True)


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(config: paths.HarnessPaths, tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.project_stores(config, tmp_path, RULES, explicit=folder)[0][0]


def test_a_removal_leaves_whatever_took_the_name(tmp_path: Path) -> None:
    path, moved = tmp_path / "note.md", tmp_path / "moved.md"
    path.write_text("ours")
    seen = os.lstat(path)
    path.rename(moved)
    path.write_text("someone's")
    with pytest.raises(HarnessError) as caught:
        archive.drop(path, seen)
    assert caught.value.code == "file_identity_changed"
    assert (path.read_text(), moved.read_text()) == ("someone's", "ours")
    # A second name nobody spoke of is not ours to decide about either. With it named, one name goes.
    other = tmp_path / "elsewhere" / "second.md"
    other.parent.mkdir()
    os.link(moved, other)
    with pytest.raises(HarnessError):
        archive.drop(moved, seen)
    with pytest.raises(HarnessError):
        archive.drop(moved, seen, kept_as=path)  # that is another file
    archive.drop(moved, seen, kept_as=other)
    assert not moved.exists() and other.read_text() == "ours"


def test_a_folder_that_became_a_link_is_not_followed(tmp_path: Path) -> None:
    folder, away = tmp_path / "memory", tmp_path / "away"
    folder.mkdir()
    (folder / "note.md").write_text("ours")
    seen = os.lstat(folder / "note.md")
    folder.rename(away)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "note.md").write_text("theirs")
    folder.symlink_to(elsewhere)
    with pytest.raises(HarnessError):
        archive.drop(folder / "note.md", seen)
    assert (elsewhere / "note.md").read_text() == "theirs"


def test_every_removal_of_the_package_goes_through_it() -> None:
    """The one other place removes an unreadable cache and says so."""
    package = Path(str(archive.__file__)).parent
    found: list[str] = []
    for file in sorted(package.glob("*.py")):
        lines = file.read_text().split("\n")
        for node in ast.walk(ast.parse("\n".join(lines))):
            if isinstance(node, ast.Attribute) and node.attr in (
                "unlink",
                "remove",
                "rmdir",
                "rmtree",
                "removedirs",
            ):
                above = lines[node.lineno - 2]
                if "harness: allow-private-unlink " not in above:
                    found.append(f"{file.name}:{node.lineno}")
    assert found == []


def test_putting_back_that_stopped_between_its_two_steps_is_finished_already(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the note stands under its name again, the run may stop before the archived name goes."""
    old = store.real / "old-status.md"
    old.write_text(
        "---\nname: old-status\ndescription: OBSOLETE step\nmetadata:\n  type: project\n---\nText\n"
    )
    before = old.read_bytes()
    info = old.stat()
    move = retire.Move(
        "old-status.md", "labelled", info.st_size, info.st_mtime_ns, "old-status"
    )
    plan = retire.Plan(1, (move,), {}, (), {"old-status.md": frozenset({"old-status"})})
    run = archive.Run.create(config, tool="harness memory retire", days=60)
    retire.apply(config, store, plan, run, limit=1 << 20)
    assert not old.exists()

    def stops(*_: object, **__: object) -> None:
        raise OSError("the machine went down")

    with monkeypatch.context() as patched:
        patched.setattr(archive, "drop", stops)
        with pytest.raises(OSError):
            retire.undo(config, run, [store], limit=1 << 20, apply=True)
    assert old.read_bytes() == before
    done = retire.undo(config, run, [store], limit=1 << 20, apply=True)
    assert (done.already, done.left, done.restored) == (1, [], [])
    assert old.read_bytes() == before


def test_a_save_into_the_file_that_was_just_replaced_is_kept(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A program that had the index file open can write into it after the start map took its name."""
    index_file = store.real / "MEMORY.md"
    index_file.write_text("- a line kept by hand\n")
    real = archive.swap_in

    with index_file.open("a") as held:

        def another_program_saves(*args: object, **kwargs: object) -> Path | None:
            aside = real(*args, **kwargs)  # type: ignore[arg-type]
            held.write("- saved a moment later\n")
            held.flush()
            return aside

        monkeypatch.setattr(archive, "swap_in", another_program_saves)
        text = startmap.sealed("the map\n")
        with pytest.raises(HarnessError) as caught:
            startmap.write(config, store, RULES, text, 0)
    assert caught.value.code == "memory_file_changed_twice"
    assert index_file.read_text() == text
    (aside,) = [p for p in store.real.iterdir() if ".replaced-" in p.name]
    assert aside.read_text().endswith("- saved a moment later\n")
