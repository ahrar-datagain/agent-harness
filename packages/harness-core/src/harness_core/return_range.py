from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from harness_core import content, shared
from harness_core.errors import HarnessError
from harness_core.leak.repository import git, lines, oid, within


class Range(NamedTuple):
    base: str
    tip: str
    tree: str
    commits: tuple[str, ...]

    def check(self) -> None:
        if not self.commits or self.commits[-1] != self.tip or len(set(self.commits)) != len(self.commits) or self.base in self.commits:
            raise HarnessError("return_commits")
        if any(len(oid(name)) != len(self.base) for name in (self.base, self.tree, *self.commits)):
            raise HarnessError("return_oid")


def _objects(root: Path, scope: Range) -> set[bytes]:
    scope.check()
    if git(root, "rev-parse", "--is-shallow-repository", env=content.ENV) != b"false\n":
        raise HarnessError("return_history")
    raw = git(root, "log", "--no-walk=unsorted", "--format=%H %T %P", "--stdin", data=lines(scope.commits), env=content.ENV)
    parent = scope.base
    for name, row in zip(scope.commits, raw.decode("ascii").splitlines(), strict=True):
        commit, tree, *parents = row.split()
        if commit != name or parents != [parent] or name == scope.tip and tree != scope.tree:
            raise HarnessError("return_history")
        parent = name
    raw = git(root, "rev-list", "--objects", "--no-object-names", scope.tip, "^" + scope.base, "--", env=content.ENV)
    objects = set(raw.splitlines())
    info = git(root, "cat-file", "--batch-check", data=raw, env=content.ENV)
    commits: set[bytes] = set()
    size = 0
    for entry in info.splitlines():
        key, kind, length = entry.split()
        if kind == b"commit":
            commits.add(key)
        elif kind not in (b"tree", b"blob"):
            raise HarnessError("return_object")
        size += int(length)
    if commits != set(lines(scope.commits).splitlines()) or size + len(raw) > shared.LARGEST:
        raise HarnessError("return_objects")
    return objects


def pack(root: Path, scope: Range) -> bytes:
    with within(shared.ANSWER_S):
        objects = _objects(root, scope)
        data = b"".join(key + b"\n" for key in sorted(objects))
        raw = git(root, "pack-objects", "--stdout", "--threads=1", "--window=0", "--no-reuse-object", data=data, env=content.ENV)
        if len(raw) > shared.LARGEST or int.from_bytes(raw[8:12]) != len(objects):
            raise HarnessError("return_size")
        return raw


def verify(root: Path, scope: Range, raw: bytes) -> None:
    scope.check()
    if len(raw) > shared.LARGEST or not raw.startswith(b"PACK"):
        raise HarnessError("return_size")
    with within(shared.ANSWER_S), TemporaryDirectory() as temp:
        here = Path(temp)
        kind = git(root, "rev-parse", "--show-object-format", env=content.ENV).decode().strip()
        if git(root, "cat-file", "-t", scope.base, env=content.ENV) != b"commit\n":
            raise HarnessError("return_base")
        git(here, "init", "-q", "--bare", "--template=", f"--object-format={kind}", env=content.ENV)
        source = git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects", env=content.ENV)
        if len(source.splitlines()) != 1:
            raise HarnessError("return_store")
        (here / "objects/info").mkdir(exist_ok=True)
        (here / "objects/info/alternates").write_bytes(source)
        path = here / "objects/pack/incoming.pack"
        path.write_bytes(raw)
        git(here, "index-pack", "--strict", "--threads=1", f"--max-input-size={shared.LARGEST}", str(path), env=content.ENV)
        index = git(here, "show-index", data=path.with_suffix(".idx").read_bytes(), env=content.ENV)
        actual = {row.split()[1] for row in index.splitlines()}
        if len(actual) != int.from_bytes(raw[8:12]) or actual != _objects(here, scope):
            raise HarnessError("return_extra_objects")


def on_line(root: Path, base: str, head: str) -> bool:
    if oid(head) == oid(base):
        return True
    if git(root, "rev-parse", "--is-shallow-repository", env=content.ENV) != b"false\n":
        return False
    distance = int(git(root, "rev-list", "--count", "--first-parent", head, "^" + base, "--", env=content.ENV))
    prior = git(root, "rev-parse", "--quiet", "--verify", f"{head}~{distance}", missing=True, env=content.ENV)
    return prior.strip() == base.encode()


def separate(root: Path, scope: Range, head: str) -> bool:
    if head == scope.base:
        return True

    def touched(tip: str) -> set[bytes]:
        raw = git(
            root,
            "log",
            "--first-parent",
            "--diff-merges=first-parent",
            "--no-renames",
            "--name-only",
            "--format=",
            "-z",
            tip,
            "^" + scope.base,
            "--",
            env=content.ENV,
        )
        return set(raw.split(b"\0")) - {b""}

    return touched(scope.tip).isdisjoint(touched(head))


def combined(root: Path, scope: Range, head: str, candidate: str) -> bool:
    parents = git(root, "log", "-1", "--format=%P", oid(candidate), env=content.ENV).decode().split()
    if parents != [head, scope.tip]:
        return False

    def difference(before: str, after: str) -> bytes:
        return git(
            root, "diff-tree", "--raw", "-r", "-z", "--no-renames", "--no-abbrev", "--no-ext-diff", "--no-textconv", before, after, "--", env=content.ENV
        )

    return difference(head, candidate) == difference(scope.base, scope.tip)
