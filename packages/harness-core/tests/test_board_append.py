"""The publisher controls the clock, the write boundary and the retry identity."""

import errno
import io
import os
import signal
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import override

import pytest

from harness_core import clock, files
from harness_core import publication as pub
from harness_core.errors import HarnessError

BODY = "A\u030a 😀\r\n- second line  \r\n"
ID = "a" * 32


class Counted(clock.ManualClock):
    reads = 0

    def now_ns(self) -> int:
        self.reads += 1
        return super().now_ns()


@pytest.mark.parametrize("old", [None, b"", b"# Prior\n", b"legacy", b"partial\r"])
def test_board_bytes_and_mode(tmp_path: Path, old: bytes | None) -> None:
    path = tmp_path / "example.md"
    if old is not None:
        path.write_bytes(old)
        path.chmod(0o664)
    source = Counted(0)
    stamp = pub.append_board(path, BODY, zone="UTC", clock=source)
    data = path.read_bytes()
    prefix = old or b""
    if prefix and not prefix.endswith(b"\n"):
        prefix += b"\n"
    assert data.startswith(prefix + b"<!-- publication ")
    assert source.reads == 1
    assert (stamp.header() + "\n" + BODY).encode() in data
    assert BODY.replace("\r\n", "\n").encode() not in data
    assert data.endswith(f"<!-- end {stamp.event_id} -->\n".encode())
    assert stat.S_IMODE(path.stat().st_mode) == (0o600 if old is None else 0o664)
    with pytest.raises(HarnessError):
        pub.append_board(path, stamp.header(), zone="UTC", clock=source)
    assert source.reads == 1 and path.read_bytes() == data


def test_rejections_before_publication(tmp_path: Path) -> None:
    board = tmp_path / "board"
    source = Counted(0)
    for text, zone in [("12:31 UTC", "UTC"), ("", "UTC"), ("example", "Invalid/Zone")]:
        with pytest.raises(HarnessError):
            pub.append_board(board, text, zone=zone, clock=source)
        assert not board.exists()
    for key, offset in [
        (ID, None),
        (None, 0),
        ("bad", 0),
        (ID, -1),
        (ID, 4),
        (ID, False),
    ]:
        with pytest.raises(HarnessError):
            pub.append_board(
                board,
                BODY,
                zone="UTC",
                clock=source,
                event_id=key,
                expected_offset=offset,
            )
        assert not board.exists()
    assert source.reads == 0


def test_unsafe_targets_and_lock(tmp_path: Path) -> None:
    regular = tmp_path / "file"
    regular.write_bytes(b"old")
    symbolic = tmp_path / "symbolic"
    symbolic.symlink_to(regular)
    hard = tmp_path / "hard"
    hard.hardlink_to(regular)
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    for path in (
        tmp_path / "missing" / "board",
        tmp_path,
        symbolic,
        regular,
        hard,
        pipe,
    ):
        with pytest.raises(HarnessError):
            pub.append_board(path, BODY, zone="UTC")
    assert regular.read_bytes() == b"old"
    with (
        files.exclusive_lock(tmp_path / ".board.lock"),
        pytest.raises(HarnessError, match="state_lock_reentrant"),
    ):
        pub.append_board(tmp_path / "board", BODY, zone="UTC")


@pytest.mark.parametrize("broken", [True, False])
def test_retry_binding(tmp_path: Path, broken: bool) -> None:
    class Source(Counted):
        def now_ns(self) -> int:
            value = super().now_ns()
            if broken:
                raise OSError("private")
            return value

    source = Source(987654321)
    board = tmp_path / "board"
    board.write_bytes(b"old")

    def send(
        text: str = BODY, key: str = ID, offset: int = 3, zone: str = "UTC"
    ) -> pub.PublicationStamp:
        return pub.append_board(
            board, text, zone=zone, clock=source, event_id=key, expected_offset=offset
        )

    first = send()
    assert (first.clock_status == "unavailable") == broken
    assert first.header().encode() in board.read_bytes()
    source.advance(1)
    pub.append_board(board, "Another.", zone="UTC")
    before = board.read_bytes()
    assert send() == first
    for attempt in (
        lambda: send(BODY[:-1]),
        lambda: send(offset=board.stat().st_size + 1),
        lambda: send(zone="Etc/UTC"),
    ):
        with pytest.raises(HarnessError):
            attempt()
    assert source.reads == 1 and board.read_bytes() == before


