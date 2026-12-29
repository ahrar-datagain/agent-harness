"""The lines in which two texts differ.

Git compares them, outside of every repository and by no settings but those that stand here. It sees only what it is given, so
nothing can be shown that has not passed the gate (`copies._Store.look`). Many texts are compared by one process."""

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Final, Self

from harness_core import files
from harness_core.copies_pieces import failed
from harness_core.leak.repository import GIT_S

_NOW: Final = ".now"
_MANY: Final = 2_000
MUCH: Final = 16_000_000
"""So many texts and bytes wait at most until they are compared, because the answer is in memory at once."""

_HOW: Final = (
    *(
        "git",
        "-c",
        "core.attributesFile=/dev/null",
        "diff",
        "--no-index",
        "--no-prefix",
    ),
    *("--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--text", "-p"),
    *("--diff-algorithm=myers", "-U3", "--inter-hunk-context=0", "a", "b"),
)
_ONE: Final = re.compile(rb"^diff --git [ab]/(\d+) [ab]/\d+\n", re.M)


def clear(root: Path) -> None:
    """Take away what waits, also what a run left that was cut off."""
    shutil.rmtree(root / _NOW, ignore_errors=True)


class Comparison:
    """Pairs of texts that wait to be compared, in a folder of the copy that goes away afterwards."""

    def __init__(self, root: Path) -> None:
        self.root, self.at = root, root / _NOW
        self.many = self.size = self.differ = 0

    def __enter__(self) -> Self:
        self._empty()
        return self

    def __exit__(self, *_: object) -> None:
        clear(self.root)

    def _empty(self) -> None:
        clear(self.root)
        for side in "ab":
            files.ensure_private_dir(self.at / side, base=self.root)
        self.many = self.size = self.differ = 0

    def add(self, before: bytes, now: bytes) -> int:
        """The number under which `lines` has the answer."""
        self.many += 1
        self.size += len(before) + len(now)
        self.differ += before != now
        for side, data in (("a", before), ("b", now)):
            if data:
                (self.at / side / str(self.many)).write_bytes(data)
        return self.many

    @property
    def full(self) -> bool:
        return self.many >= _MANY or self.size >= MUCH

    def lines(self) -> dict[int, str]:
        """What changed in each pair that waits, without the lines in which Git names the files. Then nothing waits any more.
        Every line of a file has a sign before it, so none of them can look like the head of the next pair. Git ends with 1 if
        there is a difference, but also if something went wrong. So the pairs are counted."""
        raw, differ = self._ask() if self.many else b"", self.differ
        self._empty()
        _, *parts = _ONE.split(raw)
        found: dict[int, str] = {}
        for number, said in zip(parts[::2], parts[1::2], strict=True):
            _, begins, hunks = said.partition(b"\n@@ ")
            found[int(number)] = (begins[1:] + hunks).decode(errors="replace")
        if len(found) != differ:
            raise failed("eof")
        return found

    def _ask(self) -> bytes:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        env |= {"GIT_ATTR_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(self.root)}
        try:
            done = subprocess.run(
                _HOW,
                cwd=self.at,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=GIT_S,
            )
        except subprocess.TimeoutExpired:
            raise failed("timeout") from None
        if done.returncode not in (0, 1):
            raise failed("code")
        return done.stdout
