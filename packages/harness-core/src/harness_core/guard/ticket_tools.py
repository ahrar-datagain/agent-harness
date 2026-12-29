"""Conservative read exceptions for the optional pre-tool ticket requirement."""

import os
import re

from . import shell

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
        return (
            len(args) >= 2
            and (
                (args[0] == "creds" and args[1] in ("has", "list", "status"))
                or (args[0] == "vault" and args[1] in ("list", "read", "uses"))
                or args[:3] == ["hooks", "loss", "status"]
            )
            or args == ["vault"]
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
