"""One optional SQLite read allowance per invocation, never a ledger limit.

Charge equally expensive reads equally. In paired warm reads, evaluating
passes took 70 ns per VM step and decoding repeated references took 77 ns
per byte after subtracting the one-pin control. Round 1.10 to one step per
byte. At 1,000 live passes we measured ~906k combined units, at 1,500 ~1.36M.

Sampled work can cross the allowance by one interval plus one fetched row.
SQLite can also leave a tail shorter than an interval per statement unsampled.
This measures work, not wall time or memory allocated inside a single opcode.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

DEFAULT_LIMIT = 1_200_000
_QUANTUM = 100


class Deferred(Exception):
    """The automatic read stopped. Discard its entire result."""


@dataclass(slots=True)
class Budget:
    limit: int
    counting: bool = False
    steps: int = 0
    fetched_bytes: int = 0

    @property
    def used(self) -> int:
        return self.steps + self.fetched_bytes

    @property
    def exhausted(self) -> bool:
        return not self.counting and self.used > self.limit

    def check(self) -> None:
        if self.exhausted:
            raise Deferred()

    def charge(self, size: int) -> None:
        self.fetched_bytes += size
        self.check()


_active: ContextVar[Budget | None] = ContextVar("automatic_read", default=None)


def current() -> Budget | None:
    return _active.get()


@contextmanager
def scope(limit: int, *, counting: bool = False) -> Generator[Budget]:
    if type(limit) is not int or limit <= 0:
        raise ValueError("Expected a positive SQLite work allowance")
    budget = Budget(limit, counting)
    token = _active.set(budget)
    try:
        yield budget
        budget.check()
    finally:
        _active.reset(token)


@contextmanager
def watch(db: sqlite3.Connection, *, blobs: bool = False) -> Generator[None]:
    """Meter a fresh read connection. Leave explicit reads completely alone."""
    budget = current()
    if budget is None:
        yield
        return
    budget.check()
    interval = min(_QUANTUM, budget.limit)
    text = db.text_factory
    row = db.row_factory

    def progress() -> int:
        budget.steps += interval
        return int(budget.exhausted)

    def decode(raw: bytes) -> Any:
        # text_factory also runs on cursors that explicitly set row_factory=None.
        budget.charge(len(raw))
        return raw.decode() if text is str else text(raw)

    def binary(cursor: sqlite3.Cursor, values: tuple[Any, ...]) -> Any:
        budget.charge(sum(len(x) for x in values if isinstance(x, bytes)))
        return row(cursor, values) if row is not None else values

    db.set_progress_handler(progress, interval)
    try:
        db.text_factory = decode
        if blobs:
            db.row_factory = binary
        yield
        budget.check()
    except sqlite3.Error as exc:
        # An unrelated interrupt is still a real read failure. Translate our
        # own stop here, before a caller can classify it as unavailable data.
        if (
            budget.exhausted
            and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
        ):
            raise Deferred() from None
        raise
    finally:
        db.set_progress_handler(None, 0)
        db.text_factory = text
        db.row_factory = row
        if budget.exhausted and db.in_transaction:
            db.execute("ROLLBACK")
