"""The walk down from an open folder, and reading a tree through a folder that is already open."""

import errno
import hashlib
import os
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import pytest

from harness_core import files
from harness_core.errors import HarnessError, os_error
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
        if isinstance(failure, HarnessError):
            return type(failure).__name__, failure.code
        assert isinstance(failure, OSError)
        return type(failure).__name__, failure.filename
    finally:
        os.close(root)


def _directory(path: Path, *, owned: bool = False) -> tuple[str, object]:
    try:
        with tree.directory(path, owned=owned) as leaf:
            return "opened", identity(os.fstat(leaf))
    except HarnessError as failure:
        return type(failure).__name__, failure.code
    except OSError as failure:
        return type(failure).__name__, failure.filename


def _as_open_dir_below(path: Path, base: Path) -> tuple[str, object]:
    """`files.open_dir_below` written with the walk: the base by its path, then the names below it."""
    try:
        anchor = os.open(base, tree.DIR)
    except FileNotFoundError:
        return "none", None
    try:
        if os.fstat(anchor).st_uid != os.geteuid():
            return "file_unsafe", "owner"
        with tree.steps(
            anchor, path.relative_to(base).parts, owner="user", missing="none"
        ) as leaf:
            if leaf is None:
                return "none", None
            return "opened", identity(os.fstat(leaf))
    except tree.Refused as refusal:
        if refusal.why == "error" and refusal.error:
            return os_error("state", refusal.error).code, refusal.name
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
        if failure.code.startswith("state_"):
            return failure.code, Path(failure.raw_paths[0]).name
        return failure.code, failure.detail["reason"]


