"""Receiver-owned names and words for individually decided stages."""

import re
import unicodedata
from dataclasses import dataclass, replace
from typing import Literal
from zoneinfo import ZoneInfo

from harness_core import clock
from harness_core import decisions as d
from harness_core.decisions.model import Count, Fact
from harness_core.errors import HarnessError

type Pairs = tuple[tuple[str, str], ...]


@dataclass(frozen=True, kw_only=True)
class DisplayNames:
    targets: Pairs
    revisions: Pairs
    environments: Pairs
    owners: Pairs = ()


class InvalidName(ValueError):
    """An incomplete or ambiguous display inventory."""


def _index(names: Pairs) -> dict[str, str]:
    if type(names) is not tuple:
        raise InvalidName()
    result: dict[str, str] = {}
    seen: set[str] = set()
    for pair in names:
        if type(pair) is not tuple or len(pair) != 2:
            raise InvalidName()
        key, label = pair
        if (
            type(key) is not str
            or type(label) is not str
            or not re.fullmatch("[a-f0-9]{64}", key)
        ):
            raise InvalidName()
        normal = unicodedata.normalize("NFKC", label).casefold()
        identity = " ".join(normal.split())
        if (
            not identity
            or label.strip() != label
            or key in result
            or identity in seen
            or not any(c.isalnum() for c in normal)
            or any(
                unicodedata.category(c)[0] == "C" or c in "\u2028\u2029" for c in label
            )
            or not re.fullmatch(r"[\w +./()-]+", normal)
            or ". " in normal
            or normal.endswith(".")
        ):
            raise InvalidName()
        result[key] = label
        seen.add(identity)
    return result


@dataclass(frozen=True, kw_only=True)
class Tests(Fact):
    required: Count
    executed: Count
    passed: Count
    skipped: Count = 0
    expected_failures: Count = 0

    def validate(self) -> None:
        if not (
            0 < self.required
            and self.passed + self.expected_failures == self.executed <= self.required
        ):
            raise HarnessError("invalid_counts")


@dataclass(frozen=True, kw_only=True)
class Sweep:
    """One verified deadline per distinct open item and kept process."""

    items: tuple[str, ...]
    processes: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class Reading:
    target: str
    revision: str
    stage: d.Stage
    state: Literal[
        "current", "ended", "historical", "gap", "partial", "absent", "unproven"
    ]
    stamp: str | None = None
    authority: str | None = None
    tests: Tests | None = None
    sweep: Sweep | None = None
    environment: str | None = None
    owner: str | None = None


