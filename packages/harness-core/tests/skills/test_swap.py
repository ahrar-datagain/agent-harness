"""Exercise the real volume and refusal before touching any existing destination."""

import ctypes
from pathlib import Path

import pytest

from harness_core.skills import swap


@pytest.mark.parametrize(
    ("new", "old"),
    [
        ("copy", "copy"),
        ("link", "copy"),
        ("link", "link"),
        ("copy", "link"),
        ("copy", None),
        ("link", None),
    ],
)
def test_volume_operation(
    tmp_path: Path, new: str, old: str | None, fs_type: str
) -> None:
    ctypes.set_errno(17)
    assert swap.supported(tmp_path, new, old)
    assert not list(tmp_path.iterdir())
    first, second = tmp_path / "first", tmp_path / "second"
    if new == "copy":
        first.mkdir()
        (first / "x").touch()
    else:
        first.symlink_to("there")
    if old == "copy":
        second.mkdir()
        (second / "y").touch()
    elif old == "link":
        second.symlink_to("here")
    prior = second.lstat().st_ino if old else None
    staged = first.lstat().st_ino
    swap.publish(first, second, new, old)
    assert second.lstat().st_ino == staged
    if old:
        assert first.lstat().st_ino == prior
    else:
        first.mkdir()
        with pytest.raises(FileExistsError):
            swap.publish(first, second, "copy", None)
        assert second.lstat().st_ino == staged
