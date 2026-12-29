import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from harness_core.leak.repository import offline

NEEDED = "2.54.0"
ON_MACOS = "brew install git"
ON_UBUNTU = (
    "sudo add-apt-repository -y ppa:git-core/ppa",
    "sudo apt update",
    "sudo apt install -y git",
)
ELSEWHERE = "https://git-scm.com/install/linux"
_VERSION = re.compile(r"git version (\d+(?:\.\d+)+(?:[.-]rc\d+)?)")


def here() -> str:
    if not (program := shutil.which("git")):
        return ""
    try:
        file = Path(program).stat()
    except OSError:
        return ""
    return _of(program, (file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns))


@lru_cache(maxsize=8)
def _of(program: str, file: tuple[int, ...]) -> str:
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
    version = here()
    if not version or _order(version) >= _order(NEEDED):
        return ""
    return f"This machine has Git {version}. The harness needs Git {NEEDED} or newer."


def too_old() -> str:
    return f"{old} {how_to_get()}" if (old := older()) else ""


def or_else(way: str) -> str:
    old = too_old()
    return f"{old} If that is not the reason: {way}" if old else way
