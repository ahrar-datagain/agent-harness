"""Local checks after edits. Workers identify the checkout, the front shares one queue, and only that agent gets its answer."""

import asyncio
import json
import os
import re
import secrets
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from harness_core import calm_git, host, inbox, paths
from harness_core.errors import HarnessError
from harness_core.guard import shell, ticket_tools
from harness_core.leak import repository
from harness_core.listener_cost import Costs

if TYPE_CHECKING:
    from harness_core.listener_work import Ask

type Row = dict[str, Any]
type Versions = dict[str, tuple[int, ...]]
type Key = tuple[str, str, str, int]
type Findings = dict[Key, str]

_SETTLE = 0.35


def _handing_in(command: str, cwd: Path) -> bool:
    with suppress(shell.Unreadable, RecursionError):
        if "commit" in command and any(
            args[0] == "commit" for _, args, _ in shell.calls(command, cwd)
        ):
            return True
        if "harness" in command:
            parts, _ = shell._scan(command)  # pyright: ignore[reportPrivateUsage]
            for words, _ in parts:
                args, _ = shell._unwrap(words, cwd)  # pyright: ignore[reportPrivateUsage]
                if (
                    args
                    and os.path.basename(args[0]) == "harness"
                    and (
                        args[1:2] == ["land-check"]
                        or args[1:3] == ["work", "handoff"]
                        or args[1:3] == ["desk", "say"]
                        and "--ready" in args
                    )
                ):
                    return True
    return False


def requests(ask: Ask, settings: Row) -> list[Row]:
    from harness_core import listener_work, migration_view, radar

    data = ask.payload
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    who = thread or data.get("session_id") or data.get("conversationId")
    folder = data.get("cwd") or (data.get("workspacePaths") or [""])[0]
    if not who or not folder or not os.path.isabs(folder):
        return []
    cwd = Path(folder).resolve()
    config = paths.resolve()
    entries = {
        host.place(config, root).resolve(): entry
        for root, entry in settings["checks"].items()
        if ("threads" not in entry or thread in entry["threads"])
        and (not settings.get("light") or "ruff" in entry.get("tools", []))
    }
    if not entries:
        return []
    matches = [
        (repo, git.parent)
        for repo, git in migration_view.checkouts(cwd)
        if git.parent in entries
    ]
    if not matches:
        return []
    scan = ask.event == "PreInvocation"
    handing_in = False
    touched: set[Path] = set()
    calls = listener_work.calls(ask)
    if ask.provider == "antigravity" and data.get("toolCall"):
        calls = iter([inbox.guard_input(data, True, cwd)])
    for call in calls:
        if command := radar._shell_command_text(call):  # pyright: ignore[reportPrivateUsage]
            scan |= not ticket_tools.read_command(command)
            handing_in |= _handing_in(command, cwd)
        elif not radar.tool_failed(call) and not str(
            call.get("tool_response")
        ).startswith("<tool_use_error>"):
            for path in radar.edited_paths(call):
                touched.add((cwd / path).resolve())
        if call.get("tool_name") in ("apply_patch", "write_stdin"):
            scan = True
    result: list[Row] = []
    for repo, owner in matches:
        entry: Row = entries[owner].copy()
        if "command" in entry:
            program, *args = entry["command"]
            entry["command"] = [str(host.place(config, program)), *args]
        if settings.get("light"):
            entry["tools"] = ["ruff"]
        entry.pop("threads", None)
        names = (str(p.relative_to(repo)) for p in touched if p.is_relative_to(repo))
        suffixes = tuple(entry.get("suffixes", [".py", ".pyi"]))
        result.append(
            dict(
                repo=str(repo),
                owner=str(owner),
                agent=[ask.provider, who, data.get("agent_id") or ""],
                entry=entry,
                handoff=handing_in,
                scan=scan,
                seed=ask.event in ("SessionStart", "UserPromptSubmit"),
                since=time.time_ns() - ask.spent * 1_000_000,
                versions=_versions(repo, (p for p in names if p.endswith(suffixes))),
            )
        )
    return result


