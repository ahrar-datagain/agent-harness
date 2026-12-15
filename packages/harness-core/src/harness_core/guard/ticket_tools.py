"""Conservative read exceptions for the optional pre-tool ticket requirement."""

import os
import re
import shlex
from pathlib import Path
from typing import Any, cast

from . import shell

# Agents must be able to inspect a problem, refresh the ticket and stop
# their own test sessions even when the ticket service cannot be reached.
INSPECT = frozenset(
    {
        "Read",
        "Glob",
        "Grep",
        "LS",
        "ToolSearch",
        "TaskGet",
        "TaskList",
        "TaskOutput",
        "TaskStop",
        "AskUserQuestion",
        "ExitPlanMode",
        "EnterPlanMode",
        "WebSearch",
        "WebFetch",
        "view_file",
        "read_file",
        "list_dir",
        "list_directory",
        "grep_search",
        "search_text",
        "find_by_name",
        "view_file_outline",
        "view_image",
        "read_resource",
        "list_resources",
        "command_status",
        "view_code_item",
        "request_user_input",
        "request_user_input_async",
        "update_plan",
        "list_agents",
        "wait_agent",
        "close_agent",
        "wait",
        "get_terminal_output",
    }
)
MCP_READS = frozenset(
    {
        "whoami",
        "search_tools",
        "get_project",
        "get_issue",
        "search_issues",
        "list_issue_history",
        "list_issue_comments",
        "list_issue_links",
        "list_issue_transitions",
        "list_changes",
        "get_decision",
        "list_decisions",
        "get_site",
        "list_sites",
        "search_sites",
        "read_site",
        "list_site_files",
        "diff_site_versions",
        "t3_thread_read",
        "t3_thread_search",
        "t3_project_read",
        "t3_project_list",
        "pull_request_read",
        "pull_request_list",
        "ci_logs",
        "read_file",
        "read_text_file",
        "list_directory",
        "browser_close",
        "preview_close",
    }
)
SHELL_TOOLS = frozenset(
    {
        "Bash",
        "exec_command",
        "run_command",
        "execute_command",
        "run_shell_command",
        "shell",
        "shell_command",
        "terminal",
    }
)
READ_PROGRAMS = frozenset(
    {
        "pwd",
        "ls",
        "cat",
        "head",
        "tail",
        "wc",
        "stat",
        "du",
        "df",
        "uname",
        "whoami",
        "readlink",
        "realpath",
        "grep",
        "fgrep",
        "egrep",
        "cut",
        "tr",
        "dirname",
        "basename",
        "true",
        "false",
        "which",
        "id",
        "cd",
        "test",
        "[",
        "echo",
    }
)
TICKET_READS = frozenset(
    {
        "refresh",
        "current",
        "doctor",
        "probe",
        "projects",
        "project",
        "list",
        "mine",
        "view",
        "history",
        "comments",
        "links",
        "transitions",
    }
)
GIT_READS = frozenset(
    {
        "status",
        "diff",
        "show",
        "log",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "rev-list",
        "grep",
        "blame",
        "show-ref",
        "cat-file",
        "merge-base",
        "diff-tree",
    }
)


