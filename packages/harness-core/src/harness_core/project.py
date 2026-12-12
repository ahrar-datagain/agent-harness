"""Bind a working directory to one reviewed project and local consent record."""

import hashlib
import json
import os
import re
import stat
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from harness_core import leak
from harness_core.errors import HarnessError
from harness_core.guard.hook import allowance
from harness_core.leak.repository import Repository, oid
from harness_core.paths import HarnessPaths
from harness_core.skills import tree

MARKER = ".agent-harness/project.toml"
SCHEMA = "agent-harness/project/1"
PYTEST = "python -m pytest -q"
_HEX = re.compile("[0-9a-f]{64}")
type Purpose = Literal["use", "approve", "propose", "off", "inspect"]


def require(condition: bool, code: str = "project_invalid") -> None:
    if not condition:
        raise HarnessError(code)


def identifier(value: object) -> str:
    if type(value) is not str or not _HEX.fullmatch(value):
        raise HarnessError("project_invalid")
    return value


@dataclass(frozen=True, repr=False)
class Enrollment:
    common: str
    tenant: str
    project: str
    descriptor: str
    generation: str
    builtin_only: bool
    enabled: bool
    schema: str = "agent-harness/enrollment/1"

    def encode(self) -> bytes:
        return (json.dumps(asdict(self), sort_keys=True) + "\n").encode()


@dataclass(frozen=True, repr=False)
class Snapshot:
    info: os.stat_result = field(compare=False)
    raw: bytes
    key: tuple[int, ...]


def regular(path: Path, *, private: bool = False) -> Snapshot | None:
    """Check links, ownership and mode in addition to the stable handle read."""
    try:
        with tree.directory(path.parent, owned=private) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            if private:
                folder = os.fstat(parent)
                require(
                    info.st_uid == folder.st_uid == os.geteuid()
                    and not (info.st_mode | folder.st_mode) & 0o077
                )
    except FileNotFoundError:
        return None
    return Snapshot(info, tree.read(path, info), tree.key(info))


def _enrollment(path: Path, common: str) -> Enrollment | None:
    saved = regular(path, private=True)
    if saved is None:
        return None
    try:
        entry = Enrollment(**json.loads(saved.raw))
    except ValueError, TypeError, RecursionError:
        raise HarnessError("project_invalid") from None
    # Canonical round-trip also rejects duplicate fields and implicit defaults.
    require(
        entry.encode() == saved.raw and entry.schema == "agent-harness/enrollment/1"
    )
    require(
        entry.common == common
        and type(entry.builtin_only) is bool
        and type(entry.enabled) is bool
    )
    for value in (entry.tenant, entry.project, entry.descriptor, entry.generation):
        identifier(value)
    return entry


@dataclass(frozen=True, repr=False)
class Descriptor:
    tenant: str
    project: str
    argv: tuple[str, ...]
    raw: bytes
    digest: str
    other_suites: bool


def describe(raw: bytes, rules: leak.Ruleset) -> Descriptor:
    """Only this path-free, audited recipe can become public argv."""
    require(
        not rules.path_hits(MARKER)
        and leak.scan_text(rules, MARKER.encode()).ok
        and leak.scan_text(rules, raw, path=MARKER).ok,
        "project_private",
    )
    try:
        doc: dict[str, Any] = tomllib.loads(raw.decode("utf-8"))
    except ValueError, RecursionError:
        raise HarnessError("project_invalid") from None
    require(leak.scan_fields(rules, doc, path=MARKER).ok, "project_private")
    require(doc.get("schema") == SCHEMA)
    gates = cast(dict[str, Any], doc.get("gates"))
    if type(gates) is not dict or gates.get("local") not in ([PYTEST], []):
        raise HarnessError("project_invalid")
    return Descriptor(
        identifier(doc.get("tenant")),
        identifier(doc.get("id")),
        tuple(PYTEST.split()) if gates["local"] else (),
        raw,
        hashlib.sha256(raw).hexdigest(),
        len(gates) > 1,
    )


@dataclass(frozen=True, repr=False)
class Project:
    repo: Repository
    common_id: str
    worktree_id: str
    enrollment: Enrollment | None
    head: str | None = None
    marker: Snapshot | None = None
    external: bool = False

    def descriptor(self, rules: leak.Ruleset, purpose: Purpose) -> Descriptor:
        if self.marker is None:
            raise HarnessError("project_missing")
        desc = describe(self.marker.raw, rules)
        local = self.enrollment
        if local and (local.tenant, local.project) != (desc.tenant, desc.project):
            # A stopped checkout may explicitly join a newly agreed project.
            require(
                not local.enabled and purpose in ("approve", "propose"),
                "project_conflict",
            )
        if purpose == "use":
            if local is None or not local.enabled:
                raise HarnessError("project_unapproved")
            require(desc.digest == local.descriptor, "project_recipe_changed")
        return desc


