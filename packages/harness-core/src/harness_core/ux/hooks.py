"""Local UX guidance and optional planning checks. No application code on this path."""

import hashlib
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any, cast

from harness_core import files, inbox
from harness_core.errors import HarnessError

from . import EXTENSIONS, SCRIPTS

PROMPT = re.compile(
    r"\b(?:ux|ui|front[- ]?end|usability|accessibility|user journey|user interface|screen|wireframe|redesign|usability test|bulk actions?|data grid|checkout flow|modal|dialog|dropdown|toolbar)\b",
    re.I,
)
INTENT = "Use walkthrough. Name the operator, starting state and next decision. Capture a baseline, including failed attempts. Inspect the product and design guidance before editing."
NEED = "This workspace requires a task plan for UI edits. Review the intended journey and run harness ux plan --bind --root ROOT --plan PLAN in this session."
REVIEW = "Run the affected journey before reporting success. Include reload, denied access, mixed outcomes, effort and independent review. Use harness ux pending for the reminder."
FAULT = "UX hook could not check this event. Check harness ux hooks status and the workspace plan."
SESSION_VARS = (
    "T3CODE_THREAD_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
)
CHILD_VARS = ("CLAUDE_CODE_AGENT_ID", "CLAUDE_CODE_SUBAGENT_ID", "CODEX_SUBAGENT_ID")
type Payload = dict[str, Any]
EDIT_PATHS = EXTENSIONS | SCRIPTS


def workspace(state: Path, root: Path) -> Path:
    return state / "workspaces" / inbox.identity(root.resolve())


def locate(
    state: Path, where: Path, ancestors: dict[Path, Path | None] | None = None
) -> Path | None:
    """Cache only within the current callback. Re-read policy on every new event."""
    if not where.is_absolute():
        raise ValueError
    current = where.resolve()
    checked: list[Path] = []
    match: Path | None = None
    for folder in (current, *current.parents):
        if ancestors is not None and folder in ancestors:
            match = ancestors[folder]
            break
        checked.append(folder)
        path = state / "workspaces" / inbox.identity(folder)
        if os.path.lexists(path / "policy.json"):
            match = path
            break
    if ancestors is not None:
        ancestors.update(dict.fromkeys(checked, match))
    return match


def enable(state: Path, root: Path, policy: str, *, scripts: bool = False) -> None:
    if not root.is_dir() or policy not in ("advisory", "require", "off"):
        raise ValueError
    folder = workspace(state, root)
    files.ensure_private_dir(folder, base=state)

    def change(value: files.JSON) -> files.JSON:
        if (
            isinstance(value, dict)
            and value.get("mode") == policy
            and value.get("scripts") == scripts
            and re.fullmatch("[0-9a-f]{24}", str(value.get("generation")))
        ):
            return value
        return {"mode": policy, "generation": secrets.token_hex(12), "scripts": scripts}

    files.update_state(folder / "policy.json", change, timeout_s=1)


def session(
    folder: Path, event: Payload, *, scripts_only: bool = False
) -> tuple[str, Path | None]:
    policy = files.read_state(folder / "policy.json")
    if not isinstance(policy, dict):
        raise ValueError
    mode, generation = policy["mode"], policy["generation"]
    if (
        not isinstance(mode, str)
        or mode not in ("require", "advisory", "off")
        or not isinstance(generation, str)
        or not re.fullmatch("[0-9a-f]{24}", generation)
        or type(policy.get("scripts")) is not bool
    ):
        raise ValueError
    if scripts_only and not policy["scripts"]:
        return "off", None
    ids = {
        k: os.environ[k] for k in SESSION_VARS + CHILD_VARS if os.getenv(k, "").strip()
    }
    child = event.get("agent_id")
    if event.get("rootConversationId") and event["rootConversationId"] != event.get(
        "conversationId"
    ):
        child = event.get("conversationId") or True
    if child and child not in [
        ids.get(k) for k in CHILD_VARS + ("ANTIGRAVITY_CONVERSATION_ID",)
    ]:
        return mode, None
    if not ids:
        native = event.get("conversationId") or event.get("session_id")
        if not isinstance(native, str) or not native.strip():
            return mode, None
        ids["session"] = native
    token = hashlib.sha256(
        json.dumps([generation, ids], sort_keys=True).encode()
    ).hexdigest()
    return mode, folder / "sessions" / (token + ".json")


