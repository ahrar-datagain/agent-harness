"""Which Git the harness needs, and what to say where a machine has an older one.

This is the place of the number, and a test holds every page to it. `harness doctor` looks at it beforehand. Everybody else
asks only after Git has failed: most of the harness works with an older one, so nothing is refused
for its version alone. After a failure an old Git is the first thing to look at, and never shown
to be the reason. So whoever says it also says what else it can be.
"""

import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from harness_core.leak.repository import offline

# The smallest version with which everything works. What needs the newest ones:
#   2.54  a check of commits that is set up in Git's configuration, and `git hook list -z`
#   2.51  %(objectmode) of `git cat-file`: which files a proof stands for
#   2.45  trees in place of commits for `git merge-tree`: what a close compares
NEEDED = "2.54.0"
# The README and the prompt that sets a machine up name the same commands. A test compares them.
ON_MACOS = "brew install git"
ON_UBUNTU = (
    "sudo add-apt-repository -y ppa:git-core/ppa",
    "sudo apt update",
    "sudo apt install -y git",
)
ELSEWHERE = "https://git-scm.com/install/linux"
_VERSION = re.compile(r"git version (\d+(?:\.\d+)+(?:[.-]rc\d+)?)")


def here() -> str:
    """The version of the Git that a command finds here, or nothing where it does not say one."""
    if not (program := shutil.which("git")):
        return ""
    try:
        file = Path(program).stat()
    except OSError:
        return ""
    return _of(program, (file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns))


@lru_cache(maxsize=8)
def _of(program: str, file: tuple[int, ...]) -> str:
    """Asked once, however many rows failed. Another Git in the same place is another file."""
    try:
        done = subprocess.run(
            ["git", "--version"],
            executable=program,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            env=offline(None),
            timeout=10,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return ""
    found = _VERSION.match(done.stdout)
    return found[1] if found and not done.returncode else ""


def _order(version: str) -> tuple[list[int], bool]:
    """2.54 is 2.54.0. A release candidate of it comes before it."""
    numbers, _, candidate = re.sub("[.-]rc", " ", version).partition(" ")
    parts = [int(n) for n in numbers.split(".")]
    return parts + [0] * (3 - len(parts)), not candidate


def how_to_get() -> str:
    if sys.platform == "darwin":
        return f"Run `{ON_MACOS}`, and make sure that your shell finds the new one."
    return (
        f"On Ubuntu or WSL run `{' && '.join(ON_UBUNTU)}`, elsewhere see {ELSEWHERE}."
    )


def older() -> str:
    """Which Git is here and which one is needed, where it is older. Nothing where it is not."""
    version = here()
    if not version or _order(version) >= _order(NEEDED):
        return ""
    return f"This machine has Git {version}. The harness needs Git {NEEDED} or newer."


def too_old() -> str:
    """The same with the way to a newer one."""
    return f"{old} {how_to_get()}" if (old := older()) else ""


def or_else(way: str) -> str:
    """What to do after Git has failed: with an old one first that, and then `way`."""
    old = too_old()
    return f"{old} If that is not the reason: {way}" if old else way
