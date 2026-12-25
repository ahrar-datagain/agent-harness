"""Folders in which a check can start at once: the files of a commit, its packages, and what Python has compiled before.

Each machine keeps a few places for each project and kind. A place has the same path every time, and one run has it at a
time. From run to run only what differs is written. What a run has left is removed, but for what is safe to keep:

- packages, as long as every file that decides about them is the same, and nobody has changed them,
- `__pycache__`, as long as the source file has not been touched since.

**A place that could be wrong is made new and not used**: its holder was ended, or it could not be tidied up. With
`cold` nothing of an earlier run is used but the installed Python packages. That is for a release.

The files come from a store of this machine (`put`), to which only what is new travels (`bring`). No commit goes along,
so no name, no address and no history. A store is for one day. After two more it is removed.
"""

import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Final

from harness_core import content
from harness_core.errors import HarnessError

ROOT: Final = Path("~/harness-places")
_DAY_S: Final = 86_400
_STORE_DAYS: Final = 2
_PLACE_DAYS: Final = 2
_PACKAGE_DAYS: Final = 14
_TOLD: Final = 40  # So many of the last trees are named to whoever wants to bring one.
_BASES: Final = 9  # A changed file is written against these. Git looks at no more.
_BUILD_S: Final = 1500
_CACHE: Final = "__pycache__"
_MODULES: Final = "node_modules"
# What tools put into the packages while they run. It is worth less than knowing that the packages are untouched.
_IN_MODULES: Final = (".cache", ".vite", ".vite-temp")
_PYTHON: Final = ("uv.lock", "pyproject.toml", ".python-version")
_NODE: Final = (
    "package.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    "package-lock.json",
    ".npmrc",
    ".pnpmfile.cjs",
)

type Files = Mapping[bytes, tuple[bytes, bytes]]


@dataclass
class Place:
    """`path` is the top of the project. A command gets `env` on top of its own, and `hold` as one of its open files: then
    nobody else gets the place while anything of the command is left, whoever has been ended before."""

    path: Path
    env: dict[str, str]
    hold: int
    warm: bool
    files_ms: int = 0
    packages_ms: int = 0
    wrong: str = field(default="", init=False)

    def spoiled(self, why: str) -> None:
        """It was ended in the middle, or may have changed what is kept. The next run gets a new one."""
        self.wrong = why or "spoiled"


# --- the store ------------------------------------------------------------------------------------------------------


def _git(
    store: Path,
    *argv: str,
    data: bytes | None = None,
    source: IO[bytes] | None = None,
    env: Mapping[str, str] | None = None,
) -> bytes:
    done = subprocess.run(
        ["git", f"--git-dir={store}", *argv],
        env={**content.ENV, **(env or {})},
        stdin=source,
        input=None if source else data or b"",
        capture_output=True,
        check=False,
        umask=0o022,  # So the files look the same, whoever takes the place.
    )
    if done.returncode:
        step = next((word for word in argv if not word.startswith("-")), "git")
        raise HarnessError("workplace_git_failed", detail={"step": step})
    return done.stdout


