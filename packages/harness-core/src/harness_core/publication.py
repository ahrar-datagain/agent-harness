"""Publication metadata, author-time preflight and Markdown board publishing.

Only the publisher constructs a header. A parsed stamp proves field consistency,
not origin. Receivers must supply trusted evidence for historical quotations.
"""

import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Literal, NamedTuple, Never, Self, cast, override

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO
    from zoneinfo import ZoneInfo

    from harness_core.clock import Clock


class PublishedAt(NamedTuple):
    utc: str
    local: str
    tz: str


class HistoricalAt(NamedTuple):
    utc: str
    tz: str
    source: str


def _fields(value: object, names: tuple[str, ...]) -> dict[str, object]:
    from harness_core.errors import HarnessError

    if type(value) is not dict:
        raise HarnessError("publication_invalid")
    result = cast(dict[str, object], value)
    if result.keys() != set(names):
        raise HarnessError("publication_invalid")
    return result


def _string(value: object) -> str:
    from harness_core.errors import HarnessError

    if type(value) is not str:
        raise HarnessError("publication_invalid")
    return value


def _validate_time(value: object) -> str:
    from harness_core.clock import parse_utc_stamp, utc_stamp
    from harness_core.errors import HarnessError

    stamp = _string(value)
    if utc_stamp(parse_utc_stamp(stamp)) != stamp:
        raise HarnessError("publication_invalid")
    return stamp


def _published(value: object) -> PublishedAt:
    import datetime as dt

    from harness_core import clock
    from harness_core.errors import HarnessError

    fields = _fields(value, PublishedAt._fields)
    utc = _validate_time(fields["utc"])
    local = _string(fields["local"])
    key = _string(fields["tz"])
    try:
        display = dt.datetime.fromisoformat(local)
        instant = dt.datetime.fromisoformat(utc)
        zone = display.tzinfo if key == "unknown" else clock.zone(key)
        if (
            zone is None
            or instant.astimezone(zone).isoformat(timespec="milliseconds") != local
        ):
            raise HarnessError("publication_invalid")
    except ValueError, OverflowError:
        raise HarnessError("publication_invalid") from None
    return PublishedAt(utc, local, key)


class PublicationStamp(NamedTuple):
    """The enclosing observation owns the schema version and stable delivery key."""

    event_id: str
    clock_status: Literal["ok", "unavailable"]
    published_at: PublishedAt | None
    observed_at: str | None = None
    scheduled_at: str | None = None
    historical_at: HistoricalAt | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "clock_status": self.clock_status,
            "published_at": self.published_at._asdict() if self.published_at else None,
            "observed_at": self.observed_at,
            "scheduled_at": self.scheduled_at,
            "historical_at": self.historical_at._asdict()
            if self.historical_at
            else None,
        }

    @classmethod
    def from_dict(cls, value: object) -> Self:
        from harness_core import clock
        from harness_core.errors import HarnessError

        fields = _fields(value, cls._fields)
        event_id = _string(fields["event_id"])
        status = _string(fields["clock_status"])
        published = fields["published_at"]
        if (
            not re.fullmatch("[0-9a-f]{32}", event_id)
            or status not in ("ok", "unavailable")
            or (status == "ok") != (published is not None)
        ):
            raise HarnessError("publication_invalid")
        history = None
        if fields["historical_at"] is not None:
            event = _fields(fields["historical_at"], HistoricalAt._fields)
            history = HistoricalAt(
                _validate_time(event["utc"]),
                _string(event["tz"]),
                _string(event["source"]),
            )
            if not re.fullmatch("[0-9a-f]{64}", history.source):
                raise HarnessError("publication_invalid")
            clock.zone(history.tz)
        return cls(
            event_id,
            status,
            _published(published) if published is not None else None,
            _validate_time(fields["observed_at"])
            if fields["observed_at"] is not None
            else None,
            _validate_time(fields["scheduled_at"])
            if fields["scheduled_at"] is not None
            else None,
            history,
        )

    def header(self) -> str:
        """Reuse the shell-compatible line format and append the event binding."""
        import datetime as dt

        from harness_core import clock

        line = "clock unavailable"
        if instant := self.published_at:
            if instant.tz == "unknown":
                offset = dt.datetime.fromisoformat(instant.local).utcoffset()
                assert offset is not None
                # The wire format always uses milliseconds, then the signed offset.
                zone = dt.timezone(
                    offset, instant.local[len("0000-00-00T00:00:00.000") :]
                )
            else:
                zone = clock.zone(instant.tz)
            line = clock.format_line(
                clock.parse_utc_stamp(instant.utc) // 1_000_000_000, zone
            )
            if instant.tz == "unknown":
                line += " (zone unknown)"
        return f"{line} [event {self.event_id}]"


