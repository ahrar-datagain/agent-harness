"""Which half a thread or a piece of work is in, while a part of the harness is on for every second one only."""

from __future__ import annotations

import hashlib


def with_it(part: str, key: str) -> bool:
    """Whether this thread or piece gets the part. ``key`` is its ID, so the answer is the same on every machine and for as
    long as it lives. Each part divides anew: else the threads with one part would be those with every other one too, and
    nobody could say which of them has helped."""
    return hashlib.sha256(f"{part}\n{key}".encode()).digest()[0] % 2 == 0