@pytest.mark.parametrize(("workers", "retry"), [(2, False), (10, False), (10, True)])
def test_concurrent_append(tmp_path: Path, workers: int, retry: bool) -> None:
    path = tmp_path / "board"
    start = threading.Barrier(workers, timeout=10)
    source = Counted(0)

    def send(i: int) -> str:
        start.wait()
        body = f"{0 if retry else i} " + "x" * 32768
        return pub.append_board(
            path,
            body,
            zone="UTC",
            clock=source,
            event_id=ID if retry else None,
            expected_offset=0 if retry else None,
        ).event_id

    with ThreadPoolExecutor(max_workers=workers) as pool:
        ids = list(pool.map(send, range(workers)))
    expected = 1 if retry else workers
    data = path.read_text()
    assert data.count("<!-- publication ") == len(set(ids)) == source.reads == expected
    for i, key in enumerate(ids[:expected]):
        assert f"[event {key}]\n{i} " + "x" * 32768 + f"\n<!-- end {key} -->\n" in data


@pytest.mark.parametrize("fault", ["short", "full", "permission", "sync", "replace"])
def test_io_and_uncertain_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    path = tmp_path / "board"
    path.touch()
    write = os.write
    source = Counted(0)

    def send() -> pub.PublicationStamp:
        return pub.append_board(
            path, BODY, zone="UTC", clock=source, event_id=ID, expected_offset=0
        )

    def failure(fd: int, data: bytes = b"") -> int:
        if fault == "short":
            return write(fd, data[:-2])
        if fault == "replace":
            path.rename(tmp_path / "moved")
            path.touch()
            return write(fd, data)
        raise OSError(errno.ENOSPC if fault == "full" else errno.EACCES, "private")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync" if fault == "sync" else "write", failure)
        with pytest.raises(HarnessError) as error:
            send()
        assert "private" not in str(error.value)
    before = path.read_bytes()
    if fault == "sync":
        assert send().event_id == ID and source.reads == 1
    elif fault == "short":
        with pytest.raises(HarnessError):
            send()
        assert before and source.reads == 1
    else:
        assert before == b""
    assert path.read_bytes() == before


def test_offset_is_lower_bound(tmp_path: Path) -> None:
    board = tmp_path / "example"
    board.write_bytes(b"old\n")
    offset = board.stat().st_size
    # Another writer wins after our offset read, before our first write.
    pub.append_board(
        board, "first", zone="UTC", event_id="b" * 32, expected_offset=offset
    )
    source = Counted(0)

    def retry() -> pub.PublicationStamp:
        return pub.append_board(
            board,
            "second",
            zone="UTC",
            clock=source,
            event_id=ID,
            expected_offset=offset,
        )

    first = retry()
    pub.append_board(board, "third", zone="UTC")
    before = board.read_bytes()
    assert retry() == first and source.reads == 1
    assert board.read_bytes() == before and before.count(b"second") == 1
    board.write_bytes(b"cut")
    with pytest.raises(HarnessError, match="board_conflict"):
        retry()
    assert board.read_bytes() == b"cut" and source.reads == 1


def test_bounded_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read, write = os.pread, os.write
    reads: list[int] = []
    writes: list[int] = []

    def observe_read(fd: int, n: int, offset: int) -> bytes:
        reads.append(n)
        return read(fd, n, offset)

    def observe_write(fd: int, data: bytes) -> int:
        writes.append(len(data))
        return write(fd, data)

    board = tmp_path / "board"
    for count in (1, 1000):
        board.write_bytes(b"old\n" * count)
        with monkeypatch.context() as patch:
            patch.setattr(os, "pread", observe_read)
            patch.setattr(os, "write", observe_write)
            pub.append_board(board, BODY, zone="UTC", clock=Counted(0))
    assert reads == [1, 1] and len(writes) == 2 and writes[0] == writes[1]
    print(f"entries=1,1000 pread={reads} write={writes}")


