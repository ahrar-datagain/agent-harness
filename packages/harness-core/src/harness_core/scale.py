"""Local reminders for workflow changes. No project imports, shell commands or remote reads."""

import hashlib
import json
import os
import re
import secrets
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from harness_core import files
from harness_core.errors import HarnessError

EVENTS = ("UserPromptSubmit", "PostToolUse", "SessionStart")
ACP_EVENTS = ("PreInvocation", "PostToolUse", "SessionStart")
LOCK_S = 1.0
PLAN = "Use scale-architect. Trace one real operation through readers and workers. Identify existing mechanisms, cost per completion and the first capacity limit."
REVIEW = "Check correctness, isolated scopes and work at 1 and 1,000 items, skew and fixed output with more history. Use the evidence check before claiming readiness."
HINTS = {
    "database": "Check the actual plan, keyed page, buffers and row growth.",
    "loop": "Trace calls inside iteration, including helpers and lazy loads. Compare batched work.",
    "cache": "Verify global, tenant and user visibility, invalidation, refill and cold behavior.",
    "events": "Verify the commit boundary, lag, ordering, duplicates, deletes and replay.",
    "work": "Check retry safety, worker limits, queue age, history and tenant fairness.",
    "write": "Trace each changed write to its dependent views and readers.",
    "capacity": "Budget all replicas, surge, connections, memory and throughput.",
    "search": "Check fan-out, partial failures, pagination, scope and index freshness.",
}
RULES = {
    "database": r"\b(?:select(?=\s+\*|\s*\()|create\s+(?:unique\s+)?index|materialized\s+view|selectinload|joinedload|postgres(?:ql)?|mongo(?:db)?|queryset|n\+1|queries|sql|ctes?)\b|\.(?:execute|scalars?|fetchall|find_one|aggregate|cte)\s*\(",
    "cache": r"\b(?:cache|redis|valkey|elasticache|invalidation|stampede)\b|\b(?:cache_|redis_|invalidate_|lru_cache)|\.(?:mget|setex|mset)\(",
    "events": r"\b(?:kafka\w*|cdc|debezium|outbox\w*|ktable|kstream|changelog|eventing|repartition|tombstone)\b|\.(?:publish|produce)\(",
    "write": r"\b(?:update\s+\w+\s+set|delete\s+from|insert\s+into|create\s+trigger|alter\s+table|upsert)\b|\.(?:commit|flush|bulk_write|update_many|bulk_create)\(",
    "work": r"\b(?:temporal|workflow\.|celery|rabbitmq|prefetch|backpressure|continue_as_new|task_queue|execute_activity|worker_concurrency|job queue|batch processing)\b",
    "capacity": r"\b(?:replicas|maxsurge|pool_size|max_overflow|autoscaling|capacity planning|scalability|throughput|concurrent users|resource budget)\b",
    "search": r"\b(?:opensearch|elasticsearch|search_after|tsvector|bulk_index)\b",
}
DETECT = {k: re.compile(v, re.I) for k, v in RULES.items()}
INTENT = re.compile(
    r"\b(?:design|plan|implement|build|add|fix|debug|optimi[sz]e|migrate|tune|refactor|"
    r"index|invalidate|batch|profile|speed up|scale(?!-architect)|improve|reduce|avoid|trace|handle)\b",
    re.I,
)
GROWTH = re.compile(
    r"\b(?:scal(?:e|ing) (?:up|out|this|our|the|to|for|an?)|(?:times|[0-9]+x) (?:the )?(?:traffic|load|users|data)|"
    r"(?:million|billion) (?:rows|records|events)|full (?:history|table) scan|quadratic|batching|per[- ]row (?:calls?|queries)|"
    r"connection pool|unbounded (?:memory|growth)|materialized views?)\b|\bO\(n(?:\^?2|²| log n)?\)",
    re.I,
)
LOOP = re.compile(r"\b(?:for|while)\b\s*[(\w]|\.(?:forEach|map|flatMap)\(")
IO = re.compile(
    r"\.(?:get|set|save|load|execute|fetch|query|request|post|publish|send|produce|commit|flush|insert|find|findOne|scalar|execute_activity)\s*\("
)
CODE = frozenset(
    ".py .pyi .js .jsx .ts .tsx .mjs .sql .java .kt .scala .go .rb .cs .rs .php .yaml .yml .tf .toml .graphql .prisma".split()
)


