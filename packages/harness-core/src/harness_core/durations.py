"""How long each test of a repository took in earlier runs that were asked for here.

It decides how a set is cut into parts, and nothing else. A time that is old, wrong or missing makes a part longer or
shorter, and no verdict looks at it.
"""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from harness_core import content, files, inbox, paths
from harness_core.errors import HarnessError
from harness_core.results import took

# A test that nobody has run for so long is most likely gone, or has another name.
KEPT: Final = timedelta(days=30)

# By the day on which each was last measured. A name stands under one day only.
type _Days = dict[date, dict[str, float]]


def _file(config: paths.HarnessPaths, repo: Path) -> Path:
    """All worktrees of a repository have one."""
    return config.state / "durations" / f"{inbox.identity(content.common(repo))}.json"


def _read(state: Any, path: Path) -> _Days:
    try:
        return {
            date.fromisoformat(day): {name: took(s) for name, s in those.items()}
            for day, those in state.items()
        }
    except AttributeError, TypeError, ValueError:
        raise HarnessError("state_file_invalid", paths=[path]) from None


def known(config: paths.HarnessPaths, repo: Path) -> dict[str, float]:
    path = _file(config, repo)
    days = _read(files.read_state(path, base=config.state), path)
    return {name: seconds for those in days.values() for name, seconds in those.items()}


def learn(
    config: paths.HarnessPaths,
    repo: Path,
    measured: Mapping[str, float],
    today: date | None = None,
) -> None:
    """Each time goes half the way to the new one. So one run on a busy machine does not turn everything over."""
    if not measured:
        return
    now, path = today or datetime.now(UTC).date(), _file(config, repo)

    def change(state: Any) -> Any:
        days = _read(state, path)
        before = {name: s for those in days.values() for name, s in those.items()}
        new = {name: round((before.get(name, s) + s) / 2, 3) for name, s in measured.items()}  # fmt: skip
        kept = {
            day: {name: s for name, s in those.items() if name not in new}
            for day, those in days.items()
            if now - day < KEPT
        }
        kept[now] = kept.get(now, {}) | new
        return {day.isoformat(): those for day, those in kept.items() if those}

    files.ensure_private_dir(path.parent, base=config.state)
    files.update_state(path, change)