def run_module(args: list[str], data: bytes) -> tuple[int, bytes, bytes]:
    proc = subprocess.Popen(
        [sys.executable, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(data, timeout=15)
        return proc.returncode, out, err
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def test_killed_writer_leaves_unverified_tail(tmp_path: Path) -> None:
    board = tmp_path / "board"
    child = """
import os, signal, sys
from pathlib import Path
from harness_core.publication import append_board
write = os.write
def crash(fd, data):
    write(fd, data[:-10])
    os.kill(os.getpid(), signal.SIGKILL)
os.write = crash
append_board(Path(sys.argv[1]), "example", zone="UTC", event_id=sys.argv[2], expected_offset=0)
"""
    assert run_module(["-c", child, str(board), ID], b"")[0] == -signal.SIGKILL
    before = board.read_bytes()
    assert before and not before.endswith(b"-->\n")
    with pytest.raises(HarnessError, match="board_conflict"):
        pub.append_board(board, "example", zone="UTC", event_id=ID, expected_offset=0)
    assert board.read_bytes() == before
    assert (
        pub.append_board(board, "next", zone="UTC").header().encode()
        in board.read_bytes()
    )


def test_standalone_cli(tmp_path: Path) -> None:
    path = tmp_path / "example"
    args = [
        "-m",
        "harness_core.publication",
        "append",
        str(path),
        "--zone",
        "UTC",
        "--event-id",
        ID,
        "--expected-offset",
        "0",
    ]
    for _ in range(2):
        rc, out, err = run_module(args, BODY.encode())
        assert rc == 0 and not err and b"ok" in out
    assert path.read_bytes().count(BODY.encode()) == 1
    for more, data, status in [
        (["--private"], b"private", 2),
        ([], b"private \xff", 1),
        ([], b"private now 12:34", 1),
    ]:
        rc, out, err = run_module(args + more, data)
        assert rc == status and err and b"private" not in out + err
    assert b"omit the header" in err


def test_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stop(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(pub, "append_board", stop)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(BODY.encode())))
    assert pub.board_main(["append", str(tmp_path / "example"), "--zone", "UTC"]) == 130


@pytest.mark.parametrize("sibling", [False, True])
@pytest.mark.parametrize("suffix", ["", "\r\n"])
def test_board_retry_skips_marker_examples(
    tmp_path: Path, sibling: bool, suffix: str
) -> None:
    path = tmp_path / "example"
    source = Counted(0)
    example = f"Example 😀\r\n```\n<!-- publication {ID} example -->\n```" + suffix
    if sibling:
        pub.append_board(
            path, example, zone="UTC", event_id="b" * 32, expected_offset=0
        )

    def retry() -> pub.PublicationStamp:
        return pub.append_board(
            path,
            "new" if sibling else example,
            zone="UTC",
            event_id=ID,
            expected_offset=0,
            clock=source,
        )

    first = retry()
    pub.append_board(path, example, zone="UTC")
    before = path.read_bytes()
    assert retry() == first
    assert path.read_bytes() == before and source.reads == 1


@pytest.mark.parametrize("partial", [False, True])
def test_board_retry_still_rejects_duplicate_boundary(
    tmp_path: Path, partial: bool
) -> None:
    path = tmp_path / "example"

    def retry() -> pub.PublicationStamp:
        return pub.append_board(path, BODY, zone="UTC", event_id=ID, expected_offset=0)

    retry()
    block = path.read_bytes()
    duplicate = block + (block[:-4] if partial else block)
    path.write_bytes(duplicate)
    with pytest.raises(HarnessError, match="board_conflict"):
        retry()
    assert path.read_bytes() == duplicate


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("```text", "```"),
        ("  ~~~~example", " ~~~~~   "),
        ("````", "```\n~~~\n````"),
        (
            "```" + "x" * (io.DEFAULT_BUFFER_SIZE * 2),
            "```" + " " * io.DEFAULT_BUFFER_SIZE,
        ),
        ("~" * (io.DEFAULT_BUFFER_SIZE + 2), "~" * (io.DEFAULT_BUFFER_SIZE + 3)),
    ],
    ids=["ordinary", "tilde", "nested", "long-info", "long-run"],
)
@pytest.mark.parametrize("key", ["b" * 32, ID])
def test_retry_past_fenced_marker_in_notes(
    tmp_path: Path, opening: str, closing: str, key: str
) -> None:
    path = tmp_path / "example"
    old = b"Earlier notes.\n" if key == ID else b""
    notes = (
        f"Release notes.\n\n{opening}\n"
        f"<!-- publication {key} 1970-01-01T00:00:00.000Z UTC 25 -->\n"
        f"{closing}\n"
    ).encode()
    path.write_bytes(old + notes)
    source = Counted(0)

    def send(text: str = "Ready for review.") -> pub.PublicationStamp:
        return pub.append_board(
            path, text, zone="UTC", clock=source, event_id=ID, expected_offset=len(old)
        )

    first = send()
    pub.append_board(path, "```\nbody\n```", zone="UTC")
    before = path.read_bytes()
    assert before.startswith(old + notes) and before.count(b"Ready for review.") == 1
    assert send() == first
    with pytest.raises(HarnessError, match="board_conflict"):
        send("Changed.")
    assert source.reads == 1 and path.read_bytes() == before