def _versions(repo: Path, names: Iterable[str]) -> Versions:
    found: Versions = {}
    for name in names:
        try:
            info = (repo / name).lstat()
            found[name] = info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except FileNotFoundError, NotADirectoryError:
            found[name] = ()
    return found


def _dirty(repo: Path, suffixes: tuple[str, ...]) -> Versions:
    with repository.within(5):
        raw = calm_git.look(
            repo,
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "-z",
            "-uall",
            "--no-renames",
            "--ignore-submodules=all",
        )
    names = (os.fsdecode(x[3:]) for x in raw.split(b"\0") if x)
    return _versions(repo, (x for x in names if x.endswith(suffixes)))


class Report(NamedTuple):
    tools: list[str]
    findings: list[Row]
    unavailable: list[str]


def _decode(tool: str, code: int, out: bytes) -> Report:
    data: Any = json.loads(out)
    rows: list[Row] = []
    if tool == "ruff":
        for row in data:
            rows.append(
                dict(
                    path=row["filename"],
                    line=row["location"]["row"],
                    column=row["location"]["column"],
                    rule=row["code"] or tool,
                    message=row["message"],
                    fix=row["fix"].get("message") if row.get("fix") else None,
                )
            )
    elif tool == "pyright":
        for row in data["generalDiagnostics"]:
            if row["severity"] == "error":
                at = row["range"]["start"]
                rows.append(
                    dict(
                        path=row["file"],
                        line=at["line"] + 1,
                        column=at["character"] + 1,
                        rule=row.get("rule") or tool,
                        message=row["message"],
                    )
                )
    else:
        if not all(
            isinstance(part, list)
            for part in (data["tools"], data["findings"], data.get("unavailable", []))
        ):
            raise ValueError
        if not all(
            isinstance(x, str) and x.strip()
            for x in [*data["tools"], *data.get("unavailable", [])]
        ):
            raise ValueError
        report = Report(data["tools"], data["findings"], data.get("unavailable", []))
        if code == 2 and not report.unavailable:
            report.unavailable.append(tool)
        if (
            code not in (0, 1, 2)
            or report.findings
            and not report.tools
            and not report.unavailable
            or code == 1
            and not report.findings
        ):
            raise ValueError
        return report
    if code not in (0, 1) or code == 1 and not rows:
        raise ValueError
    return Report([tool], rows, [])


def _tools(
    repo: Path, owner: Path, entry: Row, names: list[str]
) -> list[tuple[str, list[str]]]:
    if "command" in entry:
        return [("project checks", [*entry["command"], *names])]
    from harness_core import verify

    files = [x for x in names if (repo / x).is_file()]
    commands: list[tuple[str, list[str]]] = []
    if files:
        for tool in entry["tools"]:
            home = (
                repo
                if any((repo / name).exists() for name in (".venv", "venv"))
                else owner
            )
            exe = verify._find_tool(home, tool)  # pyright: ignore[reportPrivateUsage]
            options = (
                ["check", "--output-format=json"]
                if tool == "ruff"
                else ["--outputjson"]
            )
            commands.append((tool, [*exe, *options, *files] if exe else []))
    return commands


def _one(text: str) -> str:
    return " ".join(text.split())


def _changed(repo: Path, names: set[str]) -> dict[str, list[range]]:
    """Ignore diagnostics outside the added lines unless the checker itself compared both versions."""
    from harness_core import own_changes

    if not names:
        return {}
    with repository.within(5):
        others = calm_git.look(
            repo, "--literal-pathspecs", "ls-files", "--others", "-z", "--", *names
        )
        changed = {
            os.fsdecode(path): [range(1, sys.maxsize)]
            for path in others.split(b"\0")
            if path
        }
        if tracked := names - changed.keys():
            text = calm_git.look(
                repo,
                "--literal-pathspecs",
                "diff",
                "--no-renames",
                "--default-prefix",
                "--ignore-submodules=all",
                "--unified=0",
                "HEAD",
                "--",
                *tracked,
            )
            path = ""
            for line in os.fsdecode(text).split("\n"):
                if line.startswith("diff --git "):
                    path = own_changes.path_in(line)
                elif match := re.match(r"^@@ -[\d,]+ \+(\d+)(?:,(\d+))? @@", line):
                    start = int(match[1])
                    changed.setdefault(path, []).append(
                        range(start, start + int(match[2] or 1))
                    )
    return changed


