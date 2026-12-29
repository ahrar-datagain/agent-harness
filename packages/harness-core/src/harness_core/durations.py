from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from harness_core import content, files, inbox, paths
from harness_core.errors import HarnessError
from harness_core.results import timed, took

KEPT: Final = timedelta(days=30)

type _Days = dict[date, dict[str, float]]


def _file(config: paths.HarnessPaths, repo: Path) -> Path:
    return config.state / "durations" / f"{inbox.identity(content.common(repo))}.json"


def _read(state: Any, path: Path) -> _Days:
    try:
        return {
            date.fromisoformat(day): {test: took(s) for test, s in those.items()}
            for day, those in state.items()
        }
    except AttributeError, TypeError, ValueError:
        raise HarnessError("state_file_invalid", paths=[path]) from None


def known(config: paths.HarnessPaths, repo: Path) -> dict[str, float]:
    path = _file(config, repo)
    days = _read(files.read_state(path, base=config.state), path)
    return {test: seconds for those in days.values() for test, seconds in those.items()}


def learn(
    config: paths.HarnessPaths,
    repo: Path,
    measured: Mapping[str, float],
    today: date | None = None,
) -> None:
    if not measured:
        return
    now, path = today or datetime.now(UTC).date(), _file(config, repo)

    def change(state: Any) -> Any:
        days = _read(state, path)
        before = {test: s for those in days.values() for test, s in those.items()}
        seen = {timed(name): s for name, s in measured.items()}
        new = {test: round((before.get(test, s) + s) / 2, 3) for test, s in seen.items()}  # fmt: skip
        kept = {
            day: {test: s for test, s in those.items() if test not in new}
            for day, those in days.items()
            if now - day < KEPT
        }
        kept[now] = kept.get(now, {}) | new
        return {day.isoformat(): those for day, those in kept.items() if those}

    files.ensure_private_dir(path.parent, base=config.state)
    files.update_state(path, change)
