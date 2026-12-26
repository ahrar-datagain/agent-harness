"""After compaction, the thread and its own files. For Claude Code also a checkpoint and boundary advice.

Never ends a turn, never blocks a compaction and sends nothing anywhere, but for the numbers that a new ticket's command has
printed: Colophon is asked which of them is new. The checkpoint keeps no paths or conversation."""

import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any, cast

from harness_core import files, inbox
from harness_core.errors import HarnessError
from harness_core.guard import shell

EVENTS = ("PreCompact", "PostCompact", "SessionStart")
"""The listener asks for all of it, and for `after_step`."""
TOOLS = (
    "Bash",
    "TodoWrite",
    "TaskUpdate",
    "Edit",
    "MultiEdit",
    "Write",
    "NotebookEdit",
    "mcp__.*olophon.*__create_issues",
)
EDITS = frozenset(("Edit", "MultiEdit", "Write", "NotebookEdit"))
TAIL = 256 * 1024
LOCK_S = 0.5
SESSION = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
AGENT = re.compile(r"[A-Za-z0-9_-]{1,64}")
SUMMARY = re.compile(r"^\[[^\]\n]+ ([0-9a-f]{7,40})\]", re.M)
# A line of Git's own log: the id, the second and the subject. What a rebase or cherry-pick replays is no boundary.
LOGGED = re.compile(
    r"([0-9a-f]{40,64}) HEAD@\{(\d+)\} commit(?: \((?:amend|initial|merge)\))?: (.*)"
)
LATE_S = 5  # so late a hook may start on a busy machine
# With these `git commit` only shows something.
SHOWS = frozenset(("--dry-run", "-h", "--help", "--short", "--long", "--porcelain"))
KEEP = (
    "When summarizing, keep: the goal and plan, finished items, the item in progress and the next item, "
    "file paths touched, decisions and their reasons, failing checks and errors, and commands to re-run. "
    "Drop tool output that was already acted on and superseded drafts."
)
DONE = {"task": "finished a task", "commit": "made a commit"}