def _projection(utc: str, tz: ZoneInfo) -> PublishedAt:
    import datetime as dt

    local = (
        dt.datetime.fromisoformat(utc).astimezone(tz).isoformat(timespec="milliseconds")
    )
    return PublishedAt(utc, local, tz.key or "unknown")


def publication_stamp(
    *,
    zone: str | None,
    clock: Clock | None = None,
    event_id: str | None = None,
    observed_at: str | None = None,
    scheduled_at: str | None = None,
    historical_at: HistoricalAt | None = None,
) -> PublicationStamp:
    """Read once, immediately before publication. Bad configuration remains an error."""
    import uuid

    from harness_core import clock as clocks
    from harness_core.errors import HarnessError

    tz = clocks.zone(zone)
    ident = uuid.uuid4().hex if event_id is None else event_id
    if historical_at is not None and type(historical_at) is not HistoricalAt:
        raise HarnessError("publication_invalid")
    try:
        ns = clocks.read_ns(clock=clocks.SYSTEM if clock is None else clock)
        published = _projection(clocks.utc_stamp(ns), tz)
    except HarnessError, OSError, OverflowError, ValueError:
        published = None
    stamp = PublicationStamp(
        ident,
        "ok" if published else "unavailable",
        published,
        observed_at,
        scheduled_at,
        historical_at,
    )
    return PublicationStamp.from_dict(stamp.to_dict())


def _vectors() -> tuple[tuple[str, dict[str, object], bool], ...]:
    utc = "1970-01-01T00:00:00.000Z"
    at = {"utc": utc, "local": "1970-01-01T00:00:00.000+00:00", "tz": "UTC"}
    basic = PublicationStamp("a" * 32, "ok", PublishedAt(**at)).to_dict()
    return (
        ("epoch", basic, True),
        (
            "ancillary",
            {
                **basic,
                "observed_at": utc,
                "scheduled_at": utc,
                "historical_at": {"utc": utc, "tz": "UTC", "source": "b" * 64},
            },
            True,
        ),
        ("keyless", {**basic, "published_at": {**at, "tz": "unknown"}}, True),
        (
            "unavailable",
            {**basic, "clock_status": "unavailable", "published_at": None},
            True,
        ),
        ("missing", {**basic, "published_at": None}, False),
        (
            "disagreement",
            {**basic, "published_at": {**at, "local": "1970-01-01T00:00:00.001+00:00"}},
            False,
        ),
        (
            "bad_source",
            {**basic, "historical_at": {"utc": utc, "tz": "UTC", "source": "text"}},
            False,
        ),
    )


CONFORMANCE_CASES = _vectors()


type EventLookup = Callable[[frozenset[str]], Mapping[str, PublicationStamp]]


class TimeVerdict(NamedTuple):
    """The result deliberately contains no matched text, location or event ID."""

    action: Literal["allow", "hold", "report"]
    reason: Literal["clean", "current_stamp", "unverified_history"]

    @property
    def message(self) -> str:
        if self.reason == "current_stamp":
            return "omit the header; the transport stamps sends"
        if self.reason == "unverified_history":
            return "cite a verified historical event or omit the timestamp"
        return ""


