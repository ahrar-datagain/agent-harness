"""The journal: lines, spills, newline isolation, rotation, cursors, bounded tail reads and 10 writer processes."""

import datetime as dt
import hashlib
import json
import os
import statistics
import subprocess
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import pytest

from harness_core import clock, journal
from harness_core.errors import HarnessError
from harness_core.journal import Attachment, Cursor, JournalWriter

UTC = clock.zone("UTC")
NEW_YEAR = 1_735_689_600 * 1_000_000_000  # 2025-01-01T00:00:00Z


class ProcsLike(Protocol):
    def start(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.Popen[str]: ...

    def run_all(
        self, commands: Sequence[Sequence[str]], *, timeout: float = 120
    ) -> list[str]: ...


def report(request: pytest.FixtureRequest, text: str) -> None:
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(f"[proof] {request.node.name}: {text}")


def writer(
    tmp_path: Path, at_ns: int = NEW_YEAR, tz: dt.tzinfo = UTC
) -> tuple[JournalWriter, clock.ManualClock]:
    manual = clock.ManualClock(at_ns)
    return JournalWriter(tmp_path / "journal", tz=tz, clock=manual), manual


def read_all(
    directory: Path, session: str, cursor: Cursor | None = None
) -> journal.Batch:
    return journal.read_since(directory, session, cursor)


def test_line_shape_modes_and_round_trip(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    shot = Attachment("/tmp/example/shot.png", "a" * 64, "image/png")
    done = jw.append(
        session="s-1",
        kind="person",
        provider="claude",
        text="hello",
        source="UserPromptSubmit",
        attachments=[shot],
    )
    assert done.day == "2025-01-01" and not done.spilled
    path = tmp_path / "journal" / "s-1" / "2025-01-01.jsonl"
    raw = path.read_bytes()
    assert raw.startswith(
        b'{"v":1,"at":"2025-01-01T00:00:00.000Z","kind":"person","provider":"claude","session":"s-1",'
    )
    assert done.end_offset == len(raw) == done.line_bytes
    assert list(json.loads(raw)) == [
        "v",
        "at",
        "kind",
        "provider",
        "session",
        "text",
        "sha256",
        "attachments",
        "source",
    ]
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "journal").stat().st_mode & 0o777 == 0o700
    batch = read_all(tmp_path / "journal", "s-1")
    (entry,) = batch.entries
    assert (
        entry.text == "hello" and entry.sha256 == hashlib.sha256(b"hello").hexdigest()
    )
    assert (
        entry.attachments == (shot,) and entry.offset == 0 and entry.day == "2025-01-01"
    )
    assert batch.cursor is not None and batch.cursor.offset("2025-01-01") == len(raw)
    assert batch.skipped.total == 0 and not batch.more


def test_records_are_validated(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    good: dict[str, object] = {
        "session": "s-1",
        "kind": "person",
        "provider": "claude",
        "text": "x",
        "source": "t3",
    }
    bad_cases: list[tuple[str, dict[str, object]]] = [
        ("kind", {"kind": "user"}),
        ("source", {"source": "Stop"}),
        ("provider", {"provider": "Bad Provider"}),
        ("session", {"session": "../x"}),
        ("text", {"text": b"bytes"}),
        ("attachments", {"attachments": ["not an attachment"]}),
        ("attachments.sha256", {"attachments": [Attachment("/x", "abc", "image/png")]}),
        (
            "attachments.media_type",
            {"attachments": [Attachment("/x", "a" * 64, "png")]},
        ),
        ("attachments.path", {"attachments": [Attachment("", "a" * 64, "image/png")]}),
    ]
    for field, change in bad_cases:
        with pytest.raises(HarnessError) as caught:
            jw.append(**{**good, **change})  # pyright: ignore[reportArgumentType]
        assert caught.value.code == "journal_record_invalid"
        assert caught.value.detail == {"field": field}
    with pytest.raises(HarnessError) as caught:
        journal.encode_line(
            at="yesterday",
            kind="person",
            provider="claude",
            session="s",
            text="x",
            source="t3",
        )
    assert caught.value.detail == {"field": "at"}
    assert not (tmp_path / "journal" / "s-1").exists()


def test_conformance_vectors() -> None:
    names = [name for name, _, _ in journal.CONFORMANCE_VECTORS]
    assert names == [
        "plain",
        "unicode_escapes",
        "lone_surrogate_ascii_escaped",
        "attachment",
        "exactly_line_max",
        "one_byte_over_is_a_stub",
    ]
    vectors = {
        name: (inputs, line) for name, inputs, line in journal.CONFORMANCE_VECTORS
    }
    assert len(vectors["exactly_line_max"][1]) == journal.LINE_MAX
    stub = json.loads(vectors["one_byte_over_is_a_stub"][1])
    assert stub["text"] is None and stub["attachments"] is None
    assert stub["spill"]["bytes"] == journal.LINE_MAX + 1
    surrogate_inputs, surrogate_line = vectors["lone_surrogate_ascii_escaped"]
    assert surrogate_line.isascii()
    assert json.loads(surrogate_line)["text"] == surrogate_inputs["text"]
    unicode_inputs, unicode_line = vectors["unicode_escapes"]
    assert (
        not unicode_line.isascii()
    )  # UTF-8, not escaped, when there is no lone surrogate
    assert json.loads(unicode_line)["text"] == unicode_inputs["text"]
    for _, _inputs, line in journal.CONFORMANCE_VECTORS:
        assert line.endswith(b"\n") and line.count(b"\n") == 1


def test_writer_matches_the_vectors(tmp_path: Path) -> None:
    """The writer's bytes are the vectors' bytes, stub and spill included."""
    for name, inputs, expected in journal.CONFORMANCE_VECTORS:
        folder = tmp_path / name
        jw = JournalWriter(folder, tz=UTC, clock=clock.ManualClock(NEW_YEAR))
        arguments = {key: value for key, value in inputs.items() if key != "at"}
        jw.append(**arguments)  # pyright: ignore[reportArgumentType]
        assert (folder / "s-1" / "2025-01-01.jsonl").read_bytes() == expected, name
        if name == "one_byte_over_is_a_stub":
            full = journal.encode_line(**inputs)  # pyright: ignore[reportArgumentType]
            spill = (
                folder / "s-1" / "spill" / f"{hashlib.sha256(full).hexdigest()}.json"
            )
            assert spill.read_bytes() == full
            assert spill.stat().st_mode & 0o777 == 0o600


def test_over_size_records_are_stored_whole(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    big = "line\n" * 200_000 + "\U0001f600"  # about 1 MB, far over the bound
    done = jw.append(
        session="s-1",
        kind="person",
        provider="claude",
        text=big,
        source="UserPromptSubmit",
    )
    again = jw.append(
        session="s-1",
        kind="person",
        provider="claude",
        text=big,
        source="UserPromptSubmit",
    )
    assert done.spilled and again.spilled and done.line_bytes < 1000
    spills = list((tmp_path / "journal" / "s-1" / "spill").iterdir())
    assert len(spills) == 1  # content-addressed: the same record is stored once
    batch = read_all(tmp_path / "journal", "s-1")
    assert [entry.text for entry in batch.entries] == [None, None]
    full = journal.load_spill(tmp_path / "journal", batch.entries[0])
    assert (
        full.text == big
        and full.spill is None
        and full.sha256 == batch.entries[0].sha256
    )
    assert journal.load_spill(tmp_path / "journal", full) is full

    spills[0].write_bytes(spills[0].read_bytes()[:-2] + b"!\n")
    with pytest.raises(HarnessError) as caught:
        journal.load_spill(tmp_path / "journal", batch.entries[0])
    assert caught.value.code == "journal_spill_mismatch"
    spills[0].unlink()
    with pytest.raises(HarnessError) as caught:
        journal.load_spill(tmp_path / "journal", batch.entries[0])
    assert caught.value.code == "journal_spill_missing"


def test_fragment_isolation_and_blank_lines(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    day_file = tmp_path / "journal" / "s-1" / "2025-01-01.jsonl"
    jw.append(session="s-1", kind="person", provider="claude", text="one", source="t3")
    with open(day_file, "ab") as handle:
        handle.write(b'{"v":1,"at":"2025-01-01T00:00')  # a writer died mid-write
    jw.append(session="s-1", kind="person", provider="claude", text="two", source="t3")
    data = day_file.read_bytes()
    assert b'00:00\n{"v":1' in data  # the fragment stays on its own line
    batch = read_all(tmp_path / "journal", "s-1")
    assert [entry.text for entry in batch.entries] == ["one", "two"]
    assert batch.skipped.torn == 1 and batch.skipped.blank == 0
    assert batch.skipped.positions[0][0] == "2025-01-01"

    # Two writers that both saw the fragment both prefix a newline: an empty line, counted as blank, never torn.
    line = journal.encode_line(
        at="2025-01-01T00:00:01.000Z",
        kind="agent",
        provider="codex",
        session="s-2",
        text="x",
        source="t3",
    )
    folder = tmp_path / "journal" / "s-2"
    folder.mkdir(mode=0o700)
    (folder / "2025-01-01.jsonl").write_bytes(b"frag" + b"\n" + line + b"\n" + line)
    batch = read_all(tmp_path / "journal", "s-2")
    assert len(batch.entries) == 2
    assert (batch.skipped.torn, batch.skipped.blank) == (1, 1)
    assert len(batch.skipped.positions) == 1


def test_skipped_lines_are_counted_by_reason(tmp_path: Path) -> None:
    good = journal.encode_line(
        at="2025-01-01T00:00:00.000Z",
        kind="system",
        provider="claude",
        session="s-1",
        text="ok",
        source="t3",
    )
    record = json.loads(good)
    future = json.dumps({**record, "v": 2}).encode()
    no_version = json.dumps(
        {key: value for key, value in record.items() if key != "v"}
    ).encode()
    wrong_hash = json.dumps({**record, "text": "changed"}).encode()
    bad_kind = json.dumps({**record, "kind": "user"}).encode()
    bool_version = json.dumps({**record, "v": True}).encode()
    folder = tmp_path / "journal" / "s-1"
    folder.mkdir(parents=True, mode=0o700)
    (folder / "2025-01-01.jsonl").write_bytes(
        b"\n".join(
            [
                good.rstrip(b"\n"),
                future,
                no_version,
                wrong_hash,
                bad_kind,
                bool_version,
                b"[1]",
                b"\xff",
            ]
        )
        + b"\n"
    )
    batch = read_all(tmp_path / "journal", "s-1")
    assert [entry.text for entry in batch.entries] == ["ok"]
    skipped = batch.skipped
    assert (
        skipped.unsupported_version,
        skipped.invalid,
        skipped.hash_mismatch,
        skipped.torn,
    ) == (1, 3, 1, 2)


def test_rotation_across_a_local_midnight(tmp_path: Path) -> None:
    """The day is the zone's, not UTC's; a clock stepped back lands in the earlier day and is still read."""
    for name, midnight_utc in (
        ("America/St_Johns", "2025-01-01T03:30:00.000Z"),
        ("Australia/Adelaide", None),
    ):
        zone = clock.zone(name)
        midnight = (
            clock.parse_utc_stamp(midnight_utc)
            if midnight_utc
            else clock.parse_utc_stamp("2024-12-31T13:30:00.000Z")  # +10:30 in summer
        )
        folder = tmp_path / name.replace("/", "_")
        manual = clock.ManualClock(midnight - 1_000_000_000)
        jw = JournalWriter(folder, tz=zone, clock=manual)
        first = jw.append(
            session="s-1", kind="person", provider="claude", text="before", source="t3"
        )
        manual.advance(2)
        second = jw.append(
            session="s-1", kind="person", provider="claude", text="after", source="t3"
        )
        assert (first.day, second.day) == ("2024-12-31", "2025-01-01")
        assert (
            clock.utc_stamp(midnight - 1_000_000_000)[:10]
            == clock.utc_stamp(midnight + 1_000_000_000)[:10]
        )
        batch = read_all(folder, "s-1")
        assert [entry.text for entry in batch.entries] == ["before", "after"]
        manual.set(
            midnight - 3600 * 1_000_000_000
        )  # the wall clock steps back an hour, across midnight
        late = jw.append(
            session="s-1", kind="person", provider="claude", text="late", source="t3"
        )
        assert late.day == "2024-12-31"
        newer = journal.read_since(folder, "s-1", batch.cursor)
        assert [entry.text for entry in newer.entries] == ["late"]
        assert sorted(p.name for p in (folder / "s-1").iterdir()) == [
            "2024-12-31.jsonl",
            "2025-01-01.jsonl",
        ]


def test_cursor_json_and_shrunk_files(tmp_path: Path) -> None:
    cursor = Cursor((("2025-01-01", 10), ("2025-01-02", 0)))
    assert Cursor.from_json(json.loads(json.dumps(cursor.to_json()))) == cursor
    bad_values: list[object] = [
        None,
        {"v": 2, "days": {}},
        {"v": 1, "days": {"2025-1-1": 3}},
        {"v": 1, "days": {"2025-01-01": -1}},
        {"v": 1, "days": {}, "tails": []},
        {"v": 1, "days": {}, "tails": {"2025-01-01": 10}},
        {"v": 1, "days": {"2025-01-01": 0}, "tails": {"2025-01-01": None}},
        {"v": 1, "days": {"2025-01-01": 1}, "tails": {"2025-01-01": 1}},
    ]
    for bad in bad_values:
        with pytest.raises(HarnessError) as caught:
            Cursor.from_json(bad)
        assert caught.value.code == "journal_cursor_invalid"
    jw, _ = writer(tmp_path)
    jw.append(session="s-1", kind="person", provider="claude", text="x", source="t3")
    with pytest.raises(HarnessError) as caught:
        journal.read_since(
            tmp_path / "journal", "s-1", Cursor((("2025-01-01", 10**9),))
        )
    assert caught.value.code == "journal_cursor_invalid"
    empty = journal.read_since(tmp_path / "journal", "never-written")
    assert empty.entries == () and not empty.more
    with pytest.raises(HarnessError):
        journal.read_since(tmp_path / "journal", "s-1", max_bytes=100)


def test_in_flight_last_line_is_not_consumed(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    jw.append(
        session="s-1", kind="person", provider="claude", text="whole", source="t3"
    )
    line = journal.encode_line(
        at="2025-01-01T00:00:02.000Z",
        kind="person",
        provider="claude",
        session="s-1",
        text="half",
        source="t3",
    )
    day_file = tmp_path / "journal" / "s-1" / "2025-01-01.jsonl"
    with open(day_file, "ab") as handle:
        handle.write(line[:20])
    first = read_all(tmp_path / "journal", "s-1")
    assert [entry.text for entry in first.entries] == [
        "whole"
    ] and first.skipped.total == 0
    with open(day_file, "ab") as handle:
        handle.write(line[20:])
    second = journal.read_since(tmp_path / "journal", "s-1", first.cursor)
    assert [entry.text for entry in second.entries] == ["half"]


def test_pages_are_bounded(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    for index in range(400):
        jw.append(
            session="s-1",
            kind="person",
            provider="claude",
            text=f"{index}:" + "y" * 1000,
            source="t3",
        )
    cursor: Cursor | None = None
    seen: list[str] = []
    pages = 0
    while True:
        batch = journal.read_since(
            tmp_path / "journal", "s-1", cursor, max_bytes=journal.LINE_MAX
        )
        assert batch.bytes_read <= 2 * journal.LINE_MAX
        seen += [entry.text or "" for entry in batch.entries]
        cursor = batch.cursor
        pages += 1
        if not batch.more:
            break
    assert [text.split(":")[0] for text in seen] == [str(index) for index in range(400)]
    assert pages > 10


def test_tail_is_bounded_on_a_100_mb_journal(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    folder = tmp_path / "journal" / "s-1"
    folder.mkdir(parents=True, mode=0o700)
    big = folder / "2024-12-31.jsonl"
    filler = journal.encode_line(
        at="2024-12-31T12:00:00.000Z",
        kind="agent",
        provider="claude",
        session="s-1",
        text="f" * 900,
        source="t3",
    )
    chunk = filler * (1_048_576 // len(filler))
    try:
        with open(big, "wb") as handle:
            for _ in range(100):
                handle.write(chunk)
        os.chmod(big, 0o600)
        size = big.stat().st_size
        assert size >= 100 * 1_000_000
        jw, _ = writer(tmp_path)  # 2025-01-01: a small newest day
        for index in range(3):
            jw.append(
                session="s-1",
                kind="person",
                provider="claude",
                text=f"newest {index}",
                source="t3",
            )
        timings: list[float] = []
        batch = journal.read_tail(tmp_path / "journal", "s-1")
        for _ in range(20):
            started = time.perf_counter()
            batch = journal.read_tail(tmp_path / "journal", "s-1")
            timings.append((time.perf_counter() - started) * 1000)
        assert batch.bytes_read <= journal.TAIL_BYTES
        assert [entry.text for entry in batch.entries[-3:]] == [
            "newest 0",
            "newest 1",
            "newest 2",
        ]
        assert len(batch.entries) > 200 and batch.skipped.total == 0
        assert all(
            entry.offset >= size - journal.TAIL_BYTES
            for entry in batch.entries
            if entry.day == "2024-12-31"
        )
        median = statistics.median(timings)
        report(
            request,
            f"journal {size / 1e6:.1f} MB, tail read {batch.bytes_read} B, "
            f"median {median:.2f} ms, max {max(timings):.2f} ms over 20 reads",
        )
        if os.environ.get("CI", "").lower() in ("true", "1"):
            assert median < 50
    finally:
        big.unlink(missing_ok=True)


def test_tail_window_boundaries(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    for index in range(100):
        jw.append(
            session="s-1",
            kind="person",
            provider="claude",
            text=f"{index}:" + "z" * 3000,
            source="t3",
        )
    batch = journal.read_tail(tmp_path / "journal", "s-1", max_bytes=journal.LINE_MAX)
    texts = [entry.text or "" for entry in batch.entries]
    assert (
        texts and texts[-1].startswith("99:") and batch.bytes_read == journal.LINE_MAX
    )
    indexes = [int(text.split(":")[0]) for text in texts]
    assert indexes == list(
        range(indexes[0], 100)
    )  # whole lines only, consecutive, ending at the newest
    assert batch.skipped.total == 0
    with pytest.raises(HarnessError):
        journal.read_tail(tmp_path / "journal", "s-1", max_bytes=10)


def test_unsafe_files_and_permissions(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    jw.append(session="s-1", kind="person", provider="claude", text="x", source="t3")
    folder = tmp_path / "journal" / "s-1"
    day_file = folder / "2025-01-01.jsonl"
    elsewhere = tmp_path / "elsewhere.jsonl"
    day_file.rename(elsewhere)
    day_file.symlink_to(elsewhere)
    with pytest.raises(HarnessError) as caught:
        jw.append(
            session="s-1", kind="person", provider="claude", text="y", source="t3"
        )
    assert (
        caught.value.code == "journal_unsafe"
        and caught.value.detail["reason"] == "symlink"
    )
    with pytest.raises(HarnessError) as caught:
        read_all(tmp_path / "journal", "s-1")
    assert caught.value.code == "journal_unsafe"
    day_file.unlink()
    os.link(elsewhere, day_file)
    with pytest.raises(HarnessError) as caught:
        jw.append(
            session="s-1", kind="person", provider="claude", text="y", source="t3"
        )
    assert caught.value.detail["reason"] == "links"
    day_file.unlink()
    if os.geteuid() != 0:
        folder.chmod(0o500)
        try:
            with pytest.raises(HarnessError) as caught:
                jw.append(
                    session="s-1",
                    kind="person",
                    provider="claude",
                    text="y",
                    source="t3",
                )
            assert caught.value.code == "journal_permission_denied"
        finally:
            folder.chmod(0o700)


def test_append_latency(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    """The hook budget is 5 ms per prompt append; this measures the append itself, in process."""
    jw = JournalWriter(tmp_path / "journal", tz=UTC)
    text = "a typical prompt " * 70  # about 1.2 KB, the measured median
    timings: list[float] = []
    for _ in range(1000):
        started = time.perf_counter()
        jw.append(
            session="s-1",
            kind="person",
            provider="claude",
            text=text,
            source="UserPromptSubmit",
        )
        timings.append((time.perf_counter() - started) * 1000)
    timings.sort()
    p50, p95 = timings[499], timings[949]
    report(
        request,
        f"append p50 {p50:.3f} ms, p95 {p95:.3f} ms, max {timings[-1]:.3f} ms over 1,000",
    )
    if os.environ.get("CI", "").lower() in ("true", "1"):
        assert p50 < 5


def test_ten_writer_processes_never_tear_a_line(
    tmp_path: Path, procs: ProcsLike, fs_type: str, request: pytest.FixtureRequest
) -> None:
    """The unit's proof: 10 processes append to one file; every line parses and verifies and every count is exact.
    Calibrated red first: the same load written in two system calls per line is caught as torn."""
    per_writer = 300
    red_dir = tmp_path / "red"
    procs.run_all(
        [
            ["journal-append", str(red_dir), "s-red", f"w{n}", str(per_writer), "split"]
            for n in range(10)
        ]
    )
    red = read_all(red_dir, "s-red")
    red_counts = Counter((entry.text or "").split(":", 1)[0] for entry in red.entries)
    red_damage = red.skipped.torn + red.skipped.invalid + red.skipped.hash_mismatch
    report(
        request,
        f"red (two writes per line): {red_damage} damaged lines, {len(red.entries)} intact of 3000",
    )
    assert red_damage > 0 or any(count != per_writer for count in red_counts.values())

    green_dir = tmp_path / "green"
    started = time.perf_counter()
    procs.run_all(
        [
            [
                "journal-append",
                str(green_dir),
                "s-1",
                f"w{n}",
                str(per_writer),
                "atomic",
            ]
            for n in range(10)
        ]
    )
    elapsed = time.perf_counter() - started
    entries: list[journal.Entry] = []
    cursor: Cursor | None = None
    blank = 0
    while True:
        batch = journal.read_since(green_dir, "s-1", cursor)
        skipped = batch.skipped
        assert (
            skipped.torn,
            skipped.invalid,
            skipped.hash_mismatch,
            skipped.unsupported_version,
        ) == (0, 0, 0, 0)
        assert skipped.positions == ()
        blank += (
            skipped.blank
        )  # a newline prefixed while another write was still being copied: harmless
        entries += batch.entries
        cursor = batch.cursor
        if not batch.more:
            break
    full = [journal.load_spill(green_dir, entry) for entry in entries]
    counts = Counter((entry.text or "").split(":", 1)[0] for entry in full)
    assert counts == {f"w{n}": per_writer for n in range(10)}
    assert len({(entry.text or "")[:12] for entry in full}) == 10 * per_writer
    spilled = sum(1 for entry in entries if entry.spill is not None)
    assert spilled == 10 * (per_writer // 6)
    for day_file in (green_dir / "s-1").glob("*.jsonl"):
        assert all(
            len(line) + 1 <= journal.LINE_MAX
            for line in day_file.read_bytes().split(b"\n")[:-1]
        )
    report(
        request,
        f"green: 10 x {per_writer} lines ({spilled} spilled) in {elapsed:.2f} s on {fs_type}; 0 torn, counts exact, "
        f"{blank} blank",
    )


@pytest.mark.parametrize("mib", [1, 4, 8])
def test_newlineless_page_advances_once_per_torn_record(
    tmp_path: Path, mib: int
) -> None:
    folder = tmp_path / "s-1"
    folder.mkdir()
    path = folder / "2025-01-01.jsonl"
    size = mib << 20
    path.write_bytes(b"x" * size)
    budget = 65536
    cursor = Cursor()
    for page in range(size // budget):
        batch = journal.read_since(tmp_path, "s-1", cursor, max_bytes=budget)
        assert batch.bytes_read == budget
        assert batch.cursor is not None
        cursor = Cursor.from_json(json.loads(json.dumps(batch.cursor.to_json())))
        assert cursor.offset("2025-01-01") == (page + 1) * budget
        assert batch.skipped.torn == int(page == 0)
        assert batch.more == ((page + 1) * budget < size)
    # A suffix resembling a complete record is still part of the damaged line.
    good = journal.CONFORMANCE_VECTORS[0][2]
    with path.open("ab") as handle:
        handle.write(good + good)
    recovered = journal.read_since(tmp_path, "s-1", cursor, max_bytes=budget)
    assert [entry.offset for entry in recovered.entries] == [size + len(good)]
    assert not recovered.more and recovered.skipped.total == 0


def test_overlong_line_inside_page_is_torn(tmp_path: Path) -> None:
    folder = tmp_path / "s-1"
    folder.mkdir()
    good = journal.CONFORMANCE_VECTORS[0][2]
    (folder / "2025-01-01.jsonl").write_bytes(b" " * journal.LINE_MAX + good + good)
    for result in (
        journal.read_since(tmp_path, "s-1"),
        journal.read_tail(tmp_path, "s-1"),
    ):
        assert result.skipped.torn == 1
        assert [entry.offset for entry in result.entries] == [
            journal.LINE_MAX + len(good)
        ]


def test_unfinished_days_share_one_page_budget(tmp_path: Path) -> None:
    folder = tmp_path / "s-1"
    folder.mkdir()
    full = journal.CONFORMANCE_VECTORS[4][2]
    for day in ("01", "02", "03"):
        (folder / f"2025-01-{day}.jsonl").write_bytes(full[:-1])
    (folder / "2025-01-04.jsonl").write_bytes(full)
    cursor = Cursor()
    for index in range(4):
        page = journal.read_since(tmp_path, "s-1", cursor, max_bytes=journal.LINE_MAX)
        assert page.bytes_read <= journal.LINE_MAX
        assert page.cursor is not None and page.cursor != cursor
        assert page.skipped.total == 0
        cursor = Cursor.from_json(page.cursor.to_json())
        assert page.more == (index < 3)
        assert [entry.day for entry in page.entries] == (
            [] if index < 3 else ["2025-01-04"]
        )
    with (folder / "2025-01-02.jsonl").open("ab") as handle:
        handle.write(b"\n")
    later = journal.read_since(tmp_path, "s-1", cursor, max_bytes=journal.LINE_MAX)
    assert [entry.day for entry in later.entries] == ["2025-01-02"]


def test_foreign_session_stub_is_invalid_in_both_readers(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    root = tmp_path / "journal"
    jw.append(
        session="s-2",
        kind="person",
        provider="example",
        source="t3",
        text="x" * journal.LINE_MAX,
    )
    name = "2025-01-01.jsonl"
    (root / "s-1").mkdir()
    (root / "s-1" / name).write_bytes((root / "s-2" / name).read_bytes())
    for batch in (journal.read_since(root, "s-1"), journal.read_tail(root, "s-1")):
        assert not batch.entries
        assert batch.skipped.invalid == 1
    (stub,) = journal.read_since(root, "s-2").entries
    assert journal.load_spill(root, stub).text == "x" * journal.LINE_MAX


@pytest.mark.parametrize(
    "field,bad",
    [
        ("at", "bad"),
        ("provider", "Bad Provider"),
        ("sha256", "z" * 64),
        ("kind", []),
        ("source", {}),
    ],
)
def test_malformed_stub_metadata_is_invalid(
    tmp_path: Path, field: str, bad: object
) -> None:
    folder = tmp_path / "s-1"
    folder.mkdir()
    stub = json.loads(journal.CONFORMANCE_VECTORS[-1][2])
    stub[field] = bad
    (folder / "2025-01-01.jsonl").write_text(json.dumps(stub) + "\n", encoding="utf-8")
    assert journal.read_since(tmp_path, "s-1").skipped.invalid == 1


@pytest.mark.parametrize("damage", ["contents", "mode", "both", "linked", "symlink"])
def test_repeat_append_repairs_an_unsafe_or_corrupt_spill(
    tmp_path: Path, damage: str
) -> None:
    jw, _ = writer(tmp_path)
    text = "a" * journal.LINE_MAX

    def append() -> None:
        jw.append(
            session="s-1", kind="person", provider="example", text=text, source="t3"
        )

    append()
    root = tmp_path / "journal"
    (spill,) = (root / "s-1" / "spill").iterdir()
    original = spill.read_bytes()
    other = tmp_path / "other"
    if damage in ("contents", "both"):
        spill.write_bytes(b"z" * len(original))
    if damage in ("mode", "both"):
        spill.chmod(0o644)
    if damage == "linked":
        os.link(spill, other)
    if damage == "symlink":
        spill.rename(other)
        spill.symlink_to(other)
    append()
    assert not spill.is_symlink() and spill.stat().st_nlink == 1
    assert spill.stat().st_mode & 0o777 == 0o600
    assert spill.read_bytes() == original
    if other.exists():
        assert other.read_bytes() == original
    assert (
        journal.load_spill(root, journal.read_since(root, "s-1").entries[-1]).text
        == text
    )


def test_tail_completes_short_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "s-1"
    folder.mkdir()
    raw = journal.CONFORMANCE_VECTORS[0][2] * 2
    (folder / "2025-01-01.jsonl").write_bytes(raw)
    pread = os.pread

    def short(fd: int, count: int, offset: int) -> bytes:
        return pread(fd, min(count, 17), offset)

    monkeypatch.setattr(os, "pread", short)
    batch = journal.read_tail(tmp_path, "s-1")
    assert batch.bytes_read == len(raw)
    assert [entry.text for entry in batch.entries] == ["hello", "hello"]


def test_read_extent_exact_line_and_verified_spill(tmp_path: Path) -> None:
    jw, _ = writer(tmp_path)
    root = tmp_path / "journal"
    start = 0
    for text in ("first", "a" * journal.LINE_MAX, "last"):
        done = jw.append(
            session="s-1",
            kind="system",
            provider="harness",
            text=text,
            source="decision",
        )
        entry = journal.read_extent(root, "s-1", done.day, start, done.end_offset)
        assert entry.offset == start and entry.day == done.day
        assert entry.session == "s-1" and entry.text == text and entry.attachments == ()
        assert (entry.spill is not None) == done.spilled
        if entry.spill is not None:
            (spill,) = (root / "s-1" / "spill").iterdir()
            data = spill.read_bytes()
            assert entry.spill.sha256 == hashlib.sha256(data).hexdigest()
            spill.write_bytes(data[:-2] + b"!\n")
            with pytest.raises(HarnessError) as caught:
                journal.read_extent(root, "s-1", done.day, start, done.end_offset)
            assert caught.value.code == "journal_spill_mismatch"
        start = done.end_offset


@pytest.mark.parametrize(
    "damage", ["eof", "no-newline", "two", "skip", "prefix", "noncanonical", "session"]
)
def test_read_extent_rejects_bad_framing(tmp_path: Path, damage: str) -> None:
    root = tmp_path / "journal"
    folder = root / "s-1"
    folder.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    path = folder / "2025-01-01.jsonl"
    raw = journal.CONFORMANCE_VECTORS[0][2]
    start = 0
    if damage == "no-newline":
        raw = raw[:-1]
    elif damage == "two":
        raw += raw
    elif damage == "skip":
        raw = b"{}\n"
    elif damage == "prefix":
        raw = b"x" + raw
        start = 1
    elif damage == "noncanonical":
        raw = b" " + raw
    elif damage == "session":
        raw = raw.replace(b"s-1", b"s-2")
    path.write_bytes(raw)
    path.chmod(0o600)
    with pytest.raises(HarnessError) as caught:
        journal.read_extent(
            root, "s-1", "2025-01-01", start, len(raw) + int(damage == "eof")
        )
    assert caught.value.code == "journal_extent_invalid"


@pytest.mark.parametrize(
    "start,end", [(-1, 1), (1, 1), (2, 1), (0, journal.LINE_MAX + 1), (False, 1)]
)
def test_read_extent_requires_a_valid_location(
    tmp_path: Path, start: int, end: int
) -> None:
    with pytest.raises(HarnessError) as caught:
        journal.read_extent(tmp_path, "s-1", "2025-01-01", start, end)
    assert caught.value.code == "journal_extent_invalid"
    with pytest.raises(HarnessError) as caught:
        journal.read_extent(tmp_path, "s-1", "2025-02-31", 0, 1)
    assert caught.value.code == "journal_extent_invalid"


@pytest.mark.parametrize("part", ["root", "session", "file", "spill"])
@pytest.mark.parametrize("unsafe", ["wide", "symlink"])
def test_read_extent_checks_private_paths(
    tmp_path: Path, part: str, unsafe: str
) -> None:
    jw, _ = writer(tmp_path)
    done = jw.append(
        session="s-1",
        kind="person",
        provider="example",
        text="x" * journal.LINE_MAX,
        source="t3",
    )
    root = tmp_path / "journal"
    folder = root / "s-1"
    path = {
        "root": root,
        "session": folder,
        "file": folder / f"{done.day}.jsonl",
        "spill": folder / "spill",
    }[part]
    if unsafe == "wide":
        path.chmod(0o644 if part == "file" else 0o755)
    else:
        moved = tmp_path / "elsewhere"
        path.rename(moved)
        path.symlink_to(moved)
    with pytest.raises(HarnessError) as caught:
        journal.read_extent(root, "s-1", done.day, 0, done.end_offset)
    assert caught.value.code == "journal_unsafe"


def test_read_extent_rejects_a_short_read_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jw, _ = writer(tmp_path)
    done = jw.append(
        session="s-1", kind="person", provider="example", text="one", source="t3"
    )
    pread = os.pread

    def short(fd: int, count: int, offset: int) -> bytes:
        return pread(fd, count - 1, offset) if not offset else b""

    monkeypatch.setattr(os, "pread", short)
    with pytest.raises(HarnessError) as caught:
        journal.read_extent(tmp_path / "journal", "s-1", done.day, 0, done.end_offset)
    assert caught.value.code == "journal_extent_invalid"