@contextmanager
def _lock(path: Path, how: int) -> Generator[bool]:
    """Whether it could be had. Only with `LOCK_NB` it may not be."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, how)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _today(root: Path, project: str) -> Path:
    """What the store of today and its lock are called, without their endings."""
    return root / "stores" / project / time.strftime("%Y-%m-%d", time.gmtime())


def _stores(root: Path, project: str) -> list[Path]:
    """The newest first."""
    with suppress(FileNotFoundError):
        found = [
            one for one in (root / "stores" / project).iterdir() if one.suffix == ".git"
        ]
        return sorted(found, reverse=True)
    return []


def _rows(store: Path) -> list[list[str]]:
    """A commit and its tree in each row, the newest last."""
    try:
        rows = [line.split() for line in (store / "known").read_text().splitlines()]
    except FileNotFoundError:
        return []
    return [row for row in rows if len(row) == 2]


def known(root: Path, project: str) -> list[str]:
    """The last trees that are in the store of today, the newest last. Whoever brings a new one leaves out what is in them."""
    today = _today(root, project).with_suffix(".git")
    trees = dict.fromkeys(tree for _, tree in reversed(_rows(today)))
    return [*trees][:_TOLD][::-1]


def packed(repo: Path, tree: str, there: Iterable[str]) -> Generator[bytes]:
    """What is in this tree and in none of those that are there, in blocks. The ones that nobody has here say nothing."""
    asked = "".join(f"{one}\n" for one in there).encode()
    said = content.git(
        repo, "cat-file", "--batch-check=%(objecttype) %(objectname)", data=asked
    )
    here = [row.split()[1] for row in said.splitlines() if row.startswith(b"tree ")]
    want = tree.encode() + b"\n" + b"".join(b"^%s\n" % one for one in here)
    new = content.git(repo, "rev-list", "--objects", "--stdin", data=want)
    bases = b"".join(b"-%s\n" % one for one in here[-_BASES:])
    with tempfile.TemporaryFile() as listed:
        listed.write(bases + new)
        listed.seek(0)
        with subprocess.Popen(
            ["git", "-C", repo, "pack-objects", "--stdout", "-q", "--threads=1"],
            env=content.ENV,
            stdin=listed,
            stdout=subprocess.PIPE,
        ) as sender:
            assert sender.stdout is not None
            try:
                while block := sender.stdout.read(1 << 16):
                    yield block
            finally:
                sender.stdout.close()
                if sender.poll() is None:
                    with suppress(subprocess.TimeoutExpired):
                        sender.wait(5)
                    sender.kill()
        if sender.returncode:
            raise HarnessError("workplace_git_failed", detail={"step": "pack-objects"})


def put(root: Path, project: str, commit: str, tree: str, pack: IO[bytes]) -> None:
    """Take what has been brought into the store of today, and prove that nothing of the tree is missing.

    Two may do that at once: Git gives an object its name only when it is whole."""
    day = _today(root, project)
    store = day.with_suffix(".git")
    with _lock(day.with_suffix(".lock"), fcntl.LOCK_SH):
        if not (store / "HEAD").exists():
            new = Path(tempfile.mkdtemp(prefix="new-", dir=store.parent))
            _git(new, "init", "-q", "--bare", "--template=")
            # It can be filled again at any time, so nobody waits for the disk.
            _git(new, "config", "core.fsync", "none")
            _git(new, "config", "gc.auto", "0")
            try:
                new.rename(store)
            except OSError:
                shutil.rmtree(new)  # Somebody else was first.
        # By its number: Git goes on where the file stands, and Python may have read ahead.
        os.lseek(pack.fileno(), 0, os.SEEK_SET)
        if int.from_bytes(os.pread(pack.fileno(), 4, 8)) > 2000:
            _git(store, "index-pack", "--stdin", "--fix-thin", source=pack)
        else:
            _git(store, "unpack-objects", "-q", source=pack)
        _git(store, "rev-list", "--objects", "--quiet", tree)
        with open(store / "known", "a") as rows:
            rows.write(f"{commit} {tree}\n")


def has(root: Path, project: str, commit: str, tree: str) -> bool:
    """Whether it was brought today already. It stays for two more days."""
    today = _stores(root, project)[:1]
    return any(
        [commit, tree] in _rows(store)
        for store in today
        if store == _today(root, project).with_suffix(".git")
    )


def forget_store(root: Path, project: str) -> None:
    """Something in the store of today is wrong. The next one who brings something fills a new one."""
    day = _today(root, project)
    with _lock(day.with_suffix(".lock"), fcntl.LOCK_EX):
        _away(root, day.with_suffix(".git"))


# --- tidying up -----------------------------------------------------------------------------------------------------


def _away(root: Path, path: Path) -> None:
    """Take it out of the way at once. It is removed later, when nobody waits (`_tidy`)."""
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return
    old = root / "old"
    old.mkdir(parents=True, exist_ok=True)
    path.rename(Path(tempfile.mkdtemp(dir=old)) / path.name)


def _remove(path: Path) -> None:
    """Remove a folder for good, also what a test has left without the right to change it."""

    def let_in(act: Any, name: str, _error: BaseException) -> None:
        with suppress(OSError):
            os.chmod(os.path.dirname(name), 0o700)
            if not os.path.islink(name) and os.path.isdir(name):
                os.chmod(name, 0o700)
                shutil.rmtree(name, ignore_errors=True)
            else:
                act(name)

    shutil.rmtree(path, onexc=let_in)


def _swept(top: Path, files: Files, keep: frozenset[str]) -> None:
    """Remove whatever is neither in the commit nor kept. What a file has in it is Git's to look at."""
    folders = {b""}
    for name in files:
        while (name := os.path.dirname(name)) not in folders:
            folders.add(name)
    left = [b""]
    while left:
        base = left.pop()
        here = os.path.join(os.fsencode(top), base)
        with os.scandir(here) as entries:
            for entry in list(entries):
                name = os.path.join(base, entry.name)
                inside = entry.is_dir(follow_symlinks=False)
                if inside and name in folders:
                    if (
                        stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode) & 0o700
                        != 0o700
                    ):
                        os.chmod(entry.path, 0o755)
                    left.append(name)
                elif inside and os.fsdecode(entry.name) in keep:
                    if entry.name == os.fsencode(_CACHE):
                        _compiled(Path(os.fsdecode(entry.path)), base, files)
                elif inside:
                    _remove(Path(os.fsdecode(entry.path)))
                elif name not in files:
                    os.unlink(entry.path)


