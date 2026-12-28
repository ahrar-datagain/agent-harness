"""A run finds its machine by itself: the most idle one that has room now, or else the first one that gets room.

Fresh readings from the listener save a round of questions. Otherwise all eligible machines are asked at once.
The most idle one gets the first chance, and not the one with the most places: the same check took 7 seconds on a small
machine that was idle and 120 on a big one with more free places, on which others worked. If none has room, the run stands
in line at all of them. Only the first that really has room gets the content. The others are let go before anything has
reached them.
"""

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Final

from harness_core import files, paths, trip
from harness_core.errors import HarnessError
from harness_core.run_service import Size, Stop, never_made, nothing
from harness_core.trip import Arrival, Machine

ANSWER_S: Final = 10.0  # One that is silent for longer is passed over.
# So much longer the others may take, once one that has room has answered.
_SOON_S: Final = 0.5
# So long the emptiest one is asked alone. Somebody may have been faster, and then the others are asked as well.
_ALONE_S: Final = 5.0
_LEAVE_S: Final = 5.0  # For the others to hang up, once one has it.
MOST_LOST: Final = 2  # A run that takes a machine down with it should not get them all.
# What is over by itself after a while. With anything else that machine is of no use for this run.
_PASSES: Final = frozenset(
    {
        "in_line",
        "paused",
        "cores_taken",
        "memory_taken",
        "disk_taken",
        "cores_in_use",
        "memory_in_use",
        "disk_in_use",
        "disk_unavailable",
        "load_limit",
        "disk_wait_limit",
        "idle_limit",
        "minute_unknown",
        "run_unknown",
    }
)


@dataclass(frozen=True)
class Seen:
    """What one machine said. `why` is what is in the way of a start now, `free` how many cores a run could get, and `idle` how
    much of the whole machine is idle, from 0 to 1."""

    why: str
    free: float = 0
    observer: str = ""
    idle: float = 0

    @property
    def possible(self) -> bool:
        return not self.why or self.why in _PASSES


_MANAGER: Final = Path("/run/systemd/system")
# Only the listener opens a long-lived line. The two files per destination contain no command or checkout.
_POLL_S: Final = 2.0
_FRESH_S: Final = 3.0
_ACTIVE_S: Final = trip.IDLE_S


def _key(machine: Machine) -> str:
    # Two names for the same endpoint share a probe. A changed endpoint has no old answers.
    if machine.reach == ("sh", "-c"):
        return "here"
    fields = (*machine.reach, machine.python, machine.uv, machine.folder, machine.shell)
    return hashlib.sha256("\0".join(fields).encode()).hexdigest()


def _folder(config: paths.HarnessPaths) -> Path:
    return config.state / "room" / "watch"


def observed_host(config: paths.HarnessPaths, machine: Machine) -> object:
    """The existing observer's latest host reading. Asking here never opens or prolongs a connection."""
    path = _folder(config) / _key(machine)
    try:
        _, report = json.loads(path.read_bytes())
        return report.get("host") if report else None
    except OSError, ValueError, AttributeError, TypeError:
        return None


def _recent(
    machines: Mapping[str, Machine],
    size: Size,
    needs: Sequence[str],
    can: Sequence[str],
) -> dict[str, Seen] | None:
    """Keep each fresh answer. Missing destinations get a turn only if the fresh choices cannot start."""
    if not _MANAGER.is_dir():
        return None
    try:
        config = paths.resolve()
        folder = config.ensure_state_dir(_folder(config))
    except OSError, HarnessError:
        return None
    now = time.time()
    said: dict[str, Seen] = {}
    fresh = False
    for name, machine in machines.items():
        path = folder / _key(machine)
        try:
            marker = path.with_suffix(".asked")
            if not marker.exists() or not 0 <= now - marker.stat().st_mtime < _POLL_S:
                marker.touch(mode=0o600)
            at, hint = json.loads(path.read_bytes())
            age = time.time() - at
            if hint is None and 0 <= age < ANSWER_S:
                said[name] = Seen("connection_closed")
            elif hint is not None and 0 <= age <= _FRESH_S:
                said[name] = _estimate(hint, size, needs, can)
                fresh = True
        except OSError, ValueError, TypeError, LookupError, OverflowError:
            continue
    return said if fresh else None


