"""Carry the content of one commit into another folder, and prove byte by byte that it arrived.

Only folders and files travel. No commit does, so no name, no address and no history goes along.
Git names a tree by its content, so the id asked for here can be proven on any machine.
"""

import hashlib
import os
import stat
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Final, Literal

from harness_core.errors import HarnessError

type Side = Literal["only in the commit", "only in the folder", "differs", "unreadable"]

# Without a home folder nobody's own settings can change what is sent or written.
ENV: Final = {
    "PATH": os.environ.get("PATH", os.defpath),
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    **{f"GIT_{who}_NAME": "harness" for who in ("AUTHOR", "COMMITTER")},
    **{f"GIT_{who}_EMAIL": "harness@localhost" for who in ("AUTHOR", "COMMITTER")},
    **{f"GIT_{who}_DATE": "2000-01-01T00:00:00Z" for who in ("AUTHOR", "COMMITTER")},
}

LONGEST_S: Final = 600.0


def git(
    folder: Path, *argv: str, source: IO[bytes] | None = None, data: bytes = b""
) -> bytes:
    try:
        done = subprocess.run(
            ["git", "-C", folder, *argv],
            env=ENV,
            stdin=source,
            input=None if source else data,
            capture_output=True,
            check=False,
            timeout=LONGEST_S,
        )
    except subprocess.TimeoutExpired:
        raise HarnessError("content_git_too_long", detail={"step": argv[0]}) from None
    if done.returncode:
        raise HarnessError("content_git_failed", detail={"step": argv[0]})
    return done.stdout


def top(folder: Path) -> Path:
    """The checkout this folder is in."""
    path = git(folder, "rev-parse", "--path-format=absolute", "--show-toplevel")
    return Path(os.fsdecode(path.removesuffix(b"\n")))


def common(repo: Path) -> Path:
    """What a checkout shares with all its worktrees."""
    path = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(os.fsdecode(path.removesuffix(b"\n"))).resolve()


def uncommitted(repo: Path) -> bool:
    return bool(git(repo, "status", "--porcelain", "--ignore-submodules=none"))


def committed(folder: Path, files: Mapping[str, bytes]) -> bool:
    """Whether the last commit has exactly these bytes under these names, whatever Git has been told to overlook."""
    try:
        want = listing(folder, "HEAD")
    except HarnessError:
        return False
    for name, data in files.items():
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False)
        if want.get(os.fsencode(name), (b"", b""))[1] != blob.hexdigest().encode():
            return False
    return True


def _id(repo: Path, name: str) -> str:
    return git(repo, "rev-parse", "--verify", "--end-of-options", name).decode().strip()


def commit_of(repo: Path, name: str) -> str:
    return _id(repo, f"{name}^{{commit}}")


def tree_of(repo: Path, commit: str) -> str:
    """The id of a commit's content.

    A submodule, and a file behind a filter such as LFS, is only a pointer to content that is elsewhere. The pointer
    would arrive and could be proven, and a test that only asks for the file would pass. So both are refused here.
    """
    tree = _id(repo, f"{commit}^{{tree}}")
    files = listing(repo, tree)
    ask = ("check-attr", "-z", "--stdin", f"--source={tree}", "filter")
    told = git(repo, *ask, data=b"\0".join(files)).split(b"\0")
    filtered = {
        name
        for name, value in zip(told[::3], told[2::3], strict=False)
        if value not in (b"unspecified", b"unset")
    }
    for path, (mode, _) in files.items():
        kind = "submodule" if mode == b"160000" else "filter"
        if mode == b"160000" or path in filtered:
            raise HarnessError(f"content_has_{kind}", paths=[repo / os.fsdecode(path)])
    return tree


