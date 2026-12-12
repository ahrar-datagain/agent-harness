"""Read literal shell commands without expanding data or running a shell."""

import os
import re
from collections.abc import Iterator
from pathlib import Path


def _scan(
    text: str, pos: int = 0, end: str = ""
) -> tuple[list[tuple[list[str], str]], int]:
    """Keep operator positions separate from quoted words. Skip here-document data."""
    commands: list[tuple[list[str], str]] = []
    args: list[str] = []
    docs: list[tuple[str, bool]] = []
    quote = word = redirect = ""
    started = False

    def finish() -> None:
        nonlocal word, started, redirect
        if not started:
            return
        if redirect in ("<<", "<<-"):
            docs.append((word, redirect == "<<-"))
        elif not redirect:
            args.append(word)
        word = redirect = ""
        started = False

    while pos < len(text):
        c = text[pos]
        pos += 1
        if c == "\\" and quote != "'":
            if pos == len(text):
                raise ValueError
            escaped = text[pos]
            pos += 1
            if escaped != "\n":
                if quote and escaped not in '"$\\`':
                    word += "\\"
                word += escaped
                started = True
        elif c in ("'", '"') and (not quote or c == quote):
            quote = "" if quote else c
            started = True
        elif not quote and c == end:
            finish()
            if args:
                commands.append((args, ";"))
            return commands, pos
        elif quote != "'" and (c == "`" or c == "$" and text.startswith("(", pos)):
            close = ")" if c == "$" else "`"
            children, pos = _scan(text, pos + (c == "$"), close)
            commands.extend([([], "$("), *children, ([], ")")])
            word += "$()"
            started = True
        elif quote:
            word += c
        elif c == "#" and not started:
            pos = text.find("\n", pos)
            if pos < 0:
                pos = len(text)
        elif c in "<>":
            if word.isdigit():
                started = False
                word = ""
            finish()
            redirect = c
            while pos < len(text) and text[pos] in "<>&-":
                redirect += text[pos]
                pos += 1
        elif c in " \t\r\n;|&()":
            finish()
            if c in " \t\r":
                continue
            if c == "\n":
                for marker, strip in docs:
                    while True:
                        stop = text.find("\n", pos)
                        if stop < 0:
                            stop = len(text)
                        line = text[pos:stop]
                        pos = stop + 1
                        if (line.lstrip("\t") if strip else line) == marker:
                            break
                        if stop == len(text):
                            raise ValueError
                docs.clear()
            if c == "(" and end == ")":
                nested, pos = _scan(text, pos, ")")
                commands.extend([([], "("), *nested, ([], ")")])
                continue
            if c in "|&" and text.startswith(c, pos):
                c += c
                pos += 1
            commands.append((args, c))
            args = []
        else:
            started = True
            word += c
    if end or quote or docs:
        raise ValueError
    finish()
    if args:
        commands.append((args, ";"))
    return commands, pos


def directory(base: Path | None, name: str) -> Path | None:
    if any(c in name for c in "$`*?~"):
        return None
    if os.path.isabs(name):
        return Path(name)
    return base / name if base is not None else None


def _git(args: list[str], cwd: Path | None) -> tuple[Path | None, list[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        i += 1
        if arg.startswith("-C"):
            cwd = directory(cwd, arg[2:] or args[i])
            i += len(arg) == 2
        elif arg in ("-c", "--config-env", "--namespace"):
            i += 1
        elif arg.startswith(
            ("--git-dir", "--work-tree", "--bare", "--help", "--version")
        ) or arg in ("-h", "-v"):
            return None, []
    return cwd, args[i:]


_OPTIONS = {
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "time": {"-f", "--format", "-o", "--output"},
    "nice": {"-n", "--adjustment"},
    "nohup": set[str](),
}


def _unwrap(args: list[str]) -> list[str]:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith(("GIT_DIR=", "GIT_WORK_TREE=")):
            return []
        if arg in (
            "env",
            "command",
            "exec",
            "!",
            "if",
            "then",
            "do",
            "else",
            "{",
        ) or re.match(r"[a-zA-Z_]\w*=", arg):
            i += 1
            continue
        name = os.path.basename(arg)
        if name not in _OPTIONS:
            break
        i += 1
        while i < len(args) and args[i].startswith("-"):
            opt = args[i]
            i += 1
            if opt == "--":
                break
            if opt in ("--help", "--version"):
                return []
            if opt in _OPTIONS[name]:
                i += 1
        if name == "timeout":
            i += 1
    return args[i:]


def calls(
    command: str, folder: Path, substitution: bool = False
) -> Iterator[tuple[Path, list[str], bool]]:
    """Track cd and -C in each scope. An unknown cwd stays unknown until an absolute cd."""
    commands, _ = _scan(command)
    cwd: Path | None = folder
    stack: list[tuple[Path | None, bool]] = []
    for args, op in commands:
        args = _unwrap(args)
        if args:
            name = os.path.basename(args[0])
            if name == "cd" and op not in ("|", "&"):
                cwd = (
                    directory(cwd, args[-1])
                    if len(args) > 1 and args[-1] != "-"
                    else None
                )
            elif name == "git":
                path, argv = _git(args[1:], cwd)
                if path is not None and argv:
                    yield path, argv, substitution
            elif name in ("bash", "sh", "dash", "zsh", "ksh") and cwd is not None:
                for i, arg in enumerate(args[1:], 2):
                    if not arg.startswith("-"):
                        break
                    if "c" in arg and not arg.startswith("--") and i < len(args):
                        yield from calls(args[i], cwd, substitution)
                        break
        if op in ("(", "$("):
            stack.append((cwd, substitution))
            substitution = substitution or op == "$("
        elif op == ")" and stack:
            cwd, substitution = stack.pop()
