"""The scanners: text, JSON fields, a file tree and an archive (`git.scan_git` reads git objects). Each returns a
`ScanResult` of value-free hits.

Every location shown is made safe first: a path, member, ref or field segment that itself matches a pattern becomes
``<redacted>``, and control characters and undecodable bytes are escaped, so no hit, render or repr carries a value.
"""

import bisect
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import BinaryIO, Final, cast, final

from .archive import ArchiveLimits, ArchiveRun, archive_kind, read_upto
from .archive import Sink as SinkLike
from .builtins import SQLITE_MAGIC
from .model import Hit, LeakError, ScanResult
from .rules import Ruleset
from .text import (
    OVERLAP_BYTES,
    SEGMENT_BYTES,
    Reader,
    Segment,
    bom_codec,
    is_binary,
    newline_offsets,
    segments,
    str_reader,
)

_SEPARATORS: Final = re.compile(r"[/!#]")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")
_PRINTABLE: Final = re.compile(rb"[\x20-\x7e\t]{4,}")
_REDACTED: Final = "<redacted>"


@final
class Sink:
    """Hits of one scan unit, relative to where it will be emitted: (suffix, line, col, pattern id), without repeats."""

    __slots__ = ("_seen", "items")

    def __init__(self) -> None:
        self.items: list[tuple[str, int, int, str]] = []
        self._seen: set[tuple[str, int, int, str]] = set()

    def add(self, suffix: str, line: int, col: int, pattern_id: str) -> None:
        key = (suffix, line, col, pattern_id)
        if key not in self._seen:
            self._seen.add(key)
            self.items.append(key)

    def __repr__(self) -> str:
        return f"Sink(items={len(self.items)})"


def _escape(piece: str) -> str:
    safe = piece.encode("utf-8", "backslashreplace").decode("utf-8")
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", safe)


