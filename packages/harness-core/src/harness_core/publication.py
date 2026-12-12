"""Publication metadata, author-time preflight and Markdown board publishing.

Only the publisher constructs a header. A parsed stamp proves field consistency,
not origin. Receivers must supply trusted evidence for historical quotations.
"""

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Literal, NamedTuple, Self, cast

if TYPE_CHECKING:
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
_TIME = re.compile(
    r"(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:[.,]\d+)?)?(?!\d)"
    r"|\b(?:1[0-2]|0?[1-9])\s*[ap]\.?m\b",
    re.I,
)
_CURRENT = re.compile(
    r"\b(?:right now|now|as of|at present|currently|current time|local time|"
    r"time check|hook clock|by the clock|it['’]s|it is)\b"
    r"(?:\s+(?:here|is|at|was|utc|local|in|the|clock))*[\W_]*$",
    re.I,
)
_BY_CLOCK = re.compile(
    r"^[\W_]*(?:[A-Za-z]{2,6}[\W_]+)?(?:by (?:(?:the|my) )?(?:hook )?clock|hook clock)\b",
    re.I,
)
_NONCURRENT = re.compile(
    r"\b(?:elapsed|took|duration|runtime|line|column|sample|examples?|e\.g|"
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
_AFTER = re.compile(
    r"^[^,.;!?]*\b(?:yesterday|tomorrow|ago|elapsed|scheduled|duration|per the board|previous)\b"
    r"|^(?:\s+[a-z]{2,6})?\s+(?:was|were|showed|marked)\b",
    re.I,
)
_RECORD = re.compile(
    r"^(?:\s+[a-z]{2,6})?\s*,?\s*(?:(?:the|a) )?(?:\w+ )?(?:board|run|log|build|job|receipt|start)"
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


def _typed(clause: str, *, quoted: bool) -> bool:
    # Each gap is examined at most twice. A source qualifying an earlier event
    # never grants permission to an unrelated timestamp later in the paragraph.
    tokens = list(_TIME.finditer(clause))
    last = 0
    contextual = False
    for i, token in enumerate(tokens):
        before = clause[last : token.start()]
        end = tokens[i + 1].start() if i + 1 < len(tokens) else len(clause)
        after = clause[token.end() : end]
        last = token.end()
        if _BY_CLOCK.match(after) or (
            _CURRENT.search(before)
            and not re.search(r"\b(?:example|sample)\b", before, re.I)
        ):
            return True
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
        prose = _PATH.sub(" ", line)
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