@pytest.mark.parametrize("key", [ID, "b" * 32])
@pytest.mark.parametrize(
    "damage", ["id", "timestamp", "opening", "body", "trailer", "unclosed"]
)
def test_notes_do_not_hide_torn_frames(tmp_path: Path, key: str, damage: str) -> None:
    path = tmp_path / "example"
    pub.append_board(path, BODY, zone="UTC", event_id=key, expected_offset=0)
    block = path.read_bytes()
    opening = block[: block.index(b"\n") + 1]
    notes = b"Release notes.\n```\n" + opening
    if damage == "unclosed":
        data = notes
    else:
        cut = {
            "id": len(b"<!-- publication ") + 14,
            "timestamp": len(b"<!-- publication ") + 39,
            "opening": len(opening),
            "body": block.index(BODY.encode()) + 2,
            "trailer": -2,
        }
        preceding = b"" if damage in {"id", "timestamp"} else notes + b"```\n"
        data = preceding + block[: cut[damage]]
    path.write_bytes(data)
    with pytest.raises(HarnessError, match="board_conflict"):
        pub.append_board(path, BODY, zone="UTC", event_id=ID, expected_offset=0)
    assert path.read_bytes() == data


def test_retry_after_unclosed_notes_keeps_real_body_opaque(tmp_path: Path) -> None:
    path = tmp_path / "example"
    path.write_bytes(b"Notes\n```\nunfinished\n")
    source = Counted(0)

    def send() -> pub.PublicationStamp:
        return pub.append_board(
            path,
            "```\nbody\n```",
            zone="UTC",
            clock=source,
            event_id=ID,
            expected_offset=0,
        )

    first = send()
    before = path.read_bytes()
    assert send() == first
    assert source.reads == 1 and path.read_bytes() == before


def test_full_frame_example_is_not_a_delivery_receipt(tmp_path: Path) -> None:
    path = tmp_path / "example"
    source = Counted(0)

    def send() -> pub.PublicationStamp:
        return pub.append_board(
            path, BODY, zone="UTC", clock=source, event_id=ID, expected_offset=0
        )

    literal = send()
    notes = b"~~~~\n" + path.read_bytes() + b"~~~~\n"
    path.write_bytes(notes)
    source.advance(1_000_000_000)
    actual = send()
    assert actual != literal and path.read_bytes().startswith(notes)
    before = path.read_bytes()
    assert send() == actual and path.read_bytes() == before and source.reads == 2


def test_retry_buffers_ordinary_note_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    positions: list[int] = []

    class Raw(io.FileIO):
        @override
        def tell(self) -> int:
            pos = super().tell()
            positions.append(pos)
            return pos

    def reader(fd: int, mode: str, *, closefd: bool) -> io.BufferedReader:
        return io.BufferedReader(Raw(fd, mode, closefd=closefd))

    path = tmp_path / "example"
    counts: list[int] = []
    for lines in (1, 1000):
        path.write_bytes(b"notes\n" * lines)
        positions.clear()
        with monkeypatch.context() as patch:
            patch.setattr(os, "fdopen", reader)
            pub.append_board(path, BODY, zone="UTC", event_id=ID, expected_offset=0)
        counts.append(len(positions))
    print("retry notes=1,1000 raw position calls", counts)
    assert counts[0] == counts[1]