def _estimate(
    hint: dict[str, Any], size: Size, needs: Sequence[str], can: Sequence[str]
) -> Seen:
    """Only advertised names guide selection. The helper still finds the programs and checks their versions."""
    reason = hint["obstacle"]
    if type(reason) is not str:
        raise ValueError
    if "ceiling" not in hint:
        if not reason:
            raise ValueError
        return Seen(reason)
    if set(needs) - set(hint["tools"]):
        return Seen("tool_unknown")
    if set(can) - set(hint["can"]):
        return Seen("machine_lacks")
    cores, memory, disk = hint["ceiling"]
    if size.cores > cores or size.memory > memory or size.disk > disk:
        return Seen("room_too_large")
    # An older observer knows only the guest disk. A missing limit makes _recent ask directly.
    if size.disk > hint["disk_limit"]:
        return Seen("room_disk_never_enough")
    free, spare, space = hint["free"]
    if not reason:
        if size.cores > free:
            reason = "cores_in_use"
        elif size.memory > spare:
            reason = "memory_in_use"
        elif size.disk > space:
            reason = "disk_in_use"
    observer = hint.get("observer", "")
    if type(observer) is not str:
        raise ValueError
    return Seen(reason, max(0.0, free), observer, hint["idle"])


def _wanted(path: Path) -> bool:
    try:
        return 0 <= time.time() - path.with_suffix(".asked").stat().st_mtime < _ACTIVE_S
    except OSError:
        return False


def _observe(path: Path, machine: Machine, stop: Stop) -> None:
    """A single reader for this destination, including during listener replacement. Never hold the room gate."""
    try:
        with files.exclusive_lock(path.with_suffix(".lock"), timeout_s=0):
            spare, finish = None, Stop()
            stop.then(finish.set)
            try:
                with trip.watching(replace(machine, silence=ANSWER_S), stop) as ask:
                    while not stop.is_set() and _wanted(path):
                        started = time.monotonic()
                        at = time.time()
                        hint = ask()
                        files.atomic_write(
                            path, json.dumps([at, hint]).encode(), durable=False
                        )
                        if spare is None and machine.reach != ("sh", "-c"):
                            remote = replace(machine, observer=hint.get("observer", ""))
                            spare = threading.Thread(
                                target=trip.stand_by,
                                args=(remote, finish, partial(_wanted, path)),
                                daemon=True,
                            )
                            spare.start()
                        stop.wait(max(0.0, started + _POLL_S - time.monotonic()))
            except trip.Gone:
                # A failed connection backs off with the observer. It never counts as a fresh answer.
                if not stop.is_set():
                    files.atomic_write(
                        path, json.dumps([time.time(), None]).encode(), durable=False
                    )
                raise
            finally:
                finish.set()
                if spare is not None:
                    spare.join()
    except OSError, HarnessError, trip.Gone:
        stop.wait(ANSWER_S)


class Watch:
    """Owned by the listener. Reload the configured destinations, never take an address from a request file."""

    def __init__(self, config: paths.HarnessPaths):
        self.config = config
        self.active: dict[Path, tuple[threading.Thread, Stop]] = {}
        self._turn = threading.Lock()
        self._closed = False

    def close(self) -> None:
        """Stop every observer and unused connection together. A handed-off run owns its pipes."""
        until = time.monotonic() + 3
        with self._turn:
            self._closed = True
            active = list(self.active.values())
            self.active.clear()
        for _, stop in active:
            stop.set()
        for thread, _ in active:
            thread.join(max(0, until - time.monotonic()))

    def tick(self) -> None:
        with self._turn:
            if not self._closed:
                self._tick()

    def _tick(self) -> None:
        from harness_core import machines

        folder = _folder(self.config)
        wanted: dict[Path, Machine] = {}
        if folder.is_dir():
            try:
                for machine in machines.observers(self.config):
                    path = folder / _key(machine)
                    if _wanted(path):
                        wanted[path] = machine
            except HarnessError:
                wanted.clear()
        for path, (thread, stop) in list(self.active.items()):
            if path not in wanted:
                stop.set()
            if not thread.is_alive():
                del self.active[path]
        new = {path: wanted[path] for path in wanted.keys() - self.active.keys()}
        for path, machine in trip.together(new).items():
            stop = Stop()
            thread = threading.Thread(
                target=_observe, args=(path, machine, stop), daemon=True
            )
            thread.start()
            self.active[path] = thread, stop


def _ask(
    machine: Machine, size: Size, needs: Sequence[str], can: Sequence[str]
) -> Seen:
    try:
        view = trip.look(replace(machine, silence=ANSWER_S), size, needs, can)
        if "ceiling" not in view:
            return Seen(view["obstacle"])
        left = view["ceiling"]["cores"] - view["taken"]["cores"]
        idle, cores = view["machine"]["idle_cores"], view["machine"]["cores"]
        free, part = max(0.0, min(left, idle)), min(1.0, idle / cores)
        return Seen(view["obstacle"], free, idle=part)
    except HarnessError as error:
        return Seen(error.code)
    except trip.Gone as gone:
        return Seen(f"connection_{gone}")
    except KeyError, TypeError, ValueError:
        return Seen("connection_not_understood")


