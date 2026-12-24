"""Which Git the harness needs, and what to say where a machine has an older one.

This is the only place with the number. `harness doctor` looks at it beforehand. Everybody else
asks only after Git has failed: most of the harness works with an older one, so nothing is refused
for its version alone.
"""

import re
import subprocess
import sys

from harness_core.leak.repository import offline

# The smallest version with which everything works. What needs the newest ones:
#   2.54  a check of commits that is set up in Git's configuration, and `git hook list -z`
#   2.51  %(objectmode) of `git cat-file`: which files a proof stands for
#   2.45  trees in place of commits for `git merge-tree`: what a close compares
NEEDED = "2.54.0"
TOO_OLD = "git_too_old"
_VERSION = re.compile(r"git version (\d+(?:\.\d+)+)")


def here() -> str:
    """The version of the Git that a command finds here, or nothing where it does not say one."""
    try:
        said = subprocess.run(
            ["git", "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            env=offline(None),
            timeout=10,
            check=False,
        ).stdout
    except OSError, subprocess.SubprocessError:
        return ""
    found = _VERSION.match(said)
    return found[1] if found else ""


def _older(version: str) -> bool:
    have, need = ([int(n) for n in v.split(".")] for v in (version, NEEDED))
    return have + [0] * (len(need) - len(have)) < need


def how_to_get() -> str:
    if sys.platform == "darwin":
        return "Run brew install git, and make sure that your shell finds the new one."
    return (
        "On Ubuntu, sudo add-apt-repository ppa:git-core/ppa and then sudo apt install git"
        " bring it. For others see https://git-scm.com/install/linux."
    )


def too_old() -> str:
    """What to say where this Git is older than needed. Nothing where it is not, or does not say."""
    version = here()
    if not version or not _older(version):
        return ""
    return (
        f"This machine has Git {version}. The harness needs Git {NEEDED} or newer."
        f" {how_to_get()}"
    )
