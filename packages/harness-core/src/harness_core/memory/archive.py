"""Archive runs: where a note goes when it leaves a store, with what is needed to put it back.

A run is a folder ``$STATE/memory/archive/run-<UTC stamp>-<hex>/`` that holds ``manifest.jsonl`` and, for each
store, ``<store id>/notes/<path inside the store>``. A row is appended and synced before the change it describes,
so a run that stopped half-way can still be undone from its manifest. Nothing is ever deleted from a run.

The first run on a machine may be older than this module (made by a one-off script on 21 December 2026): it has
no ``format`` row, its rows are ``move``, ``edit`` and ``restore``, and it keeps each project's notes under the
name of Claude's folder for that project instead of a store id.

This module also holds the ways a file changes hands without anything being lost: `swap_in`, which puts new text
at a name and hands back what stood there, `put_back`, which returns a file to a name only if the name is free, and
`drop`, which removes a file only while it is still the one that was seen.
"""

import errno
import hashlib
import json
import os
import secrets
import stat
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, fs, paths
from harness_core.clock import SYSTEM, Clock, filename_stamp
from harness_core.errors import HarnessError
from harness_core.memory.stores import Store

FORMAT: Final = 2
MANIFEST: Final = "manifest.jsonl"
MAX_MANIFEST_BYTES: Final = 64 << 20
"""A manifest larger than this is refused, not read: a run of a million moves is under a third of it."""
_CHUNK: Final = 1 << 20
_NO_EXCHANGE: Final = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP}
)

_REQUIRED: Final[dict[str, tuple[str, ...]]] = {
    "format": ("version",),
    "move": ("from", "to", "sha256"),
    "moved": ("to", "sha256", "size"),
    "abandoned": ("to",),
    "add": ("note", "sha256"),
    "edit": ("file", "original", "written_sha256"),
    "restore": ("note", "archived"),
    "unedit": ("file", "written_sha256"),
    "set_aside": ("note", "kept"),
    "skipped": ("from", "reason"),
}
"""Every operation a manifest may hold and the keys it cannot do without. `rows` refuses anything else, before
anything is changed."""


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


def aside_of(path: Path) -> Path:
    """A name beside ``path`` that no note has and no cleanup removes: where a file waits between two renames."""
    return path.with_name(f".{path.name}.replaced-{secrets.token_hex(8)}")


def drop(path: Path, seen: os.stat_result, *, kept_as: Path | None = None) -> None:
    """Remove the file at ``path`` through its folder's own handle, and only if it is still the file that was ``seen``.
    ``kept_as`` is the other name of a file that was just given one."""
    with fs.SafeDir.open(path.parent, root=path.parent) as folder:
        folder.remove_file(path.name, seen, published=kept_as)


def discard(aside: Path, sha: str) -> None:
    """Remove a file that `swap_in` handed back and that is kept elsewhere, while it still holds what was kept. A
    program that had it open may have saved into it since. It then stays, and both names are given."""
    now, _, seen = digest(aside)
    if now != sha:
        raise HarnessError("memory_file_changed_twice", paths=[aside])
    drop(aside, seen)


def swap_in(
    path: Path,
    data: bytes,
    *,
    expect: str | None = None,
    times_ns: tuple[int, int] | None = None,
    mode: int = files.FILE_MODE,
    aside: Path | None = None,
) -> Path | None:
    """Put ``data`` at ``path`` and return where the file that stood there now waits: ``aside``, or a name of
    its own beside ``path``.

    The two files change places in one step, so the name is never empty and what is handed back is what stood
    there at that instant. With ``expect`` (a SHA-256), the change is kept only if that is what stood there:
    otherwise the two change places again, the caller's text is removed and ``None`` is returned, so a save
    made by someone else in between is never overwritten. ``times_ns`` gives the new file an earlier time."""
    from harness_core.skills import (
        swap,
    )  # only writers need it, and a question should not pay to load it

    aside = aside or aside_of(path)
    files.atomic_write(aside, data, mode=mode, replace=False)
    ours = os.lstat(aside)
    if times_ns is not None:
        os.utime(aside, ns=times_ns)
    try:
        swap.exchange_back(aside, path)
    except OSError as exc:
        drop(aside, ours)
        if exc.errno == errno.ENOENT:
            raise HarnessError(
                "memory_note_not_found", detail={"reason": "no_such_note"}
            ) from None
        if exc.errno in _NO_EXCHANGE:
            raise HarnessError("memory_replace_unsupported") from None
        raise
    if expect is None or digest(aside)[0] == expect:
        return aside
    swap.exchange_back(aside, path)
    if digest(aside)[0] != sha256(data):
        # Two saves by someone else within the same instant. Nothing is removed: both files stay.
        raise HarnessError("memory_file_changed_twice", paths=[path, aside])
    drop(aside, ours)
    return None


def put_back(source: Path, target: Path) -> bool:
    """Move ``source`` to ``target`` only if nothing has that name. False when the name is taken."""
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        with open(source, "rb", opener=_nofollow) as handle:
            before = os.fstat(handle.fileno())
            data = handle.read()
        if not files.atomic_write(
            target, data, mode=stat.S_IMODE(before.st_mode), replace=False
        ):
            return False
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        drop(source, before)
        return True
    drop(source, os.lstat(target), kept_as=target)
    return True