def _record(value: files.JSON) -> dict[str, files.JSON]:
    if not isinstance(value, dict):
        raise ValueError
    if not value:
        return {}
    if set(value) != {"plan", "ticket", "pending", "notify"}:
        raise ValueError
    plan = value["plan"]
    if plan is not None and (
        not isinstance(plan, str) or not re.fullmatch("[0-9a-f]{64}", plan)
    ):
        raise ValueError
    ticket = value["ticket"]
    if ticket is None:
        if value["pending"] is not True:
            raise ValueError
    elif not isinstance(ticket, str) or not re.fullmatch("[0-9a-f]{24}", ticket):
        raise ValueError
    if type(value["pending"]) is not bool or type(value["notify"]) is not bool:
        raise ValueError
    return value


def update(
    slot: Path,
    *,
    plan: str | None = None,
    ack: str | None = None,
    edit: bool = False,
    defer: bool = False,
) -> bool:
    """Invalidate every issued ticket. Unread edits share one durable reminder."""
    signal = False

    def transition(data: files.JSON) -> files.JSON:
        nonlocal signal
        value = _record(data)
        if ack is not None:
            if value.get("ticket") != ack:
                raise HarnessError("ux_ticket_changed")
            return {}
        signal = edit and not value.get("pending")
        return {
            "plan": plan or value.get("plan"),
            # Only a reader needs a token. Consecutive edits before that read
            # leave identical state, so update_state skips the fsync and rename.
            "ticket": None if edit else secrets.token_hex(12),
            "pending": bool(edit or value.get("pending")),
            "notify": bool(value.get("notify") or signal and defer),
        }

    files.ensure_private_dir(slot.parent, base=slot.parent.parent)
    files.update_state(slot, transition, timeout_s=1)
    return signal


def local(
    state: Path, root: Path, *, plan: str | None = None, ack: str | None = None
) -> dict[str, files.JSON]:
    folder = locate(state, root.resolve())
    if not folder:
        raise HarnessError("ux_not_enabled")
    mode, slot = session(folder, {})
    if mode == "off":
        raise HarnessError("ux_not_enabled")
    if slot is None:
        raise HarnessError("ux_session_unknown")
    if plan is not None or ack is not None:
        update(slot, plan=plan, ack=ack)
    data = _record(files.read_state(slot, default={}))
    if data.get("pending") and data.get("ticket") is None:

        def issue(value: files.JSON) -> files.JSON:
            current = _record(value)
            # Another reader may already have issued or acknowledged it.
            if current.get("pending") and current.get("ticket") is None:
                current["ticket"] = secrets.token_hex(12)
            return current

        data = _record(files.update_state(slot, issue, timeout_s=1))
    return {
        "mode": mode,
        "pending": bool(data.get("pending")),
        "ticket": data.get("ticket"),
        "plan_sha256": data.get("plan"),
    }


def targets(data: Payload, acp: bool, cwd: Path) -> set[Path]:
    if acp:
        call: Payload = data["toolCall"]
        if call["name"] not in ("write_file", "edit_file"):
            return set()
        raw: Payload = call["args"]
        paths = [
            raw.get("Path")
            or raw.get("TargetFile")
            or raw.get("file_path")
            or raw.get("path")
        ]
    else:
        tool = data.get("tool_name")
        if tool not in ("Write", "Edit", "MultiEdit", "apply_patch"):
            return set()
        args: Payload = data["tool_input"]
        if tool == "apply_patch":
            source = args.get("command") or args.get("patch") or args.get("input")
            if not isinstance(source, str):
                raise ValueError
            paths = re.findall(
                r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$",
                source,
                re.M,
            )
            if not paths:
                raise ValueError
        else:
            paths = [args.get("file_path")]
    if not all(isinstance(p, str) and p.strip() for p in paths):
        raise ValueError
    return {
        cwd / str(p).strip()
        for p in paths
        if Path(str(p).strip()).suffix.lower() in EDIT_PATHS
    }