# Detection is independent of the wall clock. Find clock tokens only after the
# structural pass, then evaluate the roles of the individual tokens in prose.
# Normalize a named zone to its label. A bare offset stays attached to
# the time token as zone evidence for a source-attributed historical event.
_ZONE_NUMBER = r"(?:[01]?\d|2[0-3])(?::?[0-5]\d)?(?!\d|:\d)"
_OFFSET = re.compile(
    rf"(\b(?:UTC|GMT))\s*+(\(\s*+)?[+−-]\s*+{_ZONE_NUMBER}(?(2)\s*\))", re.I
)
_TIME = re.compile(
    r"(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:[.,]\d+)?)?(?!\d)"
    rf"(?P<offset>\s*+(?P<paren>\(\s*+)?[+−-]{_ZONE_NUMBER}(?(paren)\s*\)))?"
    r"|(?P<dot>(?<![\w.])(?:[01]?\d|2[0-3])\.[0-5]\d(?:\.[0-5]\d)?(?![\w.]?\d))"
    r"|\b(?:1[0-2]|0?[1-9])\s*[ap]\.?m\b",
    re.I,
)
_CURRENT_TAIL = r"(?:[\W_]++(?:here|it|is|at|was|utc|gmt|local|in|the|clock))*+[\W_]*+"
_IT_IS = re.compile(r"\bit is\b" + _CURRENT_TAIL, re.I)
_CURRENT = re.compile(
    # A new zoned status clause can follow a past event. Keep bare "status"
    # and "time" contextual for possessives, schedules and past-tense records.
    r"(?:^|(?<=[,:])|(?<=\band))\s*(?:the\s+)?(?:time|status)\s*"
    r"(?:\(UTC\)|\[UTC\]|\(GMT\)|\[GMT\])\s*(?:is\b|:)[\W_]*$|"
    r"\b(?:right now|now|as of|at present|currently|current time|local time|"
    r"time check|hook clock|by the clock|it['’]s)\b" + _CURRENT_TAIL + "$",
    re.I,
)
# Decimal numbers and number words need explicit clock context.
_DOT_LABEL = re.compile(r"\b(?:status|time)(?:\s*\(UTC\))?(?:\s+is)?[\W_]*$", re.I)
_SMALL = r"(?:one|two|three|four|five|six|seven|eight|nine)"
_TEENS = r"(?:ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen)"
_SPOKEN = re.compile(
    rf"\b(?:current time|time now|at the moment) (?:\[UTC\] )?(?:it )?is "
    rf"(?:{_SMALL}|{_TEENS}|twenty(?:[ -](?:one|two|three))?) "
    rf"(?:oh {_SMALL}|{_TEENS}|(?:twenty|thirty|forty|fifty)(?:[ -]{_SMALL})?)"
    r"(?: UTC)?\s*$",
    re.I,
)
# An example label must introduce this cue or value directly. A verb,
# conjunction or earlier value ends its scope, even within a single clause.
_EXAMPLE = re.compile(
    r"(?:^[\W_]*+(?:\d+[.)]\s+)?(?:an?\s+)?|\b(?:for|as an|here is an|this is an)\s+)"
    r"(?:examples?|sample|illustrative)\b"
    r"(?:[\s_-]++(?:message|header|text|output|line|format|label|status|template)\b)*+"
    r"[\W_]*+(?:(?:the\s+)?(?:status|time)\b(?:\s+(?:at|is))?[\W_]*+)?$",
    re.I,
)
_TOPIC = re.compile(
    r"(?:,|\band\b)\s*(?:the\s+)?(?:time|status)(?:\s+is)?[\W_]*$", re.I
)
_BY_CLOCK = re.compile(
    r"^[\W_]*(?:(?:Z|[A-Za-z]{2,6})[\W_]+)?(?:by (?:(?:the|my) )?(?:hook )?clock|hook clock)\b",
    re.I,
)
_NONCURRENT = re.compile(
    r"\b(?:elapsed|took|duration|runtime|(?:line|column)(?=\s*+(?:[:#]\s*+)?$)|e\.g|"
    r"scheduled?|deadline|tomorrow|due|next check|will start|will run|"
    r"yesterday|past|prior|previous|earlier|last night|history|according to|"
    r"board(?:['’]s| (?:says|said|shows|records|reads))|ticket|audit entry|timeline|log|receipt|ledger|trace|recorded|"
    r"started|finished|ended|completed|passed|failed|cancelled|canceled|ran|stopped|"
    r"merged|resumed|occurred|pushed|opened|closed|was sent|posted|amended|"
    r"reported|approved|restarted|had been idle|ruled|steered|steer at|go was|decided|"
    r"forwarded|handed back|landed|restored|last update|shows the send|wait(?:ed)?|wrote|"
    r"(?:reviewer|writer|owner|lead|we|they|run \d+|job \d+)\s+[a-z]+ed)\b",
    re.I,
)
_ZONE_SUFFIX = r"(?:Z\b|\s+(?:Z|[a-z]{2,6}|\((?:UTC|GMT)\)))"
_AFTER = re.compile(
    r"^[^,.;!?]*\b(?:yesterday|tomorrow|ago|elapsed|scheduled|duration|per the board|previous)\b"
    # A duration's resource can have modifiers. Require the unit itself.
    r"|^\s+of\s+(?:[\w-]+\s+)*(?:wall(?:[- ]clock)?|clock|real|cpu|run(?:ning)?|"
    r"process(?:or|ing)?|comput(?:e|ing|ation)|execution|user|system)\s+time\b"
    rf"|^{_ZONE_SUFFIX}?\s+(?:was|were|showed|marked)\b",
    re.I,
)
_PAST_EVENT = re.compile(
    r"\b(?:(?:terminó|finalizó) a las|(?:achevé|pris fin) à)\s*$", re.I
)
_ATTRIBUTION = re.compile(rf"^({_ZONE_SUFFIX})?\s+(?:según|d['’]après)\s+\S", re.I)
_RECORD = re.compile(
    rf"^{_ZONE_SUFFIX}?\s*+(?:,\s*+)?(?:(?:the|a) )?(?:\w+ )?(?:board|run|log|build|job|receipt|start)"
    r"\b[^,.;!?]*\b(?:said|recorded|shows|ended|started|finished|ran)\b",
    re.I,
)
# Anchor to the beginning of a token. Retrying an unbounded prefix at every
# character makes a single long word quadratic. Never mask a leading clock.
_PATH = re.compile(
    r"(?<!\S)[(\[<]*+(?:(?:[a-z][a-z+.-]*:|[^\s:/\\]*+)[\\/]\S*|(?=[\w.-]*\.)[\w.-]++:\d+:\d+)",
    re.I,
)
_CLAUSE = re.compile(r"[;!?]|\.(?=\s|$)|\b(?:but|whereas)\b", re.I)
_CONTINUATION = re.compile(
    r"^[\W_]*(?:(?:and|or|not|to|until|through|then|utc|[ap]m)\b[\W_]*)*$", re.I
)
_GENERATED = re.compile(
    r"\bnow \d\d:\d\d:\d\d (?:\S*|zone unknown) \d{4}-\d\d-\d\d \((?:\d{4}-\d\d-\d\d )?\d\d:\d\d:\d\dZ\)(?: \(zone unknown\))?",
    re.I,
)
_EVENT = re.compile(r" \[event ([0-9a-f]{32})\]")


