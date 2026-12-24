"""Batch Git's object-only merge operation without touching any checkout."""

import json
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from harness_core import git_version, parity, radar
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID, git, offline, oid
from harness_core.processes import finish_group

SCRATCH_ROOT = Path("/dev/shm")
_CLEANUP_SECONDS = 10


def scratch_root() -> Path:
    """Where Git may write what is thrown away: in memory, else the temporary folder.

    macOS has no such place in memory, and reaches its temporary folder through a link.
    """
    if SCRATCH_ROOT.is_dir() and os.access(SCRATCH_ROOT, os.W_OK | os.X_OK):
        return SCRATCH_ROOT
    return Path(tempfile.gettempdir()).resolve()


def reason(error: str) -> str:
    """What to say where a preview failed for this machine, and nothing for another error."""
    if error == git_version.TOO_OLD:
        return git_version.too_old()
    if error not in ("scratch_missing", "scratch_unavailable"):
        return ""
    try:
        place = repr(str(scratch_root()))
    except OSError:
        place = "nowhere"
    return (
        f"Git had no folder to compare in (tried: {place}). It has to be there, writable"
        " and outside the workspace. TMPDIR names another one where there is no /dev/shm."
    )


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
    # Only from `compare`: what the merge would change in the target, also in a conflict.
    changes: tuple[str, ...] = ()
    base_conflict: bool = False


def parse_previews(
    data: bytes, count: int, written: list[str] | None = None
) -> list[Preview]:
    """The stdin protocol uses 1 for clean and 0 for conflict, regardless of exit 0.

    `written` gets every tree as Git wrote it, also one with a conflict left in it.
    """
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
        if written is not None:
            written.append(tree)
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


class Merge(NamedTuple):
    target: str
    other: str
    bases: tuple[str, ...] = ()


def compare(
    repo: Path, merges: Sequence[Merge], workspace: Path, *, timeout: float = 30
) -> list[Preview]:
    """Merge each source and its bases in the same disposable object directory."""
    if not merges:
        return []
    return _previews(repo, merges, workspace, timeout, None, compare_entries=True)


def _batch(
    stream: subprocess.Popen[bytes],
    rows: Sequence[str],
    written: list[str] | None = None,
) -> list[Preview]:
    """Git flushes each result. Drain while writing, including for large batches."""
    if not rows:
        return []
    assert stream.stdin is not None and stream.stdout is not None
    data = "".join(row + "\n" for row in rows).encode("ascii")

    def write() -> None:
        assert stream.stdin is not None
        stream.stdin.write(data)
        stream.stdin.flush()

    with ThreadPoolExecutor(max_workers=1) as pool:
        sent = pool.submit(write)
        answer = bytearray()
        complete = 0
        while complete < len(rows):
            chunk = os.read(stream.stdout.fileno(), 65536)
            if not chunk:
                raise ValueError("merge-tree ended before the batch")
            complete += (answer[-1:] + chunk).count(b"\0\0")
            answer.extend(chunk)
        sent.result()
    return parse_previews(bytes(answer), len(rows), written)


def _combined(
    stream: subprocess.Popen[bytes], groups: set[tuple[str, ...]]
) -> dict[tuple[str, ...], Preview]:
    """Combine incomparable bases. Further pairs have the first base in common."""
    pairs = sorted({(g[0], b) for g in groups for b in g[1:]})
    together = dict(
        zip(pairs, _batch(stream, [f"{a} {b}" for a, b in pairs]), strict=True)
    )
    pending = {g: [together[g[0], b] for b in g[1:]] for g in groups}
    while any(len(row) > 1 for row in pending.values()):
        combine: list[str] = []
        waiting: list[tuple[tuple[str, ...], int]] = []
        for group, row in pending.items():
            failed = next((v for v in row if not v.tree), None)
            if failed:
                pending[group] = [failed]
                continue
            pending[group] = row[::2]
            for i, right in enumerate(row[1::2]):
                combine.append(f"{group[0]} -- {row[2 * i].tree} {right.tree}")
                waiting.append((group, i))
        for (group, i), result in zip(waiting, _batch(stream, combine), strict=True):
            pending[group][i] = result
    return {g: row[0] for g, row in pending.items()}


