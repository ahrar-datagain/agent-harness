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
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Final, NamedTuple, cast

from harness_core import (
    files,
    improve,
    inbox,
    leftovers,
    listener_checks,
    neighbours,
    paths,
    places,
    rules_source,
    said_once,
    scale,
)
from harness_core.errors import HarnessError
from harness_core.listener_cost import HOUR_S, Costs, folder, used_ms
from harness_core.migration_view import Reads, away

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


_NAMED_S: Final = 0.1
"""How long to identify the captains at a prompt, or the edited files when a finished check is waiting."""
ANEW_S: Final = 0.8
_GONE_S: Final = 0.22
"""By then it has its answer. The small program that asks for some providers goes on after 250 ms, and what comes later is lost."""


class Limit(NamedTuple):
    soon: float = 0.012
    """So long an agent waits at most. What isn't ready by then is said at its next step."""
    waits: float = 0.5
    """After so long Claude itself goes on, also if nobody here answers any more."""
    hard: float = 10.0
    """A worker that takes longer is ended, and another one takes its place."""
    tools: str = ""
    """For which tools it is asked. Empty means for all. Before a command nobody may ever have to wait."""
    says: bool = False
    """Whether anything is ever answered. At the end of a turn a text would make the turn go on."""
    late: bool = False
    """Whether what came too late for a step before is said here."""
    holds: float = 0
    """So long it waits at most if a part says that it is worth it. All others go on once that is clear."""


SEND_ONLY: Final = "^mcp__t3-code__t3_thread_send$"
"""An existing approved Codex command keeps this exact matcher and its position."""
OTHER_CALLS: Final = f"{places.MATCHER}|^mcp__t3[-_]code__(tool_call|t3_thread_send_attachments|create_threads)$|^mcp__t3_code__t3_thread_send$"
BEFORE: Final = f"{SEND_ONLY}|{OTHER_CALLS}"

LIMITS: Final[Mapping[str, Limit]] = {
    "PreToolUse": Limit(
        soon=14,
        waits=15,
        hard=20,
        tools=BEFORE,
        says=True,
    ),
    STEP: Limit(says=True, late=True),
    "UserPromptSubmit": Limit(soon=0.02, waits=1, says=True),
    "Stop": Limit(waits=22, hard=60, holds=20),
    "StopFailure": Limit(waits=4),
    "SessionEnd": Limit(soon=0),
    "PostCompact": Limit(soon=0),
}
"""Each event that Claude asks here about. Only where an agent really needs the answer may it wait for longer. Nobody waits for
`SessionEnd` and `PostCompact`, so they are done after the answer."""
_START: Final = Limit(soon=14, waits=20, hard=20, says=True)
ASKS: Final[Mapping[str, Mapping[str, Limit]]] = {
    "claude": {
        "SessionStart": _START,
        "PreCompact": Limit(soon=2, waits=5, says=True),
    },
    "codex": {
        "PostToolUse": Limit(waits=5, says=True, late=True),
        "UserPromptSubmit": Limit(soon=0.02, waits=5, says=True),
        "SessionStart": _START,
        "Stop": Limit(soon=0, waits=5, hard=90),
        "PreToolUse": Limit(
            soon=14,
            waits=15,
            hard=20,
            tools=BEFORE,
            says=True,
        ),
        "SessionEnd": Limit(soon=0, waits=1),
    },
    "antigravity": {
        "PreInvocation": Limit(soon=0.02, waits=5, says=True, late=True),
        "PostToolUse": Limit(waits=5, tools="^(write_file|edit_file)$"),
        "SessionStart": _START,
        "Stop": Limit(soon=0, waits=14, hard=90),
        "PreToolUse": Limit(
            soon=14,
            waits=15,
            hard=20,
            tools=f"^mcp_t3-code_(tool_call|{places.DELEGATE})$",
            says=True,
        ),
    },
}
"""What is asked through a small program (`listener_ask.sh`), because the provider knows nothing else at this event. In Codex a
person approves each entry with its time limit, so `waits` never changes there.

Codex gives `SessionEnd` one second at most. T3 gives Gemini `delegate_task` itself, and which other tool of T3 it is stands in the call."""
STUCK_S: Final = 20
"""If the front itself stands still for so long, it ends, and the service begins it anew."""
WORKERS: Final = 3
MOST: Final = 12
"""While all of them are busy there can be more, up to this number. So slow questions never keep a quick one waiting."""
READ_AT_ONCE: Final = 5
"""So many ends of turns are read at the same time, each by a worker of its own. The others go on unread."""
DECIDES_S: Final = 0.25
"""So long an end of a turn waits at most until it is clear whether it is read. Mostly it takes a few milliseconds."""
CROWD: Final = 100
"""More questions than this never wait for a worker. Whoever asks then gets an empty answer."""
_APART: Final = ("PreToolUse", "PreCompact")
"""What is answered there goes to the provider, and isn't said into the conversation."""
LETTERS: Final = 9_500
"""Claude puts a longer text into a file that nobody reads. What is over it comes with the next step."""
LATE_KEPT_S: Final = 3600
BODY: Final = 64 << 20
LOOKS_S: Final = 2.0
SAVES_S: Final = 60
AGAIN_S: Final = 300
PORTS: Final = range(20_000, 32_000)
"""Below those that a system gives to outgoing connections, so nobody takes ours by chance while it is closed."""

