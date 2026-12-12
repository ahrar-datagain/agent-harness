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
from contextlib import ExitStack
from dataclasses import dataclass, replace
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
from harness_core.files import (
    DIR_MODE,
    FILE_MODE,
    atomic_write,
    ensure_private_dir,
    open_private_append,
)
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
    "read_extent",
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
    # Only for unfinished lines. A short tail is retried when its observed EOF changes.
    # None means an overlong line was counted already: discard up to its newline.
    tails: tuple[tuple[str, int | None], ...] = ()

    def offset(self, day: str) -> int:
        return dict(self.days).get(day, 0)

    def to_json(self) -> dict[str, object]:
        result: dict[str, object] = {"v": 1, "days": dict(self.days)}
        if self.tails:
            result["tails"] = dict(self.tails)
        return result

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
        tails = data.get("tails", {})
        if not isinstance(tails, Mapping):
            raise HarnessError("journal_cursor_invalid")
        unfinished: list[tuple[str, int | None]] = []
        offsets = dict(pairs)
        for day, end in cast(Mapping[object, object], tails).items():
            if type(day) is not str or day not in offsets:
                raise HarnessError("journal_cursor_invalid")
            if end is None:
                if offsets[day] < LINE_MAX:
                    raise HarnessError("journal_cursor_invalid")
            elif type(end) is not int or not 0 < end - offsets[day] < LINE_MAX:
                raise HarnessError("journal_cursor_invalid")
            unfinished.append((day, end))
        return cls(tuple(sorted(pairs)), tuple(sorted(unfinished)))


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
        digest = hashlib.sha256(line).hexdigest()
        target = folder / f"{digest}.json"
        try:
            ensure_private_dir(folder, base=self._base)
            if not _stored_spill_matches(target, len(line), digest):
                # Concurrent writers of this digest publish exactly the same bytes.
                atomic_write(target, line)
        except HarnessError as exc:
            raise _rearea(exc) from None


def _stored_spill_matches(path: Path, expected: int, digest: str) -> bool:
    """Reuse only a private, intact spill, hashing the same descriptor we checked."""
    try:
        fd, size = _open_read(path, private=True)
    except HarnessError as exc:
        if exc.code in (
            "journal_not_found",
            "journal_unsafe",
            "journal_permission_denied",
        ):
            return False
        raise
    try:
        if size != expected:
            return False
        check = hashlib.sha256()
        while size:
            chunk = os.read(fd, min(_CHUNK, size))
            if not chunk:
                return False
            check.update(chunk)
            size -= len(chunk)
        return check.hexdigest() == digest and not os.read(fd, 1)
    except OSError as exc:
        raise os_error("journal", exc, paths=[path]) from None
    finally:
        os.close(fd)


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


def _parse(
    raw: bytes, day: str, offset: int, tally: _Tally, expected_session: str
) -> Entry | None:
    """One line (without its newline) as an entry, or ``None`` after counting why not."""
    if not raw:
        tally.add("blank", day, offset)
        return None
    try:
        value: object = json.loads(raw)
    except ValueError, RecursionError:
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
        or type(kind) is not str
        or kind not in _KINDS
        or type(provider) is not str
        or not _PROVIDER_RE.fullmatch(provider)
        or type(session) is not str
        or session != expected_session
        or type(digest) is not str
        or not _SHA_RE.fullmatch(digest)
        or type(source) is not str
        or source not in _SOURCES
    ):
        tally.add("invalid", day, offset)
        return None
    try:
        parse_utc_stamp(at)
    except HarnessError:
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
            or spill_bytes <= LINE_MAX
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


def _lines(
    block: bytes, day: str, start: int, tally: _Tally, session: str
) -> list[Entry]:
    """Parse a block of complete lines (ending in a newline) that begins at byte ``start`` of the day file."""
    entries: list[Entry] = []
    position = 0
    while position < len(block):
        end = block.index(b"\n", position)
        if end - position >= LINE_MAX:  # the newline is part of the bound
            tally.add("torn", day, start + position)
            position = end + 1
            continue
        entry = _parse(block[position:end], day, start + position, tally, session)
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


