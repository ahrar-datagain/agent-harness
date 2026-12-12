"""The journal: a verbatim, append-only record of a session's messages, one JSON line each (schema v1).

Files are ``<journal_dir>/<session>/<YYYY-MM-DD>.jsonl``, one per day of the line's time in the given zone. Old days
are kept. Directories are 0700 and files 0600. The journal is local, and never committed or uploaded raw.

A line, in this key order (compact separators)::

    {"v":1,"at":"<utc_stamp>","kind":"person|agent|system","provider":"<p>","session":"<s>","text":"<verbatim>",
     "sha256":"<hex of the text's UTF-8>","attachments":[{"path":..,"sha256":..,"media_type":..}],
     "source":"UserPromptSubmit|transcript|t3"}

Only under the decisions root, a decision line's text is canonical JSON of an allowlisted decision record, never chat.
**Why no line is torn.** Each line is one ``write(2)`` on an ``O_APPEND`` descriptor. POSIX moves the offset to the
end with "no intervening file modification" before the write; Linux (ext4, XFS, btrfs, tmpfs) and HFS+ hold the
inode's exclusive lock for the whole write, so one write lands contiguous whatever its size. ``PIPE_BUF`` is a pipe
rule and plays no part. A writer killed mid-copy or a full disk can still leave a fragment: the writer never writes
the rest (a second write could interleave), and the next append starts with a newline if the file does not end in
one, so the fragment stays on a line of its own. Readers skip and count such lines; an empty line (two writers
isolating the same fragment) is counted as ``blank``.

**The bound.** An encoded line is at most `LINE_MAX` bytes, newline included, so any `TAIL_BYTES` tail holds at
least 7 complete lines. A longer record is stored whole, never truncated: its exact line goes to
``<session>/spill/<sha256 of the line>.json`` (written with `harness_core.files.atomic_write` and fsynced first),
and the journal gets a stub with ``"text":null``, ``"attachments":null`` and ``"spill":{"sha256":..,"bytes":..}``.

**Encoding.** UTF-8. A string holding a lone surrogate (possible in hook input) makes that line ASCII-escaped instead,
which ``json.loads`` turns back into the exact text. ``sha256`` is over ``text.encode("utf-8", "surrogatepass")``.

**No fsync per line.** A process crash loses nothing written; a power cut can lose the last seconds. Spill files are
fsynced before their stub exists, so a stub never points at a missing spill.
"""

import datetime as dt
import errno
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from harness_core.clock import (
    SYSTEM,
    Clock,
    local_date,
    parse_utc_stamp,
    system_zone,
    utc_stamp,
)
from harness_core.errors import HarnessError, os_error
from harness_core.files import atomic_write, ensure_private_dir, open_private_append
from harness_core.paths import safe_name

__all__ = [
    "CONFORMANCE_VECTORS",
    "LINE_MAX",
    "PAGE_BYTES",
    "TAIL_BYTES",
    "Appended",
    "Attachment",
    "Batch",
    "Cursor",
    "Entry",
    "JournalWriter",
    "Kind",
    "Skipped",
    "Source",
    "SpillRef",
    "encode_line",
    "load_spill",
    "read_since",
    "read_tail",
    "text_sha256",
]

LINE_MAX: Final = 32_768
"""Bytes per encoded line, newline included. Larger records spill (see the module docstring)."""
TAIL_BYTES: Final = 262_144
"""The bounded tail read of the PreCompact fallback and the degraded block."""
PAGE_BYTES: Final = 4 * 1024 * 1024
"""The default page of `read_since`."""

type Kind = Literal["person", "agent", "system"]
type Source = Literal["UserPromptSubmit", "transcript", "t3", "decision"]