def _current(before: str) -> re.Match[str] | None:
    # Only "it is" consists entirely of tail words. Any other successful
    # cue starts earlier. Within a maximal run every "it is" reaches the
    # same end, so retrying the suffix at each one would be quadratic.
    if match := _CURRENT.search(before):
        return match
    return next((m for m in _IT_IS.finditer(before) if m.end() == len(before)), None)


def _typed(clause: str, *, quoted: bool) -> bool:
    # Each gap is examined at most twice. A source qualifying an earlier event
    # never grants permission to an unrelated timestamp later in the paragraph.
    spoken = _SPOKEN.search(clause)
    if spoken and not _EXAMPLE.search(clause[: spoken.start()]):
        return True
    clause = _OFFSET.sub(r"\1", clause)
    tokens = list(_TIME.finditer(clause))
    last = 0
    contextual = False
    for i, token in enumerate(tokens):
        before = clause[last : token.start()]
        end = tokens[i + 1].start() if i + 1 < len(tokens) else len(clause)
        after = clause[token.end() : end]
        last = token.end()
        current = _current(before)
        if _BY_CLOCK.match(after):
            return True
        if _EXAMPLE.search(before[: current.start()] if current else before):
            contextual = False
            continue
        if current:
            return True
        if topic := _TOPIC.search(before):
            # A past event may precede a fresh label. Keep the label's own
            # following context (e.g. "was green") available to _AFTER.
            before = topic[0]
        if token.lastgroup == "dot" and not (
            _DOT_LABEL.search(before) or re.match(r"\s+(?:UTC|GMT)\b", after, re.I)
        ):
            continue
        if (
            quoted
            and re.fullmatch(r"[ >\t\[]+", before)
            and (
                re.match(r"[] ]*\b(?:log|info|debug|warn|error|trace)\b", after, re.I)
                or (
                    token[0].count(":") == 2 and re.match(r"\]?\s+\w+\s+\w+ed\b", after)
                )
            )
        ):
            continue
        if (
            _NONCURRENT.search(before)
            or _AFTER.match(after)
            or (
                _PAST_EVENT.search(before)
                and (source := _ATTRIBUTION.match(after))
                and (source[1] or token["offset"])
            )
            or (re.search(r"\bat\s*$", before, re.I) and _RECORD.match(after))
            or (
                re.search(
                    r"(?:['’]s|\b(?:my|your|our|their|his|her))\s*$", before, re.I
                )
                and re.match(
                    r"\s+(?:words|approval|message|reply|decision|ruling|steer)\b",
                    after,
                    re.I,
                )
            )
        ):
            contextual = True
            continue
        if contextual and _CONTINUATION.fullmatch(before):
            continue
        return True
    return False


