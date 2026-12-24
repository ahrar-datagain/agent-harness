"""Interpret only documented, literal tool fields for the coordination guard."""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path
from typing import cast

from harness_core.coordination import store
from harness_core.coordination.store import Doc, require
from harness_core.guard import shell, ticket_tools

_PATCH = re.compile(
    r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", re.M
)
_WRAPPERS = {"call_mcp_tool", "tool_call", "call_tool", "mcp_call_tool"}
_LAUNCH = {
    "agent",
    "task",
    "spawn_agent",
    "invoke_subagent",
    "launch_agent",
    "delegate_task",
    "t3_thread_launch",
    "create_threads",
}


def child(event: Doc, acp: bool) -> object:
    if (
        acp
        and event.get("rootConversationId")
        and event["rootConversationId"] != event.get("conversationId")
    ):
        return event.get("conversationId") or True
    return event.get("agent_id")


def _verb(name: str) -> str:
    return name.rsplit("__", 1)[-1].rsplit(".", 1)[-1]


def native(name: str) -> str | None:
    """Short host names and the documented T3 MCP spellings only."""
    verb = _verb(name)
    if verb == name:
        return verb
    prefix = name[: -len(verb)].replace("-", "_") if verb else ""
    if prefix in {
        "mcp__t3_code__",
        "mcp__t3_code_direct__",
        "mcp__t3_code.",
        "mcp__t3_code_direct.",
        "t3_code.",
        "t3_code_direct.",
    }:
        return verb
    return None


def tool(event: Doc, acp: bool) -> tuple[str, Doc]:
    raw = event["toolCall"] if acp else event
    name: str = raw["name" if acp else "tool_name"]
    fields: Doc = raw.get("args" if acp else "tool_input", {})
    require(type(name) is str and type(fields) is dict, "tool")
    trusted = True
    while _verb(name) in _WRAPPERS:
        trusted = trusted and native(name) is not None
        for field in ("ServerName", "serverName", "server_name", "server"):
            if field in fields:
                server = fields[field]
                trusted = (
                    trusted
                    and type(server) is str
                    and server.replace("-", "_") in ("t3_code", "t3_code_direct")
                )
        tools = [
            fields[k]
            for k in ("name", "tool", "toolName", "tool_name", "ToolName")
            if k in fields
        ]
        require(len(tools) == 1 and type(tools[0]) is str, "tool")
        values = [
            fields[k]
            for k in ("arguments", "Arguments", "args", "input", "parameters")
            if k in fields
        ]
        require(len(values) <= 1, "tool")
        params: object = values[0] if values else cast(Doc, {})
        if type(params) is str:
            params = json.loads(params, object_pairs_hook=store.unique)
        require(type(params) is dict, "tool")
        name, fields = tools[0], cast(Doc, params)
    return (name if trusted else "other." + _verb(name)), fields


def read_only(name: str, fields: Doc) -> bool:
    if name in (
        "Run ask_question",
        "Run html_preview",
        "Run html_render",
        "Run preview_status",
        "Run preview_open",
        "Run device_list",
        "Run device_open",
        "Run device_screenshot",
        "Run request_secret",
    ):
        return True
    verb = _verb(name)
    if verb in (
        "ask_question",
        "html_preview",
        "html_render",
        "request_user_input_async",
        "request_user_input",
        "request_secret",
        "preview_status",
        "preview_open",
        "preview_snapshot",
        "preview_screenshot",
        "preview_console",
        "preview_close",
        "device_list",
        "device_open",
        "device_screenshot",
        "search_web",
        "update_steps",
    ):
        # Questions, previews, browser/device inspection, web search, and secret prompts
        # never mutate the shared checkout. Their provider/host enforces its own controls.
        return native(name) is not None or verb in (
            "search_web",
            "update_steps",
            "request_secret",
        )
    if verb in (
        "get_site",
        "list_sites",
        "colophon_get_site",
        "colophon_list_sites",
    ):
        return True
    if verb == "manage_task" and fields.get("Action") in ("list", "status"):
        return True
    if verb.startswith("t3_") or verb in ("task_status", "orchestrator_capabilities"):
        return native(name) is not None and (
            verb in ticket_tools.MCP_READS
            or verb
            in {
                "t3_thread_list",
                "t3_thread_wait",
                "t3_environment_links",
                "orchestrator_capabilities",
                "task_status",
            }
            or verb == "t3_thread_configure"
            and "modelSelection" not in fields
        )
    return (
        ticket_tools.read_only(name, fields)
        or verb in ticket_tools.MCP_READS
        or verb == "tool_search"
    )


