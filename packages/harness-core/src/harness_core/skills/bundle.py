import json
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Self

from harness_core import files, fs, installation, paths
from harness_core.errors import HarnessError

from . import install, manifest, presence, swap, tree
from .manifest import Manifest
from .snapshot import Visit

SCHEMA = "agent-harness/skill-revision/1"
LOCK_WAIT_S = 120.0

type State = Literal["ok", "unmanaged", "no_release", "no_bundle", "bundle_invalid"]


def _reached(written: Path, walked: Path) -> None:
    try:
        seen = os.stat(written)
    except FileNotFoundError:
        return
    except OSError:
        raise HarnessError("skill_data_folder_changed") from None
    try:
        with tree.directory(walked) as fd:
            found = os.fstat(fd)
    except PermissionError:
        return
    except OSError, HarnessError:
        raise HarnessError("skill_data_folder_changed") from None
    if (seen.st_dev, seen.st_ino) != (found.st_dev, found.st_ino):
        raise HarnessError("skill_data_folder_changed")


@dataclass(frozen=True)
class Store:
    releases: Path
    revisions: Path

    @classmethod
    def of(cls, config: paths.HarnessPaths) -> Self:
        data = config.data.resolve()
        _reached(config.data, data)
        return cls(
            data / config.skill_releases_dir.name,
            data / config.skill_revisions_dir.name,
        )

    def root(self, release_id: str) -> Path:
        return self.releases / release_id

    def record(self, revision: str) -> Path:
        return self.revisions / f"{revision}.json"


@dataclass(frozen=True)
class Emitted:
    revision: str
    release_id: str
    published: bool
    recorded: bool
    skills: int
    files: int
    closed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "revision": self.revision,
            "release_id": self.release_id,
            "published": self.published,
            "recorded": self.recorded,
            "skills": self.skills,
            "files": self.files,
            "closed": self.closed,
        }


@dataclass(frozen=True)
class Reference:
    state: State
    reason: str | None = None
    revision: str | None = None
    release_id: str | None = None
    root: Path | None = None
    manifest: Manifest | None = None
    closed: bool = False


def verified(root: Path, pin: str) -> Manifest:
    spec = manifest.load(root, pin)
    for issue in presence.sources(root, spec, Visit()).values():
        if issue:
            raise HarnessError(issue)
    return spec


def recorded(store: Store, revision: str) -> str | None:
    if not installation.REVISION.fullmatch(revision):
        raise HarnessError("skill_bundle_revision")
    try:
        doc = files.read_state(
            store.record(revision), default=False, base=store.revisions.parent
        )
    except HarnessError as failure:
        linked = failure.code == "file_unsafe" and failure.detail == {
            "reason": "symlink"
        }
        raise HarnessError(
            "skill_bundle_record_linked" if linked else "skill_bundle_record_invalid"
        ) from None
    if doc is False:
        return None
    if not isinstance(doc, dict) or set(doc) != {"schema", "revision", "release_id"}:
        raise HarnessError("skill_bundle_record_invalid")
    release_id = doc["release_id"]
    if (
        doc["schema"] != SCHEMA
        or doc["revision"] != revision
        or not isinstance(release_id, str)
        or not manifest.DIGEST.fullmatch(release_id)
    ):
        raise HarnessError("skill_bundle_record_invalid")
    return release_id


