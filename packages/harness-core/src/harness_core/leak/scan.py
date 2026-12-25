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
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final, cast, final

from . import media
from .archive import ArchiveLimits, ArchiveRun, archive_kind, read_upto
from .archive import Sink as SinkLike
from .builtins import PRODUCT, SQLITE_MAGIC
from .model import Evidence, Hit, LeakError, Match, ScanResult
from .rules import Ruleset
from .text import (
    MIN_ENTRY_CHARS,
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
_ASCII_RUN: Final = rb"[\x20-\x7e\t]"
_PRINTABLE: Final = re.compile(_ASCII_RUN + rb"{%d,}" % MIN_ENTRY_CHARS)
_PARTIAL_RUN: Final = re.compile(_ASCII_RUN + rb"+\Z")
_REDACTED: Final = "<redacted>"


@final
class Sink:
    """Hits of one scan unit, relative to where it will be emitted: (suffix, line, col, pattern id), without repeats."""

    __slots__ = ("_seen", "items", "values", "whole", "media")

    def __init__(self) -> None:
        self.items: list[tuple[str, int, int, str]] = []
        self.values: dict[tuple[str, int, int, str], str] = {}
        self.whole = ""
        self.media = ""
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

    __slots__ = ("_display", "_hits", "_stats", "limits", "rs", "evidence")

    def __init__(
        self,
        rs: Ruleset,
        limits: ArchiveLimits | None = None,
        *,
        evidence: Evidence | None = None,
    ) -> None:
        self.evidence = evidence
        self.rs = rs
        self.limits = limits if limits is not None else ArchiveLimits()
        self._hits: set[Hit] = set()
        self._display: dict[str, str] = {}
        self._stats: dict[str, int] = {}

    # --- matching ----------------------------------------------------------------------------------------------------

    def _record(
        self, sink: SinkLike, suffix: str, line: int, col: int, pid: str, value: str
    ) -> None:
        sink.add(suffix, line, col, pid)
        if self.evidence is not None and isinstance(sink, Sink):
            sink.values[(suffix, line, col, pid)] = self.evidence.token("match", value)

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
            spans = self.rs.spans(
                seg.text,
                substring=substring,
                denylist=denylist,
                cut_start=bool(seg.col),
                cut_end=seg.continues,
            )
            if not spans:
                continue
            nl = newline_offsets(seg.text)
            for start, stop, pid in spans:
                k = bisect.bisect_left(nl, start)
                line_start = nl[k - 1] + 1 if k else 0
                col = start - line_start + 1 + (seg.col if k == 0 else 0)
                self._record(sink, suffix, seg.line + k, col, pid, seg.text[start:stop])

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
            self._record(sink, suffix, 0, 0, cls, name)
        for start, stop, pid in self.rs.spans(name, substring=substring):
            self._record(sink, suffix, 0, start + 1, pid, name[start:stop])

    def object_content(
        self, sink: Sink, first: bytes, read: Reader, *, substring: bool
    ) -> str:
        """Capture a whole-object comparison key on the same streaming read."""
        if self.evidence is None:
            return self.content(sink, "", first, read, substring=substring, run=None)
        digest = hashlib.sha256(first)

        def counted(n: int) -> bytes:
            data = read(n)
            digest.update(data)
            return data

        kind = self.content(sink, "", first, counted, substring=substring, run=None)
        while counted(SEGMENT_BYTES):
            pass
        sink.whole = self.evidence.token("binary", digest.hexdigest())
        if self.rs.classes == PRODUCT:
            sink.media = media.signature(first)
            if kind == "text" and (
                first.startswith((b"%PDF-", b"\x7fELF", b"PK\x03\x04"))
            ):
                kind = "binary"
        return kind

    def binary_refusal(self, path: str, kind: str, content: Sink) -> bool:
        if "binary.not_allowed" not in self.rs.classes:
            return False
        if self.evidence is not None and self.rs.classes == PRODUCT:
            return (
                kind in ("binary", "archive") or media.binary_path(path)
            ) and media.suffix(path) not in content.media.split()
        return kind in ("binary", "archive") and not self.rs.binary_allowed(path)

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
        """Printable ASCII runs long enough for a literal, matched like text. Hits: line 0, col = byte offset + 1."""
        buf = first
        base = 0
        cut_start = False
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
            cut_end = False
            for m in _PRINTABLE.finditer(buf):
                if not eof and m.end() == len(buf):
                    keep = max(m.start(), len(buf) - OVERLAP_BYTES - 2)
                    cut_end = keep > m.start()
                    if not cut_end:
                        break
                runs.append((base + m.start(), m.group()))
            if not eof and keep == len(buf):
                # Even one trailing byte can start a name in the next read.
                tail = _PARTIAL_RUN.search(buf, max(0, len(buf) - MIN_ENTRY_CHARS + 1))
                if tail:
                    keep = tail.start()
            self._match_runs(
                sink,
                suffix,
                runs,
                substring=substring,
                cut_start=cut_start,
                cut_end=cut_end,
            )
            cut_start = cut_end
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
        cut_start: bool,
        cut_end: bool,
    ) -> None:
        if not runs:
            return
        starts: list[int] = []
        pos = 0
        for _, run in runs:
            starts.append(pos)
            pos += len(run) + 1
        text = "\n".join(run.decode("ascii") for _, run in runs)
        for start, stop, pid in self.rs.spans(
            text, substring=substring, cut_start=cut_start, cut_end=cut_end
        ):
            i = bisect.bisect_right(starts, start) - 1
            self._record(
                sink,
                suffix,
                0,
                runs[i][0] + (start - starts[i]) + 1,
                pid,
                text[start:stop],
            )

    def binary_allowed(self, path: str) -> bool:
        return self.rs.binary_allowed(path)

    def _note_archive(self, run: ArchiveRun) -> None:
        if run.cleanup_failures:
            self._stats["archive_cleanup_failures"] = (
                self._stats.get("archive_cleanup_failures", 0) + run.cleanup_failures
            )
        self._stats["archive_depth"] = max(
            self._stats.get("archive_depth", 0), run.depth
        )
        self._stats["archive_depth_limit"] = self.limits.max_depth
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
        cursor = 0
        for end in bounds:
            piece = raw[pos:end]
            hit = False
            while cursor < len(spans):
                start, stop, _ = spans[cursor]
                if stop > pos or start == stop == pos:
                    hit = start < end or start == stop == end
                    break
                cursor += 1
            out.append(_REDACTED if hit and piece else _escape(piece))
            if end < len(raw):
                out.append(raw[end])
            pos = end + 1
        shown = "".join(out)
        self._display[raw] = shown
        return shown

    def emit(
        self,
        prefix: str,
        sink: Sink,
        *,
        source: str = "",
        binary: bool = False,
        commit: str = "",
    ) -> None:
        # A product archive with an unreadable member already requires a
        # decision on every byte of the outer file. Keep concrete findings
        # inside it. Missing objects and failed reads have no whole-file key.
        covered = (
            self.evidence is not None
            and self.rs.classes == PRODUCT
            and sink.whole
            and ("", 0, 0, "binary.not_allowed") in sink.items
        )
        for item in sink.items:
            suffix, line, col, pid = item
            if covered and pid.startswith("scan."):
                continue
            # Keep matches in the sink for path redaction and clean-blob
            # cache eligibility. Count them only once per emitted finding.
            if self.rs.allow_literal(pid):
                continue
            hit = Hit(self.display(prefix + suffix), line, col, pid)
            self._hits.add(hit)
            if self.evidence is not None:
                value = (
                    sink.whole
                    if binary or pid.startswith("binary.")
                    else sink.values.get(item, "")
                )
                path = prefix + suffix
                if (
                    source
                    and prefix.startswith(("commit:", "tag:"))
                    and prefix.endswith(":")
                ):
                    path = (
                        "message"
                        if suffix == "message" and prefix.startswith("commit:")
                        else prefix.split(":")[0] + ":" + suffix
                    )
                file, place = (self.evidence.token("path", p) for p in (prefix, path))
                self.evidence.matches.append(
                    Match(hit, source, file, place, value, commit)
                )

    def result(self) -> ScanResult:
        hits = tuple(
            sorted(self._hits, key=lambda h: (h.path, h.line, h.col, h.pattern_id))
        )
        notes = self.rs.notes
        if failed := self._stats.get("archive_cleanup_failures"):
            notes = (*notes, f"archive_cleanup_failed count={failed}")
        return ScanResult(hits, notes, tuple(sorted(self._stats.items())))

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
    evidence: Evidence | None = None,
    limits: ArchiveLimits | None = None,
) -> ScanResult:
    """Scan one text (a commit message, a PR body, stdin). ``path`` labels the hits."""
    sc = Scanner(rs, limits, evidence=evidence)
    sink = Sink()
    first, read = str_reader(text) if isinstance(text, str) else _bytes_reader(text)
    sc.content(sink, "", first, read, substring=True, run=None)
    sc.emit(path, sink)
    return sc.result()


