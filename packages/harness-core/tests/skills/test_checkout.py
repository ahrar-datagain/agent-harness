"""Checkout links across pulls, moves, interrupted writes and local edits."""

import hashlib
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_core import skills
from harness_core.skills import ownership, swap


def publish(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def inspect(root: Path, home: Path, state: Path, *, write: bool = False) -> skills.Row:
    pin = hashlib.sha256((root / "skills/manifest.json").read_bytes()).hexdigest()
    report = skills.check(
        root,
        [skills.Home("example", home)],
        pin=pin,
        state_dir=state,
        checkout=True,
        repair=write,
    )
    assert not report.issue
    return report.rows[0]


@pytest.mark.parametrize("gone", ["alive", "deleted", "link_missing"])
@pytest.mark.parametrize("changed", [False, True])
def test_switch(release: Path, tmp_path: Path, gone: str, changed: bool) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    publish(release)
    assert inspect(release, home, state, write=True).state == "ok"
    other = tmp_path / "other"
    shutil.copytree(release, other)
    if changed:
        (other / "skills/example/references/note.md").write_text("New")
        publish(other)
    link = home / "example"
    if gone != "alive":
        shutil.rmtree(release)
    if gone == "link_missing":
        link.unlink()
    assert inspect(other, home, state).action == "would_relink"
    assert link.is_symlink() == (gone != "link_missing")
    assert inspect(other, home, state, write=True).action == "relinked"
    assert link.readlink() == other / "skills/example"
    assert inspect(other, home, state, write=True).action == "none"


def test_cold_link_not_adopted(release: Path, tmp_path: Path) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    publish(release)
    home.mkdir()
    link = home / "example"
    link.symlink_to(release / "skills/example")
    for write in (False, True):
        assert inspect(release, home, state, write=write).state == "ok"
    assert not list(state.glob("*/receipt.json"))
    other = tmp_path / "other"
    shutil.copytree(release, other)
    for write in (False, True):
        assert inspect(other, home, state, write=write).state == "foreign"
    assert link.readlink() == release / "skills/example"


@pytest.mark.parametrize("death", ["stage", "prepared", "published"])
@pytest.mark.parametrize("occupant", ["none", "foreign"])
def test_resume_link(
    release: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    death: str,
    occupant: str,
) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    publish(release)
    link = home / "example"
    save = ownership.Destination.save

    def stop(dest: ownership.Destination, record: ownership.Receipt | None) -> None:
        if (
            record
            and record.pending
            and (dest.private / "staging" / record.pending.stage).is_symlink()
        ):
            if death == "stage":
                raise OSError
            save(dest, record)
            if death == "prepared":
                raise OSError
            return
        if record and not record.pending and death == "published":
            raise OSError
        save(dest, record)

    with monkeypatch.context() as patch:
        patch.setattr(ownership.Destination, "save", stop)
        assert inspect(release, home, state, write=True).action == "failed"
    monkeypatch.setattr(ownership, "sys", SimpleNamespace(platform="darwin"))
    marker = link / "keep"
    if occupant == "foreign":
        link.unlink(missing_ok=True)
        link.mkdir()
        marker.write_text("unchanged")
    before = {p: p.lstat().st_mtime_ns for p in state.rglob("*")}
    preview = inspect(release, home, state)
    assert before == {p: p.lstat().st_mtime_ns for p in state.rglob("*")}
    actual = inspect(release, home, state, write=True)
    if occupant == "foreign":
        assert preview.state == actual.state == "foreign"
        assert actual.reason == "skill_path_occupied"
        assert marker.read_text() == "unchanged"
        marker.unlink()
        link.rmdir()
        assert inspect(release, home, state, write=True).state == "ok"
    else:
        assert (preview.action, actual.action) == ("would_recover", "recovered")
        assert link.readlink() == release / "skills/example"
    assert not list(state.glob("*/staging/*"))


@pytest.mark.parametrize(
    "kind", ["linked", "gone", "foreign", "arrival", "interrupted"]
)
def test_retire_owned_only(
    release: Path, tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    extra = release / "skills/second"
    extra.mkdir()
    (extra / "SKILL.md").write_text("second")
    pin = publish(release)
    homes = [skills.Home("example", home)]

    def check(write: bool) -> skills.Report:
        return skills.check(
            release, homes, pin=pin, state_dir=state, checkout=True, repair=write
        )

    assert check(True).ok
    link = home / "second"
    shutil.rmtree(extra)
    pin = publish(release)
    if kind in ("gone", "foreign"):
        link.unlink()
    if kind == "foreign":
        link.write_text("foreign")
    preview = check(False)
    assert len(preview.rows) == 2
    assert preview.rows[-1].action == "would_remove" or kind == "foreign"
    move = swap.move_at

    def intercept(
        src: int, name: str, dst: int, target: str, *, exchange: bool = False
    ) -> None:
        if name == "second" and kind == "arrival":
            link.unlink()
            link.write_text("foreign")
        move(src, name, dst, target, exchange=exchange)
        if name == "second" and kind == "interrupted":
            raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(swap, "move_at", intercept)
        report = check(True)
    if kind == "interrupted":
        assert not report.ok
        report = check(True)
    if kind in ("foreign", "arrival"):
        assert report.rows[-1].state == "foreign"
        assert link.read_text() == "foreign"
    else:
        assert report.ok and report.rows[-1].action == "removed"
        assert report.rows[-1].observations["files_present"].outcome == "failed"
        assert not link.is_symlink()
        assert len(list(state.glob("*/receipt.json"))) == 1
        assert len(check(False).rows) == 1


@pytest.mark.parametrize("occupant", ["foreign", "gone", "intact"])
def test_interrupted_switch(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupant: str
) -> None:
    from harness_core.skills import install

    home, state = tmp_path / "home", tmp_path / "state"
    publish(release)
    other = tmp_path / "other"
    shutil.copytree(release, other)
    assert inspect(release, home, state, write=True).state == "ok"
    link = home / "example"

    def interrupt(stage: Path, path: Path, new: str, prior: str | None) -> None:
        swap.publish(stage, path, new, prior)
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(install, "publish", interrupt)
        assert inspect(other, home, state, write=True).action == "failed"
    assert link.readlink() == other / "skills/example"
    if occupant != "intact":
        link.unlink()
    if occupant == "foreign":
        link.write_text("unchanged")
    before = inspect(other, home, state)
    after = inspect(other, home, state, write=True)
    if occupant == "foreign":
        assert (before.state, after.state) == ("foreign", "foreign")
        assert link.read_text() == "unchanged"
    else:
        assert (before.action, after.action) == ("would_recover", "recovered")
        assert link.readlink() == other / "skills/example"
    assert not list(state.glob("*/staging/*"))


def test_unrecorded_private_stage_is_never_swept(release: Path, tmp_path: Path) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    publish(release)
    assert inspect(release, home, state, write=True).state == "ok"
    private = next(state.glob("*/staging"))
    stage = private / ("a" * 32)
    stage.symlink_to(release / "skills/example")
    assert inspect(release, home, state, write=True).state == "ok"
    assert stage.is_symlink()