def check_author_time(
    text: str, *, legacy: bool = False, lookup: EventLookup | None = None
) -> TimeVerdict:
    """Check original author text. Only a trusted receiver can supply lookup.

    Earlier generated lines require a Markdown quotation and the exact receipt.
    Resolve distinct references in one batch, never once per line.
    """
    from harness_core import markdown

    action: Literal["hold", "report"] = "report" if legacy else "hold"
    current = TimeVerdict(action, "current_stamp")
    unverified = TimeVerdict(action, "unverified_history")
    quotes: dict[str, str] = {}
    regions = markdown.spans(text)
    hidden: frozenset[markdown.Kind] = frozenset({"comment", "link"})
    visible = markdown.mask(text, regions, markdown.CODE | hidden)
    for line in visible.splitlines():
        quoted = line.lstrip().startswith(">")
        if quoted:
            for found in _GENERATED.finditer(line):
                event = _EVENT.match(line, found.end())
                if not event:
                    return unverified
                key = event[1]
                fragment = line[found.start() : event.end()]
                if quotes.setdefault(key, fragment) != fragment:
                    return unverified
            line = _GENERATED.sub(" ", line)
        elif _GENERATED.search(line):
            return current
        prose = _PATH.sub(" ", markdown.decode_entities(line))
        for clause in _CLAUSE.split(prose):
            if _typed(clause, quoted=quoted):
                return current
    if quotes:
        if lookup is None:
            return unverified
        try:
            records = lookup(frozenset(quotes))
            if any(
                records[key].header() != fragment for key, fragment in quotes.items()
            ):
                return unverified
        except Exception:
            return unverified
    return TimeVerdict("allow", "clean")


# A receipt records the exact input length so an added line terminator cannot
# make two different bodies equivalent. The display line is always generated.
def _entry(stamp: PublicationStamp, zone: str, body: bytes) -> bytes:
    utc = stamp.published_at.utc if stamp.published_at else "unavailable"
    start = f"<!-- publication {stamp.event_id} {utc} {zone} {len(body)} -->\n"
    newline = b"" if body.endswith(b"\n") else b"\n"
    end = f"<!-- end {stamp.event_id} -->\n"
    return (start + stamp.header() + "\n").encode() + body + newline + end.encode()


_FRAME = re.compile(rb"<!-- publication ([0-9a-f]{32}) \S+ \S+ ([0-9]+) -->\n")