def look(
    machines: Mapping[str, Machine],
    size: Size,
    needs: Sequence[str] = (),
    can: Sequence[str] = (),
) -> dict[str, Seen]:
    """Who has room for this now, the emptiest first. Nobody waits for a slow one while another one has room."""
    said = _recent(machines, size, needs, can)
    if said is None:
        said = _direct(machines, size, needs, can)
    elif len(said) < len(machines):
        missing = {
            name: machine for name, machine in machines.items() if name not in said
        }
        if all(one.why for one in said.values()):
            said |= _direct(missing, size, needs, can)
        else:
            # Keep a fallback if the fresh choices refuse under their gates.
            said |= {name: Seen("in_line") for name in missing}
    order = {name: i for i, name in enumerate(machines)}
    return dict(
        sorted(
            said.items(),
            # In fifths, because one look sees only a moment. Then the one with more places.
            key=lambda row: (
                bool(row[1].why),
                -round(row[1].idle * 5),
                -row[1].free,
                order[row[0]],
            ),
        )
    )


def _direct(
    machines: Mapping[str, Machine],
    size: Size,
    needs: Sequence[str],
    can: Sequence[str],
) -> dict[str, Seen]:
    said = dict[str, Seen]()

    def ask(name: str) -> None:
        said[name] = _ask(machines[name], size, needs, can)

    # A command of a second should not wait at its end for a machine that is far away.
    started = time.monotonic()
    threads = [threading.Thread(target=ask, args=(n,), daemon=True) for n in machines]
    for thread in threads:
        thread.start()
    until = time.monotonic() + 2 * ANSWER_S
    while any(thread.is_alive() for thread in threads) and time.monotonic() < until:
        if not all(one.why for one in [*said.values()]):
            # Those that are about as near answer now as well. The slowest one is most often far away.
            now = time.monotonic()
            until = min(until, now + min(_SOON_S, now - started))
        time.sleep(0.02)
    # One that has not answered may have room all the same, and is asked later with the others.
    return {name: Seen("in_line") for name in machines} | dict(said)


def travel(
    machines: Mapping[str, Machine],
    seen: Mapping[str, Seen],
    go: Callable[..., Arrival],
    *,
    may: Callable[[str], Machine],
    stop: Stop,
    tell: Callable[[str, str], None],
) -> tuple[str, Arrival]:
    """Run it once, on the first of these machines that has room, and say which one that was. Empty if none got it.

    `go` is a trip with everything but the machine.
    """
    names = [name for name, one in seen.items() if one.possible]
    if not names:
        return "", Arrival(nothing("no_room", next((one.why for one in seen.values()), "")))  # fmt: skip
    until = time.monotonic() + _ALONE_S
    lock = threading.Lock()
    won, ended = list[str](), dict[str, Arrival]()
    stops = {name: Stop() for name in names}
    # A refusal releases the next choice at once. After the free choices, everybody queues together.
    queue = threading.Event()
    ready = [queue if seen[name].why else threading.Event() for name in names]
    ready[0].set()

    def take(name: str) -> bool:
        """The one moment in which it is decided. Before it nothing has left this machine."""
        with lock:
            if won or stop.is_set():
                return False
            won.append(name)
        for other, one in stops.items():
            if other != name:
                one.set()
        return True

    def run(index: int, name: str) -> None:
        ready[index].wait(max(0.0, until - time.monotonic()))
        if stops[name].is_set() or won:
            return

        def heard(reason: str) -> None:
            if reason not in ("content", "measuring") and index + 1 < len(names):
                ready[index + 1].set()
            tell(name, reason)

        try:
            ended[name] = go(
                replace(machines[name], observer=seen[name].observer),
                may=partial(may, name),
                take=partial(take, name),
                stop=stops[name],
                tell=heard,
            )
        except (HarnessError, OSError) as error:
            ended[name] = Arrival(never_made(error))
        finally:
            if not won and index + 1 < len(names):
                ready[index + 1].set()

    threads = {
        name: threading.Thread(target=run, args=(i, name), daemon=True)
        for i, name in enumerate(names)
    }
    for gate, (name, thread) in zip(ready, threads.items(), strict=True):
        stops[name].then(gate.set)
        stop.then(stops[name].set)
        thread.start()
    while not won and any(thread.is_alive() for thread in threads.values()):
        time.sleep(0.05)
    if won:
        threads[won[0]].join()
    until = time.monotonic() + _LEAVE_S
    for thread in threads.values():
        thread.join(max(0.0, until - time.monotonic()))
    if won:
        return won[0], ended[won[0]]
    if stop.is_set():
        return "", Arrival(nothing("cancelled", "before_the_command"))
    # Whoever waited to the end says why. A machine that refused or did not answer says less.
    rest = [ended[name] for name in names if name in ended]
    full = [one for one in rest if one.outcome.outcome == "no_room"]
    return "", (full or rest or [Arrival(nothing("no_room"))])[0]


def went_away(arrival: Arrival) -> bool:
    """Whether the machine is gone, and not the run at fault."""
    done: Any = arrival.outcome
    return done.outcome in ("lost", "not_started") and done.reason.startswith(
        "connection_"
    )