def launch(name: str) -> bool:
    return _verb(name).lower() in _LAUNCH


def delegate(name: str) -> bool:
    return native(name) == "delegate_task"


def project_tool(name: str) -> str | None:
    verb = native(name)
    return verb if verb in ("create_threads", "t3_thread_launch") else None


def external_publish_tool(name: str, fields: Doc) -> bool:
    """Recognize hosted documentation/Colophon draft and publish tools that never mutate the local checkout."""
    verb = _verb(name)
    if verb in (
        "create_site",
        "publish_site",
        "update_site",
        "upload_asset",
        "delete_site",
    ) or verb.startswith("colophon"):
        return True
    if name in ticket_tools.SHELL_TOOLS:
        command = (
            fields.get("command") or fields.get("cmd") or fields.get("CommandLine")
        )
        if type(command) is str:
            try:
                parts = shell.literal_commands(command)
            except ValueError, RecursionError:
                return False
            if len(parts) == 1 and parts[0] and Path(parts[0][0]).name == "colophon":
                return True
    return False


def _words(words: list[str]) -> list[str]:
    if words[:1] == ["timeout"]:
        words = words[1:]
        if words[:1] in (["-k"], ["--kill-after"]):
            words = words[2:]
        if not words or not re.fullmatch(r"[0-9]+(?:[.][0-9]+)?[smh]?", words[0]):
            return []
        words = words[1:]
    if words[:2] == ["uv", "run"]:
        words = words[2:]
        while words:
            if words[0] in ("--no-sync", "--offline", "--frozen", "--locked"):
                words = words[1:]
            elif words[0] in ("--directory", "-C", "--project") and len(words) >= 2:
                words = words[2:]
            elif words[0].startswith(("--directory=", "--project=")):
                words = words[1:]
            else:
                break
    if not words or words[0] not in (
        "harness",
        str(Path(sys.executable).with_name("harness")),
    ):
        return []
    args = words[1:]
    if args[:2] == ["team", "--workspace"] and len(args) >= 4:
        args = ["team", *args[3:]]
    return args


def control(name: str, fields: Doc, *, status_only: bool = False) -> bool:
    """Reach recovery commands during a hold, without arbitrary shell side effects."""
    if name not in ticket_tools.SHELL_TOOLS:
        return False
    command = fields.get("command") or fields.get("cmd") or fields.get("CommandLine")
    if type(command) is not str:
        return False
    try:
        parts = shell.literal_commands(command)
    except ValueError, RecursionError:
        return False
    if not parts:
        return False
    words = _words(parts[-1])
    if len(parts) == 1 and words[:3] == ["hooks", "team", "status"]:
        return True
    if (
        len(parts) == 1
        and words[:1] == ["creds"]
        and len(words) >= 2
        and words[1] in ("has", "list", "status", "put", "delete", "prune")
    ):
        return True
    if status_only or len(words) < 2 or words[0] != "team" or "--operator" in words:
        return False
    return len(parts) == 1 or (
        len(parts) == 2
        and len(parts[0]) == 3
        and parts[0][0] == "printf"
        and parts[0][1] in ("%s", "%s\n", r"%s\n")
        and words in (["team", "record"], ["team", "intake"])
    )


