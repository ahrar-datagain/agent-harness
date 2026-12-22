"""The walk down from an open folder, and reading a tree through a folder that is already open."""

import errno
import hashlib
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from harness_core import files
from harness_core.errors import HarnessError
from harness_core.skills import tree
from harness_core.skills.manifest import Entry
from harness_core.skills.snapshot import Visit

OPEN = os.O_RDONLY | os.O_DIRECTORY


@contextmanager
def held(folder: Path) -> Generator[int]:
    fd = os.open(folder, OPEN)
    try:
        yield fd
    finally:
        os.close(fd)


def identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def closed(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError as failure:
        return failure.errno == errno.EBADF
    return False


@contextmanager
def nothing_left_open() -> Generator[None]:
    before = set(os.listdir("/proc/self/fd"))
    yield
    assert set(os.listdir("/proc/self/fd")) == before


@pytest.fixture
def nest(tmp_path: Path) -> Path:
    (tmp_path / "a/b/c").mkdir(parents=True)
    (tmp_path / "a/b/c/note.md").write_text("inside")
    return tmp_path


def test_it_opens_each_name_below_the_folder_it_is_lent(nest: Path) -> None:
    with nothing_left_open(), held(nest) as top:
        with tree.below(top, ["a", "b", "c"]) as leaf:
            # Readable: a caller lists it, syncs it and opens files below it.
            assert os.listdir(leaf) == ["note.md"]
            assert identity(os.fstat(leaf)) == identity((nest / "a/b/c").stat())
            os.fsync(leaf)
        # Its own descriptor is closed and the lent one is left as it was.
        assert closed(leaf) and not closed(top)


def test_with_no_names_it_lends_the_same_folder_back(nest: Path) -> None:
    with nothing_left_open(), held(nest) as top:
        with tree.below(top, []) as same:
            assert same == top
        assert not closed(top)


@pytest.mark.parametrize("position", [0, 1, 2])
@pytest.mark.parametrize("state", ["link", "file", "missing"])
def test_a_refusal_says_which_name_and_why(
    nest: Path, tmp_path_factory: pytest.TempPathFactory, position: int, state: str
) -> None:
    names = ["a", "b", "c"]
    at = nest.joinpath(*names[: position + 1])
    aside = tmp_path_factory.mktemp("aside")
    at.rename(aside / "moved")
    if state == "link":
        # It leads to a real folder that holds what was there: only the step is a link.
        at.symlink_to(aside / "moved")
    elif state == "file":
        at.write_text("not a folder")
    with nothing_left_open(), held(nest) as top:
        with pytest.raises(tree.Refused) as caught:
            with tree.below(top, names):
                raise AssertionError("opened")
    refusal = caught.value
    assert refusal.name == names[position]
    assert (
        refusal.why
        == {"link": "link", "file": "not_folder", "missing": "missing"}[state]
    )
    assert isinstance(refusal.error, OSError)
    if state == "missing":
        assert isinstance(refusal.error, FileNotFoundError)
    else:
        assert refusal.error.errno in (errno.ENOTDIR, errno.ELOOP)


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "/", "a\0b"])
def test_only_a_plain_name_is_a_step(nest: Path, name: str) -> None:
    opened: list[object] = []
    real = os.open

    def open_(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(path)
        return real(path, *args, **kwargs)

    with nothing_left_open(), held(nest) as top:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(os, "open", open_)
            with pytest.raises(tree.Refused) as caught:
                with tree.below(top, ["a", name, "c"]):
                    raise AssertionError("opened")
    assert (caught.value.name, caught.value.why, caught.value.error) == (
        name,
        "name",
        None,
    )
    # The name before it was opened and closed again. The refused one was never tried.
    assert opened == ["a"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_folder_that_may_not_be_read_is_a_system_error(nest: Path) -> None:
    (nest / "a/b").chmod(0o000)
    try:
        with nothing_left_open(), held(nest) as top:
            with pytest.raises(tree.Refused) as caught:
                with tree.below(top, ["a", "b", "c"]):
                    raise AssertionError("opened")
    finally:
        (nest / "a/b").chmod(0o700)
    assert (caught.value.name, caught.value.why) == ("b", "error")
    assert isinstance(caught.value.error, PermissionError)


def _owned_by(monkeypatch: pytest.MonkeyPatch, folder: Path, uid: int) -> None:
    """Report another owner for one folder, as `fstat` on its descriptor would."""
    target = identity(folder.stat())
    real = os.fstat

    def fstat(fd: int) -> os.stat_result:
        info = real(fd)
        if identity(info) != target:
            return info
        return os.stat_result((*info[:4], uid, *info[5:]))

    monkeypatch.setattr(os, "fstat", fstat)


def test_the_owner_rule_it_is_given_holds_for_every_name(
    nest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    someone = os.geteuid() + 4242
    with held(nest) as top:
        with tree.below(top, ["a", "b", "c"], owned=True):
            pass
        with monkeypatch.context() as patch, nothing_left_open():
            _owned_by(patch, nest / "a/b", someone)
            with pytest.raises(tree.Refused) as caught:
                with tree.below(top, ["a", "b", "c"], owned=True):
                    raise AssertionError("opened")
            assert (caught.value.name, caught.value.why, caught.value.error) == (
                "b",
                "owner",
                None,
            )
            # No rule asked for, no owner looked at.
            with tree.below(top, ["a", "b", "c"]):
                pass
        with monkeypatch.context() as patch, nothing_left_open():
            # Root's folder passes "the user's or root's" and fails "the user's".
            _owned_by(patch, nest / "a/b", 0)
            with tree.below(top, ["a", "b", "c"], owned=True):
                pass
            if os.geteuid() != 0:
                with pytest.raises(tree.Refused) as caught:
                    with tree.steps(
                        top, ["a", "b", "c"], owner="user", missing="raise"
                    ):
                        raise AssertionError("opened")
                assert (caught.value.name, caught.value.why) == ("b", "owner")


def test_a_missing_name_is_none_where_the_caller_asks_for_that(nest: Path) -> None:
    with nothing_left_open(), held(nest) as top:
        with tree.steps(top, ["a", "gone", "c"], owner="any", missing="none") as leaf:
            assert leaf is None
        with pytest.raises(tree.Refused) as caught:
            with tree.steps(top, ["a", "gone", "c"], owner="any", missing="raise"):
                raise AssertionError("opened")
        assert (caught.value.name, caught.value.why) == ("gone", "missing")
        # Only a missing name is None. A link is refused under either setting.
        (nest / "a/link").symlink_to(nest / "a/b")
        with pytest.raises(tree.Refused) as caught:
            with tree.steps(top, ["a", "link"], owner="any", missing="none"):
                raise AssertionError("opened")
        assert (caught.value.name, caught.value.why) == ("link", "link")


def test_nothing_is_looked_at_before_an_open_that_succeeds(
    nest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looks: list[str] = []
    real = os.stat

    def stat_(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        looks.append(str(path))
        return real(path, *args, **kwargs)

    (nest / "a/link").symlink_to(nest / "a/b")
    with held(nest) as top:
        monkeypatch.setattr(os, "stat", stat_)
        with tree.below(top, ["a", "b", "c"], owned=True):
            pass
        assert looks == []
        with pytest.raises(tree.Refused):
            with tree.below(top, ["a", "link", "c"]):
                raise AssertionError("opened")
        # One look, after the open failed, to tell a link from another non-folder.
        assert looks == ["link"]


def test_what_the_caller_raises_inside_comes_out_as_it_is(nest: Path) -> None:
    class Mine(Exception):
        pass

    for failure in (Mine("mine"), OSError(errno.EIO, "the caller's own")):
        seen: list[int] = []
        with nothing_left_open(), held(nest) as top:
            with pytest.raises(type(failure)) as caught:
                with tree.below(top, ["a", "b"]) as leaf:
                    seen.append(leaf)
                    raise failure
            assert caught.value is failure and closed(seen[0])


def _as_directory(path: Path, *, owned: bool = False) -> tuple[str, object]:
    """`tree.directory` written with the walk: start at the root, word each refusal."""
    root = os.open("/", tree.DIR)
    try:
        with tree.steps(
            root,
            path.absolute().parts[1:],
            owner="user_or_root" if owned else "any",
            missing="raise",
        ) as leaf:
            assert leaf is not None
            return "opened", identity(os.fstat(leaf))
    except tree.Refused as refusal:
        failure = refusal.plain()
        code = failure.code if isinstance(failure, HarnessError) else None
        return type(failure).__name__, code
    finally:
        os.close(root)


def _directory(path: Path, *, owned: bool = False) -> tuple[str, object]:
    try:
        with tree.directory(path, owned=owned) as leaf:
            return "opened", identity(os.fstat(leaf))
    except HarnessError as failure:
        return type(failure).__name__, failure.code
    except OSError as failure:
        return type(failure).__name__, None


def _as_open_dir_below(path: Path, base: Path) -> tuple[str, object]:
    """`files.open_dir_below` written with the walk: the base by its path, then the names below it."""
    try:
        anchor = os.open(base, tree.DIR)
    except FileNotFoundError:
        return "none", None
    try:
        with tree.steps(
            anchor, path.relative_to(base).parts, owner="user", missing="none"
        ) as leaf:
            if leaf is None:
                return "none", None
            return "opened", identity(os.fstat(leaf))
    except tree.Refused as refusal:
        reason = {"link": "symlink", "not_folder": "not_dir", "owner": "owner"}
        return "file_unsafe", reason.get(refusal.why, refusal.why)
    finally:
        os.close(anchor)


def _open_dir_below(path: Path, base: Path) -> tuple[str, object]:
    try:
        with files.open_dir_below(path, base=base) as leaf:
            if leaf is None:
                return "none", None
            return "opened", identity(os.fstat(leaf))
    except HarnessError as failure:
        assert failure.detail is not None
        return failure.code, failure.detail["reason"]


def test_both_existing_walks_can_be_written_with_it(
    nest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither is moved onto it here. This only shows that each could be, state by state."""
    (nest / "a/link").symlink_to(nest / "a/b")
    (nest / "a/file").write_text("x")
    paths = [
        nest / "a/b/c",
        nest / "a/link/c",
        nest / "a/link",
        nest / "a/file/c",
        nest / "a/gone/c",
        nest / "a/b/gone",
    ]
    for path in paths:
        for owned in (False, True):
            assert _as_directory(path, owned=owned) == _directory(path, owned=owned)
        assert _as_open_dir_below(path, nest) == _open_dir_below(path, nest)
    assert _as_directory(nest / "a/../a/b") == _directory(nest / "a/../a/b")
    assert _directory(nest / "a/../a/b") == ("HarnessError", "skill_tree_path")
    with monkeypatch.context() as patch:
        _owned_by(patch, nest / "a/b", os.geteuid() + 4242)
        path = nest / "a/b/c"
        assert _as_directory(path, owned=True) == _directory(path, owned=True)
        assert _directory(path, owned=True) == ("HarnessError", "skill_tree_owner")
        assert _as_open_dir_below(path, nest) == _open_dir_below(path, nest)
        assert _open_dir_below(path, nest) == ("file_unsafe", "owner")


def _entries(folder: Path) -> tuple[Entry, ...]:
    return tuple(
        Entry(
            file.relative_to(folder).as_posix(),
            file.stat().st_size,
            hashlib.sha256(file.read_bytes()).hexdigest(),
        )
        for file in sorted(folder.rglob("*"))
        if file.is_file()
    )


@pytest.fixture
def skill(tmp_path: Path) -> Path:
    folder = tmp_path / "tree/skills/example"
    (folder / "references").mkdir(parents=True)
    (folder / "SKILL.md").write_text("the release's text\n")
    (folder / "references/note.md").write_text("a note\n")
    return folder


def test_a_tree_is_listed_and_read_through_a_folder_that_is_already_open(
    skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_path = tree.inventory(skill)
    whole = tree.read(skill / "references/note.md")
    digest = tree.read(skill / "SKILL.md", digest=True)

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("looked up from the root")

    with nothing_left_open(), held(skill) as at:
        monkeypatch.setattr(tree, "directory", refuse)
        # The path is only a label then: nothing is found by it.
        listed = tree.inventory(Path("/nowhere"), at=at)
        assert list(listed) == list(by_path)
        assert {name: tree.key(info) for name, info in listed.items()} == {
            name: tree.key(info) for name, info in by_path.items()
        }
        assert tree.read(Path("references/note.md"), at=at) == whole
        assert (
            tree.read(Path("SKILL.md"), listed["SKILL.md"], digest=True, at=at)
            == digest
        )


def test_reading_below_an_open_folder_follows_no_link_and_leaves_no_way_out(
    skill: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text("somewhere else")
    (skill / "linked").symlink_to(outside)
    (skill / "alias.md").symlink_to(outside / "note.md")
    with nothing_left_open(), held(skill) as at:
        with pytest.raises(NotADirectoryError):
            tree.read(Path("linked/note.md"), at=at)
        with pytest.raises(OSError) as loop:
            tree.read(Path("alias.md"), at=at)
        assert loop.value.errno in (errno.ELOOP, errno.EMLINK)
        with pytest.raises(FileNotFoundError):
            tree.read(Path("gone/note.md"), at=at)
        for way_out in (Path("../example/SKILL.md"), skill / "SKILL.md"):
            with pytest.raises(HarnessError) as refused:
                tree.read(way_out, at=at)
            assert refused.value.code == "skill_tree_path"


def test_a_comparison_reads_the_folder_it_was_handed_not_the_one_at_its_path(
    skill: Path, tmp_path: Path
) -> None:
    """What was checked is what is compared: no second lookup by name in between."""
    expected = _entries(skill)
    pin = "0" * 64
    with nothing_left_open(), held(skill) as at:
        # Another folder takes the path after the first one was opened.
        skill.rename(tmp_path / "moved-away")
        skill.mkdir()
        (skill / "SKILL.md").write_text("another text altogether\n")
        handed = Visit()
        assert handed.compare(skill, pin, expected, bounded=True, at=at) is None
        assert handed.hashed_files == 2
        assert (
            Visit().compare(skill, pin, expected, bounded=True) == "skill_file_missing"
        )
        # And a difference in the folder that was handed over is still found there.
        (tmp_path / "moved-away/references/note.md").write_text("b note\n")
        assert Visit().compare(skill, pin, expected, at=at) == "skill_file_changed"


def test_a_comparison_by_path_calls_the_two_readers_as_it_always_did(
    skill: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other code wraps the readers with their earlier arguments. Nothing new is passed unasked."""
    listed: list[Path] = []
    read: list[Path] = []
    real_inventory, real_read = tree.inventory, tree.read

    def inventory(
        folder: Path, *, checkout: bool = False, limit: int | None = None
    ) -> dict[str, os.stat_result]:
        listed.append(folder)
        return real_inventory(folder, checkout=checkout, limit=limit)

    def read_(
        path: Path, expected: os.stat_result | None = None, *, digest: bool = False
    ) -> bytes:
        read.append(path)
        return real_read(path, expected, digest=digest)

    monkeypatch.setattr(tree, "inventory", inventory)
    monkeypatch.setattr(tree, "read", read_)
    assert Visit().compare(skill, "0" * 64, _entries(skill), bounded=True) is None
    assert listed == [skill]
    assert read == [skill / "SKILL.md", skill / "references/note.md"]
