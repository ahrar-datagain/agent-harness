"""Per-volume timestamp calibration and per-file verification for read-only checks."""

import os
import tempfile
from pathlib import Path
from typing import NamedTuple

from harness_core.clock import SYSTEM, Clock, read_ns
from harness_core.errors import HarnessError

from . import tree
from .manifest import Entry


class Verified(NamedTuple):
    release_id: str
    key: tuple[int, ...]
    snapshot_at_ns: int


class Snapshot:
    """Caller-owned warm cache. Unknown volumes always take the full read path."""

    def __init__(self) -> None:
        self._verified: dict[Path, Verified] = {}
        self._margins: dict[int, int] = {}

    def calibrate(self, scratch: Path) -> int | None:
        """Explicit setup in private scratch on the volume, never inside check.

        Sample a series of ctime transitions on same-size buffered writes. Use the
        smallest observed step to avoid counting preemption as a filesystem tick.
        Unknown or coarse clocks disable reuse. Return the observed step in ns.
        """
        dev = scratch.stat().st_dev
        self._margins.pop(dev, None)
        with tempfile.TemporaryFile(dir=scratch, buffering=0) as probe:
            fd = probe.fileno()
            last = os.fstat(fd).st_ctime_ns
            steps: list[int] = []
            start = SYSTEM.monotonic_ns()
            # Bound a probe on a frozen clock. Missing evidence only disables caching.
            while len(steps) < 8 and SYSTEM.monotonic_ns() - start < 200_000_000:
                os.pwrite(fd, b"x", 0)
                now = os.fstat(fd).st_ctime_ns
                if now > last:
                    steps.append(now - last)
                last = now
        if len(steps) < 8 or min(steps) > 10_000_000:
            return None
        # The measured 2 ms coarse tick needs five ticks of separation. Scale
        # that margin up on slower volumes and retain a 10 ms floor elsewhere.
        self._margins[dev] = max(10_000_000, 5 * min(steps))
        return min(steps)

    def reusable(self, path: Path, info: os.stat_result, pin: str, now: int) -> bool:
        prior = self._verified.get(path)
        margin = self._margins.get(info.st_dev)
        latest = max(info.st_mtime_ns, info.st_ctime_ns)
        return (
            prior is not None
            and margin is not None
            and prior.release_id == pin
            and prior.key == tree.key(info)
            and latest < prior.snapshot_at_ns - margin
            and latest <= now
            and prior.snapshot_at_ns <= now
        )

    def record(self, path: Path, info: os.stat_result, pin: str, at: int) -> None:
        if info.st_dev in self._margins:
            self._verified[path] = Verified(pin, tree.key(info), at)


class Visit:
    """Hash count belongs to a check, never to the shared cache."""

    def __init__(
        self,
        snapshot: Snapshot | None = None,
        clock: Clock = SYSTEM,
        *,
        checkout: bool = False,
    ) -> None:
        self.checkout = checkout
        self.snapshot = snapshot
        self.clock = clock
        self.hashed_files = 0

    def compare(
        self,
        path: Path,
        pin: str,
        expected: tuple[Entry, ...],
        *,
        bounded: bool = False,
        at: int | None = None,
    ) -> str | None:
        """``bounded`` stops reading a tree once it holds more than ``expected`` allows.

        With ``at`` the tree is the folder that is already open there. It is
        listed and every file is read below that folder, so what the caller
        made sure of is what is compared, and ``path`` only names it.
        """
        try:
            limit = tree.allowance(row.path for row in expected) if bounded else None
            # A caller that hands over no folder reaches both functions as it always did.
            actual = (
                tree.inventory(path, checkout=self.checkout, limit=limit)
                if at is None
                else tree.inventory(path, checkout=self.checkout, limit=limit, at=at)
            )
            if any(row.path not in actual for row in expected):
                return "skill_file_missing"
            if len(expected) != len(actual):
                return "skill_file_extra"
            for row in expected:
                info = actual[row.path]
                file = path / row.path
                if info.st_size != row.bytes:
                    return "skill_file_size"
                if self.snapshot and self.snapshot.reusable(
                    file, info, pin, read_ns(clock=self.clock)
                ):
                    continue
                self.hashed_files += 1
                found = (
                    tree.read(file, info, digest=True)
                    if at is None
                    else tree.read(Path(row.path), info, digest=True, at=at)
                )
                if found.hex() != row.sha256:
                    return "skill_file_changed"
                if self.snapshot:
                    self.snapshot.record(file, info, pin, read_ns(clock=self.clock))
        except HarnessError as failure:
            return failure.code
        except OSError:
            return "skill_tree_unreadable"
        return None
