"""Cleanup is confined to the object this operation identified."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import files, gc, inbox, parity, paths
from harness_core.errors import HarnessError


def test_failed_write_preserves_replaced_temp(tmp_path: Path) -> None:
    saved = tmp_path / "saved"

    def interrupt(fd: int) -> None:
        (temp,) = tmp_path.glob(".*.tmp")
        temp.rename(saved)
        temp.write_bytes(b"second writer")
        raise OSError("interrupted publication")

    with (
        patch.object(files, "_sync", side_effect=interrupt),
        pytest.raises(HarnessError),
    ):
        files.atomic_write(tmp_path / "note", b"first writer")
    assert saved.read_bytes() == b"first writer"
    assert [f.read_bytes() for f in tmp_path.glob(".*.tmp")] == [b"second writer"]


def test_sweep_refuses_linked_destination(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    temp = other / ".note.0123456789abcdef.tmp"
    temp.write_bytes(b"outside")
    alias = tmp_path / "alias"
    alias.symlink_to(other)
    with pytest.raises(HarnessError):
        files.sweep_stale_temps(alias, min_age_s=0)
    assert temp.read_bytes() == b"outside"


def test_task_root_is_the_registered_t3_root(tmp_path: Path) -> None:
    cfg = paths.resolve()
    target = tmp_path / "worktrees/project/t3-example"
    target.mkdir(parents=True)
    with patch.object(paths, "t3_home", return_value=tmp_path):
        assert parity.task_folder(target, cfg)
    other = tmp_path / "foreign/project/t3-example"
    other.mkdir(parents=True)
    (other / "mirror").symlink_to(tmp_path)
    with pytest.raises(HarnessError):
        gc._remove_task_folder(other, root=target.parent.parent)  # pyright: ignore[reportPrivateUsage]
    assert (other / "mirror").is_symlink()


def test_inbox_failed_exclusive_create_does_not_remove_other_writer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = tmp_path / "seen"
    seen.mkdir()
    target = seen / f"codex-{inbox.identity(tmp_path)}-SessionStart"
    temp = target.with_suffix(f".{os.getpid()}")
    temp.write_bytes(b"other writer")
    inbox.record(tmp_path, tmp_path, "codex", "SessionStart", "success")
    assert temp.read_bytes() == b"other writer"
    assert not target.exists()
    assert "inbox health write failed" in capsys.readouterr().err


def test_inbox_preserves_replacement_on_failed_publication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "seen").mkdir()

    def race(staged: Path, target: Path) -> None:
        staged.rename(tmp_path / "moved")
        staged.write_text("second")
        raise OSError("rename failed")

    with patch.object(os, "replace", side_effect=race):
        inbox.record(tmp_path, tmp_path, "codex", "SessionStart", "first")
    assert (tmp_path / "moved").read_text() == "first"
    assert [p.read_text() for p in (tmp_path / "seen").iterdir()] == ["second"]
    assert "inbox health write failed" in capsys.readouterr().err
