"""A release's skills as an immutable bundle, and the record of which revision shipped it.

A bundle folder is named by the digest of its manifest, so its name is the
claim every reader verifies, and a release that changes no skill reuses the
bundle it already has. Bundles live beside the runtime, never inside it: a
prefix can be restored from a backup while placements still point here.
"""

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
# One emit copies and checks one small tree, normally in well under a second.
# On a machine starved by other work a holder was measured past five seconds,
# so a second emit waits two minutes before it gives up loudly.
LOCK_WAIT_S = 120.0

# "unmanaged": no installed release on this machine. Every other state has one,
# and only "ok" can be a source of skills.
type State = Literal["ok", "unmanaged", "no_release", "no_bundle", "bundle_invalid"]
type Source = Literal["installed", "candidate"]


def _reached(written: Path, walked: Path) -> None:
    """Refuse a data folder that the walk without links does not reach.

    Where the folder is, is worked out once. That is only a proposal: the
    folder the walk reaches has to be the very folder the system finds at the
    configured path. While nothing is there, there is nothing to tell apart,
    and a folder that may not be walked is left to whatever needs it.
    """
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
    """The releases root that `presence.check` approves links into, and the revision records."""

    releases: Path
    revisions: Path

    @classmethod
    def of(cls, config: paths.HarnessPaths) -> Self:
        # Links name these folders literally and the file walk follows no link.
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
    # True where the bundle was there and could still be written in until now.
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
    """The release that placements are compared with, or why there is none."""

    source: Source
    state: State
    reason: str | None = None
    revision: str | None = None
    release_id: str | None = None
    root: Path | None = None
    manifest: Manifest | None = None
    # True where the bundle could still be written in until this run closed it.
    closed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "state": self.state,
            "reason": self.reason,
            "revision": self.revision,
            "release_id": self.release_id,
            "skills": len(self.manifest.skills) if self.manifest else None,
        }


def verified(root: Path, pin: str) -> Manifest:
    """Load a clean release tree by its approved digest and prove every file in it.

    The manifest must hash to the digest, each skill must hold exactly the
    listed files, and nothing else may sit beside them. An editor or cache
    leftover is a difference here: only a clean tree is a release.
    """
    spec = manifest.load(root, pin)
    for issue in presence.sources(root, spec, Visit()).values():
        if issue:
            raise HarnessError(issue)
    return spec


def recorded(store: Store, revision: str) -> str | None:
    """The digest of the bundle a revision shipped, or None if none was recorded.

    The record is read through folder handles from the data folder down, so a
    revisions folder or a record that is a link is refused and never followed.
    """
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
    # Made again if it went since the publish: the bundle is there, so is its record.
    files.ensure_private_dir(store.revisions)
    doc = {"schema": SCHEMA, "revision": revision, "release_id": release_id}
    data = (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode()
    if files.atomic_write(store.record(revision), data, replace=False):
        return True
    # Another emit won the exclusive create. It must have recorded this bundle.
    if recorded(store, revision) != release_id:
        raise HarnessError("skill_bundle_revision_conflict")
    return False


def _clear(
    parent: fs.SafeDir, name: str, expected: os.stat_result | None = None
) -> None:
    """Under the emit lock, clear an abandoned stage or our own failed copy."""
    if expected is None:
        try:
            expected = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
        except FileNotFoundError:
            return
    parent.remove_tree(name, expected, stage=True)


def _open_to_writes(info: os.stat_result) -> int:
    """The write permissions that matter: what another owner may do to their own files does not."""
    return info.st_mode & (0o222 if info.st_uid == os.geteuid() else 0o022)


def _shut(fd: int, *, write: bool = True) -> bool:
    """Whether anything in this folder had the permission. It is taken, unless the caller only asks."""
    shut = False
    for name, info in tree.children(fd, checkout=False):
        if stat.S_ISDIR(info.st_mode):
            with tree.below(fd, (name,), owned=True) as inner:
                shut |= _shut(inner, write=write)
        elif stat.S_ISREG(info.st_mode) and _open_to_writes(info):
            if not write:
                return True
            file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                shut |= _take(file)
            finally:
                os.close(file)
    # Last, so that a run that stops here is one the next can finish.
    return (_take(fd) if write else bool(_open_to_writes(os.fstat(fd)))) or shut


def _take(fd: int) -> bool:
    info = os.fstat(fd)
    if not _open_to_writes(info):
        return False
    os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o222)
    if _open_to_writes(os.fstat(fd)):
        raise HarnessError("skill_bundle_writable")
    return True


def close(root: Path) -> bool:
    """Take the write permission from every file and folder of a bundle. True if anything had it.

    Agents that link to it all read the same files, so a save through one
    agent's folder would change the text for every one of them. This keeps out
    a mistake, and not an owner who gives the permission back.
    """
    try:
        with tree.directory(root, owned=True) as fd:
            return _shut(fd)
    except OSError, tree.Refused:
        raise HarnessError("skill_bundle_writable") from None


def closed(found: Reference) -> Reference:
    """The installed release as it may be linked to. Only a run that writes asks for this."""
    if found.manifest is None or found.root is None:
        return found
    return replace(found, closed=close(found.root))


