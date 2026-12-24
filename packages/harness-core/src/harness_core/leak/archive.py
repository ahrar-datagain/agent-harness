"""Archives: tar (plain or compressed), zip, and single compressed streams (gzip, bzip2, xz, zstd), nested within a depth budget,
read without extracting anything to the file system.

What is scanned: every member's path (path rules and text rules) and content (text, binary strings, or a nested
archive); tar link targets, ``uname``, ``gname`` and pax headers (the tar user name is the login of whoever built it);
zip archive and member comments; gzip ``FNAME`` and ``FCOMMENT`` headers.

What is refused (loudly, never passed): an encrypted member (``scan.encrypted``), an unsupported method
(``scan.unsupported``), a corrupt archive or member (``scan.unreadable``), an archive that contains one of its own
ancestors (``scan.archive_cycle``, zip and gzip quines), and an expansion past the limits (``scan.archive_bomb``).

Nested archives are processed from an explicit work stack (no recursion). Each is materialised once (zip needs random
access): in memory up to `ArchiveLimits.memory_bytes`, beyond that in a 0600 file inside a 0700 directory made for this
scan and deleted when it ends. Identical siblings are scanned once. A deeper copy must still meet the depth limit.
"""

import bz2
import gzip
import hashlib
import io
import lzma
import os
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Buffer, Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final, Protocol, final

from harness_core import fs
from harness_core.errors import HarnessError

from .model import LeakError
from .text import SEGMENT_BYTES, Reader

# --- limits ----------------------------------------------------------------------------------------------------------
#
# Measured in December 2026 on an 18-core Linux host with 94 GiB of memory: 84 real archives of 2 MB or more (npm package tarballs, pip wheels and
# browser-build zips in the local package caches). Largest expansion 444.6 MB; largest whole-archive ratio 11.7x;
# median ratio 3.2x. The limits are that measurement times a stated headroom. They are defaults: callers pass their
# own `ArchiveLimits` from configuration.

MEASURED_MAX_EXPANDED_BYTES: Final = 444_600_000
MEASURED_MAX_RATIO: Final = 11.7
HEADROOM: Final = 10

MAX_EXPANDED_BYTES: Final = MEASURED_MAX_EXPANDED_BYTES * HEADROOM
"""4.4 GB: total bytes one archive (all nesting levels together) may expand to before it is refused as a bomb."""

# A source release tarball inside a distribution zip measured two archive
# levels (a compressed tar is streamed as one). Use the same 10x headroom
# to bound ancestor sets and member paths even for tiny nested archives.
MEASURED_MAX_DEPTH: Final = 2
MAX_DEPTH: Final = MEASURED_MAX_DEPTH * HEADROOM

MAX_RATIO: Final = MEASURED_MAX_RATIO * HEADROOM
"""117x: expansion over the archive's own size, judged once the expansion passes `RATIO_FLOOR_BYTES`."""

RATIO_FLOOR_BYTES: Final = 64 << 20
"""64 MiB: below this an archive is never judged by its ratio. Scanning 64 MiB takes about two seconds here, so a tiny
archive of highly compressible text, whatever its ratio, costs nothing worth refusing it for."""

MEMORY_BYTES: Final = 64 << 20
"""64 MiB: a nested archive up to this size is held in memory; a larger one spills to a private file. Ten concurrent
scans then hold at most 640 MiB, under 1% of that host's 94 GiB, so a scan cannot starve other sessions."""

_COPY_CHUNK: Final = 1 << 20
_TAR_MAGIC_AT: Final = 257


@dataclass(frozen=True, slots=True)
class ArchiveLimits:
    """Configuration for archive scanning. ``spill_dir`` is where a private spill directory is made; None means the
    system temporary directory (``tempfile.mkdtemp`` makes it 0700). The harness CLI passes its cache directory."""

    memory_bytes: int = MEMORY_BYTES
    max_expanded_bytes: int = MAX_EXPANDED_BYTES
    max_ratio: float = MAX_RATIO
    ratio_floor_bytes: int = RATIO_FLOOR_BYTES
    spill_dir: Path | None = None
    max_depth: int = MAX_DEPTH

    def __post_init__(self) -> None:
        if (
            min(self.memory_bytes, self.max_expanded_bytes, self.ratio_floor_bytes) <= 0
            or self.max_ratio <= 0
            or type(self.max_depth) is not int
            or self.max_depth < 1
        ):
            raise LeakError("leak_archive_limits_invalid", rule="G.2")


# --- kinds -----------------------------------------------------------------------------------------------------------