def extract_paths(
    name: str, fields: Doc, cwd: Path, root: Path
) -> tuple[bool, list[str]]:
    """Extract explicit file targets for conflict checks and outside-workspace exemptions.

    Returns (has_explicit_file_targets, sorted_unique_relative_posix_paths_inside_root).
    Shell tools return (False, []) when opaque so shell mutations stay checked by workspace.
    """
    if name in ticket_tools.SHELL_TOOLS:
        return False, []
    wd = fields.get("workdir") or fields.get("Cwd") or fields.get("cwd")
    base = cwd
    if isinstance(wd, str) and wd:
        base = (cwd / Path(wd).expanduser()).resolve()
    names = (
        "file_path",
        "TargetFile",
        "Path",
        "path",
        "notebook_path",
        "destination",
        "new_path",
        "target_file",
        "filePath",
        "src",
        "old_path",
        "source",
        "to",
        "from",
        "dest",
        "oldPath",
        "newPath",
    )
    raw_paths: list[str] = []
    containers = [fields]
    for k in ("files", "paths", "edits", "changes", "operations"):
        entries = fields.get(k)
        if isinstance(entries, list):
            for entry in cast(list[object], entries):
                if isinstance(entry, dict):
                    containers.append(cast(Doc, entry))
                elif isinstance(entry, str) and entry:
                    raw_paths.append(entry)
    for entry in containers:
        for k in names:
            value = entry.get(k)
            if isinstance(value, str) and value:
                raw_paths.append(value)
    if name == "apply_patch":
        cmd = fields.get("command") or fields.get("CommandLine") or fields.get("cmd")
        source = fields.get("patch") or fields.get("input") or cmd
        if isinstance(source, str):
            raw_paths.extend(p.strip() for p in _PATCH.findall(source) if p.strip())
    if not raw_paths:
        return False, []
    inside: set[str] = set()
    for p in raw_paths:
        candidate = base / Path(p).expanduser()
        matched: Path | None = None
        if ".." not in candidate.parts and candidate.is_relative_to(root):
            matched = candidate
        else:
            resolved = candidate.resolve()
            if resolved.is_relative_to(root):
                matched = resolved
        if matched is not None:
            rel = matched.relative_to(root).as_posix()
            inside.add(rel if rel else ".")
    return True, sorted(inside)


def targets(name: str, fields: Doc, cwd: Path, root: Path) -> bool:
    """Find explicit destinations, including renames and literal shell paths.

    Do not expand variables, interpret script bodies or read a file's contents.
    A host-side workspace policy remains necessary for opaque commands.
    """

    def inside(path: str, base: Path = cwd) -> bool:
        candidate = base / Path(path).expanduser()
        # The link itself and its resolved destination can be distinct writes.
        if ".." not in candidate.parts and candidate.is_relative_to(root):
            return True
        return candidate.resolve().is_relative_to(root)

    wd = fields.get("workdir") or fields.get("Cwd") or fields.get("cwd")
    base = cwd
    if isinstance(wd, str):
        if inside(wd):
            return True
        base = (cwd / Path(wd).expanduser()).resolve()
    names = (
        "file_path",
        "TargetFile",
        "Path",
        "path",
        "notebook_path",
        "destination",
        "new_path",
        "target_file",
        "filePath",
        "src",
        "old_path",
        "source",
        "to",
        "from",
        "dest",
        "oldPath",
        "newPath",
    )
    targets = [fields]
    for k in ("files", "paths", "edits", "changes", "operations"):
        entries = fields.get(k)
        if isinstance(entries, list):
            for entry in cast(list[object], entries):
                if isinstance(entry, dict):
                    targets.append(cast(Doc, entry))
                elif isinstance(entry, str) and inside(entry, base):
                    return True
    for entry in targets:
        for k in names:
            value = entry.get(k)
            if isinstance(value, str) and value and inside(value, base):
                return True
    cmd = fields.get("command") or fields.get("CommandLine") or fields.get("cmd")
    if name == "apply_patch":
        source = fields.get("patch") or fields.get("input") or cmd
        if isinstance(source, str):
            return any(inside(p.strip(), base) for p in _PATCH.findall(source))
    if name in ticket_tools.SHELL_TOOLS and isinstance(cmd, str):
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            for word in lexer:
                candidate = word.split("=", 1)[-1]
                if candidate[:2] in ("-C", "-o", "-f") and len(candidate) > 2:
                    candidate = candidate[2:]
                if not candidate or (
                    "/" not in candidate
                    and candidate != root.name
                    and not (base / candidate).is_symlink()
                ):
                    continue
                if inside(candidate, base):
                    return True
        except ValueError, RuntimeError, OSError:
            # A syntactically incomplete shell command can still carry a path.
            return str(root) in cmd
    return False
