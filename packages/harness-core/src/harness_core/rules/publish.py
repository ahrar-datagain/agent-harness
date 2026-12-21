"""Serialize writers and exchange a complete file with a privately staged one."""

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from harness_core import files, fs, paths
from harness_core.errors import HarnessError
from harness_core.skills import swap, tree

from . import Plan, Team, digest, inspect, source

_DRAFT = re.compile(r"\.draft-[a-f0-9]{32}")


def staging(path: Path) -> Path:
    return path.with_name(f".agent-harness-{path.name}.tmp")


def stage_name(before: bytes | None, after: bytes | None) -> str:
    return digest(before) + "." + digest(after)


@dataclass(frozen=True, repr=False)
class PlannedStage:
    """Proof of a staged exchange and, for older receipts, a reconstructed candidate."""

    name: str
    candidate: bytes | None = None
    draft: str | None = None

    def is_partial(self, data: bytes | None, after: str) -> bool:
        return (
            self.candidate is not None
            and data is not None
            and self.candidate.startswith(data)
            and digest(self.candidate) == after
        )


def check_staging(path: Path, planned: PlannedStage) -> None:
    """Run the same recovery checks as a retry, without removing anything."""
    with tree.directory(path.parent, owned=True) as parent:
        _clean(parent, staging(path), path, planned=planned, check_only=True)


def _contents(fd: int, name: str) -> tuple[os.stat_result | None, bytes | None]:
    try:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None, None
    with os.fdopen(file, "rb") as stream:
        info = os.fstat(file)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
        ):
            raise HarnessError("rules_unsafe")
        return info, stream.read()


def _clean(
    parent: int,
    folder: Path,
    path: Path,
    *,
    aborted: tuple[str, os.stat_result | None] | None = None,
    planned: PlannedStage | None = None,
    check_only: bool = False,
) -> None:
    """The staged name records both byte digests, never a user's path or prose."""
    with tree.directory(folder, owned=True) as stage:
        info = os.fstat(stage)
        if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
            raise HarnessError("rules_stage")
        parent_area = fs.SafeDir(folder.parent, parent)
        area = fs.SafeDir(folder, stage)
        names = os.listdir(stage)
        # A private draft is never an exchange destination. Only this
        # transaction's exclusively created scratch file can be incomplete.
        if planned and planned.draft and names == [planned.draft]:
            if not _DRAFT.fullmatch(planned.draft):
                raise HarnessError("rules_stage")
            draft, _ = _contents(stage, planned.draft)
            if not draft:
                raise HarnessError("rules_stage")
            if not check_only:
                parent_area.check_folder(folder.name, info)
                area.remove_file(planned.draft, draft)
                os.fsync(stage)
        elif names:
            name = names[0]
            if len(names) != 1 or not re.fullmatch(
                r"(?:-|[a-f0-9]{64})\.(?:-|[a-f0-9]{64})", name
            ):
                raise HarnessError("rules_stage")
            before, after = name.split(".")
            staged, data = _contents(stage, name)
            saved = digest(data)
            if aborted is not None:
                # The editor owns the live bytes. Only discard our own candidate,
                # even if a failed rename actually exchanged the files.
                expected, candidate = aborted
                if (
                    name != expected
                    or not candidate
                    or not staged
                    or not os.path.samestat(candidate, staged)
                    or saved != after
                ):
                    return
            elif planned is not None:
                # The editor may have saved again after the exchange. A
                # matching receipt proves both the candidate and the backup.
                if name != planned.name or not (
                    saved in (before, after) or planned.is_partial(data, after)
                ):
                    raise HarnessError("rules_stage")
            else:
                live = digest(_contents(parent, path.name)[1])
                if not (live == before or live == after and saved == before):
                    raise HarnessError("rules_stage")
            if not staged:
                raise HarnessError("rules_stage")
            if not check_only:
                parent_area.check_folder(folder.name, info)
                area.remove_file(name, staged)
                os.fsync(stage)
    if not check_only:
        parent_area.remove_empty(folder.name, info)
        os.fsync(parent)


def _same(
    path: Path, plan: Plan, team: Team | None, root: Path | None, remove: bool
) -> None:
    if team and (not root or source(root) != team):
        raise HarnessError("rules_changed")
    fresh = inspect(path, team, remove=remove, destinations=plan.destinations)
    if fresh != plan or (
        plan.info and fresh.info and tree.key(plan.info) != tree.key(fresh.info)
    ):
        raise HarnessError("rules_changed")


def publish(
    path: Path,
    plan: Plan,
    root: Path | None,
    team: Team | None,
    *,
    remove: bool,
    write: bool,
) -> None:
    if plan.manual or write and plan.state not in ("missing", "older", "remove"):
        raise HarnessError("rules_unsafe")
    publish_bytes(
        path,
        plan.before,
        plan.after,
        plan.info,
        write=write,
        recheck=lambda: _same(path, plan, team, root, remove),
    )


def publish_bytes(
    path: Path,
    before: bytes | None,
    after: bytes | None,
    info: os.stat_result | None,
    *,
    write: bool,
    recheck: Callable[[], None],
    on_success: Callable[[], None] | None = None,
    planned: PlannedStage | None = None,
    draft: str | None = None,
) -> None:
    """Revalidate ownership and content both before staging and just before publication."""
    if draft is not None and not _DRAFT.fullmatch(draft):
        raise HarnessError("rules_stage")
    config = paths.resolve()
    lock = config.ensure_state_dir(config.state / "rules") / "update.lock"
    folder = staging(path)
    name = stage_name(before, after)
    with files.exclusive_lock(lock), tree.directory(path.parent, owned=True) as parent:
        if os.path.lexists(folder):
            _clean(parent, folder, path, planned=planned)
        if not write:
            if on_success:
                on_success()
            return
        recheck()
        os.mkdir(folder.name, 0o700, dir_fd=parent)
        with tree.directory(folder, owned=True) as stage:
            candidate = None
            if after is not None:
                fd = os.open(
                    draft or name,
                    os.O_EXCL | os.O_CREAT | os.O_WRONLY,
                    0o600,
                    dir_fd=stage,
                )
                try:
                    files.write_all(fd, after)
                    if info and os.fstat(fd).st_gid != info.st_gid:
                        os.fchown(fd, -1, info.st_gid)
                    os.fchmod(fd, stat.S_IMODE(info.st_mode) if info else 0o600)
                    os.fsync(fd)
                    candidate = os.fstat(fd)
                finally:
                    os.close(fd)
                if draft:
                    swap.move_at(stage, draft, stage, name)
                else:
                    os.fsync(stage)
            try:
                recheck()
                if after is None:
                    swap.move_at(parent, path.name, stage, name)
                else:
                    swap.move_at(
                        stage, name, parent, path.name, exchange=info is not None
                    )
            except OSError, HarnessError, ValueError:
                _clean(parent, folder, path, aborted=(name, candidate))
                raise
            old, saved = _contents(stage, name)
            if (
                saved != before
                or info
                and (
                    not old
                    or not os.path.samestat(info, old)
                    or old.st_mode != info.st_mode
                    or old.st_gid != info.st_gid
                )
            ):
                # An editor won after the last check. Do not discard its save.
                if _contents(parent, path.name)[1] == after:
                    swap.move_at(
                        stage, name, parent, path.name, exchange=after is not None
                    )
                    _clean(parent, folder, path, aborted=(name, candidate))
                raise HarnessError("rules_changed")
            if _contents(parent, path.name)[1] != after:
                raise HarnessError("rules_changed")
        _clean(parent, folder, path)
        if on_success:
            on_success()
