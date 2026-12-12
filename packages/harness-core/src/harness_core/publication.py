"""Publication metadata, author-time preflight and Markdown board publishing.

Only the publisher constructs a header. A parsed stamp proves field consistency,
not origin. Receivers must supply trusted evidence for historical quotations.
"""

import re
from typing import TYPE_CHECKING, Literal, NamedTuple, Self, cast

if TYPE_CHECKING:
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
                zone = dt.timezone(offset, "zone unknown")
            else:
                zone = clock.zone(instant.tz)
            line = clock.format_line(
                clock.parse_utc_stamp(instant.utc) // 1_000_000_000, zone
            )
        return f"{line} [event {self.event_id}]"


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
    import datetime as dt
    import uuid

    from harness_core import clock as clocks
    from harness_core.errors import HarnessError

    tz = clocks.zone(zone)
    ident = uuid.uuid4().hex if event_id is None else event_id
    if historical_at is not None and type(historical_at) is not HistoricalAt:
        raise HarnessError("publication_invalid")
    try:
        ns = clocks.read_ns(clock=clocks.SYSTEM if clock is None else clock)
        utc = clocks.utc_stamp(ns)
        local = (
            dt.datetime.fromisoformat(utc)
            .astimezone(tz)
            .isoformat(timespec="milliseconds")
        )
        published = PublishedAt(utc, local, tz.key or "unknown")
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