_UNFINISHED = b"Notes\n```python\nx = 1\n"
_FENCED = "Fix:\n```python\npass\n```\nDone."


@pytest.mark.parametrize(
    ("note", "body", "second_offset", "cut", "total"),
    [
        (_UNFINISHED, _FENCED, None, 219, 265),
        (
            b"Review examples\n\n````text\n",
            "Sample:\n~~~\n````\n~~~\nReviewed.",
            None,
            224,
            270,
        ),
        (_UNFINISHED, _FENCED, 230, 449, 495),
        (_UNFINISHED, _FENCED, 252, 449, 495),
    ],
    ids=["three", "four", "two-lower-bound", "two-at-eof"],
)
def test_retry_cannot_close_a_note_from_a_torn_body(
    tmp_path: Path,
    note: bytes,
    body: str,
    second_offset: int | None,
    cut: int,
    total: int,
) -> None:
    path = tmp_path / "example"
    path.write_bytes(note)
    first = Counted(0 if second_offset is None else 1_000_000_000)

    def send() -> pub.PublicationStamp:
        return pub.append_board(
            path,
            body if second_offset is None else "Shipped release.",
            zone="UTC",
            clock=first,
            event_id=("d" if second_offset is None else "1") * 32,
            expected_offset=0,
        )

    receipt = send()
    if second_offset is not None:
        assert path.stat().st_size == 252
        pub.append_board(
            path,
            body,
            zone="UTC",
            clock=clock.ManualClock(2_000_000_000),
            event_id="2" * 32,
            expected_offset=second_offset,
        )
        first.advance(2_000_000_000)

    complete = path.read_bytes()
    assert len(complete) == total and complete[cut:].startswith(b"<!-- end ")
    assert send() == receipt and path.read_bytes() == complete
    torn = complete[:cut]
    path.write_bytes(torn)
    with pytest.raises(HarnessError, match="board_conflict"):
        send()
    assert path.read_bytes() == torn and first.reads == 1


@pytest.mark.parametrize("sibling", [False, True])
@pytest.mark.parametrize("degraded", [False, True])
def test_every_partial_frame_conflicts(
    tmp_path: Path, sibling: bool, degraded: bool
) -> None:
    """Every positive proper prefix, including a one-byte opener or absent final LF."""
    path = tmp_path / "example"
    note = b"Earlier\n" + (_UNFINISHED if not degraded else b"Review\n~~~~\n")
    path.write_bytes(note)
    before = len(note)
    offsets = {0, len(b"Earlier\n"), before}
    if sibling:
        pub.append_board(path, "First.", zone="UTC", event_id=ID, expected_offset=0)
        before = path.stat().st_size

    class Source(Counted):
        @override
        def now_ns(self) -> int:
            ns = super().now_ns()
            if degraded:
                raise OSError
            return ns

    source = Source(0)
    body = "😀\n" + (_FENCED if not degraded else "~~~~\n" + BODY)
    second = "b" * 32
    stamp = pub.append_board(
        path, body, zone="UTC", event_id=second, expected_offset=before, clock=source
    )
    complete = path.read_bytes()
    assert (stamp.clock_status == "unavailable") == degraded
    assert complete.count(b"<!-- publication ") == 1 + sibling
    attempts = [(second, body, offset) for offset in offsets | {before}]
    attempts.extend((ID, "First.", offset) for offset in offsets)
    for stop in range(before + 1, len(complete)):
        torn = complete[:stop]
        path.write_bytes(torn)
        for key, text, bound in attempts:
            with pytest.raises(HarnessError, match="board_conflict"):
                pub.append_board(
                    path,
                    text,
                    zone="UTC",
                    clock=source,
                    event_id=key,
                    expected_offset=bound,
                )
            assert path.read_bytes() == torn and source.reads == 1, (
                stop - before,
                bound,
            )
    print(
        "positive prefixes",
        len(complete) - before - 1,
        "attempts per cut",
        len(attempts),
    )
