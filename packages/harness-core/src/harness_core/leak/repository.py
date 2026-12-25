"""Read the effective index and finished Git changes without parsing patch text."""

import os
import re
import signal
import subprocess
import tarfile
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Final

from harness_core.errors import HarnessError

from .model import BlobRef, LeakError

OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_RAW = (
    "--raw",
    "--no-abbrev",
    "--no-renames",
    "--no-ext-diff",
    "--no-textconv",
    "--ignore-submodules=none",
    "-z",
)


def offline(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of every question to Git: it is about what is here.

    Without it Git fetches what a partial clone lacks, wherever it is asked. Then an
    object that is missing is an answer of its own, and never the same as one that is not
    there.
    """
    return dict(os.environ if env is None else env) | {
        "GIT_NO_REPLACE_OBJECTS": "1",
        # Nothing can be there. If there is a file, even an empty one, Git says each time that such files are deprecated.
        "GIT_GRAFT_FILE": os.path.join(os.devnull, "none"),
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


GIT_S: Final = 120
_ends: float | None = None


@contextmanager
def within(seconds: float) -> Generator[None]:
    """In here Git has so many seconds, for all questions together. One that it has not answered by then has failed.

    For a hook that is ended at a fixed moment. It can still say what it knows, and what it could not ask.
    """
    global _ends
    before, _ends = _ends, time.monotonic() + seconds
    try:
        yield
    finally:
        _ends = before


def _time_left() -> float:
    return GIT_S if _ends is None else max(0.0, min(GIT_S, _ends - time.monotonic()))


def git(
    cwd: Path,
    *args: str,
    data: bytes = b"",
    missing: bool = False,
    executable: str = "git",
    env: dict[str, str] | None = None,
    warned: list[str] | None = None,
) -> bytes:
    """Never include diagnostics, URLs or user-supplied arguments in an error.

    Only `warned` gets what Git says beside its answer, line by line and in English. It has names in it.
    """
    env = offline(env) | ({} if warned is None else {"LC_ALL": "C"})
    try:
        with subprocess.Popen(
            [executable, *args],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL if warned is None else subprocess.PIPE,
            start_new_session=True,
            env=env,
        ) as proc:
            try:
                out, beside = proc.communicate(data, timeout=_time_left())
            except BaseException:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
                raise
            if proc.returncode == 0:
                if warned is not None:
                    warned += os.fsdecode(beside).splitlines()
                return out
            if missing and proc.returncode == 1:
                return b""
    except subprocess.TimeoutExpired:
        raise LeakError(
            "leak_git_failed", rule="G.2", detail={"reason": "timeout"}
        ) from None
    except OSError, ValueError:
        pass
    raise LeakError("leak_git_failed", rule="G.2") from None


def oid(value: str) -> str:
    if not OID.fullmatch(value):
        raise LeakError("leak_bad_object_id", rule="G.2")
    return value


def lines(ids: Sequence[str]) -> bytes:
    return "".join(i + "\n" for i in ids).encode("ascii")


# With more than these Git can take longer to compare each with all others than to read the whole history once.
_FEW: Final = 64


def overlooked(
    ask: Callable[..., bytes],
    above: Mapping[str, Sequence[str]],
    without: Collection[str],
) -> set[str]:
    """Those of these commits that `without` has after all. `above` is what Git says it lacks, each with its parents.

    Only the parents decide what a history has. But what Git leaves out of one (`^x`, `a..b`, `--not`) goes by the
    dates of the commits. After a clock that was behind it stops too early, and names commits that are there. So
    whoever leaves something out asks in here as well. On almost every day nothing comes back.

    What comes back stands in the whole history of `without`, so nothing is taken for published that is not. Git is
    asked by `ask`, which raises if there is no answer. If neither question has one, this raises too.
    """
    # What is below a commit that is there is there too. So if none of the lowest is, none of them is.
    low = [c for c, parents in above.items() if above.keys().isdisjoint(parents)]
    if not low or not without:
        return set()

    def highest(*commits: str) -> set[str]:
        """Those that no other one has. Git compares each with all others here, and goes by the parents."""
        raw = ask("merge-base", "--independent", "--", *commits)
        return {*raw.decode("ascii").split()}

    def none() -> bool:
        said = highest(*without, *low)
        if not said.issuperset(low):
            return False
        # What is given twice is named once, and a tag by its commit. So one that is left out can be one of these
        # itself, unless it is named here too or lies right below them. It can also lie below another one.
        clear = said.union(*above.values()) - above.keys()
        return clear.issuperset(without) or above.keys().isdisjoint(highest(*without))

    def some() -> set[str]:
        """Where Git leaves out nothing, no date counts."""
        whole = ask("rev-list", "--stdin", data=lines([*without]))
        return above.keys() & {*whole.decode("ascii").split()}

    if len(low) + len(without) <= _FEW:
        with suppress(HarnessError):
            if none():
                return set()
        return some()
    try:
        return some()
    except HarnessError:
        # Git can have lost a commit far below, where this question does not go.
        if none():
            return set()
        raise


@dataclass(frozen=True)
class Repository:
    root: Path
    gitdir: Path
    common: Path

    @classmethod
    def current(cls) -> Repository:
        return cls.at(Path.cwd())

    @classmethod
    def at(cls, folder: Path) -> Repository:
        """Resolve the actual Git directories without changing process cwd."""
        try:
            root, gitdir, common = (
                git(
                    folder,
                    "rev-parse",
                    "--show-toplevel",
                    "--absolute-git-dir",
                    "--path-format=absolute",
                    "--git-common-dir",
                )
                .removesuffix(b"\n")
                .split(b"\n")
            )
        except ValueError, LeakError:
            raise LeakError("leak_not_repository", rule="G.2") from None
        return cls(*(Path(os.fsdecode(p)) for p in (root, gitdir, common)))

    def run(self, *args: str, data: bytes = b"", missing: bool = False) -> bytes:
        return git(self.root, *args, data=data, missing=missing)

    def identity(self) -> tuple[str, str] | None:
        pairs = self.run(
            "config", "-z", "--get-regexp", r"^user\.(name|email)$", missing=True
        )
        values = {
            k: os.fsdecode(v)
            for row in pairs.split(b"\0")
            if row
            for k, _, v in [row.partition(b"\n")]
        }
        if values.get(b"user.name") and values.get(b"user.email"):
            return values[b"user.name"], values[b"user.email"]
        return None

    def identities(self) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        for role in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            raw = os.fsdecode(self.run("var", role))
            m = re.fullmatch(r"(.*) <([^<>]*)> -?\d+ [+-]\d{4}\n", raw)
            if not m:
                raise LeakError("leak_identity_invalid", rule="G.2")
            result.append((m[1], m[2]))
        return result

    def strict(self) -> bool:
        # Recognise a checkout even when it moved or is a shallow clone.
        return all(
            (self.root / p).exists()
            for p in (
                "packages/harness-cli/pyproject.toml",
                "packages/harness-core/pyproject.toml",
                "skills/manifest.json",
            )
        )

    def tree_paths(self) -> list[str]:
        tracked = self.run("ls-files", "--stage", "-z")
        paths = {
            os.fsdecode(row.partition(b"\t")[2])
            for row in tracked.split(b"\0")
            if row and not row.startswith(b"160000 ")
        }
        paths.update(
            os.fsdecode(p)
            for p in self.run("ls-files", "-o", "--exclude-standard", "-z").split(b"\0")
            if p and not p.endswith(b"/")
        )
        # A tracked directory can have been replaced with a link. Inspect
        # that link, never a previously tracked path below it.
        present: set[str] = set()
        for name in paths:
            current = self.root
            for part in Path(name).parts:
                current /= part
                if current.is_symlink():
                    present.add(current.relative_to(self.root).as_posix())
                    break
            else:
                if current.exists() and not current.is_dir():
                    present.add(name)
        return sorted(present)

    def committed_policy(self) -> str:
        if not self.run("rev-parse", "--verify", "--quiet", "HEAD", missing=True):
            return ""
        row = self.run("ls-tree", "-z", "HEAD", "--", "leak-allow-binary")
        if not row:
            return ""
        if not row.startswith(b"100"):
            raise LeakError("leak_list_unreadable", rule="G.1")
        return self.run("cat-file", "blob", "HEAD:leak-allow-binary").decode("utf-8")

    def tracked(self) -> list[BlobRef]:
        # Only committed content can establish an existing use. Never let
        # an accidental change in the index grant itself an exemption.
        if not self.run("rev-parse", "--verify", "--quiet", "HEAD", missing=True):
            return []
        rows = self.run("ls-tree", "-rz", "HEAD").split(b"\0")
        return [
            BlobRef(os.fsdecode(name), oid(header.split()[2].decode()))
            for row in rows
            if row
            for header, _, name in [row.partition(b"\t")]
            if b" blob " in header
        ]

    def staged(self) -> Selection:
        merge = self.gitdir / "MERGE_HEAD"
        if merge.is_file():
            parents = [
                oid(value) for value in merge.read_text(encoding="ascii").splitlines()
            ]
            # diff-tree expects a finished commit for combined output. For
            # an index the equivalent is diff -c <tree> HEAD <other tips>.
            tree = oid(self.run("write-tree").decode().strip())
            raw = self.run("diff", "-c", "-r", *_RAW, tree, "HEAD", *parents, "--")
        else:
            raw = self.run("diff", "--cached", *_RAW, "--")
        selection = Selection()
        selection.parse(raw)
        return selection

    def revisions(
        self,
        positive: list[str],
        negative: list[str],
        refs: list[str],
        *,
        tracking: Sequence[str] = (),
    ) -> Selection:
        selection = Selection(
            refs=refs, range_hint=positive[0] if len(positive) == 1 else ""
        )
        if not positive:
            return selection
        # Validate all positive tips and peel tags in one call. Missing
        # exclusions can only expand the walk, never suppress a finding.
        queries = [*positive, *(s + "^{}" for s in positive), *negative, *tracking]
        objects = (
            self.run(
                "cat-file",
                "--batch-check=%(objectname) %(objecttype)",
                data=lines(queries),
            )
            .decode()
            .splitlines()
        )
        n = len(positive)
        if len(objects) != len(queries) or any(
            row.endswith(" missing") for row in objects[: 2 * n]
        ):
            raise LeakError("leak_missing_history", rule="G.2")
        roots: list[str] = []
        for row in objects[n : 2 * n]:
            value, kind = row.split()
            if kind == "commit":
                roots.append(oid(value))
            elif kind == "blob":
                selection.direct.append(BlobRef("tagged-blob", oid(value)))
            else:
                raise LeakError("leak_tag_tree", rule="G.2")
        if any(o.endswith(" tag") for o in objects[:n]):
            # Only the tip objects and their annotated tag chains. Avoid
            # walking old commits just to identify the tag messages.
            candidates = (
                self.run(
                    "rev-list",
                    "--objects",
                    "--filter=object:type=tag",
                    "--no-object-names",
                    "--no-walk=unsorted",
                    "--stdin",
                    data=lines(positive),
                )
                .decode()
                .splitlines()
            )
            kinds = (
                self.run(
                    "cat-file",
                    "--batch-check=%(objectname) %(objecttype)",
                    data=lines(candidates),
                )
                .decode()
                .splitlines()
            )
            selection.tags = [
                oid(row.split()[0]) for row in kinds if row.endswith(" tag")
            ]
        if not roots:
            return selection
        # Both zero (new ref) and an unavailable old object (force push)
        # produce a missing row. Validate tracking candidates in this same
        # batch, but use them only when an advertised boundary is missing.
        past = objects[2 * n : 2 * n + len(negative)]
        if any(row.endswith(" missing") for row in past):
            past.extend(objects[2 * n + len(negative) :])
        exclude = [
            "^" + oid(row.split()[0])
            for row in past
            if row.endswith((" commit", " tag"))
        ]
        # A command hint must use the outgoing tip, which need not be HEAD.
        # With multiple exclusions a walk from the tip is a safe superset.
        if selection.range_hint and len(exclude) == 1:
            selection.range_hint = exclude[0][1:] + ".." + selection.range_hint
        named = self.run(
            "rev-list", "--parents", "--stdin", data=lines(roots + exclude)
        )
        rows = map(str.split, named.decode().splitlines())
        selection.parents = {commit: parents for commit, *parents in rows}
        selection.without = [one.removeprefix("^") for one in exclude]
        selection.commits = [*selection.parents]
        if selection.commits:
            raw = self.run(
                "diff-tree",
                "--stdin",
                "--root",
                "-r",
                "-c",
                *_RAW,
                data=lines(selection.commits),
            )
            selection.parse(raw)
        return selection

    def exactly(self, selection: Selection) -> Selection:
        """The same range, without what the published side of it has after all. If nothing is, the very same.

        After a clock that was behind Git names such commits too, and then they are looked through as well. That
        does no harm as long as nothing is found, so a scan asks this only after that. In doubt they all stay.
        """
        try:
            known = overlooked(self.run, selection.parents, selection.without)
        except HarnessError:
            return selection
        if not known:
            return selection
        return replace(
            selection,
            commits=[c for c in selection.commits if c not in known],
            changes={c: x for c, x in selection.changes.items() if c not in known},
        )

    def commit_range(self, expr: str) -> Selection:
        parts = expr.split("..")
        if len(parts) > 2 or not all(parts) or "..." in expr:
            raise LeakError("leak_range_invalid", rule="G.2")
        try:
            ids = [
                oid(
                    self.run("rev-parse", "--verify", "--end-of-options", p)
                    .decode()
                    .strip()
                )
                for p in parts
            ]
        except LeakError:
            raise LeakError("leak_range_invalid", rule="G.2") from None
        return self.revisions(ids[-1:], ids[:-1], [])


@dataclass
class Change:
    before: list[BlobRef] = field(default_factory=list[BlobRef])
    after: list[BlobRef] = field(default_factory=list[BlobRef])
    gitlinks: list[str] = field(default_factory=list[str])


@dataclass
class Selection:
    range_hint: str = ""
    changes: dict[str, Change] = field(default_factory=dict[str, Change])
    commits: list[str] = field(default_factory=list[str])
    # Of these commits, and what was left out of the range, which is published.
    parents: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    without: list[str] = field(default_factory=list[str])
    tags: list[str] = field(default_factory=list[str])
    refs: list[str] = field(default_factory=list[str])
    direct: list[BlobRef] = field(default_factory=list[BlobRef])

    @property
    def gitlinks(self) -> list[str]:
        return [path for change in self.changes.values() for path in change.gitlinks]

    def parse(self, raw: bytes) -> None:
        """N parent modes, result mode, N old IDs, result ID, status and raw path."""
        group = ""
        rows = iter(raw.split(b"\0"))
        for item in rows:
            if not item:
                continue
            if not item.startswith(b":"):
                group = oid(item.decode("ascii"))
                continue
            n = len(item) - len(item.lstrip(b":"))
            fields = item[n:].decode("ascii").split()
            path = os.fsdecode(next(rows, b""))
            if len(fields) != 2 * n + 3 or not path or "U" in fields[-1]:
                raise LeakError("leak_index_invalid", rule="G.2")
            change = self.changes.setdefault(group, Change())
            for mode, value in zip(fields[:n], fields[n + 1 : 2 * n + 1], strict=True):
                if mode not in ("000000", "160000"):
                    change.before.append(BlobRef(path, oid(value)))
            if fields[n] == "160000":
                change.gitlinks.append(path)
            elif fields[n] != "000000":
                change.after.append(BlobRef(path, oid(fields[-2])))


def export(repo: Repository, commit: str, root: Path, *paths: Path) -> None:
    """Extract the requested Git objects with bounded memory and no checkout edits."""
    root.mkdir(mode=0o700)
    # Git writes to a private file. Check its exit before consuming any members.
    with NamedTemporaryFile(dir=root.parent) as source:
        repo.run(
            "archive",
            "--format=tar",
            "--output=" + source.name,
            commit,
            "--",
            *map(str, paths),
        )
        with tarfile.TarFile(name=source.name, stream=True) as archive:
            for entry in archive:
                if not (entry.isdir() or entry.isfile()):
                    raise HarnessError("release_nonregular")
                # A child directory must remain writable for subsequent members.
                archive.extract(entry, root, set_attrs=entry.isfile(), filter="data")