def _skip_entry(reader: BinaryIO, frame: re.Match[bytes], eof: int) -> int | None:
    """Return the verified end, or None for a lone example marker.

    Once the display binds the entry, even a torn body is opaque to Markdown.
    """
    import io

    from harness_core.errors import HarnessError

    header = reader.readline(io.DEFAULT_BUFFER_SIZE)
    if not header.endswith(b" [event " + frame[1] + b"]\n"):
        if b" [event " in header:
            raise HarnessError("board_conflict")
        return None
    try:
        size = int(frame[2])
    except ValueError:
        raise HarnessError("board_conflict") from None
    end = reader.tell() + size
    if not size or end > eof:
        raise HarnessError("board_conflict")
    reader.seek(end - 1)
    if reader.read(1) != b"\n" and reader.read(1) != b"\n":
        raise HarnessError("board_conflict")
    trailer = b"<!-- end " + frame[1] + b" -->\n"
    if reader.read(len(trailer)) != trailer:
        raise HarnessError("board_conflict")
    return reader.tell()


def _line_tail(reader: BinaryIO, eof: int) -> Iterator[str]:
    """Drain a long physical line in chunks, preserving ASCII delimiters."""
    import io

    from harness_core.errors import HarnessError

    remaining = eof - reader.tell()
    while remaining > 0:
        part = reader.readline(min(io.DEFAULT_BUFFER_SIZE, remaining))
        if not part:
            raise HarnessError("board_conflict")
        remaining -= len(part)
        yield part.rstrip(b"\r\n").decode("latin1")
        if part.endswith(b"\n"):
            break


def _markers(reader: BinaryIO, eof: int) -> Iterator[tuple[int, bytes]]:
    """Yield verified frames outside closed examples, skipping all payloads here."""
    import io

    from harness_core import markdown
    from harness_core.errors import HarnessError

    # Only a *closed* example may hide a marker. If notes end mid-fence,
    # revisit its candidates once as ordinary frames, including torn writes.
    for parse_fences in (True, False):
        fence = None
        pending = None
        position = reader.tell()
        while position < eof:
            offset = position
            part = reader.readline(min(io.DEFAULT_BUFFER_SIZE, eof - offset))
            if not part:
                raise HarnessError("board_conflict")
            complete = part.endswith(b"\n")
            tail = iter(()) if complete else _line_tail(reader, eof)
            if parse_fences and part.lstrip(b" ").startswith((b"```", b"~~~")):
                fence = markdown.fence_after(
                    part.rstrip(b"\r\n").decode("latin1"), fence, tail=tail
                )
                if not fence:
                    pending = None
            if complete:
                position += len(part)
            else:
                for _ in tail:
                    pass
                position = reader.tell()
            if not (
                part.startswith(b"<!-- publication ")
                or b"<!-- publication ".startswith(part)
            ):
                continue
            if fence and pending is None:
                pending = offset
            frame = _FRAME.fullmatch(part)
            end = _skip_entry(reader, frame, eof) if frame else None
            if end is None:
                if not fence:
                    raise HarnessError("board_conflict")
                # Only a lone opening in a closed example may be literal.
                # Revisit the line after it, which may be the outer closer.
                reader.seek(position)
                continue
            position = end
            if not fence:
                yield offset, part
        if pending is None:
            return
        reader.seek(pending)


def _previous(
    fd: int, offset: int, eof: int, event_id: str, zone: str, body: bytes
) -> PublicationStamp | None:
    """Scan only the supplied suffix, in buffered chunks even for very long lines.

    Another writer may have landed first. Recover only a fully matching receipt,
    never just the ID or a rerendering of a body with different line endings.
    """
    from harness_core import clock
    from harness_core.errors import HarnessError

    prefix = f"<!-- publication {event_id} ".encode()
    found = None
    with os.fdopen(fd, "rb", closefd=False) as reader:
        reader.seek(offset)
        for offset, part in _markers(reader, eof):
            if part.startswith(prefix):
                if found is not None:
                    raise HarnessError("board_conflict")
                utc = part[len(prefix) :].partition(b" ")[0]
                try:
                    if utc == b"unavailable":
                        stamp = PublicationStamp(event_id, "unavailable", None)
                    else:
                        instant = _projection(
                            _validate_time(utc.decode("ascii")), clock.zone(zone)
                        )
                        stamp = PublicationStamp(event_id, "ok", instant)
                except HarnessError, ValueError, OverflowError:
                    raise HarnessError("board_conflict") from None
                block = _entry(stamp, zone, body)
                if os.pread(fd, len(block), offset) != block:
                    raise HarnessError("board_conflict")
                found = stamp
    return found


