"""Whether a test run can be believed: every test that was found has exactly one result."""

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from typing import Any

ENDS = ("passed", "skipped", "failed")
_KNOWN = ("with", "found", "not collected", *ENDS, "over")


def read(text: str) -> list[list[str]]:
    """What `harness_results` wrote: what is said of a test, and its name."""
    rows: list[list[str]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
            said, name = row
            if type(row) is not list or type(name) is not str or said not in _KNOWN:
                raise ValueError
        except ValueError, TypeError:
            # It was ended in the middle of a line, or somebody else has written into it. Then it is not whole.
            rows.append(["not readable", ""])
            break
        rows.append([said, name])
    return rows


def whole(rows: Sequence[Sequence[str]]) -> bool:
    """Whether pytest has come to its own end: said once, and nothing after it."""
    said = [row[0] for row in rows]
    return said[-1:] == ["over"] and said.count("over") == 1


def judge(rows: Sequence[Sequence[str]]) -> dict[str, Any]:
    """Whatever is in `wrong` means that the run proves nothing."""
    named = Counter(name for said, name in rows if said == "found")
    found = set(named)
    ends = Counter(name for said, name in rows if said in ENDS)
    wrong = [("not collected", name) for said, name in rows if said == "not collected"]
    # Two tests of one name could stand in for each other.
    wrong += [("found more than once", name) for name, n in named.items() if n > 1]
    wrong += [("no result", name) for name in found - ends.keys()]
    wrong += [("more than one result", name) for name, n in ends.items() if n > 1]
    wrong += [("result of an unknown test", name) for name in ends.keys() - found]
    if not found:
        wrong.append(("no test found", ""))
    if not whole(rows):
        wrong.append(("broke off", ""))
    results = sorted([*row] for row in rows if row[0] in ENDS)
    # More than one version of a program, if the parts of a set have found different ones.
    versions: dict[str, set[str]] = {}
    for program, _, version in (
        name.partition(" ") for said, name in rows if said == "with"
    ):
        versions.setdefault(program, set()).add(version)
    return {
        "tests": len(found),
        **{end: sum(row[0] == end for row in results) for end in ENDS},
        "names": _digest(sorted(found)),
        "results": _digest(results),
        "not_passed": [name for end, name in results if end == "failed"],
        "skipped_names": [name for end, name in results if end == "skipped"],
        "runtimes": {program: sorted(those) for program, those in versions.items()},
        "wrong": sorted(wrong),
    }


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()
