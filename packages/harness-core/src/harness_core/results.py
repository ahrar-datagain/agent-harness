"""Whether a test run can be believed: every test that was found has exactly one result."""

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast

from harness_core import files, tools
from harness_core.errors import HarnessError
from harness_core.run_service import OUTCOME, USAGE, Outcome, exactly

ENDS = ("passed", "skipped", "failed")
PREPARED: Final = {"argv": [""], "exit_code": (0, None), "ran_s": 0.0}
_KNOWN = ("with", "found", "not collected", *ENDS, "took", "over")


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
    runtimes = {program: sorted(those) for program, those in versions.items()}
    if not _told(runtimes):
        # It is said before anything else. So somebody else has written this, or a part of it is gone.
        wrong.append(("no versions told", ""))
    return {
        "tests": len(found),
        **{end: sum(row[0] == end for row in results) for end in ENDS},
        "names": _digest(sorted(found)),
        "collected_names": sorted(found),
        "results": _digest(results),
        "not_passed": [name for end, name in results if end == "failed"],
        "skipped_names": [name for end, name in results if end == "skipped"],
        "runtimes": runtimes,
        "seconds": _seconds(rows),
        "wrong": sorted(wrong),
    }


def took(value: object) -> float:
    """Seconds, or a ValueError."""
    if type(value) is int or type(value) is float or type(value) is str:
        with suppress(OverflowError):
            if 0 <= (seconds := float(value)) < math.inf:
                return seconds
    raise ValueError


def timed(name: str) -> str:
    """How a test is called where only its time counts. Its name can hold values, and those stay where it ran."""
    return hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _seconds(rows: Sequence[Sequence[str]]) -> dict[str, float]:
    """How long each test that passed took. A skipped one says nothing about the next time, and a failed one may have hung."""
    passed = {name for said, name in rows if said == "passed"}
    found: dict[str, float] = {}
    for said, text in rows:
        seconds, _, name = text.partition(" ")
        if said == "took" and name in passed:
            with suppress(ValueError):
                found[name] = took(seconds)
    return found


def _told(runtimes: dict[str, list[str]]) -> bool:
    """Whether the version of python is there, and each other one, or a word why there is none."""
    known = tools.VERSION.fullmatch
    pythons, every = runtimes.get("python", []), [*runtimes.values()]
    return (
        bool(pythons)
        and all(map(known, pythons))
        and all(
            those and all(known(one) or one in ("none", "unknown") for one in those)
            for those in every
        )
    )


def ready(rows: Any, done: Outcome) -> bool:
    """Whether these can be the preparations of a run that ended like this.

    The first that does not succeed is the last. And a command that has an exit code began, so all of them had gone well.
    """
    if not exactly(rows, [PREPARED]):
        return False
    good = rows if done.exit_code is not None else rows[:-1]
    times = all(0 <= row["ran_s"] < math.inf for row in rows)
    return times and all(row["exit_code"] == 0 for row in good)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


# --- a report of `harness run`, read again ---------------------------------------------------------------------------

_COUNTED: Final = {
    **dict.fromkeys(("tests", *ENDS), 0),
    **dict.fromkeys(("names", "results"), ""),
    **dict.fromkeys(("collected_names", "not_passed", "skipped_names"), [""]),
}


def read_report(path: Path) -> dict[str, Any]:
    """What `harness run --report` wrote, if it is whole and nothing in it contradicts the rest.

    It says how the run ended, and a bad end is a good report. Whether it is enough is for the caller: which commit it had
    to be, which tests, and what one that was skipped is worth.
    """
    try:
        data = files.read_bytes(path)
    except HarnessError:
        # Not a plain file of this user, so none that `harness run` has made.
        data = None
    if not data:
        raise _unreadable("missing" if data is None else "empty")
    try:
        row: object = json.loads(data)
    except ValueError, RecursionError:
        raise _unreadable("not_json") from None
    said = cast(dict[str, Any], row if type(row) is dict else {})
    schema = said.get("schema")
    if type(schema) is not int or schema != 1:
        raise _unreadable("unknown_schema")
    try:
        fits = _fits(said)
    except AttributeError, KeyError, TypeError, ValueError:
        fits = False
    if not fits:
        raise _unreadable("malformed")
    return said


def _unreadable(reason: str) -> HarnessError:
    return HarnessError("report_unreadable", detail={"reason": reason})


def _fits(row: dict[str, Any]) -> bool:
    """Whether all fields are there that this ending has, and agree. One that is not known here is let through."""
    for key in ("started_at", "finished_at"):
        if datetime.fromisoformat(row[key]).utcoffset() != timedelta(0):
            return False
    if row["outcome"] == "refused":
        return type(row["reason"]) is str
    # Older reports predate the service counters.
    end = Outcome.read(
        {key: row.get(key) if key in USAGE else row[key] for key in OUTCOME}
    )
    if row["proof"] not in ("tests", "exit_code"):
        return False
    # Results are counted only on a clean copy of a commit, on a machine that has a name.
    if row["proof"] == "tests" or "commit" in row or "machine" in row:
        sent = re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", row["commit"])
        if not sent or type(row["machine"]) is not str or not row["machine"]:
            return False
    had, changed = row.get("tools", {}), row.get("changed", [])
    if not exactly([*had, *had.values()], [""]) or not ready(row.get("prepare", []), end):  # fmt: skip
        return False
    if not all(tools.fits(*one) for one in had.items()) or not exactly(changed, [["", ""]]):  # fmt: skip
        return False
    if row["proof"] == "exit_code" or end.outcome != "finished":
        return True
    # It passes for tests that were counted. So the counts are looked at like those of the run itself.
    seen = row["tests"]
    counts = [seen[key] for key in ENDS]
    names, others = seen["collected_names"], seen["not_passed"] + seen["skipped_names"]
    ends = [["failed", name] for name in seen["not_passed"]]
    ends += [["skipped", name] for name in seen["skipped_names"]]
    ends += [["passed", name] for name in {*names} - {*others}]
    ran_with = seen["runtimes"]
    return (
        exactly({key: seen[key] for key in _COUNTED}, _COUNTED)
        and seen["wrong"] == []
        and exactly([*ran_with.values()], [[""]])
        and _told(ran_with)
        and all(those == sorted({*those}) for those in ran_with.values())
        and names == sorted({*names})
        and seen["names"] == _digest(names)
        and seen["tests"] == sum(counts) == len(names) > 0
        # Each of the others once, and one of those found. So what is left has passed.
        and len({*names} & {*others}) == len(others)
        and len(seen["not_passed"]) == seen["failed"]
        and len(seen["skipped_names"]) == seen["skipped"]
        and all(
            seen[key] == sorted(seen[key]) for key in ("not_passed", "skipped_names")
        )
        and seen["results"] == _digest(sorted(ends))
        # With a file of the commit changed it would be `incomplete`.
        and all(side == "only in the folder" for side, _ in row["changed"])
        and end.looked
        and not (seen["failed"] and not end.exit_code)
    )