def _compiled(cache: Path, base: bytes, files: Files) -> None:
    """Python believes a compiled file by the second and the size of its source. Two versions can have both. So only one
    stays that was written after its source was last touched, which no program can pretend."""
    for one in list(os.scandir(cache)):
        source = one.name.split(".", 1)[0] + ".py"
        try:
            fresh = (
                os.path.join(base, os.fsencode(source)) in files
                and one.is_file(follow_symlinks=False)
                and os.lstat(cache.parent / source).st_ctime_ns
                < one.stat(follow_symlinks=False).st_mtime_ns
            )
        except FileNotFoundError:
            fresh = False
        if not fresh and one.is_dir(follow_symlinks=False):
            _remove(Path(one.path))
        elif not fresh:
            os.unlink(one.path)


def _tidy(root: Path) -> None:
    """Remove what nobody has used for days, and what was taken out of the way. Nobody waits for it."""
    now = time.time()
    with suppress(FileNotFoundError):
        for one in (root / "old").iterdir():
            _remove(one)
    with _lock(root / "tidy.lock", fcntl.LOCK_EX | fcntl.LOCK_NB) as mine:
        marker = root / "tidied"
        if not mine or (marker.exists() and now - marker.stat().st_mtime < 3600):
            return
        marker.touch()
        # By its name, and not by the time of its folder: that one doesn't move when something is stored deeper in it.
        first = time.strftime("%Y-%m-%d", time.gmtime(now - _STORE_DAYS * _DAY_S))
        for lock in root.glob("stores/*/*.lock"):
            if lock.stem < first:
                with _lock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB) as free:
                    if free:
                        _away(root, lock.with_suffix(".git"))
                        lock.unlink()
        for lock in root.glob("places/*/*.lock"):
            said = lock.with_suffix(".json")
            if said.exists() and now - said.stat().st_mtime > _PLACE_DAYS * _DAY_S:
                with _lock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB) as free:
                    if free:
                        _all_away(root, lock.with_suffix(""))
        for done in root.glob("packages/*/.complete"):
            if now - done.stat().st_mtime > _PACKAGE_DAYS * _DAY_S:
                with _lock(
                    done.parent.with_suffix(".lock"), fcntl.LOCK_EX | fcntl.LOCK_NB
                ) as free:
                    if free:
                        _away(root, done.parent)
        # What a run left that was ended. A command has its temporary files for a day at most.
        for one in (
            *root.glob("tmp/*"),
            *root.glob("cold/*"),
            *root.glob("stores/*/new-*"),
        ):
            if now - one.stat().st_mtime > _DAY_S:
                _away(root, one)
    with suppress(FileNotFoundError):
        for one in (root / "old").iterdir():
            _remove(one)


