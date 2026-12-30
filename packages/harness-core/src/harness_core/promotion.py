import math
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

QUIET: Final = 15 * 60
PREDICTIONS: Final = 5
type Version = tuple[str, ...]


@dataclass(frozen=True)
class Release:
    name: str
    commits: Version
    artifacts: Version

    def whole(self) -> bool:
        return (
            bool(self.name.strip() and self.commits)
            and len(self.commits) == len(self.artifacts)
            and all(re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", x) for x in self.commits)
            and all(re.fullmatch("[a-f0-9]{64}", x) for x in self.artifacts)
        )


@dataclass(frozen=True)
class Visit:
    id: str
    release: Release
    checked: bool = False
    put: bool = False
    seen: bool = False
    ways_at: float = 0
    healthy: bool = False


def may_send(visit: Visit, requested: str, observed: Release | None, now: float, *, observed_visit: str, approved: bool, held: bool) -> bool:
    return (
        bool(requested)
        and requested == visit.id == observed_visit
        and visit.release.whole()
        and visit.release == observed
        and visit.checked is True
        and visit.put is True
        and visit.seen is True
        and visit.healthy is True
        and visit.ways_at > 0
        and math.isfinite(now)
        and now - visit.ways_at >= QUIET
        and approved is True
        and held is False
    )


def recover(wanted: Release, observed: Release | None, *, operation: str, observed_operation: str, complete: bool, failed: bool) -> str:
    if failed or not operation or not wanted.whole():
        return "stop"
    if observed is None or not complete:
        return "observe"
    return "watch" if operation == observed_operation and wanted == observed else "stop"


def rollback(history: Sequence[tuple[Release, bool, bool]], refused: Collection[str]) -> Release | None:
    for previous, proven, safe in history:
        if safe is not True:
            break
        if proven is True and previous.whole() and previous.name not in refused:
            return previous
    return None


def predictions(correct: Sequence[Version], release: Release, *, matched: bool) -> tuple[Version, ...]:
    counted = dict.fromkeys(correct)
    if matched and release.whole():
        counted[release.commits] = None
    else:
        counted.pop(release.commits, None)
    return tuple(counted)


def automatic(correct: Sequence[Version], *, authorized: bool) -> bool:
    return authorized is True and len(set(correct)) >= PREDICTIONS