def changed(data: dict[str, Any]) -> str:
    """Only inspect code in the edit payload. Never follow a supplied path."""
    tool = data.get("tool_name")
    args = data.get("tool_input")
    if not isinstance(args, dict):
        return ""
    args = cast(dict[str, Any], args)

    def relevant(name: Any) -> bool:
        return isinstance(name, str) and Path(name.strip()).suffix.lower() in CODE

    if tool == "apply_patch":
        source = args.get("command", args.get("patch", ""))
        if not isinstance(source, str):
            return ""
        active = False
        lines: list[str] = []
        for line in source.splitlines():
            if line.startswith("*** "):
                active = line.startswith(
                    ("*** Add File: ", "*** Update File: ", "*** Move to: ")
                ) and relevant(line.partition(": ")[2])
            elif active and line.startswith(("+", "-")):
                lines.append(line[1:])
        return "\n".join(lines)
    if tool not in ("Write", "Edit", "MultiEdit") or not relevant(
        args.get("file_path")
    ):
        return ""
    edits = args.get("edits", [args])
    if not isinstance(edits, list):
        return ""
    return "\n".join(
        v
        for edit in cast(list[Any], edits)
        if isinstance(edit, dict)
        for key in ("content", "old_string", "new_string")
        if isinstance(v := cast(dict[str, Any], edit).get(key), str)
    )


def risks(text: str) -> set[str]:
    result = {name for name, pattern in DETECT.items() if pattern.search(text)}
    if LOOP.search(text) and IO.search(text):
        result.add("loop")
    return result


def _slot(state: Path, marker: str, session: str) -> Path:
    key = hashlib.sha256((marker + "\0" + session).encode()).hexdigest()
    return state / "pending" / (key + ".json")


def location(state: Path, session: object = None) -> Path | None:
    from harness_core.inbox import native_session

    native = native_session(session)
    return _slot(state, "session_id", native) if native else None


def locations(state: Path) -> set[Path]:
    """CLI reads only directly observed native IDs and their legacy slots."""
    from harness_core.actor import native_markers

    markers = native_markers()
    slots = {_slot(state, "session_id", value) for _, value in markers}
    slots.update(_slot(state, key, value) for key, value in markers)
    if host := os.getenv("T3CODE_THREAD_ID", "").strip():
        slots.add(_slot(state, "T3CODE_THREAD_ID", host))
    return slots


def _seen(data: files.JSON) -> set[str]:
    if not isinstance(data, list) or not all(
        isinstance(t, str) and t in HINTS for t in data
    ):
        raise ValueError
    return set(cast(list[str], data))


def _claim(slot: Path, topics: set[str], *, timeout_s: float = 0) -> set[str]:
    """The pending lock serializes new writers. Never add a second advisory wait for old writers."""
    new = topics.copy()

    def claim(data: files.JSON) -> files.JSON:
        seen = _seen(data)
        new.difference_update(seen)
        return list(sorted(seen | topics))

    if topics:
        files.update_state(
            slot.with_suffix(".seen"), claim, default=[], timeout_s=timeout_s
        )
    return new


def _update_advisory(
    slot: Path, change: Callable[[files.JSON], files.JSON], payload: dict[str, Any]
) -> bool:
    try:
        files.update_state(slot, change, timeout_s=LOCK_S)
        return True
    except HarnessError as exc:
        if exc.code != "state_lock_busy":
            raise
        from harness_core import inbox

        inbox.record_hook("scale", payload, skipped_busy=True)
        return False