def _board_size(fd: int, path: Path) -> int:
    import stat

    from harness_core.errors import HarnessError

    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or not os.path.samestat(info, path.lstat())
    ):
        raise HarnessError("board_unsafe")
    return info.st_size


def append_board(
    path: Path,
    text: str,
    *,
    zone: str,
    clock: Clock | None = None,
    event_id: str | None = None,
    expected_offset: int | None = None,
    lookup: EventLookup | None = None,
) -> PublicationStamp:
    """Append one exact UTF-8 body under a cooperative sibling lock.

    For retries supply the same event ID and a lower bound taken before the
    first attempt. A mismatch or uncertain write needs reconciliation. With
    neither argument every invocation is a new event. Preserve existing modes.
    """
    from harness_core import clock as clocks
    from harness_core import files
    from harness_core.errors import HarnessError, os_error

    if (event_id is None) != (expected_offset is None) or (
        event_id is not None
        and (
            not re.fullmatch("[0-9a-f]{32}", _string(event_id))
            or type(expected_offset) is not int
            or expected_offset < 0
        )
    ):
        raise HarnessError("board_invalid_retry")
    if not _string(text).strip():
        raise HarnessError("board_empty")
    verdict = check_author_time(text, lookup=lookup)
    if verdict.action != "allow":
        raise HarnessError(f"board_{verdict.reason}")
    clocks.zone(_string(zone))
    try:
        body = text.encode("utf-8")
        lock = path.with_name(f".{path.name}.lock")
        # open_private_append would chmod an existing shared board.
        flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        if not expected_offset:
            flags |= os.O_CREAT
        with files.exclusive_lock(lock):
            fd = os.open(path, flags, files.FILE_MODE)
            try:
                size = _board_size(fd, path)
                stamp = None
                if expected_offset is not None and event_id is not None:
                    if size < expected_offset:
                        raise HarnessError("board_conflict")
                    stamp = _previous(fd, expected_offset, size, event_id, zone, body)
                if stamp is None:
                    tail = os.pread(fd, 1, size - 1) if size else b""
                    if size and not tail:
                        raise HarnessError("board_conflict")
                    stamp = publication_stamp(zone=zone, clock=clock, event_id=event_id)
                    separator = b"\n" if tail and tail != b"\n" else b""
                    data = separator + _entry(stamp, zone, body)
                    if os.write(fd, data) != len(data):
                        raise HarnessError("board_short_write")
                    size += len(data)
                # Re-sync even after a retry of an uncertain previous sync.
                os.fsync(fd)
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
                if _board_size(fd, path) != size:
                    raise HarnessError("board_conflict")
                return stamp
            finally:
                os.close(fd)
    except (OSError, ValueError) as exc:
        raise os_error("board", exc) from None


def board_main(argv: Sequence[str]) -> int:
    """Receive the dispatcher tail. Never echo argparse input or stdin on errors."""
    import argparse
    import sys
    from pathlib import Path

    from harness_core.errors import HarnessError, value_free_main

    class Parser(argparse.ArgumentParser):
        @override
        def error(self, message: str) -> Never:
            self.exit(2, "error code=board_usage\n")

    def main() -> int:
        parser = Parser(prog="harness board", allow_abbrev=False)
        parser.add_argument("action", choices=["append"])
        parser.add_argument("path", type=Path)
        parser.add_argument("--zone", required=True)
        parser.add_argument("--event-id")
        parser.add_argument("--expected-offset", type=int)
        args = parser.parse_args(argv)
        if (args.event_id is None) != (args.expected_offset is None):
            parser.error("board_usage")
        try:
            stamp = append_board(
                args.path,
                sys.stdin.buffer.read().decode("utf-8"),
                zone=args.zone,
                event_id=args.event_id,
                expected_offset=args.expected_offset,
            )
        except HarnessError as exc:
            if exc.code == "board_current_stamp":
                print(TimeVerdict("hold", "current_stamp").message, file=sys.stderr)
            raise
        print(f"clock_status={stamp.clock_status} event_id={stamp.event_id}")
        return 0

    return value_free_main(main)


if __name__ == "__main__":
    import sys

    raise SystemExit(board_main(sys.argv[1:]))