_SOCKET: Final = "HARNESS_LISTENER_SOCKET"
_SOURCE: Final = re.compile(rb'"source"\s*:\s*"(\w+)"')
"""Why a session starts. Only after `resume` the agent still has what it was told. Gemini gives no reason, and there a new
conversation has a new name."""
_GEMINI_BEGINS: Final = re.compile(rb'"invocationNum"\s*:\s*0\b')
_WHO: Final = re.compile(
    rb'"(session_id|agent_id|conversationId)"\s*:\s*"([A-Za-z0-9_-]{1,128})"'
)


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


def answers(at: Address, wait_s: float = 1.0, *, findings: str = "") -> Row | None:
    """What the listener says of itself, or None if nobody answers there."""
    import http.client

    line = http.client.HTTPConnection("127.0.0.1", at.port, timeout=wait_s)
    try:
        path = "findings/" + findings if findings else ""
        line.request("GET", f"/{MARK}/{path}", headers={KEY: at.key})
        said = json.loads(line.getresponse().read())
        return cast(Row, said) if isinstance(said, dict) else None
    except OSError, ValueError, http.client.HTTPException:
        return None
    finally:
        line.close()


@dataclass
class Asked:
    """One question of a hook, and what the parts have said to it so far."""

    event: str
    provider: str
    limit: Limit
    who: tuple[str, str]
    head: bytes
    body: bytes
    texts: list[said_once.Text] = field(default_factory=list[said_once.Text])
    more: Row = field(default_factory=dict[str, Any])
    answered: bool = False
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    looked: asyncio.Event = field(default_factory=asyncio.Event)
    """What they have just edited is known. Nothing that was checked before may be said without it."""
    decided: asyncio.Event = field(default_factory=asyncio.Event)
    """A part has asked for more time, or nobody needs any."""
    held: bool = False
    """It has that time."""
    checked: list[listener_checks.Work] = field(
        default_factory=list[listener_checks.Work]
    )
    thread: str = ""
    """Whose thread it is."""
    window: improve.Window | None = None
    """What this step may show of the text that is being tried (`improve`)."""
    gone: Callable[[], bool] = bool
    """Whether whoever asked has given up meanwhile."""
    news: tuple[str, Reads] = "", []
    went_out: asyncio.Event = field(default_factory=asyncio.Event)


class Worker(NamedTuple):
    pid: int
    reads: asyncio.StreamReader
    writes: asyncio.StreamWriter