def pack(repo: Path, tree: str) -> subprocess.Popen[bytes]:
    """Write exactly this tree to a pipe. If it breaks off, the other side cannot unpack it."""
    process = subprocess.Popen(
        ["git", "-C", repo, "pack-objects", "--revs", "--stdout", "-q"],
        env=ENV,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert process.stdin is not None
    with process.stdin as stdin:
        stdin.write(tree.encode() + b"\n")
    return process


def unpack(source: IO[bytes] | Path, folder: Path, tree: str) -> None:
    """Make a new folder a repository with this content as its only commit. From a folder it copies only the objects that this
    content reaches. Whoever prepares it may look into this repository or change it."""
    folder.mkdir(mode=0o700)
    repository(folder, tree, source)
    if isinstance(source, Path):
        git(folder, "repack", "-aqd", "--window=0", "--threads=1")
        (folder / ".git/objects/info/alternates").unlink()
    git(folder, "read-tree", "-u", "--reset", "HEAD")


def repository(folder: Path, tree: str, source: IO[bytes] | Path) -> None:
    """Give a run its own single commit, reading objects from the pack or the machine's store."""
    git(folder, "init", "-q", "--template=", "--initial-branch=main")
    if isinstance(source, Path):
        alternate = folder / ".git/objects/info/alternates"
        alternate.write_bytes(os.fsencode(source / "objects") + b"\n")
    else:
        git(folder, "index-pack", "--stdin", source=source)
    commit = git(folder, "commit-tree", "-m", "Content under test", tree)
    git(folder, "update-ref", "HEAD", commit.decode().strip())


def listing(repo: Path, tree: str) -> dict[bytes, tuple[bytes, bytes]]:
    """Every file of a tree with its mode and id. Take it before a command runs, and compare with it afterwards."""
    rows = git(repo, "ls-tree", "-r", "-z", tree).split(b"\0")[:-1]
    parts = (row.split(b"\t", 1) for row in rows)
    return {name: (meta.split()[0], meta.split()[2]) for meta, name in parts}


def _entry(path: bytes) -> tuple[bytes, bytes]:
    """The mode and id Git would give these raw bytes. None of its filters has a say."""
    info = os.lstat(path)
    digest = hashlib.sha1(b"blob %d\0" % info.st_size, usedforsecurity=False)
    if stat.S_ISLNK(info.st_mode):
        digest.update(os.readlink(path))
        return b"120000", digest.hexdigest().encode()
    if not stat.S_ISREG(info.st_mode):
        return b"special", b""
    with open(path, "rb") as stream:
        while block := stream.read(1 << 20):
            digest.update(block)
    mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
    return mode, digest.hexdigest().encode()


def differences(
    folder: Path, want: Mapping[bytes, tuple[bytes, bytes]]
) -> list[tuple[Side, str]]:
    """What is not as in the commit, each with its side. Empty means proven. The repository's own data is left out.

    A folder of which nothing is in the commit is named once, with a `/` at its end, and nobody looks into it. Packages
    that a build puts there can be tens of thousands of files.
    """
    root = os.fsencode(folder)
    found: dict[bytes, Side] = {}
    seen: set[bytes] = set()
    known = {
        name[:at] for name in want for at, sign in enumerate(name) if sign == ord("/")
    }

    def unreadable(error: OSError) -> None:
        found[os.path.relpath(os.fsencode(error.filename), root)] = "unreadable"

    for base, folders, files in os.walk(root, onerror=unreadable):
        if base == root and b".git" in folders:
            folders.remove(b".git")
        links = [name for name in folders if os.path.islink(os.path.join(base, name))]
        for name in {*folders} - {*links}:
            short = os.path.relpath(os.path.join(base, name), root)
            if short not in known:
                folders.remove(name)
                found[short + b"/"] = "only in the folder"
        for name in (*files, *links):
            path = os.path.join(base, name)
            short = os.path.relpath(path, root)
            seen.add(short)
            try:
                if short not in want:
                    found[short] = "only in the folder"
                elif _entry(path) != want[short]:
                    found[short] = "differs"
            except OSError as error:
                unreadable(error)
    found |= dict.fromkeys(want.keys() - seen, "only in the commit")
    return [(side, os.fsdecode(name)) for name, side in sorted(found.items())]