def _before(repo: Path, dirty: Versions) -> dict[str, set[int]]:
    """Files already dirty on entry may hold someone else's changes. Remember line hashes, never source."""
    return {
        p: {hash(line.strip()) for line in (repo / p).read_bytes().splitlines()}
        for p in dirty
        if (repo / p).is_file() and not (repo / p).is_symlink()
    }


def _findings(
    repo: Path, versions: Versions, rows: list[Row], original: dict[str, set[int]]
) -> tuple[Findings, Versions]:
    parsed: list[tuple[str, int, Row]] = []
    for row in rows:
        path = str((repo / row["path"]).resolve().relative_to(repo))
        if (
            not path
            or type(row["line"]) is not int
            or row["line"] < 1
            or type(row["column"]) is not int
            or row["column"] < 1
        ):
            raise ValueError
        parsed.append((path, row["line"], row))
    lines = _changed(
        repo, {p for p, _, row in parsed if p in versions and "new" not in row}
    )
    seen: dict[str, list[bytes]] = {}
    found: Findings = {}
    # Inserting a line moves a diagnostic. Two identical mistakes in different places still count twice.
    occurrences: Counter[tuple[str, str, str]] = Counter()
    positions: set[tuple[str, int, int]] = set()
    for path, number, row in parsed:
        if "new" in row:
            if row["new"] is not True:
                continue
        else:
            if not any(number in part for part in lines.get(path, [])):
                continue
            if path in original:
                if path not in seen:
                    seen[path] = (repo / path).read_bytes().splitlines()
                if (
                    number <= len(seen[path])
                    and hash(seen[path][number - 1].strip()) in original[path]
                ):
                    continue
        rule, message = _one(row["rule"]), _one(row["message"])
        identity = (path, rule, message)
        position = (path, number, int(row["column"]))
        if position in positions:
            continue
        positions.add(position)
        occurrences[identity] += 1
        key = (*identity, occurrences[identity])
        fix = row.get("fix") or row.get("remedy")
        if not fix and rule in ("F821", "reportUndefinedVariable"):
            fix = "Use a name defined in this scope."
        goal = " · " + _one(fix) if fix else ""
        found[key] = f"{_one(path)}:{number}:{row['column']} {rule} — {message}{goal}"
    return found, _versions(repo, {k[0] for k in found} - versions.keys())


