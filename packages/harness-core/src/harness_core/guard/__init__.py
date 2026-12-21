"""Decide whether an agent's shell command risks a shared checkout."""

import sys

# The pinned POSIX launcher adds the parent only to find this package.
# Relative imports now use __path__. Drop the parent before loading dependencies.
if __name__ == "guard" and sys.flags.isolated and sys.flags.no_site:
    sys.path.remove(__file__.rsplit("/", 2)[0])

from .decision import Refusal as Refusal
from .decision import decide as decide
