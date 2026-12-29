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
    "diff.submodule": "short",
    "log.showSignature": "false",
    "core.alternateRefsCommand": "true",
    **{f"gpg.{kind}program": "false" for kind in ("", "openpgp.", "x509.", "ssh.")},
}
_NAMED: Final = {
    "hook": {"enabled": "false"},
    "filter": {"clean": "", "smudge": "", "process": "", "required": "false"},
}
_STAYS: Final = ("GIT_CONFIG_", "GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CEILING_")
_FROM_STORE: Final = frozenset(
    "cat-file check-attr check-ignore config diff-tree for-each-ref log ls-files ls-tree merge-base merge-tree mktree"
    " patch-id reflog refs remote rev-list rev-parse show show-ref worktree".split()
)
_ACTIONS: Final[Mapping[str, tuple[str, ...]]] = {
    "worktree": ("list", "remove"),
    "reflog": ("show",),
    "refs": ("exists", "list", "verify"),
    "remote": ("get-url",),
}
_READS_SETTINGS: Final = frozenset(("--get", "--get-all", "--get-regexp", "--list"))
_PROGRAM: Final = re.compile(r"(?i)(?:hook|filter)\..*|diff\..*\.(?:command|textconv)")
_NAMES: Final = frozenset(("init", "symbolic-ref", "update-ref"))
_IN_PARTS: Final = frozenset(("diff", "diff-files", "diff-index", "status"))
_FROM_FILES: Final = frozenset((*_IN_PARTS, "hash-object"))
_BEFORE: Final = {
    **{"-c": 2, "--shallow-file": 2, "--git-dir": 2, "--work-tree": 2},
    **{"--literal-pathspecs": 1, "--no-optional-locks": 1, "--no-replace-objects": 1},
}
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
    count = env.get("GIT_CONFIG_COUNT", "")
    n = int(count) if count.isdecimal() else 0
    said = {**env, "GIT_CONFIG_COUNT": str(n + len(settings))}
    for n, (key, value) in enumerate(settings.items(), n):
        said[f"GIT_CONFIG_KEY_{n}"], said[f"GIT_CONFIG_VALUE_{n}"] = key, value
    return said


def _inside(repo: Path, env: dict[str, str], before: Sequence[str]) -> list[Path]:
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
    asked = ("config", "-z", "--name-only", "--get-regexp", rf"^({kinds})\.")
    off: dict[str, str] = {}
    raw = repository.git(at, *before, *asked, missing=True, env=env)
    for key in os.fsdecode(raw).split("\0")[:-1]:
        kind, _, rest = key.partition(".")
        if name := rest.rpartition(".")[0]:
            off |= {f"{kind}.{name}.{k}": v for k, v in _NAMED[kind].items()}
    for inner in _inside(at, env, before) if deep else ():
        try:
            off |= _set_up(inner, env, kinds, deep)
        except HarnessError as exc:
            if exc.detail.get("reason") == "timeout":
                raise
    return off


def environment(
    repo: Path, more: Mapping[str, str] | None = None, *, files: bool = True
) -> dict[str, str]:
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
    name, _, value = setting.partition("=")
    off = {one.lower(): said for one, said in _OFF.items()}.get(name.lower())
    return value != off if off is not None else bool(_PROGRAM.fullmatch(name))


def _only_that(what: str, args: Sequence[str]) -> bool:
    options = _options(args)
    words = [one for one in args if one not in options]
    if what in _ACTIONS:
        return words[0] in _ACTIONS[what] if words else what != "worktree"
    if what != "config" or _READS_SETTINGS.intersection(options):
        return True
    writes = len(words) == 2 and not _sets_a_program("=".join(words))
    return not options and (len(words) == 1 or writes)


def _options(args: Sequence[str]) -> list[str]:
    ends = [args.index(end) for end in ("--", "--end-of-options") if end in args]
    return [one for one in args[: min(ends, default=None)] if one.startswith("-")]


def _about_files(what: str, args: Sequence[str]) -> bool:
    if what == "ls-files":
        return any(one == "--modified" or _MODIFIED.match(one) for one in args)
    return what in _FROM_FILES or what == "worktree" and "remove" in args


def _into_parts(what: str, args: Sequence[str]) -> bool:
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
