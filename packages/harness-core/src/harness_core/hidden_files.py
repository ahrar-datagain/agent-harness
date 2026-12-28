"""Changes that Git was told not to show.

`git update-index --skip-worktree` and `--assume-unchanged` mark a file, and from then on `git status` and `git diff` are silent
about it, whatever stands in it. People do that for settings of their own machine. So whoever takes open files along finds them
only if he asks for the marks too. Git has no switch that ignores them for one question. That is why it gets a copy of its index
without them. In the repository nothing changes."""

import os
import shutil
import stat
import tempfile
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import own_changes, parity
from harness_core.errors import HarnessError
from harness_core.leak.model import LeakError
from harness_core.leak.repository import OID, git
from harness_core.skills import tree

LISTED: Final = "ls-files", "-v", "--stage", "-z"
"""The question whose answer `marked` reads: a letter for the marks, mode, object and stage, and the path."""
NOT_COMPARED: Final = (
    "Git could not compare it. Check file access and any required filter"
)


class Marked(NamedTuple):
    skipped: list[str]
    assumed: list[str]
    unreadable: set[str]
    removed: Mapping[str, str] | None = None
    """Excluded gitlinks staged for deletion. Keep Git from opening them as untracked repositories."""


def _mode(path: Path) -> int | None:
    """Zero for an absent path, None when we cannot tell. Git can skip an inaccessible directory and still succeed."""
    try:
        parity.checked_path(path.parent, allow_missing=True)
        return path.lstat().st_mode
    except FileNotFoundError, NotADirectoryError:
        return 0
    except OSError, parity.UnsafeCheckout:
        return None


class IndexStamp(NamedTuple):
    root: Path
    folder: Path
    listed: Path
    directory: tuple[int, ...]
    identity: tuple[tuple[int, ...], ...]
    index_key: tuple[int, ...]


def _pointer(path: Path, keys: list[tuple[int, ...]], prefix: str = "") -> Path:
    info = path.lstat()
    text = os.fsdecode(tree.read(path, info)).removesuffix("\n")
    name = text.removeprefix(prefix)
    if not text.startswith(prefix) or not name or any(c in name for c in "\0\n\r"):
        raise parity.UnsafeCheckout(path)
    keys.append(tree.key(info))
    return Path(name)


def _location(at: Path) -> tuple[Path, tuple[int, ...]]:
    """One link in Git's name is allowed only if its backlink proves the same alias.
    Check the target and the remaining components separately. Never run Git through the link."""
    if not at.is_absolute():
        raise parity.UnsafeCheckout(at)
    root = Path(at.anchor)
    alias: tuple[int, ...] = ()
    for name in at.parts[1:]:
        if name == "..":
            if alias:
                raise parity.UnsafeCheckout(at)
            root = root.parent
            continue
        part = root / name
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode):
            if alias:
                raise parity.UnsafeCheckout(part)
            alias = tree.key(info)
            root = parity.checked_path(root / part.readlink())
            if tree.key(part.lstat()) != alias:
                raise parity.UnsafeCheckout(part)
        elif stat.S_ISDIR(info.st_mode):
            root = part
        else:
            raise parity.UnsafeCheckout(part)
    return root, alias


