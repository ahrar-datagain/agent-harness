"""What is still open of a move, and who goes on with it when nobody asks.

A thread has gone as soon as T3 says so. The rest can take longer: its folder over there, the list of what the owner has said,
the news for its lead. The other machine can be away, or a person clicks in T3 days after everything was made ready. Until all
of it is there, one small process of the installed harness stays here and goes on by itself. It is started by every
`harness move`, and by the look of `neighbours`, so that it comes back after the machine was switched off.

Small on purpose: that look asks here each time it begins, and `move` takes long to load."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

from harness_core import files, paths
from harness_core.errors import HarnessError

ON_ITS_WAY: Final = ("sending", "sent", "leaving", "gone", "back", "card")
DELETED: Final = "it was deleted"
"""The one reason not to try again to tell a lead."""
DAY_S: Final = 86400.0
WEEK_S: Final = 7 * DAY_S
"""After that long only `harness move` goes on, as nobody waits for it any more."""
LIFE_S: Final = 600.0
"""Then it begins anew, so that a new harness comes to something."""
LOOK_S: Final = 5.0
_FIRST_S: Final = 30.0
_LAST_S: Final = 600.0


def _since(one: Mapping[str, Any]) -> float:
    return float(one.get("gone_at") or one["at"])


def is_open(one: Mapping[str, Any], now: float) -> bool:
    """Whether something has to happen yet that needs no person. A card is open too: somebody can click at any time."""
    age = now - _since(one)
    if one["stage"] == "done" and one.get("untold") not in (None, "", DELETED):
        return age < DAY_S
    waits = one["stage"] == "done" and (one.get("words") or one.get("owes"))
    return bool(waits or one["stage"] in ON_ITS_WAY) and age < WEEK_S


def unfinished(state: Path, now: float) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for file in (state / "moves").glob("*.json"):
        with suppress(OSError, ValueError, KeyError, TypeError):
            # harness: allow-loop-io one small file for each move
            one = json.loads(file.read_text())
            if is_open(one, now):
                found.append(one)
    return found


def _lock(state: Path) -> Path:
    return state / "moves" / "rest.lock"


def _launcher(config: paths.HarnessPaths) -> Path:
    return config.home / ".local/bin/harness"


def begin(config: paths.HarnessPaths) -> None:
    """Have the installed harness go on with what is open, if there is anything and nobody is at it. Nobody waits for it, and
    nothing depends on it: without it the next `harness move` does the same."""
    with suppress(HarnessError, OSError, subprocess.SubprocessError):
        if not unfinished(config.state, time.time()) or not _launcher(config).exists():
            return
        if not files.lock_is_held(_lock(config.state)):
            command = [str(_launcher(config)), "move", "stay"]
            if not apart(command, "harness-move-rest", WEEK_S):
                _alone(command, subprocess.DEVNULL)


def stay(config: paths.HarnessPaths) -> None:
    """Go on until nothing is open. One at a time on each machine."""
    from harness_core import move, move_there

    fails = move_there.No, HarnessError, OSError, sqlite3.Error
    ends, said = time.monotonic() + LIFE_S, dict[str, int]()
    try:
        with files.exclusive_lock(_lock(config.state), timeout_s=0):
            while rest := unfinished(config.state, time.time()):
                with suppress(*fails):
                    if _due(config.state, rest, said):
                        move.bring_to_an_end(config)
                if time.monotonic() > ends:
                    break
                time.sleep(LOOK_S)
            else:
                return
    except HarnessError as error:
        if error.code != "state_lock_busy":
            raise
        return
    if (again := _launcher(config)).exists():
        os.execv(again, [str(again), "move", "stay"])


def _due(state: Path, rest: Sequence[Mapping[str, Any]], said: dict[str, int]) -> bool:
    """Whether to go on now. Where a person has to click, that is as soon as they have, or as somebody has said something
    more: what the owner says there is set aside before the thread goes. Both are only a look into T3's store here. All else
    asks another machine, so it is tried less and less often. `said` is how many messages there were the last time."""
    from harness_core import move

    waits = [one["thread"] for one in rest if one["stage"] == "card"]
    # harness: allow-loop-io two short questions to T3's own store for each move that waits, of which there are few
    if any(move.has_gone(one) for one in waits):
        return True
    now = {one: move.said_in(one) for one in waits}
    if any(said.get(one) != many for one, many in now.items()):
        said.update(now)
        return True
    others = [one for one in rest if one["stage"] != "card"]
    if not others:
        return False
    tried, at = state / "moves" / "rest.tried", time.time()
    with suppress(FileNotFoundError):
        gap = (at - max(map(_since, others))) / 10
        if 0 <= at - tried.stat().st_mtime < min(max(gap, _FIRST_S), _LAST_S):
            return False
    tried.touch(mode=0o600)
    return True


# --- a process of its own ----------------------------------------------------------------------------------------------------


_started: list[subprocess.Popen[bytes]] = []
"""Python complains about one that still runs when nobody knows it any more."""


def _alone(command: Sequence[str], out: Any) -> None:
    quiet = subprocess.DEVNULL
    _started.append(subprocess.Popen(command, stdin=quiet, stdout=out, stderr=out, start_new_session=True))  # fmt: skip


def apart(
    command: Sequence[str], unit: str, seconds: float, log: Path | None = None
) -> bool:
    """Run this outside of whoever asks: T3 ends everything that a turn has started. False if nobody here can do that."""
    if sys.platform == "darwin":
        if log is None:
            _alone(command, subprocess.DEVNULL)
        else:
            with log.open("ab") as out:
                _alone(command, out)
        return True
    passed = [
        f"--setenv={key}={value}"
        for key, value in os.environ.items()
        if key in ("HOME", "PATH", "PYTHONPATH", "T3CODE_HOME", "SSH_AUTH_SOCK")
        or key.startswith("XDG_")
    ]
    to = f"append:{log}" if log else "null"
    service = [
        *("systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}"),
        f"--property=RuntimeMaxSec={int(seconds)}",
        f"--property=StandardOutput={to}",
        f"--property=StandardError={to}",
        *(*passed, "--", *command),
    ]
    env = {**os.environ}
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        done = subprocess.run(
            service, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30
        )
    except OSError, subprocess.SubprocessError:
        return False
    return not done.returncode
