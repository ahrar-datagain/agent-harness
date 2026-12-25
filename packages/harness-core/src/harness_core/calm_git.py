"""Git in a checkout where somebody works: the one place that knows what Git starts there, and switches it off.

Git runs programs that are set up in a repository, also for a question that only looks. Such a program can take minutes,
ask something, or change files, and nobody has asked for it. Which ones those are, tried with Git 2.56:

- **Hooks.** From a folder, and since Git 2.54 also from the settings, under any name. Whatever writes a name or the index
  starts them, so `git status` does too as long as it may write.
- **Filters of `.gitattributes`.** `git status` and `git diff` start them for a file that was touched and has the same size.
  In a submodule Git starts a second Git, which has the filters that only this submodule names.
- **The watcher of files** (`core.fsmonitor`), for nearly every question.
- **Programs that show a difference** (`diff.*`), for `diff`, and those that make text of a file also for `log` and `show`.
- **Programs that check a signature**, for `log` and `show`, if it is set that these are shown, or the format asks for it.
- **The program that names what an alternate store has** (`core.alternateRefsCommand`), for `fetch`.

The settings go along in the environment and not with `-c`: a hook or a filter can have a `=` in its name, and `-c` takes
that apart in the wrong place. Programs that merge files are not switched off, because without them the result is another.
"""

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from harness_core.errors import HarnessError
from harness_core.leak import repository

