"""Reading one open file of a folder, as far as it may go along to others."""

import os
from pathlib import Path

import pytest

from harness_core import copies_allowed, open_file

KEY = "ghp_" + "a1B2c3D4e5F6" * 3
MB = 1


def look(at: Path, path: str, limit: float, known: bool = False) -> open_file.Look:
    return open_file.look(at, path, limit, known=known)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return Path(os.path.realpath(tmp_path))


def test_a_file_comes_with_its_mode_and_its_day(folder: Path) -> None:
    (folder / "src").mkdir()
    for name, rights, mode in (("a.py", 0o644, "100644"), ("b.sh", 0o755, "100755")):
        its = folder / "src" / name
        its.write_bytes(b"one\r\ntwo")
        its.chmod(rights)
        os.utime(its, (7, 1_700_000_000))
        found = look(folder, f"src/{name}", MB)
        assert found == (mode, b"one\r\ntwo", "", 1_700_000_000)


def test_what_is_in_it_decides_last(folder: Path) -> None:
    (folder / "a.py").write_text(f'key = "{KEY}"\n')
    (folder / "b.py").write_text('password = "Winter-26"\n')
    (folder / "c.py").write_bytes(b"\xff\xfe")
    a, b, c = (look(folder, f"{one}.py", MB) for one in "abc")
    assert a.said.startswith(copies_allowed.CUT) and KEY.encode() not in a.data
    assert (b.said, b.data) == (copies_allowed.MAY, b'password = "Winter-26"\n')
    assert (c.said, c.data) == (copies_allowed.NO_TEXT, b"")
    # The same words are something else in another kind of file.
    (folder / "d.sql").write_text("insert into shop values (1);\n")
    assert look(folder, "d.sql", MB)[1:3] == (b"", copies_allowed.ROWS)


def test_a_file_that_the_commit_below_has_goes_along(folder: Path) -> None:
    for name in ("package.json", "uv.lock", "a.txt", "LICENSE", "rows.csv", ".env"):
        (folder / name).write_text("x")
        assert look(folder, name, MB).said != ""
        assert (look(folder, name, MB, known=True).said == "") == (
            name not in ("rows.csv", ".env")
        )
    (folder / "a.txt").write_text(KEY)
    said = look(folder, "a.txt", MB, known=True).said
    assert said.startswith(copies_allowed.CUT)


@pytest.mark.parametrize("name", [".env", "secrets.json", "rows.csv", f"{KEY}.py"])
def test_what_stays_out_by_its_name_is_never_opened(
    folder: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (folder / name).write_text("x")

    def never(*_: object) -> None:
        raise AssertionError

    monkeypatch.setattr(os, "open", never)
    found = look(folder, name, MB)
    assert found.said == copies_allowed.why_not(name, "100644", False) != ""
    assert found.data == b""


def test_a_file_that_is_too_large_is_never_opened(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (folder / "a.py").write_bytes(b"x" * 1_000_001)
    (folder / "b.py").write_bytes(b"x" * 1_000_000)
    assert look(folder, "b.py", MB).said == ""
    monkeypatch.setattr(os, "open", None)
    assert look(folder, "a.py", MB).said.startswith("1.0 MB, more than")


def test_a_file_that_grows_while_it_is_read_stays_out(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    its = folder / "a.py"
    its.write_bytes(b"x")
    real = os.open

    def grows(path: Path, flags: int) -> int:
        its.write_bytes(b"x" * 3_000_000)
        return real(path, flags)

    monkeypatch.setattr(os, "open", grows)
    found = look(folder, "a.py", MB)
    # No more of it was read than it takes to know that.
    assert found.data == b"" and found.said.startswith("1.0 MB, more than the 1 MB")


def test_of_a_link_only_goes_along_where_it_leads(folder: Path) -> None:
    (folder / ".env").write_text("x")
    (folder / "a").symlink_to(".env")
    (folder / "b.pdf").symlink_to(f"https://kim:{KEY}@shop.example/a")
    assert look(folder, "a", MB)[:3] == (copies_allowed.LINK, b".env", "")
    found = look(folder, "b.pdf", MB)
    assert found.said.startswith(copies_allowed.CUT) and KEY.encode() not in found.data


def test_nothing_is_read_behind_a_link(folder: Path) -> None:
    other = folder / "other"
    other.mkdir()
    (other / "a.py").write_text("x")
    at = folder / "at"
    at.mkdir()
    (at / "src").symlink_to(other)
    assert look(at, "src/a.py", MB).said == open_file.LINK_ON_THE_WAY
    # So does a folder that the caller has reached through one.
    (folder / "way").symlink_to(at)
    (at / "b.py").write_text("x")
    assert look(folder / "way", "b.py", MB).said == open_file.LINK_ON_THE_WAY


def test_a_link_that_takes_the_place_of_a_file_is_not_followed(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    its = folder / "a.py"
    its.write_text("x")
    (folder / ".env").write_text("y")
    real = os.open

    def swapped(path: Path, flags: int) -> int:
        its.unlink()
        its.symlink_to(".env")
        return real(path, flags)

    monkeypatch.setattr(os, "open", swapped)
    assert look(folder, "a.py", MB)[1:3] == (b"", open_file.UNREAD)


def test_nobody_waits_for_a_pipe(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os.mkfifo(folder / "pipe.py")
    assert look(folder, "pipe.py", MB).said == open_file.NO_FILE
    # Also not if it takes the place of a file at this moment.
    its = folder / "a.py"
    its.write_text("x")
    real = os.open

    def swapped(path: Path, flags: int) -> int:
        its.unlink()
        os.mkfifo(its)
        return real(path, flags)

    monkeypatch.setattr(os, "open", swapped)
    assert look(folder, "a.py", MB)[1:3] == (b"", open_file.UNREAD)


def test_no_file_is_there(folder: Path) -> None:
    (folder / "a").write_text("x")
    (folder / "b.py").mkdir()
    for path in ("none.py", "a/under.py", "b.py"):
        assert look(folder, path, MB) == ("", b"", "", 0)
    found = look(folder, "vendor/", MB)
    assert (found.mode, found.said) == (copies_allowed.PART, open_file.INSIDE)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_one_that_cannot_be_read_ends_nothing(folder: Path) -> None:
    (folder / "a.py").write_text("x")
    (folder / "a.py").chmod(0)
    (folder / "shut").mkdir()
    (folder / "shut" / "b.py").write_text("x")
    (folder / "shut").chmod(0)
    try:
        for path in ("a.py", "shut/b.py"):
            assert look(folder, path, MB)[1:3] == (b"", open_file.UNREAD)
    finally:
        (folder / "shut").chmod(0o700)
