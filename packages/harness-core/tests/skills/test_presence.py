"""Managed and foreign targets, release lineage, recovery and readiness."""

import hashlib
import itertools
import os
import shutil
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_core import skills
from harness_core.clock import SYSTEM, ManualClock
from harness_core.errors import HarnessError
from harness_core.skills import snapshot, tree

needs_copy = pytest.mark.skipif(
    sys.platform == "darwin",
    reason="Managed copies require Linux directory identity handles, unavailable on macOS.",
)


def publish(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def age_link(path: Path) -> None:
    # Make the next readlink cross a whole second on relatime filesystems.
    if path.is_symlink():
        os.utime(path, ns=(0, path.lstat().st_mtime_ns), follow_symlinks=False)


def preservation(path: Path) -> tuple[tuple[int, ...], int, str | None]:
    # readlink may update access time. Preserve the inode, change metadata,
    # mode and exact target text, including for a dangling link.
    info = path.lstat()
    target = os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
    return tree.key(info), info.st_mode, target


def test_link_upgrade_and_stale_writer(release: Path, tmp_path: Path) -> None:
    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    old = publish(release)
    new = tmp_path / "new"
    shutil.copytree(release, new)
    (new / "skills/example/references/note.md").write_text("New")
    pin = publish(new)
    assert old != pin
    assert (
        skills.check(release, [home], state_dir=state, pin=old).rows[0].state
        == "missing"
    )
    assert not state.exists() and not home.skills_dir.exists()
    installed = skills.repair(release, [home], state_dir=state, pin=old)
    assert installed.ok and installed.rows[0].before == "missing"
    dest = home.skills_dir / "example"
    assert dest.is_symlink() and dest.resolve() == release / "skills/example"
    assert (
        skills.check(new, [home], state_dir=state, pin=pin).rows[0].state
        == "stale_link"
    )
    assert skills.repair(new, [home], state_dir=state, pin=pin, previous_pin=old).ok
    assert dest.resolve() == new / "skills/example"
    assert not skills.repair(release, [home], state_dir=state, pin=old).ok
    assert dest.resolve() == new / "skills/example"
    assert skills.repair(release, [home], state_dir=state, pin=old, previous_pin=pin).ok
    shutil.rmtree(release)
    assert (
        skills.check(new, [home], state_dir=state, pin=pin).rows[0].state
        == "broken_link"
    )
    assert skills.repair(new, [home], state_dir=state, pin=pin, previous_pin=old).ok
    assert dest.resolve() == new / "skills/example"


@pytest.mark.parametrize(
    "kind",
    [
        "file",
        "directory",
        "link",
        "direct",
        "dangling",
        pytest.param("replaced", marks=needs_copy),
        "fifo",
    ],
)
def test_foreign_is_preserved(release: Path, tmp_path: Path, kind: str) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home", "copy")
    state = tmp_path / "state"
    home.skills_dir.mkdir()
    dest = home.skills_dir / "example"
    if kind == "file":
        dest.write_text("untouched")
    elif kind == "fifo":
        os.mkfifo(dest)
    elif kind in ("directory", "replaced"):
        if kind == "replaced":
            assert skills.repair(release, [home], state_dir=state, pin=pin).ok
            dest.rename(tmp_path / "moved")
        shutil.copytree(release / "skills/example", dest)
    else:
        dest.symlink_to(
            {
                "link": tmp_path,
                "direct": release / "skills/example",
                "dangling": tmp_path / "missing",
            }[kind]
        )
    age_link(dest)
    original = preservation(dest)
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok and result.rows[0].state == "foreign"
    assert result.rows[0].reason == "skill_path_occupied"
    assert preservation(dest) == original
    assert not list(state.rglob("backups"))


@pytest.mark.parametrize(
    "damage", ["partial", "entry", "extra", "missing", "symlink", "reference"]
)
@needs_copy
def test_copy_repair_and_backup(
    release: Path, tmp_path: Path, damage: str, fs_type: str
) -> None:
    pin = publish(release)
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    dest = home.skills_dir / "example"
    assert dest.is_dir() and not dest.is_symlink()
    ref = dest / "references/note.md"
    if damage == "partial":
        shutil.rmtree(ref.parent)
    elif damage == "entry":
        (dest / "SKILL.md").write_text("old")
    elif damage == "missing":
        (dest / "SKILL.md").unlink()
    elif damage == "extra":
        (dest / ".extra").touch()
    elif damage == "symlink":
        (dest / "extra").symlink_to(tmp_path)
    else:
        ref.write_text("prior")
    old = dest.stat().st_ino
    assert (
        skills.check(release, [home], state_dir=state, pin=pin).rows[0].state
        == "drifted"
    )
    clock = ManualClock(0)
    fixed = skills.check(
        release, [home], state_dir=state, pin=pin, repair=True, clock=clock
    )
    row = fixed.rows[0]
    assert fixed.ok and row.before == "drifted" and row.state == "ok"
    (backup,) = row.backups
    assert backup.is_relative_to(state)
    assert backup.stat().st_ino == old and ":" not in backup.name
    assert backup.name.startswith("19700101T000000.000Z-")
    assert (
        ref.read_bytes() == (release / "skills/example/references/note.md").read_bytes()
    )
    before = {p: p.lstat().st_mtime_ns for p in (dest, *state.rglob("*"))}
    again = skills.repair(release, [home], state_dir=state, pin=pin, clock=clock)
    assert again.ok and again.rows[0].action == "none"
    assert before == {p: p.lstat().st_mtime_ns for p in (dest, *state.rglob("*"))}


def test_missing_release_and_changed_pin(release: Path, tmp_path: Path) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    assert not skills.repair(release, [home], state_dir=state, pin="f" * 64).ok
    shutil.rmtree(release)
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok and result.issue == "unverifiable" and not result.rows
    assert result.coverage == "degraded"
    assert not skills.check(release, [home], state_dir=state, pin=pin).ok
    assert not home.skills_dir.exists()


@pytest.mark.parametrize("listed", [True, False, None])
def test_readiness_is_independent(
    release: Path, tmp_path: Path, listed: bool | None
) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    ds = () if listed is None else (skills.Discovery(home, "example", pin, listed),)
    result = skills.check(release, [home], state_dir=state, pin=pin, discoveries=ds)
    obs = result.rows[0].observations
    assert obs["files_present"].outcome == "ok"
    assert (
        obs["skill_discovered"].outcome
        == {True: "ok", False: "failed", None: "unmeasured"}[listed]
    )
    assert result.ok == (listed is not False)
    for name in ("entry_read", "behavior_exercised", "transport_enforced"):
        assert obs[name].outcome == "unmeasured"
        assert obs[name].coverage == {"expected": 1, "observed": 0}
        assert obs[name].gaps == ("unmeasured",)
    assert all(o.release_id == pin for o in obs.values())


def snapshot_reader(
    release: Path,
    homes: list[skills.Home],
    state: Path,
    pin: str,
    cache: skills.Snapshot,
) -> Callable[[], skills.Report]:
    # Reuse depends on file age at the first hash. Start after setup, beyond
    # even five 10 ms ticks, without relying on time spent in calibration.
    clock = ManualClock(SYSTEM.now_ns())
    clock.advance(1)

    def read() -> skills.Report:
        return skills.check(
            release, homes, state_dir=state, pin=pin, snapshot=cache, clock=clock
        )

    return read


@needs_copy
def test_cache_change_and_added_name(
    release: Path, tmp_path: Path, calibrate: Callable[[skills.Snapshot], None]
) -> None:
    pin = publish(release)
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    cache = skills.Snapshot()
    calibrate(cache)
    read = snapshot_reader(release, [home], state, pin, cache)

    assert read().hashed_files == 4
    warm = read()
    assert warm.ok and warm.hashed_files == 0
    file = home.skills_dir / "example/references/note.md"
    old = file.stat()
    file.write_bytes(b"a" * old.st_size)
    os.utime(file, ns=(old.st_atime_ns, old.st_mtime_ns))
    changed = read()
    assert changed.hashed_files == 1 and changed.rows[0].state == "drifted"
    shutil.copyfile(release / "skills/example/references/note.md", file)
    assert read().ok
    (file.parent / ".extra").touch()
    assert not read().ok


def test_bad_locations_and_empty_homes(release: Path, tmp_path: Path) -> None:
    pin = publish(release)
    for homes in ([], [skills.Home("example", release / "skills")]):
        with pytest.raises(HarnessError):
            skills.repair(release, homes, state_dir=tmp_path / "state", pin=pin)


@needs_copy
def test_unsupported_exchange_keeps_old_copy(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.skills import swap

    pin = publish(release)
    home = skills.Home("example", tmp_path / "home", "copy")
    state = tmp_path / "state"
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    dest = home.skills_dir / "example/SKILL.md"
    dest.write_text("keep")

    def unsupported(*_: object) -> bool:
        return False

    monkeypatch.setattr(swap, "supported", unsupported)
    failed = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not failed.ok and failed.rows[0].reason == "skill_swap_unsupported"
    assert dest.read_text() == "keep"


@pytest.mark.parametrize("count", [1, 1000])
def test_one_snapshot_per_source(
    release: Path,
    tmp_path: Path,
    count: int,
    calibrate: Callable[[skills.Snapshot], None],
) -> None:
    folder = release / "skills/example"
    (folder / "references/note.md").unlink()
    (folder / "SKILL.md").write_text(
        "---\nname: example\ndescription: Check\n---\nBody\n"
    )
    for n in range(1, count):
        (folder / f"references/{n}.md").write_bytes(b"x")
    pin = publish(release)
    homes = [skills.Home("example", tmp_path / f"home{n}") for n in range(3)]
    state = tmp_path / "state"
    assert skills.repair(release, homes, state_dir=state, pin=pin).ok
    cache = skills.Snapshot()
    calibrate(cache)
    read = snapshot_reader(release, homes, state, pin, cache)
    cold = read()
    assert cold.ok and cold.hashed_files == count and len(cold.rows) == 3
    warm = read()
    assert warm.ok and warm.hashed_files == 0
    file = folder / "SKILL.md"
    file.write_text(file.read_text().replace("Body", "body"))
    changed = read()
    assert changed.hashed_files == 1
    assert [row.state for row in changed.rows] == ["incomplete"] * 3


@pytest.mark.parametrize("tick", [0, 10_000_001], ids=["frozen", "coarse"])
def test_refused_calibration_disables_warm_reuse(
    release: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    calibrate: Callable[[skills.Snapshot], None],
    tick: int,
) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    cache = skills.Snapshot()
    calibrate(cache)
    check = snapshot_reader(release, [home], state, pin, cache)
    count = 2  # The entry and its reference.
    assert check().hashed_files == count
    assert check().hashed_files == 0
    with monkeypatch.context() as patch:
        clock = ManualClock(0)
        patch.setattr(clock, "monotonic_ns", itertools.count(0, 1_000_000).__next__)
        patch.setattr(snapshot, "SYSTEM", clock)
        timestamps = itertools.count(0, tick)

        def fake_stat(fd: int) -> SimpleNamespace:
            return SimpleNamespace(st_ctime_ns=next(timestamps))

        patch.setattr(os, "fstat", fake_stat)
        assert cache.calibrate(tmp_path) is None

    cold = check()
    warm = check()
    assert cold.ok and cold.hashed_files == count
    assert warm.ok and warm.hashed_files == count


def test_foreign_parent_and_release_aliases(release: Path, tmp_path: Path) -> None:
    pin = publish(release)
    state = tmp_path / "state"
    path = tmp_path / "alias"
    path.symlink_to(release / "skills")
    with pytest.raises(HarnessError):
        skills.repair(release, [skills.Home("example", path)], state_dir=state, pin=pin)
    assert path.is_symlink()
    assert not state.exists()


def test_old_receipt_does_not_authorize_another_link(
    release: Path, tmp_path: Path
) -> None:
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    dest = home.skills_dir / "example"
    dest.unlink()
    dest.symlink_to(tmp_path / "absent")
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert result.rows[0].state == "foreign"
    assert dest.readlink() == tmp_path / "absent"


@needs_copy
def test_repeated_backup_name_never_overwrites(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import clock

    pin = publish(release)
    home = skills.Home("example", tmp_path / "home", "copy")
    state = tmp_path / "state"

    def collision(**_: object) -> str:
        return "example"

    monkeypatch.setattr(clock, "filename_stamp", collision)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    entry = home.skills_dir / "example/SKILL.md"
    entry.write_text("first")
    (saved,) = skills.repair(release, [home], state_dir=state, pin=pin).rows[0].backups
    entry.write_text("second")
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok
    assert entry.read_text() == "second" and (saved / "SKILL.md").read_text() == "first"


@pytest.mark.parametrize("failure", [13, 28, 5, 30])
@needs_copy
def test_io_failure_before_switch_keeps_tree(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: int
) -> None:
    from harness_core.skills import install

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(failure, "forbidden detail")

    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    entry = home.skills_dir / "example/SKILL.md"
    entry.write_text("first")
    with monkeypatch.context() as changes:
        changes.setattr(install, "publish", fail)
        result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok and entry.read_text() == "first"
    assert "forbidden detail" not in repr(result)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok


@pytest.mark.parametrize(
    "prior",
    ["missing", "stale_link", "broken_link", pytest.param("drifted", marks=needs_copy)],
)
@pytest.mark.parametrize("second", [False, True])
def test_bad_source_cannot_repair(
    release: Path, tmp_path: Path, prior: str, second: bool
) -> None:
    state = tmp_path / "state"
    home = skills.Home(
        "example", tmp_path / "home", "copy" if prior == "drifted" else "link"
    )
    old = publish(release)
    new = tmp_path / "new"
    shutil.copytree(release, new)
    if second:
        shutil.copytree(new / "skills/example", new / "skills/other")
    pin = publish(new)
    dest = home.skills_dir / "example"
    if prior != "missing":
        assert skills.repair(release, [home], state_dir=state, pin=old).ok
    if prior == "broken_link":
        shutil.rmtree(release)
    if prior == "drifted":
        (dest / "SKILL.md").write_text("mine")
    age_link(dest)
    before = preservation(dest) if prior != "missing" else None
    (
        new / "skills" / ("other" if second else "example") / "references/note.md"
    ).unlink()
    result = skills.repair(new, [home], state_dir=state, pin=pin, previous_pin=old)
    assert not result.ok
    assert (preservation(dest) if os.path.lexists(dest) else None) == before
    assert not (home.skills_dir / "other").exists()
    assert not list(state.rglob("backups"))
    if prior == "drifted":
        assert (dest / "SKILL.md").read_text() == "mine"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2.0.0", "ok"),
        ("1.0.0", "stale_link"),
        ("0.1.0", "broken_link"),
        ("0.2.0", "foreign"),
        ("0.3.0", "foreign"),
    ],
)
def test_cold_installer_link(
    release: Path, tmp_path: Path, version: str, expected: str
) -> None:
    root = tmp_path / "releases"
    current = root / "2.0.0"
    shutil.copytree(release, current)
    pin = publish(current)
    shutil.copytree(release, root / "1.0.0")
    (root / "0.2.0").symlink_to(release)
    (root / "0.3.0").mkdir()
    (root / "0.3.0/skills").symlink_to(release / "skills")
    home = skills.Home("example", tmp_path / "home")
    home.skills_dir.mkdir()
    dest = home.skills_dir / "example"
    dest.symlink_to(root / version / "skills/example")
    state = tmp_path / "state"
    report = skills.check(current, [home], state_dir=state, pin=pin, releases_root=root)
    assert report.rows[0].state == expected
    assert not state.exists()
    result = skills.repair(
        current, [home], state_dir=state, pin=pin, releases_root=root
    )
    if expected == "foreign":
        assert not result.ok and dest.readlink() == root / version / "skills/example"
    else:
        assert result.ok and dest.readlink() == current / "skills/example"


@needs_copy
def test_modes_and_external_evidence(release: Path, tmp_path: Path) -> None:
    import json

    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    source = release / "skills/example"
    (source / "references").chmod(0o751)
    (source / "SKILL.md").chmod(0o640)
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    dest = home.skills_dir / "example"
    for src in (source, *source.rglob("*")):
        assert src.stat().st_mode == (dest / src.relative_to(source)).stat().st_mode
    data = json.loads(next(state.rglob("*.json")).read_bytes())
    proof = tmp_path / "evidence"
    proof.write_text(json.dumps([data]))
    proof.chmod(0o664)
    with pytest.raises(HarnessError, match="skill_ownership_invalid"):
        skills.check(release, [home], state_dir=state, pin=pin, ownership=proof)
    proof.chmod(0o600)
    shutil.rmtree(state)
    assert skills.check(release, [home], state_dir=state, pin=pin, ownership=proof).ok
    dest.rename(tmp_path / "moved")
    shutil.copytree(source, dest)
    result = skills.repair(release, [home], state_dir=state, pin=pin, ownership=proof)
    assert result.rows[0].state == "foreign"


def test_outcome_vocabulary() -> None:
    from typing import get_args

    from harness_core.decisions import ObservationStatus
    from harness_core.skills.report import Outcome

    assert set(get_args(Outcome.__value__)) == {
        status.value for status in ObservationStatus
    }


def test_listing_scope_and_duplicate_homes(release: Path, tmp_path: Path) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home")
    alias = skills.Home("acme", home.skills_dir)
    state = tmp_path / "state"
    listings = [
        skills.Discovery(home, "example", pin, None),
        skills.Discovery(alias, "example", "0" * 64, True),
    ]
    report = skills.check(
        release,
        [home, alias],
        pin=pin,
        state_dir=state,
        repair=True,
        discoveries=listings,
    )
    assert not report.ok and len(report.rows) == 2
    assert report.rows[0].observations["skill_discovered"].outcome == "degraded"
    assert report.rows[1].observations["skill_discovered"].outcome == "unmeasured"
    with pytest.raises(HarnessError):
        skills.repair(
            release,
            [home, skills.Home("acme", home.skills_dir, "copy")],
            pin=pin,
            state_dir=state,
        )


@needs_copy
def test_staging_and_probe_outside_discovery(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.skills import install, swap

    home = skills.Home("example", tmp_path / "home", "copy")
    pin = publish(release)
    state = tmp_path / "state"
    probed: list[Path] = []
    observed: list[Path] = []
    supported = swap.supported
    publish_stage = swap.publish

    def probe(path: Path, new: str, old: str | None) -> bool:
        probed.append(path)
        assert not path.is_relative_to(home.skills_dir)
        return supported(path, new, old)

    def publication(stage: Path, destination: Path, new: str, old: str | None) -> None:
        observed.append(stage)
        assert not stage.is_relative_to(home.skills_dir)
        assert not list(home.skills_dir.iterdir())
        publish_stage(stage, destination, new, old)

    monkeypatch.setattr(swap, "supported", probe)
    monkeypatch.setattr(install, "publish", publication)
    assert not skills.check(release, [home], state_dir=state, pin=pin).ok
    assert not observed and not probed
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    assert observed and probed


@pytest.mark.parametrize("concurrent", [False, True])
@needs_copy
def test_separate_backup_volume_branch(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrent: bool
) -> None:
    from harness_core.skills import install, swap

    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    entry = home.skills_dir / "example/SKILL.md"
    entry.write_text("before")
    folder = entry.parent.stat().st_ino

    def separate(*_: object) -> bool:
        return True

    monkeypatch.setattr(install, "cross_volume", separate)
    operation = swap.publish

    def change(stage: Path, destination: Path, new: str, old: str | None) -> None:
        assert not stage.is_relative_to(home.skills_dir)
        if concurrent:
            entry.write_text("after")
        operation(stage, destination, new, old)

    monkeypatch.setattr(install, "publish", change)
    report = skills.repair(release, [home], state_dir=state, pin=pin)
    # The folder itself is kept, so a late save is in it. No copy of it can be behind.
    (kept,) = report.rows[0].backups
    assert report.ok and kept.stat().st_ino == folder
    assert (kept / "SKILL.md").read_text() == ("after" if concurrent else "before")
    assert entry.read_bytes() == (release / "skills/example/SKILL.md").read_bytes()
    assert not list(state.rglob("SKILL.md"))


@needs_copy
def test_foreign_recreation_at_same_path(
    release: Path, tmp_path: Path, fs_type: str
) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home", "copy")
    state = tmp_path / "state"
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    path = home.skills_dir / "example"
    old = path.stat()
    for _ in range(50):
        shutil.rmtree(path)
        path.mkdir()
        (path / "SKILL.md").write_text("unowned")
        if path.stat().st_ino == old.st_ino:
            break
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert result.rows[0].state == "foreign"
    assert (path / "SKILL.md").read_text() == "unowned"
    assert not list(state.rglob("backups"))


def test_foreign_state_redirect_does_not_change_permissions(
    release: Path, tmp_path: Path
) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home")
    other = tmp_path / "other"
    other.mkdir()
    other.chmod(0o755)
    state = tmp_path / "state"
    state.symlink_to(other)
    with pytest.raises(HarnessError, match="skill_locations_invalid"):
        skills.repair(release, [home], state_dir=state, pin=pin)
    assert other.stat().st_mode & 0o777 == 0o755
    assert not list(other.iterdir())


@needs_copy
def test_existing_managed_link_can_be_converted_to_copy(
    release: Path, tmp_path: Path
) -> None:
    pin = publish(release)
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    copy = skills.Home("example", home.skills_dir, "copy")
    link = home.skills_dir / "example"
    age_link(link)
    original = preservation(link)
    before = skills.check(release, [copy], state_dir=state, pin=pin)
    row = before.rows[0]
    assert not before.ok and row.state == "layout_mismatch"
    assert row.reason == "skill_copy_required" and row.action == "none"
    assert row.observations["files_present"].outcome == "failed"
    assert row.observations["skill_discovered"].outcome == "unmeasured"
    assert preservation(link) == original and link.is_symlink()
    repaired = skills.repair(release, [copy], state_dir=state, pin=pin)
    assert repaired.ok and repaired.rows[0].before == row.state
    assert repaired.rows[0].before_reason == row.reason
    assert not link.is_symlink() and link.is_dir()
    assert skills.check(release, [copy], state_dir=state, pin=pin).ok
    assert (
        skills.repair(release, [copy], state_dir=state, pin=pin).rows[0].action
        == "none"
    )


@pytest.mark.parametrize("published", [False, True])
@needs_copy
def test_copy_required_during_link_recovery(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    from harness_core.skills import install, swap

    pin = publish(release)
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    copy = skills.Home("example", home.skills_dir, "copy")
    dest = home.skills_dir / "example"

    def interrupt(stage: Path, path: Path, new: str, old: str | None) -> None:
        if published:
            swap.publish(stage, path, new, old)
        raise OSError("interrupted")

    with monkeypatch.context() as changes:
        changes.setattr(install, "publish", interrupt)
        assert not skills.repair(release, [home], state_dir=state, pin=pin).ok
    assert dest.is_symlink() == published
    recovered = skills.repair(release, [copy], state_dir=state, pin=pin)
    assert recovered.ok and dest.is_dir() and not dest.is_symlink()
    assert skills.check(release, [copy], state_dir=state, pin=pin).ok


@needs_copy
def test_single_file_manifest(release: Path, tmp_path: Path) -> None:
    folder = release / "skills/example"
    shutil.rmtree(folder / "references")
    (folder / "SKILL.md").write_text(
        "---\nname: example\ndescription: Check\n---\nBody\n"
    )
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home", "copy")
    assert skills.repair(release, [home], state_dir=tmp_path / "state", pin=pin).ok
    assert list((home.skills_dir / "example").iterdir()) == [
        home.skills_dir / "example/SKILL.md"
    ]


def test_copy_identity_unavailable(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.skills import ownership

    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    pin = publish(release)

    def unsupported(*_: object) -> None:
        return None

    monkeypatch.setattr(ownership, "copy_generation", unsupported)
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    expected = (
        "skill_darwin_copy_unsupported"
        if sys.platform == "darwin"
        else "skill_identity_unsupported"
    )
    assert not result.ok and result.rows[0].reason == expected
    assert not list(home.skills_dir.iterdir())
    assert not list(state.rglob("SKILL.md"))


def test_broken_current_target_is_held(release: Path, tmp_path: Path) -> None:
    pin = publish(release)
    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    dest = home.skills_dir / "example"
    age_link(dest)
    old = preservation(dest)
    shutil.rmtree(release / "skills/example")
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok and result.rows[0].state == "broken_link"
    assert preservation(dest) == old


@needs_copy
def test_repair_keeps_prior_diagnosis(release: Path, tmp_path: Path) -> None:
    home = skills.Home("example", tmp_path / "home", "copy")
    state = tmp_path / "state"
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    (home.skills_dir / "example/references/note.md").unlink()
    row = skills.repair(release, [home], state_dir=state, pin=pin).rows[0]
    assert row.to_dict()["before_reason"] == "skill_file_missing"
    assert row.state == "ok" and row.reason is None


def test_displaced_after_staging(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.skills import ownership

    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    pin = publish(release)
    receipt_write = ownership.Destination.save

    def replace_before_publication(
        dest: ownership.Destination, record: ownership.Receipt | None
    ) -> None:
        receipt_write(dest, record)
        if record and record.pending and not dest.path.exists():
            dest.path.write_text("foreign")

    with monkeypatch.context() as changes:
        changes.setattr(ownership.Destination, "save", replace_before_publication)
        result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok and result.rows[0].reason == "skill_identity_changed"
    dest = home.skills_dir / "example"
    assert dest.read_text() == "foreign"
    dest.unlink()
    retry = skills.repair(release, [home], state_dir=state, pin=pin)
    assert retry.ok and retry.rows[0].action == "restored"
    assert dest.resolve() == release / "skills/example"


@pytest.mark.parametrize(
    "prior", ["link", pytest.param("copy", marks=needs_copy), "removed"]
)
@pytest.mark.parametrize("interruption", ["none", "prepared", "cleanup"])
def test_refused_upgrade_retries_after_operator_removal(
    release: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior: str,
    interruption: str,
) -> None:
    from harness_core.skills import ownership

    state = tmp_path / "state"
    home = skills.Home(
        "example", tmp_path / "home", "copy" if prior == "copy" else "link"
    )
    old = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=old).ok
    receipt = next(state.rglob("receipt.json"))
    committed = receipt.read_bytes()
    dest = home.skills_dir / "example"
    if prior == "removed":
        dest.unlink()
    new = tmp_path / "new"
    shutil.copytree(release, new)
    (new / "skills/example/references/note.md").write_text("New")
    pin = publish(new)
    arrival = tmp_path / "arrival"
    arrival.write_bytes(b"foreign\x00")
    inode = arrival.lstat().st_ino
    save = ownership.Destination.save

    def interrupt(
        target: ownership.Destination, record: ownership.Receipt | None
    ) -> None:
        if interruption == "cleanup" and record and record.pending is None:
            raise OSError("receipt restoration interrupted")
        save(target, record)
        if arrival.exists():
            if prior != "removed":
                dest.rename(tmp_path / "moved")
            arrival.rename(dest)
            if interruption == "prepared":
                raise OSError("interrupted after staging")

    def upgrade() -> skills.Report:
        return skills.repair(new, [home], state_dir=state, pin=pin, previous_pin=old)

    with monkeypatch.context() as changes:
        changes.setattr(ownership.Destination, "save", interrupt)
        first = upgrade()
    assert not first.ok
    assert dest.lstat().st_ino == inode and dest.read_bytes() == b"foreign\x00"
    after = receipt.read_bytes()
    staged = list(receipt.parent.glob("backups/*")) + list(
        receipt.parent.glob("staging/*")
    )
    dest.unlink()
    retry = upgrade()
    assert (retry.rows[0].before, retry.rows[0].state) == ("missing", "ok")
    assert (dest / "references/note.md").read_text() == "New"
    assert not list(receipt.parent.glob("staging/*"))
    assert not list(receipt.parent.glob("backups/*"))
    if interruption == "none":
        assert first.rows[0].reason == "skill_identity_changed"
        assert after == committed and not staged
    else:
        assert first.rows[0].reason == "skill_io_error"


@needs_copy
def test_failed_sync_after_exchange(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    original = os.fsync
    entry = home.skills_dir / "example/SKILL.md"
    entry.write_text("prior")

    def fail(fd: int) -> None:
        if entry.read_text() != "prior":
            raise OSError(5, "sync")
        original(fd)

    with monkeypatch.context() as changes:
        changes.setattr(os, "fsync", fail)
        assert not skills.repair(release, [home], state_dir=state, pin=pin).ok
    assert entry.read_bytes() == (release / "skills/example/SKILL.md").read_bytes()
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert result.ok and result.rows[0].action == "recovered"
    assert [p.read_text() for p in state.rglob("SKILL.md")] == ["prior"]


def test_lock_busy(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import files

    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    pin = publish(release)

    def busy(*_: object) -> None:
        raise HarnessError("state_lock_busy")

    monkeypatch.setattr(files, "exclusive_lock", busy)
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok and result.rows[0].reason == "state_lock_busy"
    assert not home.skills_dir.exists()


@needs_copy
def test_foreign_replacement_during_exchange(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.skills import install, swap

    home = skills.Home("example", tmp_path / "home", "copy")
    state = tmp_path / "state"
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    dest = home.skills_dir / "example"
    (dest / "SKILL.md").write_text("prior")
    foreign = tmp_path / "third-party"
    foreign.mkdir()
    (foreign / "SKILL.md").write_text("untouched")
    inode = foreign.stat().st_ino

    def change(stage: Path, destination: Path, new: str, old: str | None) -> None:
        destination.rename(tmp_path / "moved")
        foreign.rename(destination)
        swap.publish(stage, destination, new, old)

    monkeypatch.setattr(install, "publish", change)
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert not result.ok and result.rows[0].state == "foreign"
    assert dest.stat().st_ino == inode
    assert (dest / "SKILL.md").read_text() == "untouched"
    assert (
        skills.check(release, [home], state_dir=state, pin=pin).rows[0].state
        == "foreign"
    )
    # After the operator removes the unrelated folder, a retry must be able to install.
    shutil.rmtree(dest)
    assert (
        skills.check(release, [home], state_dir=state, pin=pin).rows[0].state
        == "missing"
    )
    # The harness's own folder stood there for that moment, so it is kept and named.
    assert [path.parent for path in state.rglob("SKILL.md")] == list(
        result.rows[0].backups
    )
    monkeypatch.setattr(install, "publish", swap.publish)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    assert (dest / "SKILL.md").read_bytes() == (
        release / "skills/example/SKILL.md"
    ).read_bytes()


@needs_copy
def test_read_only_unavailable_identity(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.skills import ownership

    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    pin = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=pin).ok
    before = {p: p.lstat().st_mtime_ns for p in state.rglob("*")}

    def unavailable(*_: object) -> None:
        return None

    monkeypatch.setattr(ownership, "copy_generation", unavailable)
    result = skills.check(release, [home], state_dir=state, pin=pin)
    assert result.rows[0].state == "unverifiable"
    assert result.rows[0].reason == "skill_identity_unsupported"
    assert result.rows[0].observations["files_present"].outcome == "degraded"
    assert result.coverage == "degraded" and not result.ok
    assert before == {p: p.lstat().st_mtime_ns for p in state.rglob("*")}


def test_darwin_copy_refusal(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from harness_core.skills import ownership

    monkeypatch.setattr(ownership, "sys", SimpleNamespace(platform="darwin"))
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home", "copy")
    pin = publish(release)
    result = skills.repair(release, [home], state_dir=state, pin=pin)
    assert result.rows[0].reason == "skill_darwin_copy_unsupported"
    assert not (home.skills_dir / "example").exists()
    assert skills.repair(
        release, [skills.Home("example", home.skills_dir)], state_dir=state, pin=pin
    ).ok


@needs_copy
def test_fresh_inodes_are_inconclusive(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import fs
    from harness_core.skills import ownership

    # Holding the removed directories open prevents Linux reusing their inodes.
    real_remove = fs.SafeDir.remove_empty
    held: list[int] = []

    def hold(parent: fs.SafeDir, name: str, expected: os.stat_result) -> None:
        held.append(
            os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent.fd
            )
        )
        real_remove(parent, name, expected)

    monkeypatch.setattr(ownership, "_PROVEN", dict[int, bool]())
    monkeypatch.setattr(fs.SafeDir, "remove_empty", hold)
    try:
        pin = publish(release)
        home = skills.Home("example", tmp_path / "home", "copy")
        result = skills.repair(release, [home], state_dir=tmp_path / "state", pin=pin)
        assert not result.ok and result.rows[0].reason == "skill_identity_unproven"
        assert 1 < len(held) <= 16
        assert not (home.skills_dir / "example").exists()
    finally:
        for fd in held:
            os.close(fd)


@pytest.mark.parametrize("as_link", [False, True], ids=["file", "link"])
@pytest.mark.parametrize("interrupted", [False, True], ids=["direct", "recovered"])
def test_foreign_arrival_during_link_upgrade(
    release: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    as_link: bool,
    interrupted: bool,
) -> None:
    from harness_core.skills import install, swap

    home = skills.Home("example", tmp_path / "home")
    state = tmp_path / "state"
    old = publish(release)
    assert skills.repair(release, [home], state_dir=state, pin=old).ok
    dest = home.skills_dir / "example"
    new_root = tmp_path / "next"
    shutil.copytree(release, new_root)
    (new_root / "skills/example/references/note.md").write_text("New")
    pin = publish(new_root)
    foreign = tmp_path / "third-party"
    payload = b"\x00unrelated\xff\n"
    if as_link:
        foreign.symlink_to("../unrelated")
    else:
        foreign.write_bytes(payload)
    inode = foreign.lstat().st_ino
    receipt = next(state.rglob("receipt.json"))
    committed = receipt.read_bytes()

    def arrive(stage: Path, destination: Path, new: str, old: str | None) -> None:
        assert new == old == "link"
        foreign.rename(destination)
        swap.publish(stage, destination, new, old)
        if interrupted:
            raise OSError("interrupted after publication")

    def upgrade() -> skills.Report:
        return skills.repair(
            new_root, [home], state_dir=state, pin=pin, previous_pin=old
        )

    with monkeypatch.context() as changes:
        changes.setattr(install, "publish", arrive)
        result = upgrade()
    if interrupted:
        assert result.rows[0].reason == "skill_io_error"
        result = upgrade()
    assert (result.ok, result.rows[0].state, dest.lstat().st_ino) == (
        False,
        "foreign",
        inode,
    )
    assert result.rows[0].reason == "skill_path_occupied"
    if as_link:
        assert os.readlink(dest) == "../unrelated"
    else:
        assert dest.read_bytes() == payload
    assert receipt.read_bytes() == committed
    assert not list((receipt.parent / "staging").iterdir())
    assert (
        skills.check(new_root, [home], state_dir=state, pin=pin).rows[0].state
        == "foreign"
    )
    dest.unlink()
    assert upgrade().ok
    assert dest.resolve() == new_root / "skills/example"


def test_abort_keeps_replaced_stage(
    release: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.skills import ownership

    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    pin = publish(release)
    save = ownership.Destination.save

    def replace_stage(
        target: ownership.Destination, record: ownership.Receipt | None
    ) -> None:
        save(target, record)
        if record and record.pending and not target.path.exists():
            target.path.write_text("foreign")
            stage = target.private / "staging" / record.pending.stage
            stage.unlink()
            stage.write_text("unexpected")

    monkeypatch.setattr(ownership.Destination, "save", replace_stage)
    assert not skills.repair(release, [home], state_dir=state, pin=pin).ok
    assert not skills.repair(release, [home], state_dir=state, pin=pin).ok
    assert (home.skills_dir / "example").read_text() == "foreign"
    assert [p.read_text() for p in state.glob("*/staging/*")] == ["unexpected"]


@pytest.mark.parametrize("prior_link", [False, True])
def test_unowned_folder_without_copy_identity(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior_link: bool
) -> None:
    from harness_core.skills import ownership

    monkeypatch.setattr(ownership, "sys", SimpleNamespace(platform="darwin"))
    state = tmp_path / "state"
    home = skills.Home("example", tmp_path / "home")
    pin = publish(release)
    dest = home.skills_dir / "example"
    if prior_link:
        assert skills.repair(release, [home], state_dir=state, pin=pin).ok
        dest.unlink()
    dest.mkdir(parents=True)
    file = dest / "SKILL.md"
    file.write_bytes(b"untouched")
    before = preservation(dest)
    for repair in (False, True):
        report = skills.check(release, [home], state_dir=state, pin=pin, repair=repair)
        row = report.rows[0]
        assert not report.ok and (row.state, row.reason) == (
            "foreign",
            "skill_path_occupied",
        )
        assert preservation(dest) == before and file.read_bytes() == b"untouched"
        assert not list(state.rglob("backups"))
