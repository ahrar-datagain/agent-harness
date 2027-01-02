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
from weakref import WeakValueDictionary

from harness_core import (
    claim_scope,
    files,
    improve,
    inbox,
    leftovers,
    listener_checks,
    neighbours,
    paths,
    pictures,
    places,
    rules_source,
    said_once,
    unsaid,
)
from harness_core.errors import HarnessError
from harness_core.listener_cost import HOUR_S, Costs, folder, used_ms
from harness_core.migration_view import Reads, away

type Row = dict[str, Any]

MARK: Final = "agent-harness-listener-v1"
KEY: Final = "X-Harness-Key"
PASSES: Final = (
    "T3CODE_THREAD_ID",
    "HARNESS_RADAR",
    "CLAUDE_CONFIG_DIR",
    "T3CODE_HOME",
)
STEP: Final = "PostToolBatch"


_NAMED_S: Final = 0.1
ANEW_S: Final = 0.8
_GONE_S: Final = 0.22


class Limit(NamedTuple):
    soon: float = 0.012
    waits: float = 0.5
    hard: float = 10.0
    tools: str = ""
    says: bool = False
    late: bool = False


SEND_ONLY: Final = "^mcp__t3-code__t3_thread_send$"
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
    "Stop": Limit(waits=4),
    "StopFailure": Limit(waits=4),
    "SessionEnd": Limit(soon=0),
    "PostCompact": Limit(soon=0),
}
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
        "Stop": Limit(soon=0, waits=5),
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
        "PostToolUse": Limit(waits=5, tools="^(write_file|edit_file|view_file|client_view_file|read_file|run_command|mcp_t3-code_tool_call)$"),
        "SessionStart": _START,
        "Stop": Limit(soon=0, waits=14),
        "PreToolUse": Limit(
            soon=14,
            waits=15,
            hard=20,
            tools=f"^(mcp_t3-code_(tool_call|{places.DELEGATE})|call_mcp_tool)$",
            says=True,
        ),
    },
}
STUCK_S: Final = 20
WORKERS: Final = 3
MOST: Final = 12
CROWD: Final = 100
_APART: Final = ("PreToolUse", "PreCompact")
LETTERS: Final = 9_500
LATE_KEPT_S: Final = 3600
BODY: Final = 64 << 20
LOOKS_S: Final = 2.0
SAVES_S: Final = 60
AGAIN_S: Final = 300
PORTS: Final = range(20_000, 32_000)

_SOCKET: Final = "HARNESS_LISTENER_SOCKET"
_SOURCE: Final = re.compile(rb'"source"\s*:\s*"(\w+)"')
_GEMINI_BEGINS: Final = re.compile(rb'"invocationNum"\s*:\s*0\b')
_WHO: Final = re.compile(rb'"(session_id|agent_id|conversationId)"\s*:\s*"([A-Za-z0-9_-]{1,128})"')


class Address(NamedTuple):
    port: int
    key: str


def address(state: Path) -> Address | None:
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
    event: str
    provider: str
    limit: Limit
    who: tuple[str, str]
    head: bytes
    body: bytes
    began: float = 0
    texts: list[said_once.Text] = field(default_factory=list[said_once.Text])
    more: Row = field(default_factory=dict[str, Any])
    answered: bool = False
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    looked: asyncio.Event = field(default_factory=asyncio.Event)
    checked: list[listener_checks.Work] = field(default_factory=list[listener_checks.Work])
    thread: str = ""
    window: improve.Window | None = None
    gone: Callable[[], bool] = bool
    news: tuple[str, Reads] = "", []
    went_out: asyncio.Event = field(default_factory=asyncio.Event)
    map_if_slow: str | None = None
    superseded: bool = False
    startup: str | None = None


class Worker(NamedTuple):
    pid: int
    reads: asyncio.StreamReader
    writes: asyncio.StreamWriter


@dataclass
class _Edits:
    asked: float
    began: int
    done: asyncio.Future[str]
    scope: str = ""
    saved: int = 0
    earlier: tuple[str, int, int] | None = None

    def interrupted(self, current: _Edits | None) -> tuple[str, int, int] | None:
        if current is None or self.done.done():
            return None
        pending = (self.scope, self.began, self.saved) if self.scope else self.earlier
        if current is self:
            return pending
        if pending and current.scope in ("", pending[0]) and self.asked < current.asked and self.began < current.began:
            current.earlier = pending
        return None