class Front:
    def __init__(
        self, config: paths.HarnessPaths, nurse: socket.socket, inherited: set[int]
    ) -> None:
        self.config, self.nurse = config, nurse
        self.idle = asyncio.LifoQueue[Worker]()
        self.waiting = self.there = self.busy = self.reading = 0
        self.jobs = set[asyncio.Task[None]]()
        self.late = defaultdict[tuple[str, str], list[tuple[float, str, str]]](list)
        self.routed = set[tuple[str, str]]()
        self.news = dict[tuple[str, str], tuple[str, Reads]]()
        self.told = said_once.Told(folder(config.state) / "told.json")
        self.said = improve.Said(folder(config.state) / "texts.json")
        self.last = dict[tuple[str, str], float]()
        self.costs = Costs(folder(config.state) / "costs.json")
        self.checks = listener_checks.Checks(self.costs)
        self.inherited = inherited
        self.watcher = None
        if sys.platform == "linux" and Path("/run/systemd/system").is_dir():
            from harness_core.anywhere import Watch

            self.watcher = Watch(config)
        self.began = time.time()
        self.runs = release(config)
        self.asked = 0.0
        self.rules: rules_source.Watch | None = None

    async def hire(self) -> None:
        """A new worker, forked from the program that has everything loaded and does nothing else. Without it nothing works
        here, so this program ends and the service begins anew."""
        self.there += 1
        ours, theirs = socket.socketpair()
        try:
            with theirs:
                socket.send_fds(self.nurse, [b"w"], [theirs.fileno()])
            reads, writes = await asyncio.open_unix_connection(sock=ours, limit=1 << 24)
            async with asyncio.timeout(60):
                pid = int(await reads.readline())
        except TimeoutError, OSError, ValueError:
            os._exit(3)
        self.idle.put_nowait(Worker(pid, reads, writes))

    def begin(self, asked: Asked) -> asyncio.Task[None]:
        job = asyncio.create_task(self.work(asked))
        self.jobs.add(job)

        def over(_: object) -> None:
            self.jobs.discard(job)
            self.reading -= asked.held

        job.add_done_callback(over)
        return job

    async def work(self, asked: Asked) -> None:
        self.waiting += 1
        more = None
        came = "nothing"
        if self.idle.empty() and self.there < MOST:
            more = asyncio.create_task(self.hire())
        try:
            worker = await self.idle.get()
        finally:
            self.waiting -= 1
        before, told, over = used_ms(worker.pid), 0.0, False
        try:
            async with asyncio.timeout(asked.limit.hard):
                worker.writes.write(asked.head + asked.body)
                while line := await worker.reads.readline():
                    row: Row = json.loads(line)
                    if "ready" in row:
                        asked.ready.set()
                        asked.decided.set()
                        continue
                    if "holds" in row:
                        self.reading += not asked.held
                        asked.held = True
                        asked.decided.set()
                        continue
                    if "cut" in row:
                        self.costs.cut(row["cut"])
                        continue
                    if "went" in row:
                        asked.ready.set()
                        await asked.went_out.wait()
                        worker.writes.write(json.dumps(asked.news[1]).encode() + b"\n")
                        asked.news = "", []
                        continue
                    if "end" in row:
                        asked.ready.set()
                        asked.looked.set()
                        asked.decided.set()
                        self.costs.hour()["ms"] += row["end"]
                        over = True
                        if row.get("goes"):
                            break
                        if more:
                            await more
                        if self.idle.qsize() < WORKERS:
                            self.idle.put_nowait(worker)
                            return
                        self.there -= 1
                        worker.writes.close()
                        return
                    late = (
                        "said" in row
                        and asked.answered
                        and asked.limit.says
                        and asked.event not in _APART
                    )
                    came = row["part"]
                    self.costs.part(came, row["ms"], late)
                    told += row["ms"]
                    if "did" in row and asked.window:
                        self.said.step(
                            asked.window, row["did"], row["failed"], len(asked.body)
                        )
                    for request in row.get("checks", []):
                        try:
                            work = self.checks.offer(request, asked.who)
                            if work and asked.limit.says and not asked.answered:
                                asked.checked.append(work)
                        except OSError, TypeError, ValueError:
                            self.checks.count("scan_failed")
                    if "checks" in row:
                        ends = asked.event in ("Stop", "StopFailure")
                        for work in self.checks.visited(asked.who, ends):
                            if (
                                asked.limit.says
                                and not asked.answered
                                and work not in asked.checked
                            ):
                                asked.checked.append(work)
                        asked.looked.set()
                    for said, reads in row.get("found", ()):
                        if not asked.answered:
                            asked.news = said, reads
                        elif reads:
                            self.news[asked.who] = said, reads
                        else:
                            self.late[asked.who].append((time.time(), came, said))
                    if "said" not in row:
                        continue
                    if (
                        late
                        and asked.who[0]
                        and row["said"]
                        and row["part"] not in ("clock", "captains")
                    ):
                        self.late[asked.who].append(
                            (time.time(), row["part"], row["said"])
                        )
                    elif not asked.answered:
                        asked.texts += [(row["part"], row["said"])] if row["said"] else []  # fmt: skip
                        asked.more |= row["more"]
        except TimeoutError, OSError, ValueError:
            print(f"A worker was ended at {asked.event}. The last that came was: {came}.", file=sys.stderr, flush=True)  # fmt: skip
            took = 0.0 if over else max(0.0, used_ms(worker.pid) - before)
            self.costs.part(f"ended after {came}", max(0.0, took - told), False)
            self.costs.hour()["ms"] += took
        with suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        worker.writes.close()
        self.there -= 1
        if self.there < WORKERS:
            await self.hire()

    async def answer(
        self,
        event: str,
        provider: str,
        env: Mapping[str, str],
        body: bytes,
        gone: Callable[[], bool] = bool,
    ) -> bytes:
        began = time.monotonic()
        session, agent = _who(body)
        identity = session or env.get("T3CODE_THREAD_ID", "")
        if identity and provider != "claude":
            identity = f"{provider}:{identity}"
        who = (identity, agent)
        since = began - self.last[who] if who in self.last else None
        if event == "SessionStart" and (why := _SOURCE.search(body)) and why[1] != b"resume":  # fmt: skip
            self.told.begins(who)
        known = LIMITS if provider == "claude" and event in LIMITS else ASKS.get(provider, {})  # fmt: skip
        limit = known.get(event, Limit())
        begins = event == "UserPromptSubmit" or bool(
            _GEMINI_BEGINS.search(body, 0, 4096)
        )
        news = self.news.pop(who, None) if limit.late or begins else None
        soon = ANEW_S if begins and news else limit.soon
        if begins or self.waiting >= CROWD:
            news = None
        head: Row = dict(
            event=event,
            provider=provider,
            env=env,
            n=len(body),
            since=since,
            goes_on=who in self.told.of,
            deadline=began + (0.8 * DECIDES_S if limit.holds else soon),
            reads=self.reading < READ_AT_ONCE,
            news=bool(news),
        )
        window = self.said.open.get(who) if event in (STEP, "PostToolUse") else None
        if window:
            head["looks"] = self.said.trial
        asked = Asked(event, provider, limit, who, json.dumps(head).encode() + b"\n", body, gone=gone, thread=env.get("T3CODE_THREAD_ID") or identity, window=window, news=news or ("", []))  # fmt: skip
        late = True
        checked = ""
        says_checks = limit.says and event not in _APART
        if self.waiting < CROWD:
            self.begin(asked)
            if limit.holds:
                with suppress(TimeoutError):
                    async with asyncio.timeout(DECIDES_S):
                        await asked.decided.wait()
            elif soon:
                with suppress(TimeoutError):
                    async with asyncio.timeout(soon):
                        await asked.ready.wait()
                        late = False
            if late and event in ("UserPromptSubmit", "PreInvocation") and "routed" not in asked.more and not asked.looked.is_set():  # fmt: skip
                with suppress(TimeoutError):
                    async with asyncio.timeout(began + _NAMED_S - time.monotonic()):
                        await asked.ready.wait()
            if limit.holds and asked.held:
                with suppress(TimeoutError):
                    async with asyncio.timeout(began + limit.holds - time.monotonic()):
                        await asked.ready.wait()
            if says_checks and not asked.looked.is_set() and self.checks.holds(who):
                with suppress(TimeoutError):
                    async with asyncio.timeout(began + _NAMED_S - time.monotonic()):
                        await asked.looked.wait()
        asked.answered = True
        if asked.checked:
            checked = await self.checks.replies(
                asked.checked, began + limit.soon, began + _GONE_S
            )
        if says_checks and not checked and self.checks.holds(who):
            self.checks.count("passed_by")
        hour = self.costs.hour()
        elapsed = (time.monotonic() - began) * 1000
        if not asked.held:
            hour["waited"] += elapsed
        kind = f"{event} read" if asked.held else event
        waits = hour.setdefault("waits", {}).setdefault(kind, [0, 0.0])
        waits[0] += 1
        waits[1] += elapsed
        if limit.late:
            hour["steps"] += 1
            hour["late"] += late
        self.last[who] = time.monotonic()
        said = self.reply(asked, checked)
        asked.went_out.set()
        return said

    def reply(self, asked: Asked, checked: str = "") -> bytes:
        """The one way out for everything that a hook says, on every provider."""
        texts, rest = asked.texts, asked.more
        if not rest.pop("go_on", False) and not asked.limit.says:
            texts, rest = [], {}
        routed = rest.pop("routed", None)
        if asked.limit.says and asked.event not in _APART and asked.who[0]:
            late = self.late.pop(asked.who, [])
            if routed is not None:
                if routed:
                    self.routed.add(asked.who)
                else:
                    self.routed.discard(asked.who)
            if routed is not None or asked.event in (
                "SessionStart",
                "UserPromptSubmit",
            ):
                late = [one for one in late if one[1] != "captains"]
            if asked.who in self.routed:
                late = [
                    one
                    for one in late
                    if one[1] not in said_once.HELPS
                    and not (one[1] == "scale" and one[2].startswith(scale.PLAN))
                ]
            texts = [(part, text) for _, part, text in late] + texts
        texts = [(part, rules_source.current(self.config, text) if part == "leads" else text) for part, text in texts]  # fmt: skip
        if asked.news[0]:
            texts = [("notices", asked.news[0]), *texts]
        if asked.event == "PreToolUse" and asked.provider == "antigravity" and texts:
            self.late[asked.who] += [(time.time(), *one) for one in texts if asked.who[0]]  # fmt: skip
            texts = []
        if checked:
            texts = [*texts, ("checks", checked)]
        if texts and asked.event not in _APART:
            if asked.who[0] and asked.gone():
                if not asked.limit.says:
                    return b""
                now = time.time()
                unread = [(now, *one) for one in texts if one[0] != said_once.CLOCK and one[1] != asked.news[0]]  # fmt: skip
                self.late[asked.who] = unread + self.late[asked.who]
                asked.news = "", []
                return b""
            turn = asked.event == "UserPromptSubmit"
            now, room = time.time(), LETTERS if asked.who[0] else float("inf")
            size = partial(self.said.size, asked.who, asked.thread, now=now)
            told, held = self.told.says(asked.who, texts, now, turn, room, size)
            if held:
                self.late[asked.who] = [(now, *one) for one in held]
            texts = self.said.lets(asked.who, asked.thread, told, now)
            self.told.left_out(asked.who, told, texts)
        if asked.provider == "antigravity":
            apart = [[text for part, text in texts if (part == "checks") is own] for own in (False, True)]  # fmt: skip
            out: Row = {one: rest[one] for one in ("decision", "overwrite") if one in rest}  # fmt: skip
            for said in filter(None, map("\n\n".join, apart)):
                out.setdefault("injectSteps", []).extend(inbox.context(asked.event, True, said)["injectSteps"])  # fmt: skip
            return json.dumps(out).encode()
        said = "\n\n".join(text for _, text in texts)
        if asked.event == "PreCompact":
            return said.encode()
        if said:
            rest["hookSpecificOutput"] = {
                "hookEventName": asked.event,
                **(rest.get("hookSpecificOutput") or {}),
                "additionalContext": said,
            }
        elif inside := rest.pop("hookSpecificOutput", None):
            rest["hookSpecificOutput"] = {"hookEventName": asked.event, **inside}
        return json.dumps(rest).encode() if rest else b""

    async def line(
        self, reads: asyncio.StreamReader, writes: asyncio.StreamWriter
    ) -> None:
        """One connection. Claude keeps it open and asks again and again. Whoever asks how things stand reads the numbers next,
        so they are of this moment."""
        with suppress(OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):  # fmt: skip
            while True:
                top, *rows = (await reads.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")  # fmt: skip
                way, path, _ = top.split(" ", 2)
                heads = {
                    name.strip().lower(): value.strip()
                    for name, _, value in (row.partition(":") for row in rows)
                }
                size = int(heads.get("content-length") or 0)
                _, mark, event, provider, *_ = f"{path}///".split("/")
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
                        out = await self.answer(event, provider or "claude", env, body, reads.at_eof)  # fmt: skip
                    elif way == "GET" and event == "findings":
                        rows = await self.checks.findings(provider)
                        out = json.dumps({"findings": rows}).encode()
                    else:
                        self.costs.save()
                        out = json.dumps(self.stands()).encode()
                    writes.write(_http(out))
                    await writes.drain()
                finally:
                    self.busy -= 1
        writes.close()

    def stands(self) -> Row:
        return {"pid": os.getpid(), "since": self.began, "release": self.runs, "idle": self.idle.qsize()}  # fmt: skip

    async def look(self) -> None:
        """Every two seconds: whether there is a new release, and what is to be written down or thrown away. An SSH child
        already given to a run can outlive the observer and this process image, and an exit status is never taken from a newly
        started check. An unavailable observer must not interrupt hooks or the next release. The general rules reach every
        machine by themselves, right after somebody has changed them. What hangs (`leftovers`) can be gone in the same moment.
        Once an hour a worker looks whether somebody has to hear of what is broken here."""
        from harness_core import limits_read

        limits: asyncio.Task[None] | None = None
        next_limits = again = 0.0
        saved = tried = time.monotonic()
        with suppress(OSError, HarnessError):
            neighbours.wakes_at(self.config.state, time.time())
        while True:
            faulthandler.dump_traceback_later(STUCK_S, exit=True)
            await asyncio.sleep(LOOKS_S)
            now = time.monotonic()
            self.checks.overdue(now)
            _reap(self.inherited)
            if self.watcher is not None:
                with suppress(OSError, HarnessError, RuntimeError):
                    await asyncio.to_thread(self.watcher.tick)
            with suppress(OSError):
                alarm = neighbours.alarm(self.config.state)
                due = alarm.stat().st_mtime
                look_is_under_way = due == 0
                if due <= time.time() and (not look_is_under_way or now >= again):
                    os.utime(alarm, (0, 0))
                    again = now + AGAIN_S
                    await asyncio.to_thread(away, "from harness_core.handed import came; came()")  # fmt: skip
            full = now - saved > SAVES_S
            if now >= next_limits and (limits is None or limits.done()):
                next_limits = now + SAVES_S / 2
                limits = asyncio.create_task(
                    asyncio.to_thread(limits_read.tend, self.config)
                )
            with suppress(OSError, HarnessError):
                self.rules = await asyncio.to_thread(rules_source.follow, self.config, self.rules, full)  # fmt: skip
            if full:
                saved = now
                self.tidy()
                with suppress(OSError, HarnessError):
                    self.costs.save()
                    if self.said.follow(self.config.state):
                        self.told.again()
                    self.told.save()
                    self.said.save()
                with suppress(OSError, HarnessError):
                    await asyncio.to_thread(leftovers.look, self.config.state)
                if self.waiting < CROWD and self.hour_is_over():
                    head = json.dumps({"event": "Hour", "provider": "", "env": {}, "n": 2}).encode()  # fmt: skip
                    self.begin(Asked("Hour", "", Limit(), ("", ""), head + b"\n", b"{}", answered=True))  # fmt: skip
            new = release(self.config)
            if new and new != self.runs and now >= tried:
                await asyncio.sleep(LOOKS_S / 2)
                if new == release(self.config) and not await self.change_over():
                    tried = now + 60

    def hour_is_over(self) -> bool:
        """Start a look an hour after the listener's last one. The disk timer runs only part of it.

        The first mark starts the wait. If the disk is full, remember the start in this process."""
        now, mark = time.time(), folder(self.config.state) / "hour"
        last = [self.asked]
        with suppress(OSError):
            last.append(mark.stat().st_mtime)
        if any(0 <= now - start < HOUR_S for start in last):
            return False
        try:
            mark.touch(0o600)
        except OSError:
            self.asked = now
        return any(last)

    def tidy(self) -> None:
        self.told.tidy(time.time())
        old = time.time() - LATE_KEPT_S
        for who in [who for who, texts in self.late.items() if texts[-1][0] < old]:
            del self.late[who]
        old = time.monotonic() - LATE_KEPT_S
        self.checks.tidy(old)
        for who in [who for who, at in self.last.items() if at < old]:
            del self.last[who]
            self.routed.discard(who)
            self.news.pop(who, None)
        if time.time() - self.began > LATE_KEPT_S:
            self.said.tidy(self.last)

    async def change_over(self) -> bool:
        """Go on as the release that is installed now. It is tried first, so a broken one never takes the place of this. While
        the observer closes, questions are still answered, so idle connections have a chance to close. From then on nobody is
        let in: whoever comes waits in the open port for the new one. Whoever is in already is still answered, also if their
        question is only on its way."""
        python, library = _installed(self.config)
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
        if self.watcher is not None:
            await asyncio.to_thread(self.watcher.close)
        self.server.get_loop().remove_reader(self.port.fileno())
        for _ in range(20):
            await asyncio.sleep(0.05)
            if not self.jobs and not self.busy:
                break
        await self.end_checks()
        self.write_down()
        os.set_inheritable(self.port.fileno(), True)
        os.environ[_SOCKET] = str(self.port.fileno())
        faulthandler.cancel_dump_traceback_later()
        os.execv(python, [python, "-I", "-S", "-c", STAYS, library])

    def write_down(self) -> None:
        """All that is only in here, for whoever goes on after this."""
        with suppress(OSError, HarnessError):
            self.costs.save()
            self.told.save()
            self.said.save()
            texts = [[*who, *one] for who, rows in self.late.items() for one in rows]
            files.atomic_write(folder(self.config.state) / "late.json", json.dumps(texts).encode())  # fmt: skip

    async def end_checks(self) -> None:
        self.checks.stop()
        if self.checks.active:
            await asyncio.wait(
                [w.running for w in self.checks.active if w.running], timeout=3
            )

    async def ends(self) -> None:
        if self.watcher is not None:
            await asyncio.to_thread(self.watcher.close)
        await self.end_checks()
        self.write_down()
        os._exit(0)

    async def stay(self) -> None:
        """A release from before didn't name the part in `late.json`. Questions come from the first moment on, and until a
        worker is there they wait, each as long as its agent does."""
        asyncio.get_running_loop().add_signal_handler(
            signal.SIGTERM, lambda: self.jobs.add(asyncio.create_task(self.ends()))
        )
        self.port, self.at = _port(self.config)
        prepare_client(self.config, self.at)
        self.costs.load()
        self.told.load()
        self.said.load()
        with suppress(OSError, HarnessError):
            if self.said.follow(self.config.state):
                self.told.again()
        file = folder(self.config.state) / "late.json"
        with suppress(OSError, ValueError, HarnessError):
            for session, agent, at, *part, text in json.loads(file.read_bytes()):
                named = str(part[0]) if part else ""
                self.late[session, agent].append((at, named, text))
        file.unlink(missing_ok=True)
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
    whose = found.get(b"session_id") or found.get(b"conversationId", b"")
    return whose.decode(), found.get(b"agent_id", b"").decode()


def _http(body: bytes, status: str = "200 OK") -> bytes:
    kind = "Content-Type: application/json\r\n" if body else ""
    return (
        f"HTTP/1.1 {status}\r\n{kind}Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )


def header(name: str) -> str:
    return "X-Harness-" + name.replace("_", "-").title()


def release(config: paths.HarnessPaths) -> str:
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


def client(state: Path) -> Path:
    """The small program that asks for a hook which has to be one. An entry of Codex names it, so it never has another place."""
    return folder(state) / "ask"


def prepare_client(config: paths.HarnessPaths, at: Address) -> None:
    beside = client(config.state)
    code = Path(__file__).with_name("listener_ask.sh").read_bytes()
    for path, data in (
        (beside.with_name("address"), f"{at.port} {at.key}\n".encode()),
        (beside, code),
    ):
        if not path.is_file() or path.read_bytes() != data:
            files.atomic_write(path, data)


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


def _reap(inherited: set[int]) -> None:
    """Forget the previous listener's children only when they have exited."""
    for pid in tuple(inherited):
        with suppress(ChildProcessError):
            if not os.waitpid(pid, os.WNOHANG)[0]:
                continue
        inherited.remove(pid)


def stay() -> None:
    """What the service runs. It ends only if something is wrong, and is begun anew then. Immediately after `exec` there are no
    new workers, no new checks and nobody who waits for a child, so dead children are taken away here, before the nurse
    starts."""
    from harness_core import leftovers, listener_work

    inherited: set[int] = set()
    if _SOCKET in os.environ:
        with suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        inherited.update(leftovers.children(os.getpid()))
    config = paths.resolve()
    config.ensure_state_dir(folder(config.state))
    os.chdir("/")
    ours, theirs = socket.socketpair()
    if not os.fork():
        ours.close()
        listener_work.nurse(theirs)
        os._exit(0)
    theirs.close()
    asyncio.run(Front(config, ours, inherited).stay())
