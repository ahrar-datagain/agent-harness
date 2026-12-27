"""A question to another machine for whose answer somebody waits. Once their time is over it counts for nothing, on both sides.

A connection takes seconds to open and a program to start, and no two clocks agree. So the other side first says that it is there, and
only then hears how much time is left. Counted from the moment in which it said so, that is never more than the asker really has.
Whoever has the answer in time says that they take it. Without that word the other side has given nothing, and writes nothing down."""

from __future__ import annotations

import json
import os
import select
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, cast

from harness_core import paths
from harness_core.trip import Machine

type Row = dict[str, Any]
type Answer = tuple[Row, Callable[[], None] | None]
"""What one side says, and what it does once the other has taken it."""

DOES: Final = frozenset({"anew", "found"})
_HERE: Final = "harness: here"
_TAKEN: Final = "harness: taken"
_BROKE_OFF: Final = "handed_broke_off"
_LONGER_S: Final = 5.0
"""So long the other side stays after the asker's time, for a word that is on its way. After that nobody is there any more."""


class Line:
    """What two programs say to each other, a line at a time, and never longer than until the given moment."""

    def __init__(self, reads: int, writes: int) -> None:
        self.reads, self.writes, self.rest = reads, writes, b""

    def hears(self, until: float | None = None) -> str | None:
        """The next line, also a last one that has no end. None if the time is over or nobody is there any more."""
        while b"\n" not in self.rest:
            if not _ready(self.reads, select.POLLIN, until):
                return None
            if not (more := os.read(self.reads, 1 << 16)):
                last, self.rest = self.rest, b""
                return last.decode(errors="replace") if last else None
            self.rest += more
        line, _, self.rest = self.rest.partition(b"\n")
        return line.decode(errors="replace")

    def says(self, text: str, until: float | None = None) -> None:
        """Raises OSError if nobody takes it by then."""
        data = f"{text}\n".encode()
        os.set_blocking(self.writes, False)
        while data:
            if not _ready(self.writes, select.POLLOUT, until):
                raise TimeoutError
            with suppress(BlockingIOError):
                data = data[os.write(self.writes, data) :]


def _ready(fd: int, what: int, until: float | None) -> bool:
    # Not `select`, which can't look at a number above 1,024, and the one program for all hooks has many open.
    looks = select.poll()
    looks.register(fd, what)
    return bool(looks.poll(None if until is None else max(0, until - time.monotonic()) * 1000))  # fmt: skip


def ask(config: paths.HarnessPaths, place: str, what: Row, most: float) -> Row:
    """The answer of that machine, which now counts as taken. Raises `handed.No` or `handed.Unknown`, and then nothing was given."""
    from harness_core import handed, machines

    until = time.monotonic() + most
    if (row := machines.load(config).get(place)) is None:
        raise handed.No("handed_no_machine", f"No machine is called {place} in host.toml.")  # fmt: skip
    reach = machines.reach(row)
    try:
        return _asks(machines.kept(reach, most), place, what, until)
    except handed.Unknown as no:
        # The open connection belongs to all on this machine, and ends with the command of whoever opened it. Nothing was taken yet.
        if no.code != _BROKE_OFF:
            raise
    return _asks(reach, place, what, until)


def _asks(reach: Machine, place: str, what: Row, until: float) -> Row:
    from harness_core import handed

    late = handed.Unknown("handed_no_answer", f"{place} did not answer in time.")
    if time.monotonic() >= until:
        raise late
    asked = subprocess.Popen(
        [*reach.reach, reach.shell or handed.THERE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert asked.stdin and asked.stdout
    taken = False

    def gone() -> handed.Unknown:
        """Too late, or the other program has ended before: nobody would find the reason in "no answer"."""
        if time.monotonic() >= until:
            return late
        with suppress(subprocess.TimeoutExpired):
            asked.wait(0.5)
        code = _BROKE_OFF if asked.returncode == 255 else "handed_not_there"
        return handed.Unknown(code, f"{place} ended without an answer ({asked.returncode}).")  # fmt: skip

    try:
        line = Line(asked.stdout.fileno(), asked.stdin.fileno())
        line.says((f"{handed.THERE}\n" if reach.shell else "") + json.dumps(what), until)  # fmt: skip
        # Whatever the machine says at a sign-in comes before it.
        while (said := line.hears(until)) != _HERE:
            if said is None:
                raise gone()
        line.says(repr(until - time.monotonic()), until)
        answer = cast(Row, json.loads(line.hears(until) or "{}"))
        if not answer or time.monotonic() >= until:
            raise gone()
        if not answer.get("ok"):
            raise handed.Unknown(str(answer.get("code")), f"{place}: {answer.get('said')}")  # fmt: skip
        line.says(_TAKEN, until)
        taken = True
    except OSError, ValueError:
        raise gone() from None
    finally:
        if not taken:
            asked.kill()
        for end in (asked.stdin, asked.stdout):
            with suppress(OSError):
                end.close()
        # The last word still has to go over, and nobody waits for that.
        threading.Thread(target=_ends, args=(asked,), daemon=True).start()
    return answer


def _ends(asked: subprocess.Popen[bytes]) -> None:
    try:
        asked.wait(3 * _LONGER_S)
    except subprocess.TimeoutExpired:
        asked.kill()
        asked.wait()


def answer(state: Path, what: Row, line: Line) -> None:
    """The other side of `ask`."""
    from harness_core import packet

    began = time.monotonic()
    line.says(_HERE, began + _LONGER_S)
    left = float(line.hears(began + _LONGER_S) or 0)
    if left <= 0:
        return
    until = began + left
    said, taken = {"anew": packet.asked, "found": packet.found}[what["do"]](state, what, until)  # fmt: skip
    line.says(json.dumps(said), until + _LONGER_S)
    # Also if there is nothing to do then: whoever finds nobody there any more takes it for no answer.
    if line.hears(until + _LONGER_S) == _TAKEN and taken:
        taken()
