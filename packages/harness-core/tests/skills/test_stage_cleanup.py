"""Cleanup must preserve a replacement arriving after the last identity read."""

import hashlib
import os
import shutil
import sys
from pathlib import Path
from typing import Literal

import pytest

from harness_core import skills
from harness_core.skills import install, ownership, swap

needs_copy = pytest.mark.skipif(
    sys.platform == "darwin",
    reason="Managed copies require Linux directory identity handles, unavailable on macOS.",
)


def release_pin(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(
    ("phase", "mode"),
    [
        *((phase, "link") for phase in ("abort", "resume", "rollback", "published")),
        # A folder that stood in the home is never cleaned up. One that did not can be.
        *(
            pytest.param(phase, "copy", marks=needs_copy)
            for phase in ("abort", "resume")
        ),
    ],
)
def test_late_stage_replacement(
    release: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: Literal["link", "copy"],
    phase: str,
) -> None:
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", mode)
    dest = home.skills_dir / "example"
    old = release_pin(release)
    assert skills.repair(release, [home], state_dir=state, pin=old).ok
    current = tmp_path / "new"
    shutil.copytree(release, current)
    (current / "skills/example/references/note.md").write_text("New")
    pin = release_pin(current)
    save = ownership.Destination.save
    aborting = published = False
    checks = 0
    replaced: list[tuple[Path, int]] = []
    moved = tmp_path / "operator"
    original = tmp_path / "original-stage"

    def intervene() -> None:
        dest.rename(moved)
        dest.write_bytes(b"occupied\x00")

    def record(
        target: ownership.Destination, receipt: ownership.Receipt | None
    ) -> None:
        nonlocal aborting
        save(target, receipt)
        if receipt and receipt.pending:
            if phase in ("abort", "resume") and not moved.exists():
                intervene()
            if receipt.pending.aborting and not aborting:
                aborting = True
                if phase == "resume":
                    raise OSError("interrupted after abort was recorded")

    def publish(stage: Path, path: Path, new: str, prior: str | None) -> None:
        nonlocal published
        if phase == "rollback":
            intervene()
        swap.publish(stage, path, new, prior)
        published = True

    def identify(path: Path) -> ownership.Identity | None:
        nonlocal checks
        seen = ownership.identify(path)
        if not seen or path == dest or replaced:
            return seen
        if phase == "published" and published:
            # First read checks the exchange. The second authorizes cleanup.
            checks += 1
        if aborting or checks == 2:
            path.rename(original)
            if mode == "copy":
                # Equal bytes must not authorize removing a different directory.
                shutil.copytree(original, path)
            else:
                path.write_bytes(b"replacement\xff")
            replaced.append((path, path.lstat().st_ino))
        return seen

    def repair() -> skills.Report:
        return skills.repair(
            current, [home], state_dir=state, pin=pin, previous_pin=old
        )

    with monkeypatch.context() as changes:
        changes.setattr(ownership.Destination, "save", record)
        changes.setattr(install, "identify", identify)
        changes.setattr(install, "publish", publish)
        if phase == "resume":
            assert repair().rows[0].reason == "skill_io_error"
        result = repair()
    [(stage, inode)] = replaced
    assert os.path.lexists(stage), "cleanup removed the replacement"
    assert not result.ok and result.rows[0].reason == "skill_identity_changed"
    assert not repair().ok
    assert stage.lstat().st_ino == inode
    if mode == "copy":
        assert (stage / "SKILL.md").read_bytes() == (original / "SKILL.md").read_bytes()
    else:
        assert stage.read_bytes() == b"replacement\xff"
    if phase == "published":
        assert (dest / "references/note.md").read_text() == "New"
    else:
        assert dest.read_bytes() == b"occupied\x00"


@pytest.mark.parametrize("when", ["moved", "changed", "occupied", "return_busy"])
def test_quarantine_recovery(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    pin = release_pin(release)
    dest = home.skills_dir / "example"
    save = ownership.Destination.save
    rename = getattr(swap, "_rename")
    stages: list[Path] = []
    held: list[Path] = []
    moved = tmp_path / "moved"

    def record(
        target: ownership.Destination, receipt: ownership.Receipt | None
    ) -> None:
        save(target, receipt)
        if receipt and receipt.pending and not stages:
            dest.write_text("unrelated")
            stages.append(target.private / "staging" / receipt.pending.stage)

    def interrupt(
        src: int, name: bytes, dst: int, target: bytes, exchange: bool
    ) -> None:
        if not stages or name != os.fsencode(stages[0].name):
            rename(src, name, dst, target, exchange)
            return
        assert not exchange
        path = stages[0].parent.parent / "quarantine" / os.fsdecode(target)
        assert path.parent.stat().st_ino == os.fstat(dst).st_ino
        assert path.parent.stat().st_mode & 0o077 == 0
        held.append(path)
        if when == "occupied":
            path.write_text("collision")
        if when in ("changed", "return_busy"):
            stages[0].rename(moved)
            stages[0].write_text("replacement")
        rename(src, name, dst, target, exchange)
        if when == "return_busy":
            stages[0].write_text("second")
        if when in ("moved", "changed"):
            raise OSError("interrupted after capture")

    def repair() -> skills.Report:
        return skills.repair(release, [home], state_dir=state, pin=pin)

    with monkeypatch.context() as changes:
        changes.setattr(ownership.Destination, "save", record)
        changes.setattr(swap, "_rename", interrupt)
        first = repair()
    assert len(held) == 1
    assert not first.ok and dest.read_text() == "unrelated"
    stage, quarantine = stages[0], held[0]
    assert not skills.check(release, [home], state_dir=state, pin=pin).ok
    assert os.path.lexists(quarantine)
    assert not repair().ok
    assert dest.read_text() == "unrelated"
    if when == "moved":
        assert not os.path.lexists(quarantine) and not os.path.lexists(stage)
        dest.unlink()
        assert repair().ok
    elif when == "changed":
        assert stage.read_text() == "replacement" and not quarantine.exists()
    elif when == "occupied":
        assert stage.is_symlink() and quarantine.read_text() == "collision"
    else:
        assert stage.read_text() == "second" and quarantine.read_text() == "replacement"


@needs_copy
def test_copy_failure_preserves_changed_stage(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import files

    home = skills.Home("example", tmp_path / "home", "copy")
    pin = release_pin(release)
    state = tmp_path / "state"
    entries: list[Path] = []
    write = files.atomic_write

    def fail(path: Path, data: bytes, *, mode: int) -> None:
        # Fail only the first payload write. Receipt writes still need to run.
        assert "staging" in path.parts
        monkeypatch.setattr(files, "atomic_write", write)
        stage = next(state.glob("*/staging/*"))
        stage.rename(tmp_path / "original")
        stage.mkdir()
        (stage / "example").write_text("unrelated")
        entries.append(stage)
        raise OSError("interrupted copy")

    monkeypatch.setattr(files, "atomic_write", fail)
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok
    assert len(entries) == 1 and (entries[0] / "example").read_text() == "unrelated"


def test_quarantine_unavailable_before_upgrade(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    pin = release_pin(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    current = tmp_path / "next"
    shutil.copytree(release, current)
    dest = home.skills_dir / "example"
    inode = dest.lstat().st_ino
    receipt = next(state.rglob("receipt.json"))
    committed = receipt.read_bytes()

    def exchange_only(_: Path, new: str, old: str | None) -> bool:
        return old is not None

    monkeypatch.setattr(swap, "supported", exchange_only)
    result = skills.repair(current, [home], state_dir=state, pin=pin)
    assert not result.ok
    assert dest.lstat().st_ino == inode and dest.resolve() == release / "skills/example"
    assert receipt.read_bytes() == committed
    assert result.rows[0].reason == "skill_quarantine_unsupported"