type Json = Mapping[str, Json] | Sequence[Json] | str | int | float | bool | None


@dataclass(slots=True, repr=False)
class _Pointer:
    """A shared component. Mark matched keys before rendering any descendant."""

    parent: _Pointer | None
    part: str
    redacted: bool = False

    def render(self) -> str:
        parts: list[str] = []
        node: _Pointer | None = self
        while node is not None:
            part = (
                _REDACTED
                if node.redacted
                else node.part.replace("~", "~0").replace("/", "~1")
            )
            parts.append("/" + part)
            node = node.parent
        return "".join(reversed(parts))


def _flatten(value: object) -> list[tuple[_Pointer | None, str, bool]]:
    """Each pointer, unescaped field and whether this is the key itself."""
    out: list[tuple[_Pointer | None, str, bool]] = []
    stack: list[tuple[_Pointer | None, object]] = [(None, value)]
    while stack:
        pointer, item = stack.pop()
        if isinstance(item, str):
            out.append((pointer, item, False))
        elif isinstance(item, bool) or item is None:
            continue
        elif isinstance(item, (int, float)):
            out.append((pointer, str(item), False))
        elif isinstance(item, Mapping):
            mapping = cast(Mapping[object, object], item)
            children: list[tuple[_Pointer, object]] = []
            for key, child in mapping.items():
                name = str(key)
                child_pointer = _Pointer(pointer, name)
                out.append((child_pointer, name, True))
                children.append((child_pointer, child))
            stack.extend(reversed(children))
        elif isinstance(item, (list, tuple)):
            items = cast(Sequence[object], item)
            for i in reversed(range(len(items))):
                stack.append((_Pointer(pointer, str(i)), items[i]))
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
    for _, text, _ in fields:
        starts.append(line)
        line += text.count("\n") + 1
    joined = "\n".join(text for _, text, _ in fields)
    joint = Sink()
    sc.segments(joint, "", segments(*str_reader(joined)), substring=True)
    # Resolve each hit once, in field order. A matched key hides its entire
    # component even when pointer escaping would change the matching text.
    locations: dict[int, list[tuple[int, int, str]]] = {}
    i = 0
    for _, ln, col, pid in joint.items:
        while i + 1 < len(starts) and starts[i + 1] <= ln:
            i += 1
        pointer, _, is_key = fields[i]
        if is_key and pointer is not None:
            pointer.redacted = True
        locations.setdefault(i, []).append((ln - starts[i] + 1, col, pid))
    out = Sink()
    for index, hits in locations.items():
        pointer, _, is_key = fields[index]
        suffix = pointer.render() if pointer is not None else ""
        if is_key:
            suffix += "#key"
        for ln, col, pid in hits:
            out.add(suffix, ln, col, pid)
    sc.emit(path, out)
    return sc.result()