def unpack(data: files.JSON) -> tuple[set[str], str]:
    if data == {}:
        return set(), ""
    if not isinstance(data, dict) or data.keys() - {"notify"} != {"topics", "ticket"}:
        raise ValueError
    if data.get("notify", True) is not True:
        raise ValueError
    topics, ticket = data["topics"], data["ticket"]
    if (
        not isinstance(topics, list)
        or not isinstance(ticket, str)
        or not re.fullmatch("[a-f0-9]{24}", ticket)
    ):
        raise ValueError
    valid = {k for k in topics if isinstance(k, str) and k in HINTS}
    if not valid or sorted(valid) != topics:
        raise ValueError
    return valid, ticket


def describe(topics: set[str]) -> str:
    return " ".join(HINTS[k] for k in sorted(topics))


def acknowledge(path: Path, ticket: str) -> None:
    def remove(data: files.JSON) -> files.JSON:
        pending, latest = unpack(data)
        if not pending or latest != ticket:
            raise ValueError
        _claim(path, pending, timeout_s=LOCK_S)
        return {}

    files.update_state(path, remove)


_T3_ENVELOPE_TAGS = re.compile(
    r"<(t3_code_instructions|runtime_info|workspace_folders|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?</\1>",
    re.I,
)
# Case-sensitive: match T3's inner <user_request>, never Antigravity's outer <USER_REQUEST>.
_USER_REQUEST_TAG = re.compile(r"<user_request>\s*([\s\S]*?)\s*</user_request>")


def _prompt_body(prompt: str) -> str:
    """Inspect only the current user message, not T3 wrappers or historical handoffs."""
    cleaned = _T3_ENVELOPE_TAGS.sub("", prompt)
    match = _USER_REQUEST_TAG.search(cleaned)
    body = match.group(1) if match else cleaned
    stripped = body.lstrip()
    if stripped.startswith("Context handoff (") and "\nUser message:\n" in stripped:
        return stripped.rsplit("\nUser message:\n", 1)[1]
    return body


def context(
    event: str, data: dict[str, Any], state: Path, *, defer: bool = False
) -> str:
    if data.get("hook_event_name") != event:
        return ""
    if event == "UserPromptSubmit":
        raw_prompt = data.get("prompt")
        if not isinstance(raw_prompt, str):
            return ""
        prompt = " ".join(
            part
            for part in re.split(r"[.!?]\s+|\n", _prompt_body(raw_prompt))
            if INTENT.search(part)
            and not re.search(
                r"\b(typo|spelling|punctuation|rename only|heading|wording|caption)\b",
                part,
                re.I,
            )
        )
        found = risks(prompt)
        if GROWTH.search(prompt) and not re.search(
            r"\bscale (?:this |the |our |an? )?(?:image|picture|font|logo|icon|canvas|svg)\b",
            prompt,
            re.I,
        ):
            found.add("capacity")
    elif event == "PostToolUse":
        from harness_core import radar

        if radar.tool_failed(data):
            return ""
        found = risks(changed(data))
    else:
        return ""
    if not found:
        return ""
    slot = location(state, data.get("session_id"))
    if not slot:
        return ""
    new: set[str] = set()

    def record(data: files.JSON) -> files.JSON:
        current, _ = unpack(data)
        fresh = found - current
        if event == "UserPromptSubmit":
            new.update(_claim(slot, fresh))
            return data

        queued = isinstance(data, dict) and data.get("notify")
        if defer:
            if fresh and not queued:
                _claim(slot, current)
        elif queued:
            new.update(_claim(slot, fresh))
        elif fresh:
            # Pending topics suppress repeats until acknowledge transfers them to .seen.
            # Prompts take this same slot lock, so the history read cannot race a claim.
            new.update(
                fresh - _seen(files.read_state(slot.with_suffix(".seen"), default=[]))
            )
        result: dict[str, files.JSON] = {
            "topics": list(sorted(current | found)),
            "ticket": secrets.token_hex(12),
        }
        if queued or defer and fresh:
            result["notify"] = True
        return result

    files.ensure_private_dir(slot.parent, base=state)
    if not _update_advisory(slot, record, data) or not new:
        return ""
    if event == "UserPromptSubmit":
        return f"{PLAN} {describe(new)}"
    return f"Scale Architect review hint. {describe(new)} {REVIEW}"