_MAGIC: Final = (
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),
    (b"PK\x07\x08", "zip"),
    (b"\x1f\x8b", "gzip"),
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
)


def archive_kind(head: bytes) -> str | None:
    """``zip``, ``tar``, ``gzip``, ``bzip2``, ``xz``, ``zstd``, or None, from the first bytes."""
    for magic, kind in _MAGIC:
        if head.startswith(magic):
            return kind
    if head.startswith(b"BZh") and head[3:4].isdigit() and head[3:4] != b"0":
        return "bzip2"
    if head[_TAR_MAGIC_AT : _TAR_MAGIC_AT + 5] == b"ustar":
        return "tar"
    return None


def _decompressor(kind: str, raw: BinaryIO) -> io.BufferedIOBase:
    if kind == "gzip":
        return gzip.GzipFile(fileobj=raw, mode="rb")
    if kind == "bzip2":
        return bz2.BZ2File(raw, mode="rb")
    if kind == "xz":
        return lzma.LZMAFile(raw, mode="rb")
    from compression import zstd  # CPython 3.14+

    return zstd.ZstdFile(raw, mode="rb")


def _gzip_header_fields(head: bytes) -> list[tuple[str, bytes]]:
    """RFC 1952 FNAME and FCOMMENT of the first member, if present and complete in ``head``."""
    if len(head) < 10:
        return []
    flags = head[3]
    pos = 10
    out: list[tuple[str, bytes]] = []
    if flags & 0x04:
        if len(head) < pos + 2:
            return out
        pos += 2 + int.from_bytes(head[pos : pos + 2], "little")
    for bit, label in ((0x08, "gzip-name"), (0x10, "gzip-comment")):
        if flags & bit:
            end = head.find(b"\0", pos)
            if end < 0:
                return out
            out.append((label, head[pos:end]))
            pos = end + 1
    return out


# --- the host the archive code calls back into -----------------------------------------------------------------------


class Sink(Protocol):
    def add(self, suffix: str, line: int, col: int, pattern_id: str) -> None: ...


class Host(Protocol):
    """What archive scanning needs from the scanner (`scan.Scanner` implements it)."""

    def content(
        self,
        sink: Sink,
        suffix: str,
        first: bytes,
        read: Reader,
        *,
        substring: bool,
        run: ArchiveRun | None,
    ) -> str: ...

    def binary_allowed(self, path: str) -> bool: ...

    def path_name(
        self, sink: Sink, suffix: str, name: str, *, substring: bool
    ) -> None: ...

    def field(
        self, sink: Sink, suffix: str, value: str, *, substring: bool
    ) -> None: ...


class ArchiveBomb(Exception):
    """Internal: raised from inside a read when the expansion passes a limit; never leaves this module's run."""


def read_upto(read: Reader, n: int) -> bytes:
    """Read until ``n`` bytes or the end."""
    parts: list[bytes] = []
    got = 0
    while got < n:
        chunk = read(n - got)
        if not chunk:
            break
        parts.append(chunk)
        got += len(chunk)
    return b"".join(parts)


@dataclass(slots=True)
class _Item:
    source: BinaryIO
    suffix: str
    ancestors: frozenset[str]
    head: bytes