_KINDS: Final = frozenset({"person", "agent", "system"})
_SOURCES: Final = frozenset({"UserPromptSubmit", "transcript", "t3", "decision"})
_PROVIDER_RE: Final = re.compile(r"[a-z][a-z0-9-]{0,31}")
_SHA_RE: Final = re.compile(r"[0-9a-f]{64}")
_MEDIA_RE: Final = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"
)
_DAY_FILE_RE: Final = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl")
_DAY_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
_CHUNK: Final = 1 << 20
_CLOEXEC: Final = getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)


@dataclass(frozen=True)
class Attachment:
    """A file seen in the session: its local path, sha256 and media type. Never the bytes."""

    path: str
    sha256: str
    media_type: str


@dataclass(frozen=True)
class SpillRef:
    """Where an over-size record is: ``<session>/spill/<sha256>.json``, holding exactly ``bytes`` bytes."""

    sha256: str
    bytes: int


@dataclass(frozen=True)
class Entry:
    """One journal line. A spilled record's stub has ``text`` and ``attachments`` ``None``; `load_spill` loads it."""

    day: str
    offset: int
    at: str
    kind: Kind
    provider: str
    session: str
    text: str | None
    sha256: str
    attachments: tuple[Attachment, ...] | None
    source: Source
    spill: SpillRef | None = None


@dataclass(frozen=True)
class Appended:
    """What one append did: the day file, the byte offset after the line, whether it spilled, the bytes written."""

    day: str
    end_offset: int
    spilled: bool
    line_bytes: int


@dataclass(frozen=True)
class Skipped:
    """Lines a read did not return, by reason. ``positions`` are ``(day, offset)`` of every non-blank one."""

    torn: int = 0
    invalid: int = 0
    unsupported_version: int = 0
    hash_mismatch: int = 0
    blank: int = 0
    positions: tuple[tuple[str, int], ...] = ()

    @property
    def total(self) -> int:
        return (
            self.torn
            + self.invalid
            + self.unsupported_version
            + self.hash_mismatch
            + self.blank
        )


@dataclass(frozen=True)
class Cursor:
    """How far a reader has read: a byte offset per day file. Kept by the checkpointer between reads."""

    days: tuple[tuple[str, int], ...] = ()

    def offset(self, day: str) -> int:
        return dict(self.days).get(day, 0)

    def to_json(self) -> dict[str, object]:
        return {"v": 1, "days": dict(self.days)}

    @classmethod
    def from_json(cls, value: object) -> Cursor:
        """Rebuild a cursor from `to_json`. Anything else is ``journal_cursor_invalid``."""
        if not isinstance(value, Mapping):
            raise HarnessError("journal_cursor_invalid")
        data = cast(Mapping[str, object], value)
        days = data.get("days")
        if data.get("v") != 1 or not isinstance(days, Mapping):
            raise HarnessError("journal_cursor_invalid")
        pairs: list[tuple[str, int]] = []
        for day, offset in cast(Mapping[object, object], days).items():
            if (
                type(day) is not str
                or not _DAY_RE.fullmatch(day)
                or type(offset) is not int
                or offset < 0
            ):
                raise HarnessError("journal_cursor_invalid")
            pairs.append((day, offset))
        return cls(tuple(sorted(pairs)))


@dataclass(frozen=True)
class Batch:
    """The result of a read: entries in file order, the cursor after them, whether more is waiting, what was
    skipped, and the bytes read. `read_tail` returns no cursor."""

    entries: tuple[Entry, ...]
    cursor: Cursor | None
    more: bool
    skipped: Skipped
    bytes_read: int


