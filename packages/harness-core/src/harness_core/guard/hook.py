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


def _changes(hit: Refusal) -> str:
    """Status is context only. A changed path is never evidence of ownership."""
    try:
        data = git(
            hit.root,
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )
    except OSError, subprocess.TimeoutExpired:
        return ""
    rows = data.rstrip(b"\0").split(b"\0")
    if len(rows) > 5 or not data:
        return ""
    names: list[str] = []
    for row in rows:
        path = os.fsdecode(row[3:])
        if not path or not path.isprintable() or path.startswith(":"):
            return ""
        names.append(shlex.quote(path))
    return f" Changed here ({', '.join(names)})."


def advice(hit: Refusal) -> str:
    if hit.substitution:
        return "The shell runs the Git command inside backticks or $(), which can change shared work. Put the message in single quotes or use git commit -F message.txt -- <your files>"
    if hit.rule == "push":
        return "This could overwrite or delete the shared main branch. Use a new branch name in git push origin HEAD:refs/heads/<your-branch>"
    if hit.rule == "clean":
        return "A forced clean could delete another person's files. Preview with git clean -nd and name only your own paths."
    if hit.rule == "stash":
        return "The stash is shared and this can move someone else’s work. To test HEAD separately, use git archive HEAD | tar -x -C <new-empty-folder>"
    changes = _changes(hit)
    if hit.rule in ("add", "commit"):
        warning = f"This can include other people's changes.{changes}"
        if (hit.gitdir / "MERGE_HEAD").is_file():
            return f"{warning} Stage just your resolved files with git add -- <your files> and review git diff --cached before committing the merge without paths or -a."
        return f"{warning} Stage new files first with git add -- <your files> and commit only your changes with git commit -m 'describe the change' -- <your files>"
    option = "--staged " if hit.staged else ""
    return f"This can discard other people's changes.{changes} Check git diff HEAD first and restore only your own changes with git restore {option}-- <your file>"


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

    hit = decide(command, cwd, allowed=allowed, strict=True)
    if hit:
        print(deny(advice(hit)))
