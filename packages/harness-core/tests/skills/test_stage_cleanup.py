"""Cleanup must preserve a replacement arriving after the last identity read."""

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from harness_core import skills
from harness_core.skills import install, ownership, swap


def repaired(root: Path, home: skills.Home, state: Path, pin: str) -> skills.Report:
    """Links from a checkout. What comes from a release goes through an exchange of its own."""
    return skills.check(
        root, [home], state_dir=state, pin=pin, repair=True, checkout=True
    )


def release_pin(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("phase", ["abort", "resume", "rollback", "published"])
def test_late_stage_replacement(
    release: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    dest = home.skills_dir / "example"
    old = release_pin(release)
    assert repaired(release, home, state, old).ok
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
            path.write_bytes(b"replacement\xff")
            replaced.append((path, path.lstat().st_ino))
        return seen

    def repair() -> skills.Report:
        return repaired(current, home, state, pin)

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
        return repaired(release, home, state, pin)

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
        # It is no link of ours, so it is left where it is.
        assert quarantine.read_text() == "replacement" and not os.path.lexists(stage)
    elif when == "occupied":
        assert stage.is_symlink() and quarantine.read_text() == "collision"
    else:
        assert stage.read_text() == "second" and quarantine.read_text() == "replacement"


def test_quarantine_unavailable_before_upgrade(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    pin = release_pin(release)
    assert repaired(release, home, state, pin).ok
    current = tmp_path / "next"
    shutil.copytree(release, current)
    dest = home.skills_dir / "example"
    inode = dest.lstat().st_ino
    receipt = next(state.rglob("receipt.json"))
    committed = receipt.read_bytes()

    def exchange_only(_: Path, new: str, old: str | None) -> bool:
        return old is not None

    monkeypatch.setattr(swap, "supported", exchange_only)
    result = repaired(current, home, state, pin)
    assert not result.ok
    assert dest.lstat().st_ino == inode and dest.resolve() == release / "skills/example"
    assert receipt.read_bytes() == committed
    assert result.rows[0].reason == "skill_quarantine_unsupported"
