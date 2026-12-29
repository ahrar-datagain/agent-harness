"""The program that keeps the tickets in step with the work, on the one machine that writes them.

It waits for what people do at the screen of Colophon and hands it on in the same moment, and every minute it looks whether something
has happened that belongs on a ticket. It ends by itself when the harness was exchanged, and after an hour. What it had begun lies on the
disk, and the next one goes on from there. systemd starts it, and where there is none the regular look of the machine."""

import contextlib
import json
import os
import queue
import signal
import sqlite3
import subprocess
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Final

from harness_core import (
    colophon_stays,
    desk,
    files,
    migration_view,
    neighbours_meet,
    paths,
    threads,
    ticket_back,
    ticket_writer,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import Row
from harness_core.stays import exchanged, rests
from harness_core.user_timer import Stays

LIFE_S: Final = 3600
"""A start takes some seconds of a processor. What it has found out lies on the disk."""
HANGS_S: Final = 720
"""If one turn takes longer than that, it is ended."""
LOOKS_S: Final = 60
"""So often at most it reads what all machines have told. That takes a second of one processor."""
ELSEWHERE_S: Final = 300
"""So long it rests on a machine that isn't the one that writes."""
AGAIN_S: Final = 20
SERVICE: Final = Stays(
    unit="harness-tickets.service",
    mark="# Written by the installation of the harness. A change here is overwritten.",
    about="what happens stands on its ticket, and what people write there arrives",
    command="tickets stay",
    memory="1G",
    not_ours="tickets_unit_foreign",
    not_installed="tickets_not_installed",
    still_on="tickets_service_on",
)


class Feed:
    """What Colophon tells, page by page. Its own program waits there and asks again by itself."""

    def __init__(self) -> None:
        self.pages: queue.Queue[Row | None] = queue.Queue()
        self.program: subprocess.Popen[str] | None = None
        self.rests = 0.0
        self.why = ""

    def runs(self, cursor: str) -> None:
        if self.program or time.monotonic() < self.rests:
            return
        self.program, self.why = ticket_back.follow(cursor), ""
        threading.Thread(target=self._reads, args=(self.program,), daemon=True).start()

    def _reads(self, program: subprocess.Popen[str]) -> None:
        for line in program.stdout or ():
            with contextlib.suppress(ValueError):
                self.pages.put(json.loads(line))
        self.why = (program.stderr.read() if program.stderr else "")[-400:]
        program.wait()
        self.pages.put(None)

    def waits(self, seconds: float) -> list[Row]:
        """The pages that have come, after so long at most. It is empty as well if the program has ended."""
        found: list[Row] = []
        with contextlib.suppress(queue.Empty):
            page = self.pages.get(timeout=seconds)
            while True:
                if page is None:
                    self.program, self.rests = None, time.monotonic() + AGAIN_S
                else:
                    found.append(page)
                page = self.pages.get_nowait()
        return found

    def lost(self) -> bool:
        """Whether Colophon doesn't know any more where this reader was. Then it begins with what comes now."""
        return "cursor" in self.why.lower()

    def ends(self) -> None:
        if program := self.program:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(program.pid, signal.SIGKILL)
            program.wait(timeout=5)


@contextlib.contextmanager
def _alone(config: paths.HarnessPaths, waits: float) -> Generator[None]:
    at = ticket_writer.store(config.state).with_name("stays.lock")
    files.ensure_private_dir(at.parent, base=config.state)
    with files.exclusive_lock(at, timeout_s=waits):
        yield


def stay(waits: float = 0) -> None:
    """Of several only one does it. Whoever is started by systemd waits for the one before."""
    neighbours_meet.quietly(int(waits + HANGS_S))
    config = paths.resolve()
    ticket_writer.prepares(config)
    try:
        with _alone(config, waits):
            _stays(config)
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise


def _stays(config: paths.HarnessPaths) -> None:
    began, last = time.monotonic(), 0.0
    if not ticket_writer.writes(config.state, desk.world(config.state, threads.machine())):  # fmt: skip
        rests(ELSEWHERE_S)
        return
    from harness_core import change_follow

    feed, held = Feed(), list[Row]()
    try:
        with colophon_stays.staying():
            while time.monotonic() - began < LIFE_S and not exchanged():
                signal.alarm(HANGS_S)
                if not feed.program:
                    with contextlib.suppress(HarnessError, OSError):
                        feed.runs(ticket_writer.cursor(config.state, anew=feed.lost()))
                held += (new := feed.waits(5))
                person = any(map(ticket_back.by_a_person, new))
                if not person and time.monotonic() - last < LOOKS_S:
                    continue
                last = 0.0 if person else time.monotonic()
                if not person:
                    change_follow.before_tickets(config, time.time())
                with contextlib.suppress(*ticket_writer.BROKEN):
                    ticket_writer.bring(config, time.time(), pages=held)
    finally:
        feed.ends()


def look(state: Path, world: desk.World, now: float) -> None:
    """Start it if nobody else has. Where systemd keeps it on, it is there already. A look that is still writing here notes by
    itself whose turn it is."""
    if not ticket_writer.writes(state, world):
        store = ticket_writer.store(state)
        if store.exists():
            with contextlib.suppress(HarnessError, sqlite3.Error), files.exclusive_lock(store.with_suffix(".lock"), timeout_s=0):  # fmt: skip
                ticket_writer.turn(state, world, now)
        return
    with contextlib.suppress(HarnessError), _alone(paths.resolve(), 0):
        migration_view.away("from harness_core.ticket_stays import stay; stay(20)")