def _when(stamp: str, zone: ZoneInfo) -> str:
    # Like PublicationStamp.header, derive every component from the same
    # whole second, including the local calendar day across midnight.
    line = clock.format_line(clock.parse_utc_stamp(stamp) // 1_000_000_000, zone)
    _, time, abbreviation, date, *_ = line.split()
    return f"{date} at {time.removesuffix(':00')} {abbreviation}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _list(items: list[str]) -> str:
    return (
        " and ".join([", ".join(items[:-1]), items[-1]]) if len(items) > 1 else items[0]
    )


def _tests(counts: Tests) -> str:
    n, total, failures, skips = (
        counts.executed,
        counts.required,
        counts.expected_failures,
        counts.skipped,
    )
    if n < total:
        parts: list[str] = []
        if skips:
            parts.append(_plural(skips, "approved skip"))
        if failures:
            parts.append(_plural(failures, "expected failure"))
        exceptions = " with " + _list(parts) if parts else ""
        left = total - n
        return f"Ran {n} of {total} required checks{exceptions}. {_plural(left, 'required check')} {'remains' if left == 1 else 'remain'} unverified"
    if not failures and not skips and n > 1:
        return f"All {n} required tests passed"
    items = [_plural(counts.passed, "test") + " passed"]
    if failures:
        items.append(f"{failures} failed as expected")
    if skips:
        items.append(
            f"{skips} more {'was' if skips == 1 else 'were'} skipped with approval"
        )
    return _list(items)


def _sweep(sweep: Sweep, zone: ZoneInfo, artifact_has_open_work: bool) -> str:
    clauses: list[str] = []
    for dates, singular, plural in (
        (sweep.items, "known item stays open", "known items stay open, the first"),
        (sweep.processes, "process keeps running", "processes keep running, the first"),
    ):
        if dates:
            words = singular if len(dates) == 1 else plural
            clauses.append(f"{len(dates)} {words} until {_when(min(dates), zone)}")
    if clauses:
        return " and ".join(clauses)
    if artifact_has_open_work:
        return "One check found no open items or kept processes"
    return "Nothing left over"


_INCOMPLETE = ("absent", "gap", "unproven")
_ABSENT = {
    "written": "No written result",
    "checked": "No test result",
    "reviewed": "Not reviewed",
    "live": "Not checked live",
}
_UNKNOWN = {
    "written": "Written result",
    "checked": "Test result",
    "reviewed": "Review",
    "live": "Deployment",
}


def _words(
    r: Reading,
    environments: dict[str, str],
    owners: dict[str, str],
    zone: ZoneInfo,
    artifact_has_open_work: bool,
) -> str:
    if r.state in ("gap", "absent"):
        words = _ABSENT[r.stage]
        if r.owner:
            words += f". The {owners[r.owner]} owns the open item"
        return words
    if r.state == "unproven":
        return f"{_UNKNOWN[r.stage]} not proven"
    if r.stage == "checked":
        if r.tests is None:
            raise HarnessError("invalid_counts")
        words = _tests(r.tests)
    elif r.sweep is not None:
        words = _sweep(r.sweep, zone, artifact_has_open_work)
    elif r.stage == "live":
        words = f"Was running in {environments[r.environment or '']}"
    else:
        words = "Written" if r.stage == "written" else "Reviewed"
    if r.state in ("ended", "historical") or r.stage == "live":
        if r.stamp is None:
            raise HarnessError("clock_unavailable")
        words += f" on {_when(r.stamp, zone)}"
    if r.state == "ended":
        words += " under an assignment that has since ended. Not checked again since"
    elif r.state == "historical":
        words += ", not checked again since"
    if r.authority:
        words += (
            ". No production read grant"
            if r.authority == "read-no-grant"
            else ". Production read grant unverified"
        )
    return words


def _artifact_rows(rows: list[Reading]) -> list[Reading]:
    """Combine unit counts before wording can hide identical deadlines.

    Never mix a past observation with the present or a different date.
    """
    result: list[Reading] = []
    groups: dict[tuple[str, str | None], list[Sweep]] = {}
    for row in rows:
        if row.sweep is not None:
            key = (row.state, None if row.state == "current" else row.stamp)
            group = groups.setdefault(key, [])
            group.append(row.sweep)
            if len(group) > 1:
                continue
        result.append(row)
    for i, row in enumerate(result):
        if row.sweep is not None:
            group = groups[(row.state, None if row.state == "current" else row.stamp)]
            if len(group) > 1:
                result[i] = replace(
                    row,
                    sweep=Sweep(
                        items=tuple(t for unit in group for t in unit.items),
                        processes=tuple(t for unit in group for t in unit.processes),
                    ),
                )
    return result


def render(names: DisplayNames, readings: tuple[Reading, ...], zone: ZoneInfo) -> str:
    targets, revisions, environments, owners = map(
        _index, (names.targets, names.revisions, names.environments, names.owners)
    )
    groups: dict[str, dict[str, list[Reading]]] = {}
    for r in readings:
        groups.setdefault(r.target, {}).setdefault(r.revision, []).append(r)
    if not groups.keys() <= targets.keys():
        raise InvalidName()
    lines: list[str] = []
    try:
        for target, label in targets.items():
            if target not in groups:
                continue
            segments: list[str] = []
            for revision, rows in groups[target].items():
                current: list[str] = []
                unknown: list[str] = []
                older: list[str] = []
                # A clean check can speak for the artifact only if every
                # check of that revision agrees, including dated ones.
                has_open_work = any(
                    r.state in _INCOMPLETE
                    or (r.sweep and (r.sweep.items or r.sweep.processes))
                    for r in rows
                )
                for r in _artifact_rows(rows):
                    part = _words(r, environments, owners, zone, has_open_work)
                    if r.state in _INCOMPLETE:
                        unknown.append(part)
                    elif r.state in ("ended", "historical"):
                        older.append(part)
                    else:
                        current.append(part)
                words = ". ".join(dict.fromkeys((*current, *unknown, *older))) + "."
                if segments:
                    segments.append(
                        f"At {revisions[revision]}, {words[:1].lower()}{words[1:]}"
                    )
                else:
                    segments.append(f"{label}, {revisions[revision]}. {words}")
            lines.append(" ".join(segments))
    except KeyError:
        raise InvalidName() from None
    return "\n".join(lines)
