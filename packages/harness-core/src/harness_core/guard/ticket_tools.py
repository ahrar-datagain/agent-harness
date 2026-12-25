"""Conservative read exceptions for the optional pre-tool ticket requirement."""

import os
import re
from typing import Any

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
        "search_web",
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
        "request_secret",
        "ask_question",
        "html_preview",
        "html_render",
        "update_plan",
        "update_steps",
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
        "get_issue_context",
        "find_issue_artifacts",
        "list_delivery",
        "list_todos",
        "list_deadline_reminders",
        "search_delivery",
        "list_milestones",
        "list_issue_work",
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
        "t3_thread_list",
        "t3_thread_search",
        "t3_thread_wait",
        "t3_project_read",
        "t3_project_list",
        "t3_environment_links",
        "pull_request_read",
        "pull_request_list",
        "ci_logs",
        "read_file",
        "read_text_file",
        "list_directory",
        "browser_close",
        "preview_status",
        "preview_open",
        "preview_snapshot",
        "preview_screenshot",
        "preview_console",
        "preview_close",
        "device_list",
        "device_open",
        "device_screenshot",
        "request_secret",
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
        "date",
        "md5sum",
        "sha256sum",
        "shasum",
        "diff",
        "cmp",
        "comm",
        "sort",
        "uniq",
        "ps",
        "pgrep",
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
    if name == "harness" and args[:1] == ["records"]:
        return len(args) > 1 and args[1] in (
            "status",
            "list",
            "resume",
            "asset",
            "files",
        )
    if name == "harness":
        # A caller-supplied executable isn't a read exception.
        if args[:2] in (
            ["tk", "brief"],
            ["tk", "deadlines"],
            ["tk", "artifacts"],
            ["tk", "inbox"],
            ["tk", "coverage"],
            ["tk", "investigation"],
        ):
            return not any(x.startswith("--mcp-client") for x in args[2:])
        return (
            len(args) >= 2
            and (
                (args[0] == "tk" and args[1] in TICKET_READS)
                or (args[0] == "creds" and args[1] in ("has", "list", "status"))
                or (args[0] == "vault" and args[1] in ("list", "read", "uses"))
                or args[:2] == ["hooks", "status"]
                or args[:3] == ["hooks", "ticket", "status"]
                or args[:3] == ["hooks", "team", "status"]
            )
            or args in (["status"], ["vault"])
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
