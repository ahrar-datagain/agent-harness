"""Decide whether an agent's shell command risks a shared checkout."""

import sys

# The pinned POSIX launcher adds the parent only to find this package.
# Relative imports now use __path__. Drop the parent before loading dependencies.
if (
    __name__ == "guard"
    and sys.flags.isolated
    and sys.flags.no_site
    and len(sys.argv) > 1
):
    # Use the exact entry added by the launcher, including links or trailing slashes.
    sys.path[:] = [entry for entry in sys.path if entry != sys.argv[1]]

from .decision import Refusal as Refusal
from .decision import decide as decide