_OFF: Final = {
    "core.hooksPath": os.devnull,
    "core.fsmonitor": "false",
    "maintenance.auto": "false",
    "gc.auto": "0",
    "diff.external": "",
    # A submodule is shown by a second Git, which is not told that no program is wanted.
    "diff.submodule": "short",
    "log.showSignature": "false",
    # These two are programs as well, but nobody's. An empty name would be an error. A signature counts as none then.
    "core.alternateRefsCommand": "true",
    **{f"gpg.{kind}program": "false" for kind in ("", "openpgp.", "x509.", "ssh.")},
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
# What the harness asks. All else is refused: a new question has to be tried first, with every program set up that Git has
# a setting for (`tests/test_calm_git.py`). Git answers these from what it has stored.
_FROM_STORE: Final = frozenset(
    "cat-file check-attr check-ignore config diff-tree for-each-ref log ls-files ls-tree merge-base merge-tree mktree"
    " patch-id reflog refs remote rev-list rev-parse show show-ref worktree".split()
)
# Some of these do several things. Of those only these are asked, and without a word they only show something.
_ACTIONS: Final[Mapping[str, tuple[str, ...]]] = {
    "worktree": ("list", "remove"),
    "reflog": ("show",),
    "refs": ("exists", "list", "verify"),
    "remote": ("get-url",),
}
_READS_SETTINGS: Final = frozenset(("--get", "--get-all", "--get-regexp", "--list"))
# Settings that name a program, beside those that are switched off by name.
_PROGRAM: Final = re.compile(r"(?i)(?:hook|filter)\..*|diff\..*\.(?:command|textconv)")
# These can write a name, and then the hooks matter.
_NAMES: Final = frozenset(("init", "symbolic-ref", "update-ref"))
# For these it looks at the files of the checkout, so the filters are looked up as well. The first four also start a second
# Git in each submodule.
_IN_PARTS: Final = frozenset(("diff", "diff-files", "diff-index", "status"))
_FROM_FILES: Final = frozenset((*_IN_PARTS, "hash-object"))
# What can be said to Git itself before the question, and how many words that takes. `-C` is not among them, because the
# programs of another repository would be looked up here.
_BEFORE: Final = {
    **{"-c": 2, "--shallow-file": 2, "--git-dir": 2, "--work-tree": 2},
    **{"--literal-pathspecs": 1, "--no-optional-locks": 1, "--no-replace-objects": 1},
}
# With these a question starts a program, or writes a file. Git also takes the beginning of an option for the whole.
_STARTS: Final = ("--ext-diff", "--filters", "--output", "--submodule", "--textconv")
_WHOLE: Final = frozenset(("--filter", "--text"))
_MODIFIED: Final = re.compile(r"-[a-z]*m[a-z]*$")
_VERBOSE: Final = re.compile(r"-[a-z]*v")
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


def _inside(repo: Path, env: dict[str, str], before: Sequence[str]) -> list[Path]:
    """The submodules that are here. A question about files goes on into them, wherever in the checkout it is asked."""
    before = [one for one in before if one != "--literal-pathspecs"]
    asked = ("ls-files", "--stage", "-z", "--full-name", "--", ":/")
    raw = repository.git(repo, *before, *asked, env=env)
    rows = [row for row in raw.split(b"\0") if row.startswith(b"160000 ")]
    if not rows:
        return []
    top = repository.git(repo, *before, "rev-parse", "--show-toplevel", env=env)
    at = Path(os.fsdecode(top.removesuffix(b"\n")))
    found = (at / os.fsdecode(row.partition(b"\t")[2]) for row in rows)
    return [part for part in found if os.path.lexists(part / ".git")]


def _set_up(
    at: Path, env: dict[str, str], kinds: str, deep: bool, before: Sequence[str] = ()
) -> dict[str, str]:
    """The settings that switch off the hooks and filters of a repository, and of the submodules in it."""
    asked = ("config", "-z", "--name-only", "--get-regexp", rf"^({kinds})\.")
    off: dict[str, str] = {}
    raw = repository.git(at, *before, *asked, missing=True, env=env)
    for key in os.fsdecode(raw).split("\0")[:-1]:
        kind, _, rest = key.partition(".")
        if name := rest.rpartition(".")[0]:
            off |= {f"{kind}.{name}.{k}": v for k, v in _NAMED[kind].items()}
    for inner in _inside(at, env, before) if deep else ():
        try:
            # harness: allow-loop-io two questions for each submodule, and there are few
            off |= _set_up(inner, env, kinds, deep)
        except HarnessError as exc:
            # One that Git can't read starts nothing. One that has not answered in time could.
            if exc.detail.get("reason") == "timeout":
                raise
    return off


def environment(
    repo: Path, more: Mapping[str, str] | None = None, *, files: bool = True
) -> dict[str, str]:
    """The whole environment for a Git that starts nothing that is set up here, also if it writes a name. It only counts for
    this repository, and only as long as nobody sets something up.

    `more` are settings that the caller needs as well. They win over those of here. Whoever asks nothing about the files
    of the checkout and fetches nothing into its submodules says so with `files`, which saves two questions.

    Not for a command that writes files into a checkout, because what a filter makes of them would be missing, and not for
    a commit that has to be signed. Whoever starts `git diff`, `log` or `show` with it adds `--no-ext-diff --no-textconv`,
    which no setting can say. `look` does."""
    return _environment(repo, more, files, files)


def _environment(
    repo: Path,
    more: Mapping[str, str] | None,
    files: bool,
    deep: bool,
    before: Sequence[str] = (),
) -> dict[str, str]:
    env = _with(_clean(), _OFF)
    kinds = "|".join(_NAMED if files else ("hook",))
    off = _set_up(repo, env, kinds, deep, before)
    return _with(env, {**off, **(more or {})})


def _question(args: Sequence[str]) -> int:
    """Where the question stands, after what is said to Git itself. An error of whoever asks if it is none of those above."""
    n = 0
    while n < len(args) and args[n].startswith("-"):
        name, value, _ = args[n].partition("=")
        if name == "-c" and _sets_a_program(*args[n + 1 : n + 2]):
            raise TypeError(f"calm_git.look sets no {args[n + 1]!r}")
        n += 1 if value and name in _BEFORE else _BEFORE.get(name, len(args) + 1)
    what = args[n] if n < len(args) else ""
    if what not in _FROM_STORE | _NAMES | _FROM_FILES:
        raise TypeError(f"calm_git.look asks nothing like {' '.join(args[: n + 1])!r}")
    if not _only_that(what, args[n + 1 :]):
        raise TypeError(f"calm_git.look asks no {' '.join(args[n : n + 3])!r}")
    never = (*_STARTS, "--verbose") if what == "status" else _STARTS
    for one in _options(args[n + 1 :]):
        name = one.partition("=")[0]
        starts = len(name) > 2 and any(option.startswith(name) for option in never)
        if starts and name not in _WHOLE or what == "status" and _VERBOSE.match(one):
            raise TypeError(f"calm_git.look asks no {what} with {name!r}")
    return n


def _sets_a_program(setting: str = "") -> bool:
    """Whether `name=value` names a program that Git would start then. To switch one off once more is no harm."""
    name, _, value = setting.partition("=")
    off = {one.lower(): said for one, said in _OFF.items()}.get(name.lower())
    return value != off if off is not None else bool(_PROGRAM.fullmatch(name))


def _only_that(what: str, args: Sequence[str]) -> bool:
    """Whether a command that does several things is asked for one that is known here."""
    options = _options(args)
    words = [one for one in args if one not in options]
    if what in _ACTIONS:
        return words[0] in _ACTIONS[what] if words else what != "worktree"
    if what != "config" or _READS_SETTINGS.intersection(options):
        return True
    # Its name alone reads a setting, and with a value it is written.
    writes = len(words) == 2 and not _sets_a_program("=".join(words))
    return not options and (len(words) == 1 or writes)


def _options(args: Sequence[str]) -> list[str]:
    ends = [args.index(end) for end in ("--", "--end-of-options") if end in args]
    return [one for one in args[: min(ends, default=None)] if one.startswith("-")]


def _about_files(what: str, args: Sequence[str]) -> bool:
    """Whether Git looks into files of the checkout for this. Then it can start a filter."""
    if what == "ls-files":
        return any(one == "--modified" or _MODIFIED.match(one) for one in args)
    return what in _FROM_FILES or what == "worktree" and "remove" in args


def _into_parts(what: str, args: Sequence[str]) -> bool:
    """Whether Git starts a second one in each submodule, to see if somebody has changed something in there."""
    said = [one for one in _options(args) if one.startswith("--ignore-submodules")]
    passed = ("--ignore-submodules", "--ignore-submodules=all")
    return what in (*_IN_PARTS, "worktree") and (not said or said[-1] not in passed)


def look(
    repo: Path,
    *args: str,
    data: bytes = b"",
    missing: bool = False,
    warned: list[str] | None = None,
    anyway: bool = False,
    more: Mapping[str, str] | None = None,
) -> bytes:
    """What Git says, without starting anything, and without asking another machine for what is not here. Only a question that
    is known above. It changes nothing but what the question itself says: a name, a setting, a worktree that goes. `more`
    are settings for this one."""
    at = _question(args)
    what = args[at]
    if what in _SHOWS_CHANGES:
        args = (*args[: at + 1], *_NO_PROGRAM, *args[at + 1 :])
    if (files := _about_files(what, args)) or what in _NAMES:
        deep = files and _into_parts(what, args[at + 1 :])
        env = _environment(repo, more, files, deep, args[:at])
    else:
        env = _with(_clean(), {**_OFF, **(more or {})})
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
