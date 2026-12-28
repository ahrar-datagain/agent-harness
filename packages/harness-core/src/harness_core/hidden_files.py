"""Changes that Git was told not to show.

`git update-index --skip-worktree` and `--assume-unchanged` mark a file, and from then on `git status` and `git diff` are silent
about it, whatever stands in it. People do that for settings of their own machine. So whoever takes open files along finds them
only if he asks for the marks too. Git has no switch that ignores them for one question. That is why it gets a copy of its index
without them. In the repository nothing changes."""

import os
import shutil
import stat
import tempfile
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import own_changes
from harness_core.leak.model import LeakError
from harness_core.leak.repository import git

LISTED: Final = "ls-files", "-v", "--stage", "-z"
"""The question whose answer `marked` reads: a letter for the marks, mode, object and stage, and the path."""
NOT_COMPARED: Final = (
    "Git could not compare it. Check file access and any required filter"
)


class Marked(NamedTuple):
    skipped: list[str]
    assumed: list[str]
    unreadable: set[str]


def _mode(path: Path) -> int | None:
    """Zero for an absent path, None when we cannot tell. Git can skip an inaccessible directory and still succeed."""
    try:
        return path.lstat().st_mode
    except FileNotFoundError, NotADirectoryError:
        return 0
    except OSError:
        return None


def marked(at: Path, rows: Iterable[str]) -> Marked:
    """Ignore absent skip-worktree entries in a sparse checkout. A path we cannot inspect must still be named."""
    found = Marked([], [], set())
    for row in rows:
        about, _, path = row.partition("\t")
        mark = about[:1]
        skipped, assumed = mark in {"S", "s"}, mark.islower()
        if not skipped and not assumed:
            continue
        mode = _mode(at / path)
        if mode is None:
            found.unreadable.add(path)
        if skipped:
            if mode == 0:
                continue
            found.skipped.append(path)
        if assumed:
            found.assumed.append(path)
    return found


def ask(
    at: Path, these: Marked, *args: str, warned: list[str] | None = None
) -> tuple[str, set[str]]:
    """Git's answer and any marked files it could not compare. Never count an unknown comparison as clean."""
    with shown(at, these, keep=these.unreadable) as env:
        try:
            return own_changes.ask(at, *args, env=env, warned=warned), these.unreadable
        except LeakError as exc:
            if not env or exc.detail.get("reason") == "timeout":
                raise
            unknown = _filtered(at, these, env)
            if not unknown:
                raise
    # A missing required filter stops the whole comparison. Keep those paths marked and ask about the rest once.
    unknown |= these.unreadable
    with shown(at, these, keep=unknown) as env:
        return own_changes.ask(at, *args, env=env, warned=warned), unknown


def _filtered(at: Path, these: Marked, env: Mapping[str, str]) -> set[str]:
    """Only regular files need the filter. Git compares a link's target even if its name matches the same pattern."""
    how = "config", "--bool", "-z", "--get-regexp", r"^filter\..*\.required$"
    settings = os.fsdecode(git(at, *how, missing=True)).split("\0")
    required = dict(row.split("\n", 1) for row in settings if row)
    if "true" not in required.values():
        return set()
    data = b"\0".join(map(os.fsencode, {*these.skipped, *these.assumed}))
    how = "check-attr", "--stdin", "-z", "filter"
    rows = own_changes.ask(at, *how, data=data, env=env).split("\0")[:-1]
    return {
        path
        for path, name in zip(rows[::3], rows[2::3], strict=True)
        if name not in {"unspecified", "unset"}
        and required.get(f"filter.{name}.required") == "true"
        and ((mode := _mode(at / path)) is None or stat.S_ISREG(mode))
    }


@contextmanager
def shown(
    at: Path, these: Marked, *, keep: set[str] | None = None
) -> Generator[Mapping[str, str]]:
    """Ask Git with a private index, even when the retry must keep every mark."""
    if not any(these):
        yield {}
        return
    from harness_core.copies_pieces import number

    how = "rev-parse", "--path-format=absolute", "--show-object-format"
    how += "--git-path", "objects", "--git-path", "index"
    kind, objects, name = own_changes.ask(at, *how).split("\n", 2)
    index = Path(name.rstrip("\n"))
    with tempfile.TemporaryDirectory(prefix="harness-index-") as folder:
        copy = Path(folder) / "index"
        shutil.copy2(index, copy)
        when = os.stat(copy)
        env = {"GIT_INDEX_FILE": str(copy)}
        own = _apart(Path(folder) / "git", kind, index.parent)
        own |= env | {"GIT_OBJECT_DIRECTORY": objects}
        # A later 'git status' can advance the index time without checking marked files. Put just those entries
        # back without cached file stats, from the copy itself in case somebody staged more since our first look.
        marks = ("skip-worktree", these.skipped), ("assume-unchanged", these.assumed)
        wanted = {os.fsencode(one) for _, paths in marks for one in paths}
        if keep:
            wanted.difference_update(map(os.fsencode, keep))
        empty = number(b"", kind == "sha256").encode()
        reset: list[bytes] = []
        for row in git(Path(folder), "ls-files", "--stage", "-z", env=own).split(b"\0"):
            about, _, path = row.partition(b"\t")
            if path in wanted and about.endswith(b" 0") and about.split()[1] != empty:
                reset.append(row + b"\0")
                wanted.remove(path)
                if not wanted:
                    break
        # An index in two parts would need the second one in the repository.
        update = "-c", "core.splitIndex=false", "update-index", "-z"
        if reset:
            git(Path(folder), *update, "--index-info", data=b"".join(reset), env=own)
        # An empty blob can't change at the same size and can be 'git add -N'. Keep its intent by clearing only the marks.
        for mark, paths in marks:
            if wanted and (left := wanted.intersection(map(os.fsencode, paths))):
                how = *update, f"--no-{mark}", "--stdin"
                data = b"".join(one + b"\0" for one in left)
                git(Path(folder), *how, data=data, env=own)
        # Unmarked files still need Git's normal same-time check.
        os.utime(copy, ns=(when.st_atime_ns, when.st_mtime_ns))
        # Have 'git diff' drop stat-only differences. It then tries to write even with --no-optional-locks.
        # Reserve the private lock so that it can't run the project's post-index-change hooks.
        params = os.environ.get("GIT_CONFIG_PARAMETERS", "")
        env["GIT_CONFIG_PARAMETERS"] = f"{params} 'diff.autoRefreshIndex=true'".strip()
        copy.with_suffix(".lock").touch()
        yield env


def _apart(at: Path, kind: str, real: Path) -> dict[str, str]:
    """The environment for a Git that knows nothing of the project. Whatever writes an index starts the hooks that are set up
    in the folder of a repository or in anybody's settings, and to look at files must start nothing."""
    for name in ("objects", "refs"):
        (at / name).mkdir(parents=True)
    (at / "HEAD").write_text("ref: refs/heads/none\n")
    settings = (
        f"[core]\nrepositoryformatversion = 1\n[extensions]\nobjectFormat = {kind}\n"
    )
    (at / "config").write_text(settings)
    # The other part of an index that is in two.
    for one in real.glob("sharedindex.*"):
        shutil.copy2(one, at / one.name)
    env = {key: one for key, one in os.environ.items() if not key.startswith("GIT_")}
    nobody = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return env | nobody | {"GIT_DIR": str(at), "GIT_WORK_TREE": str(at)}
