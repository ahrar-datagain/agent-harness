"""A run finds its machine by itself: the one with the most room now, or else the first one that gets room.

All machines that take this checkout unasked are asked at once. The emptiest one gets the run. If none has room, the run
stands in line at all of them, and the first one that really has room asks for the content. Only one gets it: the others are
let go before anything has reached them. So nobody waits at a full machine while another one is empty, and nobody decides
by what a machine had a while ago.
"""

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Final

from harness_core import trip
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
        "load_limit",
        "disk_wait_limit",
        "idle_limit",
        "minute_unknown",
        "run_unknown",
    }
)


@dataclass(frozen=True)
class Seen:
    """What one machine said. `why` is what is in the way of a start now, and `free` how many cores a run could get."""

    why: str
    free: float = 0

    @property
    def possible(self) -> bool:
        return not self.why or self.why in _PASSES


def _ask(
    machine: Machine, size: Size, needs: Sequence[str], can: Sequence[str]
) -> Seen:
    try:
        view = trip.look(replace(machine, silence=ANSWER_S), size, needs, can)
        if "ceiling" not in view:
            return Seen(view["obstacle"])
        left = view["ceiling"]["cores"] - view["taken"]["cores"]
        return Seen(
            view["obstacle"], max(0.0, min(left, view["machine"]["idle_cores"]))
        )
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
    seen = {name: Seen("in_line") for name in machines} | dict(said)
    order = [*machines]
    return dict(
        sorted(
            seen.items(),
            key=lambda row: (bool(row[1].why), -row[1].free, order.index(row[0])),
        )
    )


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
    head = _ALONE_S if not seen[names[0]].why else 0.0
    lock, taken = threading.Lock(), threading.Event()
    won, ended = list[str](), dict[str, Arrival]()
    stops = {name: Stop() for name in names}

    def take(name: str) -> bool:
        """The one moment in which it is decided. Before it nothing has left this machine."""
        with lock:
            if won:
                return False
            won.append(name)
        taken.set()
        for other, one in stops.items():
            if other != name:
                one.set()
        return True

    def run(name: str) -> None:
        if name != names[0] and head and taken.wait(head):
            return
        try:
            ended[name] = go(
                machines[name],
                may=partial(may, name),
                take=partial(take, name),
                stop=stops[name],
                tell=partial(tell, name),
            )
        except (HarnessError, OSError) as error:
            ended[name] = Arrival(never_made(error))

    threads = {
        name: threading.Thread(target=run, args=(name,), daemon=True) for name in names
    }
    for name, thread in threads.items():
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
