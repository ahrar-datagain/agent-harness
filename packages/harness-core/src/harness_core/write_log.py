"""Who keeps T3 from clearing its write log, and the end of a reader for whom nobody waits any more.

T3 writes into a log beside its store and clears that whenever nobody reads. On 26 December 2026 three readers whose connection was
gone went on for 18 minutes. The log grew to 1.4 GB, and T3 answered up to 4.6 seconds late for everybody there.

Neither the store nor the log is ever opened for this. Each look asks for the size of the log and no more. Only if that is large, a
process of its own reads in `/proc/locks` who is reading right now: SQLite holds a lock for as long as a read lasts. Whoever only has
the store open, as our own listener has all day, holds up nobody."""

import json
import os
import select
import signal
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    desk,
    files,
    leftovers,
    listener_cost,
    migration_view,
    neighbours,
    paths,
    threads,
    who_hears,
)
from harness_core.errors import HarnessError

LARGE: Final = 300 << 20
HUGE: Final = 500 << 20
"""Above it there is a line also if nobody reads. Then the cause is another one."""
LONG_S: Final = 120
"""Whoever has read for so long, at each look in between, is named."""
MINUTE_S: Final = 55
STAYS_S: Final = 600
"""So long a line stays at least. After an end the log is small again within seconds, and nobody would have read it."""
POLITE_S: Final = 10
SAMPLES: Final = 4
_PROC: Final = Path("/proc")
PART: Final = "write-log"
NOBODY: Final = "nobody"


class Reader(NamedTuple):
    pid: int
    start: int
    parent: int
    # Its program, and the address that it came from if that was over ssh.
    name: str
    ssh: str
    # Whether it can write into the store, and whether it runs in a login session and not as a service.
    writes: bool
    login: bool
    # The same for all that one command over ssh has started.
    session: int

    @property
    def key(self) -> str:
        return f"{self.pid}:{self.start}"


def _store() -> Path:
    return paths.t3_home() / "userdata/statev2.sqlite"


def _beside(store: Path, end: str) -> Path:
    return store.with_name(store.name + end)


def _size(store: Path) -> int:
    try:
        return _beside(store, "-wal").stat().st_size
    except OSError:
        return 0


def _note(state: Path) -> Path:
    return state / "write-log.json"


def sample(state: Path) -> None:
    """A passive observation. The existing alarm and its actions retain their own thresholds."""
    old = listener_cost.t3_sample(state)
    current = listener_cost.measured(old)
    if current and _size(_store()) > listener_cost.WAL_MB << 20:
        now = current["at"]
        before: dict[str, Any] = (
            old.get("readers", {})
            if old.get("id") == current["id"] and 0 <= now - old.get("at", 0) <= 120
            else {}
        )
        current["readers"] = {
            one.key: [
                before.get(one.key, [now])[0],
                threads.one_line(one.name, 80),
                one.pid,
            ]
            for one in readers(_store())
        }
    if current or old:
        files.atomic_write(
            listener_cost.folder(state) / "t3.json",
            json.dumps(current).encode(),
            durable=False,
        )


def look(state: Path) -> None:
    """At each look. It costs the question for the size of one file, and whether there is something to say of it still."""
    note, last = _note(state), 0.0
    with suppress(OSError):
        last = note.stat().st_mtime
    if (last or _size(_store()) > LARGE) and not 0 <= time.time() - last < MINUTE_S:
        migration_view.away("from harness_core.write_log import looks; looks()")


def looks() -> None:
    """Once a minute as long as the log is large, in a process of its own: an end can take ten seconds."""
    config = paths.resolve()
    config.ensure_state_dir(config.state)
    with suppress(HarnessError):
        with files.exclusive_lock(_note(config.state).with_suffix(".lock"), timeout_s=0):  # fmt: skip
            _looks(config, _store(), time.time())


def _looks(config: paths.HarnessPaths, store: Path, now: float) -> None:
    note, size = _note(config.state), _size(store)
    kept = cast(dict[str, Any], files.read_state(note, default={"seen": {}, "said": {}, "at": 0}))  # fmt: skip
    seen, said = cast(dict[str, float], kept["seen"]), cast(dict[str, str], kept["said"])  # fmt: skip
    if size <= LARGE:
        if not said or now - kept["at"] >= STAYS_S:
            who_hears.matter(config.state, PART, "", "")
            # harness: allow-private-unlink Our own note, and the matter is over.
            note.unlink(missing_ok=True)
            return
        seen = {}
    else:
        found = {one.key: one for one in readers(store)}
        seen = {key: seen.get(key, now) for key in found or {NOBODY: 0}}
        for key, first in seen.items():
            if now - first < LONG_S or (key == NOBODY and size <= HUGE):
                continue
            # Whoever waited for it a minute ago can be gone now. So the reason is looked at again as long as it reads.
            if key in said and (key == NOBODY or said[key].endswith(_stays(_keeps(found[key], store)))):  # fmt: skip
                continue
            kept["at"] = now
            if key == NOBODY:
                said[key] = f"It is over {HUGE >> 20} MB, and nobody is seen reading, so the cause is another one."  # fmt: skip
            else:
                said[key] = _about(config, store, found[key])
    files.atomic_write(note, json.dumps({**kept, "seen": seen, "said": said}).encode(), durable=False)  # fmt: skip
    if said:
        at = neighbours.name_here(config.state) or os.uname().nodename
        text, *more = [f"On {at} T3's write log is over {LARGE >> 20} MB, so T3 answers late.", *said.values()]  # fmt: skip
        for n, one in enumerate(more):
            if len(text) + len(one) + 20 > desk.LETTERS and n:
                text += f" And {len(more) - n} more."
                break
            text += f" {one}"
        who_hears.matter(config.state, PART, "OUR MACHINES", text[: desk.LETTERS], about="machines")  # fmt: skip


