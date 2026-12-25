"""Changes that Git was told not to show.

`git update-index --skip-worktree` and `--assume-unchanged` mark a file, and from then on `git status` and `git diff` are silent
about it, whatever stands in it. People do that for settings of their own machine. So whoever takes open files along finds them
only if he asks for the marks too. Git has no switch that ignores them for one question. That is why it gets a copy of its index
without them. In the repository nothing changes."""

import os
import shutil
import tempfile
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import own_changes
from harness_core.leak.repository import git

LISTED: Final = "ls-files", "-v", "--stage", "-z"
"""The question whose answer `marked` reads: a letter for the marks, mode, object and stage, and the path."""


class Marked(NamedTuple):
    skipped: list[str]
    assumed: list[str]


def marked(at: Path, rows: Iterable[str]) -> Marked:
    """The files whose changes Git does not show. A folder can have only a part of the files. There the others carry the first
    mark, and they are not missing. So of these only the ones count that are there."""
    found = Marked([], [])
    for row in rows:
        about, _, path = row.partition("\t")
        if about[:1] in {"S", "s"} and os.path.lexists(at / path):
            found.skipped.append(path)
        if about[:1].islower():
            found.assumed.append(path)
    return found


@contextmanager
def shown(at: Path, these: Marked) -> Generator[Mapping[str, str]]:
    """With this environment Git looks at these files too."""
    if not any(these):
        yield {}
        return
    how = "rev-parse", "--path-format=absolute", "--show-object-format"
    how += "--git-path", "objects", "--git-path", "index"
    kind, objects, name = own_changes.ask(at, *how).split("\n", 2)
    index = Path(name.rstrip("\n"))
    with tempfile.TemporaryDirectory(prefix="harness-index-") as folder:
        copy = shutil.copy2(index, Path(folder) / "index")
        when = os.stat(copy)
        env = {"GIT_INDEX_FILE": str(copy)}
        own = _apart(Path(folder) / "git", kind, index.parent)
        own |= env | {"GIT_OBJECT_DIRECTORY": objects}
        for mark, paths in zip(("skip-worktree", "assume-unchanged"), these):
            if paths:
                # An index in two parts would need the second one in the repository.
                how = "-c", "core.splitIndex=false", "update-index", f"--no-{mark}"
                data = b"".join(os.fsencode(one) + b"\0" for one in paths)
                git(Path(folder), *how, "-z", "--stdin", data=data, env=own)
        # By its time Git knows which files it has to compare although they look the same.
        os.utime(copy, ns=(when.st_atime_ns, when.st_mtime_ns))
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