def index_stamp(
    at: Path, *, main: Path | None = None, moving: bool = False
) -> IndexStamp:
    """Prove the registration before looking at files and again afterwards.

    A copy starts at Git's registered name, a move can start at the physical folder. In both cases
    the slot has to name precisely that checkout. A submodule or ordinary repository gets no exception.
    """
    keys: list[tuple[int, ...]] = []
    root, alias = _location(at) if main or moving else (parity.checked_path(at), ())
    directory = tree.key(root.lstat())
    dot = parity.checked_path(root / ".git")
    listed = root
    folder = dot
    if not dot.is_dir():
        folder = parity.checked_path(root / _pointer(dot, keys, "gitdir: "))
        if folder.name == ".git" or not folder.is_dir():
            raise parity.UnsafeCheckout(dot)
    store = folder.parent.parent
    if folder.parent.name == "worktrees" and store.name == ".git" and folder != dot:
        if main and store != main / ".git":
            raise parity.UnsafeCheckout(dot)
        if parity.checked_path(folder / _pointer(folder / "commondir", keys)) != store:
            raise parity.UnsafeCheckout(folder)
        back = _pointer(folder / "gitdir", keys)
        target, link = _location(folder / back.parent)
        registered = Path(os.path.abspath(folder / back.parent))
        # Git expands a relative backlink to the physical name in 'worktree list'.
        listed = registered if back.is_absolute() else root
        if back.name != ".git" or at not in (
            (registered, root) if moving else (listed,)
        ):
            raise parity.UnsafeCheckout(back)
        if target != root or (alias and alias != link):
            raise parity.UnsafeCheckout(registered)
        if not link:
            parity.checked_checkout(root, main=main)
        else:
            if not (main or moving):
                raise parity.UnsafeCheckout(registered)
            keys.append(link)
            for part in ("HEAD", "index", "config.worktree", "logs"):
                parity.checked_path(folder / part, allow_missing=True)
        # Creating another slot changes the directory timestamps without changing this registration.
        for path in (store, folder.parent, folder):
            info = path.lstat()
            keys.append((info.st_dev, info.st_ino))
    elif main or root != at or (moving and folder != dot):
        raise parity.UnsafeCheckout(dot)
    else:
        info = folder.lstat()
        keys.append((info.st_dev, info.st_ino))
    head = parity.checked_path(folder / "HEAD")
    keys.append(tree.key(head.lstat()))
    if tree.key(root.lstat()) != directory:
        raise parity.UnsafeCheckout(root)
    try:
        info = (folder / "index").lstat()
    except FileNotFoundError:
        index = ()
    else:
        if not stat.S_ISREG(info.st_mode):
            raise parity.UnsafeCheckout(folder / "index")
        index = tree.key(info)
    return IndexStamp(root, folder, listed, directory, tuple(keys), index)


def submodules(at: Path, paths: Iterable[str]) -> tuple[dict[str, str], set[str]]:
    """Checked-out gitlinks and those we could not inspect. An empty folder can mean an uninitialised submodule."""
    heads: dict[str, str] = {}
    unknown: set[str] = set()
    for path in paths:
        sub = at / path
        mode = _mode(sub)
        if mode is None:
            unknown.add(path)
            continue
        if not stat.S_ISDIR(mode):
            # Removed or replaced by a file or a link. Status will see the change. Never enter the target.
            continue
        try:
            with tree.directory(sub) as folder, os.scandir(folder) as entries:
                if next(entries, None) is None:
                    continue
            index_stamp(sub)
            # Do not accept an answer from a parent repository if the checkout went away.
            # harness: allow-loop-io one question per checked-out repository
            raw = parity.read(
                sub, "rev-parse", "--show-toplevel", "--verify", "HEAD^{commit}"
            )
            root, _, head = os.fsdecode(raw).removesuffix("\n").rpartition("\n")
            if root == str(sub) and OID.fullmatch(head):
                heads[path] = head
            else:
                unknown.add(path)
        except HarnessError, OSError, ValueError:
            unknown.add(path)
    return heads, unknown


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
    at: Path,
    these: Marked,
    *args: str,
    rows: Sequence[str],
    warned: list[str] | None = None,
    skip: set[str] | None = None,
) -> tuple[str, set[str]]:
    """Compare marked and ordinary files together. A broken filter must not hide the rest of the checkout."""
    with shown(at, these, keep=these.unreadable, hide=skip) as env:
        try:
            raw = own_changes.ask(at, *args, env=env, warned=warned)
        except LeakError as exc:
            if exc.detail.get("reason") == "timeout":
                raise
            entries = (row.partition("\t") for row in rows)
            paths = (path for about, _, path in entries if about.endswith(" 0"))
            unknown = _filtered(at, paths, env)
            if not unknown:
                raise
        else:
            # Status may report an edit by size alone, without trying the required filter. Force a comparison
            # for just those ordinary files, like the one we already did for marked files.
            if "status" not in args:
                return raw, these.unreadable
            changed: set[str] = set()
            different_mode: set[str] = set()
            for row in raw.split("\0"):
                if row.startswith("1 ") and row[3] in "MT":
                    _, _, _, _, staged, mode, _, _, path = row.split(" ", 8)
                    if mode.startswith("100"):
                        changed.add(path)
                        if mode != staged:
                            different_mode.add(path)
            changed.difference_update(
                set(these.skipped + these.assumed) - different_mode
            )
            if not changed or not (check := _filtered(at, changed, env)):
                return raw, these.unreadable
            # Even without cached stats a type or permission change can short-circuit the comparison.
            unknown = these.unreadable | (check & different_mode)
            if not (compare := check - different_mode):
                return raw, unknown
            again = these._replace(assumed=[*these.assumed, *compare])
            with shown(at, again, keep=these.unreadable, hide=skip) as fresh:
                try:
                    return own_changes.ask(at, *args, env=fresh, warned=warned), unknown
                except LeakError as exc:
                    if exc.detail.get("reason") == "timeout":
                        raise
            # The first answer already includes the rest, including staged versions.
            return raw, check | these.unreadable

    with shown(
        at, these, keep=unknown | these.unreadable, hide=unknown | (skip or set())
    ) as env:
        raw = own_changes.ask(at, *args, env=env, warned=warned)
    return raw, unknown | these.unreadable