# ---- Who reads ----------------------------------------------------------------------------------------------------------


def readers(store: Path) -> list[Reader]:
    """All programs of this user that read this store without a break, but T3 itself and what it has started itself."""
    own = 0
    with suppress(OSError, ValueError, LookupError, TypeError):
        own = int(json.loads((store.parent / "server-runtime.json").read_text())["pid"])
    try:
        shared = _beside(store, "-shm").stat().st_ino
        pids = listener_cost.locked(_PROC, shared)
        for _ in range(SAMPLES - 1):
            # Most reads take milliseconds, and one that was there by chance is gone by now.
            time.sleep(0.1)
            pids &= listener_cost.locked(_PROC, shared)
    except OSError, ValueError:
        return []
    found = [_reader(pid, store) for pid in pids - {own, os.getpid()}]
    return [one for one in found if one and one.parent != own]


def _reader(pid: int, store: Path) -> Reader | None:
    """What a process is now. None if it is gone, belongs to somebody else or doesn't have this store open."""
    at, modes = _PROC / str(pid), set[int]()
    try:
        if at.stat().st_uid != os.getuid():
            return None
        its = store.stat()
        for handle in os.listdir(at / "fd"):
            with suppress(FileNotFoundError):
                if os.path.samestat(os.stat(at / "fd" / handle), its):
                    flags = (at / "fdinfo" / handle).read_text().split("flags:", 1)[1]
                    modes.add(int(flags.split()[0], 8) & os.O_ACCMODE)
        fields = (at / "stat").read_bytes().rpartition(b")")[2].split()
        name = named(pid)
        around = (at / "environ").read_bytes().decode(errors="replace").split("\0")
        group = (at / "cgroup").read_text().strip().rpartition("/")[2]
    except OSError, LookupError, ValueError:
        return None
    ssh = next((one.partition("=")[2] for one in around if one.startswith("SSH_CONNECTION=")), "")  # fmt: skip
    return Reader(
        *(pid, int(fields[19]), int(fields[1]), name, ssh.partition(" ")[0]),
        *(modes != {os.O_RDONLY}, group.startswith("session-"), int(fields[3])),
    ) if modes else None  # fmt: skip


def named(pid: int) -> str:
    """The program file of a process. Never what it was started with: a password can stand anywhere in that, and no rule knows all
    of them."""
    return Path(os.readlink(_PROC / str(pid) / "exe").removesuffix(" (deleted)")).name


# ---- What is said, and the end ------------------------------------------------------------------------------------------


def began(start: int) -> float:
    for line in (_PROC / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return int(line.split()[1]) + start / os.sysconf("SC_CLK_TCK")
    return 0.0


def _keeps(one: Reader, store: Path) -> str:
    """Why nobody but a person may end this one. Empty if nobody waits for it and it can't have changed anything."""
    if one.parent != 1:
        parent = _PROC / str(one.parent) / "comm"
        name = ""
        with suppress(OSError):
            name = threads.one_line(parent.read_text(), 40)
        return f"process {one.parent} `{name}` waits for it"
    if one.writes:
        return "it may also write into the store"
    if not one.ssh or not one.login:
        return "it was not started over ssh, so it may be a service"
    try:
        # SQLite opens these two for writing even for somebody who only reads.
        beside = [_beside(store, end).stat() for end in ("-wal", "-shm")]
        # What it reads can go to another program first, and that one writes the file.
        if leftovers.heard(leftovers.together(one.session), beside):
            return "somebody can still receive what it writes"
    except OSError as exc:
        return f"nobody can say who receives what it writes ({type(exc).__name__})"
    return ""


def _about(config: paths.HarnessPaths, store: Path, one: Reader) -> str:
    # First the end. What was seen gets old.
    why = _keeps(one, store) or _ends(one, store)
    where = f", from {neighbours.name_of(config.state, one.ssh)}" if one.ssh else ""
    who = f"`{one.name}` (process {one.pid}{where}, since {desk.clock(began(one.start))})"  # fmt: skip
    if not why:
        return f"{who} read without a break, and nobody waited for it: ENDED."
    return f"{who} reads without a break. {_stays(why)}"


def _stays(why: str) -> str:
    return f"Not ended: {why}."


def _ends(one: Reader, store: Path) -> str:
    """End it politely, and after ten seconds for good. Empty if it is gone, otherwise why not."""
    try:
        handle = os.pidfd_open(one.pid)
    except ProcessLookupError:
        return ""
    except OSError as exc:
        return f"that failed ({type(exc).__name__})"
    try:
        # A number can belong to somebody else a moment later, and this handle can't. So it is looked at once more behind it.
        reads = one.pid in listener_cost.locked(
            _PROC, _beside(store, "-shm").stat().st_ino
        )
        if not reads or _reader(one.pid, store) != one or _keeps(one, store):
            return "it was no longer the same when it was looked at again"
        for how, seconds in ((signal.SIGTERM, POLITE_S), (signal.SIGKILL, POLITE_S)):
            signal.pidfd_send_signal(handle, how)
            if select.select([handle], [], [], seconds)[0]:
                return ""
        return "it did not go"
    except ProcessLookupError:
        return ""
    except (OSError, ValueError) as exc:
        return f"that failed ({type(exc).__name__})"
    finally:
        os.close(handle)