def _record(store: Store, revision: str, release_id: str) -> bool:
    files.ensure_private_dir(store.revisions)
    doc = {"schema": SCHEMA, "revision": revision, "release_id": release_id}
    data = (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode()
    if files.atomic_write(store.record(revision), data, replace=False):
        return True
    if recorded(store, revision) != release_id:
        raise HarnessError("skill_bundle_revision_conflict")
    return False


def _clear(
    parent: fs.SafeDir, name: str, expected: os.stat_result | None = None
) -> None:
    if expected is None:
        try:
            expected = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
        except FileNotFoundError:
            return
    parent.remove_tree(name, expected, stage=True)


def _open_to_writes(info: os.stat_result) -> int:
    return info.st_mode & (0o222 if info.st_uid == os.geteuid() else 0o022)


def _shut(fd: int) -> bool:
    shut = False
    for name, info in tree.children(fd, checkout=False):
        if stat.S_ISDIR(info.st_mode):
            with tree.below(fd, (name,), owned=True) as inner:
                shut |= _shut(inner)
        elif stat.S_ISREG(info.st_mode) and _open_to_writes(info):
            file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                shut |= _take(file)
            finally:
                os.close(file)
    return _take(fd) or shut


def _take(fd: int) -> bool:
    info = os.fstat(fd)
    if not _open_to_writes(info):
        return False
    os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o222)
    if _open_to_writes(os.fstat(fd)):
        raise HarnessError("skill_bundle_writable")
    return True


def close(root: Path) -> bool:
    try:
        with tree.directory(root, owned=True) as fd:
            return _shut(fd)
    except OSError, tree.Refused:
        raise HarnessError("skill_bundle_writable") from None


def closed(found: Reference) -> Reference:
    if found.manifest is None or found.root is None:
        return found
    return replace(found, closed=close(found.root))


def _existing(final: Path, pin: str) -> Manifest:
    try:
        return verified(final, pin)
    except HarnessError as failure:
        raise HarnessError(
            "skill_bundle_damaged", detail={"reason": failure.code}
        ) from None


def emit(source: Path, store: Store, *, revision: str, pin: str) -> Emitted:
    if not installation.REVISION.fullmatch(revision):
        raise HarnessError("skill_bundle_revision")
    root = source.resolve()
    spec = verified(root, pin)
    if recorded(store, revision) not in (None, spec.release_id):
        raise HarnessError("skill_bundle_revision_conflict")
    files.ensure_private_dir(store.revisions)
    releases = files.ensure_private_dir(store.releases)
    final = store.root(spec.release_id)
    with files.exclusive_lock(releases / ".emit.lock", timeout_s=LOCK_WAIT_S):
        published = not os.path.lexists(final)
        if published:
            stage = releases / f".{spec.release_id}.stage"
            with tree.directory(releases) as fd:
                parent = fs.SafeDir(releases, fd)
                _clear(parent, stage.name)
                os.mkdir(stage.name, mode=0o700, dir_fd=fd)
                created = os.stat(stage.name, dir_fd=fd, follow_symlinks=False)
                try:
                    (stage / "skills").mkdir(mode=0o700)
                    install.copy_tree(root / "skills", stage / "skills")
                    close(stage)
                    verified(stage, pin)
                    files.ensure_private_dir(store.revisions)
                    try:
                        swap.publish(stage, final, "copy", None)
                    except FileExistsError:
                        raise HarnessError("skill_bundle_conflict") from None
                except BaseException:
                    _clear(parent, stage.name, created)
                    raise
        _existing(final, pin)
        shut = close(final)
        new_record = _record(store, revision, spec.release_id)
    return Emitted(
        revision,
        spec.release_id,
        published,
        new_record,
        len(spec.skills),
        sum(len(rows) for rows in spec.skills.values()),
        shut,
    )


def source(config: paths.HarnessPaths) -> tuple[Reference, Store | None]:
    found = installation.installed(config)
    if not installation.managed(config, found):
        return Reference("unmanaged", found.reason), None
    try:
        store = Store.of(config)
    except HarnessError as failure:
        return Reference("no_release", failure.code, found.revision), None
    return _resolved(found, store), store


def _resolved(found: installation.Installation, store: Store) -> Reference:
    revision = found.revision
    if revision is None:
        return Reference("no_release", found.reason)
    try:
        release_id = recorded(store, revision)
    except HarnessError as failure:
        return Reference("bundle_invalid", failure.code, revision)
    if release_id is None:
        return Reference("no_bundle", "skill_bundle_unrecorded", revision)
    root = store.root(release_id)
    try:
        spec = verified(root, release_id)
    except HarnessError as failure:
        return Reference("bundle_invalid", failure.code, revision, release_id)
    return Reference("ok", None, revision, release_id, root, spec)