def _dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _time(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.timestamp() if moment.tzinfo else None


def commit(command: object, response: object) -> str | None:
    """The short id of one certain, foreground `git commit`. Anything ambiguous is None."""
    out = _dict(response)
    if not isinstance(command, str) or out.get("interrupted") is not False:
        return None
    if out.get("backgroundTaskId") or not isinstance(out.get("stdout"), str):
        return None
    try:
        parts, _ = shell._scan(command)  # pyright: ignore[reportPrivateUsage]
    except shell.Unreadable, ValueError, IndexError, RecursionError:
        return None
    depth, top = 0, list[tuple[list[str], str]]()
    for args, op in parts:
        if depth == 0 and args:
            top.append((args, op))
        depth += op in ("(", "$(")
        depth -= op == ")"
    # Only direct Git steps and leading cd can establish who printed the summary.
    # A nested shell can print an old summary without running its commit at all.
    if not top or top[-1][1] == "&":
        return None
    direct = 0
    for i, (args, op) in enumerate(top):
        if i < len(top) - 1:
            if op != "&&":
                return None
            if args[0] == "cd":
                continue
        argv, _ = shell._unwrap(args, Path("/"))  # pyright: ignore[reportPrivateUsage]
        if not argv or os.path.basename(argv[0]) != "git":
            return None
        direct += 1
    calls = [argv for _, argv in shell.calls(command, Path("/"))]
    if (
        len(calls) != direct
        or not all(calls)
        or [a[0] for a in calls] != ["add"] * (direct - 1) + ["commit"]
    ):
        return None
    if SHOWS & set(calls[-1][1:]):
        return None
    ids = SUMMARY.findall(out["stdout"])
    return ids[0][:12] if len(ids) == 1 else None


def _begins(argv: list[str]) -> str | None:
    """The first line of the message of this `git commit`, if it stands there as it is. None if the shell puts it together or
    it comes from somewhere else."""
    for n, word in enumerate(argv):
        if not (
            said := re.fullmatch(r"(?s)-[A-Za-z]*?m(.*)|--message(?:=(.*))?", word)
        ):
            continue
        text = said[1] or said[2] or (argv[n + 1] if n + 1 < len(argv) else "$")
        return None if "$" in text else text.strip().partition("\n")[0].strip()
    return None


def logged(data: dict[str, Any], now: float) -> str | None:
    """The short id of the commit that this call made, by Git's own log of the folder. None when unsure.

    With `-q` Git prints no summary, and in a longer chain nobody can tell whose line one is. The log has the
    second of each commit, the call says how long it took, and the subject stands in the command. So the commit
    that somebody else made in a shared folder meanwhile is not taken for this one.
    """
    command = _dict(data.get("tool_input")).get("command")
    response, folder = _dict(data.get("tool_response")), data.get("cwd")
    spent = _count(data.get("duration_ms"))
    if (
        not isinstance(command, str)
        or "commit" not in command
        or not isinstance(folder, str)
        or not os.path.isabs(folder)
        or spent is None
        or response.get("interrupted") is not False
        or response.get("backgroundTaskId")
    ):
        return None
    from harness_core import calm_git
    from harness_core.leak import repository

    # Between quotes a shell drops backslashes, and Git has the subject without them. What stands before the commit is not of it.
    written = command[command.index("commit") :].replace("\\", "")
    try:
        made = [
            (path, argv)
            for path, argv in shell.calls(command, Path(folder))
            if argv[0] == "commit" and not SHOWS & set(argv)
        ]
        if not made:
            return None
        there, own = (Path(os.path.normpath(one)) for one in (made[-1][0], folder))
        begins = _begins(made[-1][1])
        # The session may have followed a relative `cd` already, and then its own folder is the right one. A folder that has
        # nothing to do with it was named, and is the only one.
        near = there.is_relative_to(own) or own.is_relative_to(there)
        for place in dict.fromkeys((there, own) if near else (there,)):
            if not place.is_dir():
                continue
            try:
                with repository.within(1):
                    log = calm_git.look(place, "reflog", "show", "-n20", "--date=unix", "--format=%H %gd %gs", "HEAD")  # fmt: skip
            except HarnessError:
                continue  # No repository, or no answer in time.
            for line in log.decode(errors="replace").splitlines():
                if not (row := LOGGED.fullmatch(line)):
                    continue
                sha, at, subject = row.groups()
                if begins is not None and subject.strip() != begins:
                    continue
                subject = re.escape(subject.replace("\\", "").strip())
                if (
                    now - spent / 1000 - LATE_S <= int(at) <= now + 1
                    and subject
                    # As a whole line or from quote to quote: "test" does not stand in "pytest".
                    and (
                        begins is not None
                        or re.search(
                            rf"(?:^|[\"'])[ \t]*{subject}[ \t]*(?:$|[\"'])",
                            written,
                            re.M,
                        )
                    )
                ):
                    return sha[:12]
    except ValueError, IndexError, RecursionError, OSError:
        pass
    return None


def _todos(value: object) -> dict[str, str] | None:
    """Only unambiguous lists can establish that the same item changed state."""
    if not isinstance(value, list):
        return None
    result: dict[str, str] = {}
    for item in cast(list[object], value):
        row = _dict(item)
        name, status = row.get("content"), row.get("status")
        if (
            not isinstance(name, str)
            or not name.strip()
            or name in result
            or status not in ("pending", "in_progress", "completed")
        ):
            return None
        result[name] = status
    return result


def task_result(tool: object, response: object) -> tuple[bool, dict[str, int] | None]:
    """Verify a completion and derive counts from the same validated snapshot."""
    out = _dict(response)
    if tool == "TaskUpdate":
        change = _dict(out.get("statusChange"))
        moved = (
            out.get("success") is True
            and change.get("to") == "completed"
            and change.get("from") in ("pending", "in_progress")
        )
        return moved, None
    if tool != "TodoWrite" or out.get("success", True) is not True:
        return False, None
    after = _todos(out.get("newTodos"))
    if after is None:
        return False, None
    before = _todos(out.get("oldTodos")) or {}
    moved = any(
        status == "completed" and before.get(name) in ("pending", "in_progress")
        for name, status in after.items()
    )
    counts = {"done": 0, "active": 0, "open": 0}
    labels = {"completed": "done", "in_progress": "active", "pending": "open"}
    for status in after.values():
        counts[labels[status]] += 1
    return moved, counts


def transcript(data: dict[str, Any], roots: list[Path]) -> int | None:
    """Open the session's own transcript (or its subagent's) without following links. None when unsure."""
    sid, agent, path = (
        data.get("session_id"),
        data.get("agent_id"),
        data.get("transcript_path"),
    )
    if (
        not isinstance(sid, str)
        or not SESSION.fullmatch(sid)
        or not isinstance(path, str)
    ):
        return None
    real = Path(os.path.realpath(path))
    if real.name != sid + ".jsonl" or not any(real.parent.parent == r for r in roots):
        return None
    if agent is not None:
        if not isinstance(agent, str) or not AGENT.fullmatch(agent):
            return None
        real = real.parent / sid / "subagents" / f"agent-{agent}.jsonl"
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        os.close(fd)
        return None
    return fd


def tail(fd: int) -> list[bytes]:
    with os.fdopen(fd, "rb") as stream:
        size = os.fstat(fd).st_size
        stream.seek(max(0, size - TAIL))
        lines = stream.read(TAIL).split(b"\n")
    return lines[1:] if size > TAIL else lines


def usage(lines: list[bytes]) -> tuple[int | None, float | None]:
    """Context tokens and the time of the newest sample, counted as T3 counts them. Never crosses a compaction."""
    for raw in reversed(lines):
        try:
            row = _dict(json.loads(raw))
        except ValueError, RecursionError:
            continue
        when = _time(row.get("timestamp"))
        if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            return _count(_dict(row.get("compactMetadata")).get("postTokens")), when
        message = _dict(row.get("message"))
        if (
            row.get("type") != "assistant"
            or row.get("isApiErrorMessage")
            or message.get("model") == "<synthetic>"
        ):
            continue
        used = _dict(message.get("usage"))
        steps = used.get("iterations")
        if isinstance(steps, list):
            last = [_dict(s) for s in cast(list[object], steps)]
            last = [s for s in last if s.get("type") == "message"]
            used = last[-1] if last else used
        keys = (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
        counts = [_count(used.get(k, 0)) for k in keys]
        if any(c is None for c in counts):
            return None, when
        return sum(cast(list[int], counts)), when
    return None, None


def boundary_time(lines: list[bytes]) -> float | None:
    """The newest compaction visible in the transcript tail, used when PostCompact never arrived."""
    for raw in reversed(lines):
        if b'"compact_boundary"' not in raw:
            continue
        try:
            row = _dict(json.loads(raw))
        except ValueError, RecursionError:
            continue
        if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            return _time(row.get("timestamp"))
    return None


def key(state: Path, kind: str, *parts: str) -> Path:
    digest = hashlib.sha256("\0".join((kind, *parts)).encode()).hexdigest()
    return state / "sessions" / f"{digest}.json"


def slots(data: dict[str, Any], state: Path) -> tuple[Path, Path] | None:
    """The checkpoint follows the T3 thread, so a prepared compaction copy finds it. Advice follows the native session."""
    sid, agent = data.get("session_id"), data.get("agent_id")
    if not isinstance(sid, str) or not SESSION.fullmatch(sid):
        return None
    if agent is not None and (not isinstance(agent, str) or not AGENT.fullmatch(agent)):
        return None
    # Keep a native agent named "main" distinct from a missing agent_id.
    identity = ("main",) if agent is None else ("agent", agent)
    thread = os.environ.get("T3CODE_THREAD_ID")
    owner = ("thread", thread) if thread else ("session", sid)
    return key(state, "checkpoint", *owner, *identity), key(
        state, "advice", sid, *identity
    )


def describe(point: dict[str, Any]) -> str:
    bits: list[str] = []
    kind, at = point.get("kind"), point.get("at")
    if kind in DONE and isinstance(at, int | float):
        stamp = datetime.fromtimestamp(at, UTC).strftime("%H:%M UTC")
        bits.append(
            f"last logical point: {'task done' if kind == 'task' else 'commit'} at {stamp}"
        )
    sha = point.get("commit")
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{7,12}", sha):
        bits.append(f"last commit {sha}")
    edits = _count(point.get("edits"))
    if edits:
        noun = "edit" if edits == 1 else "edits"
        bits.append(f"{edits} file {noun} since the last compaction")
    todos = _dict(point.get("todos"))
    counts = [_count(todos.get(k)) for k in ("done", "active", "open")]
    if all(c is not None for c in counts):
        bits.append("todos: {} done, {} in progress, {} open".format(*counts))
    return "; ".join(bits)


def _identity(state: Path, here: str, thread: str) -> str:
    from harness_core import desk, neighbours, threads

    title, leader = "", "unknown"
    try:
        world = desk.glimpse(state, here)
        title, lead = desk.lead_of(state, world, (here, thread))
        if lead == desk.NOBODY:
            leader = "the owner"
        elif lead:
            lead = world.now(lead)
            called = threads.one_line(world.titles.get(lead, ("", 0))[0])
            leader = f"thread {lead[1]}, environment {lead[0]}"
            if called:
                leader = f'"{called}" ({leader})'
    except neighbours.broken():
        leader = "unknown (desk unavailable)"
    return f'You are "{title or "unknown"}" in T3.\nThread {thread}, environment {here or "unknown"}.\nLead: {leader}.'


def _committed(repo: Path, since: int) -> list[str]:
    """Direct commits in this checkout since the thread began. Its HEAD log excludes work on other branches elsewhere."""
    from harness_core import calm_git, seams

    if not since:
        raise ValueError("Thread start unknown")
    log = calm_git.look(
        repo,
        "reflog",
        "show",
        "--date=unix",
        "--format=%H %gd %gs",
        f"--since=@{since}",
        "HEAD",
    )
    made = [
        row[1]
        for line in os.fsdecode(log).split("\n")
        if (row := LOGGED.fullmatch(line)) and int(row[2]) >= since
    ]
    changed = seams._files(repo, made)  # pyright: ignore[reportPrivateUsage]
    return list(dict.fromkeys(path for names in changed.values() for path in names))


type _Paths = dict[Path | None, dict[str, None]]
"""Distinct paths by checkout in the order they should be shown."""


def _paths(thread: str, full: bool) -> list[str]:
    """In a worktree of one's own Git sees shell writes too. Elsewhere only a recorded edit can name a file."""
    from harness_core import neighbours, parity, radar, threads, workspace_policy

    opened: _Paths = {}
    committed: _Paths = {}
    recorded: _Paths = {}
    notes: list[str] = []
    try:
        own = threads.own_worktree(thread)
    except neighbours.broken():
        own = None
        notes.append("Could not establish who uses this worktree.")
    if own:
        folder, since = own
        repos = radar.discover_repos(folder)
        # Ask every checkout about open files before spending any of the hook's time on history.
        dirty, failed = parity.apart(repos, parity.dirty_entries)
        past, missing = parity.apart(repos, lambda repo: _committed(repo, since))
        for repo, rows in dirty.items():
            opened[repo] = dict.fromkeys(name for name, _ in rows)
        for repo, names in past.items():
            current = opened.get(repo, {})
            committed[repo] = dict.fromkeys(
                name for name in names if name not in current
            )
        if not repos:
            notes.append("No Git checkout found in the thread's worktree.")
        elif not failed and not any(opened.values()):
            notes.append("No uncommitted files in your worktree.")
        notes.extend(f"Open files unknown in {str(repo)!r}." for repo in failed)
        notes.extend(
            f"Commit history unavailable in {str(repo)!r}." for repo in missing
        )

    @cache
    def checkout(folder: Path) -> Path | None:
        try:
            return workspace_policy._repository(folder)  # pyright: ignore[reportPrivateUsage]
        except OSError:
            return None

    try:
        for name in threads.edited(thread):
            path = Path(name)
            repo = checkout(path.parent) if path.is_absolute() else None
            if repo in opened and repo in committed:
                continue
            rel = str(path.relative_to(repo)) if repo else name
            if rel not in opened.get(repo, {}) and rel not in committed.get(repo, {}):
                recorded.setdefault(repo, {}).setdefault(rel)
    except neighbours.broken():
        notes.append("T3 edit records unavailable. Other files are unknown.")
    if not own and not recorded:
        notes.append(
            "No recorded edits to show. T3 may have deleted older edit records. Shell writes in shared checkouts are unknown."
        )
    return _show(opened, committed, recorded, full) + notes


def _show(opened: _Paths, committed: _Paths, recorded: _Paths, full: bool) -> list[str]:
    """Open files have first use of the room and their own allowance. The other two sections share one."""
    from harness_core import parity, waiting

    lines: list[str] = []
    room, more = waiting.ROOM[""], False

    def section(label: str, group: _Paths, left: int, mark: str | None) -> int:
        nonlocal room, more
        total = sum(map(len, group.values()))
        if not total:
            return left
        lines.append(f"{label} ({total})")
        shown = 0
        for repo, names in group.items():
            if not names:
                continue
            if not full and (left <= 0 or room <= 0):
                break
            heading = repr(str(repo)) if repo else "Checkout unknown"
            dirty = None
            if mark is None and repo:
                try:
                    dirty = dict(parity.dirty_entries(repo, ignored=True))
                except HarnessError:
                    dirty = None
            for path in names:
                sign = mark or "?"
                if dirty is not None:
                    changed = path in dirty or any(
                        f"{p}/" in dirty for p in Path(path).parents
                    )
                    sign = "*" if changed else " "
                line = f"  {sign} {path!r}"
                if not full and (left <= 0 or len(heading) + len(line) + 2 > room):
                    break
                room -= len(heading) + len(line) + 2
                if heading:
                    lines.append(heading)
                    heading = ""
                lines.append(line)
                shown += 1
                left -= 1
        if shown < total:
            lines.append(f"  {total - shown} more")
            more = True
        return left

    section("Uncommitted in your worktree", opened, 60, "*")
    left = section("Committed by this thread", committed, 20, " ")
    section(
        "Edits recorded by T3 (shell writes unknown here, * uncommitted by any writer, ? status unknown)",
        recorded,
        left,
        None,
    )
    if more:
        lines.append("See all with `harness compact files`.")
    return lines


def own_work(state: Path, *, full: bool = False, agent: object = None) -> str:
    """For SessionStart after a summary and for the command that shows the rest."""
    from harness_core import actor, neighbours, t3_runs, threads
    from harness_core.leak import repository

    thread = os.environ.get("T3CODE_THREAD_ID", "")
    if agent or actor.is_native_child():
        return "Native helper. The parent thread's edits cannot be attributed to you."
    if full and not thread and (session := os.environ.get("CODEX_THREAD_ID")):
        # The listener already looks this up for a shared Codex process. A command runs outside it.
        try:
            thread = t3_runs.thread_of("codex", session)
        except neighbours.broken():
            return "T3 is unavailable. Your own files are unknown."
    if not thread:
        return "No T3 thread identified. Your own files are unknown."
    lines = [_identity(state, threads.machine(), thread)]
    with repository.within(repository.GIT_S if full else 1):
        lines.extend(_paths(thread, full))
    return "\n".join(lines)


def _update(path: Path, fn: Callable[[files.JSON], files.JSON]) -> None:
    files.ensure_private_dir(path.parent, base=path.parent.parent)
    files.update_state(path, fn, timeout_s=LOCK_S)


def _observe(data: dict[str, Any], state: Path, kind: str) -> None:
    if data.get("agent_id"):
        return
    from harness_core import paths, radar, watchdog

    config = paths.resolve(state_dir=str(state.parent.resolve()))
    folder = data.get("cwd")
    workspace = radar.resolve_workspace(
        Path(folder) if isinstance(folder, str) and folder else None, config=config
    )
    watchdog.record_observation(
        config,
        workspace,
        radar.current_actor(session_id=data.get("session_id")),
        kind=kind,
        boundary="commit" if kind == "commit" else "",
    )


def handle(
    event: str,
    data: dict[str, Any],
    state: Path,
    soft: int,
    step: int,
    roots: list[Path],
) -> dict[str, Any] | str | None:
    if data.get("hook_event_name") != event:
        return None
    slot = slots(data, state)
    if slot is None:
        return KEEP if event == "PreCompact" else None
    checkpoint, advice = slot
    now = datetime.now(UTC).timestamp()

    if event == "PreCompact":
        point = _dict(files.read_state(checkpoint, default={}))
        text = describe(point)
        return KEEP + (f"\nCheckpoint (counts only): {text}." if text else "")

    if event == "PostCompact":
        _update(advice, lambda s: {**_dict(s), "advised": 0, "compacted": now})
        _observe(data, state, "compaction")
        return None

    if event == "SessionStart":
        if data.get("source") != "compact":
            return None
        # Capture and reset under one lock so concurrent edits belong to one interval.
        text = ""

        def restore(old: files.JSON) -> files.JSON:
            nonlocal text
            point = _dict(old)
            text = describe(point)
            if point:
                point["edits"] = 0
            return point

        _update(checkpoint, restore)
        lead = (
            f"Checkpoint before this compaction (historical, may be stale; the summary and the person's latest words win): {text}. "
            if text
            else ""
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": lead
                + "Before continuing, re-read the task or todo list and run `git status` and `git log -1` to confirm where work stands.",
            }
        }

    tool, response = data.get("tool_name"), data.get("tool_response")
    sha = None
    if tool == "Bash":
        sha = commit(_dict(data.get("tool_input")).get("command"), response)
        if not sha and (sha := logged(data, now)):
            known = _dict(files.read_state(checkpoint, default={})).get("commit")
            # A retry that had nothing to commit finds the commit before it.
            if isinstance(known, str) and known and sha.startswith(known):
                sha = None
    moved, counts = task_result(tool, response)
    kind = "commit" if sha else "task" if moved else None
    edited = tool in EDITS and _dict(response).get("success", True) is not False

    def record(old: files.JSON) -> files.JSON:
        point = _dict(old)
        if kind:
            point.update(kind=kind, at=now)
        if sha:
            point["commit"] = sha
        if counts:
            point["todos"] = counts
        if edited:
            point["edits"] = (_count(point.get("edits")) or 0) + 1
        return point

    if kind or counts or edited:
        _update(checkpoint, record)
    if not kind:
        return None

    return _advise(event, data, state, advice, kind, bool(sha), soft, step, roots)


def _advise(
    event: str,
    data: dict[str, Any],
    state: Path,
    advice: Path,
    kind: str,
    committed: bool,
    soft: int,
    step: int,
    roots: list[Path],
) -> dict[str, Any] | None:
    """That this is a good moment to sum up, if the context is long. It is said once for each step of tokens."""
    if committed:
        _observe(data, state, "commit")
    fd = transcript(data, roots)
    if fd is None:
        return None
    lines = tail(fd)
    tokens, sampled = usage(lines)
    seen = boundary_time(lines)
    advise = False

    def decide(old: files.JSON) -> files.JSON:
        nonlocal advise
        mark = _dict(old)
        compacted = mark.get("compacted")
        compacted = compacted if isinstance(compacted, int | float) else None
        if seen is not None and (compacted is None or seen > compacted):
            mark.update(advised=0, compacted=seen)
            compacted = seen
        if compacted is not None and (sampled is None or sampled < compacted):
            return mark  # The transcript has not caught up with the compaction yet.
        if tokens is None or tokens < soft:
            return mark  # A newly seen compaction above is still recorded.
        last = _count(mark.get("advised")) or 0
        if last and tokens < last + step:
            return mark
        advise = True
        mark["advised"] = tokens
        return mark

    _update(advice, decide)
    if not advise or tokens is None:
        return None
    size = f"about {tokens // 1000}k tokens"
    if data.get("agent_id"):
        text = (
            f"Context is {size} and you just {DONE[kind]}. If more of your assignment remains, consider ending with a "
            "short hand-off report (done, remaining, files, failing checks) so the lead can continue in a fresh agent."
        )
        return {
            "hookSpecificOutput": {"hookEventName": event, "additionalContext": text}
        }
    text = (
        f"Context is {size} and you just {DONE[kind]}. If authorized work remains, this is a good point to compact: "
        "state the remaining items and verification status in your next message. If the work is complete, give your "
        "final report as usual."
    )
    reply: dict[str, Any] = {
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": text}
    }
    if not os.environ.get("T3CODE_THREAD_ID"):
        reply["systemMessage"] = (
            f"Logical point at {size}: a good time to run /compact."
        )
    return reply


def roots_from(installed: str) -> list[Path]:
    found = [Path(os.path.realpath(installed))]
    extra = os.environ.get("CLAUDE_CONFIG_DIR")
    if extra and os.path.isabs(extra):
        found.append(Path(os.path.realpath(os.path.join(extra, "projects"))))
    return found


SOFT, STRIDE = 250_000, 75_000
"""From how many tokens on it is said, and after how many more again, where nobody has set it."""


def after_step(calls: Iterable[dict[str, Any]], state: Path) -> dict[str, Any] | None:
    """What a whole step has finished, for the listener. Only a commit and a finished task count: how many edits there were, and
    how the list of tasks stands, is what `git status` and the list itself say better after a summary."""
    now, sha, kind = datetime.now(UTC).timestamp(), None, None
    data: dict[str, Any] = {}
    for call in calls:
        asked = _dict(call.get("tool_input"))
        if call.get("tool_name") == "Bash" and "commit" in str(asked.get("command")):
            made = commit(asked.get("command"), call.get("tool_response")) or logged(call, now)  # fmt: skip
            sha, kind, data = (made, "commit", call) if made else (sha, kind, data)
        elif call.get("tool_name") == "TaskUpdate" and asked.get("status") == "completed":  # fmt: skip
            good = not str(call.get("tool_response")).startswith("<tool_use_error>")
            kind, data = (kind or "task", data or call) if good else (kind, data)
    if not kind or (state / "disabled").exists() or not (slot := slots(data, state)):
        return None
    checkpoint, advice = slot
    before = _dict(files.read_state(checkpoint, default={}))
    known = str(before.get("commit") or "-")
    if sha and (known.startswith(sha) or sha.startswith(known)):
        # A retry that had nothing to commit finds the commit before it.
        return None
    point = {**before, "kind": kind, "at": now, **({"commit": sha} if sha else {})}
    _update(checkpoint, lambda _: point)
    conf = _dict(files.read_state(state / "config.json", default={}))
    soft, step = (_count(conf.get(k)) or v for k, v in (("soft", SOFT), ("step", STRIDE)))  # fmt: skip
    home = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    return _advise(
        "PostToolBatch", data, state, advice, kind, bool(sha), soft, step, roots_from(f"{home}/projects")
    )  # fmt: skip


def _opens(command: object) -> bool:
    """Whether a command really runs `colophon issue create`, and asks Colophon for nothing else that could name a ticket."""
    if not isinstance(command, str) or not all(word in command for word in ("colophon", "issue", "create")):  # fmt: skip
        return False
    try:
        calls = [shell._unwrap(args, None)[0] for args, _ in shell._scan(command)[0]]  # pyright: ignore[reportPrivateUsage]  # fmt: skip
    except shell.Unreadable, ValueError, IndexError, RecursionError:
        return False
    its = [argv[1:] for argv in calls if argv and os.path.basename(argv[0]) == "colophon"]  # fmt: skip
    for words in its:
        while words and words[0].startswith("--"):
            del words[: 1 if "=" in words[0] or words[0] == "--json" else 2]
    return bool(its) and all(words[:2] == ["issue", "create"] and "--help" not in words for words in its)  # fmt: skip


def opened(data: dict[str, Any], now: float) -> str:
    """What to do about a ticket that this step has just opened: now somebody still knows what it is about.

    Which number that is, says Colophon: of those in the answer the ones that were opened during this call. When in doubt
    nothing is said."""
    answer, spent = data.get("tool_response"), _count(data.get("duration_ms"))
    if data.get("tool_name") == "Bash" and _opens(_dict(data.get("tool_input")).get("command")):  # fmt: skip
        answer = _dict(answer).get("stdout")
    elif not str(data.get("tool_name")).endswith("__create_issues"):
        return ""
    from harness_core import colophon_tickets

    text = answer if isinstance(answer, str) else json.dumps(answer)
    keys = [*dict.fromkeys(colophon_tickets.ISSUE_KEY_RE.findall(text))][-50:]
    if not keys or spent is None:
        return ""
    try:
        rows = colophon_tickets.call(["issue", "list", f"key in ({', '.join(keys)})", "--limit", "50", "--json"], timeout=3)  # fmt: skip
        new = [row["key"] for row in rows if (_time(row["created_at"]) or 0) >= now - spent / 1000 - LATE_S]  # fmt: skip
    except HarnessError, LookupError, TypeError, ValueError:
        return ""
    said = f"Open now: {', '.join(new)}. If it belongs to a ticket that is there already: `harness work add --from {' '.join(new)}` shows which, makes it a line there and closes it."  # fmt: skip
    return said if new else ""


def hook() -> None:
    """argv: marker, event, state root, soft, step, installed projects root. Exit 0 always."""
    event = sys.argv[2]
    if event not in (*EVENTS, "PostToolUse"):
        return
    data: object = None
    try:
        state, soft, step = Path(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
        off = (state / "disabled").exists()
        if off and event != "PostToolUse":
            return
        data = json.load(sys.stdin.buffer)
        roots = roots_from(sys.argv[6])
        # Whoever has switched this off still wants to know who else changes the same thing.
        reply = None if off else handle(event, _dict(data), state, soft, step, roots)
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        IndexError,
        HarnessError,
        RecursionError,
        OverflowError,
    ):
        reply = KEEP if event == "PreCompact" else None
    if event == "PostToolUse" and _dict(data).get("tool_name") not in EDITS:
        # What a shell command changes is seen by no other hook. After an edit `scale` brings the same.
        from harness_core import neighbours

        # First what may take long. What the others have said counts as told, and nobody would read it.
        new = opened(_dict(data), datetime.now(UTC).timestamp())
        others = neighbours.at_event(_dict(data), Path(sys.argv[3]).parent)
        if said := "\n\n".join(filter(None, (new, others))):
            known = _dict(_dict(reply).get("hookSpecificOutput")).get(
                "additionalContext"
            )
            text = "\n\n".join(filter(None, (known, said)))
            reply = {**_dict(reply), **inbox.context(event, False, text)}
    if reply:
        inbox.emit("compact", data, reply)
