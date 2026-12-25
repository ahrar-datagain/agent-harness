"""One program per machine that is always on and answers the hooks of all agents, so that none of them starts anything.

This is its front. It takes what a hook asks, hands it to a worker that has everything loaded (`listener_work`), and answers
with what is ready in time. It does no work itself, so a slow part never holds up an agent. What comes too late is said at the
next step of the same agent. And it adds up what each part costs, so that it can't grow without anybody seeing it.

A new release needs nobody: the listener sees it, tries it, and goes on as the new one with the same open port. Whoever asks
meanwhile waits for a moment and is answered by the new one. `docs/listener.md` has the whole of it."""

import asyncio
import faulthandler
import json
import os
import re
import secrets
import signal
import socket
import sys
import time
from collections import defaultdict
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import files, paths
from harness_core.errors import HarnessError

type Row = dict[str, Any]

MARK: Final = "agent-harness-listener-v1"
"""Stands in the address of each entry, so everybody sees whose it is. There is no version of the harness in it: a release
changes no entry."""
KEY: Final = "X-Harness-Key"
"""Any program of this machine can reach a local port. Only who can read this user's settings knows this."""
PASSES: Final = (
    "T3CODE_THREAD_ID",
    "HARNESS_RADAR",
    "CLAUDE_CONFIG_DIR",
    "T3CODE_HOME",
)
"""What of an agent's own environment goes along with each question."""
STEP: Final = "PostToolBatch"
"""Claude: once after all calls that ran side by side. What our checks cost is counted for each of these."""


class Limit(NamedTuple):
    # So long an agent waits at most. What isn't ready by then is said at its next step.
    soon: float = 0.15
    # After so long Claude itself goes on, also if nobody here answers any more.
    waits: float = 0.5
    # A worker that takes longer is ended, and another one takes its place.
    hard: float = 10.0


LIMITS: Final[Mapping[str, Limit]] = {STEP: Limit()}
"""For each event that is asked here. Only where an agent really needs the answer may it wait for longer."""
STUCK_S: Final = 20
"""If the front itself stands still for so long, it ends, and the service begins it anew."""
WORKERS: Final = 3
MOST: Final = 12
"""While all of them are busy there can be more, up to this number. So slow questions never keep a quick one waiting."""
CROWD: Final = 100
"""More questions than this never wait for a worker. Whoever asks then gets an empty answer."""
LETTERS: Final = 9_500
"""Claude puts a longer text into a file that nobody reads. What is over it comes with the next step."""
LATE_KEPT_S: Final = 3600
BODY: Final = 64 << 20
LOOKS_S: Final = 2.0
SAVES_S: Final = 60
HOURS: Final = 48
PORTS: Final = range(20_000, 32_000)
"""Below those that a system gives to outgoing connections, so nobody takes ours by chance while it is closed."""

_SOCKET: Final = "HARNESS_LISTENER_SOCKET"
_WHO: Final = re.compile(rb'"(session_id|agent_id)"\s*:\s*"([A-Za-z0-9_-]{1,128})"')


def folder(state: Path) -> Path:
    return state / "listener"


class Address(NamedTuple):
    port: int
    key: str


def address(state: Path) -> Address | None:
    """Where the listener of this machine is asked, if it has ever run here."""
    try:
        said = files.read_state(folder(state) / "address.json", default={})
    except OSError, HarnessError:
        return None
    if isinstance(said, dict):
        port, key = said.get("port"), said.get("key")
        if type(port) is int and isinstance(key, str) and key.isalnum():
            return Address(port, key)
    return None


def answers(at: Address, wait_s: float = 1.0) -> Row | None:
    """What the listener says of itself, or None if nobody answers there."""
    import http.client

    line = http.client.HTTPConnection("127.0.0.1", at.port, timeout=wait_s)
    try:
        line.request("GET", f"/{MARK}/", headers={KEY: at.key})
        said = json.loads(line.getresponse().read())
        return cast(Row, said) if isinstance(said, dict) else None
    except OSError, ValueError, http.client.HTTPException:
        return None
    finally:
        line.close()


