"""What a hook answers its provider with, and which fields of a tool call a guard may see."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any, cast

type Object = dict[str, Any]


def native_session(session: object) -> str:
    from harness_core.actor import native_markers

    if isinstance(session, str) and session.strip():
        return session.strip()
    return next((value for _, value in native_markers()), "")


def emit(reply: Object | str) -> None:
    print(reply if isinstance(reply, str) else json.dumps(reply), flush=True)


def identity(path: Path) -> str:
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def context(event: str, acp: bool, message: str) -> Object:
    if not message:
        return {}
    if acp:
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    return {
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": message}
    }


def deny(acp: bool, message: str) -> Object:
    if acp:
        return {"decision": "deny", "reason": message}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        }
    }


def guard_input(data: Object, acp: bool, cwd: Path) -> Object:
    """Only the fields that a guard of paths or commands needs go on, never a document or what is in it."""
    if acp:
        call: Object = data["toolCall"]
        name = call["name"]
        fields: Object = call["args"]
        if name in ("run_command", "run_shell_command", "execute_command"):
            name = "Bash"
            fields = {
                "command": fields.get("CommandLine")
                or fields.get("command")
                or fields.get("cmd"),
                "cwd": fields.get("Cwd") or fields.get("cwd") or fields.get("workdir"),
            }
            if not fields["command"]:
                raise ValueError
        elif name in (
            "write_file",
            "edit_file",
            "write_to_file",
            "replace_file_content",
            "multi_replace_file_content",
        ):
            name = "Write"
            fields = {
                "file_path": fields.get("Path")
                or fields.get("TargetFile")
                or fields.get("file_path")
                or fields.get("path")
            }
            if not fields["file_path"]:
                raise ValueError
    else:
        name = data["tool_name"]
        if not isinstance(data["tool_input"], dict):
            raise ValueError
        fields = cast(Object, data["tool_input"])
    if not isinstance(name, str):
        raise ValueError
    keep = (
        "file_path",
        "notebook_path",
        "path",
        "cwd",
        "workdir",
        "command",
        "cmd",
        "input",
        "patch",
    )
    return {
        "hook_event_name": "PreToolUse",
        "cwd": str(cwd),
        "tool_name": name,
        "tool_input": {k: fields[k] for k in keep if k in fields},
    }