@final
class Scanner:
    """One scan: matches content and names against a ruleset and collects safe hits."""

    __slots__ = ("_display", "_hits", "_stats", "limits", "rs")

    def __init__(self, rs: Ruleset, limits: ArchiveLimits | None = None) -> None:
        self.rs = rs
        self.limits = limits if limits is not None else ArchiveLimits()
        self._hits: set[Hit] = set()
        self._display: dict[str, str] = {}
        self._stats: dict[str, int] = {}

    # --- matching ----------------------------------------------------------------------------------------------------

    def segments(
        self,
        sink: SinkLike,
        suffix: str,
        segs: Iterable[Segment],
        *,
        substring: bool,
        denylist: bool = True,
    ) -> None:
        for seg in segs:
            spans = self.rs.spans(seg.text, substring=substring, denylist=denylist)
            if not spans:
                continue
            nl = newline_offsets(seg.text)
            for start, _, pid in spans:
                k = bisect.bisect_left(nl, start)
                line_start = nl[k - 1] + 1 if k else 0
                col = start - line_start + 1 + (seg.col if k == 0 else 0)
                sink.add(suffix, seg.line + k, col, pid)

    def field(
        self,
        sink: SinkLike,
        suffix: str,
        value: str,
        *,
        substring: bool,
        denylist: bool = True,
    ) -> None:
        """A short text value (a name, a header, a link target), lines numbered from 1."""
        self.segments(
            sink,
            suffix,
            segments(*str_reader(value)),
            substring=substring,
            denylist=denylist,
        )

    def path_name(
        self, sink: SinkLike, suffix: str, name: str, *, substring: bool
    ) -> None:
        """A file or member path: its path classes (line 0, col 0) and text matches in it (line 0, col = column)."""
        for cls in self.rs.path_hits(name):
            sink.add(suffix, 0, 0, cls)
        for start, _, pid in self.rs.spans(name, substring=substring):
            sink.add(suffix, 0, start + 1, pid)

    def content(
        self,
        sink: SinkLike,
        suffix: str,
        first: bytes,
        read: Reader,
        *,
        substring: bool,
        run: ArchiveRun | None,
    ) -> str:
        """Scan one object's bytes (``first`` already read, the rest from ``read``). Returns ``archive``, ``binary`` or
        ``text``. The binary rule depends on the path, so the caller applies it from the kind returned."""
        if archive_kind(first) is not None:
            if run is not None:
                run.nested(sink, suffix, first, read)
            else:
                top = ArchiveRun(self, self.limits, substring=substring)
                top.run_stream(sink, suffix, first, read)
                self._note_archive(top)
            return "archive"
        codec = bom_codec(first)
        if codec is not None:
            text = (first + read_all(read)).decode(
                codec, "replace"
            )  # UTF-16/32: decoded whole (memory = its size)
            self.segments(
                sink, suffix, segments(*str_reader(text)), substring=substring
            )
            return "text"
        if is_binary(first):
            if first.startswith(SQLITE_MAGIC) and "binary.store" in self.rs.classes:
                sink.add(suffix, 0, 0, "binary.store")
            self._strings(sink, suffix, first, read, substring=substring)
            return "binary"
        self.segments(sink, suffix, segments(first, read), substring=substring)
        return "text"

    def _strings(
        self,
        sink: SinkLike,
        suffix: str,
        first: bytes,
        read: Reader,
        *,
        substring: bool,
    ) -> None:
        """A binary's printable ASCII runs of 4 or more bytes, matched like text. Hits: line 0, col = byte offset + 1."""
        buf = first
        base = 0
        eof = False
        while True:
            if not eof:
                more = read(SEGMENT_BYTES)
                if more:
                    buf += more
                else:
                    eof = True
            runs: list[tuple[int, bytes]] = []
            keep = len(buf)
            for m in _PRINTABLE.finditer(buf):
                if not eof and m.end() == len(buf):
                    keep = (
                        m.start()
                        if m.end() - m.start() < OVERLAP_BYTES
                        else len(buf) - OVERLAP_BYTES
                    )
                    if keep != m.start():
                        runs.append((base + m.start(), m.group()))
                    break
                runs.append((base + m.start(), m.group()))
            self._match_runs(sink, suffix, runs, substring=substring)
            if eof:
                return
            base += keep
            buf = buf[keep:]

    def _match_runs(
        self,
        sink: SinkLike,
        suffix: str,
        runs: Sequence[tuple[int, bytes]],
        *,
        substring: bool,
    ) -> None:
        if not runs:
            return
        starts: list[int] = []
        pos = 0
        for _, run in runs:
            starts.append(pos)
            pos += len(run) + 1
        text = "\n".join(run.decode("ascii") for _, run in runs)
        for start, _, pid in self.rs.spans(text, substring=substring):
            i = bisect.bisect_right(starts, start) - 1
            sink.add(suffix, 0, runs[i][0] + (start - starts[i]) + 1, pid)

    def _note_archive(self, run: ArchiveRun) -> None:
        self._stats["archive_expanded_bytes"] = max(
            self._stats.get("archive_expanded_bytes", 0), run.expanded
        )
        self._stats["archive_expanded_limit"] = self.limits.max_expanded_bytes

    def archive_file(
        self, sink: SinkLike, suffix: str, handle: BinaryIO, *, substring: bool
    ) -> None:
        """A seekable top-level archive, read in place (not copied)."""
        digest = hashlib.sha256()
        size = 0
        while chunk := handle.read(SEGMENT_BYTES):
            digest.update(chunk)
            size += len(chunk)
        handle.seek(0)
        run = ArchiveRun(self, self.limits, substring=substring)
        run.run_file(sink, suffix, handle, size, digest.hexdigest())
        self._note_archive(run)

    # --- output ------------------------------------------------------------------------------------------------------

    def display(self, raw: str) -> str:
        """``raw`` made safe to show: every segment (between ``/``, ``!`` and ``#``) that holds a match is redacted."""
        cached = self._display.get(raw)
        if cached is not None:
            return cached
        spans = self.rs.spans(raw)
        out: list[str] = []
        pos = 0
        bounds = [m.start() for m in _SEPARATORS.finditer(raw)] + [len(raw)]
        for end in bounds:
            piece = raw[pos:end]
            hit = any(
                (s < end and e > pos) or (s == e and pos <= s <= end)
                for s, e, _ in spans
            )
            out.append(_REDACTED if hit and piece else _escape(piece))
            if end < len(raw):
                out.append(raw[end])
            pos = end + 1
        shown = "".join(out)
        self._display[raw] = shown
        return shown

    def emit(self, prefix: str, sink: Sink) -> None:
        for suffix, line, col, pid in sink.items:
            self._hits.add(Hit(self.display(prefix + suffix), line, col, pid))

    def result(self) -> ScanResult:
        hits = tuple(
            sorted(self._hits, key=lambda h: (h.path, h.line, h.col, h.pattern_id))
        )
        return ScanResult(hits, self.rs.notes, tuple(sorted(self._stats.items())))

    def __repr__(self) -> str:
        return f"Scanner(hits={len(self._hits)})"