# ---- What it costs ------------------------------------------------------------------------------------------------------


@dataclass
class Costs:
    """For each hour: how many steps, the processor and the waiting of all of it in milliseconds, and each part alone."""

    file: Path
    hours: dict[str, Row] = field(default_factory=dict[str, Row])
    changed: bool = False
    own: float = field(default_factory=time.process_time)

    def load(self) -> None:
        with suppress(OSError, HarnessError):
            said = files.read_state(self.file, default={})
            if isinstance(said, dict) and isinstance(rows := said.get("hours"), dict):
                self.hours = cast(dict[str, Row], rows)

    def hour(self) -> Row:
        self.changed = True
        new: Row = {"steps": 0, "ms": 0.0, "waited": 0.0, "late": 0, "parts": {}}
        return self.hours.setdefault(time.strftime("%Y-%m-%dT%H"), new)

    def part(self, name: str, ms: float, late: bool) -> None:
        row = self.hour()["parts"].setdefault(name, [0, 0.0, 0])
        row[0] += 1
        row[1] = round(row[1] + ms, 2)
        row[2] += late

    def save(self) -> None:
        now = time.process_time()
        if not self.changed:
            return
        self.hour()["ms"] += (now - self.own) * 1000
        self.own = now
        self.hours = dict(sorted(self.hours.items())[-HOURS:])
        self.changed = False
        files.atomic_write(self.file, json.dumps({"hours": self.hours}).encode())


def cost(state: Path) -> dict[str, Row]:
    """What was written down of each hour."""
    costs = Costs(folder(state) / "costs.json")
    costs.load()
    return costs.hours


def per_step(rows: list[Row]) -> tuple[float, float, int]:
    """Processor and waiting for one step, in milliseconds, and how many steps there were."""
    steps = sum(row["steps"] for row in rows)
    each = max(steps, 1)
    return sum(row["ms"] for row in rows) / each, sum(row["waited"] for row in rows) / each, steps  # fmt: skip


def said(state: Path, last: int = 24) -> str:
    """The one number: what our own checks cost for each step of an agent. Empty if nothing was asked yet."""
    ms, waited, steps = per_step([*cost(state).values()][-last:])
    if not steps:
        return ""
    return f"Our own checks: {ms:.1f} ms of processor and {waited:.1f} ms of waiting for each step of an agent ({steps:,} steps)"  # fmt: skip


# ---- The front ----------------------------------------------------------------------------------------------------------


@dataclass
class Asked:
    """One question of a hook, and what the parts have said to it so far."""

    event: str
    who: tuple[str, str]
    head: bytes
    body: bytes
    texts: list[str] = field(default_factory=list[str])
    more: Row = field(default_factory=dict[str, Any])
    answered: bool = False


class Worker(NamedTuple):
    pid: int
    reads: asyncio.StreamReader
    writes: asyncio.StreamWriter