def acp_context(event: str, payload: dict[str, Any], state: Path) -> str:
    """Return only static guidance. An ACP post-edit event cannot append context."""
    if payload.get("hookEventName") != event:
        return ""
    sid = payload.get("conversationId")
    if event == "PostToolUse":
        call: dict[str, Any] = payload.get("toolCall", {})
        if payload.get("error") or call.get("name") not in ("write_file", "edit_file"):
            return ""
        fields: dict[str, Any] = call.get("args", {})
        context(
            event,
            dict(
                hook_event_name=event,
                session_id=sid,
                cwd=payload.get("cwd"),
                tool_name="Edit",
                tool_input={
                    "file_path": fields.get("Path"),
                    "old_string": fields.get("Target"),
                    "new_string": fields.get("Replacement"),
                    "content": fields.get("Content"),
                },
            ),
            state,
            defer=True,
        )
        return ""
    if event == "SessionStart":
        return context(event, dict(hook_event_name=event, session_id=sid), state)
    if event != "PreInvocation":
        return ""
    slot = location(state, sid)
    if slot:
        record = files.read_state(slot)
        if isinstance(record, dict) and record.get("notify"):
            ready: set[str] = set()

            def take(data: files.JSON) -> files.JSON:
                if isinstance(data, dict) and data.pop("notify", False) is True:
                    ready.update(_claim(slot, unpack(data)[0]))
                return data

            if not _update_advisory(slot, take, payload):
                return ""
            if ready:
                return f"Scale Architect review hint. {describe(ready)} {REVIEW}"
    if payload.get("invocationNum") == 0:
        return context(
            "UserPromptSubmit",
            dict(
                hook_event_name="UserPromptSubmit",
                session_id=sid,
                cwd=payload.get("cwd"),
                prompt=payload.get("lastUserInput"),
            ),
            state,
        )
    return ""


def _beside(what: str, ask: Callable[[], str]) -> str:
    """What one of those that come along says. One that fails takes nothing from the others, and is named."""
    try:
        return ask()
    except Exception as exc:
        print(f"{what} not shown ({type(exc).__name__}).", file=sys.stderr)
        return ""


def hook() -> None:
    """These events can supply context only. Omit untrusted values from it."""
    event = sys.argv[2]
    acp = sys.argv[4:] == ["acp"]
    if event not in (ACP_EVENTS if acp else EVENTS):
        return
    data: object = None
    try:
        data = json.load(sys.stdin.buffer)
        handler = acp_context if acp else context
        message = (
            handler(event, cast(dict[str, Any], data), Path(sys.argv[3]))
            if isinstance(data, dict)
            else ""
        )
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        HarnessError,
        RecursionError,
        OverflowError,
    ):
        print("Scale Architect could not read this event or session.", file=sys.stderr)
        message = ""
    if isinstance(data, dict):
        # This process runs at every turn anyway, so it brings the migrations along.
        # It brings what is to be said about other threads as well, also after an edit.
        # And it says that there may be a new commit, which then goes to the one place by itself.
        from harness_core import migration_view, neighbours, shared_wake

        payload, state = cast(dict[str, Any], data), Path(sys.argv[3]).parent
        shared_wake.at_event(state)
        said = _beside("Migrations", lambda: migration_view.at_event(event, payload, state))  # fmt: skip
        # After an edit Antigravity can take no text.
        tells = not acp or event != "PostToolUse"
        others = _beside("Other threads", lambda: neighbours.at_event(payload, state, tells))  # fmt: skip
        # Claude has a hook of its own for this after every step. Codex has this one after an edit.
        waits = ""
        if os.environ.get("T3CODE_THREAD_ID") and (
            event in ("UserPromptSubmit", "PreInvocation")
            or event == "PostToolUse"
            and payload.get("tool_name") == "apply_patch"
        ):
            from harness_core import waiting

            waits = _beside("Waiting messages", lambda: waiting.at_event(event, payload, state))  # fmt: skip
        message = "\n\n".join(filter(None, (message, said, others, waits)))
    if message or acp:
        from harness_core import inbox, said_once

        inbox.emit("scale", data, inbox.context(event, acp, said_once.plain(message)))
