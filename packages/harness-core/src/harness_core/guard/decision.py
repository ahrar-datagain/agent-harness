"""Identify broad operations before consulting the local repository. No writes or network."""

import os
import re
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .shell import Unreadable, calls, directory

RULES = ("add", "commit", "reset", "checkout", "restore", "clean", "stash", "push")
VERBS = (*RULES, "switch")


class Refusal(NamedTuple):
    rule: str
    root: Path
    gitdir: Path
    common: Path
    staged: bool = False
    substitution: bool = False


def temporary(folder: Path) -> bool:
    actual = folder.resolve()
    return any(
        actual.is_relative_to(Path(p).resolve())
        for p in ("/tmp", "/var/folders", "/dev/shm", os.getenv("TMPDIR"))
        if p and os.path.isabs(p)
    )


def git(folder: Path, *args: str) -> bytes:
    """One local read, with a deadline for the entire process group."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
    )
    with subprocess.Popen(
        # Both can start a program that the settings of a repository name.
        ["git", "-c", "core.fsmonitor=false", "-c", "log.showSignature=false", *args],
        cwd=folder,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as proc:
        try:
            out, _ = proc.communicate(timeout=1)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
        return out if proc.returncode == 0 else b""


def repository(folder: Path) -> tuple[Path, Path, Path] | None:
    if not folder.is_dir():
        return None
    raw = git(
        folder,
        "rev-parse",
        "--show-toplevel",
        "--absolute-git-dir",
        "--path-format=absolute",
        "--git-common-dir",
    )
    fields = raw.splitlines()
    if len(fields) != 3:
        return None
    root, gitdir, common = (Path(os.fsdecode(f)) for f in fields)
    if not all(p.is_absolute() for p in (root, gitdir, common)) or temporary(root):
        return None
    return root, gitdir, common


# Stop short-option clusters at a value. In particular -m-a is a message.
_SHORT = {
    "commit": "mFCct",
    "restore": "s",
    "checkout": "bBo",
    "switch": "cC",
    "clean": "e",
    "push": "or",
    "add": "e",
}
_LONG = {
    "--message",
    "--file",
    "--reuse-message",
    "--reedit-message",
    "--author",
    "--date",
    "--template",
    "--trailer",
    "--fixup",
    "--squash",
    "--cleanup",
    "--source",
    "--conflict",
    "--orphan",
    "--create",
    "--force-create",
    "--exclude",
    "--push-option",
    "--receive-pack",
    "--exec",
    "--pathspec-from-file",
    "--repo",
    "--recurse-submodules",
}
# A path made only of current/parent components, optionally ending in a
# wildcard, names no particular file or folder. Git's top magic can stand alone.
_SWEEP = re.compile(r"(?::/|:\(top\))?(?:\.{1,2}/+)*(?:\.{1,2}|\*{1,2})/*")


def _parse(verb: str, args: list[str]) -> tuple[set[str], list[str], list[str]]:
    flags: set[str] = set()
    words: list[str] = []
    paths: list[str] = []
    it = iter(args)
    for arg in it:
        if arg == "--":
            flags.add("--")
            paths = list(it)
            break
        if arg.startswith("--"):
            opt, eq, value = arg.partition("=")
            flags.add(opt)
            if opt in _LONG:
                if not eq:
                    value = next(it, "")
                if opt == "--repo":
                    words.insert(0, value)
        elif arg.startswith("-") and arg != "-":
            for i, ch in enumerate(arg[1:], 2):
                flags.add("-" + ch)
                if ch in _SHORT.get(verb, ""):
                    if len(arg) == i:
                        next(it, None)
                    break
        else:
            words.append(arg)
    return flags, words, paths


def _push(flags: set[str], args: list[str], cwd: Path) -> bool:
    force = bool(
        flags & {"-f", "--force", "--force-with-lease", "--mirror", "--delete", "-d"}
    )
    if (
        "--mirror" in flags
        or (force or "--prune" in flags)
        and flags & {"--all", "--branches"}
    ):
        return True
    if "--prune" in flags and any(
        spec.removeprefix("+").rpartition(":")[2] in ("*", "refs/*", "refs/heads/*")
        for spec in args[1:]
    ):
        return True
    if not force and not any(s.startswith(("+", ":")) for s in args[1:]):
        return False
    if len(args) < 2 and "--tags" in flags:
        return False
    remote = args[0] if args else "origin"
    implicit = "HEAD"
    if len(args) < 2:
        target = os.fsdecode(
            git(cwd, "rev-parse", "--symbolic-full-name", "@{push}")
        ).strip()
        if target.startswith("refs/remotes/"):
            upstream, _, branch = target.removeprefix("refs/remotes/").partition("/")
            if branch and (not args or upstream == remote):
                remote, implicit = upstream, branch
    protected = {"main", "master"}
    if remote and not remote.startswith("-") and ":" not in remote:
        prefix = f"refs/remotes/{remote}/"
        ref = os.fsdecode(git(cwd, "symbolic-ref", "-q", prefix + "HEAD")).strip()
        if ref.startswith(prefix):
            protected.add(ref[len(prefix) :])
    head = None
    for spec in args[1:] or [implicit]:
        if spec in (":", "+:"):
            # Matching branches. A bare colon alone does not force an update.
            if force or spec == "+:":
                return True
            continue
        if not (force or spec.startswith(("+", ":"))):
            continue
        src, colon, dst = spec.removeprefix("+").partition(":")
        branch = (dst if colon else src).removeprefix("refs/heads/")
        if branch == "HEAD":
            if head is None:
                head = (
                    os.fsdecode(git(cwd, "symbolic-ref", "-q", "HEAD"))
                    .strip()
                    .removeprefix("refs/heads/")
                )
            branch = head
        if branch in protected or branch in ("*", "refs/*"):
            return True
    return False


def _rule(
    verb: str, flags: set[str], words: list[str], paths: list[str], cwd: Path
) -> str | None:
    if (
        flags & {"--help", "-h", "--dry-run"}
        or "-n" in flags
        and verb in ("add", "clean", "push")
    ):
        return None
    if verb in ("restore", "add") and flags & {"-p", "--patch", "-i", "--interactive"}:
        return None
    names = words + paths
    broad = any(name in (":/", ":(top)") or _SWEEP.fullmatch(name) for name in names)
    force = bool(flags & {"-f", "--force", "--discard-changes"})
    match verb:
        case "add" | "commit":
            all_flags = (
                {"--all", "-A", "-u", "--update"} if verb == "add" else {"-a", "--all"}
            )
            if (
                broad
                or not names
                and flags & all_flags
                and "--pathspec-from-file" not in flags
            ):
                return verb
        case "reset":
            if "--hard" in flags:
                return verb
        case "checkout" | "switch":
            if broad:
                return "checkout"
            if force and not paths:
                if (
                    verb == "checkout"
                    and words
                    and "--" not in flags
                    and all((cwd / w).exists() for w in words)
                ):
                    return None
                return "checkout"
        case "restore":
            if broad:
                return verb
        case "clean":
            if force and (broad or not names):
                return verb
        case "stash":
            if not words or words[0] not in ("list", "show", "create"):
                return verb
        case "push":
            if _push(flags, names, cwd):
                return verb
        case _:
            pass
    return None


def decide(
    command: str,
    folder: Path | str,
    *,
    allowed: Callable[[Refusal], bool] | None = None,
    strict: bool = False,
) -> Refusal | None:
    """First definite refusal in a shared checkout, or None for unknown and safe calls."""
    fresh: set[Path] = set()
    try:
        for cwd, argv, substitution in calls(command, Path(folder)):
            verb = argv[0]
            if verb in ("init", "clone"):
                options = iter(argv[1:])
                positional: list[str] = []
                for option in options:
                    if option in (
                        "-b",
                        "--initial-branch",
                        "--branch",
                        "--depth",
                        "--template",
                        "--object-format",
                        "--separate-git-dir",
                        "--origin",
                        "-o",
                        "--config",
                        "-c",
                    ):
                        next(options, None)
                    elif not option.startswith("-"):
                        positional.append(option)
                dest = positional[-1] if positional else "."
                if verb == "clone" and len(positional) == 1:
                    dest = dest.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
                target = directory(cwd, dest)
                if target and not (target / ".git").exists():
                    fresh.add(target.resolve())
                continue
            if verb not in VERBS:
                continue
            flags, words, paths = _parse(verb, argv[1:])
            rule = _rule(verb, flags, words, paths, cwd)
            if not rule or any(cwd.resolve().is_relative_to(p) for p in fresh):
                continue
            repo = repository(cwd)
            if repo:
                hit = Refusal(
                    rule,
                    *repo,
                    staged=bool(flags & {"--staged", "-S"}),
                    substitution=substitution,
                )
                if rule in ("add", "commit") and hit.gitdir != hit.common:
                    continue
                if not allowed or not allowed(hit):
                    return hit
    except Unreadable, RecursionError:
        # A single incomplete or deeply nested line says nothing about hook health.
        return None
    except ValueError, IndexError, OSError, subprocess.TimeoutExpired:
        if strict:
            raise  # The launcher records a value-free fault before letting the command pass.
    return None
