"""Bind a working directory to one reviewed project and local consent record."""

import hashlib
import json
import os
import re
import stat
import tomllib
from dataclasses import asdict, dataclass, field, replace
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
type Purpose = Literal["use", "approve", "propose", "off", "inspect", "verify"]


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
    committed: bytes | None = None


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
        if self.marker.committed is not None:
            # Consent follows the committed recipe across checkout EOL settings.
            desc = replace(
                desc, digest=hashlib.sha256(self.marker.committed).hexdigest()
            )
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


def _repo_at(repo: Repository, root: Path) -> Repository:
    parts = (
        local_git(
            repo,
            "-C",
            os.fsdecode(root),
            "rev-parse",
            "--show-toplevel",
            "--absolute-git-dir",
            "--path-format=absolute",
            "--git-common-dir",
        )
        .removesuffix(b"\n")
        .split(b"\n")
    )
    require(len(parts) == 3, "project_conflict")
    return Repository(
        Path(os.fsdecode(parts[0])),
        Path(os.fsdecode(parts[1])),
        Path(os.fsdecode(parts[2])),
    )


def _verify_checkout(repo: Repository, folder: Path, boundary: Path, kind: int) -> None:
    try:
        require(repo.root.samefile(folder), "project_conflict")
        if stat.S_ISDIR(kind):
            require(
                repo.gitdir == repo.common and repo.gitdir.samefile(boundary),
                "project_conflict",
            )
            return
        if repo.gitdir == repo.common:
            # A submodule whose Git directory was absorbed is still a separate
            # project. Require the parent's gitlink, registration under the
            # parent's own modules directory, and this checkout binding.
            parent = local_git(
                repo, "rev-parse", "--show-superproject-working-tree"
            ).removesuffix(b"\n")
            location = local_git(
                repo,
                "config",
                "--local",
                "--no-includes",
                "--get",
                "core.worktree",
                missing=True,
            ).removesuffix(b"\n")
            require(bool(parent and location), "project_conflict")
            parent_root = Path(os.fsdecode(parent)).resolve(strict=True)
            require(
                any(ancestor.samefile(parent_root) for ancestor in folder.parents)
                and (repo.gitdir / os.fsdecode(location)).samefile(folder),
                "project_conflict",
            )
            parent_boundary = parent_root / ".git"
            parent_kind = parent_boundary.lstat().st_mode
            require(
                stat.S_ISDIR(parent_kind) or stat.S_ISREG(parent_kind),
                "project_conflict",
            )
            parent_repo = _repo_at(repo, parent_root)
            _verify_checkout(parent_repo, parent_root, parent_boundary, parent_kind)
            modules = parent_repo.gitdir.resolve(strict=True) / "modules"
            require(stat.S_ISDIR(modules.lstat().st_mode), "project_conflict")
            gitdir = repo.gitdir.resolve(strict=True)
            require(
                any(ancestor.samefile(modules) for ancestor in gitdir.parents),
                "project_conflict",
            )
            return
        # A copied .git text file still points into the original checkout.
        # Only the matching worktree registration can share its consent.
        require(
            repo.gitdir.parent.samefile(repo.common / "worktrees"),
            "project_conflict",
        )
        back = tree.read(repo.gitdir / "gitdir").removesuffix(b"\n")
        target = (repo.gitdir / os.fsdecode(back)).resolve(strict=True)
        require(
            target.name == ".git"
            and target.samefile(boundary)
            and target.parent.samefile(folder),
            "project_conflict",
        )
    except OSError, leak.LeakError:
        raise HarnessError("project_conflict") from None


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
    try:
        repo = Repository.current()
    except leak.LeakError:
        if stat.S_ISREG(kind):
            raise HarnessError("project_conflict") from None
        raise
    _verify_checkout(repo, folder, boundary, kind)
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


def local_git(
    repo: Repository, *args: str, missing: bool = False, data: bytes = b""
) -> bytes:
    return repo.run(
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        *args,
        missing=missing,
        data=data,
    )


