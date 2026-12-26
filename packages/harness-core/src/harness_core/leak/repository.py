"""Read the effective index and finished Git changes without parsing patch text."""

import os
import re
import signal
import subprocess
import tarfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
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
# So long a push waits for the remote to say what it has.
ASK_S: Final = 20
# A thread has a limit of its own. One that has none keeps to that of the program that started it.
_own = threading.local()
_ends: float | None = None


@contextmanager
def within(seconds: float) -> Generator[None]:
    """In here Git has so many seconds, for all questions together. One that it has not answered by then has failed.

    For a hook that is ended at a fixed moment. It can still say what it knows, and what it could not ask.
    """
    global _ends
    leads = threading.current_thread() is threading.main_thread()
    mine: float | None = getattr(_own, "ends", None)
    before, _own.ends = _ends, time.monotonic() + seconds
    if leads:
        _ends = _own.ends
    try:
        yield
    finally:
        _own.ends = mine
        if leads:
            _ends = before


def _time_left() -> float:
    mine: float | None = getattr(_own, "ends", None)
    ends = _ends if mine is None else mine
    return GIT_S if ends is None else max(0.0, min(GIT_S, ends - time.monotonic()))


def git(
    cwd: Path,
    *args: str,
    data: bytes = b"",
    missing: bool = False,
    executable: str = "git",
    env: dict[str, str] | None = None,
    warned: list[str] | None = None,
    anyway: bool = False,
) -> bytes:
    """Never include diagnostics, URLs or user-supplied arguments in an error.

    Only `warned` gets what Git says beside its answer, line by line and in English. It has names in it.
    With `anyway` that counts as an answer also where Git calls it an error.
    """
    env = offline(env)
    if warned is not None:
        # Somebody who watches Git would have all of that in here too.
        env = {k: v for k, v in env.items() if not k.startswith("GIT_TRACE")}
        env["LC_ALL"] = "C"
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
            if proc.returncode == 0 or anyway and proc.returncode > 0 and beside:
                if warned is not None:
                    warned += os.fsdecode(beside).removesuffix("\n").split("\n")
                    warned[:] = filter(None, warned)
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
        address: str = "",
    ) -> Selection:
        """What the first have and the second don't. `address` is asked what it has if one of the second is not here."""
        selection = Selection(
            refs=refs, range_hint=positive[0] if len(positive) == 1 else ""
        )
        if not positive:
            return selection
        # Validate all positive tips and peel tags in one call. Missing
        # exclusions can only expand the walk, never suppress a finding.
        queries = [*positive, *(s + "^{}" for s in positive), *negative]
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
        # produce a missing row.
        past = objects[2 * n :]
        exclude = [
            "^" + oid(row.split()[0])
            for row in past
            if row.endswith((" commit", " tag"))
        ]
        # A command hint must use the outgoing tip, which need not be HEAD.
        # With multiple exclusions a walk from the tip is a safe superset.
        if selection.range_hint and len(exclude) == 1:
            selection.range_hint = exclude[0][1:] + ".." + selection.range_hint
        above = None
        if address and any(row.endswith(" missing") for row in past):
            above, selection.unanswered = self._beyond(address, roots + exclude)
        if above is None:
            above = self._parents(roots + exclude)
        selection.commits = [*above]
        kept = self._kept(roots, above)
        # They come first, so that a finding is named by the commit that made the change if there is one.
        selection.parse(
            self._changes([" ".join(row) for row in kept]),
            [f"{merge} {n}" for n, (_, merge, _, _) in enumerate(kept)],
        )
        selection.parse(self._changes(selection.commits))
        return selection

    def _parents(
        self, asked: Sequence[str], env: dict[str, str] | None = None
    ) -> dict[str, list[str]]:
        how = ("rev-list", "--topo-order", "--parents", "--stdin")
        rows = git(self.root, *how, data=lines(asked), env=env).decode().splitlines()
        return {commit: parents for commit, *parents in map(str.split, rows)}

    def _beyond(
        self, address: str, asked: list[str]
    ) -> tuple[dict[str, list[str]] | None, str]:
        """The same without what the remote has now, by its own word. Or nothing, and why it did not say.

        Our last fetch is no proof: somebody can have deleted or replaced a branch there since. What the remote has and
        we lack goes into a folder that is gone afterwards, and nothing in the repository changes. Nobody is asked for
        a password, because whoever gave one for the push would have to give it twice.
        """
        ask = ("fetch", "--dry-run", "--porcelain", "--no-auto-maintenance", "--")
        refs = [f"refs/{kind}/*:refs/there/{kind}/*" for kind in ("heads", "tags")]
        words = ("-c", "credential.interactive=false", *ask, address, *refs)
        with TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            env = os.environ | {
                "GIT_OBJECT_DIRECTORY": folder,
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self.common / "objects"),
                "SSH_ASKPASS_REQUIRE": "never",
            }
            try:
                # A rule for fetching can lead away from where the push goes, for example to a mirror.
                goes = self.run("ls-remote", "--get-url", "--", address)
                if os.fsdecode(goes) != address + "\n":
                    return None, "elsewhere"
                with within(ASK_S):
                    rows = git(self.root, *words, env=env).splitlines()
                # A name there can have any bytes. Before it stands where it is now.
                there = [row.rsplit(b" ", 2)[1].decode("ascii") for row in rows]
                asked = [*asked, *("^" + commit for commit in there)]
                return self._parents(asked, env), ""
            except LeakError as why:
                slow = why.detail.get("reason") == "timeout"
                return None, "slow" if slow else "unreadable"

    def _changes(self, asked: Sequence[str]) -> bytes:
        how = ("diff-tree", "--stdin", "--always", "--root", "-r", "-c", *_RAW)
        return self.run(*how, data=lines(asked)) if asked else b""

    def _kept(
        self, tips: list[str], above: Mapping[str, list[str]]
    ) -> list[tuple[str, str, str, str]]:
        """What to compare if a merge can have kept what one of its sides had taken out.

        No commit shows that as a change, because the merge is like its other side, and that one always had it. But what
        both sides go on from has it, the one side has it no more, and the merge has it again. A later commit can have
        taken it out for good. So each row is that side, the merge, what both go on from, and an end that has the merge.
        """
        pairs = [
            (merge, sides)
            for merge, parents in above.items()
            for sides in combinations(dict.fromkeys(parents), 2)
        ]
        edge = {c for parents in above.values() for c in parents} - above.keys()
        # If nothing lies below the range, whoever brought it is in there too.
        if not pairs or not edge:
            return []
        asked = ("merge-base", "--octopus", *sorted(edge))
        lowest = self.run(*asked, missing=True).decode().split()
        below = self._parents([*edge, *(f"^{commit}^@" for commit in lowest)])
        # Each pair has two bits, one for each side, and they are given down to all that lies below.
        sides, met = defaultdict[str, int](int), defaultdict[str, int](int)
        for n, (_, (one, other)) in enumerate(pairs):
            sides[one] |= 1 << 2 * n
            sides[other] |= 2 << 2 * n
        first = (1 << 2 * len(pairs)) // 3
        ends = defaultdict[str, int](int, {tip: 1 << n for n, tip in enumerate(tips)})
        rows: list[tuple[str, str, str, str]] = []
        for commit, parents in [*above.items(), *below.items()]:
            both = sides[commit] & sides[commit] >> 1 & first
            for parent in parents:
                sides[parent] |= sides[commit]
                met[parent] |= both
                ends[parent] |= ends[commit]
            # The two sides of these come together here, and nowhere above.
            new = both & ~met[commit]
            while new:
                merge, pair = pairs[new.bit_length() // 2]
                new ^= 1 << new.bit_length() - 1
                rows += [
                    (side, merge, commit, tip)
                    for side in pair
                    for n, tip in enumerate(tips)
                    if ends[merge] >> n & 1
                ]
        return rows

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
    # Of a merge that can have kept something: the file before one side took it out, and at the end. It must be in both.
    also: list[list[BlobRef]] = field(default_factory=list[list[BlobRef]])


@dataclass
class Selection:
    range_hint: str = ""
    # By the ID of a commit. Some go on after it: see `parse`.
    changes: dict[str, Change] = field(default_factory=dict[str, Change])
    commits: list[str] = field(default_factory=list[str])
    tags: list[str] = field(default_factory=list[str])
    refs: list[str] = field(default_factory=list[str])
    direct: list[BlobRef] = field(default_factory=list[BlobRef])
    gitlinks: list[str] = field(default_factory=list[str])
    # Why the remote did not say what it has, if it was asked: it was "slow", is "unreadable", or lies "elsewhere".
    unanswered: str = ""

    def parse(self, raw: bytes, names: Sequence[str] = ()) -> None:
        """N parent modes, result mode, N old IDs, result ID, status and raw path.

        With `names` it is what `Repository._kept` asks for: one side, with the merge and the two others as parents.
        """
        group = ""
        name = iter(names)
        rows = iter(raw.split(b"\0"))
        for item in rows:
            if not item:
                continue
            if not item.startswith(b":"):
                group = next(name, "") or oid(item.decode("ascii"))
                continue
            n = len(item) - len(item.lstrip(b":"))
            fields = item[n:].decode("ascii").split()
            path = os.fsdecode(next(rows, b""))
            if len(fields) != 2 * n + 3 or not path or "U" in fields[-1]:
                raise LeakError("leak_index_invalid", rule="G.2")
            change = self.changes.setdefault(group, Change())
            modes, ids = fields[: n + 1], fields[n + 1 : -1]
            blobs = [
                [] if mode in ("000000", "160000") else [BlobRef(path, oid(value))]
                for mode, value in zip(modes, ids, strict=True)
            ]
            if names:
                after, *also, before = blobs
                change.also = [a + b for a, b in zip(change.also or [[], []], also)]
            else:
                *old, after = blobs
                before = [ref for refs in old for ref in refs]
                if modes[-1] == "160000":
                    self.gitlinks.append(path)
            change.before += before
            change.after += after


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