@dataclass(eq=False)
class Work:
    repo: Path
    owner: Path
    entry: Row
    provider: str
    last: float = field(default_factory=time.monotonic)
    dirty: Versions | None = None
    original: dict[str, set[int]] = field(default_factory=dict[str, set[int]])
    scan: asyncio.Task[None] | None = None
    again: int = 0
    files: Versions = field(default_factory=dict[str, tuple[int, ...]])
    queued: float = 0
    running: asyncio.Task[None] | None = None
    ready: Report | None = None
    related: Versions = field(default_factory=dict[str, tuple[int, ...]])
    current: Findings = field(default_factory=dict[Key, str])
    callers: dict[Key, frozenset[str]] = field(
        default_factory=dict[Key, frozenset[str]]
    )
    visible: Findings = field(default_factory=dict[Key, str])
    last_checked: Versions = field(default_factory=dict[str, tuple[int, ...]])
    told: set[Key] = field(default_factory=set[Key])
    warned: set[str] = field(default_factory=set[str])
    reminded: set[Key] = field(default_factory=set[Key])
    handoff: bool = False
    removed: str = ""
    more: str = ""
    shown: Versions = field(default_factory=dict[str, tuple[int, ...]])
    details: list[str] = field(default_factory=list[str])

    @property
    def suffixes(self) -> tuple[str, ...]:
        return tuple(self.entry.get("suffixes", [".py", ".pyi"]))

    def brief(self, rows: list[str], space: int, versions: Versions) -> list[str]:
        if len(rows) <= space:
            return rows
        self.more = secrets.token_hex(12)
        self.shown, self.details = versions, rows
        cmd = f"harness listener --findings {self.more}"
        return [*rows[: space - 1], f"+{len(rows) - space + 1} more · {cmd}"]

    def take(self) -> str:
        """At the actual reply. A timed-out question consumes nothing and no unversioned text enters the late mailbox."""
        report = self.ready
        if not report:
            return ""
        bad = set(report.unavailable) - self.warned
        lines = (
            ["Local checks unavailable · " + _one(", ".join(sorted(bad)))]
            if bad
            else []
        )
        self.warned.update(bad)
        if self.removed:
            lines.append(self.removed)
            self.removed = ""
        new = [text for k, text in self.visible.items() if k not in self.told]
        self.told.update(self.visible)
        tools = _one(", ".join(report.tools))
        if new:
            lines.append("Local checks")
            space = 5 - len(lines) - bool(tools)
            lines.extend(self.brief(new, space, self.files | self.related))
            if tools:
                lines.append(f"Fix these. I'll recheck automatically ({tools}).")
        elif not lines and not self.visible and not report.unavailable and tools:
            lines.append(
                f"Nothing new found · {tools} · {len(self.files)} file{'s' if len(self.files) != 1 else ''}. "
                "No need to rerun these tools until hand-in."
            )
        self.last_checked.update(self.files)
        self.last_checked.update(self.related)
        self.files.clear()
        self.ready = None
        return "\n".join(lines)