class Run:
    """One archive run. `create` starts it; `record` appends a synced row; `slot` names where a note will be
    kept and `take` moves it there."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    @property
    def name(self) -> str:
        return self.folder.name

    @classmethod
    def create(
        cls,
        config: paths.HarnessPaths,
        *,
        tool: str,
        clock: Clock = SYSTEM,
        **facts: int | str,
    ) -> Run:
        base = config.ensure_state_dir(root(config))
        folder = base / f"run-{filename_stamp(clock=clock)}"
        # Never an existing folder: a run is one command's.
        os.mkdir(folder, files.DIR_MODE)
        run = cls(folder)
        run.record({"op": "format", "version": FORMAT, "tool": tool, **facts})
        return run

    @classmethod
    def named(cls, config: paths.HarnessPaths, given: str) -> Run:
        """An existing run, by its name or its path. Only a folder directly inside the archive is one."""
        folder = root(config) / Path(given).name
        by_name = Path(given).name == given
        if not (by_name or Path(os.path.abspath(given)) == folder):
            raise HarnessError("memory_run_not_found")
        if (
            not folder.name.startswith("run-")
            or folder.is_symlink()
            or not (folder / MANIFEST).is_file()
        ):
            raise HarnessError("memory_run_not_found")
        return cls(folder)

    def record(self, row: dict[str, Any]) -> None:
        """Append one row and sync it. The change the row describes happens only after this returns."""
        self.record_all([row])

    def record_all(self, rows: Sequence[dict[str, Any]]) -> None:
        """Append rows and sync once, however many there are."""
        if not rows:
            return
        text = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
        fd = files.open_private_append(self.folder / MANIFEST)
        try:
            files.write_all(fd, text.encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def rows(self) -> list[dict[str, Any]]:
        """Every row, checked: an operation this build does not know, or a row without a key it needs, refuses
        the whole manifest. A last line cut short by a crash is not a row and is left out."""
        path = self.folder / MANIFEST
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise HarnessError("memory_manifest_too_large", paths=[path])
        lines = path.read_bytes().split(b"\n")
        cut = (
            lines.pop()
        )  # empty when the file ends with a newline, as every complete row does
        out: list[dict[str, Any]] = []
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                loaded = json.loads(line)
            except ValueError:
                loaded = None
            row = cast(dict[str, Any], loaded) if isinstance(loaded, dict) else {}
            needs = _REQUIRED.get(str(row.get("op")))
            if needs is None or any(
                not isinstance(row.get(key), (str, int)) for key in needs
            ):
                raise HarnessError("memory_manifest_invalid", detail={"line": number})
            out.append(row)
        if cut.strip():
            try:
                json.loads(cut)
            except ValueError:
                return out
            raise HarnessError(
                "memory_manifest_invalid", detail={"line": len(lines) + 1}
            )
        return out

    def holds(self, path: Path) -> bool:
        """Whether ``path`` is inside this run, with no link on the way from the run's folder to it. The run's
        folder itself may be reached through a link (a home that is one): only what is inside it is judged."""
        base = Path(os.path.realpath(self.folder))
        real = Path(os.path.realpath(path))
        if not real.is_relative_to(base) or real == base:
            return False
        inside = real.relative_to(base).parts
        return Path(os.path.abspath(path)).parts[-len(inside) :] == inside

    def slot(self, store: Store, rel: str, kind: str = "notes") -> Path:
        """Where the file at ``rel`` of ``store`` is kept in this run. Its folders are made; the file is not."""
        target = self.folder / store.id / kind / rel
        files.ensure_private_dir(target.parent, base=self.folder)
        return target

    def free_slot(self, store: Store, rel: str, kind: str) -> Path:
        """`slot`, or the same name with a number after it when one run keeps several versions of a file."""
        target = self.slot(store, rel, kind)
        count = 1
        while os.path.lexists(target):
            count += 1
            target = target.with_name(f"{Path(rel).name}.{count}")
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
            arrived, _, copy = digest(target)
            if not same or arrived != sha256(data):
                drop(target, copy)
                raise HarnessError("memory_note_changed", paths=[source]) from None
            drop(source, before)
        sha, size, _ = digest(target)
        return sha, size


def runs(config: paths.HarnessPaths, *, limit: int) -> tuple[list[Run], int]:
    """The newest ``limit`` runs, newest first, and how many there are in all. Run names start with their time,
    so the order is the order of the names."""
    try:
        with os.scandir(root(config)) as listing:
            names = sorted(
                (
                    entry.name
                    for entry in listing
                    if entry.name.startswith("run-")
                    and entry.is_dir(follow_symlinks=False)
                ),
                reverse=True,
            )
    except FileNotFoundError:
        return [], 0
    return [Run(root(config) / name) for name in names[:limit]], len(names)


def summary(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    """What a run did, counted from its rows: notes moved, notes put back, files edited, edits taken back. A
    step that was recorded and then abandoned is not counted."""
    listed = list(rows)
    abandoned = {str(row["to"]) for row in listed if row["op"] == "abandoned"}
    return {
        "moved": sum(
            1
            for row in listed
            if row["op"] == "move" and str(row["to"]) not in abandoned
        ),
        "put_back": sum(1 for row in listed if row["op"] == "restore"),
        "files_edited": sum(
            1
            for row in listed
            if row["op"] == "edit" and str(row["original"]) not in abandoned
        ),
        "edits_taken_back": sum(1 for row in listed if row["op"] == "unedit"),
    }


def _nofollow(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
