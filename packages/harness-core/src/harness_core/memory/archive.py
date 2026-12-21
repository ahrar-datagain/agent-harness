"""Archive runs: where a note goes when it leaves a store, with what is needed to put it back.

A run is a folder ``$STATE/memory/archive/run-<UTC stamp>-<hex>/`` that holds ``manifest.jsonl`` and, for each
store, ``<store id>/notes/<path inside the store>``. A row is appended and synced before the change it describes,
so a run that stopped half-way can still be undone from its manifest. Nothing is ever deleted from a run.

The first run on a machine may be older than this module (made by a one-off script on 21 December 2026): it has
no ``format`` row and its rows are ``move``, ``edit`` and ``restore``.
"""

import errno
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any, Final

from harness_core import files, paths
from harness_core.clock import SYSTEM, Clock, filename_stamp
from harness_core.errors import HarnessError
from harness_core.memory.stores import Store

FORMAT: Final = 2
MANIFEST: Final = "manifest.jsonl"
_CHUNK: Final = 1 << 20


def root(config: paths.HarnessPaths) -> Path:
    return config.memory_dir / "archive"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(path: Path) -> tuple[str, int, os.stat_result]:
    """SHA-256, size and identity of a regular file, read through one descriptor that never follows a link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise HarnessError("memory_note_not_regular")
        sha = hashlib.sha256()
        size = 0
        while chunk := os.read(fd, _CHUNK):
            sha.update(chunk)
            size += len(chunk)
        return sha.hexdigest(), size, info
    finally:
        os.close(fd)


class Run:
    """One archive run. `create` starts it; `record` appends a synced row; `slot` names where a note will be
    kept and `take` moves it there."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    @classmethod
    def create(
        cls, config: paths.HarnessPaths, *, tool: str, clock: Clock = SYSTEM
    ) -> Run:
        base = config.ensure_state_dir(root(config))
        folder = base / f"run-{filename_stamp(clock=clock)}"
        os.mkdir(
            folder, files.DIR_MODE
        )  # never an existing folder: a run is one writer's
        run = cls(folder)
        run.record({"op": "format", "version": FORMAT, "tool": tool})
        return run

    def record(self, row: dict[str, Any]) -> None:
        """Append one row and sync it. The change the row describes happens only after this returns."""
        fd = files.open_private_append(self.folder / MANIFEST)
        try:
            files.write_all(fd, (json.dumps(row, sort_keys=True) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def slot(self, store: Store, rel: str) -> Path:
        """Where the note at ``rel`` of ``store`` is kept in this run. Its folders are made; the file is not."""
        target = self.folder / store.id / "notes" / rel
        files.ensure_private_dir(target.parent, base=self.folder)
        return target

    def take(self, source: Path, target: Path) -> tuple[str, int]:
        """Move ``source`` into the run and return the SHA-256 and size of what arrived.

        The move is one rename, so what is kept is exactly what stood at ``source`` at that instant, even if
        another writer changed it a moment before. Onto another filesystem it is a complete copy, checked, and
        the source is removed only if it is still the file that was copied."""
        try:
            os.rename(source, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            with open(source, "rb", opener=_nofollow) as handle:
                before = os.fstat(handle.fileno())
                data = handle.read()
            if not files.atomic_write(target, data, replace=False):
                raise HarnessError("memory_archive_occupied", paths=[target]) from None
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            now = os.lstat(source)
            same = (now.st_ino, now.st_size, now.st_mtime_ns) == (
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
            )
            if not same or digest(target)[0] != sha256(data):
                os.unlink(target)
                raise HarnessError("memory_note_changed", paths=[source]) from None
            os.unlink(source)
        sha, size, _ = digest(target)
        return sha, size


def _nofollow(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