def scan_json_text(rs: Ruleset, document: str, *, path: str = "fields") -> ScanResult:
    """`scan_fields` over a JSON document given as text. Text that is not JSON is ``leak_fields_not_json``."""
    try:
        value: Json = json.loads(document)
    except ValueError:  # its message can quote the document: never shown
        raise LeakError("leak_fields_not_json", rule="G.2") from None
    return scan_fields(rs, value, path=path)


def regular_reader(path: str, flags: int) -> int:
    """Opener shared by the tree and archive scanners. Validate what we opened."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not_regular")
        return fd
    except BaseException:
        os.close(fd)
        raise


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
        with open(full, "rb", opener=regular_reader) as handle:
            first = read_upto(handle.read, SEGMENT_BYTES)
            if sc.evidence is not None:
                kind = sc.object_content(sink, first, handle.read, substring=True)
            elif archive_kind(first) is not None:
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
    if sc.binary_refusal(rel, kind, sink):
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
    evidence: Evidence | None = None,
    limits: ArchiveLimits | None = None,
) -> ScanResult:
    """Scan a file tree: every file's path and content, link targets (never followed), binaries against the allow list.
    ``paths`` (repository-relative, e.g. from ``git ls-files -co --exclude-standard``) limits the scan; without it the
    whole tree is walked except ``.git``."""
    sc = Scanner(rs, limits, evidence=evidence)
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
        sc.emit(
            rel,
            sink,
            binary=bool(
                sink.media or any(it[3].startswith("binary.") for it in sink.items)
            ),
        )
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
            with open(source, "rb", opener=regular_reader) as handle:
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