@dataclass
class _Compaction:
    started: bool = False
    reported_at: float = 0
    used: bool = False
    kept: set[str] = field(default_factory=set[str])


def _bind(provider: str, body: bytes) -> claim_scope.Bound:
    from harness_core import listener_work, radar

    return claim_scope.at_entry(radar.edit_folders(listener_work.edit_calls(provider, body)))


def _edit_head(head: Row, body: bytes, bound: claim_scope.Bound) -> bytes:
    from harness_core import listener_work

    head["claim_origins"] = listener_work.claim_origins(head["provider"], body, bound)
    return json.dumps(head).encode() + b"\n"


class Front:
    def __init__(self, config: paths.HarnessPaths, nurse: socket.socket, inherited: set[int]) -> None:
        self.config, self.nurse = config, nurse
        self.idle = asyncio.LifoQueue[Worker]()
        self.waiting = self.there = self.busy = 0
        self.jobs = set[asyncio.Task[None]]()
        self.edits: dict[tuple[tuple[str, str], str, str], _Edits] = {}
        self.late = defaultdict[tuple[str, str], list[tuple[float, str, str]]](list)
        self.routed = set[tuple[str, str]]()
        self.prompts = WeakValueDictionary[said_once.Who, Asked]()
        self.summary = dict[said_once.Who, float]()
        self.compacting = dict[said_once.Who, _Compaction]()
        self.news = dict[tuple[str, str], tuple[str, Reads]]()
        self.told = said_once.Told(folder(config.state) / "told.json")
        self.said = improve.Said(folder(config.state) / "texts.json")
        self.last = dict[tuple[str, str], float]()
        self.started = dict[said_once.Who, str]()
        self.costs = Costs(folder(config.state) / "costs.json")
        self.checks = listener_checks.Checks(self.costs)
        self.inherited = inherited
        self.watcher = None
        if sys.platform == "linux" and Path("/run/systemd/system").is_dir():
            from harness_core.anywhere import Watch

            self.watcher = Watch(config)
        self.began = time.time()
        self.runs = release(config)
        self.pictures = pictures.Pictures(config.state)
        self.asked = 0.0
        self.rules: rules_source.Watch | None = None

    async def hire(self) -> None:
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
        job.add_done_callback(self.jobs.discard)
        return job

    async def _prepare(self, asked: Asked, head: Row, bound: claim_scope.Bound) -> None:
        self.waiting += 1
        try:
            asked.head = await asyncio.to_thread(_edit_head, head, asked.body, bound)
        finally:
            self.waiting -= 1
        self.begin(asked)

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
        edit = (asked.who, asked.thread, "")
        batch: _Edits | None = None
        resume = None
        try:
            async with asyncio.timeout(asked.limit.hard):
                worker.writes.write(asked.head + asked.body)
                while line := await worker.reads.readline():
                    row: Row = json.loads(line)
                    if "editing" in row and batch is None:
                        batch = _Edits(asked.began, row["began"], asyncio.get_running_loop().create_future())
                        edit = asked.who, asked.thread, row["editing"]
                        if edit not in self.edits or self.edits[edit].asked < asked.began:
                            self.edits[edit] = batch
                        continue
                    if "claims_progress" in row and batch is not None:
                        batch.saved = row["claims_progress"]
                        continue
                    if "same_batch" in row and batch is not None:
                        newer = self.edits.get(edit)
                        batch.scope = row["same_batch"]
                        saved = newer and newer.asked > asked.began and newer.began > batch.began and await asyncio.shield(newer.done) == batch.scope
                        if saved:
                            batch.scope = ""
                        worker.writes.write(b"1\n" if saved else b"0\n")
                        continue
                    if "ready" in row:
                        asked.ready.set()
                        continue
                    if "map_if_slow" in row:
                        if not asked.answered:
                            asked.map_if_slow = row["map_if_slow"]
                        continue
                    if "cut" in row:
                        self.costs.cut(row["cut"], row.get("timing"))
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
                    late = "said" in row and asked.answered and asked.limit.says and asked.event not in _APART
                    came = row["part"]
                    if batch is not None and not batch.done.done() and "claims_saved" in row:
                        if not row["claims_saved"] and batch.earlier and batch.scope == batch.earlier[0]:
                            resume = batch.interrupted(self.edits.get(edit))
                        batch.done.set_result(batch.scope if row["claims_saved"] else "")
                    self.costs.part(came, row["ms"], late)
                    told += row["ms"]
                    if "did" in row and asked.window:
                        self.said.step(asked.window, row["did"], row["failed"], len(asked.body))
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
                            if asked.limit.says and not asked.answered and work not in asked.checked:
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
                    if page := row.get("page"):
                        if not row["said"]:
                            self._read(asked, page)
                            continue
                        if self._stale(asked):
                            continue
                        row["part"] = page
                    if came in ("rules", "skills") and asked.provider == "antigravity" and asked.event == "PostToolUse":
                        late = True
                    if late and asked.who[0] and row["said"] and row["part"] not in ("clock", "captains"):
                        self.late[asked.who].append((time.time(), row["part"], row["said"]))
                    elif not asked.answered:
                        asked.texts += [(row["part"], row["said"])] if row["said"] else []
                        asked.more |= row["more"]
        except (TimeoutError, OSError, ValueError) as exc:
            if isinstance(exc, TimeoutError) and batch is not None:
                resume = batch.interrupted(self.edits.get(edit))
            print(f"A worker was ended at {asked.event}. The last that came was: {came}.", file=sys.stderr, flush=True)
            took = 0.0 if over else max(0.0, used_ms(worker.pid) - before)
            self.costs.part(f"ended after {came}", max(0.0, took - told), False)
            self.costs.hour()["ms"] += took
        finally:
            if batch is not None:
                if not batch.done.done():
                    batch.done.set_result("")
                if self.edits.get(edit) is batch:
                    del self.edits[edit]
                    if resume:
                        head = json.loads(asked.head) | {"remaining_claims": resume}
                        self.begin(
                            Asked("remaining claims", asked.provider, asked.limit, asked.who, json.dumps(head).encode() + b"\n", asked.body, answered=True)
                        )
        with suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        worker.writes.close()
        self.there -= 1
        if self.there < WORKERS:
            await self.hire()

    def _stale(self, asked: Asked) -> bool:
        return asked.began < self.summary.get(asked.who, 0) or asked.event == "SessionStart" and asked.superseded

    def _read(self, asked: Asked, page: str) -> None:
        current = self.compacting.get(asked.who)
        if current and 0 < current.reported_at < asked.began:
            if not current.started:
                current.kept.add(page)
        elif asked.began < self.summary.get(asked.who, 0):
            return
        self.told.read(asked.who, page, time.time())

    def _retained(self, who: said_once.Who, current: _Compaction) -> None:
        if current.started:
            now = time.time()
            for page in current.kept:
                self.told.read(who, page, now)
            current.kept.clear()

    async def _post(self, who: said_once.Who, began: float, summary: str) -> None:
        from harness_core import skill_advice

        current = self.compacting.get(who)
        if current and current.started and current.reported_at and not current.used:
            return
        if not current or not current.started or current.reported_at:
            current = self.compacting[who] = _Compaction()
        current.reported_at = began
        if summary:
            kept = await asyncio.to_thread(skill_advice.retained, self.config.home, summary)
            if self.compacting.get(who) is current:
                current.kept.update(kept)
                self._retained(who, current)

    def _context(self, who: said_once.Who, event: str, body: bytes, began: float) -> None:
        current = self.compacting.get(who)
        if event != "SessionStart":
            if not current:
                return
            if event in ("PreCompact", "SessionEnd"):
                del self.compacting[who]
            elif current.started:
                current.used = True
            elif event not in (STEP, "PreToolUse"):
                del self.compacting[who]
            elif not current.used:
                self.compacting[who] = _Compaction(reported_at=current.reported_at, used=True)
            return
        if not (why := _SOURCE.search(body)) or why[1] == b"resume":
            self.compacting.pop(who, None)
            return
        if why[1] == b"compact" and current and current.started and not current.used:
            return
        self.compacting.pop(who, None)
        kept = [one for one in self.late.pop(who, ()) if not one[1].startswith(said_once.SKILL)]
        if kept:
            self.late[who] = kept
        self.summary[who] = began
        self.told.begins(who)
        if why[1] == b"compact":
            if not current or current.started:
                current = _Compaction()
            current.started, current.used = True, False
            self.compacting[who] = current
            self._retained(who, current)

    async def answer(
        self,
        event: str,
        provider: str,
        env: Mapping[str, str],
        body: bytes,
        gone: Callable[[], bool] = bool,
    ) -> bytes:
        if provider == "antigravity" and event == "PreToolUse" and b"call_mcp_tool" in body and b"t3-code" not in body:
            return b"{}"
        began = time.monotonic()
        received = time.time_ns()
        post = provider == "claude" and event == "PostCompact"
        session, agent, summary = _reported(body) if post else (*_who(body), "")
        identity = session or env.get("T3CODE_THREAD_ID", "")
        if identity and provider != "claude":
            identity = f"{provider}:{identity}"
        who = (identity, agent)
        since = began - self.last[who] if who in self.last else None
        if post and session:
            await self._post(who, began, summary)
        elif identity and not post:
            self._context(who, event, body, began)
        skills = self.told.learned(who)
        skills.update(part.removesuffix(".end") for _, part, _ in self.late.get(who, ()) if part.startswith(said_once.SKILL))
        known = LIMITS if provider == "claude" and event in LIMITS else ASKS.get(provider, {})
        limit = known.get(event, Limit())
        begins = event == "UserPromptSubmit" or bool(_GEMINI_BEGINS.search(body, 0, 4096))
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
            skills=sorted(skills),
            deadline=began + soon,
            news=bool(news),
        )
        edit = event in (STEP, "PostToolUse")
        window = self.said.open.get(who) if edit else None
        if window:
            head["looks"] = self.said.trial
        if edit:
            head["claim_began"] = received
        bound = await asyncio.to_thread(_bind, provider, body) if edit else None
        header = b"" if edit else json.dumps(head).encode() + b"\n"
        asked = Asked(
            event,
            provider,
            limit,
            who,
            header,
            body,
            began=began,
            gone=gone,
            thread=env.get("T3CODE_THREAD_ID") or identity,
            window=window,
            news=news or ("", []),
        )
        if event in ("SessionStart", "SessionEnd"):
            self.started.pop(who, None)
        if event == "SessionEnd":
            for key in list(self.edits):
                if key[:2] == (who, asked.thread):
                    del self.edits[key]
        if identity and (event in ("SessionStart", "UserPromptSubmit") or event == "PreInvocation" and _GEMINI_BEGINS.search(body)):
            if previous := self.prompts.get(who):
                previous.superseded = True
                if previous.map_if_slow is not None:
                    previous.ready.set()
            self.prompts[who] = asked
            if kept := [one for one in self.late.pop(who, ()) if one[1] != "captains"]:
                self.late[who] = kept
        await self.pictures.step(identity, event, body)
        late = True
        checked = ""
        says_checks = limit.says and event not in _APART
        if self.waiting < CROWD:
            if bound is not None:
                job = asyncio.create_task(self._prepare(asked, head, bound))
                self.jobs.add(job)
                job.add_done_callback(self.jobs.discard)
            else:
                self.begin(asked)
            if soon:
                with suppress(TimeoutError):
                    async with asyncio.timeout(began + soon - time.monotonic() if edit else soon):
                        await asked.ready.wait()
                        late = False
            if late and event in ("UserPromptSubmit", "PreInvocation") and "routed" not in asked.more and not asked.looked.is_set():
                with suppress(TimeoutError):
                    async with asyncio.timeout(began + _NAMED_S - time.monotonic()):
                        await asked.ready.wait()
                if asked.map_if_slow is not None and "routed" not in asked.more and not asked.superseded and not gone():
                    with suppress(TimeoutError):
                        async with asyncio.timeout(began + ANEW_S - time.monotonic()):
                            await asked.ready.wait()
            if says_checks and not asked.looked.is_set() and self.checks.holds(who):
                with suppress(TimeoutError):
                    async with asyncio.timeout(began + _NAMED_S - time.monotonic()):
                        await asked.looked.wait()
        asked.answered = True
        if asked.checked:
            checked = await self.checks.replies(asked.checked, began + limit.soon, began + _GONE_S)
        if says_checks and not checked and self.checks.holds(who):
            self.checks.count("passed_by")
        if limit.says and (event in ("SessionStart", "UserPromptSubmit") or event == "PreInvocation" and _GEMINI_BEGINS.search(body)):
            with unsaid.noted("rules"):
                async with asyncio.timeout(_NAMED_S):
                    asked.startup = await asyncio.to_thread(rules_source.startup, self.config)
        hour = self.costs.hour()
        elapsed = (time.monotonic() - began) * 1000
        hour["waited"] += elapsed
        waits = hour.setdefault("waits", {}).setdefault(event, [0, 0.0])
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
        texts, rest = asked.texts, asked.more
        if not asked.limit.says:
            texts, rest = [], {}
        stale = self._stale(asked)
        if stale:
            texts = [one for one in texts if not one[0].startswith(said_once.SKILL)]
        routed = rest.pop("routed", None)
        if asked.superseded:
            texts = [one for one in texts if one[0] != "captains"]
        elif routed is None and asked.map_if_slow is not None:
            routed = False
            if asked.map_if_slow and not asked.gone():
                texts = [("picture", asked.map_if_slow), *texts]
        if asked.limit.says and asked.event not in _APART and asked.who[0] and not asked.superseded and not stale:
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
                late = [one for one in late if one[1] not in said_once.HELPS]
            texts = [(part, text) for _, part, text in late] + texts
        texts = [(part, rules_source.current(self.config, text) if part == "leads" else text) for part, text in texts]
        if asked.news[0]:
            texts = [("notices", asked.news[0]), *texts]
        if asked.event == "PreToolUse" and asked.provider == "antigravity" and texts:
            self.late[asked.who] += [(time.time(), *one) for one in texts if asked.who[0]]
            texts = []
        if checked:
            texts = [*texts, ("checks", checked)]
        if texts and asked.event not in _APART:
            if asked.who[0] and asked.gone():
                now = time.time()
                unread = [(now, *one) for one in texts if one[0] not in (said_once.CLOCK, "captains") and one[1] != asked.news[0]]
                if unread:
                    self.late[asked.who] = unread + self.late[asked.who]
                asked.news = "", []
                return b""
            turn = asked.event == "UserPromptSubmit"
            now, room = time.time(), LETTERS if asked.who[0] else float("inf")
            size = partial(self.said.size, asked.who, asked.thread, now=now)
            told, held = self.told.says(asked.who, texts, now, turn, room, size)
            if held:
                self.late[asked.who] = [(now, *one) for one in held] + self.late[asked.who]
            texts = self.said.lets(asked.who, asked.thread, told, now)
            self.told.left_out(asked.who, told, texts)
        if asked.startup is not None and not stale and not asked.superseded and not asked.gone():
            mark = rules_source.digest(asked.startup.encode())
            if asked.startup and self.started.get(asked.who) != mark:
                texts = [("rules", asked.startup), *texts]
            if asked.who[0]:
                self.started[asked.who] = mark
        if asked.provider == "antigravity":
            apart = [[text for part, text in texts if (part == "checks") is own] for own in (False, True)]
            out: Row = {one: rest[one] for one in ("decision", "overwrite") if one in rest}
            for said in filter(None, map("\n\n".join, apart)):
                out.setdefault("injectSteps", []).extend(inbox.context(asked.event, True, said)["injectSteps"])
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

    async def line(self, reads: asyncio.StreamReader, writes: asyncio.StreamWriter) -> None:
        with suppress(OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            while True:
                top, *rows = (await reads.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
                way, path, _ = top.split(" ", 2)
                heads = {name.strip().lower(): value.strip() for name, _, value in (row.partition(":") for row in rows)}
                size = int(heads.get("content-length") or 0)
                _, mark, event, provider, *_ = f"{path}///".split("/")
                known = secrets.compare_digest(heads.get(KEY.lower(), "").encode(), self.at.key.encode())
                if not known or mark != MARK or not 0 <= size <= BODY:
                    writes.write(_http(b"", "404 Not Found"))
                    break
                self.busy += 1
                try:
                    body = await reads.readexactly(size)
                    if way == "POST" and event.isalpha():
                        env = {one: heads.get(header(one).lower(), "") for one in PASSES}
                        out = await self.answer(event, provider or "claude", env, body, reads.at_eof)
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
        return {"pid": os.getpid(), "since": self.began, "release": self.runs, "idle": self.idle.qsize()}

    async def look(self) -> None:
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
                    await asyncio.to_thread(away, "from harness_core.handed import came; came()")
            full = now - saved > SAVES_S
            if now >= next_limits and (limits is None or limits.done()):
                next_limits = now + SAVES_S / 2
                limits = asyncio.create_task(asyncio.to_thread(limits_read.tend, self.config))
            with suppress(OSError, HarnessError):
                self.rules = await asyncio.to_thread(rules_source.follow, self.config, self.rules, full)
            if full:
                saved = now
                self.tidy()
                hour = self.waiting < CROWD and self.hour_is_over()
                await self.pictures.sweep(hour)
                with suppress(OSError, HarnessError):
                    self.costs.save()
                    if self.said.follow(self.config.state):
                        self.told.again()
                    self.told.save()
                    self.said.save()
                with suppress(OSError, HarnessError):
                    await asyncio.to_thread(leftovers.look, self.config.state)
                if hour:
                    head = json.dumps({"event": "Hour", "provider": "", "env": {}, "n": 2}).encode()
                    self.begin(Asked("Hour", "", Limit(), ("", ""), head + b"\n", b"{}", answered=True))
            new = release(self.config)
            if new and new != self.runs and now >= tried:
                await asyncio.sleep(LOOKS_S / 2)
                if new == release(self.config) and not await self.change_over():
                    tried = now + 60

    def hour_is_over(self) -> bool:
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
            self.summary.pop(who, None)
            self.compacting.pop(who, None)
            self.routed.discard(who)
            self.news.pop(who, None)
            self.started.pop(who, None)
        if time.time() - self.began > LATE_KEPT_S:
            self.said.tidy(self.last)

    async def change_over(self) -> bool:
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
            print("The new release can't listen, so this one stays.", file=sys.stderr, flush=True)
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
        with suppress(OSError, HarnessError):
            self.costs.save()
            self.told.save()
            self.said.save()
            texts = [[*who, *one] for who, rows in self.late.items() for one in rows]
            files.atomic_write(folder(self.config.state) / "late.json", json.dumps(texts).encode())

    async def end_checks(self) -> None:
        self.checks.stop()
        if self.checks.active:
            await asyncio.wait([w.running for w in self.checks.active if w.running], timeout=3)

    async def ends(self) -> None:
        if self.watcher is not None:
            await asyncio.to_thread(self.watcher.close)
        await self.end_checks()
        self.write_down()
        os._exit(0)

    async def stay(self) -> None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: self.jobs.add(asyncio.create_task(self.ends())))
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
                if named == "same file" and isinstance(text, str):
                    text = "\n\n".join(line for line in text.split("\n\n") if not line.startswith("Watchdog "))
                if text and named not in ("lessons", "scale"):
                    self.late[session, agent].append((at, named, text))
        file.unlink(missing_ok=True)
        self.server = await asyncio.start_server(self.line, sock=self.port, backlog=512)
        async with asyncio.TaskGroup() as all_:
            for _ in range(WORKERS):
                all_.create_task(self.hire())
            all_.create_task(self.look())


def _reported(body: bytes) -> tuple[str, str, str]:
    with suppress(ValueError, RecursionError):
        raw: object = json.loads(body)
        if isinstance(raw, dict):
            data = cast(Row, raw)
            session, agent = data.get("session_id"), data.get("agent_id")
            if agent is None:
                agent = ""
            summary = data.get("compact_summary")
            if data.get("hook_event_name") == "PostCompact" and isinstance(session, str) and isinstance(agent, str):
                if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session) and re.fullmatch(r"[A-Za-z0-9_-]{0,128}", agent):
                    return session, agent, summary if isinstance(summary, str) else ""
    return "", "", ""