def text_sha256(text: str) -> str:
    """The ``sha256`` field: over the verbatim text's UTF-8 (lone surrogates kept, as ``surrogatepass``)."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _invalid(field: str) -> HarnessError:
    return HarnessError("journal_record_invalid", detail={"field": field})


def _record(
    *,
    at: str,
    kind: str,
    provider: str,
    session: str,
    text: str,
    source: str,
    attachments: Iterable[Attachment],
) -> dict[str, object]:
    try:
        parse_utc_stamp(at)
    except HarnessError:
        raise _invalid("at") from None
    if kind not in _KINDS:
        raise _invalid("kind")
    if type(provider) is not str or not _PROVIDER_RE.fullmatch(provider):
        raise _invalid("provider")
    try:
        safe_name(session, what="session")
    except HarnessError:
        raise _invalid("session") from None
    if type(text) is not str:
        raise _invalid("text")
    if source not in _SOURCES:
        raise _invalid("source")
    listed: list[dict[str, str]] = []
    for item in attachments:
        if type(item) is not Attachment:
            raise _invalid("attachments")
        if type(item.path) is not str or not item.path:
            raise _invalid("attachments.path")
        if type(item.sha256) is not str or not _SHA_RE.fullmatch(item.sha256):
            raise _invalid("attachments.sha256")
        if type(item.media_type) is not str or not _MEDIA_RE.fullmatch(item.media_type):
            raise _invalid("attachments.media_type")
        listed.append(
            {"path": item.path, "sha256": item.sha256, "media_type": item.media_type}
        )
    return {
        "v": 1,
        "at": at,
        "kind": kind,
        "provider": provider,
        "session": session,
        "text": text,
        "sha256": text_sha256(text),
        "attachments": listed,
        "source": source,
    }


def _dumps(record: Mapping[str, object]) -> bytes:
    try:
        return (
            json.dumps(
                record, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
            + "\n"
        ).encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate cannot be UTF-8: escape this line to ASCII, which json.loads turns back exactly.
        return (
            json.dumps(
                record, ensure_ascii=True, separators=(",", ":"), allow_nan=False
            )
            + "\n"
        ).encode("ascii")


def encode_line(
    *,
    at: str,
    kind: str,
    provider: str,
    session: str,
    text: str,
    source: str,
    attachments: Iterable[Attachment] = (),
) -> bytes:
    """The complete line for a record, newline included, validated. It may be longer than `LINE_MAX`: the writer
    spills those (`stub_for`). This is the reference encoding any other writer must reproduce byte for byte."""
    return _dumps(
        _record(
            at=at,
            kind=kind,
            provider=provider,
            session=session,
            text=text,
            source=source,
            attachments=attachments,
        )
    )


def stub_for(line: bytes) -> bytes:
    """The stub line that replaces an over-size line in the journal; ``line`` is stored whole as its spill."""
    record = cast(dict[str, object], json.loads(line))
    record["text"] = None
    record["attachments"] = None
    record["spill"] = {"sha256": hashlib.sha256(line).hexdigest(), "bytes": len(line)}
    return _dumps(record)


def _rearea(exc: HarnessError) -> HarnessError:
    """Report a `harness_core.files` failure under the journal's own codes (``file_x`` becomes ``journal_x``)."""
    code = (
        exc.code.replace("file_", "journal_", 1)
        if exc.code.startswith("file_")
        else exc.code
    )
    return HarnessError(code, rule=exc.rule, paths=exc.raw_paths, detail=exc.detail)