def read_all(read: Reader) -> bytes:
    parts: list[bytes] = []
    while chunk := read(SEGMENT_BYTES):
        parts.append(chunk)
    return b"".join(parts)


def _bytes_reader(data: bytes) -> tuple[bytes, Reader]:
    view = memoryview(data)
    pos = 0

    def read(n: int) -> bytes:
        nonlocal pos
        out = bytes(view[pos : pos + n])
        pos += len(out)
        return out

    return read(SEGMENT_BYTES), read


# --- entry points ----------------------------------------------------------------------------------------------------


def scan_text(
    rs: Ruleset,
    text: str | bytes,
    *,
    path: str = "text",
    limits: ArchiveLimits | None = None,
) -> ScanResult:
    """Scan one text (a commit message, a PR body, stdin). ``path`` labels the hits."""
    sc = Scanner(rs, limits)
    sink = Sink()
    first, read = str_reader(text) if isinstance(text, str) else _bytes_reader(text)
    sc.content(sink, "", first, read, substring=True, run=None)
    sc.emit(path, sink)
    return sc.result()


type Json = Mapping[str, Json] | Sequence[Json] | str | int | float | bool | None


def _pointer_part(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _flatten(value: object) -> list[tuple[str, str]]:
    """Every key and every string or number value, with its JSON pointer (keys get ``#key``)."""
    out: list[tuple[str, str]] = []
    stack: list[tuple[str, object]] = [("", value)]
    while stack:
        pointer, item = stack.pop()
        if isinstance(item, str):
            out.append((pointer, item))
        elif isinstance(item, bool) or item is None:
            continue
        elif isinstance(item, (int, float)):
            out.append((pointer, str(item)))
        elif isinstance(item, Mapping):
            mapping = cast(Mapping[object, object], item)
            children: list[tuple[str, object]] = []
            for key, child in mapping.items():
                name = str(key)
                child_pointer = f"{pointer}/{_pointer_part(name)}"
                out.append((f"{child_pointer}#key", name))
                children.append((child_pointer, child))
            stack.extend(reversed(children))
        elif isinstance(item, (list, tuple)):
            items = list(cast(Sequence[object], item))
            stack.extend(
                reversed([(f"{pointer}/{i}", child) for i, child in enumerate(items)])
            )
        else:
            raise LeakError("leak_fields_bad_type", rule="G.2")
    return out


def scan_fields(rs: Ruleset, value: Json, *, path: str = "fields") -> ScanResult:
    """Scan every key and string (or number) value of a JSON-like document in one pass over the joined fields
    (G.3). Hits point at ``<path><JSON pointer>``, with the line and column inside that field."""
    sc = Scanner(rs)
    fields = _flatten(value)
    if not fields:
        return sc.result()
    starts: list[int] = []
    line = 1
    for _, text in fields:
        starts.append(line)
        line += text.count("\n") + 1
    joined = "\n".join(text for _, text in fields)
    joint = Sink()
    sc.segments(joint, "", segments(*str_reader(joined)), substring=True)
    out = Sink()
    for _, ln, col, pid in joint.items:
        i = bisect.bisect_right(starts, ln) - 1
        out.add(fields[i][0], ln - starts[i] + 1, col, pid)
    sc.emit(path, out)
    return sc.result()


def scan_json_text(rs: Ruleset, document: str, *, path: str = "fields") -> ScanResult:
    """`scan_fields` over a JSON document given as text. Text that is not JSON is ``leak_fields_not_json``."""
    try:
        value: Json = json.loads(document)
    except ValueError:  # its message can quote the document: never shown
        raise LeakError("leak_fields_not_json", rule="G.2") from None
    return scan_fields(rs, value, path=path)


def _file(sc: Scanner, root: Path, rel: str, sink: Sink) -> None:
    full = root / rel
    try:
        st = os.lstat(full)
    except OSError:
        sink.add("", 0, 0, "scan.unreadable")
        return
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(full)
        except OSError:
            sink.add("", 0, 0, "scan.unreadable")
            return
        sc.field(
            sink, "", target, substring=True
        )  # never followed; the target is what git would store
        return
    if not stat.S_ISREG(st.st_mode):
        sink.add("", 0, 0, "scan.not_regular")
        return
    try:
        fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        sink.add("", 0, 0, "scan.unreadable")
        return
    try:
        with os.fdopen(fd, "rb") as handle:
            first = read_upto(handle.read, SEGMENT_BYTES)
            if archive_kind(first) is not None:
                handle.seek(0)
                sc.archive_file(sink, "", handle, substring=True)
                kind = "archive"
            else:
                kind = sc.content(
                    sink, "", first, handle.read, substring=True, run=None
                )
    except OSError:
        sink.add("", 0, 0, "scan.unreadable")
        return
    if (
        kind != "text"
        and "binary.not_allowed" in sc.rs.classes
        and not sc.rs.binary_allowed(rel)
    ):
        sink.add("", 0, 0, "binary.not_allowed")


def _walk(root: Path, start: str, errors: list[str]) -> list[str]:
    """Every non-directory under ``root/start`` (relative POSIX paths), never following links, skipping ``.git``."""
    found: list[str] = []
    stack = [start]
    while stack:
        rel = stack.pop()
        try:
            with os.scandir(root / rel if rel else root) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        continue
                    child = f"{rel}/{entry.name}" if rel else entry.name
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(child)
                    else:
                        found.append(child)
        except OSError:
            errors.append(rel or ".")
    return found


def scan_tree(
    rs: Ruleset,
    root: Path,
    *,
    paths: Iterable[str] | None = None,
    limits: ArchiveLimits | None = None,
) -> ScanResult:
    """Scan a file tree: every file's path and content, link targets (never followed), binaries against the allow list.
    ``paths`` (repository-relative, e.g. from ``git ls-files -co --exclude-standard``) limits the scan; without it the
    whole tree is walked except ``.git``."""
    sc = Scanner(rs, limits)
    errors: list[str] = []
    files: list[str] = []
    if paths is None:
        files = _walk(root, "", errors)
    else:
        for rel in paths:
            parts = rel.split("/")
            if rel.startswith("/") or ".." in parts or not rel:
                raise LeakError("leak_bad_path", rule="G.2")
            full = root / rel
            if full.is_dir() and not full.is_symlink():
                files += _walk(root, rel.rstrip("/"), errors)
            else:
                files.append(rel)
    for rel in errors:
        sink = Sink()
        sink.add("", 0, 0, "scan.unreadable")
        sc.emit(rel, sink)
    for rel in sorted(set(files)):
        sink = Sink()
        sc.path_name(sink, "", rel, substring=True)
        _file(sc, root, rel, sink)
        sc.emit(rel, sink)
    return sc.result()


def scan_archive(
    rs: Ruleset, source: Path | bytes, *, path: str, limits: ArchiveLimits | None = None
) -> ScanResult:
    """Scan an archive (a release artifact, a publish bundle) without extracting it. Input that is not an archive is
    scanned as text; an unknown binary is ``scan.unsupported``, since the engine cannot vouch for it."""
    sc = Scanner(rs, limits)
    sink = Sink()
    if isinstance(source, bytes):
        first, read = _bytes_reader(source)
        kind = sc.content(sink, "", first, read, substring=True, run=None)
    else:
        try:
            with open(source, "rb") as handle:
                first = read_upto(handle.read, SEGMENT_BYTES)
                if archive_kind(first) is not None:
                    handle.seek(0)
                    sc.archive_file(sink, "", handle, substring=True)
                    kind = "archive"
                else:
                    kind = sc.content(
                        sink, "", first, handle.read, substring=True, run=None
                    )
        except OSError:
            raise LeakError("leak_input_unreadable", rule="G.2") from None
    if kind == "binary":
        sink.add("", 0, 0, "scan.unsupported")
    sc.emit(path, sink)
    return sc.result()