def _all_away(root: Path, place: Path) -> None:
    """A place with all that is kept beside it, but for its lock."""
    for end in ("", ".env", ".bin", ".index", ".json"):
        _away(root, place.with_name(place.name + end))


# --- packages -------------------------------------------------------------------------------------------------------


def _key(files: Files, names: Sequence[str], *more: str) -> str:
    """One word for all files that decide about the packages. It changes with each of them."""
    told = hashlib.sha256("\n".join(more).encode())
    for name in sorted(files):
        base = os.path.basename(name).decode(errors="replace")
        first = name.split(b"/", 1)[0]
        wanted = base in names or (
            base.startswith("requirements") and base.endswith(".txt")
        )
        if wanted or first in (b"patches", b"constraints"):
            told.update(b"\n%s %s" % (name, files[name][1]))
    return told.hexdigest()[:16]


def _call(argv: Sequence[str | Path], folder: Path, env: Mapping[str, str]) -> None:
    """Build something. What it says is only of use if it fails."""
    tool = Path(argv[0]).name
    with tempfile.TemporaryFile() as said:
        try:
            done = subprocess.run(
                argv,
                cwd=folder,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=said,
                stderr=said,
                timeout=_BUILD_S,
                check=False,
                umask=0o022,
            ).returncode
        except OSError, subprocess.TimeoutExpired:
            done = -1
        if done:
            said.seek(0)
            print(said.read().decode(errors="replace")[-4000:], file=sys.stderr)
            raise HarnessError("workplace_packages_failed", detail={"tool": tool})


def _uv() -> str:
    return shutil.which("uv") or str(Path.home() / ".local/bin/uv")


def _python(
    root: Path, top: Path, files: Files, version: str, said: dict[str, Any], own: Path
) -> dict[str, str]:
    """The packages of Python, as `.venv` at the top of the project."""
    env, uv = {**os.environ, "UV_PYTHON_DOWNLOADS": "automatic"}, _uv()
    if b"uv.lock" in files:
        # The project itself is installed there by its path. So each place has its own, and uv changes only what differs.
        made, key = own, _key(files, _PYTHON)
        if said.get("python") != key or not made.exists():
            said["python"] = ""
            _call(
                [uv, "sync", "--locked", "--quiet"],
                top,
                env | {"UV_PROJECT_ENVIRONMENT": str(made)},
            )
            said["python"] = key
    else:
        wanted = next(
            name
            for name in ("requirements-test.txt", "requirements.txt")
            if name.encode() in files
        )
        bound = "constraints/api.txt"
        more = (
            ["-c", bound]
            if wanted == "requirements.txt" and bound.encode() in files
            else []
        )
        made = root / "packages" / f"py-{_key(files, _PYTHON, version)}"
        with _lock(made.with_suffix(".lock"), fcntl.LOCK_EX):
            if not (made / ".complete").exists():
                _away(root, made)
                _call(
                    [
                        uv,
                        "venv",
                        "-q",
                        "--seed",
                        *(["--python", version] if version else []),
                        made,
                    ],
                    top,
                    env,
                )
                _call(
                    [
                        uv,
                        "pip",
                        "install",
                        "-q",
                        "--python",
                        made / "bin/python",
                        "-r",
                        wanted,
                        *more,
                    ],
                    top,
                    env,
                )
            (made / ".complete").touch()
    (top / ".venv").symlink_to(made)
    return {"VIRTUAL_ENV": str(made), "PATH": f"{made}/bin"}


