"""A same-tick overwrite can leave every cache-key field untouched."""

import hashlib
from collections.abc import Callable
from pathlib import Path

from harness_core.clock import ManualClock
from harness_core.skills import Snapshot
from harness_core.skills.manifest import Entry
from harness_core.skills.snapshot import Visit


def metadata(file: Path) -> tuple[int, ...]:
    s = file.stat()
    return s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_dev, s.st_ino


ENTRY = Entry("SKILL.md", 1, hashlib.sha256(b"a").hexdigest())


def test_same_tick_overwrite(
    tmp_path: Path, fs_type: str, calibrate: Callable[[Snapshot], None]
) -> None:
    cache = Snapshot()
    calibrate(cache)
    file = tmp_path / "SKILL.md"
    for _ in range(200):
        file.write_bytes(b"a")
        key = metadata(file)
        assert not Visit(cache).compare(tmp_path, "0" * 64, (ENTRY,))
        with file.open("r+b", buffering=0) as stream:
            stream.write(b"b")
        visit = Visit(cache)
        assert visit.compare(tmp_path, "0" * 64, (ENTRY,)) == "skill_file_changed"
        assert visit.hashed_files == 1
        if key == metadata(file):
            break  # Other filesystems can advance on every write.


def test_racy_boundaries_and_unknown_volume(
    tmp_path: Path, calibrate: Callable[[Snapshot], None]
) -> None:
    cache = Snapshot()
    file = tmp_path / "SKILL.md"
    file.write_bytes(b"a")
    when = max(metadata(file)[1:3])
    clock = ManualClock(when)

    def hashes() -> int:
        visit = Visit(cache, clock)
        assert not visit.compare(tmp_path, "0" * 64, (ENTRY,))
        return visit.hashed_files

    clock.advance(1)
    assert hashes() == hashes() == 1  # No volume evidence.
    calibrate(cache)
    clock.set(when + 10_000_000)
    assert hashes() == hashes() == 1
    clock.advance(1)
    assert hashes() == 1 and hashes() == 0
    clock.set(when + 500_000_000)
    assert hashes() == 1  # Wall clock rollback.
    clock.set(when - 1)
    assert hashes() == hashes() == 1  # Future metadata.
