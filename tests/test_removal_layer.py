"""Cleanup is confined to the object this operation identified."""

import hashlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import files, gc, inbox, parity, paths, rules, skills
from harness_core.errors import HarnessError
from harness_core.guard import settings


def test_linked_provider_home_requires_manual_settings_and_rules(
    tmp_path: Path,
) -> None:
    physical = tmp_path / "profile"
    physical.mkdir()
    home = tmp_path / ".claude"
    home.symlink_to(physical)
    with pytest.raises(OSError):
        settings.plan(home / "settings.json", tmp_path / "receipts")
    assert rules.inspect(home / "CLAUDE.md", None).state == "link"
    assert not list(physical.iterdir())


def test_configured_state_and_config_roots_resolve_before_write(tmp_path: Path) -> None:
    volume = tmp_path / "volume"
    volume.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(volume)
    cfg = paths.resolve(
        {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(alias)}, state_dir=str(alias)
    )
    assert cfg.state == volume and cfg.config == volume / "agent-harness"
    for root in (cfg.ensure_state_dir(cfg.state), cfg.ensure_config_dir(cfg.config)):
        files.atomic_write(root / "note", b"saved")
        assert (root / "note").read_bytes() == b"saved"
    child = cfg.config / "inbox"
    child.symlink_to(volume)
    with pytest.raises(HarnessError) as error:
        cfg.ensure_config_dir(child)
    assert error.value.code == "file_unsafe"


def test_configured_skills_destination_resolves_but_source_links_fail(
    tmp_path: Path,
) -> None:
    release = tmp_path / "release"
    skill = release / "skills/example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Example")
    manifest = skills.build_manifest(release, harness_version="1.0.0")
    (release / "skills/manifest.json").write_bytes(manifest)
    physical = tmp_path / "library"
    physical.mkdir()
    alias = tmp_path / "skills"
    alias.symlink_to(physical)
    report = skills.repair(
        release,
        [skills.Home("example", alias)],
        state_dir=tmp_path / "state",
        pin=hashlib.sha256(manifest).hexdigest(),
    )
    assert report.ok and (physical / "example").resolve() == skill
    with pytest.raises(HarnessError) as error:
        skills.build_manifest(tmp_path, harness_version="1.0.0")
    assert error.value.code == "skill_tree_unreadable"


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
    temp = target.with_name(f".{target.name}.0101010101010101.tmp")
    temp.write_bytes(b"other writer")
    with patch.object(os, "urandom", return_value=b"\x01" * 8):
        inbox.record(tmp_path, tmp_path, "codex", "SessionStart", "success")
    assert temp.read_bytes() == b"other writer"
    assert not target.exists()
    assert "inbox health write failed" in capsys.readouterr().err


def test_inbox_reused_pid_still_updates_health(tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    seen.mkdir()
    target = seen / f"codex-{inbox.identity(tmp_path)}-SessionStart"
    leftover = target.with_suffix(f".{os.getpid()}")
    leftover.write_text("stale")
    inbox.record(tmp_path, tmp_path, "codex", "SessionStart", "success")
    assert target.read_text() == "success"
    assert leftover.read_text() == "stale"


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