class Front:
    def __init__(self, config: paths.HarnessPaths, nurse: socket.socket) -> None:
        self.config, self.nurse = config, nurse
        self.idle = asyncio.Queue[Worker]()
        self.waiting = self.there = self.busy = 0
        self.jobs = set[asyncio.Task[None]]()
        self.late = defaultdict[tuple[str, str], list[tuple[float, str]]](list)
        self.last = dict[tuple[str, str], float]()
        self.costs = Costs(folder(config.state) / "costs.json")
        self.began = time.time()
        self.runs = _release(config)

    # ---- Workers

    async def hire(self) -> None:
        """A new worker, forked from the program that has everything loaded and does nothing else."""
        self.there += 1
        ours, theirs = socket.socketpair()
        try:
            with theirs:
                socket.send_fds(self.nurse, [b"w"], [theirs.fileno()])
            reads, writes = await asyncio.open_unix_connection(sock=ours, limit=1 << 24)
            async with asyncio.timeout(60):
                pid = int(await reads.readline())
        except TimeoutError, OSError, ValueError:
            # Without it nothing works here. The service begins anew.
            os._exit(3)
        self.idle.put_nowait(Worker(pid, reads, writes))

    def begin(self, asked: Asked) -> asyncio.Task[None]:
        job = asyncio.create_task(self.work(asked))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)
        return job

    async def work(self, asked: Asked) -> None:
        self.waiting += 1
        more = None
        if self.idle.empty() and self.there < MOST:
            more = asyncio.create_task(self.hire())
        try:
            worker = await self.idle.get()
        finally:
            self.waiting -= 1
        try:
            async with asyncio.timeout(LIMITS.get(asked.event, Limit()).hard):
                worker.writes.write(asked.head + asked.body)
                while line := await worker.reads.readline():
                    row: Row = json.loads(line)
                    if "end" in row:
                        self.costs.hour()["ms"] += row["end"]
                        if row.get("goes"):
                            break
                        if more:
                            await more
                        if self.idle.qsize() < WORKERS:
                            self.idle.put_nowait(worker)
                            return
                        # It was one more for a busy moment. Without its line it ends.
                        self.there -= 1
                        worker.writes.close()
                        return
                    self.costs.part(row["part"], row["ms"], asked.answered)
                    if asked.answered and row["said"]:
                        self.late[asked.who].append((time.time(), row["said"]))
                    elif not asked.answered:
                        asked.texts += [row["said"]] if row["said"] else []
                        asked.more |= row["more"]
        except TimeoutError, OSError, ValueError:
            print(f"A worker was ended at {asked.event}.", file=sys.stderr, flush=True)
        with suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        worker.writes.close()
        self.there -= 1
        if self.there < WORKERS:
            await self.hire()

    # ---- Questions

    async def answer(self, event: str, env: Mapping[str, str], body: bytes) -> bytes:
        began = time.monotonic()
        who = _who(body)
        since = began - self.last[who] if who in self.last else None
        head = {"event": event, "env": env, "n": len(body), "since": since}
        asked = Asked(event, who, json.dumps(head).encode() + b"\n", body)
        late = True
        if self.waiting < CROWD:
            job = self.begin(asked)
            soon = LIMITS.get(event, Limit()).soon
            late = not (await asyncio.wait({job}, timeout=soon))[0]
        asked.answered = True
        hour = self.costs.hour()
        hour["waited"] += (time.monotonic() - began) * 1000
        if event == STEP:
            hour["steps"] += 1
            hour["late"] += late
        self.last[who] = time.monotonic()
        return self.reply(asked)

    def reply(self, asked: Asked) -> bytes:
        texts, rest = asked.texts, asked.more
        if asked.event == STEP:
            # Only here somebody reads it for certain. At the end of a turn a text would make the turn go on.
            texts = [text for _, text in self.late.pop(asked.who, [])] + texts
            room = LETTERS
            for n, text in enumerate(texts):
                room -= len(text) + 2
                if room < 0 and n:
                    now = time.time()
                    self.late[asked.who] = [(now, one) for one in texts[n:]]
                    texts = texts[:n]
                    break
        if texts:
            rest["hookSpecificOutput"] = {
                "hookEventName": asked.event,
                **(rest.get("hookSpecificOutput") or {}),
                "additionalContext": "\n\n".join(texts),
            }
        elif inside := rest.pop("hookSpecificOutput", None):
            rest["hookSpecificOutput"] = {"hookEventName": asked.event, **inside}
        return json.dumps(rest).encode() if rest else b""

    async def line(
        self, reads: asyncio.StreamReader, writes: asyncio.StreamWriter
    ) -> None:
        """One connection. Claude keeps it open and asks again and again."""
        with suppress(OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):  # fmt: skip
            while True:
                top, *rows = (await reads.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")  # fmt: skip
                way, path, _ = top.split(" ", 2)
                heads = {
                    name.strip().lower(): value.strip()
                    for name, _, value in (row.partition(":") for row in rows)
                }
                size = int(heads.get("content-length") or 0)
                _, mark, event, *_ = f"{path}//".split("/")
                known = secrets.compare_digest(heads.get(KEY.lower(), "").encode(), self.at.key.encode())  # fmt: skip
                if not known or mark != MARK or not 0 <= size <= BODY:
                    writes.write(_http(b"", "404 Not Found"))
                    break
                self.busy += 1
                try:
                    body = await reads.readexactly(size)
                    if way == "POST" and event.isalpha():
                        env = {
                            one: heads.get(header(one).lower(), "") for one in PASSES
                        }
                        out = await self.answer(event, env, body)
                    else:
                        out = json.dumps(self.stands()).encode()
                    writes.write(_http(out))
                    await writes.drain()
                finally:
                    self.busy -= 1
        writes.close()

    def stands(self) -> Row:
        return {"pid": os.getpid(), "since": self.began, "release": self.runs, "idle": self.idle.qsize()}  # fmt: skip

    # ---- Being always there

    async def look(self) -> None:
        """Every two seconds: whether there is a new release, and what is to be written down or thrown away."""
        saved = tried = time.monotonic()
        hour = time.strftime("%H")
        while True:
            faulthandler.dump_traceback_later(STUCK_S, exit=True)
            await asyncio.sleep(LOOKS_S)
            now = time.monotonic()
            if now - saved > SAVES_S:
                saved = now
                self.tidy()
                with suppress(OSError, HarnessError):
                    self.costs.save()
                if hour != (hour := time.strftime("%H")) and self.waiting < CROWD:
                    # The hour is full. A worker looks whether somebody has to hear of it.
                    head = json.dumps({"event": "Hour", "env": {}, "n": 2}).encode()
                    self.begin(Asked("Hour", ("", ""), head + b"\n", b"{}", answered=True))  # fmt: skip
            new = _release(self.config)
            if new and new != self.runs and now >= tried:
                await asyncio.sleep(LOOKS_S / 2)
                if new == _release(self.config) and not await self.change_over():
                    tried = now + 60

    def tidy(self) -> None:
        old = time.time() - LATE_KEPT_S
        for who in [who for who, texts in self.late.items() if texts[-1][0] < old]:
            del self.late[who]
        old = time.monotonic() - LATE_KEPT_S
        for who in [who for who, at in self.last.items() if at < old]:
            del self.last[who]

    async def change_over(self) -> bool:
        """Go on as the release that is installed now. It is tried first, so a broken one never takes the place of this."""
        python, library = _installed(self.config)
        for _ in range(100):
            # What the one before has left behind.
            if os.waitpid(-1, os.WNOHANG)[0] == 0:
                break
        tries = await asyncio.create_subprocess_exec(
            *(python, "-I", "-S", "-c", TRIES, library),
            stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(30):
                good = await tries.wait() == 0
        except TimeoutError:
            tries.kill()
            good = False
        if not good:
            print("The new release can't listen, so this one stays.", file=sys.stderr, flush=True)  # fmt: skip
            return False
        # From here on nobody is let in. Whoever comes waits in the open port for the new one.
        self.server.get_loop().remove_reader(self.port.fileno())
        # Whoever is in already is still answered, also if their question is only on its way.
        for _ in range(20):
            await asyncio.sleep(0.05)
            if not self.jobs and not self.busy:
                break
        self.write_down()
        os.set_inheritable(self.port.fileno(), True)
        os.environ[_SOCKET] = str(self.port.fileno())
        faulthandler.cancel_dump_traceback_later()
        os.execv(python, [python, "-I", "-S", "-c", STAYS, library])

    def write_down(self) -> None:
        """All that is only in here, for whoever goes on after this."""
        with suppress(OSError, HarnessError):
            self.costs.save()
            texts = [[*who, *one] for who, rows in self.late.items() for one in rows]
            files.atomic_write(folder(self.config.state) / "late.json", json.dumps(texts).encode())  # fmt: skip

    def ends(self) -> None:
        self.write_down()
        os._exit(0)

    async def stay(self) -> None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, self.ends)
        self.port, self.at = _port(self.config)
        self.costs.load()
        file = folder(self.config.state) / "late.json"
        with suppress(OSError, ValueError, HarnessError):
            for session, agent, at, text in json.loads(file.read_bytes()):
                self.late[session, agent].append((at, text))
        file.unlink(missing_ok=True)
        # Asked from the first moment on. Until a worker is there the questions wait, each as long as its agent does.
        self.server = await asyncio.start_server(self.line, sock=self.port, backlog=512)
        async with asyncio.TaskGroup() as all_:
            for _ in range(WORKERS):
                all_.create_task(self.hire())
            all_.create_task(self.look())


def _who(body: bytes) -> tuple[str, str]:
    """The session and the helper in it, if it is one. They stand before all that an agent has written, and only they are read
    here: a step can have many megabytes."""
    at = body.find(b'"tool_calls"')
    found = dict(reversed(_WHO.findall(body[: at if at > 0 else 4096])))
    return found.get(b"session_id", b"").decode(), found.get(b"agent_id", b"").decode()


def _http(body: bytes, status: str = "200 OK") -> bytes:
    kind = "Content-Type: application/json\r\n" if body else ""
    return (
        f"HTTP/1.1 {status}\r\n{kind}Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )


def header(name: str) -> str:
    return "X-Harness-" + name.replace("_", "-").title()


def _release(config: paths.HarnessPaths) -> str:
    """Which release is installed: its launcher, and when its record was written. That is the last thing an installer writes."""
    launcher = config.home / ".local/bin/harness"
    try:
        real = Path(os.path.realpath(launcher))
        info = (real.parent.parent / "release.json").stat()
    except OSError:
        return ""
    return f"{real.parent.parent.name}-{info.st_mtime_ns}-{info.st_ino}"


def _installed(config: paths.HarnessPaths) -> tuple[str, str]:
    prefix = Path(os.path.realpath(config.home / ".local/bin/harness")).parent.parent
    libraries = [*(prefix / "lib").glob("python*/site-packages")]
    return str(prefix / "bin/python"), str(libraries[0] if libraries else prefix)


_LOADS: Final = "import sys; sys.path.append(sys.argv[1]); "
STAYS: Final = f"{_LOADS}from harness_core.listener import stay; stay()"
TRIES: Final = f"{_LOADS}import harness_core.listener; from harness_core.listener_work import load; load()"  # fmt: skip


def _bound(port: int) -> socket.socket | None:
    line = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    line.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        line.bind(("127.0.0.1", port))
        line.listen(512)
    except OSError:
        line.close()
        return None
    return line


def _port(config: paths.HarnessPaths) -> tuple[socket.socket, Address]:
    """The open port of the one before, the one that the settings name, or a new one if somebody else has taken that."""
    at = address(config.state)
    if at and (given := os.environ.pop(_SOCKET, "")):
        with suppress(OSError, ValueError):
            line = socket.socket(fileno=int(given))
            os.set_inheritable(line.fileno(), False)
            if line.getsockname()[1] == at.port:
                return line, at
    if at:
        for _ in range(30):
            if line := _bound(at.port):
                return line, at
            time.sleep(0.1)
    for _ in range(200):
        port = secrets.choice(PORTS)
        if line := _bound(port):
            new = Address(port, at.key if at else secrets.token_hex(24))
            config.ensure_state_dir(folder(config.state))
            files.atomic_write(folder(config.state) / "address.json", json.dumps(new._asdict()).encode())  # fmt: skip
            if at:
                _settings_follow(config)
            return line, new
    raise HarnessError("listener_no_port")


def _settings_follow(config: paths.HarnessPaths) -> None:
    """The settings of the agents name another port than we have now. Nobody waits for it."""
    import subprocess

    python, library = _installed(config)
    code = f"{_LOADS}from harness_cli.listener import follow; follow()"
    subprocess.Popen(
        [python, "-I", "-S", "-c", code, library],
        **dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL),
        cwd="/",
        start_new_session=True,
    )


def stay() -> None:
    """What the service runs. It ends only if something is wrong, and is begun anew then."""
    from harness_core import listener_work

    config = paths.resolve()
    config.ensure_state_dir(folder(config.state))
    os.chdir("/")
    ours, theirs = socket.socketpair()
    if not os.fork():
        ours.close()
        listener_work.nurse(theirs)
        os._exit(0)
    theirs.close()
    asyncio.run(Front(config, ours).stay())