class Releases:
    """Which links hold nothing of their own: each only names a skill in a release of this store that is whole and closed."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.visit = Visit()
        # Proven in full once in a run. None: it was damaged, open or gone then.
        self.proven: dict[str, tuple[Manifest, manifest.Seal] | None] = {}

    def only_names(self, name: str, text: str) -> bool:
        """Asked right before such a link is removed. Whatever cannot be told is no, and then the link is kept.

        Letter for letter it has to lead to that skill, and no walk here passes
        a link. For each link the release's manifest is still the very file that
        was proven, and the skill it leads to is compared and closed at this moment.
        """
        parts = Path(text).parts
        pin = parts[-3] if len(parts) > 2 else ""
        root = self.store.root(pin)
        skill = root / "skills" / name
        if not manifest.DIGEST.fullmatch(pin) or text != str(skill):
            return False
        try:
            if pin not in self.proven:
                self.proven[pin] = None
                seal, spec = manifest.Seal(root), verified(root, pin)
                with tree.directory(root, owned=True) as fd:
                    if not _shut(fd, write=False):
                        self.proven[pin] = spec, seal
            if (found := self.proven[pin]) is None or name not in found[0].skills:
                return False
            found[1].still()
            if self.visit.compare(skill, pin, found[0].skills[name]):
                return False
            above = (os.lstat(root), os.lstat(root / "skills"))
            with tree.directory(skill, owned=True) as fd:
                return not (any(map(_open_to_writes, above)) or _shut(fd, write=False))
        except OSError, HarnessError:
            return False


def _existing(final: Path, pin: str) -> Manifest:
    try:
        return verified(final, pin)
    except HarnessError as failure:
        # Never repaired in place: placements may be reading this folder.
        raise HarnessError(
            "skill_bundle_damaged", detail={"reason": failure.code}
        ) from None


def emit(source: Path, store: Store, *, revision: str, pin: str) -> Emitted:
    """Publish the skills of a clean release tree and record that ``revision`` shipped them.

    The caller supplies the approved digest. The tree is verified against it
    before anything is written, and the staged copy again before one exclusive
    rename publishes it. Nothing published is ever replaced: an existing bundle
    must verify against the same digest, and an existing record must already
    name it. Repeating the call after any interruption finishes the work.
    """
    if not installation.REVISION.fullmatch(revision):
        raise HarnessError("skill_bundle_revision")
    root = source.resolve()
    spec = verified(root, pin)
    if recorded(store, revision) not in (None, spec.release_id):
        raise HarnessError("skill_bundle_revision_conflict")
    # The record is written last. Its folder is made sure of first, before
    # anything else is made, and again under the lock just before publishing.
    files.ensure_private_dir(store.revisions)
    releases = files.ensure_private_dir(store.releases)
    final = store.root(spec.release_id)
    with files.exclusive_lock(releases / ".emit.lock", timeout_s=LOCK_WAIT_S):
        published = not os.path.lexists(final)
        if published:
            # A name no version can have. Under the lock, an old one is a dead writer's.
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
                        # Something outside this lock took the name. Keep it, report it.
                        raise HarnessError("skill_bundle_conflict") from None
                except BaseException:
                    _clear(parent, stage.name, created)
                    raise
        _existing(final, pin)
        # One that an earlier build published can still be open.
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


def installed(config: paths.HarnessPaths, store: Store) -> Reference:
    """Resolve the installed release's bundle and verify it. Opens nothing for writing."""
    found = installation.installed(config)
    if not installation.managed(config, found):
        return Reference("installed", "unmanaged", found.reason)
    return _resolved(found, store)


def source(config: paths.HarnessPaths) -> tuple[Reference, Store | None]:
    """The installed release as this machine's source of skills, with its store.

    The machine decides, and nothing else. A machine without an installed
    release takes its skills from a checkout and needs no store, so none is
    looked for. One with a release whose data folder is not where its path
    leads has a source that cannot be used, and the reason says so.
    """
    found = installation.installed(config)
    if not installation.managed(config, found):
        return Reference("installed", "unmanaged", found.reason), None
    try:
        store = Store.of(config)
    except HarnessError as failure:
        return Reference("installed", "no_release", failure.code, found.revision), None
    return _resolved(found, store), store


def _resolved(found: installation.Installation, store: Store) -> Reference:
    revision = found.revision
    if revision is None:
        return Reference("installed", "no_release", found.reason)
    try:
        release_id = recorded(store, revision)
    except HarnessError as failure:
        return Reference("installed", "bundle_invalid", failure.code, revision)
    if release_id is None:
        return Reference("installed", "no_bundle", "skill_bundle_unrecorded", revision)
    root = store.root(release_id)
    try:
        spec = verified(root, release_id)
    except HarnessError as failure:
        return Reference(
            "installed", "bundle_invalid", failure.code, revision, release_id
        )
    return Reference("installed", "ok", None, revision, release_id, root, spec)


def records_dir(config: paths.HarnessPaths, root: Path) -> Path:
    """Where the receipts of placements made from the tree at ``root`` are kept.

    A tree in the store is a release, and its placements have a folder of
    records of their own. Every other tree is a checkout or an older release.
    """
    try:
        if os.path.samefile(root.parent, config.skill_releases_dir):
            return config.skill_release_records_dir
    except OSError:
        pass
    return config.skills_dir


def candidate(source: Path, pin: str) -> Reference:
    """A tree to compare with before it is installed, verified exactly as `emit` verifies its source."""
    root = source.resolve()
    spec = verified(root, pin)
    return Reference("candidate", "ok", None, None, spec.release_id, root, spec)