class Checks:
    def __init__(self, costs: Costs) -> None:
        self.costs = costs
        self.by_agent: dict[tuple[str, ...], Work] = {}
        self.waiting: dict[Work, float] = {}
        self.active: set[Work] = set()
        self.driver: asyncio.Task[None] | None = None
        self.scans = asyncio.Semaphore(3)
        self.closed = False

    def count(self, name: str, n: int = 1) -> None:
        row = self.costs.hour().setdefault("checks", {})
        row[name] = row.get(name, 0) + n

    def offer(self, request: Row) -> Work | None:
        if self.closed:
            return None
        key = (*request["agent"], request["repo"])
        old = self.by_agent.get(key)
        if old and old.entry != request["entry"]:
            self.drop(key)
        work = self.by_agent.setdefault(
            key,
            Work(
                Path(request["repo"]), Path(request["owner"]), request["entry"], key[0]
            ),
        )
        work.last = time.monotonic()
        work.handoff |= request["handoff"] and bool(work.told - work.reminded)
        if versions := {p: tuple(v) for p, v in request["versions"].items()}:
            self.edit(work, versions)
            if work.dirty is not None:
                work.dirty.update(versions)
        seed = request["seed"] and work.dirty is None and work.scan is None
        if request["scan"] or seed:
            if work.scan:
                work.again = work.again or request["since"]
            else:
                work.scan = asyncio.create_task(self.scan(work, seed, request["since"]))
        return work if work.ready or work.handoff else None

    async def scan(self, work: Work, seed: bool, since: int) -> None:
        """One outstanding status per checkout and agent. A second shell command while it runs needs just one more."""
        try:
            while True:
                async with self.scans:
                    now = await asyncio.to_thread(_dirty, work.repo, work.suffixes)
                    if seed:
                        work.original = await asyncio.to_thread(_before, work.repo, now)
                        # An edit may arrive before the first status has even started.
                        for p, stamp in list(now.items()):
                            if (
                                p in work.files
                                or work.again
                                and (not stamp or stamp[-1] >= work.again)
                            ):
                                work.original.pop(p, None)
                                del now[p]
                if not seed:
                    if work.dirty is None:
                        changed = {p for p, v in now.items() if not v or v[-1] >= since}
                    else:
                        changed = {
                            p
                            for p in work.dirty.keys() | now.keys()
                            if work.dirty.get(p) != now.get(p)
                        }
                    if changed:
                        self.edit(
                            work, await asyncio.to_thread(_versions, work.repo, changed)
                        )
                work.dirty = now
                if not work.again:
                    break
                work.again = 0
                seed = False
        except OSError, HarnessError, ValueError:
            self.count("scan_failed")
        finally:
            work.scan = None

    def edit(self, work: Work, versions: Versions) -> None:
        if all(
            work.files.get(p, work.last_checked.get(p)) == v
            for p, v in versions.items()
        ):
            return
        work.more = ""
        work.files.update(versions)
        work.ready = None
        if work.running and not work.running.cancelling():
            work.running.cancel()
            self.count("superseded")
        now = time.monotonic()
        if work not in self.waiting:
            work.queued = now
        self.waiting[work] = now + _SETTLE
        if not self.driver or self.driver.done():
            self.driver = asyncio.create_task(self.dispatch())

    async def answer(self, work: Work) -> str:
        if work.ready:
            if await self.valid(work):
                text = work.take()
                if text:
                    # Count the first reply, never the reminder at hand-in. It may be a later hour than the edit.
                    ms = round((time.monotonic() - work.queued) * 1000)
                    checks = self.costs.hour().setdefault("checks", {})
                    sent = checks.setdefault("delivery", {}).setdefault(
                        work.provider, [0, 0, 0]
                    )
                    sent[0] += 1
                    sent[1] += ms
                    sent[2] = max(sent[2], ms)
                return text
        elif work.handoff and not work.files:
            keys = work.told - work.reminded
            versions = {k[0]: work.last_checked[k[0]] for k in keys}
            with suppress(OSError):
                now = await asyncio.to_thread(_versions, work.repo, versions)
                if work.handoff and not work.files:
                    work.handoff = False
                    open_ = {k for k in keys if versions[k[0]] == now[k[0]]}
                    work.reminded.update(open_)
                    lines = [text for k, text in work.current.items() if k in open_]
                    if lines:
                        return "Still open at hand-in\n" + "\n".join(
                            work.brief(lines, 4, now)
                        )
        return ""

    async def valid(self, work: Work) -> bool:
        report = work.ready
        if not report:
            return False
        files = work.files | work.related
        try:
            now = await asyncio.to_thread(_versions, work.repo, files)
        except OSError:
            return False
        if work.ready is not report:
            return False
        if files == now:
            return True
        self.count("stale")
        work.files.clear()
        self.edit(work, {p: now[p] for p in files if p not in work.related})
        return False

    async def findings(self, token: str) -> list[str]:
        for work in self.by_agent.values():
            if token and token == work.more:
                now = await asyncio.to_thread(_versions, work.repo, work.shown)
                if work.more == token and work.shown == now:
                    return work.details
                break
        return []

    async def dispatch(self) -> None:
        from harness_core import room

        before = None
        while self.waiting:
            slots = 1
            if sys.platform == "linux":
                with suppress(OSError, ValueError):
                    now = room.read_machine(Path("/"), [])
                    if before and room.idle_cores(before, now) > 10:
                        slots = 3
                    before = now
            for work, due in list(self.waiting.items()):
                if len(self.active) >= slots:
                    break
                if work.running or time.monotonic() < due:
                    continue
                same = sum(other.owner == work.owner for other in self.active)
                if same >= work.entry.get("jobs", 1):
                    continue
                del self.waiting[work]
                self.active.add(work)
                work.running = asyncio.create_task(self.run(work))
                work.running.add_done_callback(lambda _, w=work: self.finished(w))
            if self.waiting:
                await asyncio.sleep(0.2)

    def finished(self, work: Work) -> None:
        self.active.remove(work)
        work.running = None

    async def invoke(self, work: Work, tool: str, cmd: list[str]) -> Report:
        from harness_core import listener_service

        if not cmd:
            return Report([], [], [tool])
        stop = threading.Event()
        job = asyncio.create_task(
            asyncio.to_thread(
                listener_service.check,
                work.repo,
                cmd,
                work.entry.get("memory_mib", 2048),
                work.entry.get("seconds", 90),
                stop,
            )
        )
        try:
            code, out = await asyncio.shield(job)
            return await asyncio.to_thread(_decode, tool, code, out)
        except asyncio.CancelledError:
            stop.set()
            await asyncio.gather(job, return_exceptions=True)
            raise
        except OSError, ValueError, KeyError, TypeError, AttributeError, HarnessError:
            return Report([], [], [tool])

    async def run(self, work: Work) -> None:
        began = time.monotonic()
        stamp = time.time_ns()
        queued = work.queued
        wait = round((began - queued) * 1000)
        self.count("started")
        self.count("wait_ms", wait)
        row = self.costs.hour()["checks"]
        row["max_wait_ms"] = max(row.get("max_wait_ms", 0), wait)
        files = work.files.copy()
        report = Report([], [], [])
        try:
            cmds = await asyncio.to_thread(
                _tools,
                work.repo,
                work.owner,
                work.entry,
                ["./" + p for p in sorted(files)],
            )
            for tool, cmd in cmds:
                part = await self.invoke(work, tool, cmd)
                report.tools.extend(part.tools)
                report.findings.extend(part.findings)
                report.unavailable.extend(part.unavailable)
            found, related = await asyncio.to_thread(
                _findings, work.repo, files, report.findings, work.original
            )
            now = await asyncio.to_thread(_versions, work.repo, files)
            if files != now or any(v and v[-1] > stamp for v in related.values()):
                self.count("stale")
                work.files.clear()
                work.running = None
                self.edit(work, now)
                return
            report.findings.clear()
            work.related = related
            work.visible = found
            self.count("findings", len(found.keys() - work.current.keys()))
            # The tool that found it may be the one that could not run now. Then nobody knows whether it is still there.
            gone = {
                k
                for k in work.current.keys() - found.keys()
                if k[0] in files
                or k in work.callers
                and work.callers[k].issubset(files)
            }
            if not report.unavailable:
                self.count("gone", len(gone))
                removed = {k[0] for k in gone if files.get(k[0]) == ()}
                if removed:
                    self.count("removed", len(removed))
                    work.removed = f"Finding gone with {_one(min(removed))}. Check that removal was intended."
            for key in gone:
                del work.current[key]
                work.callers.pop(key, None)
            work.told.difference_update(gone)
            work.reminded.difference_update(gone)
            work.current.update(found)
            inputs = frozenset(files)
            for key in found:
                if key[0] in related:
                    work.callers[key] = inputs
                else:
                    work.callers.pop(key, None)
        except Exception as exc:
            print(f"Local checks failed ({type(exc).__name__}).", file=sys.stderr)
            report = Report([], [], ["project checks"])
            work.visible = {}
            work.related = {}
        finally:
            self.count("run_ms", round((time.monotonic() - began) * 1000))
        work.ready = report
        self.count("completed")
        if report.unavailable:
            self.count("failed")
        if time.monotonic() - queued > 60:
            self.count("over_minute")

    def drop(self, key: tuple[str, ...]) -> None:
        work = self.by_agent.pop(key)
        self.waiting.pop(work, None)
        work.ready = None
        for task in (work.scan, work.running):
            if task and not task.cancelling():
                task.cancel()

    def tidy(self, old: float) -> None:
        for key, work in list(self.by_agent.items()):
            if work.last < old:
                self.drop(key)

    def stop(self) -> None:
        self.closed = True
        self.tidy(float("inf"))
