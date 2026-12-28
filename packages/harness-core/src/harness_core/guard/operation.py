"""Which copies a literal Git invocation replaces. No shell execution or repository reads here."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import shell

# Recognize common calls before asking anything about the checkout. Unknown verbs
# can be aliases. Only the operations parsed below can ever lead to a refusal.
_OTHER = frozenset(
    """
    status show log diff diff-index diff-files diff-tree branch tag push fetch
    merge-base ls-files ls-tree ls-remote rev-list rev-parse blame config grep help
    for-each-ref cat-file describe name-rev remote symbolic-ref reflog
    shortlog version check-attr check-ignore check-mailmap show-ref show-branch
    range-diff format-patch whatchanged verify-commit verify-tag count-objects
    hash-object cherry fsck archive notes gc init clone maintenance commit
    merge-tree patch-id var sparse-checkout bisect pack-refs update-ref bundle request-pull
""".split()
)
_RISK = re.compile(
    r"\bgit\b.*\b(reset|restore|checkout|switch|clean|rm|stash|read-tree|checkout-index|"
    r"worktree|pull|mv|merge|submodule|apply|interpret-trailers|cherry-pick)\b",
    re.S,
)


def split(args: list[str]) -> tuple[list[str], list[str]]:
    if "--" not in args:
        return args, []
    at = args.index("--")
    return args[:at], args[at + 1 :]


def _risk(args: list[str]) -> bool:
    name, *rest = args
    flags, _ = split(rest)
    if name in _OTHER:
        return False
    if name in ("apply", "interpret-trailers", "submodule") and any(
        re.search(r"[$`*?\[{]", word) for word in flags
    ):
        # Expansion can introduce a write option or a different subcommand.
        return True
    if name == "submodule":
        # A foreach payload is a command in another checkout. Never use
        # the superproject's files as evidence of what it would discard.
        action = next((word for word in flags if not word.startswith("-")), "")
        return action in ("update", "deinit", "foreach")
    if name == "apply":
        # --apply re-enables writes. An option taking a value can also
        # consume a word that only looks like a request for a preview.
        previews = {"--check", "--stat", "--numstat", "--summary"}
        safe = previews | {"--index", "--cached", "-R", "--reverse", "-v", "--verbose"}
        return previews.isdisjoint(flags) or any(
            word.startswith("-") and word not in safe and word != "-" for word in flags
        )
    if name == "interpret-trailers":
        # Git accepts unambiguous abbreviations of --in-place.
        return any(
            word.startswith("--") and "--in-place".startswith(word) for word in flags
        )
    if name == "clean":
        # An exclusion can literally be called -n, --help, or --dry-run.
        options = iter(flags)
        flags = list[str]()
        for arg in options:
            if arg in ("-e", "--exclude"):
                next(options, None)
            else:
                flags.append(arg)
    if "-h" in flags or "--help" in flags:
        return False
    if name == "stash":
        return not flags or flags[0] not in ("list", "show", "create")
    if name == "worktree":
        return "remove" in flags and any(
            x == "--force" or re.fullmatch("-f+", x) for x in flags
        )
    if name == "mv":
        return any(
            x == "--force" or re.fullmatch("-[vkf]*f[vkf]*", x) for x in flags
        ) and not any(
            x == "--dry-run" or re.fullmatch("-[vkfn]*n[vkfn]*", x) for x in flags
        )
    if name == "reset" and "--soft" in flags:
        return False
    if (
        len(rest) == 2
        and not rest[1].startswith("-")
        and (
            (name == "switch" and rest[0] in ("-c", "--create"))
            or (name == "checkout" and rest[0] == "-b")
        )
    ):
        return False
    if (
        name in ("clean", "add", "rm")
        and "--no-dry-run" not in flags
        and any(
            opt == "--dry-run" or re.fullmatch(r"-[fdqvXxurnA]*n[fdqvXxurnA]*", opt)
            for opt in flags
        )
    ):
        return False
    if name == "add":
        return not rest or any(
            arg in ("--all", "--update", ".", ":/", "-A", "-u", "-au") or "*" in arg
            for arg in rest
        )
    return True


def outside_worktree(args: list[str]) -> bool:
    """A linked worktree still shares stash entries and can remove a neighbour."""
    if not args:
        return False
    if args[0] == "worktree":
        return _risk(args)
    if args[0] == "stash":
        return any(
            arg in {"clear", "drop", "pop", "branch"} for arg in split(args[1:])[0]
        )
    return False


def possible(command: str, folder: Path) -> bool:
    if "git" not in command:
        return False
    try:
        # Look only at commands, including those whose target is unresolved.
        # A resolved read elsewhere in a sequence says nothing about them.
        return any(_risk(args) for args in shell.git_arguments(command, folder))
    except shell.Unreadable, RecursionError:
        return bool(_RISK.search(command))


@dataclass(frozen=True)
class Operation:
    verb: str
    paths: tuple[str, ...] = ()
    source: str = ""  # Empty means the index.
    stage: bool = False
    disk: bool = False
    overlay: bool = False
    branch: bool = False
    ordinary_switch: bool = False
    preview: tuple[str, ...] = ()


def _clean(args: list[str]) -> Operation:
    options, paths = split(args)
    preview: list[str] = []
    while options:
        opt = options.pop(0)
        if opt == "-e" or opt == "--exclude":
            preview.append("--exclude=" + options.pop(0))
        elif opt.startswith("--exclude="):
            preview.append(opt)
        elif opt in ("--quiet", "--force"):
            if opt == "--force":
                preview.append("-f")
        elif re.fullmatch(r"-[fdxXq]+", opt):
            preview.extend("-" + c for c in opt[1:] if c != "q")
        elif opt.startswith("-"):
            raise shell.Unreadable
        else:
            paths.append(opt)
    return Operation("clean", tuple(paths), preview=tuple(preview))


def transfer(args: list[str]) -> bool:
    """An ordinary fetch or pull with an optional remote and branch."""
    if args[:1] not in (["fetch"], ["pull"]):
        return False
    flags = {"--quiet", "-q"}
    if args[0] == "pull":
        flags.update(("--ff-only", "--rebase", "--no-rebase", "-r"))
    names = [arg for arg in args[1:] if arg not in flags]
    return len(names) <= 2 and all(name and not name.startswith("-") for name in names)


def fast_forward(args: list[str]) -> str | None:
    """Only one literal merge target, without other modes or conflicting flags."""
    if args[:1] != ["merge"] or "--ff-only" not in args:
        return None
    flags = {"--ff-only", "--quiet", "-q", "--no-overwrite-ignore"}
    names = [arg for arg in args[1:] if arg not in flags]
    if len(names) == 1 and names[0] and not names[0].startswith("-"):
        return names[0]
    return None


def _ordinary_submodule(args: list[str]) -> bool:
    """Only literal calls that do nothing in a checkout without submodules."""
    words = iter(args)
    quiet = ("-q", "--quiet")
    action = next((word for word in words if word not in quiet), "")
    if action == "update":
        return all(word in (*quiet, "--init", "--recursive") for word in words)
    if action == "foreach":
        for word in words:
            if word in (*quiet, "--recursive"):
                continue
            # A single word is a shell script. Never assume a status prefix
            # proves what follows it, or parse away a command boundary.
            command = list(words) if word == "--" else [word, *words]
            return command in (["git status"], ["git", "status"])
    return False


def parse(args: list[str], revision: Callable[[str], bool]) -> Operation:
    verb, *rest = args
    if verb == "clean":
        return _clean(rest)
    if verb == "submodule" and _ordinary_submodule(rest):
        return Operation(verb)
    if verb == "pull" and transfer(args):
        return Operation("pull", ordinary_switch=True)
    if verb == "cherry-pick" and len(rest) == 1 and not rest[0].startswith("-"):
        return Operation(verb, source=rest[0], ordinary_switch=True)
    if target := fast_forward(args):
        return Operation("merge", source=target, ordinary_switch=True)
    if verb == "add":
        return Operation(verb, tuple(rest))
    if (
        len(rest) == 3
        and not any(s.startswith("-") for s in rest[1:])
        and (
            (verb == "switch" and rest[0] in ("-c", "--create"))
            or (verb == "checkout" and rest[0] == "-b")
        )
    ):
        return Operation(verb, (), rest[-1], ordinary_switch=True)
    options, paths = split(rest)
    if verb == "rm":
        for arg in options:
            if not arg.startswith("-"):
                paths.append(arg)
            elif arg not in (
                "--quiet",
                "--cached",
                "--ignore-unmatch",
            ) and not re.fullmatch("-[qr]+", arg):
                raise shell.Unreadable
        if not paths:
            raise shell.Unreadable
        return Operation(verb, tuple(paths))
    words: list[str] = []
    stage = disk = force = detach = False
    overlay = verb == "checkout"
    source = ""
    while options:
        opt = options.pop(0)
        if not opt.startswith("-"):
            words.append(opt)
        elif opt in ("-q", "--quiet"):
            continue
        elif verb == "reset" and opt in ("--mixed", "--hard"):
            if stage:
                raise shell.Unreadable
            stage, disk = True, opt == "--hard"
        elif verb in ("checkout", "switch") and opt in ("-f", "--force", "--detach"):
            force |= opt != "--detach"
            detach |= opt == "--detach"
        elif verb == "switch" and opt == "--discard-changes":
            force = True
        elif verb in ("restore", "checkout") and opt in ("--overlay", "--no-overlay"):
            overlay = opt == "--overlay"
        elif verb == "restore":
            if opt in ("--staged", "--worktree"):
                stage |= opt == "--staged"
                disk |= opt == "--worktree"
            elif re.fullmatch(r"-[SWq]+", opt):
                stage |= "S" in opt
                disk |= "W" in opt
            elif opt in ("--source", "-s") or opt.startswith(("--source=", "-s")):
                if source:
                    raise shell.Unreadable
                source = (
                    options.pop(0)
                    if opt in ("-s", "--source")
                    else opt.removeprefix("--source=")
                    if opt.startswith("--")
                    else opt[2:]
                )
                if not source:
                    raise shell.Unreadable
            else:
                raise shell.Unreadable
        else:
            raise shell.Unreadable
    if verb == "restore":
        if not (words or paths):
            raise shell.Unreadable
        return Operation(
            verb,
            tuple(words + paths),
            source or ("HEAD" if stage else ""),
            stage,
            disk or not stage,
            overlay,
        )
    if verb in ("checkout", "reset") and "--" not in rest and words:
        if words[0] == "." or not revision(words[0]):
            if disk:
                raise shell.Unreadable
            paths, words = words, []
        else:
            paths, words = words[1:], words[:1]
    if verb == "checkout" and paths:
        if len(words) > 1 or detach:
            raise shell.Unreadable
        return Operation(
            verb, tuple(paths), words[0] if words else "", bool(words), True, overlay
        )
    if len(words) > 1 or (paths and disk):
        raise shell.Unreadable
    if verb == "reset":
        return Operation(verb, tuple(paths), words[0] if words else "HEAD", True, disk)
    if (
        verb not in ("switch", "checkout")
        or paths
        or "--" in rest
        or "--overlay" in rest
        or "--no-overlay" in rest
    ):
        raise shell.Unreadable
    if not words and verb == "switch" and not detach:
        raise shell.Unreadable
    return Operation(
        verb,
        (),
        words[0] if words else "HEAD",
        True,
        True,
        branch=bool(words) and not detach,
        ordinary_switch=not force,
    )