def _open_read(
    path: Path, *, private: bool = False, root: Path | None = None
) -> tuple[int, int]:
    """Open and check the file. With root, also pin each private directory from there to the leaf."""
    flags = os.O_RDONLY | _CLOEXEC | _NOFOLLOW | _NONBLOCK
    try:
        if root is None:
            fd = os.open(path, flags)
        else:
            with ExitStack() as stack:
                parent = None
                for directory in (root, *path.parent.relative_to(root).parts):
                    parent = os.open(directory, flags | os.O_DIRECTORY, dir_fd=parent)
                    stack.callback(os.close, parent)
                    info = os.fstat(parent)
                    if (
                        info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != DIR_MODE
                    ):
                        raise HarnessError(
                            "journal_unsafe",
                            paths=[path],
                            detail={"reason": "directory"},
                        )
                fd = os.open(path.name, flags, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise HarnessError(
                "journal_unsafe",
                paths=[path],
                detail={
                    "reason": "symlink" if exc.errno == errno.ELOOP else "directory"
                },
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
        if private and (info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != FILE_MODE):
            raise HarnessError(
                "journal_unsafe", paths=[path], detail={"reason": "permissions"}
            )
    except BaseException:
        os.close(fd)
        raise
    return fd, info.st_size


def _read_window(fd: int, start: int, length: int) -> bytes:
    """Read at most length bytes, including when pread returns a short chunk."""
    buffer = bytearray()
    while len(buffer) < length:
        chunk = os.pread(fd, min(_CHUNK, length - len(buffer)), start + len(buffer))
        if not chunk:
            break
        buffer.extend(chunk)
    return bytes(buffer)


def read_extent(
    journal_dir: str | os.PathLike[str], session: str, day: str, offset: int, end: int
) -> Entry:
    """Verify one canonical line at [offset, end) without scanning other lines or days.

    A spilled entry has its full text and attachments and retains the original spill reference.
    Bad bounds, framing or encoding raise journal_extent_invalid. File and spill errors keep their codes.
    """
    if (
        type(offset) is not int
        or type(end) is not int
        or not 0 <= offset < end
        or end - offset > LINE_MAX
        or type(day) is not str
        or not _DAY_RE.fullmatch(day)
    ):
        raise HarnessError("journal_extent_invalid")
    try:
        dt.date.fromisoformat(day)
    except ValueError:
        raise HarnessError("journal_extent_invalid") from None
    root = Path(os.path.abspath(journal_dir))
    path = root / safe_name(session, what="session") / f"{day}.jsonl"
    fd, size = _open_read(path, private=True, root=root)
    try:
        if end > size or (offset and os.pread(fd, 1, offset - 1) != b"\n"):
            raise HarnessError("journal_extent_invalid")
        raw = _read_window(fd, offset, end - offset)
    except OSError as exc:
        raise os_error("journal", exc, paths=[path]) from None
    finally:
        os.close(fd)
    if len(raw) != end - offset or not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise HarnessError("journal_extent_invalid")
    tally = _Tally()
    entries = _lines(raw, day, offset, tally, session)
    if tally.result().total or len(entries) != 1:
        raise HarnessError("journal_extent_invalid")
    entry = entries[0]
    full = load_spill(root, entry)
    if full.text is None or full.attachments is None:
        raise HarnessError("journal_extent_invalid")
    canonical = encode_line(
        at=full.at,
        kind=full.kind,
        provider=full.provider,
        session=session,
        text=full.text,
        source=full.source,
        attachments=full.attachments,
    )
    if raw != (stub_for(canonical) if len(canonical) > LINE_MAX else canonical):
        raise HarnessError("journal_extent_invalid")
    return replace(full, spill=entry.spill) if entry.spill is not None else full


def read_since(
    journal_dir: str | os.PathLike[str],
    session: str,
    cursor: Cursor | None = None,
    *,
    max_bytes: int = PAGE_BYTES,
) -> Batch:
    """The complete lines written since ``cursor`` (from the start when ``None``), across every day file, in day
    then file order, at most ``max_bytes`` at a time (``more`` says whether to call again with the returned cursor).

    A short unfinished line waits for another append. Once a line cannot fit even without its newline, count it
    as torn once and skip the rest across page boundaries. Lines that do not parse, have an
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
    tails = dict(cursor.tails) if cursor is not None else {}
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
            if size == start or tails.get(day) == size:
                continue
            remaining = max_bytes - bytes_read
            # Leave enough room to decide even a maximum-size line on the next day.
            if remaining < min(size - start, LINE_MAX):
                more = True
                break
            length = min(remaining, size - start)
            data = _read_window(fd, start, length)
            if len(data) != length:
                raise HarnessError(
                    "journal_cursor_invalid", paths=[path], detail={"reason": "shrunk"}
                )
        except OSError as exc:
            raise os_error("journal", exc, paths=[path]) from None
        finally:
            os.close(fd)
        bytes_read += length
        end = start + length
        if tails.pop(day, 0) is None:
            # Even a valid-looking suffix belongs to the previously counted torn line.
            boundary = data.find(b"\n")
            if boundary < 0:
                offsets[day] = end
                tails[day] = None
                if end < size:
                    more = True
                    break
                continue
            start += boundary + 1
            data = data[boundary + 1 :]
        complete = data.rfind(b"\n") + 1
        entries.extend(_lines(data[:complete], day, start, tally, session))
        offsets[day] = start + complete
        if len(data) - complete >= LINE_MAX:
            tally.add("torn", day, offsets[day])
            offsets[day] = end
            tails[day] = None
        elif end == size and complete < len(data):
            tails[day] = end
        if end < size:
            more = True
            break
    return Batch(
        entries=tuple(entries),
        cursor=Cursor(tuple(sorted(offsets.items())), tuple(sorted(tails.items()))),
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
            data = _read_window(fd, start, size - start)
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
                _lines(data[first : last + 1], day, start + first, tally, session)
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
    root = Path(os.path.abspath(journal_dir))
    path = (
        root
        / safe_name(entry.session, what="session")
        / "spill"
        / f"{entry.spill.sha256}.json"
    )
    try:
        fd, size = _open_read(path, private=True, root=root)
    except HarnessError as exc:
        if exc.code == "journal_not_found":
            raise HarnessError("journal_spill_missing", paths=[path]) from None
        raise
    try:
        data = _read_window(fd, 0, size) if size == entry.spill.bytes else b""
    except OSError as exc:
        raise os_error("journal", exc, paths=[path]) from None
    finally:
        os.close(fd)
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
        data[:-1] if data.endswith(b"\n") else data,
        entry.day,
        entry.offset,
        tally,
        entry.session,
    )
    if (
        full is None
        or full.spill is not None
        or full.provider != entry.provider
        or full.kind != entry.kind
        or full.source != entry.source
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
