"""Answers an entry that is still there from the guard for Git commands, which is gone. It stops nothing and says nothing.

Settings outlive a version, and an entry in them names this file and `run`. A person takes it out."""

import sys


def run() -> None:
    # Whoever asks writes all of it, and would complain about a reader that has gone.
    sys.stdin.buffer.read()