@final
class ArchiveRun:
    """One top-level archive and everything nested in it, under one expansion budget."""

    def __init__(self, host: Host, limits: ArchiveLimits, *, substring: bool) -> None:
        self._host = host
        self._limits = limits
        self._top_size = 1
        self._substring = substring
        self.expanded = 0
        self.depth = 1
        self._stack: list[_Item] = []
        self._seen: dict[str, int] = {}
        self._spill_dir: fs.SafeDir | None = None
        self._spills = ExitStack()
        self.cleanup_failures = 0
        self._open: list[BinaryIO] = []
        self._current: frozenset[str] = frozenset()

    # -- budget --

    def _take(self, n: int) -> None:
        self.expanded += n
        limits = self._limits
        if self.expanded > limits.max_expanded_bytes or (
            self.expanded > limits.ratio_floor_bytes
            and self.expanded > limits.max_ratio * self._top_size
        ):
            raise ArchiveBomb()

    def counted(self, read: Callable[[int], bytes]) -> Reader:
        def counted_read(n: int) -> bytes:
            chunk = read(n)
            self._take(len(chunk))
            return chunk

        return counted_read

    # -- materialising --

    def _spill_file(self) -> BinaryIO:
        try:
            if self._spill_dir is None:
                self._spill_dir = self._spills.enter_context(
                    fs.temporary_area("leak-spill-", parent=self._limits.spill_dir)
                )
            area = self._spill_dir
            fd, name = tempfile.mkstemp(dir=str(area.path))
            try:
                area.remove_file(Path(name).name, os.fstat(fd))
                handle = os.fdopen(fd, "w+b")
            except BaseException:
                os.close(fd)
                raise
        except OSError, HarnessError:
            raise LeakError("leak_spill_unavailable", rule="G.2") from None
        self._open.append(handle)
        return handle

    def materialise(self, first: bytes, read: Reader) -> tuple[BinaryIO, str, int]:
        """Copy a stream into memory, or into a spill file past `memory_bytes`; return it rewound, its sha256 and size."""
        digest = hashlib.sha256()
        buffer = io.BytesIO()
        target: BinaryIO = buffer
        size = 0
        chunk = first
        while chunk:
            digest.update(chunk)
            size += len(chunk)
            if target is buffer and size > self._limits.memory_bytes:
                spill = self._spill_file()
                spill.write(buffer.getvalue())
                buffer = io.BytesIO()
                target = spill
            target.write(chunk)
            chunk = read(_COPY_CHUNK)
        target.seek(0)
        return target, digest.hexdigest(), size

    def push(
        self,
        sink: Sink,
        suffix: str,
        first: bytes,
        read: Reader,
        ancestors: frozenset[str],
    ) -> None:
        depth = len(ancestors) + 1
        self.depth = max(self.depth, depth)
        if depth > self._limits.max_depth:
            sink.add(suffix, 0, 0, "scan.archive_bomb")
            return
        source, sha, _ = self.materialise(first, read)
        if sha in ancestors:
            sink.add(suffix, 0, 0, "scan.archive_cycle")
            return
        # A previous shallower copy cannot certify this copy's descendants.
        if self._seen.get(sha, 0) >= depth:
            return
        self._seen[sha] = depth
        self._stack.append(
            _Item(source, suffix, ancestors | {sha}, source.read(SEGMENT_BYTES))
        )
        source.seek(0)

    # -- running --

    def run_file(
        self, sink: Sink, suffix: str, source: BinaryIO, size: int, sha: str
    ) -> None:
        """Scan a seekable top-level archive (at offset 0) and everything nested in it."""
        self._top_size = max(size, 1)
        self._drive(sink, suffix, lambda: (source, sha))

    def run_stream(self, sink: Sink, suffix: str, first: bytes, read: Reader) -> None:
        """Materialise a top-level archive from a stream, then scan it and everything nested in it."""

        def start() -> tuple[BinaryIO, str]:
            source, sha, size = self.materialise(first, read)
            self._top_size = max(size, 1)
            return source, sha

        self._drive(sink, suffix, start)

    def _drive(
        self, sink: Sink, suffix: str, start: Callable[[], tuple[BinaryIO, str]]
    ) -> None:
        """Any limit is a `scan.archive_bomb` hit on the top archive; the rest of it is then not scanned, which is a
        refusal, never a pass. Spill files and the spill directory are removed whatever happens."""
        try:
            source, sha = start()
            self._seen[sha] = 1
            head = source.read(SEGMENT_BYTES)
            source.seek(0)
            self._stack.append(_Item(source, suffix, frozenset((sha,)), head))
            while self._stack:
                self._one(sink, self._stack.pop())
        except ArchiveBomb:
            sink.add(suffix, 0, 0, "scan.archive_bomb")
        finally:
            self._stack.clear()
            for handle in self._open:
                handle.close()
            self._open.clear()
            if self._spill_dir is not None:
                try:
                    self._spills.close()
                except OSError, HarnessError:
                    # An incomplete cleanup must not change a completed scan's verdict.
                    self.cleanup_failures += 1
                    print(
                        "warning archive_cleanup_failed: retained private spill directory",
                        file=sys.stderr,
                    )
                self._spill_dir = None

    def _one(self, sink: Sink, item: _Item) -> None:
        kind = archive_kind(item.head)
        try:
            if kind == "zip":
                self._zip(sink, item)
            elif kind == "tar":
                self._tar(sink, item, item.source)
            elif kind is not None:
                self._compressed(sink, item, kind)
        except ArchiveBomb:
            raise
        except LeakError:
            raise
        except NotImplementedError, ImportError:
            sink.add(item.suffix, 0, 0, "scan.unsupported")
        except (
            Exception
        ):  # any failure to read is a loud, value-free finding, never a pass
            sink.add(item.suffix, 0, 0, "scan.unreadable")

    def _member(
        self,
        sink: Sink,
        suffix: str,
        read: Reader,
        ancestors: frozenset[str],
        name: str | None = None,
    ) -> None:
        first = read_upto(read, SEGMENT_BYTES)
        self._current = ancestors
        kind = self._host.content(
            sink, suffix, first, read, substring=self._substring, run=self
        )
        # Only a real member path can grant an allowance. A wrapper's
        # name or a gzip metadata label cannot authorize its payload.
        if kind == "binary" and (name is None or not self._host.binary_allowed(name)):
            sink.add(suffix, 0, 0, "scan.unsupported")

    def nested(self, sink: Sink, suffix: str, first: bytes, read: Reader) -> None:
        """Called by the host when a member's content is itself an archive: queue it under the current ancestors."""
        self.push(sink, suffix, first, read, self._current)

    def _zip(self, sink: Sink, item: _Item) -> None:
        host = self._host
        with zipfile.ZipFile(item.source) as zf:
            if zf.comment:
                host.field(
                    sink,
                    f"{item.suffix}#comment",
                    zf.comment.decode("utf-8", "replace"),
                    substring=True,
                )
            for info in zf.infolist():
                member = f"{item.suffix}!{info.filename}"
                host.path_name(sink, member, info.filename, substring=True)
                if info.comment:
                    host.field(
                        sink,
                        f"{member}#comment",
                        info.comment.decode("utf-8", "replace"),
                        substring=True,
                    )
                if info.is_dir():
                    continue
                if info.flag_bits & 0x1:
                    sink.add(member, 0, 0, "scan.encrypted")
                    continue
                try:
                    with zf.open(info) as stream:
                        self._member(
                            sink,
                            member,
                            self.counted(stream.read),
                            item.ancestors,
                            info.filename,
                        )
                except ArchiveBomb:
                    raise
                except LeakError:
                    raise
                except NotImplementedError:
                    sink.add(member, 0, 0, "scan.unsupported")
                except (
                    Exception
                ):  # a member that cannot be read is a finding, never a pass
                    sink.add(member, 0, 0, "scan.unreadable")

    def _tar(self, sink: Sink, item: _Item, stream: BinaryIO) -> None:
        host = self._host
        with tarfile.open(fileobj=stream, mode="r|") as tf:
            for header in tf:
                member = f"{item.suffix}!{header.name}"
                host.path_name(sink, member, header.name, substring=True)
                for label, value in (("uname", header.uname), ("gname", header.gname)):
                    if value:
                        host.field(sink, f"{member}#{label}", value, substring=True)
                if header.issym() or header.islnk():
                    host.field(sink, f"{member}#link", header.linkname, substring=True)
                for key, value in header.pax_headers.items():
                    host.field(sink, f"{member}#pax", f"{key}={value}", substring=True)
                if not header.isreg():
                    continue
                extracted = tf.extractfile(header)
                if extracted is None:
                    continue
                self._member(
                    sink,
                    member,
                    self.counted(extracted.read),
                    item.ancestors,
                    header.name,
                )
            for key, value in tf.pax_headers.items():
                host.field(sink, f"{item.suffix}#pax", f"{key}={value}", substring=True)

    def _compressed(self, sink: Sink, item: _Item, kind: str) -> None:
        if kind == "gzip":
            for label, value in _gzip_header_fields(item.head):
                self._host.field(
                    sink,
                    f"{item.suffix}#{label}",
                    value.decode("latin-1"),
                    substring=True,
                )
        with _decompressor(kind, item.source) as plain:
            read = self.counted(plain.read)
            first = read_upto(read, SEGMENT_BYTES)
            if archive_kind(first) == "tar":
                self._tar(sink, item, io.BufferedReader(_Prefixed(first, read)))
                return
            self._member(sink, item.suffix, _replay(first, read), item.ancestors)


def _replay(first: bytes, read: Reader) -> Reader:
    """A reader that yields ``first`` again, then the rest."""
    pending = [first]

    def again(n: int) -> bytes:
        if pending:
            head = pending[0]
            out, rest = head[:n], head[n:]
            if rest:
                pending[0] = rest
            else:
                pending.clear()
            return out
        return read(n)

    return again


class _Prefixed(io.RawIOBase):
    """A read-only stream of ``first`` then ``read``: lets tarfile read what was already sniffed."""

    def __init__(self, first: bytes, read: Reader) -> None:
        self._read = _replay(first, read)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        view = memoryview(buffer).cast("B")
        data = self._read(len(view))
        view[: len(data)] = data
        return len(data)