def test_both_existing_walks_can_be_written_with_it(
    nest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare both public wrappers with their policies applied to the borrowed walk."""
    (nest / "a/link").symlink_to(nest / "a/b")
    (nest / "a/file").write_text("x")
    (nest / "a/dangling").symlink_to(nest / "absent")
    os.mkfifo(nest / "a/pipe")
    paths = [
        nest,
        nest / "a/b/c",
        nest / "a/dangling/c",
        nest / "a/pipe/c",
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
    path = nest / "a/b/c"
    with monkeypatch.context() as patch:
        _owned_by(patch, nest / "a/b", os.geteuid() + 4242)
        assert _as_directory(path, owned=True) == _directory(path, owned=True)
        assert _directory(path, owned=True) == ("HarnessError", "skill_tree_owner")
        assert _as_open_dir_below(path, nest) == _open_dir_below(path, nest)
        assert _open_dir_below(path, nest) == ("file_unsafe", "owner")

    with monkeypatch.context() as patch:
        _owned_by(patch, nest, 0)
        assert _as_directory(path, owned=True) == _directory(path, owned=True)
        assert _as_open_dir_below(path, nest) == _open_dir_below(path, nest)
        if os.geteuid():
            assert _open_dir_below(path, nest) == ("file_unsafe", "owner")
    alias = nest / "alias"
    alias.symlink_to(nest / "a")
    # Above the private boundary the system follows aliases. The root walk rejects them.
    base = alias / "b"
    assert (
        _as_open_dir_below(base / "c", base)
        == _open_dir_below(base / "c", base)
        == ("opened", identity((nest / "a/b/c").stat()))
    )
    assert _as_directory(base) == _directory(base) == ("NotADirectoryError", "alias")


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() == 0, reason="Linux search permission"
)
@pytest.mark.parametrize("mode", [0o000, 0o111])
def test_search_permission_and_the_failing_component(nest: Path, mode: int) -> None:
    parent = nest / "a/b"
    leaf = parent / "c"
    opened = ("opened", identity(leaf.stat()))
    parent.chmod(mode)
    try:
        for path in (parent, leaf):
            readable = mode != 0 and path == leaf
            assert (
                _as_directory(path)
                == _directory(path)
                == (opened if readable else ("PermissionError", "b"))
            )
            assert (
                _as_open_dir_below(path, nest)
                == _open_dir_below(path, nest)
                == (opened if readable else ("state_permission_denied", "b"))
            )
        assert _open_dir_below(parent, parent) == ("state_permission_denied", "b")
        assert _open_dir_below(leaf, parent) == (
            opened if mode else ("state_permission_denied", "b")
        )
    finally:
        parent.chmod(0o700)


@pytest.mark.parametrize("where", ["base", "path", "read"])
def test_a_parent_step_cannot_be_cancelled_before_the_walk(
    nest: Path, where: str
) -> None:
    indirect = nest / "a/.."
    with nothing_left_open():
        with pytest.raises(HarnessError) as failure:
            if where == "read":
                files.read_state(indirect / "absent", base=nest)
            else:
                with files.open_dir_below(
                    indirect if where == "path" else nest,
                    base=indirect if where == "base" else nest,
                ):
                    raise AssertionError("opened")
        assert failure.value.code == "file_path_invalid"


@pytest.mark.parametrize("name", ["a", "b", "c"])
def test_a_link_substituted_at_open_is_refused(
    nest: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    leaf = nest / "a/b/c"
    target = next(item for item in (leaf, *leaf.parents) if item.name == name)
    real = os.open

    def replace_before_open(component: Any, *args: Any, **kwargs: Any) -> int:
        if component == name:
            saved = target.with_name("before")
            target.rename(saved)
            target.symlink_to(saved)
        return real(component, *args, **kwargs)

    with monkeypatch.context() as patch, nothing_left_open():
        patch.setattr(os, "open", replace_before_open)
        with pytest.raises(HarnessError) as failure:
            with files.open_dir_below(leaf, base=nest):
                raise AssertionError("followed the new link")
        assert failure.value.code == "file_unsafe"
        assert failure.value.detail == {"reason": "symlink"}
        assert failure.value.raw_paths == (str(target),)


def test_system_errors_still_name_the_failing_component(
    nest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.open

    def open_(name: Any, *args: Any, **kwargs: Any) -> int:
        if name == "b":
            raise OSError(errno.EIO, "read failed", name)
        return real(name, *args, **kwargs)

    path = nest / "a/b/c"
    with monkeypatch.context() as patch, nothing_left_open():
        patch.setattr(os, "open", open_)
        assert _as_directory(path) == _directory(path) == ("OSError", "b")
        assert (
            _as_open_dir_below(path, nest)
            == _open_dir_below(path, nest)
            == ("state_io_error", "b")
        )


def test_repeated_names_report_the_exact_failed_step(nest: Path) -> None:
    (nest / "a/a").symlink_to(nest / "a/b")
    with pytest.raises(HarnessError) as failure:
        with files.open_dir_below(nest / "a/a/c", base=nest):
            raise AssertionError("opened")
    assert failure.value.raw_paths == (str(nest / "a/a"),)
    assert failure.value.detail == {"reason": "symlink"}


def test_only_the_terminal_stays_open_during_a_visit(nest: Path) -> None:
    leaf = nest / "a/b/c"
    for walk in (
        tree.directory(leaf),
        files.open_dir_below(leaf, base=nest),
        files.open_dir_below(nest, base=nest),
    ):
        with nothing_left_open():
            before = len(os.listdir("/proc/self/fd"))
            with walk as fd:
                assert fd is not None
                assert len(os.listdir("/proc/self/fd")) == before + 1


def test_the_lender_can_reuse_its_number_during_a_visit(nest: Path) -> None:
    with nothing_left_open(), ExitStack() as kept:
        with held(nest) as root:
            leaf = kept.enter_context(tree.below(root, ["a", "b", "c"], owned=True))
        with held(nest / "a") as replacement:
            assert replacement == root
            assert os.listdir(leaf) == ["note.md"]
            kept.close()
            assert closed(leaf) and not closed(replacement)


def test_the_wrappers_do_not_translate_a_callers_refusal(nest: Path) -> None:
    for walk in (tree.directory(nest), files.open_dir_below(nest, base=nest)):
        sent = tree.Refused("body", "owner")
        with nothing_left_open():
            with pytest.raises(tree.Refused) as failure, walk:
                raise sent
            assert failure.value is sent


@pytest.mark.parametrize("depth", [1, 6])
@pytest.mark.parametrize("siblings", [1, 1000])
def test_walk_cost_depends_only_on_depth(
    nest: Path, monkeypatch: pytest.MonkeyPatch, depth: int, siblings: int
) -> None:
    # Six folders to the deepest tracked asset in this repository.
    names = [f"level{i}" for i in range(depth)]
    leaf = nest.joinpath(*names)
    leaf.mkdir(parents=True)
    link = leaf.with_name("link")
    link.symlink_to(leaf)
    for i in range(siblings):
        (nest / f"aside{i}").touch()
    opened: list[str] = []
    looked: list[str] = []
    real_open, real_stat = os.open, os.stat

    def open_(path: Any, flags: int, **kwargs: Any) -> int:
        assert flags & os.O_NOFOLLOW and flags & os.O_DIRECTORY
        opened.append(str(path))
        return real_open(path, flags, **kwargs)

    def stat_(path: Any, **kwargs: Any) -> os.stat_result:
        assert kwargs["follow_symlinks"] is False
        looked.append(str(path))
        return real_stat(path, **kwargs)

    with held(nest) as root, monkeypatch.context() as patch:
        patch.setattr(os, "open", open_)
        patch.setattr(os, "stat", stat_)
        with tree.below(root, names, owned=True) as fd:
            assert os.listdir(fd) == []
        assert opened == names
        opened.clear()
        with tree.directory(leaf, owned=True):
            pass
        assert opened == list(leaf.parts)
        opened.clear()
        with files.open_dir_below(leaf, base=nest):
            pass
        assert opened == [str(nest), *names] and not looked
        opened.clear()
        assert _open_dir_below(link, nest) == ("file_unsafe", "symlink")
        assert opened == [str(nest), *names[:-1], "link"] and looked == ["link"]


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