def respond(event: str, data: Payload, state: Path, *, acp: bool = False) -> Payload:
    if data.get("hookEventName" if acp else "hook_event_name") != event:
        return {}
    cwd = Path(data.get("cwd") or os.getcwd())
    if event in ("PreToolUse", "PostToolUse"):
        if event == "PostToolUse" and (data.get("error") or data.get("is_error")):
            return {}
        touched = targets(data, acp, cwd)
        # A patch can touch thousands of siblings. Resolve each directory once and
        # perform at most one update per affected root, even across a rename.
        dirs: dict[Path, bool] = {}
        for path in touched:
            dirs[path.parent] = (
                dirs.get(path.parent, True) and path.suffix.lower() in SCRIPTS
            )
        scopes: dict[Path, bool] = {}
        ancestors: dict[Path, Path | None] = {}
        for parent, only_scripts in dirs.items():
            folder = locate(state, parent, ancestors)
            if folder:
                scopes[folder] = scopes.get(folder, True) and only_scripts
        remind = False
        for folder, only_scripts in scopes.items():
            try:
                mode, slot = session(folder, data, scripts_only=only_scripts)
            except OSError, ValueError, KeyError, HarnessError:
                if event == "PreToolUse":
                    return inbox.deny(acp, FAULT)
                raise
            if mode == "off":
                continue
            if event == "PreToolUse":
                if mode == "require":
                    try:
                        if not slot or not _record(
                            files.read_state(slot, default={})
                        ).get("plan"):
                            return inbox.deny(acp, NEED)
                    except OSError, ValueError, HarnessError:
                        return inbox.deny(acp, FAULT)
                continue
            if not slot or update(slot, edit=True, defer=acp):
                remind = True
        return inbox.context(event, acp, REVIEW) if remind and not acp else {}
    folder = locate(state, cwd)
    if not folder:
        return {}
    mode, slot = session(folder, data)
    if mode == "off":
        return {}
    pending = _record(files.read_state(slot, default={})) if slot else {}
    if event == "SessionStart":
        if pending.get("pending"):
            return inbox.context(event, acp, REVIEW)
        if pending.get("plan"):
            return inbox.context(
                event, acp, "Resume walkthrough with the bound plan. " + REVIEW
            )
    if event == "PreInvocation" and slot and pending.get("notify"):
        due = False

        def consume(v: files.JSON) -> files.JSON:
            nonlocal due
            current = _record(v)
            if current.get("notify"):
                due = True
                current["notify"] = False
            return current

        files.update_state(slot, consume, timeout_s=1)
        if due:
            return inbox.context(event, True, REVIEW)
    if (
        event == "UserPromptSubmit"
        or event == "PreInvocation"
        and data.get("invocationNum") == 0
    ):
        prompt = data.get("lastUserInput" if acp else "prompt")
        if isinstance(prompt, str):
            if pending.get("pending") and re.search(
                r"\b(ready|ship|review|release|handoff)\b", prompt, re.I
            ):
                return inbox.context(event, acp, REVIEW)
            if PROMPT.search(prompt):
                return inbox.context(
                    event,
                    acp,
                    INTENT
                    + (
                        " " + NEED
                        if mode == "require" and not pending.get("plan")
                        else ""
                    ),
                )
    return {}


def hook() -> None:
    event = sys.argv[2]
    state = Path(sys.argv[3])
    acp = sys.argv[4:] == ["acp"]
    if not (state / "workspaces").is_dir():
        print("{}")
        return
    payload: object = None
    try:
        payload = json.load(sys.stdin.buffer)
        if not isinstance(payload, dict):
            raise ValueError
        output = respond(event, cast(Payload, payload), state, acp=acp)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        HarnessError,
        RecursionError,
        RuntimeError,
    ):
        # A malformed edit must not block other projects just because a policy exists elsewhere.
        output = {}
        if event == "PreToolUse":
            try:
                candidate = (
                    cast(Payload, payload).get("cwd")
                    if isinstance(payload, dict)
                    else None
                )
                root = locate(
                    state,
                    Path(candidate)
                    if isinstance(candidate, str) and Path(candidate).is_absolute()
                    else Path.cwd(),
                )
                if root and session(root, {})[0] == "require":
                    output = inbox.deny(acp, FAULT)
            except OSError, ValueError, KeyError, HarnessError:
                output = inbox.deny(acp, FAULT)
        elif event != "PostToolUse" or not acp:
            output = inbox.context(event, acp, FAULT)
    inbox.emit("ux", payload, output)