def _modules(top: Path, files: Files) -> list[Path]:
    """Each folder with packages of Node: beside a `package.json`, and nowhere else."""
    rows = [
        Path(os.fsdecode(name)).parent
        for name in files
        if os.path.basename(name) == b"package.json"
    ]
    return [top / row / _MODULES for row in rows if (top / row / _MODULES).is_dir()]


def _seen(folders: Iterable[Path]) -> str:
    """One word for how all packages look from outside: names, sizes, times. 84,000 entries take 0.3 seconds."""
    told = hashlib.sha256()
    for folder in folders:
        for name in _IN_MODULES:
            if (folder / name).exists():
                _remove(folder / name)
        left, rows = [str(folder)], list[str]()
        while left:
            with os.scandir(left.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        left.append(entry.path)
                        rows.append(entry.path)
                    else:
                        info = entry.stat(follow_symlinks=False)
                        rows.append(
                            f"{entry.path} {info.st_mode} {info.st_size} {info.st_mtime_ns}"
                        )
        told.update("\n".join(sorted(rows)).encode(errors="surrogateescape"))
    return told.hexdigest()


def _node(top: Path, files: Files, said: dict[str, Any], own: Path) -> dict[str, str]:
    """The packages of Node. pnpm in the version that the project names, or npm."""
    env = {
        **os.environ,
        "HUSKY": "0",
        "CI": "true",
        "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
    }
    node = shutil.which("node")
    if node is None:
        raise HarnessError("workplace_packages_failed", detail={"tool": "node"})
    path, argv = "", ["npm", "ci", "--no-audit", "--no-fund"]
    if b"pnpm-lock.yaml" in files:
        named = json.loads((top / "package.json").read_text())["packageManager"]
        version = named.split("@", 1)[1].split("+", 1)[0]
        tool = Path.home() / f".cache/node/corepack/v1/pnpm/{version}/bin/pnpm.cjs"
        if not tool.exists():
            # It fetches the version and compares it with the checksum that package.json names.
            _call(["corepack", "pnpm", "--version"], top, env)
        own.mkdir(exist_ok=True)
        (own / "pnpm").write_text(f'#!/bin/sh\nexec node "{tool}" "$@"\n')
        (own / "pnpm").chmod(0o755)
        path, argv = (
            str(own),
            ["node", str(tool), "install", "--frozen-lockfile", "--prefer-offline"],
        )
    key = _key(files, _NODE, os.path.realpath(node), str(os.stat(node).st_mtime_ns))
    if said.get("node") != key:
        said["node"] = ""
        for folder in _modules(top, files):
            _remove(folder)
        _call(argv, top, env)
        said["modules"] = _seen(_modules(top, files))
        said["node"] = key
    return {"PATH": path} if path else {}


# --- a place --------------------------------------------------------------------------------------------------------


def _find(root: Path, project: str, commit: str) -> tuple[Path, str]:
    for store in _stores(root, project):
        for one, tree in reversed(_rows(store)):
            if one == commit:
                return store, tree
    raise HarnessError("workplace_no_commit")


def _written(store: Path, tree: str, top: Path, index: Path) -> None:
    """Make every file of the commit exact. Git looks at each one that is there, and writes only what differs."""
    env = {"GIT_INDEX_FILE": str(index)}
    _git(store, f"--work-tree={top}", "read-tree", "--reset", "-u", tree, env=env)


def _free(pool: Path) -> tuple[int, Path] | None:
    """The first place that nobody has, with its lock. Up to one for every four processors."""
    pool.mkdir(parents=True, exist_ok=True)
    for number in range(1, max(2, (os.cpu_count() or 1) // 4) + 1):
        lock = os.open(
            pool / f"{number}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600
        )
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            continue
        return lock, pool / str(number)
    return None


def _note(place: Path, said: Mapping[str, Any]) -> None:
    new = place.with_name(f"{place.name}.json.new")
    new.write_text(json.dumps(said))
    new.rename(place.with_name(f"{place.name}.json"))


@contextmanager
def take(
    project: str,
    commit: str,
    kind: str,
    *,
    cold: bool = False,
    root: Path | None = None,
    python: str = "",
) -> Generator[Place]:
    """A folder with exactly this commit and its packages, for one run. It is given back at the end, whatever happens.

    The commit has to be in the store (`bring`). `python` is the version for a project that names none. If all kept places
    are in use, or with `cold`, the run gets a fresh folder, and that is removed at the end.
    """
    root = (root or ROOT).expanduser()
    since = time.monotonic()
    store, tree = _find(root, project, commit)
    had = None if cold else _free(root / "places" / f"{project}-{kind}")
    if had is None:
        (root / "cold").mkdir(parents=True, exist_ok=True)
        fresh = Path(tempfile.mkdtemp(prefix=f"{kind}-", dir=root / "cold"))
        lock = os.open(fresh / "lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        own = fresh / "src"
    else:
        lock, own = had
    said = dict[str, Any]()
    with suppress(FileNotFoundError, ValueError):
        said = json.loads(own.with_name(f"{own.name}.json").read_text())
    if said.get("busy", True) or not own.is_dir():
        _all_away(root, own)  # Its holder was ended in the middle, or it is new.
        said = {}
    warm = bool(said)
    temp: Path | None = None
    keep = frozenset({_CACHE, _MODULES})
    index = own.with_name(f"{own.name}.index")
    files: Files = {}
    good = False
    try:
        _note(own, said | {"busy": True})
        own.mkdir(exist_ok=True)
        own.chmod(0o755)
        with _lock(store.with_suffix(".lock"), fcntl.LOCK_SH):
            files = content.listing(store, tree)
            _written(store, tree, own, index)
        _swept(own, files, keep)
        files_ms = round((time.monotonic() - since) * 1000)
        since = time.monotonic()
        env = {"TZ": "UTC", "CI": "true"}
        paths = list[str]()
        if {b"uv.lock", b"requirements.txt", b"requirements-test.txt"} & files.keys():
            more = _python(
                root, own, files, python, said, own.with_name(f"{own.name}.env")
            )
            paths.append(more.pop("PATH"))
            env |= more
        if {b"pnpm-lock.yaml", b"package-lock.json"} & files.keys():
            if path := _node(own, files, said, own.with_name(f"{own.name}.bin")).get(
                "PATH"
            ):
                paths.append(path)
        (root / "tmp").mkdir(exist_ok=True)
        if had is None:
            temp = Path(tempfile.mkdtemp(dir=root / "tmp"))
        else:
            # By the name of the place: so what a run left that was ended is gone with the next one.
            temp = root / "tmp" / f"{own.parent.name}-{own.name}"
            _away(root, temp)
            temp.mkdir(mode=0o700)
        env |= {
            "TMPDIR": str(temp),
            "PATH": os.pathsep.join([*paths, os.environ.get("PATH", os.defpath)]),
        }
        _note(own, said | {"busy": True})
        place = Place(
            own, env, lock, warm, files_ms, round((time.monotonic() - since) * 1000)
        )
        yield place
        good = not place.wrong
    finally:
        try:
            if temp is not None:
                _away(root, temp)
            if had is None:
                _away(root, own.parent)
            elif good:
                _back(own, files, said, keep)
            else:
                _all_away(root, own)
        except HarnessError, OSError:
            # It could not be tidied up. It still counts as in use by somebody who is gone, so it is made new.
            print(f"workplace: {own.name} is made new next time", file=sys.stderr)
        finally:
            os.close(lock)
        with suppress(HarnessError, OSError):
            _tidy(root)


def _back(own: Path, files: Files, said: dict[str, Any], keep: frozenset[str]) -> None:
    """Tidy up after a run, while the place is still ours, and look whether the packages are as they were."""
    _swept(own, files, keep)
    if said.get("node") and _seen(_modules(own, files)) != said["modules"]:
        said["node"] = ""
    _note(own, said | {"busy": False})
