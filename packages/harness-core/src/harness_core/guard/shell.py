"""Read literal shell commands without expanding data or running a shell."""

import os
import re
import shlex
import shutil
from collections.abc import Iterator
from pathlib import Path


class Unreadable(ValueError):
    """This input is incomplete or cannot be interpreted as a literal command."""


_ESCAPE = re.compile(
    r"x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|[0-7]{1,3}"
)
_CHARS = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


def _ansi_escape(text: str, pos: int) -> tuple[str, int]:
    if pos == len(text):
        raise Unreadable
    match = _ESCAPE.match(text, pos)
    if not match:
        char = text[pos]
        if char in "\\'\"?":
            return char, pos + 1
        return _CHARS.get(char, "\\" + char), pos + 1
    code = match.group()
    value = int(code[1:], 16) if code[0] in "xuU" else int(code, 8) % 256
    if not value or value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
        raise Unreadable
    return chr(value), match.end()


# Only fixed standard descriptors and the null device. No other file
# redirection can be assumed to succeed without changing the checkout.
_OUTPUT = re.compile(
    r"""(?:[12]?>&[12]|(?:[12]|&)?>>?[ \t]*(?:/dev/null|'/dev/null'|"/dev/null"))(?=$|[ \t\n;|&>])"""
)


def _scan(
    text: str,
    pos: int = 0,
    end: str = "",
    *,
    array: bool = False,
    literal: bool = False,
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
        elif not redirect and not array:
            args.append(word)
        word = redirect = ""
        started = False

    while pos < len(text):
        c = text[pos]
        pos += 1
        if (
            literal
            and not quote
            and (not started or (c in ">&" and not word.isdigit()))
            and (output := _OUTPUT.match(text, pos - 1))
        ):
            finish()
            pos = output.end()
            continue
        if literal and (
            (not quote and (c in "*?[{}<>()\r" or c == "~" and not started))
            or (quote != "'" and c in "$`")
            or c == "\0"
        ):
            raise Unreadable
        if quote == "$'":
            if c == "'":
                quote = ""
            elif c == "\\":
                escaped, pos = _ansi_escape(text, pos)
                word += escaped
            else:
                word += c
        elif not quote and c == "$" and text.startswith("'", pos):
            quote = "$'"
            pos += 1
            started = True
        elif c == "\\" and quote != "'":
            if pos == len(text):
                raise Unreadable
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
        elif c == "(" and re.fullmatch(r"[a-zA-Z_]\w*\+?=", word):
            # Array elements are data, but substitutions in them still execute.
            children, pos = _scan(text, pos, ")", array=True)
            commands.extend(children)
            word += "()"
        elif c in "<>" and text.startswith("(", pos):
            # A process substitution runs in its own cwd and supplies one path.
            children, pos = _scan(text, pos + 1, ")")
            commands.extend([([], "("), *children, ([], ")")])
            word += c + "()"
            started = True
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
                            raise Unreadable
                docs.clear()
            if c == "(" and end == ")":
                nested, pos = _scan(text, pos, ")", array=array)
                commands.extend([([], "("), *nested, ([], ")")])
                continue
            if c in "|&" and text.startswith(c, pos):
                c += c
                pos += 1
            commands.append((args, c))
            if literal and args:
                # Proof stops at this boundary. The tail may need advice
                # but it cannot prevent an unconditional first invocation.
                return commands, pos
            args = []
        else:
            started = True
            word += c
    finish()
    if end or quote or docs:
        raise Unreadable
    if args:
        commands.append((args, ";"))
    return commands, pos


def directory(base: Path | None, name: str) -> Path | None:
    if any(c in name for c in "$`*?~"):
        return None
    if os.path.isabs(name):
        return Path(name)
    return base / name if base is not None else None


def _git(
    args: list[str], cwd: Path | None, *, locate: bool = True
) -> tuple[Path | None, list[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        i += 1
        if arg.startswith("-C"):
            if arg == "-C" and i == len(args):
                raise Unreadable
            cwd = directory(cwd, arg[2:] or args[i])
            i += len(arg) == 2
        elif arg in ("-c", "--config-env", "--namespace"):
            i += 1
        elif arg.startswith(("--git-dir", "--work-tree", "--bare")):
            if locate:
                return None, []
            i += arg in ("--git-dir", "--work-tree")
        elif arg.startswith(("--help", "--version")) or arg in ("-h", "-v"):
            return None, []
    return cwd, args[i:]


# For each wrapper, flags followed by options that consume a value. Unknown
# modes (including command -v, ionice -p and env -S) have no known command.
_WRAPPERS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "command": (("-p",), ()),
    "exec": (("-c", "-l"), ("-a",)),
    "env": (
        ("-i", "--ignore-environment", "-v", "--debug"),
        ("-u", "--unset", "-C", "--chdir"),
    ),
    "ionice": (("-t", "--ignore"), ("-c", "--class", "-n", "--classdata")),
    "nice": ((), ("-n", "--adjustment")),
    "nohup": ((), ()),
    "setsid": (("-c", "--ctty", "-f", "--fork", "-w", "--wait"), ()),
    "stdbuf": ((), ("-i", "--input", "-o", "--output", "-e", "--error")),
    "time": (
        ("-a", "--append", "-p", "--portability", "-q", "--quiet", "-v", "--verbose"),
        ("-f", "--format", "-o", "--output"),
    ),
    "timeout": (
        ("--foreground", "--preserve-status", "-v", "--verbose"),
        ("-k", "--kill-after", "-s", "--signal"),
    ),
}


# These can change the user, directory or arguments. They only identify a
# candidate for advice. They supply no location for a command or a refusal.
_ADVISORY_WRAPPERS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "sudo": (
        ("-n", "-E", "-H", "-k"),
        ("-u", "--user", "-g", "--group", "-D", "--chdir"),
    ),
    "doas": (("-n",), ("-u",)),
    "xargs": (("-0", "-r", "-t"), ("-I", "-n", "-P", "-L", "-a", "-d")),
}


def _unwrap(
    args: list[str], cwd: Path | None, *, locate: bool = True
) -> tuple[list[str], Path | None]:
    i = 0
    while i < len(args):
        arg = args[i]
        if locate and arg.startswith(("GIT_DIR=", "GIT_WORK_TREE=")):
            return [], None
        if arg in (
            "!",
            "if",
            "elif",
            "while",
            "until",
            "then",
            "do",
            "else",
            "{",
        ) or re.match(r"[a-zA-Z_]\w*=", arg):
            i += 1
            continue
        name = os.path.basename(arg)
        wrapper = _WRAPPERS.get(name)
        if not locate and wrapper is None:
            wrapper = _ADVISORY_WRAPPERS.get(name)
        if wrapper is None:
            break
        flags, values = wrapper
        i += 1
        while i < len(args) and args[i].startswith("-"):
            token = args[i]
            i += 1
            if token == "--" or name == "env" and token == "-":
                break
            if name == "nice" and token[1:].isdigit():
                continue
            if token.startswith("--"):
                opt, eq, value = token.partition("=")
                if opt in flags and not eq:
                    continue
            else:
                # The first option taking a value consumes the rest of a cluster.
                for j, char in enumerate(token[1:], 2):
                    opt = "-" + char
                    if opt not in flags:
                        value = token[j:]
                        break
                else:
                    continue
            if opt not in values:
                if not locate and any("git" in word for word in args[i - 1 :]):
                    raise Unreadable
                return [], None
            if not value:
                if i == len(args):
                    return [], None
                value = args[i]
                i += 1
            if opt in ("-C", "--chdir"):
                cwd = directory(cwd, value)
        if name == "timeout":
            i += 1
    return args[i:], cwd


def git_arguments(command: str, folder: Path) -> Iterator[list[str]]:
    """Recognize Git at command positions even when its working directory is unknown."""
    commands, _ = _scan(command)
    for words, _ in commands:
        args, _ = _unwrap(words, folder, locate=False)
        if not args:
            continue
        name = os.path.basename(args[0])
        if name.lower() == "git":
            _, argv = _git(args[1:], None, locate=False)
            if argv:
                yield argv
        elif name in ("bash", "sh", "dash", "zsh", "ksh"):
            if script := _script(args):
                yield from git_arguments(script, folder)
        elif name == "eval":
            yield from git_arguments(" ".join(args[1:]), folder)
        elif name == "find":
            words = iter(args)
            for word in words:
                if word in ("-exec", "-execdir", "-ok", "-okdir"):
                    action: list[str] = []
                    for token in words:
                        if token in (";", "+"):
                            break
                        action.append(token)
                    yield from git_arguments(shlex.join(action), folder)


def _script(args: list[str]) -> str | None:
    """Find the command string, skipping invocation options but never script arguments."""
    i = 1
    inline = False
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith(("-", "+")) or arg in ("-", "+"):
            break
        i += 1
        if arg.startswith("--"):
            if arg in ("--help", "--version", "--dump-strings", "--dump-po-strings"):
                return None
            if arg in ("--init-file", "--rcfile"):
                i += 1
        else:
            if arg.startswith("-"):
                if "n" in arg:
                    return None
                inline |= "c" in arg
            i += arg.count("o") + arg.count("O")
    return args[i] if inline and i < len(args) else None


def calls(command: str, folder: Path) -> Iterator[tuple[Path, list[str]]]:
    """Track cd and -C in each scope. An unknown cwd stays unknown until an absolute cd."""
    commands, _ = _scan(command)
    cwd: Path | None = folder
    stack: list[Path | None] = []
    for args, op in commands:
        args, effective = _unwrap(args, cwd)
        if args:
            name = os.path.basename(args[0])
            if name == "cd" and op not in ("|", "&"):
                cwd = (
                    directory(cwd, args[-1])
                    if len(args) > 1 and args[-1] != "-"
                    else None
                )
            elif name.lower() == "git":
                path, argv = _git(args[1:], effective)
                if path is not None and argv:
                    yield path, argv
            elif name in ("bash", "sh", "dash", "zsh", "ksh") and effective is not None:
                if script := _script(args):
                    yield from calls(script, effective)
        if op in ("(", "$("):
            stack.append(cwd)
        elif op == ")" and stack:
            cwd = stack.pop()


def literal_commands(text: str) -> list[list[str]]:
    """Only plain commands and pipelines, with no redirects or command substitution.

    The Git scanner can safely discard a redirected path. A general write
    guard has to reject the whole command before that information is lost.
    """
    if any(c in text for c in "<>\x00`") or "$(" in text:
        raise Unreadable
    commands, _ = _scan(text)
    if any(op not in (";", "\n", "|", "||", "&&") for _, op in commands):
        raise Unreadable
    return [words for words, _ in commands if words]


_READ_OPTIONS = frozenset(
    """
    -s --short --porcelain --porcelain=v1 --porcelain=v2 -sb -b --branch -uno
    --stat --name-only --name-status --cached --staged --quiet --oneline -1 --show-toplevel
    """.split()
)


def _inert(args: list[str]) -> bool:
    """Only literal reads that leave the next command's checkout and shell alone."""
    if args[0] in ("true", ":", "pwd", "echo", "ls"):
        return True
    if args[0] != "git":
        return False
    words = iter(args[1:])
    for word in words:
        if word == "-C":
            next(words, None)
        elif word not in ("--no-pager", "--no-optional-locks", "--literal-pathspecs"):
            # In particular, don't skip output files, external commands,
            # configuration overrides or an arbitrary alias.
            if word not in ("status", "diff", "log", "show", "ls-files", "rev-parse"):
                return False
            for arg in words:
                if arg == "--":
                    break
                if arg.startswith("-") and arg not in _READ_OPTIONS:
                    return False
            return True
    return False


def first_git(
    text: str, folder: Path
) -> tuple[Path, list[str], bool, list[tuple[Path, str]]]:
    """The first potentially changing literal Git call and the remaining commands in each shell's own directory."""
    pos = 0
    here = folder.resolve(strict=True)
    if not here.is_dir():
        raise Unreadable
    while pos < len(text):
        commands, pos = _scan(text, pos, literal=True)
        if not commands or any(a or op != "\n" for a, op in commands[:-1]):
            raise Unreadable
        args, op = commands[-1]
        if not args or op not in (";", "\n", "&&", "||", "|"):
            raise Unreadable
        if op in (";", "\n") and _inert(args):
            continue
        tail = text[pos:].lstrip()
        if tail.startswith((";", "|", "&", ")")):
            raise Unreadable
        if op in ("&&", "||", "|") and (not tail or tail.startswith("#")):
            raise Unreadable
        if args[0] == "cd":
            if args[1:2] == ["--"]:
                args.pop(1)
            if (
                len(args) != 2
                or not args[1]
                or args[1].startswith("-")
                or op != "&&"
                or os.environ.get("CDPATH")
            ):
                raise Unreadable
            requested = here / args[1]
            here = requested.resolve(strict=True)
            if here != Path(os.path.normpath(requested)) or not here.is_dir():
                raise Unreadable
            continue
        if tail:
            # An unterminated quote or heredoc may prevent even the first call.
            _scan(tail)
        # A preceding cd persists. A wrapper, git -C or a child shell
        # changes the directory only for the invocation it runs.
        remaining = [(here, tail)] if tail else []
        external = False
        while args:
            if external and args[0] in ("command", "exec"):
                raise Unreadable
            if args[0] in ("command", "exec", "env"):
                external = args[0] in ("exec", "env")
                if args[0] == "env" and args[1:2] in (["-C"], ["--chdir"]):
                    if not args[2]:
                        raise Unreadable
                    here = (here / args[2]).resolve(strict=True)
                    args = args[3:]
                else:
                    args = args[2:] if args[1:2] == ["--"] else args[1:]
            elif (
                args[0] == "timeout"
                and len(args) > 2
                and re.fullmatch(r"[0-9]+[smh]?", args[1])
                and shutil.which("timeout")
            ):
                external = True
                args = args[2:]
            else:
                break
        if not args or not here.is_dir():
            raise Unreadable
        if args[0] in ("sh", "bash", "/bin/sh", "/bin/bash") and args[1:2] == ["-c"]:
            start, argv, literal, rest = first_git(args[2], here)
            return start, argv, literal, rest + remaining
        if args[0] != "git" and not (
            os.path.isabs(args[0])
            and (program := shutil.which("git"))
            and os.path.samefile(args[0], program)
        ):
            raise Unreadable
        literal = False
        args = args[1:]
        while args and args[0].startswith("-"):
            option = args.pop(0)
            if option == "-C":
                path = args.pop(0)
                here = (here / path).resolve(strict=True)
                if not here.is_dir():
                    raise Unreadable
            elif option == "--literal-pathspecs":
                literal = True
            elif option not in ("--no-pager", "--no-optional-locks"):
                raise Unreadable
        return here, args, literal, remaining
    raise Unreadable
