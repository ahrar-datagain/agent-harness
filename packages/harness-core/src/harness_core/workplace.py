"""Folders in which a check can start at once with the files of a commit and its packages.

Each machine keeps a few places for each project and kind. A place has the same path every time, and one run has it at a
time. From run to run only what differs is written. A place keeps its own packages for as long as their inputs and
the installed files are unchanged.

**A place that could be wrong is made new and not used**: its holder was ended, or it could not be tidied up. With
`cold` the folder and packages are always fresh.

The files come from a store of this machine (`put`), to which only what is new travels (`bring`). No commit goes along,
so no name, no address and no history. A store is for one day. After two more it is removed.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import IO, TYPE_CHECKING, Any, Final

from harness_core import content
from harness_core.errors import HarnessError
from harness_core.files import read_state
from harness_core.paths import safe_name
from harness_core.processes import finish_group
from harness_core.run_service import GIB

if TYPE_CHECKING:
    from harness_core.run_service import Stop
    from harness_core.trip import Line, Machine

ROOT: Final = Path("~/harness-places")
_DAY_S: Final = 86_400
_STORE_DAYS: Final = 2
_PLACE_DAYS: Final = 2
_TOLD: Final = 40  # So many of the last trees are named to whoever wants to bring one.
_BASES: Final = 9  # A changed file is written against these. Git looks at no more.
_BUILD_S: Final = 1500
_CACHE: Final = "__pycache__"
_MODULES: Final = "node_modules"
_PNPM_BYTES: Final = 40_000_000_000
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
    tree: str
    files: Files
    files_ms: int = 0
    packages_ms: int = 0
    guarded: bool = False
    wrong: str = field(default="", init=False)

    def spoiled(self, why: str) -> None:
        """It was ended in the middle, or may have changed what is kept. The next run gets a new one."""
        self.wrong = why or "spoiled"


# --- the store ------------------------------------------------------------------------------------------------------


def bring(
    repo: Path,
    commit: str,
    machine: Machine | Line,
    project: str,
    stop: Stop | None = None,
) -> int:
    """Send a commit to the chosen machine or its open line. Return the number of pack bytes sent."""
    from harness_core import trip

    safe_name(project, what="project")
    return trip.bring(repo, commit, machine, project, stop)


def _git(
    store: Path,
    *argv: str,
    data: bytes | None = None,
    source: IO[bytes] | None = None,
    env: Mapping[str, str] | None = None,
) -> bytes:
    step = next((word for word in argv if not word.startswith("-")), "git")
    try:
        done = subprocess.run(
            ["git", f"--git-dir={store}", *argv],
            env={**content.ENV, **(env or {})},
            stdin=source,
            input=None if source else data or b"",
            capture_output=True,
            check=False,
            umask=0o022,
            timeout=content.LONGEST_S,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError("workplace_git_too_long", detail={"step": step}) from None
    if done.returncode:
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
    safe_name(project, what="project")
    return root / "stores" / project / time.strftime("%Y-%m-%d", time.gmtime())


def _stores(root: Path, project: str) -> list[Path]:
    """The newest first."""
    with suppress(FileNotFoundError):
        found = [
            one for one in (root / "stores" / project).iterdir() if one.suffix == ".git"
        ]
        return sorted(found, reverse=True)
    return []


def _ref(commit: str) -> str:
    return "refs/trees/" + safe_name(commit, what="commit")


def known(root: Path, project: str) -> list[str]:
    """A bounded tail of hints. The actual names of queued commits are Git refs, independent of these hints."""
    log = _today(root, project).with_suffix(".git") / "known"
    try:
        with log.open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - _TOLD * 65))
            return [
                row.decode()
                for row in stream.read().splitlines()
                if len(row) in (40, 64)
            ][-_TOLD:]
    except FileNotFoundError:
        return []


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
    ref = _ref(commit)
    day = _today(root, project)
    store = day.with_suffix(".git")
    with _lock(day.with_suffix(".lock"), fcntl.LOCK_SH):
        if not (store / "HEAD").exists():
            new = Path(tempfile.mkdtemp(prefix="new-", dir=store.parent))
            try:
                _git(new, "init", "-q", "--bare", "--template=")
                _git(new, "config", "core.fsync", "none")
                _git(new, "config", "gc.auto", "0")
                new.rename(store)
            except OSError:
                if not (store / "HEAD").exists():
                    raise
            finally:
                if new.exists():
                    shutil.rmtree(new)
        # By its number: Git goes on where the file stands, and Python may have read ahead.
        os.lseek(pack.fileno(), 0, os.SEEK_SET)
        if int.from_bytes(os.pread(pack.fileno(), 4, 8)) > 2000:
            _git(store, "index-pack", "--stdin", "--fix-thin", source=pack)
        else:
            _git(store, "unpack-objects", "-q", source=pack)
        _git(store, "rev-list", "--objects", "--quiet", tree)
        _git(store, "update-ref", ref, tree)
        with (store / "known").open("a") as rows:
            rows.write(f"{tree}\n")


def has(root: Path, project: str, commit: str, tree: str) -> bool:
    """A ref alone does not prove that the objects it names are still present."""
    today = _today(root, project).with_suffix(".git")
    if not today.is_dir():
        return False
    try:
        if _git(today, "rev-parse", "--verify", _ref(commit)).strip() != tree.encode():
            return False
        _git(today, "rev-list", "--objects", "--quiet", tree)
    except HarnessError:
        return False
    return True


# --- tidying up -----------------------------------------------------------------------------------------------------


def _away(root: Path, path: Path) -> None:
    """Take it out of the way at once. It is removed later, when nobody waits (`_tidy`)."""
    if path.is_symlink() or not path.exists():
        path.unlink(missing_ok=True)
        return
    old = root / "old"
    old.mkdir(parents=True, exist_ok=True)
    path.rename(old / uuid.uuid4().hex)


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
    if path.exists():
        raise HarnessError("workplace_not_clean")


def _swept(top: Path, files: Files) -> None:
    """Nothing untracked survives, except installed packages beside their manifest."""
    if not stat.S_ISDIR(top.lstat().st_mode):
        raise HarnessError("workplace_not_clean")
    folders = {b""}
    for name in files:
        while (name := os.path.dirname(name)) not in folders:
            folders.add(name)
    node = bool({b"pnpm-lock.yaml", b"package-lock.json"} & files.keys())
    left = [b""]
    while left:
        base = left.pop()
        here = os.path.join(os.fsencode(top), base)
        with os.scandir(here) as entries:
            for entry in entries:
                name = os.path.join(base, entry.name)
                if entry.is_dir(follow_symlinks=False):
                    if name in folders:
                        if (
                            stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode)
                            != 0o755
                        ):
                            os.chmod(entry.path, 0o755)
                        left.append(name)
                    elif not (
                        node
                        and entry.name == b"node_modules"
                        and os.path.join(base, b"package.json") in files
                    ):
                        _remove(Path(os.fsdecode(entry.path)))
                elif name not in files:
                    os.unlink(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    if info.st_nlink != 1:
                        # A command may have linked another file here. Never chmod its other name.
                        raise HarnessError("workplace_not_clean")
                    mode = 0o755 if files[name][0] == b"100755" else 0o644
                    if stat.S_IMODE(info.st_mode) != mode:
                        os.chmod(entry.path, mode)


def _tidy(root: Path) -> None:
    """Remove what nobody has used for days, and what was taken out of the way. Nobody waits for it."""
    now = time.time()
    with _lock(root / "tidy.lock", fcntl.LOCK_EX | fcntl.LOCK_NB) as mine:
        if not mine:
            return
        marker = root / "tidied"
        if not marker.exists() or now - marker.stat().st_mtime > 3600:
            first = time.strftime("%Y-%m-%d", time.gmtime(now - _STORE_DAYS * _DAY_S))
            for lock in root.glob("stores/*/*.lock"):
                if lock.stem < first:
                    with _lock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB) as free:
                        if free:
                            _away(root, lock.with_suffix(".git"))
                            lock.unlink()
            for lock in root.glob("places/*/*/*.lock"):
                with _lock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB) as free:
                    if free:
                        said = lock.with_suffix(".json")
                        touched = (said if said.exists() else lock).stat().st_mtime
                        if now - touched > _PLACE_DAYS * _DAY_S:
                            _all_away(root, lock.with_suffix(""))
            for one in root.glob("cold/*"):
                if now - one.stat().st_mtime > _DAY_S:
                    with _lock(one / "lock", fcntl.LOCK_EX | fcntl.LOCK_NB) as free:
                        if free:
                            _away(root, one)
            for one in root.glob("stores/*/new-*"):
                if now - one.stat().st_mtime > _DAY_S:
                    _away(root, one)
            marker.touch()
        for one in root.glob("old/*"):
            if one.is_dir():
                _remove(one)
            else:
                one.unlink()


def _all_away(root: Path, place: Path) -> None:
    """A place with all that is kept beside it, but for its lock."""
    for end in (
        "",
        ".env",
        ".bin",
        ".index",
        ".index.lock",
        ".json",
        ".json.new",
        ".tmp",
        ".packages",
    ):
        _away(root, place.with_name(place.name + end))


# --- packages -------------------------------------------------------------------------------------------------------


@contextmanager
def downloads(
    root: Path, packages: Path, uv: Path, most: int = 3 * GIB
) -> Generator[None]:
    """Trips share downloads. Only the last user may evict entries, including after a failed command."""
    lock = root / "downloads.lock"
    with ExitStack() as held:
        try:
            held.enter_context(_lock(lock, fcntl.LOCK_SH))
        except OSError as error:
            # A fresh copy can still run when the workspace store is unavailable.
            print(f"workplace: cannot lock downloads ({error})", file=sys.stderr)
            yield
            return
        try:
            yield
        finally:
            held.close()
            try:
                with _lock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB) as alone:
                    if alone:
                        _trim(root / "downloads", packages, uv, most)
            except (HarnessError, OSError, ValueError, subprocess.SubprocessError) as error:  # fmt: skip
                print(f"workplace: cannot trim downloads ({error})", file=sys.stderr)


def _trim(node: Path, packages: Path, uv: Path, most: int) -> None:
    """Keep whole cache entries. One disk walk counts their bytes and newest modification times."""
    roots = [p for p in (node, packages) if p.is_dir(follow_symlinks=False)]
    if not roots:
        return
    sizes = subprocess.run(
        ["du", "-al", "-d2", "-B1", "-0", "--time", "--time-style=+%s%N", "--", *roots],
        capture_output=True,
        check=True,
        timeout=60,
    )

    def group(path: Path) -> bool:
        # Keep stores like npm's _cacache intact. uv has a separate archive per wheel.
        return path.parent == node or path.name.startswith("archive-v")

    rows = list[tuple[int, int, Path]]()
    total = 0
    for row in sizes.stdout.rstrip(b"\0").split(b"\0"):
        size, stamp, name = row.split(b"\t", 2)
        path = Path(os.fsdecode(name))
        if path in roots:
            total += int(size)
            continue
        if path.parent in roots:
            if path.name in (".lock", "CACHEDIR.TAG") or (
                group(path) and path.is_dir(follow_symlinks=False)
            ):
                continue
        elif not group(path.parent):
            continue
        rows.append((int(stamp), int(size), path))
    if total <= most:
        return
    discard = list[Path]()
    names = set[str]()
    for _, size, path in sorted(rows):
        discard.append(path)
        if path.parent.parent == packages and path.is_dir(follow_symlinks=False):
            # uv also keeps references to the archive. A dangling one breaks the next install.
            names.update(p.name.partition("-")[0] for p in path.glob("*.dist-info"))
        total -= size
        if total <= most:
            break
    if names:
        clean = [uv, "cache", "clean", "--quiet", "--cache-dir", packages]
        subprocess.run([*clean, "--", *sorted(names)], check=True, timeout=60)
    for path in discard:
        if path.is_dir(follow_symlinks=False):
            _remove(path)
        else:
            path.unlink(missing_ok=True)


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
            with subprocess.Popen(
                argv,
                cwd=folder,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=said,
                stderr=said,
                start_new_session=True,
                umask=0o022,
            ) as child:
                try:
                    done = child.wait(timeout=_BUILD_S)
                finally:
                    finish_group(child)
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
    env = {**os.environ, "UV_LINK_MODE": "copy"}
    uv = _uv()
    key = _key(files, _PYTHON, version, uv)
    if (
        said.get("python") != key
        or own.is_symlink()
        or not own.is_dir()
        or _seen([own], python=True) != said.get("installed")
    ):
        _away(root, own)
        choose = (
            ["--python", version] if version and b".python-version" not in files else []
        )
        if b"uv.lock" in files:
            _call(
                [uv, "sync", "--locked", "--quiet", *choose],
                top,
                env | {"UV_PROJECT_ENVIRONMENT": str(own)},
            )
        else:
            wanted = (
                "requirements-test.txt"
                if b"requirements-test.txt" in files
                else "requirements.txt"
            )
            bound = "constraints/api.txt"
            more = (
                ["-c", bound]
                if wanted == "requirements.txt" and bound.encode() in files
                else []
            )
            _call([uv, "venv", "-q", "--seed", *choose, own], top, env)
            _call(
                [
                    uv,
                    "pip",
                    "install",
                    "-q",
                    "--python",
                    own / "bin/python",
                    "-r",
                    wanted,
                    *more,
                ],
                top,
                env,
            )
        said["installed"] = _seen([own], python=True)
        said["python"] = key
    (top / ".venv").symlink_to(own)
    return {
        "VIRTUAL_ENV": str(own),
        "UV_PROJECT_ENVIRONMENT": str(own),
        "PATH": f"{own}/bin",
    }


def _modules(top: Path, files: Files) -> list[Path]:
    """Each folder with packages of Node: beside a `package.json`, and nowhere else."""
    rows = [
        Path(os.fsdecode(name)).parent
        for name in files
        if os.path.basename(name) == b"package.json"
    ]
    folders = (top / row / _MODULES for row in rows)
    return [folder for folder in folders if not folder.is_symlink() and folder.is_dir()]


def _seen(
    folders: Iterable[Path], *, python: bool = False, guarded: bool = False
) -> str:
    """Check each installation before reuse. ctime changes even when a command puts the old mtime back."""
    told = hashlib.sha256()
    for folder in folders:
        if guarded:
            told.update(os.fsencode(folder))
            told.update(str(folder.lstat().st_mode).encode())
        if not python:
            for name in _IN_MODULES:
                cache = folder / name
                if cache.is_symlink() or cache.is_file():
                    cache.unlink()
                elif cache.is_dir():
                    _remove(cache)
        left, rows = [str(folder)], list[str]()
        while left:
            with os.scandir(left.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if python and entry.name == _CACHE:
                            _remove(Path(entry.path))
                            continue
                        left.append(entry.path)
                        rows.append(f"{entry.path} {entry.stat().st_mode}")
                    else:
                        info = entry.stat(follow_symlinks=False)
                        stamp = str(info.st_ctime_ns)
                        if guarded:
                            if info.st_nlink != 1 or not (
                                stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                            ):
                                raise HarnessError("workplace_not_clean")
                            # A guard can rename a launcher and put it back with a new ctime.
                            if (
                                stat.S_ISREG(info.st_mode)
                                and os.path.basename(os.path.dirname(entry.path))
                                == ".bin"
                            ):
                                with open(entry.path, "rb") as stream:
                                    stamp = hashlib.file_digest(
                                        stream, "sha256"
                                    ).hexdigest()
                            else:
                                stamp += f" {info.st_ino}"
                        rows.append(
                            f"{entry.path} {info.st_mode} {info.st_size} {stamp}"
                        )
        told.update("\n".join(sorted(rows)).encode(errors="surrogateescape"))
    return told.hexdigest()


def _node(
    root: Path, top: Path, files: Files, said: dict[str, Any], own: Path
) -> dict[str, str]:
    """The packages of Node. pnpm in the version that the project names, or npm."""
    # A trip gives its commands a new HOME each time. Keep package downloads outside it.
    cache = root / "downloads"
    more = {
        "COREPACK_HOME": os.environ.get("COREPACK_HOME", str(cache / "corepack")),
        "npm_config_cache": os.environ.get("npm_config_cache", str(cache / "npm")),
        "npm_config_store_dir": os.environ.get(
            "npm_config_store_dir", str(cache / "pnpm")
        ),
        "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
    }
    env = {**os.environ, **more, "HUSKY": "0", "CI": "true"}
    node = shutil.which("node")
    if node is None:
        raise HarnessError("workplace_packages_failed", detail={"tool": "node"})
    argv = ["npm", "ci", "--no-audit", "--no-fund"]
    if b"pnpm-lock.yaml" in files:
        # Corepack honours packageManager, including its checksum and each version's entry point.
        _away(root, own)
        own.mkdir()
        (own / "pnpm").write_text('#!/bin/sh\nexec corepack pnpm "$@"\n')
        (own / "pnpm").chmod(0o755)
        more["PATH"] = str(own)
        argv = [
            "corepack",
            "pnpm",
            "install",
            "--frozen-lockfile",
            "--prefer-offline",
            "--package-import-method=copy",
        ]
    key = _key(files, _NODE, os.path.realpath(node), str(os.stat(node).st_mtime_ns))
    if said.get("node") != key or _seen(_modules(top, files)) != said.get("modules"):
        said["node"] = ""
        for folder in _modules(top, files):
            _remove(folder)
        _call(argv, top, env)
        said["modules"] = _seen(_modules(top, files))
        said["node"] = key
    return more


# --- packages requested by a receiver after its own checks ---------------------------------------------------------


def _package_state(path: Path) -> dict[str, Any]:
    data = read_state(path)
    if not isinstance(data, dict):
        raise HarnessError("workplace_invalid_snapshot")
    return data


def _pinned(top: Path, files: Files, pin: Path) -> str:
    """Only a frozen pnpm tree with no required lifecycle scripts can be kept."""
    node = shutil.which("node")
    if not node or os.environ.get("CI") != "true" or os.environ.get("HUSKY") != "0":
        return ""
    if b"pnpm-lock.yaml" not in files or b"package.json" not in files:
        return ""
    hooks = {
        "pnpm:devPreinstall",
        "preinstall",
        "install",
        "postinstall",
        "prepublish",
        "preprepare",
        "prepare",
        "postprepare",
    }
    for name, (mode, _) in files.items():
        base = os.path.basename(name)
        if base in (
            b".pnpmfile.cjs",
            b".pnpmfile.mjs",
        ) or b"node_modules" in name.split(b"/"):
            return ""
        if mode == b"120000" and (
            os.fsdecode(base) in _NODE or name.startswith(b"patches/")
        ):
            return ""
        if base != b"package.json":
            continue
        manifest = json.loads((top / os.fsdecode(name)).read_bytes())
        scripts = manifest.get("scripts", {})
        if any(
            k != "prepare" or scripts[k] != "husky" for k in hooks.intersection(scripts)
        ):
            return ""
        if name == b"package.json":
            manager = manifest["packageManager"]
            version = manager.split("+")[0]
            if not re.fullmatch(r"pnpm@\d+\.\d+\.\d+", version) or pin.parts[-4:] != (
                "pnpm",
                version[5:],
                "bin",
                "pnpm.cjs",
            ):
                return ""
    if re.search(rb"(?:^|[\s'\"])file:", (top / "pnpm-lock.yaml").read_bytes()):
        return ""
    identity = ["pnpm-copy-no-scripts-v1", os.environ.get("npm_config_store_dir", "")]
    for tool in (Path(node), pin, pin.parent.parent / "dist/pnpm.cjs"):
        info = tool.stat()
        identity.extend((str(tool.resolve()), str(info.st_ino), str(info.st_ctime_ns)))
    return _key(files, _NODE, *identity)


def _report_packages(
    top: Path, status: str, start: float, key: str = "", seen: str = ""
) -> None:
    seconds = round(time.monotonic() - start, 3)
    row = {"status": status, "seconds": seconds}
    (top.with_suffix(".tmp") / "state").write_text(
        json.dumps(dict(row, start=start, key=key, seen=seen))
    )
    (Path(os.environ["TMPDIR"]) / "harness-pnpm.json").write_text(json.dumps(row))
    print(status)


def pnpm() -> None:
    """Receiver hook. Restore, or permit an install in a clean tree. Seal only after success."""
    top = Path.cwd()
    step, pin = sys.argv[2:]
    start = time.monotonic()
    held = top.with_suffix(".packages")
    files = content.listing(top, "HEAD")
    if step not in ("restore", "installed"):
        raise SystemExit(2)
    moved: list[Path] = []
    try:
        key = _pinned(top, files, Path(pin))
        if step == "installed":
            first = _package_state(top.with_suffix(".tmp") / "state")
            if not key or first["status"] != "install" or first["key"] != key:
                raise HarnessError("workplace_packages_changed")
            seen = _seen(_modules(top, files), guarded=True)
            _report_packages(top, "installed", first["start"], key, seen)
            return
        old = _package_state(top.with_suffix(".json"))
        if key and key == old.get("key") and held.is_dir() and not held.is_symlink():
            for folder in _modules(held, files):
                destination = top / folder.relative_to(held)
                folder.rename(destination)
                moved.append(destination)
            seen = _seen(_modules(top, files), guarded=True)
            if old.get("seen") == seen:
                _report_packages(top, "ready", start, key, seen)
                return
    except (
        OSError,
        HarnessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as error:
        print(f"harness run: cannot keep packages ({error})", file=sys.stderr)
        if step != "restore":
            raise SystemExit(2) from error
        key = ""
    # No partial restore may reach the caller's installer. A failure here stops setup.
    for folder in moved:
        _remove(folder)
    _report_packages(top, "install" if key else "fallback", start, key)


def package_result(place: Place) -> tuple[str, int]:
    try:
        row = _package_state(place.path.with_suffix(".tmp") / "state")
        if row["status"] in ("ready", "installed", "fallback") and math.isfinite(
            row["seconds"]
        ):
            return row["status"], round(row["seconds"] * 1000)
    except (
        OSError,
        HarnessError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
    ) as error:
        if place.guarded and not isinstance(error, KeyError):
            print(f"harness run: package report unavailable ({error})", file=sys.stderr)
    return "fallback", 0


def _keep_packages(root: Path, top: Path, files: Files, said: dict[str, Any]) -> bool:
    """Validate the pre-command snapshot and park packages outside the next clean source folder."""
    state = _package_state(top.with_suffix(".tmp") / "state")
    if state.get("status") not in ("ready", "installed"):
        return False
    modules = _modules(top, files)
    if not modules or state["seen"] != _seen(modules, guarded=True):
        return False
    held = top.with_suffix(".packages")
    _away(root, held)
    for folder in modules:
        target = held / folder.relative_to(top)
        target.parent.mkdir(parents=True, exist_ok=True)
        folder.rename(target)
    sizes = subprocess.check_output(
        ["du", "-s", "-B1", "--", top, held, top.with_suffix(".index")], timeout=60
    )
    size = sum(int(line.split(b"\t", 1)[0]) for line in sizes.splitlines())
    if size > _PNPM_BYTES:
        return False
    with _lock(root / "pnpm.lock", fcntl.LOCK_EX):
        total = size
        oldest: list[tuple[float, Path, int]] = []
        for note in (root / "places").glob("*/pnpm/*.json"):
            if note == top.with_suffix(".json"):
                continue
            try:
                stamp = note.stat().st_mtime
                used = int(_package_state(note).get("bytes", 0))
            except FileNotFoundError:
                continue
            total += used
            oldest.append((stamp, note, used))
        for _, note, used in sorted(oldest):
            if total <= _PNPM_BYTES:
                break
            with _lock(
                note.with_suffix(".lock"), fcntl.LOCK_EX | fcntl.LOCK_NB
            ) as free:
                if free:
                    _all_away(root, note.with_suffix(""))
                    total -= used
        if total > _PNPM_BYTES:
            return False
        if total >= _PNPM_BYTES * 0.8:
            print(
                f"harness run: retained packages use {total} of {_PNPM_BYTES} bytes",
                file=sys.stderr,
            )
        said.update(key=state["key"], seen=state["seen"], bytes=size)
        _note(top, said | {"busy": True})
    return True


# --- a place --------------------------------------------------------------------------------------------------------


def _find(root: Path, project: str, commit: str) -> tuple[Path, str]:
    ref = _ref(commit)
    for store in _stores(root, project):
        with suppress(HarnessError):
            return store, _git(store, "rev-parse", "--verify", ref).decode().strip()
    raise HarnessError("workplace_no_commit")


def _written(store: Path, tree: str, top: Path, index: Path) -> None:
    """Make every file of the commit exact. Git looks at each one that is there, and writes only what differs."""
    env = {"GIT_INDEX_FILE": str(index)}
    _git(store, f"--work-tree={top}", "read-tree", "--reset", "-u", tree, env=env)


def fresh(root: Path, project: str, commit: str, tree: str, into: Path) -> None:
    """Use the store only for transport. Release it before the first preparation can run."""
    store, actual = _find(root, project, commit)
    if tree != actual:
        raise HarnessError("workplace_wrong_tree")
    with _lock(store.with_suffix(".lock"), fcntl.LOCK_SH):
        content.unpack(store, into, tree)
    with suppress(HarnessError, OSError):
        _tidy(root)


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
    new.unlink(missing_ok=True)
    with new.open("x") as stream:
        json.dump(said, stream)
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
    safe_name(project, what="project")
    safe_name(kind, what="kind")
    root = (root or ROOT).expanduser().absolute()
    since = time.monotonic()
    store, tree = _find(root, project, commit)
    receiver = kind == "pnpm"
    had = None if cold else _free(root / "places" / project / kind)
    if had is None:
        (root / "cold").mkdir(parents=True, exist_ok=True)
        fresh = Path(tempfile.mkdtemp(prefix=f"{kind}-", dir=root / "cold"))
        lock = os.open(fresh / "lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        own = fresh / "src"
    else:
        lock, own = had
    temp = own.with_name(f"{own.name}.tmp")
    index = own.with_name(f"{own.name}.index")
    good = False
    files: Files = {}
    said = dict[str, Any]()
    try:
        with suppress(HarnessError):
            previous = read_state(own.with_name(f"{own.name}.json"))
            if (
                isinstance(previous, dict)
                and previous.get("busy") is False
                and own.is_dir()
                and not own.is_symlink()
            ):
                said = previous
        if not said:
            _all_away(root, own)
        warm = bool(said)
        _note(own, said | {"busy": True})
        own.mkdir(exist_ok=True)
        own.chmod(0o755)
        original = own.lstat()
        with _lock(store.with_suffix(".lock"), fcntl.LOCK_SH):
            files = content.listing(store, tree)
            _written(store, tree, own, index)
            _swept(own, files)
            # Only the objects are shared. Never let a command write the index used to restore this place.
            content.repository(own, tree, store)
            shutil.copyfile(index, own / ".git/index")
            files_ms = round((time.monotonic() - since) * 1000)
            since = time.monotonic()
            env = {"TZ": "UTC", "CI": "true"}
            paths = list[str]()
            if (
                not receiver
                and {
                    b"uv.lock",
                    b"requirements.txt",
                    b"requirements-test.txt",
                }
                & files.keys()
            ):
                more = _python(
                    root, own, files, python, said, own.with_name(f"{own.name}.env")
                )
                paths.append(more.pop("PATH"))
                env |= more
            if (
                not receiver
                and {b"pnpm-lock.yaml", b"package-lock.json"} & files.keys()
            ):
                more = _node(root, own, files, said, own.with_name(f"{own.name}.bin"))
                if path := more.pop("PATH", ""):
                    paths.append(path)
                env |= more
            _away(root, temp)
            temp.mkdir(mode=0o700)
            env |= {
                "TMPDIR": str(temp),
                "PATH": os.pathsep.join([*paths, os.environ.get("PATH", os.defpath)]),
            }
            _note(own, said | {"busy": True})
            place = Place(
                own,
                env,
                lock,
                warm,
                tree,
                MappingProxyType(files),
                files_ms,
                round((time.monotonic() - since) * 1000),
                guarded=receiver and had is not None,
            )
            yield place
        # If the command moved its root, its replacement is never ours to walk.
        with suppress(FileNotFoundError):
            good = not place.wrong and os.path.samestat(original, own.lstat())
    finally:
        try:
            if receiver and good and had is not None:
                try:
                    _swept(own, files)
                    good = _keep_packages(root, own, files, said)
                except (
                    OSError,
                    HarnessError,
                    ValueError,
                    KeyError,
                    TypeError,
                    AttributeError,
                    subprocess.SubprocessError,
                ) as error:
                    good = False
                    print(
                        f"harness run: discarding packages ({error})", file=sys.stderr
                    )
            _away(root, temp)
            if had is None:
                _away(root, own.parent)
            elif good:
                if not receiver:
                    _swept(own, files)
                _note(own, said | {"busy": False})
            else:
                _all_away(root, own)
        except HarnessError, OSError:
            # It could not be tidied up. It still counts as in use by somebody who is gone, so it is made new.
            print(f"workplace: {own.name} is made new next time", file=sys.stderr)
        finally:
            os.close(lock)
        with suppress(HarnessError, OSError):
            _tidy(root)