def _tree_changes(pairs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
    """One raw tree comparison batch. Parse headers only in metadata slots, never names."""
    unique = sorted({pair for pair in pairs if pair[0] != pair[1]})
    if not unique:
        return {}
    raw = subprocess.check_output(
        [
            "git",
            "diff-tree",
            "--stdin",
            "-r",
            "--raw",
            "--no-renames",
            "--no-ext-diff",
            "--ignore-submodules=none",
            "-z",
        ],
        input="".join(f"{a} {b}\n" for a, b in unique).encode("ascii"),
        env=offline(),
    )
    fields = raw.removesuffix(b"\0").split(b"\0")
    changes: dict[tuple[str, str], list[str]] = {}
    names: list[str] = []
    for meta, path in zip(fields[::2], fields[1::2], strict=True):
        if not meta.startswith(b":"):
            head, _, meta = meta.partition(b"\n")
            left, right = head.decode("ascii").split()
            names = []
            changes[left, right] = names
        if not meta.startswith(b":") or not changes:
            raise ValueError("unreadable diff-tree output")
        names.append(os.fsdecode(path))
    if changes.keys() != set(unique):
        raise ValueError("incomplete diff-tree output")
    return changes


def _questions() -> None:
    """The preview worker owns the directory, deadline and this entire process group."""
    asks = [
        Merge(oid(a), oid(b), tuple(oid(v) for v in bases))
        for a, b, bases in json.load(sys.stdin)
    ]
    commits = sorted({x for q in asks for x in (q.target, *q.bases)})
    trees = (
        subprocess.check_output(
            ["git", "cat-file", "--batch-check=%(objectname)"],
            input="".join(c + "^{tree}\n" for c in commits).encode("ascii"),
            env=offline(),
        )
        .decode("ascii")
        .splitlines()
    )
    tree = dict(zip(commits, map(oid, trees), strict=True))
    with subprocess.Popen(
        ["git", *sys.argv[1:]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=offline(),
    ) as stream:
        try:
            combined = _combined(stream, {q.bases for q in asks if len(q.bases) > 1})
            bases = [
                Preview(tree[q.bases[0]], (), "")
                if len(q.bases) == 1
                else combined[q.bases]
                for q in asks
            ]
            sure = [(b, q) for b, q in zip(bases, asks, strict=True) if b.tree]
            written: list[str] = []
            merged = _batch(
                stream, [f"{b.tree} -- {q.target} {q.other}" for b, q in sure], written
            )
        finally:
            assert stream.stdin is not None
            stream.stdin.close()
    if stream.returncode:
        raise ValueError("merge-tree failed")
    pairs = [(tree[q.target], new) for (_, q), new in zip(sure, written, strict=True)]
    changed = _tree_changes(pairs)
    results = iter(
        one._replace(changes=tuple(sorted({*changed.get(pair, ()), *one.conflicts})))
        for one, pair in zip(merged, pairs, strict=True)
    )
    output = [
        next(results) if b.tree else Preview("", b.conflicts, "", b.conflicts, True)
        for b in bases
    ]
    json.dump(output, sys.stdout)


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
    return _previews(
        repo,
        [Merge(target, tip) for tip in tips],
        workspace,
        timeout,
        controls,
        compare_entries=False,
    )


def _previews(
    repo: Path,
    merges: Sequence[Merge],
    workspace: Path | None,
    timeout: float,
    controls: GitControls | None,
    *,
    compare_entries: bool,
) -> list[Preview]:
    if not merges:
        return []

    def unavailable(reason: str) -> list[Preview]:
        return [Preview("", (), reason)] * len(merges)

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
        *(["-c", "merge.renames=false"] if compare_entries else []),
        "merge-tree",
        "--stdin",
        "--write-tree",
        "--name-only",
        "--no-messages",
        # The caller of `compare` names the bases, and two of them can be of two roots.
        *(["--allow-unrelated-histories"] if compare_entries else []),
        "-z",
    ]
    command = ["git", *argv]
    if workspace is not None:
        try:
            scratch = parity.checked_path(scratch_root(), allow_missing=True)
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
                *(["--compare"] if compare_entries else []),
                *argv,
            ]
        except OSError, HarnessError:
            return unavailable("scratch_unavailable")
    data = (
        json.dumps(merges).encode("ascii")
        if compare_entries
        else "".join(f"{oid(q.target)} {oid(q.other)}\n" for q in merges).encode(
            "ascii"
        )
    )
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
                old = git_version.too_old()
                return unavailable(git_version.TOO_OLD if old else "merge_failed")
    except subprocess.TimeoutExpired:
        return unavailable("merge_timeout")
    except OSError:
        return unavailable("merge_failed")
    try:
        if compare_entries:
            rows = [
                Preview(
                    oid(t) if t else "", tuple(paths), error, tuple(names), conflict
                )
                for t, paths, error, names, conflict in json.loads(output)
            ]
            if len(rows) != len(merges):
                raise ValueError
            return rows
        return parse_previews(output, len(merges))
    except ValueError, TypeError, HarnessError:
        return unavailable("merge_malformed")


if __name__ == "__main__":
    _questions()
