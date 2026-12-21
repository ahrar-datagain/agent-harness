"""Batch Git's object-only merge operation without touching any checkout."""

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from harness_core import parity, radar
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, oid
from harness_core.processes import finish_group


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


def previews(
    repo: Path,
    target: str,
    tips: Sequence[str],
    *,
    workspace: Path | None,
    timeout: float = 30,
) -> list[Preview]:
    """A workspace requests disposable objects. Landing needs the objects afterward."""
    if not tips:
        return []

    def unavailable(reason: str) -> list[Preview]:
        return [Preview("", (), reason)] * len(tips)

    argv = [
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "merge-tree",
        "--stdin",
        "--write-tree",
        "--name-only",
        "--no-messages",
        "-z",
    ]
    env = dict(
        os.environ,
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_TERMINAL_PROMPT="0",
    )
    command = ["git", *argv]
    if workspace is not None:
        try:
            scratch = parity.checked_path(Path("/dev/shm"))
            if (
                not scratch.is_dir()
                or scratch.is_relative_to(workspace)
                or not os.access(scratch, os.W_OK | os.X_OK)
            ):
                return unavailable("scratch_unavailable")
            objects = parity.checked_path(repo / ".git" / "objects")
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
                    data, timeout=timeout + (10 if workspace else 0)
                )
            finally:
                finish_group(child)
            if child.returncode == 124:
                return unavailable("merge_timeout")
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
