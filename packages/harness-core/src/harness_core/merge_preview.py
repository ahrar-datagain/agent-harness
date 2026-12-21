"""Batch Git's object-only merge operation without touching any checkout."""

import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from harness_core import parity, radar
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git, oid
from harness_core.processes import finish_group

SCRATCH_ROOT = Path("/dev/shm")
_CLEANUP_SECONDS = 10


class GitControls:
    """One invocation's effective config, shared by checkout status and preview."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.environment = parity.git_environment(repo)
        keys = git(
            repo,
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "config",
            "--name-only",
            "--null",
            "--list",
            env=self.environment,
        ).split(b"\0")
        self.external_driver = any(
            k.startswith(b"merge.") and k.endswith(b".driver") for k in keys
        )
        filters = {
            os.fsdecode(k.rsplit(b".", 1)[0])
            for k in keys
            if k.startswith(b"filter.")
            and k.endswith((b".clean", b".smudge", b".process"))
        }
        self.filters = [
            arg
            for key in sorted(filters)
            for option in ("clean=", "smudge=", "process=", "required=false")
            for arg in ("-c", f"{key}.{option}")
        ]


class Preview(NamedTuple):
    tree: str
    conflicts: tuple[str, ...]
    error: str


def parse_previews(data: bytes, count: int) -> list[Preview]:
    """The stdin protocol uses 1 for clean and 0 for conflict, regardless of exit 0."""
    records = data.split(b"\0\0")
    if len(records) != count + 1 or records.pop():
        raise ValueError
    parsed: list[Preview] = []
    for record in records:
        status, raw, *paths = record.split(b"\0")
        tree = raw.decode("ascii")
        if (
            not OID.fullmatch(tree)
            or status not in (b"0", b"1")
            or (status == b"1" and paths)
            or any(not p for p in paths)
        ):
            raise ValueError
        parsed.append(
            Preview(
                tree if status == b"1" else "", tuple(os.fsdecode(p) for p in paths), ""
            )
        )
    return parsed


def _finish_worker(child: subprocess.Popen[bytes]) -> None:
    # This process owns both the private directory and a separate Git
    # session. Give it the same cleanup margin as the preview deadline.
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=_CLEANUP_SECONDS)
        except subprocess.TimeoutExpired:
            finish_group(child)


def previews(
    repo: Path,
    target: str,
    tips: Sequence[str],
    *,
    workspace: Path | None,
    timeout: float = 30,
    controls: GitControls | None = None,
) -> list[Preview]:
    """A workspace requests disposable objects. Landing needs the objects afterward."""
    if not tips:
        return []

    def unavailable(reason: str) -> list[Preview]:
        return [Preview("", (), reason)] * len(tips)

    try:
        env = parity.git_environment(repo)
    except HarnessError as exc:
        return unavailable(exc.code)

    try:
        checkout = parity.checked_checkout(repo)
        common = radar.canonical_workspace(checkout)
        objects = parity.checked_path(common / ".git" / "objects", allow_missing=True)
        if not stat.S_ISDIR(objects.lstat().st_mode):
            return unavailable("object_directory_missing")
    except FileNotFoundError:
        return unavailable("object_directory_missing")
    except OSError, HarnessError:
        return unavailable("object_directory_unavailable")

    if controls is None or controls.repo != repo or controls.environment != env:
        try:
            controls = GitControls(repo)
        except HarnessError:
            return unavailable("merge_config_unavailable")
    if controls.external_driver:
        return unavailable("external_merge_driver")
    env = controls.environment.copy()
    argv = [
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        *controls.filters,
        "merge-tree",
        "--stdin",
        "--write-tree",
        "--name-only",
        "--no-messages",
        "-z",
    ]
    command = ["git", *argv]
    if workspace is not None:
        try:
            scratch = parity.checked_path(SCRATCH_ROOT, allow_missing=True)
            if not scratch.exists():
                return unavailable("scratch_missing")
            if (
                not scratch.is_dir()
                or scratch.is_relative_to(workspace)
                or not os.access(scratch, os.W_OK | os.X_OK)
            ):
                return unavailable("scratch_unavailable")
            if os.pathsep in str(objects):
                return unavailable("object_path_unsupported")
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects)
            command = [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).with_name("_preview_worker.py")),
                str(os.getpid()),
                radar.workspace_id(workspace),
                str(timeout),
                str(scratch),
                *argv,
            ]
        except OSError, HarnessError:
            return unavailable("scratch_unavailable")
    data = "".join(f"{oid(target)} {oid(tip)}\n" for tip in tips).encode("ascii")
    try:
        with subprocess.Popen(
            command,
            cwd=repo,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child:
            try:
                output, _ = child.communicate(
                    data, timeout=timeout + (_CLEANUP_SECONDS if workspace else 0)
                )
            finally:
                if workspace is None:
                    finish_group(child)
                else:
                    _finish_worker(child)
            if child.returncode == 124:
                return unavailable("merge_timeout")
            if child.returncode == 3 and workspace is not None:
                return unavailable("scratch_missing")
            if child.returncode == 2 and workspace is not None:
                return unavailable("scratch_unavailable")
            if child.returncode:
                return unavailable("merge_failed")
    except subprocess.TimeoutExpired:
        return unavailable("merge_timeout")
    except OSError:
        return unavailable("merge_failed")
    try:
        return parse_previews(output, len(tips))
    except ValueError:
        return unavailable("merge_malformed")
