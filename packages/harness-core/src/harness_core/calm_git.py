"""Git in a checkout where somebody works: the one place that knows what Git starts there, and switches it off.

Git runs programs that are set up in a repository, also for a question that only looks. Such a program can take minutes,
ask something, or change files, and nobody has asked for it. Which ones those are, tried with Git 2.56:

- **Hooks.** From a folder, and since Git 2.54 also from the settings, under any name. Whatever writes a name or the index
  starts them, so `git status` does too as long as it may write.
- **Filters of `.gitattributes`.** `git status` and `git diff` start them for a file that was touched and has the same size.
  In a submodule Git starts a second Git, which has the filters that only this submodule names.
- **The watcher of files** (`core.fsmonitor`), for nearly every question.
- **Programs that show a difference** (`diff.*`), for `diff`, and those that make text of a file also for `log` and `show`.
- **Programs that check a signature**, for `log` and `show`, if it is set that these are shown.

The settings go along in the environment and not with `-c`: a hook or a filter can have a `=` in its name, and `-c` takes
that apart in the wrong place. Programs that merge files are not switched off, because without them the result is another.
"""

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from harness_core.leak import repository

_OFF: Final = {
    "core.hooksPath": os.devnull,
    "core.fsmonitor": "false",
    "maintenance.auto": "false",
    "gc.auto": "0",
    "diff.external": "",
    "log.showSignature": "false",
}
# What of a hook or a filter is said, by the kind. Without `required` Git goes on where the program is missing.
_NAMED: Final = {
    "hook": {"enabled": "false"},
    "filter": {"clean": "", "smudge": "", "process": "", "required": "false"},
}
# Of the settings of whoever calls these stay: which files Git reads, who somebody is, and where a search ends. All else
# can name another repository or a program. `git -c` of a Git that has called us comes in GIT_CONFIG_PARAMETERS, and
# would win over what is said here.
_STAYS: Final = ("GIT_CONFIG_", "GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CEILING_")
# Questions that Git answers from what it has stored, without a look at the files of the checkout. For every other one the
# filters are looked up first.
_FROM_STORE: Final = frozenset(
    "branch cat-file check-attr check-ignore commit-tree config diff-tree for-each-ref fsck log ls-files ls-tree"
    " merge-base merge-tree mktree name-rev patch-id reflog refs remote rev-list rev-parse show show-ref"
    " symbolic-ref tag var version worktree".split()
)
_MODIFIED: Final = re.compile(r"-[a-z]*m[a-z]*$")
_SHOWS_CHANGES: Final = frozenset(
    ("diff", "diff-files", "diff-index", "diff-tree", "log", "show")
)
_NO_PROGRAM: Final = ("--no-ext-diff", "--no-textconv")


def _clean() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_")
        or (key.startswith(_STAYS) and key != "GIT_CONFIG_PARAMETERS")
    }


def _with(env: Mapping[str, str], settings: Mapping[str, str]) -> dict[str, str]:
    """These settings after those that are in the environment already. Of two that are the same the last one counts."""
    count = env.get("GIT_CONFIG_COUNT", "")
    n = int(count) if count.isdecimal() else 0
    said = {**env, "GIT_CONFIG_COUNT": str(n + len(settings))}
    for n, (key, value) in enumerate(settings.items(), n):
        said[f"GIT_CONFIG_KEY_{n}"], said[f"GIT_CONFIG_VALUE_{n}"] = key, value
    return said


def _inside(repo: Path, env: dict[str, str]) -> list[Path]:
    """The submodules that are here, each with what is in it. A question about files goes on into them."""
    found: list[Path] = []
    raw = repository.git(repo, "ls-files", "--stage", "-z", env=env)
    for row in raw.split(b"\0"):
        if row.startswith(b"160000 "):
            at = repo / os.fsdecode(row.partition(b"\t")[2])
            if os.path.lexists(at / ".git"):
                # harness: allow-loop-io one question for each submodule, and there are few
                found += [at, *_inside(at, env)]
    return found


def environment(
    repo: Path, more: Mapping[str, str] | None = None, *, files: bool = True
) -> dict[str, str]:
    """The whole environment for a Git that starts nothing that is set up here, also if it writes a name. It only counts for
    this repository, and only as long as nobody sets something up.

    `more` are settings that the caller needs as well. They win over those of here. Whoever asks nothing about the files
    of the checkout and fetches nothing into its submodules says so with `files`, which saves two questions.

    Not for a command that writes files into a checkout: what a filter makes of them would be missing. And whoever starts
    `git diff`, `log` or `show` with it adds `--no-ext-diff --no-textconv`, which no setting can say. `look` does."""
    env = _with(_clean(), _OFF)
    kinds = "|".join(_NAMED if files else ("hook",))
    asked = ("config", "-z", "--name-only", "--get-regexp", rf"^({kinds})\.")
    named: dict[str, str] = {}
    for at in (repo, *(_inside(repo, env) if files else ())):
        # harness: allow-loop-io the repository, and the few submodules that it has
        for key in os.fsdecode(repository.git(at, *asked, missing=True, env=env)).split(
            "\0"
        )[:-1]:
            kind, _, rest = key.partition(".")
            if name := rest.rpartition(".")[0]:
                named |= {f"{kind}.{name}.{k}": v for k, v in _NAMED[kind].items()}
    return _with(env, {**named, **(more or {})})


def _about_files(what: str, args: Sequence[str]) -> bool:
    """Whether Git looks into files of the checkout for this. Then it can start a filter."""
    if what == "ls-files":
        return any(one == "--modified" or _MODIFIED.match(one) for one in args)
    return what not in _FROM_STORE


def _command(args: Sequence[str]) -> int:
    """Where the name of the command stands, after what is said to Git itself."""
    n = 0
    while n < len(args) and args[n].startswith("-"):
        n += 2 if args[n] in ("-c", "-C") else 1
    return n


def look(
    repo: Path,
    *args: str,
    data: bytes = b"",
    missing: bool = False,
    warned: list[str] | None = None,
    anyway: bool = False,
    more: Mapping[str, str] | None = None,
) -> bytes:
    """What Git says, without changing or starting anything, and without asking another machine for what is not here.

    `more` are settings for this one question."""
    at = _command(args)
    what = args[at] if at < len(args) else ""
    if what in _SHOWS_CHANGES:
        args = (*args[: at + 1], *_NO_PROGRAM, *args[at + 1 :])
    env = (
        environment(repo, more)
        if _about_files(what, args)
        else _with(_clean(), {**_OFF, **(more or {})})
    )
    return repository.git(
        repo,
        "--no-optional-locks",
        *args,
        data=data,
        missing=missing,
        warned=warned,
        anyway=anyway,
        env=env | {"GIT_ALLOW_PROTOCOL": ""},
    )