def _filtered(at: Path, paths: Iterable[str], env: Mapping[str, str]) -> set[str]:
    """Only regular files need the filter. Git compares a link's target even if its name matches the same pattern."""
    how = "config", "--bool", "-z", "--get-regexp", r"^filter\..*\.required$"
    settings = os.fsdecode(git(at, *how, missing=True)).split("\0")
    required = dict(row.split("\n", 1) for row in settings if row)
    if "true" not in required.values():
        return set()
    data = b"".join(os.fsencode(path) + b"\0" for path in paths)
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
    at: Path,
    these: Marked,
    *,
    keep: set[str] | None = None,
    hide: set[str] | None = None,
) -> Generator[Mapping[str, str]]:
    """Ask Git with a private index, even when the retry must keep every mark."""
    if not any(these) and not hide:
        yield {}
        return
    from harness_core.copies_pieces import number

    how = "rev-parse", "--path-format=absolute", "--show-object-format"
    how += "--git-path", "objects", "--git-path", "index"
    kind, objects, name = own_changes.ask(at, *how).split("\n", 2)
    index = Path(name.rstrip("\n"))
    with tempfile.TemporaryDirectory(prefix="harness-index-") as folder:
        copy = Path(folder) / "index"
        shutil.copy2(index, copy, follow_symlinks=False)
        when = copy.lstat()
        if not stat.S_ISREG(when.st_mode):
            raise parity.UnsafeCheckout(index)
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
        reset = [
            b"160000 " + oid.encode() + b" 0\t" + os.fsencode(path) + b"\0"
            for path, oid in (these.removed or {}).items()
        ]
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
        if hide:
            # A required filter can fail on an ordinary file too. Only this temporary index gets the mark.
            data = b"".join(os.fsencode(one) + b"\0" for one in hide)
            git(
                Path(folder),
                *update,
                "--assume-unchanged",
                "--stdin",
                data=data,
                env=own,
            )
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
        part = at / one.name
        shutil.copy2(one, part, follow_symlinks=False)
        if not part.is_file(follow_symlinks=False):
            raise parity.UnsafeCheckout(one)
    env = {key: one for key, one in os.environ.items() if not key.startswith("GIT_")}
    nobody = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return env | nobody | {"GIT_DIR": str(at), "GIT_WORK_TREE": str(at)}