def _who(body: bytes) -> tuple[str, str]:
    at = body.find(b'"tool_calls"')
    found = dict(reversed(_WHO.findall(body[: at if at > 0 else 4096])))
    whose = found.get(b"session_id") or found.get(b"conversationId", b"")
    return whose.decode(), found.get(b"agent_id", b"").decode()


def _http(body: bytes, status: str = "200 OK") -> bytes:
    kind = "Content-Type: application/json\r\n" if body else ""
    return f"HTTP/1.1 {status}\r\n{kind}Content-Length: {len(body)}\r\n\r\n".encode() + body


def header(name: str) -> str:
    return "X-Harness-" + name.replace("_", "-").title()


def release(config: paths.HarnessPaths) -> str:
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
TRIES: Final = f"{_LOADS}import harness_core.listener; from harness_core.listener_work import load; load()"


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
            files.atomic_write(folder(config.state) / "address.json", json.dumps(new._asdict()).encode())
            if at:
                _settings_follow(config)
            return line, new
    raise HarnessError("listener_no_port")


def client(state: Path) -> Path:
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
    for pid in tuple(inherited):
        with suppress(ChildProcessError):
            if not os.waitpid(pid, os.WNOHANG)[0]:
                continue
        inherited.remove(pid)


def stay() -> None:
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
