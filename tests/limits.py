"""How much of this repository may be tests. The owner has said it on 25 December 2026: at most 100 files, for good.

Whoever needs a new one takes an old one out, or writes the case into a file that is there. Every file in a folder `tests`
counts, helpers too, and so does whatever is called like a test elsewhere. `conftest.py` asks this before each run, and the
check of a version asks it as a step of its own (`tests/check_release_step.py limits`)."""

import os
from pathlib import Path
from typing import Final

MOST_FILES: Final = 100
MOST_LINES: Final = 1000
# All tests together, one after the other. The check of a version runs them with this as its limit.
MOST_MINUTES: Final = 10

_NO_CODE: Final = ("py.typed", "pyproject.toml")


def _is_one(path: Path) -> bool:
    name = path.name
    called = name.startswith("test_") and path.suffix == ".py"
    called = called or name == "conftest.py" or name.endswith("_test.py")
    called = called or any(f".{kind}." in name for kind in ("test", "spec"))
    return called or bool({"tests", "evals"}.intersection(path.parts[:-1]))


def files(root: Path) -> list[Path]:
    found = list[Path]()
    for at, folders, names in os.walk(root):
        folders[:] = [
            one
            for one in folders
            if not one.startswith(".") and one not in ("node_modules", "__pycache__")
        ]
        here = Path(at).relative_to(root)
        found += [here / one for one in names if one not in _NO_CODE]
    return sorted(one for one in found if _is_one(one))


def wrong(root: Path) -> list[str]:
    """What is too much, in words. Empty if all is well."""
    there = files(root)
    said = list[str]()
    if len(there) > MOST_FILES:
        said.append(
            f"{len(there)} test files, and at most {MOST_FILES} may be there. Write the case into a file that is there, or"
            " take another one out. Only the owner raises this number."
        )
    for one in there:
        lines = (root / one).read_bytes().count(b"\n")
        if lines > MOST_LINES:
            said.append(
                f"{one.as_posix()} has {lines} lines, and at most {MOST_LINES} are allowed. Take out what matters least."
            )
    return said
