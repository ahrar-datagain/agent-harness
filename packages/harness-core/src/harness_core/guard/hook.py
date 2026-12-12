"""Hook runtime. Only the standard library and the local decision code are on this path."""

import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from .decision import RULES, Refusal, decide, git


def allowance(state: Path, common: Path) -> Path:
    info = common.stat()
    key = os.fsencode(common.resolve()) + f":{info.st_dev}:{info.st_ino}".encode()
    return state / (hashlib.sha256(key).hexdigest() + ".json")


def exceptions(state: Path, common: Path) -> list[str]:
    path = allowance(state, common)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise ValueError
        rules: list[str] = json.load(stream)
        if type(rules) is not list or any(rule not in RULES for rule in rules):
            raise ValueError
        return rules


def _paths(hit: Refusal) -> tuple[str, bool]:
    default = ("src/a.py", False)
    try:
        data = git(
            hit.root,
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
        )
    except OSError, subprocess.TimeoutExpired:
        return default
    rows = data.rstrip(b"\0").split(b"\0")
    if len(rows) > 5 or not data:
        return default
    names: list[str] = []
    new = False
    for row in rows:
        path = os.fsdecode(row[3:])
        if not path or not path.isprintable() or path.startswith(":"):
            return default
        if row.startswith(b"??"):
            if hit.rule not in ("add", "commit"):
                continue
            new = True
        names.append(shlex.quote(path))
    return (" ".join(names), new) if names else default


def advice(hit: Refusal) -> str:
    if hit.substitution:
        return "The shell runs the Git command inside backticks or $(), which can change shared work. Put the message in single quotes or use git commit -F message.txt -- src/a.py"
    if hit.rule == "push":
        return "This could overwrite or delete the shared main branch. Push your work to a new branch instead, for example git push origin HEAD:refs/heads/acme-fix"
    if hit.rule == "clean":
        return "A forced clean could delete another person's files. Preview with git clean -nd and name only your own paths."
    if hit.rule == "stash":
        return 'The stash is shared and this can move someone else’s work. To test HEAD separately, use d=$(mktemp -d) && git archive HEAD | tar -x -C "$d"'
    names, new = _paths(hit)
    if hit.rule in ("add", "commit"):
        warning = "This can include other people's changes."
        if (hit.gitdir / "MERGE_HEAD").is_file():
            return f"{warning} Stage just your resolved files with git add -- {names} and finish the merge with git commit"
        stage = f"git add -- {names} && " if new else ""
        return f"{warning} For your own files only, add new files first and commit by path, for example {stage}git commit -m 'describe the change' -- {names}"
    option = "--staged " if hit.staged else ""
    return f"This can discard other people's changes. Check git diff HEAD first and name only your files, for example git restore {option}-- {names}"


def deny(reason: str) -> str:
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


def run() -> None:
    state = Path(sys.argv[2])
    event = json.load(sys.stdin.buffer)
    if event["hook_event_name"] != "PreToolUse" or event["tool_name"] != "Bash":
        raise ValueError
    command = event["tool_input"]["command"]
    cwd = event["cwd"]
    if (
        not isinstance(command, str)
        or not isinstance(cwd, str)
        or not os.path.isabs(cwd)
    ):
        raise ValueError

    def allowed(hit: Refusal) -> bool:
        return hit.rule in exceptions(state, hit.common)

    hit = decide(command, cwd, allowed=allowed)
    if hit:
        print(deny(advice(hit)))
