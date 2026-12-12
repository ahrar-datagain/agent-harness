"""The clock: the line format, agreement with date(1), stamps, zones and the injectable clock."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from harness_core import clock
from harness_core.errors import HarnessError

EXPECTED = {
    (0, "UTC"): "now 00:00:00 UTC 1970-01-01 (00:00:00Z)",
    (1_711_846_799, "Europe/Berlin"): "now 01:59:59 CET 2024-03-31 (00:59:59Z)",
    (1_711_846_800, "Europe/Berlin"): "now 03:00:00 CEST 2024-03-31 (01:00:00Z)",
    (1_729_990_800, "Europe/Berlin"): "now 02:00:00 CET 2024-10-27 (01:00:00Z)",
    (
        1_735_686_000,
        "Europe/Berlin",
    ): "now 00:00:00 CET 2025-01-01 (2024-12-31 23:00:00Z)",
    (
        1_735_700_400,
        "America/New_York",
    ): "now 22:00:00 EST 2024-12-31 (2025-01-01 03:00:00Z)",
    (
        1_717_200_000,
        "America/Sao_Paulo",
    ): "now 21:00:00 -03 2024-05-31 (2024-06-01 00:00:00Z)",
    (
        1_704_067_200,
        "America/St_Johns",
    ): "now 20:30:00 NST 2023-12-31 (2024-01-01 00:00:00Z)",
    (
        1_704_046_500,
        "Asia/Kathmandu",
    ): "now 00:00:00 +0545 2024-01-01 (2023-12-31 18:15:00Z)",
    (
        1_712_415_599,
        "Australia/Lord_Howe",
    ): "now 01:59:59 +11 2024-04-07 (2024-04-06 14:59:59Z)",
    (
        1_712_415_600,
        "Australia/Lord_Howe",
    ): "now 01:30:00 +1030 2024-04-07 (2024-04-06 15:00:00Z)",
    (
        1_735_646_400,
        "Pacific/Chatham",
    ): "now 01:45:00 +1345 2025-01-01 (2024-12-31 12:00:00Z)",
}


def test_format_line_hand_checked() -> None:
    for (epoch, name), expected in EXPECTED.items():
        assert clock.format_line(epoch, clock.zone(name)) == expected


def _date_line(epoch: int, name: str) -> str:
    """Build the clock line the way a POSIX sh clock does: from date(1) with TZ set (GNU or BSD)."""
    date = shutil.which("date")
    assert date is not None
    gnu = (
        subprocess.run(
            [date, "-d", "@0", "+%s"], capture_output=True, text=True, check=False
        ).returncode
        == 0
    )

    def run(fmt: str, utc: bool) -> str:
        env = {**os.environ, "TZ": "UTC" if utc else name}
        moment = ["-d", f"@{epoch}"] if gnu else ["-r", str(epoch)]
        result = subprocess.run(
            [date, *moment, fmt],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return result.stdout.strip()

    local = run("+%H:%M:%S %Z %Y-%m-%d", utc=False)
    same_day = run("+%Y-%m-%d", utc=False) == run("+%Y-%m-%d", utc=True)
    utc = run("+%H:%M:%S" if same_day else "+%Y-%m-%d %H:%M:%S", utc=True)
    return f"now {local} ({utc}Z)"


def test_conformance_cases_match_date_command() -> None:
    """The agreement probe for the sh clock: date(1) and format_line print the same bytes for every case."""
    assert len(clock.CONFORMANCE_CASES) >= 20
    for epoch, name in clock.CONFORMANCE_CASES:
        assert clock.format_line(epoch, clock.zone(name)) == _date_line(epoch, name), (
            epoch,
            name,
        )


def test_utc_stamp_round_trip() -> None:
    assert clock.utc_stamp(0) == "1970-01-01T00:00:00.000Z"
    assert clock.utc_stamp(1_735_689_599_999_999_999) == "2024-12-31T23:59:59.999Z"
    for value in (0, 1_709_164_800_123_000_000, 1_735_689_599_999_000_000):
        assert clock.parse_utc_stamp(clock.utc_stamp(value)) == value
    for bad in (
        "2024-02-30T00:00:00.000Z",
        "2024-01-01T00:00:00Z",
        "2024-01-01 00:00:00.000Z",
        5,
    ):
        with pytest.raises(HarnessError) as caught:
            clock.parse_utc_stamp(bad)  # pyright: ignore[reportArgumentType]
        assert caught.value.code == "clock_stamp_invalid"


def test_local_date_follows_the_zone() -> None:
    before = 1_735_640_099 * 1_000_000_000  # 23:59:59 local in Chatham (+13:45)
    after = before + 1_000_000_000
    chatham = clock.zone("Pacific/Chatham")
    assert str(clock.local_date(before, chatham)) == "2024-12-31"
    assert str(clock.local_date(after, chatham)) == "2025-01-01"
    assert str(clock.local_date(after, clock.zone("UTC"))) == "2024-12-31"


def test_zone_names_refused_loudly() -> None:
    for name, code in (
        ("Not/AZone", "clock_zone_unknown"),
        ("../etc/passwd", "clock_zone_invalid"),
    ):
        with pytest.raises(HarnessError) as caught:
            clock.zone(name)
        assert caught.value.code == code


def test_system_zone_from_tz(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing")
    assert (
        clock.system_zone({"TZ": "Europe/Berlin"}, localtime=missing).key
        == "Europe/Berlin"
    )
    assert (
        clock.system_zone({"TZ": ":America/New_York"}, localtime=missing).key
        == "America/New_York"
    )
    assert clock.system_zone({"TZ": ""}, localtime=missing).key == "UTC"
    berlin = clock.system_zone(
        {"TZ": "/usr/share/zoneinfo/Europe/Berlin"}, localtime=missing
    )
    assert clock.format_line(0, berlin) == "now 01:00:00 CET 1970-01-01 (00:00:00Z)"
    with pytest.raises(HarnessError) as caught:
        clock.system_zone({"TZ": "XXX-5"}, localtime=missing)
    assert caught.value.code == "clock_zone_unknown"
    assert caught.value.detail == {"var": "TZ"}


def test_system_zone_from_localtime(tmp_path: Path) -> None:
    link = tmp_path / "localtime"
    link.symlink_to("/nonexistent/share/zoneinfo/America/St_Johns")
    assert clock.system_zone({}, localtime=str(link)).key == "America/St_Johns"

    copy = tmp_path / "localtime-copy"
    shutil.copyfile("/usr/share/zoneinfo/Asia/Kathmandu", copy)
    from_file = clock.system_zone({}, localtime=str(copy))
    assert (
        clock.format_line(1_717_200_000, from_file)
        == "now 05:45:00 +0545 2024-06-01 (00:00:00Z)"
    )

    odd_link = tmp_path / "odd-link"
    odd_link.symlink_to(copy)
    assert clock.format_line(
        0, clock.system_zone({}, localtime=str(odd_link))
    ).endswith("(00:00:00Z)")

    debian = tmp_path / "timezone"
    debian.write_text("Pacific/Chatham\n", encoding="utf-8")
    zone = clock.system_zone(
        {}, localtime=str(tmp_path / "absent"), timezone_file=str(debian)
    )
    assert zone.key == "Pacific/Chatham"

    with pytest.raises(HarnessError) as caught:
        clock.system_zone(
            {},
            localtime=str(tmp_path / "absent"),
            timezone_file=str(tmp_path / "absent2"),
        )
    assert caught.value.code == "clock_system_zone_unknown"

    garbage = tmp_path / "garbage"
    garbage.write_bytes(b"not a tzif file")
    with pytest.raises(HarnessError) as caught:
        clock.system_zone({}, localtime=str(garbage))
    assert caught.value.code == "clock_system_zone_unknown"


def test_manual_clock_and_durations() -> None:
    manual = clock.ManualClock(1_735_686_000 * 1_000_000_000, monotonic_ns=5)
    start = manual.monotonic_ns()
    manual.advance(1.5)
    assert clock.elapsed_ms(start, clock=manual) == 1500.0
    manual.set(0)  # the wall clock steps back a long way
    assert clock.elapsed_ms(start, clock=manual) == 1500.0
    assert (
        clock.line(tz=clock.zone("UTC"), clock=manual)
        == "now 00:00:00 UTC 1970-01-01 (00:00:00Z)"
    )
    with pytest.raises(ValueError):
        manual.advance(-1)
    assert clock.elapsed_ms(clock.SYSTEM.monotonic_ns()) >= 0


def test_cli_prints_the_line_and_refuses_bad_zones() -> None:
    command = [sys.executable, "-m", "harness_core.clock"]
    good = subprocess.run(
        [*command, "--epoch", "1735686000", "--zone", "Europe/Berlin"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert good.returncode == 0
    assert good.stdout == "now 00:00:00 CET 2025-01-01 (2024-12-31 23:00:00Z)\n"
    bad = subprocess.run(
        [*command, "--zone", "Not/AZone"], capture_output=True, text=True, timeout=30
    )
    assert bad.returncode == 1
    assert bad.stderr == "error code=clock_zone_unknown\n"


def test_filename_stamp_is_unique_and_one_read() -> None:
    import re

    class Counted(clock.ManualClock):
        calls = 0

        def now_ns(self) -> int:
            self.calls += 1
            return super().now_ns()

    fixed = Counted(1_735_689_599_999_999_999)
    names = {clock.filename_stamp(clock=fixed) for _ in range(10)}
    assert fixed.calls == len(names) == 10
    assert all(
        re.fullmatch(r"20241231T235959\.999Z-[0-9a-f]{32}", name) for name in names
    )


def test_filename_stamp_fails_without_exposing_values() -> None:
    class Broken(clock.ManualClock):
        def now_ns(self) -> int:
            raise OSError("private test marker")

    with pytest.raises(HarnessError) as failure:
        clock.filename_stamp(clock=Broken(0))
    assert failure.value.code == "clock_unavailable"
    assert "private test marker" not in str(failure.value)


@pytest.mark.parametrize("flag", ["--epoch", "--unknown"])
def test_cli_never_echoes_argument_values(flag: str) -> None:
    marker = os.urandom(12).hex() + "!"
    result = subprocess.run(
        [sys.executable, "-m", "harness_core.clock", flag, marker],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 2
    assert marker not in result.stderr + result.stdout
    assert result.stderr == "error code=clock_cli_invalid\n"


@pytest.mark.parametrize("source", ["TZ", "localtime", "timezone"])
def test_zone_fifo_is_rejected_without_waiting(tmp_path: Path, source: str) -> None:
    import signal

    fifo = tmp_path / "zone"
    os.mkfifo(fifo)

    def timed_out(signum: int, frame: object) -> None:
        raise AssertionError("waiting for a FIFO writer")

    previous = signal.signal(signal.SIGALRM, timed_out)
    try:
        signal.alarm(1)
        with pytest.raises(HarnessError) as caught:
            clock.system_zone(
                {"TZ": f":{fifo}"} if source == "TZ" else {},
                localtime=str(tmp_path / "missing" if source == "timezone" else fifo),
                timezone_file=str(fifo),
            )
        assert caught.value.code == "clock_system_zone_unknown"
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize("backend", ["time_ns", "monotonic_ns"])
def test_unavailable_clock_is_value_free(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    def unavailable() -> int:
        raise OSError("private")

    monkeypatch.setattr("time." + backend, unavailable)
    with pytest.raises(HarnessError) as caught:
        if backend == "time_ns":
            clock.SYSTEM.now_ns()
        else:
            clock.SYSTEM.monotonic_ns()
    assert caught.value.code == "clock_unavailable"