class JournalWriter:
    """Appends records for any session to ``<journal_dir>/<session>/<day>.jsonl``.

    ``tz`` decides the day (default: the system zone); ``clock`` gives the time (default: the system clock). ``base``
    is the highest directory held to 0700 when a folder is created (default: ``journal_dir``; the state dir in use)."""

    def __init__(
        self,
        journal_dir: str | os.PathLike[str],
        *,
        tz: dt.tzinfo | None = None,
        clock: Clock = SYSTEM,
        base: str | os.PathLike[str] | None = None,
    ) -> None:
        self._dir = Path(os.path.abspath(journal_dir))
        self._base = Path(os.path.abspath(base)) if base is not None else self._dir
        self._tz = tz if tz is not None else system_zone()
        self._clock = clock

    def append(
        self,
        *,
        session: str,
        kind: Kind,
        provider: str,
        text: str,
        source: Source,
        attachments: Sequence[Attachment] = (),
    ) -> Appended:
        """Append one record as one ``write``. Raises a value-free `HarnessError` on any failure, among them
        ``journal_record_invalid``, ``journal_permission_denied``, ``journal_no_space``, ``journal_unsafe`` and
        ``journal_write_short`` (a fragment was written; the next append isolates it)."""
        now = self._clock.now_ns()
        line = encode_line(
            at=utc_stamp(now),
            kind=kind,
            provider=provider,
            session=session,
            text=text,
            source=source,
            attachments=attachments,
        )
        session_dir = self._dir / session
        day = local_date(now, self._tz).isoformat()
        spilled = len(line) > LINE_MAX
        if spilled:
            self._spill(session_dir, line)
            line = stub_for(line)
        path = session_dir / f"{day}.jsonl"
        fd = self._open(session_dir, path)
        try:
            size = os.fstat(fd).st_size
            if size > 0 and os.pread(fd, 1, size - 1) != b"\n":
                line = (
                    b"\n" + line
                )  # isolate a fragment left by a writer that died mid-write
            written = os.write(fd, line)
            if written != len(line):
                raise HarnessError(
                    "journal_write_short",
                    paths=[path],
                    detail={"written": written, "expected": len(line)},
                )
            end = os.lseek(fd, 0, os.SEEK_CUR)
        except OSError as exc:
            raise os_error("journal", exc, paths=[path]) from None
        finally:
            os.close(fd)
        return Appended(day=day, end_offset=end, spilled=spilled, line_bytes=len(line))

    def _open(self, session_dir: Path, path: Path) -> int:
        try:
            return open_private_append(path)
        except HarnessError as exc:
            if exc.code != "file_not_found":
                raise _rearea(exc) from None
        try:
            ensure_private_dir(session_dir, base=self._base)
            return open_private_append(path)
        except HarnessError as exc:
            raise _rearea(exc) from None

    def _spill(self, session_dir: Path, line: bytes) -> None:
        folder = session_dir / "spill"
        target = folder / f"{hashlib.sha256(line).hexdigest()}.json"
        try:
            info = os.stat(target, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_size == len(line):
                return  # content-addressed: already stored
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise os_error("journal", exc, paths=[target]) from None
        try:
            ensure_private_dir(folder, base=self._base)
            atomic_write(target, line, replace=False)
        except HarnessError as exc:
            raise _rearea(exc) from None


# --- reading ---------------------------------------------------------------------------------------------------------


class _Tally:
    def __init__(self) -> None:
        self.counts = {
            "torn": 0,
            "invalid": 0,
            "unsupported_version": 0,
            "hash_mismatch": 0,
            "blank": 0,
        }
        self.positions: list[tuple[str, int]] = []

    def add(self, reason: str, day: str, offset: int) -> None:
        self.counts[reason] += 1
        if reason != "blank":
            self.positions.append((day, offset))

    def result(self) -> Skipped:
        return Skipped(positions=tuple(self.positions), **self.counts)


def _attachments(value: object) -> tuple[Attachment, ...] | None:
    if type(value) is not list:
        return None
    items: list[Attachment] = []
    for item in cast(list[object], value):
        if type(item) is not dict:
            return None
        data = cast(dict[str, object], item)
        path, digest, media = (
            data.get("path"),
            data.get("sha256"),
            data.get("media_type"),
        )
        if type(path) is not str or type(digest) is not str or type(media) is not str:
            return None
        items.append(Attachment(path, digest, media))
    return tuple(items)


def _parse(raw: bytes, day: str, offset: int, tally: _Tally) -> Entry | None:
    """One line (without its newline) as an entry, or ``None`` after counting why not."""
    if not raw:
        tally.add("blank", day, offset)
        return None
    try:
        value: object = json.loads(raw)
    except ValueError:
        tally.add("torn", day, offset)
        return None
    if type(value) is not dict:
        tally.add("torn", day, offset)
        return None
    data = cast(dict[str, object], value)
    version = data.get("v")
    if type(version) is not int or version != 1:
        tally.add(
            "unsupported_version" if type(version) is int else "invalid", day, offset
        )
        return None
    at, kind, provider, session = (
        data.get("at"),
        data.get("kind"),
        data.get("provider"),
        data.get("session"),
    )
    text, digest, source, spill = (
        data.get("text"),
        data.get("sha256"),
        data.get("source"),
        data.get("spill"),
    )
    if (
        type(at) is not str
        or kind not in _KINDS
        or type(provider) is not str
        or type(session) is not str
        or type(digest) is not str
        or source not in _SOURCES
    ):
        tally.add("invalid", day, offset)
        return None
    spill_ref: SpillRef | None = None
    attachments: tuple[Attachment, ...] | None
    if spill is None:
        attachments = _attachments(data.get("attachments"))
        if type(text) is not str or attachments is None:
            tally.add("invalid", day, offset)
            return None
        if text_sha256(text) != digest:
            tally.add("hash_mismatch", day, offset)
            return None
    else:
        ref = cast(dict[str, object], spill) if type(spill) is dict else {}
        spill_sha, spill_bytes = ref.get("sha256"), ref.get("bytes")
        if (
            text is not None
            or data.get("attachments") is not None
            or type(spill_sha) is not str
            or not _SHA_RE.fullmatch(spill_sha)
            or type(spill_bytes) is not int
        ):
            tally.add("invalid", day, offset)
            return None
        spill_ref = SpillRef(spill_sha, spill_bytes)
        attachments = None
    return Entry(
        day=day,
        offset=offset,
        at=at,
        kind=cast(Kind, kind),
        provider=provider,
        session=session,
        text=text,
        sha256=digest,
        attachments=attachments,
        source=cast(Source, source),
        spill=spill_ref,
    )


def _lines(block: bytes, day: str, start: int, tally: _Tally) -> list[Entry]:
    """Parse a block of complete lines (ending in a newline) that begins at byte ``start`` of the day file."""
    entries: list[Entry] = []
    position = 0
    while position < len(block):
        end = block.index(b"\n", position)
        entry = _parse(block[position:end], day, start + position, tally)
        if entry is not None:
            entries.append(entry)
        position = end + 1
    return entries


def _day_files(session_dir: Path) -> list[tuple[str, Path]]:
    try:
        # Every name of the day-file form, whatever it is: a symlink or a folder by that name is refused loudly
        # when it is opened (`_open_read`), never skipped in silence.
        names = [entry.name for entry in os.scandir(session_dir)]
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise os_error("journal", exc, paths=[session_dir]) from None
    days = [
        (match.group(1), session_dir / name)
        for name in names
        if (match := _DAY_FILE_RE.fullmatch(name))
    ]
    return sorted(days)


def _open_read(path: Path) -> tuple[int, int]:
    """A read descriptor and the size, refusing symlinks, non-regular and foreign files."""
    try:
        fd = os.open(path, os.O_RDONLY | _CLOEXEC | _NOFOLLOW | _NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise HarnessError(
                "journal_unsafe", paths=[path], detail={"reason": "symlink"}
            ) from None
        raise os_error("journal", exc, paths=[path]) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise HarnessError(
                "journal_unsafe", paths=[path], detail={"reason": "not_regular"}
            )
        if info.st_uid != os.geteuid():
            raise HarnessError(
                "journal_unsafe", paths=[path], detail={"reason": "owner"}
            )
    except BaseException:
        os.close(fd)
        raise
    return fd, info.st_size


def read_since(
    journal_dir: str | os.PathLike[str],
    session: str,
    cursor: Cursor | None = None,
    *,
    max_bytes: int = PAGE_BYTES,
) -> Batch:
    """The complete lines written since ``cursor`` (from the start when ``None``), across every day file, in day
    then file order, about ``max_bytes`` at a time (``more`` says whether to call again with the returned cursor).

    A final line with no newline yet is in flight or torn: it is not consumed. Lines that do not parse, have an
    unknown ``v`` or a text whose sha256 does not match are skipped and counted, never returned as data. Because the
    cursor holds an offset per day file, a line that a backwards clock put into an earlier day is still found. A
    missing session is an empty batch."""
    if max_bytes < LINE_MAX:
        raise HarnessError("journal_page_invalid", detail={"min": LINE_MAX})
    session_dir = Path(os.path.abspath(journal_dir)) / safe_name(
        session, what="session"
    )
    offsets = dict(cursor.days) if cursor is not None else {}
    tally = _Tally()
    entries: list[Entry] = []
    budget = max_bytes
    bytes_read = 0
    more = False
    for day, path in _day_files(session_dir):
        start = offsets.get(day, 0)
        fd, size = _open_read(path)
        try:
            if size < start:
                raise HarnessError(
                    "journal_cursor_invalid", paths=[path], detail={"reason": "shrunk"}
                )
            if size == start:
                continue
            if budget <= 0:
                more = True
                break
            buffer = bytearray()
            position = start
            while position < size:
                # Read up to the budget; past it, only as far as the next newline, in line-sized steps.
                want = budget - len(buffer) if len(buffer) < budget else LINE_MAX
                chunk = os.pread(fd, min(_CHUNK, size - position, want), position)
                if not chunk:
                    break
                buffer += chunk
                position += len(chunk)
                if len(buffer) >= budget and b"\n" in buffer:
                    break
        except OSError as exc:
            raise os_error("journal", exc, paths=[path]) from None
        finally:
            os.close(fd)
        bytes_read += len(buffer)
        last = buffer.rfind(b"\n")
        if last < 0:
            continue  # only an in-flight or torn tail: nothing complete yet
        block = bytes(buffer[: last + 1])
        entries.extend(_lines(block, day, start, tally))
        offsets[day] = start + len(block)
        budget -= len(block)
        if position < size:
            more = True
            break
    return Batch(
        entries=tuple(entries),
        cursor=Cursor(tuple(sorted(offsets.items()))),
        more=more,
        skipped=tally.result(),
        bytes_read=bytes_read,
    )


def read_tail(
    journal_dir: str | os.PathLike[str], session: str, *, max_bytes: int = TAIL_BYTES
) -> Batch:
    """The newest complete lines in at most ``max_bytes`` read from the end, newest day first, returned oldest
    first. A partial first line of the window and an unfinished last line are left out. ``bytes_read`` is never
    more than ``max_bytes``. Spill stubs come back as stubs (`load_spill`)."""
    if max_bytes < LINE_MAX:
        raise HarnessError("journal_page_invalid", detail={"min": LINE_MAX})
    session_dir = Path(os.path.abspath(journal_dir)) / safe_name(
        session, what="session"
    )
    tally = _Tally()
    newest_first: list[list[Entry]] = []
    remaining = max_bytes
    bytes_read = 0
    for day, path in reversed(_day_files(session_dir)):
        fd, size = _open_read(path)
        try:
            if size == 0:
                continue
            start = max(0, size - remaining)
            data = os.pread(fd, size - start, start)
        except OSError as exc:
            raise os_error("journal", exc, paths=[path]) from None
        finally:
            os.close(fd)
        bytes_read += len(data)
        remaining -= len(data)
        last = data.rfind(b"\n")
        if start == 0:
            first = 0
        else:
            # The window's first line is partial unless the byte before it is a newline; the window's own first
            # byte stands in for that check, so the read never exceeds max_bytes.
            boundary = data.find(b"\n")
            first = boundary + 1 if boundary >= 0 else len(data)
        if first <= last:
            newest_first.append(
                _lines(data[first : last + 1], day, start + first, tally)
            )
        if start > 0 or remaining <= 0:
            break
    entries = [entry for chunk in reversed(newest_first) for entry in chunk]
    return Batch(
        entries=tuple(entries),
        cursor=None,
        more=False,
        skipped=tally.result(),
        bytes_read=bytes_read,
    )


def load_spill(journal_dir: str | os.PathLike[str], entry: Entry) -> Entry:
    """The whole record behind a spill stub, checked against the stub: the file's sha256 and size, then the
    record's session, time and text sha256. ``journal_spill_missing`` or ``journal_spill_mismatch`` otherwise. An
    entry that is not a stub is returned as it is."""
    if entry.spill is None:
        return entry
    path = (
        Path(os.path.abspath(journal_dir))
        / safe_name(entry.session, what="session")
        / "spill"
        / f"{entry.spill.sha256}.json"
    )
    try:
        fd, size = _open_read(path)
    except HarnessError as exc:
        if exc.code == "journal_not_found":
            raise HarnessError("journal_spill_missing", paths=[path]) from None
        raise
    try:
        chunks: list[bytes] = []
        while chunk := os.read(fd, _CHUNK):
            chunks.append(chunk)
    except OSError as exc:
        raise os_error("journal", exc, paths=[path]) from None
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if (
        size != entry.spill.bytes
        or len(data) != size
        or hashlib.sha256(data).hexdigest() != entry.spill.sha256
    ):
        raise HarnessError(
            "journal_spill_mismatch", paths=[path], detail={"reason": "content"}
        )
    tally = _Tally()
    full = _parse(
        data[:-1] if data.endswith(b"\n") else data, entry.day, entry.offset, tally
    )
    if (
        full is None
        or full.spill is not None
        or full.session != entry.session
        or full.at != entry.at
        or full.sha256 != entry.sha256
    ):
        raise HarnessError(
            "journal_spill_mismatch", paths=[path], detail={"reason": "record"}
        )
    return full


def _vectors() -> tuple[tuple[str, dict[str, object], bytes], ...]:
    """Golden lines a native writer must reproduce byte for byte, built from fixed inputs."""
    at = "2025-01-01T00:00:00.000Z"
    common: dict[str, object] = {
        "at": at,
        "kind": "person",
        "provider": "claude",
        "session": "s-1",
    }
    plain = {**common, "text": "hello", "source": "UserPromptSubmit"}
    unicode = {
        **common,
        "text": 'café — \U0001f600 "q" \\ \n\t\u0001',
        "source": "transcript",
    }
    surrogate = {**common, "text": "lone \ud800 surrogate", "source": "t3"}
    attached = {
        **common,
        "kind": "agent",
        "text": "see image",
        "source": "transcript",
        "attachments": (Attachment("/tmp/example/shot.png", "0" * 64, "image/png"),),
    }
    base = len(encode_line(**{**plain, "text": ""}))  # pyright: ignore[reportArgumentType]
    exact = {**common, "text": "a" * (LINE_MAX - base), "source": "UserPromptSubmit"}
    over = {**common, "text": "a" * (LINE_MAX - base + 1), "source": "UserPromptSubmit"}
    cases: list[tuple[str, dict[str, object]]] = [
        ("plain", plain),
        ("unicode_escapes", unicode),
        ("lone_surrogate_ascii_escaped", surrogate),
        ("attachment", attached),
        ("exactly_line_max", exact),
        ("one_byte_over_is_a_stub", over),
    ]
    vectors: list[tuple[str, dict[str, object], bytes]] = []
    for name, inputs in cases:
        line = encode_line(**inputs)  # pyright: ignore[reportArgumentType]
        vectors.append((name, inputs, stub_for(line) if len(line) > LINE_MAX else line))
    return tuple(vectors)


CONFORMANCE_VECTORS: Final = _vectors()
"""``(name, inputs, journal bytes)``: what lands in the day file for each input (the stub, for the over-size one).
Newline isolation is the rule in `JournalWriter.append`: a ``\\n`` is prefixed when the file's last byte is not one."""
