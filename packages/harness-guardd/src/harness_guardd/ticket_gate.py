"""Answers an entry that is still there from the guard that asked for a ticket before each edit, or from the one of the old Team
(`team_gate`). It stops nothing and says nothing.

Settings outlive a version. An entry in them starts this module by its name, and prints a refusal if that doesn't end with 0. So
the name stays. A person takes the entry out."""

import sys


def answer() -> None:
    # Whoever asks writes all of it, and would complain about a reader that has gone.
    sys.stdin.buffer.read()
    if "antigravity" in sys.argv:
        print("{}")  # There an empty answer is none.


if __name__ == "__main__":
    answer()