def checkout_crlf(
    repo: Repository, commit: str, names: tuple[str, ...]
) -> frozenset[str]:
    """Paths eligible for Git's built-in LF to CRLF conversion.

    Ask about the pinned tree, never run a project's clean or smudge command.
    Callers still have to match the complete converted bytes to the exact blob.
    """
    if not names:
        return frozenset()
    try:
        config = local_git(
            repo,
            "config",
            "-z",
            "--get-regexp",
            r"^core\.(autocrlf|eol)$",
            missing=True,
        )
        settings = {
            key: value.lower() if sep else b"true"
            for row in config.split(b"\0")
            if row
            for key, sep, value in [row.partition(b"\n")]
        }
        auto = settings.get(b"core.autocrlf", b"false")
        enabled = auto in (b"true", b"yes", b"on", b"1")
        text_crlf = enabled or (
            auto in (b"false", b"no", b"off", b"0", b"")
            and settings.get(b"core.eol") == b"crlf"
        )
        attrs = ("text", "eol", "crlf", "filter", "ident", "working-tree-encoding")
        result = local_git(
            repo,
            "check-attr",
            "--source=" + oid(commit),
            "-z",
            "--stdin",
            *attrs,
            data=b"".join(os.fsencode(name) + b"\0" for name in names),
        )
        rows = iter(result.split(b"\0"))
        eligible: set[str] = set()
        for name in names:
            values: list[bytes] = []
            for attr in attrs:
                require(
                    next(rows) == os.fsencode(name) and next(rows) == attr.encode(),
                    "project_line_endings",
                )
                values.append(next(rows))
            text, eol, legacy, *other = values
            if any(value not in (b"unset", b"unspecified") for value in other):
                continue
            if text == b"unspecified":
                text = legacy
            if text not in (b"set", b"auto", b"unspecified"):
                continue
            if eol == b"crlf" or (
                eol in (b"unset", b"unspecified")
                and (enabled if text == b"unspecified" else text_crlf)
            ):
                eligible.add(name)
        require(next(rows) == b"" and next(rows, None) is None, "project_line_endings")
        return frozenset(eligible)
    except leak.LeakError, StopIteration, ValueError:
        raise HarnessError("project_line_endings") from None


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
        assert head is not None
        blob = entry.partition(b"\t")[0].split()[-1]
        suffix = b"\t" + MARKER.encode() + b"\0"
        require(
            entry == mode + b" blob " + blob + suffix
            and index == mode + b" " + blob + b" 0" + suffix,
            "project_uncommitted",
        )
        expected = local_git(repo, "cat-file", "blob", oid(blob.decode("ascii")))
        algorithm = "sha1" if len(head) == 40 else "sha256"
        require(
            hashlib.new(algorithm, b"blob %d\0" % len(expected) + expected)
            .hexdigest()
            .encode()
            == blob
        )
        if expected != raw:
            lf = expected.replace(b"\r\n", b"\n")
            require(raw.replace(b"\r\n", b"\n") == lf, "project_uncommitted")
            require(
                lf == expected
                and raw == lf.replace(b"\n", b"\r\n")
                and MARKER in checkout_crlf(repo, head, (MARKER,)),
                "project_line_endings",
            )
            actual = replace(actual, committed=expected)
    require(_stage(repo) == index and _head(repo) == head, "project_changed")
    return actual


def resolve_project(locations: HarnessPaths, *, purpose: Purpose = "use") -> Project:
    """Resolve the nearest Git root once. A draft can only be used for proposal."""
    try:
        require(purpose in ("use", "approve", "propose", "off", "inspect", "verify"))
        repo, common, here = _checkout()
        enrollment = _enrollment(locations.project_enrollment(common), common)
        if purpose == "off" or (
            purpose == "verify" and enrollment and not enrollment.enabled
        ):
            return Project(repo, common, here, enrollment)
        head = _head(repo)
        marker = _marker(repo, head, purpose == "propose")
        external = regular(locations.project_descriptor(common), private=True)
        if marker and external:
            require(
                (marker.committed or marker.raw) == external.raw, "project_conflict"
            )
        require(_checkout() == (repo, common, here), "project_changed")
        return Project(
            repo, common, here, enrollment, head, marker or external, bool(external)
        )
    except HarnessError:
        raise
    except Exception:
        raise HarnessError("unavailable") from None
