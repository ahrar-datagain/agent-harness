"""One history of steps in two files, and what each of them proves.

A step is one line. Its checksum covers its own words and the checksum before it, so a
file proves itself up to the first line that is wrong, and two files with the same last
checksum are the same history. What a step means is not known here (`line_versions`).
"""

import hashlib
import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, paths
from harness_core.errors import HarnessError

type Step = dict[str, Any]

_NAME: Final = "model-versions.jsonl"
_FIELDS: Final[Mapping[str, tuple[type, ...]]] = {
    "id": (str,),
    "at": (int, float),
    "instance": (str,),
    "line": (str,),
    "step": (str,),
    "model": (str,),
    "before": (str, type(None)),
    "by": (str,),
    "reason": (str,),
    "facts": (dict,),
}


class File(NamedTuple):
    path: Path
    steps: list[Step] = []  # what it proves
    problem: str = ""  # missing, damaged or closed
    # What can be read after the first wrong line. It proves nothing.
    loose: list[Step] = []


def places() -> tuple[Path, Path]:
    """Two folders that the harness has anyway, and that nobody puts back together."""
    config = paths.resolve()
    return config.data / _NAME, config.state / _NAME


def lock() -> Path:
    """One for both files, so two sessions never write different steps at once."""
    return places()[0].with_suffix(".lock")


def words(step: Step) -> str:
    """What a step says, without its place in the history."""
    said = {name: value for name, value in step.items() if name not in ("id", "n")}
    return json.dumps(said, sort_keys=True)


def sealed(steps: Sequence[Step], step: Step) -> Step:
    """The step as it stands after these: with its number, and with its checksum."""
    last = steps[-1]["id"] if steps else ""
    seal = hashlib.sha256((last + words(step)).encode()).hexdigest()[:16]
    return {**step, "id": seal, "n": len(steps) + 1}


def _parsed(line: bytes) -> Step | None:
    try:
        step: object = json.loads(line)
    except ValueError, RecursionError:
        return None
    if not isinstance(step, dict):
        return None
    step = cast(Step, step)
    if not all(n in step and type(step[n]) in kinds for n, kinds in _FIELDS.items()):
        return None
    return step if math.isfinite(step["at"]) else None


def _proven(path: Path, data: bytes) -> File:
    """An empty file is not whole either."""
    steps: list[Step] = []
    loose: list[Step] = []
    whole = True
    for line in data.splitlines():
        step = _parsed(line)
        proven = sealed(steps, step) if whole and step else None
        if step and proven and proven["id"] == step["id"]:
            steps.append(proven)
            continue
        whole = False
        if step:
            loose.append(step)
    return File(path, steps, "" if whole and steps else "damaged", loose)


def _content(path: Path) -> bytes | str:
    """What is in a file, or why nobody can tell. It can be closed for a moment only."""
    for left in (2, 1, 0):
        try:
            data = files.read_bytes(path)
            return "missing" if data is None else data
        except HarnessError:
            time.sleep(0.02 if left else 0)
    return "closed"


def read() -> list[File]:
    found: dict[bytes, File] = {}
    both: list[File] = []
    for path in places():
        data = _content(path)
        if isinstance(data, str):
            both.append(File(path, problem=data))
            continue
        # As a rule both are the same, and then one of them is worked through.
        file = found.setdefault(data, found.get(data) or _proven(path, data))
        both.append(file._replace(path=path))
    return both


def common(both: Sequence[File]) -> tuple[list[Step], bool]:
    """The longest history that the files prove, and whether they go apart after it."""
    one, two = (file.steps for file in both)
    pairs = enumerate(zip(one, two, strict=False))
    n = next((i for i, (a, b) in pairs if a["id"] != b["id"]), min(len(one), len(two)))
    apart = len(one) > n < len(two)
    return (one[:n], True) if apart else (max(one, two, key=len), False)


def write(path: Path, steps: Iterable[Step]) -> None:
    lines = (json.dumps({k: v for k, v in s.items() if k != "n"}) for s in steps)
    files.atomic_write(path, "".join(line + "\n" for line in lines).encode())


def keep(path: Path, stamp: str) -> str:
    """Put a copy of a file aside, so that nothing in it is lost, and name it."""
    aside = f"{path.name}.kept-{stamp}"
    files.atomic_write(path.with_name(aside), files.read_bytes(path) or b"")
    return aside
