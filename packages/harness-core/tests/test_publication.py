"""The publisher supplies time. Wire data and author copy cannot attest to it."""

import datetime as dt
import re
import zoneinfo
from pathlib import Path

import pytest

from harness_core import clock
from harness_core import publication as pub
from harness_core.errors import HarnessError


class Counted(clock.ManualClock):
    reads = 0

    def now_ns(self) -> int:
        self.reads += 1
        ns = super().now_ns()
        self.advance(1)
        return ns


@pytest.mark.parametrize(("epoch", "zone"), clock.CONFORMANCE_CASES)
def test_one_read_across_calendar_edges(epoch: int, zone: str) -> None:
    ns = epoch * 1_000_000_000 + 999_999_999
    source = Counted(ns)
    stamp = pub.publication_stamp(zone=zone, clock=source)
    assert source.reads == 1
    assert stamp.clock_status == "ok" and stamp.published_at
    assert stamp.published_at.utc == clock.utc_stamp(ns)
    assert stamp.published_at.tz == zone
    assert stamp.published_at.local == dt.datetime.fromtimestamp(
        epoch, clock.zone(zone)
    ).replace(microsecond=999000).isoformat(timespec="milliseconds")
    assert re.fullmatch("[a-f0-9]{32}", stamp.event_id)
    assert (
        stamp.header()
        == clock.format_line(epoch, clock.zone(zone)) + f" [event {stamp.event_id}]"
    )
    assert pub.PublicationStamp.from_dict(stamp.to_dict()) == stamp
    assert source.reads == 1


def test_binding_and_retry() -> None:
    fixed = clock.ManualClock(0)
    history = pub.HistoricalAt(clock.utc_stamp(1_000_000_000), "UTC", "a" * 64)
    stamp = pub.publication_stamp(
        zone="UTC",
        clock=fixed,
        observed_at=clock.utc_stamp(2_000_000_000),
        scheduled_at=clock.utc_stamp(3_000_000_000),
        historical_at=history,
    )
    assert pub.publication_stamp(zone="UTC", clock=fixed).event_id != stamp.event_id
    assert (
        pub.publication_stamp(zone="UTC", clock=fixed, event_id=stamp.event_id).event_id
        == stamp.event_id
    )
    wire = stamp.to_dict()
    assert set(wire) == {
        "event_id",
        "published_at",
        "clock_status",
        "observed_at",
        "scheduled_at",
        "historical_at",
    }
    assert wire["observed_at"] == clock.utc_stamp(2_000_000_000)
    assert wire["scheduled_at"] == clock.utc_stamp(3_000_000_000)
    assert wire["historical_at"] == dict(history._asdict())
    assert pub.PublicationStamp.from_dict(wire) == stamp
    with pytest.raises(HarnessError):
        pub.publication_stamp(zone="UTC", event_id="")
    with pytest.raises(HarnessError):
        pub.publication_stamp(
            zone="UTC", historical_at=history._replace(source="unverified")
        )
    with pytest.raises(HarnessError):
        pub.publication_stamp(zone="Unknown/Zone")


def test_unknown_key_does_not_invent_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    with open(
        next(
            path / "UTC"
            for path in map(Path, zoneinfo.TZPATH)
            if (path / "UTC").exists()
        ),
        "rb",
    ) as file:
        keyless = zoneinfo.ZoneInfo.from_file(file)

    def system_zone(env: object = None) -> zoneinfo.ZoneInfo:
        return keyless

    monkeypatch.setattr(clock, "system_zone", system_zone)
    stamp = pub.publication_stamp(zone=None, clock=Counted(0))
    assert stamp.published_at and stamp.published_at.tz == "unknown"
    assert " +00:00 " in stamp.header() and "(zone unknown)" in stamp.header()
    wire = stamp.to_dict()
    offset = pub.PublicationStamp.from_dict(
        {
            **wire,
            "published_at": {
                "tz": "unknown",
                "utc": clock.utc_stamp(0),
                "local": "1970-01-01T05:45:00.000+05:45",
            },
        }
    )
    assert " +05:45 " in offset.header()
    assert (
        pub.check_author_time(
            "> " + offset.header(), lookup=lambda ids: {offset.event_id: offset}
        ).action
        == "allow"
    )
    assert pub.check_author_time("> " + offset.header()).reason == "unverified_history"
    assert pub.PublicationStamp.from_dict(stamp.to_dict()).header() == stamp.header()


@pytest.mark.parametrize(
    "error",
    [OSError("test value"), HarnessError("clock_failed"), RuntimeError("test value")],
)
def test_clock_fails_visibly(error: Exception) -> None:
    class Broken(Counted):
        def now_ns(self) -> int:
            self.reads += 1
            raise error

    source = Broken(0)
    stamp = pub.publication_stamp(
        zone="UTC", clock=source, scheduled_at=clock.utc_stamp(0)
    )
    assert source.reads == 1
    assert stamp.clock_status == "unavailable" and stamp.published_at is None
    assert stamp.header() == f"clock unavailable [event {stamp.event_id}]"
    assert pub.PublicationStamp.from_dict(
        stamp.to_dict()
    ) == stamp and stamp.scheduled_at == clock.utc_stamp(0)


def test_zone_lookup_failure_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failed(env: object = None) -> zoneinfo.ZoneInfo:
        raise HarnessError("clock_system_zone_unknown")

    monkeypatch.setattr(clock, "system_zone", failed)
    source = Counted(0)
    with pytest.raises(HarnessError, match="clock_system_zone_unknown"):
        pub.publication_stamp(zone=None, clock=source)
    assert source.reads == 0


def test_conformance_and_strict_inputs() -> None:
    cases = pub.CONFORMANCE_CASES
    assert len({name for name, _, _ in cases}) == len(cases) >= 6
    for name, value, valid in cases:
        if valid:
            assert pub.PublicationStamp.from_dict(value).to_dict() == value, name
        else:
            with pytest.raises(HarnessError):
                pub.PublicationStamp.from_dict(value)
    wire = pub.publication_stamp(zone="UTC", clock=Counted(0)).to_dict()
    for key in wire:
        with pytest.raises(HarnessError):
            pub.PublicationStamp.from_dict({k: v for k, v in wire.items() if k != key})
        with pytest.raises(HarnessError):
            pub.PublicationStamp.from_dict({**wire, key: False})
    for invalid in [
        None,
        list[object](),
        {**wire, "author": "extra"},
        {**wire, "observed_at": "invalid"},
        {
            **wire,
            "historical_at": {
                "utc": clock.utc_stamp(0),
                "source": "a" * 64,
                "tz": "unknown",
            },
        },
    ]:
        with pytest.raises(HarnessError):
            pub.PublicationStamp.from_dict(invalid)