def read_program(words: list[str]) -> bool:
    program, *args = words
    name = os.path.basename(program)
    if name == "timeout":
        if args[:1] in (["-k"], ["--kill-after"]):
            args = args[2:]
        if len(args) < 2 or not re.fullmatch(r"[0-9]+(?:[.][0-9]+)?[smh]?", args[0]):
            return False
        return read_program(args[1:])
    if name in ("sh", "bash", "zsh") and len(args) == 2 and args[0] in ("-c", "-lc"):
        return read_command(args[1])
    if name == "uv" and args[:2] == ["run", "--no-sync"] and len(args) > 2:
        return read_program(args[2:])
    if name == "harness":
        return len(args) >= 2 and (
            (args[0] == "tk" and args[1] in TICKET_READS)
            or args[:2] == ["hooks", "status"]
            or args[:3] == ["hooks", "ticket", "status"]
        )
    if program not in (
        name,
        "/bin/" + name,
        "/usr/bin/" + name,
        "/usr/local/bin/" + name,
        "/opt/homebrew/bin/" + name,
    ):
        return False
    if name == "git":
        while args:
            if args[0] in ("--no-pager", "--no-optional-locks"):
                args = args[1:]
            elif args[0] == "-C":
                args = args[2:]
            else:
                break
        return bool(
            args
            and args[0] in GIT_READS
            and not any(
                a.startswith(
                    (
                        "--output",
                        "--ext-diff",
                        "--textconv",
                        "--exec",
                        "--open-files-in-pager",
                        "-O",
                    )
                )
                for a in args[1:]
            )
        )
    if name == "file":
        return all(
            not arg.startswith("-")
            or arg
            in ("-b", "--brief", "-i", "--mime", "--mime-type", "--mime-encoding", "--")
            for arg in args
        )
    if name == "rg":
        return not any(x.startswith(("--pre", "--hostname-bin")) for x in args)
    if name == "sed":
        return (
            len(args) >= 2
            and args[0] == "-n"
            and bool(re.fullmatch(r"[0-9]+(?:,[0-9$]+)?p", args[1]))
            and not any(x.startswith("-") for x in args[2:])
        )
    if name == "kubectl":
        while args and args[0].startswith("-"):
            option, sep, _ = args[0].partition("=")
            if option not in (
                "--context",
                "--namespace",
                "--kubeconfig",
                "--cluster",
                "--request-timeout",
                "-n",
            ):
                return False
            args = args[1 if sep else 2 :]
        return bool(
            args
            and (
                args[0] in ("get", "describe", "logs", "top", "version", "explain")
                or args[:2] == ["rollout", "status"]
            )
            and not any(a.startswith(("--raw", "--output-watch-events=")) for a in args)
        )
    if name == "systemctl":
        return bool(
            args
            and next((a for a in args if a != "--user"), "")
            in ("is-active", "show", "status", "list-units")
        )
    return name in READ_PROGRAMS


def read_command(command: object) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    try:
        parts = shell.literal_commands(command)
        return bool(parts) and all(read_program(args) for args in parts)
    except ValueError, RecursionError:
        return False


def read_only(name: str, fields: dict[str, Any]) -> bool:
    if name in INSPECT:
        return True
    if name in SHELL_TOOLS:
        return read_command(
            fields.get("command") or fields.get("cmd") or fields.get("CommandLine")
        )
    if name == "write_stdin":
        return fields.get("chars") == ""
    if name.startswith("mcp__"):
        return name.rsplit("__", 1)[-1] in MCP_READS
    return False


def targets(cwd: Path, name: str, fields: dict[str, Any]) -> set[Path]:
    """Collect actual local target directories once, before consulting the service."""

    def resolve(base: Path, value: str) -> Path:
        return (base / Path(value).expanduser()).resolve()

    directories = {cwd}
    base = cwd
    for field in ("cwd", "workdir", "Cwd", "working_directory"):
        value = fields.get(field)
        if isinstance(value, str) and value:
            base = resolve(cwd, value)
            directories.add(base)
    paths = {
        value
        for k in (
            "path",
            "file_path",
            "notebook_path",
            "Path",
            "TargetFile",
            "destination",
            "source",
            "filePath",
        )
        if isinstance(value := fields.get(k), str) and value and "://" not in value
    }
    for key in ("paths", "files", "edits"):
        values = fields.get(key)
        if isinstance(values, list):
            for entry in cast(list[Any], values):
                if isinstance(entry, str):
                    paths.add(entry)
                elif isinstance(entry, dict):
                    for key in ("path", "file_path", "filePath"):
                        item = cast(dict[str, Any], entry).get(key)
                        if isinstance(item, str):
                            paths.add(item)
    text = (
        fields.get("command")
        or fields.get("cmd")
        or fields.get("CommandLine")
        or fields.get("patch")
        or fields.get("input")
    )
    if isinstance(text, str):
        if name == "apply_patch" or "*** Begin Patch" in text:
            paths.update(
                p.strip()
                for p in re.findall(
                    r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$",
                    text,
                    re.M,
                )
            )
        if name in SHELL_TOOLS:
            try:
                lexer = shlex.shlex(text, posix=True, punctuation_chars=";|&<>")
                lexer.whitespace_split = True
                words = list(lexer)
            except ValueError:
                words = []
            for i, word in enumerate(words):
                if i and words[i - 1] in ("cd", "-C", "--directory"):
                    base = resolve(base, word)
                    directories.add(base)
                elif "/" in word and not word.startswith("-") and "://" not in word:
                    paths.add(str(base / Path(word).expanduser()))
    parents = {Path(path).expanduser().parent for path in paths if path}
    directories.update((base / parent).resolve() for parent in parents)
    # Include the resolved destination of an individual linked file, too.
    directories.update(
        (base / path).resolve().parent for path in paths if (base / path).is_symlink()
    )
    return directories