def _checkout() -> tuple[Repository, str, str]:
    # A Git environment can select another checkout, hide a nested repository
    # or substitute an index without changing the reported Git directory.
    require(
        not any(
            k in os.environ
            for k in (
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_INDEX_FILE",
                "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_NAMESPACE",
            )
        ),
        "project_git_environment",
    )
    cwd = Path.cwd()
    for folder in (cwd, *cwd.parents):
        boundary = folder / ".git"
        try:
            kind = boundary.lstat().st_mode
        except FileNotFoundError:
            continue
        break
    else:
        raise HarnessError("project_no_repository")
    require(stat.S_ISDIR(kind) or stat.S_ISREG(kind))
    repo = Repository.current()
    require(repo.root.resolve(strict=True) == folder, "project_conflict")
    if stat.S_ISDIR(kind):
        require(repo.gitdir == repo.common == boundary, "project_conflict")
    else:
        # A copied .git text file still points into the original checkout.
        # Only the matching worktree registration can share its consent.
        require(repo.gitdir.parent == repo.common / "worktrees", "project_conflict")
        back = tree.read(repo.gitdir / "gitdir").removesuffix(b"\n")
        require(
            Path(os.fsdecode(back)).resolve(strict=True) == boundary, "project_conflict"
        )
    common = allowance(repo.common, repo.common).stem
    here = hashlib.sha256(
        (
            "worktree/1:"
            + allowance(repo.common, repo.gitdir).stem
            + ":"
            + allowance(repo.common, folder).stem
        ).encode()
    ).hexdigest()
    return repo, common, here


def local_git(repo: Repository, *args: str, missing: bool = False) -> bytes:
    return repo.run(
        "--no-optional-locks", "-c", "core.fsmonitor=false", *args, missing=missing
    )


def _head(repo: Repository) -> str | None:
    raw = local_git(
        repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing=True
    )
    if not raw:
        # Only an unborn branch can legitimately have no commit.
        local_git(repo, "symbolic-ref", "HEAD")
        return None
    return oid(raw.decode("ascii").strip())


def _stage(repo: Repository) -> bytes:
    return local_git(
        repo, "ls-files", "--stage", "-z", "--", ":(icase,literal)" + MARKER
    )


def _marker(repo: Repository, head: str | None, draft: bool) -> Snapshot | None:
    path = repo.root / MARKER
    for component in (path.parent, path):
        with os.scandir(component.parent) as entries:
            matches = [
                e.name
                for e in entries
                if e.name.casefold() == component.name.casefold()
            ]
        if not matches:
            break
        require(matches == [component.name])
        if component == path.parent:
            require(stat.S_ISDIR(component.lstat().st_mode))
    index = _stage(repo)
    entry = local_git(repo, "ls-tree", "-z", head, "--", MARKER) if head else b""
    actual = regular(path)
    if not entry:
        if draft:
            require(
                not index
                or (actual is not None and b" 0\t" in index and index.count(b"\0") == 1)
            )
        else:
            require(not index and actual is None, "project_uncommitted")
    else:
        if actual is None:
            raise HarnessError("project_uncommitted")
        info, raw = actual.info, actual.raw
        mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
        # Compare actual bytes without asking Git to apply working-tree filters,
        # ignore index flags, or trust cached mtimes.
        blob = (
            hashlib.new(
                "sha1" if len(head or "") == 40 else "sha256",
                b"blob %d\0" % len(raw) + raw,
            )
            .hexdigest()
            .encode()
        )
        suffix = b"\t" + MARKER.encode() + b"\0"
        require(
            entry == mode + b" blob " + blob + suffix
            and index == mode + b" " + blob + b" 0" + suffix,
            "project_uncommitted",
        )
        require(local_git(repo, "cat-file", "blob", blob.decode()) == raw)
    require(_stage(repo) == index and _head(repo) == head, "project_changed")
    return actual


def resolve_project(locations: HarnessPaths, *, purpose: Purpose = "use") -> Project:
    """Resolve the nearest Git root once. A draft can only be used for proposal."""
    try:
        require(purpose in ("use", "approve", "propose", "off", "inspect"))
        repo, common, here = _checkout()
        enrollment = _enrollment(locations.project_enrollment(common), common)
        if purpose == "off":
            return Project(repo, common, here, enrollment)
        head = _head(repo)
        marker = _marker(repo, head, purpose == "propose")
        external = regular(locations.project_descriptor(common), private=True)
        if marker and external:
            require(marker.raw == external.raw, "project_conflict")
        require(_checkout() == (repo, common, here), "project_changed")
        return Project(
            repo, common, here, enrollment, head, marker or external, bool(external)
        )
    except HarnessError:
        raise
    except Exception:
        raise HarnessError("unavailable") from None
