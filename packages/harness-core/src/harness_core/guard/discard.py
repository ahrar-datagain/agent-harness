"""Prove which uncommitted copies disappear in one shared checkout. All Git observations are read-only."""

import codecs
import hashlib
import os
import shlex
import stat
import time
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

from harness_core import git_version, threads
from harness_core.leak import repository

from . import operation, shell

type Copies = dict[str, str]
type Losses = dict[str, list[str]]

UNKNOWN = "Cannot verify whether this Git operation would discard shared work. Inspect the checkout, staged changes and working files first."
CHANGED = "The checkout or its contents changed during inspection. Check the current changes before proceeding."
STASH = "All worktrees share the stash. Check git stash list and confirm which entries are safe to remove."


class Verdict(NamedTuple):
    warning: str = ""
    refusal: str = ""


class Look:
    """All observations for a proposed refusal must agree twice, including the bytes behind identical status letters."""

    def __init__(self, folder: Path, literal: bool, until: float):
        self.until = until
        self.folder = folder
        self.literal = literal
        self.facts = hashlib.sha256()
        self.root = folder
        self.losses: Losses = defaultdict(list)
        self.committed: set[str] | None = None

    def remember(self, data: bytes) -> None:
        if time.monotonic() >= self.until:
            raise TimeoutError
        self.facts.update(len(data).to_bytes(8))
        self.facts.update(data)

    def git(
        self, *args: str, data: bytes = b"", missing: bool = False, top: bool = False
    ) -> bytes:
        warned: list[str] = []
        raw = repository.git(
            self.root if top else self.folder,
            "--no-optional-locks",
            "--no-pager",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.quotePath=true",
            "-c",
            "core.untrackedCache=false",
            *(
                ["--literal-pathspecs"]
                if self.literal and args[0] != "check-ignore"
                else []
            ),
            *args,
            data=data,
            warned=warned,
            missing=missing,
        )
        if warned:
            raise shell.Unreadable
        self.remember(raw)
        return raw

    def shared(self) -> bool:
        if not git_version.here() or git_version.older():
            raise shell.Unreadable
        raw = self.git(
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
            "--git-path",
            "index",
            "--show-object-format",
            "HEAD",
        )
        root, directory, common, index, self.algorithm, head = raw.decode().splitlines()
        self.head = repository.oid(head)
        self.root = Path(root).resolve(strict=True)
        self.directory = Path(directory)
        if (
            not self.folder.is_relative_to(self.root)
            or Path(index) != self.directory / "index"
        ):
            raise shell.Unreadable
        for path in (self.root, self.directory, Path(common), Path(index)):
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise shell.Unreadable
            self.remember(
                str(
                    (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                ).encode()
            )
        if os.path.lexists(index + ".lock"):
            raise shell.Unreadable
        if self.git("for-each-ref", "--count=1", "--format=%(refname)", "refs/replace"):
            raise shell.Unreadable
        self.branch = self.git("symbolic-ref", "-q", "HEAD", missing=True).strip()
        # In a T3 multi-repository worktree each linked Git root is
        # immediately inside the directory bound to the writer.
        linked = self.directory.parent == Path(common) / "worktrees"
        return self.bound(linked)

    def bound(self, linked: bool) -> bool:
        seen = (
            threads.checkout_bindings(self.root, self.until, container=self.root.parent)
            if linked
            else threads.checkout_bindings(self.root, self.until)
        )
        self.remember(repr(seen).encode())
        if any(kind == "project" for kind, _ in seen) or len(seen) > 1:
            return True
        if seen and seen[0][1] == os.environ.get("T3CODE_THREAD_ID"):
            return False
        raise shell.Unreadable

    def no_submodules(self) -> bool:
        """Even without .gitmodules, a gitlink can remain anywhere in the index."""
        try:
            (self.root / ".gitmodules").lstat()
        except FileNotFoundError:
            modes = self.git(
                "ls-files", "-z", "--format=%(objectmode) %(stage)", top=True
            )
            # Only regular files and symlinks, with no unresolved stages.
            return set(_names(modes)) <= {"100644 0", "100755 0", "120000 0"}
        return False

    def file(self, name: str, *, text: bool = False) -> str:
        """The Git blob id without filters. Never follow a link, including in an intermediate directory."""
        path = self.root / name
        if (
            not path.is_relative_to(self.root)
            or ".." in path.parts
            or path.parent.resolve() != path.parent
        ):
            raise shell.Unreadable
        try:
            before = path.lstat()
        except FileNotFoundError:
            return ""
        digest = hashlib.new(self.algorithm)
        digest.update(f"blob {before.st_size}\0".encode())
        if stat.S_ISLNK(before.st_mode):
            digest.update(os.fsencode(os.readlink(path)))
        elif stat.S_ISREG(before.st_mode):
            with open(
                path,
                "rb",
                opener=lambda p, flags: os.open(
                    p, flags | os.O_NOFOLLOW | os.O_NONBLOCK
                ),
            ) as stream:
                if not os.path.samestat(before, os.fstat(stream.fileno())):
                    raise shell.Unreadable
                while chunk := stream.read(128 * 1024):
                    if time.monotonic() >= self.until:
                        raise TimeoutError
                    if text and b"\r" in chunk:
                        raise shell.Unreadable
                    digest.update(chunk)
        else:
            raise shell.Unreadable
        after = path.lstat()
        if (
            not os.path.samestat(before, after)
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise shell.Unreadable
        self.remember(
            str((name, before.st_ino, before.st_ctime_ns, before.st_mode)).encode()
        )
        self.remember(digest.digest())
        return digest.hexdigest()

    def ignored(self, names: set[str]) -> set[str]:
        if not names:
            return set()
        # check-ignore rejects pathspec magic, even --literal-pathspecs.
        raw = self.git(
            "check-ignore",
            "--no-index",
            "-z",
            "--stdin",
            data=_input({"./" + n for n in names}),
            missing=True,
            top=True,
        )
        return {n.removeprefix("./") for n in _names(raw)}

    def clean(self, op: operation.Operation) -> str:
        if (
            "-f" not in op.preview
            and self.git(
                "config", "--bool", "--get", "clean.requireForce", missing=True
            )
            != b"false\n"
        ):
            return ""
        # Assemble a dry run solely from the validated options. Never replay a
        # supplied command or let a negated option cancel the preview.
        raw = self.git("clean", *op.preview, "-n", "--", *op.paths)
        files: set[str] = set()
        dirs: list[str] = []
        for line in raw.split(b"\n"):
            if (
                not line
                or line == b"Would refuse to remove current working directory"
                or line.startswith(b"Would skip repository ")
            ):
                continue
            if not line.startswith(b"Would remove "):
                raise shell.Unreadable
            path = line.removeprefix(b"Would remove ")
            if path.startswith(b'"'):
                if not path.endswith(b'"'):
                    raise shell.Unreadable
                path = codecs.escape_decode(path[1:-1])[0]
            name = str(
                Path(os.path.normpath(self.folder / path.decode())).relative_to(
                    self.root
                )
            )
            # From inside a directory Git can list its children without
            # the trailing slash, even for a whole directory.
            if stat.S_ISDIR((self.root / name).lstat().st_mode):
                dirs.append(name)
            else:
                files.add(name)
        return self.untracked(files, dirs, clean=True)

    def others(self, dirs: list[str]) -> set[str]:
        """Expand just the replaced directories, including ignored names."""
        if not dirs:
            return set()
        names = self.git(
            "ls-files",
            "--others",
            "-z",
            "--",
            *(d if self.literal else ":(literal)" + d for d in dirs),
            top=True,
        )
        return set(_names(names))

    def saved(self) -> set[str]:
        """A copy committed under any name survives. A path-limited diff cannot see them all."""
        if self.committed is None:
            raw = self.git(
                "ls-tree",
                "-r",
                "--full-tree",
                "-z",
                "--format=%(objectname)",
                self.head,
                top=True,
            )
            self.committed = {repository.oid(value) for value in _names(raw)}
        return self.committed

    def untracked(
        self, files: set[str], dirs: list[str], *, clean: bool = False
    ) -> str:
        files.update(self.others(dirs))
        ignored = self.ignored(files)
        if clean:
            # Ignored output alone isn't proof of work. Don't spend the
            # deadline hashing a build directory before checking real edits.
            files.difference_update(ignored)
        for name in sorted(files):
            disk = self.file(name)
            if not disk:
                raise shell.Unreadable
            if disk not in self.saved():
                self.losses["ignored" if name in ignored else "untracked"].append(name)
        if clean and ignored and not self.losses:
            return "This can delete ignored files, including build output. Inspect git clean -ndX first."
        return ""

    def revision(self, word: str) -> bool:
        if self.git(
            "rev-parse",
            "-q",
            "--verify",
            "--end-of-options",
            word + "^{commit}",
            missing=True,
        ):
            if os.path.lexists(self.folder / word):
                raise shell.Unreadable
            return True
        # A unique remote branch can be guessed by checkout. A tree or a
        # malformed revision is not proof that Git chose the path form.
        if self.git(
            "rev-parse", "-q", "--verify", "--end-of-options", word, missing=True
        ):
            raise shell.Unreadable
        if any(
            ref.endswith(b"/" + word.encode())
            for ref in self.git(
                "for-each-ref", "--format=%(refname)", "refs/remotes"
            ).splitlines()
        ):
            raise shell.Unreadable
        return False

    def tree(self, rev: str, index: Copies, paths: tuple[str, ...]) -> Copies:
        """Apply the old side of a raw, unpaired diff to the index. A rename has two independent paths."""
        out = index.copy()
        raw = self.git(
            "diff-index",
            "--cached",
            "--raw",
            "--no-renames",
            "--no-abbrev",
            "--no-ext-diff",
            "--no-textconv",
            "-z",
            rev,
            "--",
            *paths,
        )
        rows = iter(_names(raw))
        for row in rows:
            mode, new, oid, _, status = row.split()
            name = next(rows)
            if status not in ("A", "D", "M", "T") or "160000" in (mode[1:], new):
                raise shell.Unreadable
            if mode == ":000000":
                del out[name]
            else:
                out[name] = repository.oid(oid)
        return out

    def target(self, op: operation.Operation) -> str:
        if op.source in ("", "HEAD") and not (op.branch and op.verb == "switch"):
            return self.head
        if not op.source or op.source.startswith("-") or ":" in op.source:
            raise shell.Unreadable
        rev = repository.oid(
            self.git(
                "rev-parse", "--verify", "--end-of-options", op.source + "^{commit}"
            )
            .decode()
            .strip()
        )
        if op.branch:
            branch = b"refs/heads/" + op.source.encode()
            ref = self.git(
                "rev-parse",
                "--symbolic-full-name",
                "--verify",
                "--end-of-options",
                op.source,
            ).strip()
            if ref != branch:
                if op.verb == "switch" or ref.startswith(b"refs/heads/"):
                    raise shell.Unreadable
            elif branch != self.branch and b"branch " + branch in self.git(
                "worktree", "list", "--porcelain", "-z"
            ).split(b"\0"):
                raise shell.Unreadable
        return rev

    def may_autostash(self) -> bool:
        enabled = (
            self.git(
                "config", "--type=bool", "--get", "merge.autoStash", missing=True
            ).strip()
            == b"true"
        )
        if self.branch.startswith(b"refs/heads/"):
            branch = self.branch.removeprefix(b"refs/heads/").decode()
            defaults = self.git(
                "config", "--get", f"branch.{branch}.mergeOptions", missing=True
            )
            # Git reads branch options after merge.autoStash. With unfamiliar
            # options a word like --no-autostash could be an argument to -m.
            for word in shlex.split(defaults.decode()):
                if word in ("--autostash", "--no-autostash"):
                    enabled = word == "--autostash"
                elif word not in (
                    "--ff",
                    "--no-ff",
                    "--ff-only",
                    "--quiet",
                    "-q",
                    "--no-edit",
                    "--no-stat",
                    "--no-overwrite-ignore",
                ):
                    return True
        return enabled

    def replaces_ignored(self, incoming: set[str]) -> bool:
        dirs = [
            name
            for name in incoming
            if (self.root / name).is_dir(follow_symlinks=False)
        ]
        # check-ignore matches patterns even for names that don't exist.
        # A non-directory ancestor can itself be an obstruction. Let that
        # error, like any other incomplete observation, produce advice.
        for name in self.ignored(incoming.difference(dirs)):
            try:
                (self.root / name).lstat()
            except FileNotFoundError:
                continue
            return True
        # One ordinary untracked child stops the merge. Ignored files alone
        # do not, even when the directory itself matches no ignore pattern.
        children = self.others(dirs)
        return bool(children) and self.ignored(children) == children

    def tracked(self, op: operation.Operation, *, protect_ignored: bool) -> str:
        paths = op.paths
        if not paths:
            self.folder = self.root
        if any(
            os.path.lexists(self.directory / p)
            for p in (
                "MERGE_HEAD",
                "CHERRY_PICK_HEAD",
                "rebase-apply",
                "rebase-merge",
                "sequencer",
            )
        ):
            raise shell.Unreadable
        rev = self.target(op)
        # A known --ff-only merge creates no autostash if already up to
        # date or divergent. After a fetch the target is still unknown.
        if op.verb == "merge" and (
            rev == self.head
            or self.git("merge-base", self.head, rev, missing=True).strip()
            != self.head.encode()
        ):
            return ""
        auto_stash = (op.verb == "merge" or protect_ignored) and self.may_autostash()
        if protect_ignored and not auto_stash:
            return ""
        index: Copies = {}
        for row in _names(
            self.git("ls-files", "--full-name", "-v", "--stage", "-z", "--", *paths)
        ):
            about, name = row.split("\t", 1)
            tag, mode, oid, stage = about.split()
            if tag != "H" or stage != "0" or mode == "160000":
                raise shell.Unreadable
            index[name] = repository.oid(oid)
        head = self.tree(self.head, index, paths)
        target = (
            index
            if not op.source
            else head
            if rev == self.head
            else self.tree(rev, index, paths)
        )
        if paths and op.verb != "reset":
            self.git(
                "ls-files",
                "--error-unmatch",
                "-z",
                *([f"--with-tree={rev}"] if op.source else []),
                "--",
                *paths,
            )
        # File conversions cannot be compared as raw bytes. Check before asking
        # Git about worktree differences, which could otherwise invoke a filter.
        selected = index.keys() | target.keys()
        if not selected:
            return ""
        if self.git("config", "--get", "core.autocrlf", missing=True).strip() not in (
            b"",
            b"false",
        ):
            raise shell.Unreadable
        text = self.attributes(_input(selected))
        raw = self.git(
            "diff-files",
            "--name-status",
            "--no-renames",
            "--ita-invisible-in-index",
            "--no-ext-diff",
            "--no-textconv",
            "-z",
            "--",
            *paths,
        )
        rows = iter(_names(raw))
        changed: set[str] = set()
        for status in rows:
            name = next(rows)
            if status == "A":
                # An intent-to-add entry has no saved content yet. Its
                # placeholder in ls-files is the id of an empty blob.
                index[name] = ""
            elif status not in ("M", "D", "T"):
                raise shell.Unreadable
            changed.add(name)
        changed.update(
            name
            for name in selected
            if index.get(name) != head.get(name) or index.get(name) != target.get(name)
        )
        if op.overlay:
            if len(paths) > 1 and index.keys() - target.keys():
                raise shell.Unreadable
            changed.intersection_update(target)
        if op.ordinary_switch or op.verb == "rm":
            # Git can reapply only the working copy, even when an ignored
            # obstruction stops the merge after the autostash was made.
            if auto_stash and any(
                (staged := index.get(name))
                and staged != head.get(name)
                and (op.verb == "pull" or staged != target.get(name))
                and staged != self.file(name, text=name in text)
                for name in changed
            ):
                return (
                    "Autostash from merge.autoStash or branch merge options can discard staged content that differs from the working copy. "
                    "Inspect git diff --cached and git diff separately before merging."
                )
            if protect_ignored:
                return ""
            # Ordinary branch switching protects local edits, with the exception
            # of ignored obstructions. Whether the merge succeeds is uncertain.
            # Even without force, rm can delete the only staged copy
            # when the working file is missing. A timestamp alone is safe.
            if op.verb in ("pull", "rm") and any(
                index.get(name) != head.get(name)
                or self.file(name, text=name in text) != index.get(name)
                for name in changed
            ):
                raise shell.Unreadable
            incoming = changed - index.keys()
            if op.verb in ("merge", "cherry-pick", "switch", "checkout"):
                if self.replaces_ignored(incoming):
                    if op.verb in ("switch", "checkout"):
                        return "Switching branches can replace ignored files. Inspect git clean -ndX first."
                    if op.verb == "cherry-pick":
                        return "A cherry-pick can replace ignored files. Inspect git clean -ndX first."
                    return (
                        "An incoming file can replace an ignored file or a directory of ignored files. "
                        "Inspect git clean -ndX and use git merge --ff-only --no-overwrite-ignore."
                    )
            elif self.ignored(incoming):
                raise shell.Unreadable
            return ""
        # Looking attributes up in another tree visits its directories.
        # Only files whose bytes could change need the target's attributes.
        if changed and op.disk and op.source:
            text |= self.attributes(_input(changed), rev)
        # In a partial clone an object id alone is no proof that the
        # replacement exists locally or that the proposed diff can be read.
        blobs = {
            oid
            for name in changed
            for copy in (index, target, head)
            if (oid := copy.get(name))
        }
        if blobs and self.git(
            "cat-file",
            "--batch-check=%(objecttype)",
            data=repository.lines(sorted(blobs)),
        ) != b"blob\n" * len(blobs):
            raise shell.Unreadable
        obstructing: set[str] = set()
        dirs: list[str] = []
        ignored: set[str] = self.ignored(changed - index.keys()) if op.disk else set()
        if not paths:
            self.committed = set(head.values())
        for name in sorted(changed):
            old, staged, new = head.get(name), index.get(name), target.get(name)
            path = self.root / name
            if path.is_dir() and not path.is_symlink():
                if op.disk and new:
                    dirs.append(name)
                disk = None
            else:
                try:
                    disk = self.file(name, text=name in text) or None
                except NotADirectoryError:
                    blocking = next(
                        parent for parent in path.parents if parent.is_file()
                    )
                    prefix = str(blocking.relative_to(self.root))
                    if op.disk and new and prefix not in index:
                        obstructing.add(prefix)
                    disk = None
            kept = {old, new if op.stage else staged, new if op.disk else disk}
            if staged and staged not in kept and staged not in self.saved():
                self.losses["staged"].append(name)
            if (
                disk
                and disk != staged
                and disk not in kept
                and disk not in self.saved()
            ):
                layer = (
                    "unstaged"
                    if name in index
                    else "ignored"
                    if name in ignored
                    else "untracked"
                )
                self.losses[layer].append(name)
        return self.untracked(obstructing, dirs)

    def attributes(self, names: bytes, rev: str = "") -> set[str]:
        raw = self.git(
            "check-attr",
            *([f"--source={rev}"] if rev else []),
            "-z",
            "--stdin",
            # --all emits only assigned attributes. Five explicit probes
            # would also return five empty answers for every ordinary path.
            "--all",
            data=names,
            top=True,
        )
        attrs = _names(raw)
        if len(attrs) % 3:
            raise shell.Unreadable
        text: set[str] = set()
        for i in range(0, len(attrs), 3):
            name, key, value = attrs[i : i + 3]
            if key not in {"filter", "ident", "working-tree-encoding", "text", "eol"}:
                continue
            if value in ("unspecified", "unset"):
                continue
            if (
                key == "text"
                and value in ("auto", "set")
                or key == "eol"
                and value == "lf"
            ):
                text.add(name)
            else:
                raise shell.Unreadable
        return text

    def advice(self, op: operation.Operation) -> str:
        from harness_core import actor, paths, radar

        ws = radar.canonical_workspace(self.root)
        claims, _ = radar.active_claims(paths.resolve(), ws)
        me = actor.actor_ids(actor.current_actor())
        others = {
            c.path
            for c in claims
            if c.thread_id not in me
            and (not c.checkout or Path(c.checkout) == self.root)
        }
        if not others:
            return ""
        flags, names = operation.split(list(op.paths))
        names.extend(arg for arg in flags if not arg.startswith("-"))
        if not names:
            self.folder = self.root
        extra = (
            []
            if "--update" in flags or "-u" in flags
            else ["--others", "--exclude-standard"]
        )
        dirty = _names(
            self.git(
                "ls-files",
                "--modified",
                "--deleted",
                *extra,
                "--full-name",
                "-z",
                "--",
                *names,
            )
        )
        prefix = (radar.repo_owner(self.root) or self.root).relative_to(ws)
        matches = sorted({n for n in dirty if str(prefix / n) in others})
        if not matches:
            return ""
        return (
            "This may stage another writer's changes. Preview first with "
            + self.command(["add", "--dry-run"], matches)
        )

    def command(self, args: list[str], names: list[str]) -> str:
        # Keep a small runnable sample. Never clip a quoted argument in half.
        words = ["git", "-C", str(self.root), "--literal-pathspecs", *args, "--"]
        shown = 0
        for name in names[:4]:
            if not name.isprintable() or len(shlex.join([*words, name])) > 512:
                break
            words.append(name)
            shown += 1
        if not shown:
            return (
                f"Inspect from the repository root ({len(names)} paths omitted): "
                + shlex.join(["git", *args])
            )
        more = (
            f" # {len(names) - shown} more paths omitted" if shown < len(names) else ""
        )
        return shlex.join(words) + more

    def report(self) -> str:
        lines = [
            "This would discard uncommitted content in a shared checkout. Inspect first."
        ]
        for layer, names in self.losses.items():
            args = {
                "staged": ["diff", "--cached", "--no-ext-diff", "--no-textconv"],
                "unstaged": ["diff", "--no-ext-diff", "--no-textconv"],
                "untracked": ["clean", "-nd"],
                "ignored": ["clean", "-ndX"],
            }[layer]
            lines.append(f"{layer} — {self.command(args, names)}")
        lines.append(
            "Leave this checkout intact. For clean files ask the lead for an isolated T3 worktree. "
            "To undo your own edit, inspect the differences and edit only your lines. "
            "Saving copies does not authorize a discard. To keep both layers, run git diff --cached and git diff "
            "from the root, each with --binary --no-color --no-ext-diff --no-textconv --src-prefix=a/ --dst-prefix=b/ "
            "into separate new files in a private directory outside the checkout. Copy untracked and ignored files separately. Verify the copies."
        )
        return "\n".join(lines)


def _names(raw: bytes) -> list[str]:
    if raw and not raw.endswith(b"\0"):
        raise shell.Unreadable
    return raw.decode().split("\0")[:-1]


def _input(names: set[str]) -> bytes:
    return b"".join(name.encode() + b"\0" for name in sorted(names))


def decide(command: str, folder: Path, until: float) -> Verdict:
    if any(
        key.startswith(
            (
                "GIT_CONFIG",
                "GIT_INDEX",
                "GIT_WORK_TREE",
                "GIT_DIR",
                "GIT_COMMON_DIR",
                "GIT_OBJECT",
                "GIT_ALTERNATE",
                "GIT_NAMESPACE",
                "GIT_CEILING",
                "GIT_PREFIX",
            )
        )
        or key.endswith("_PATHSPECS")
        for key in os.environ
        if key != "GIT_CONFIG_NOSYSTEM"
    ):
        raise shell.Unreadable
    with repository.within(until - time.monotonic()):
        first: tuple[Path, operation.Operation, bytes] | None = None
        for _ in range(2):
            here, args, literal, rest = shell.first_git(command, folder)
            if operation.outside_worktree(args):
                if args[0] == "worktree":
                    return Verdict(
                        "Forced removal can discard another writer's edits. Inspect the target worktree first."
                    )
                return Verdict(STASH)
            fetched = False
            if args[:1] == ["fetch"] and rest and operation.transfer(args):
                at, tail = rest[0]
                here, args, literal, inside = shell.first_git(tail, at)
                if not operation.fast_forward(args):
                    raise shell.Unreadable
                rest = inside + rest[1:]
                fetched = True
            later = (
                UNKNOWN
                if any(operation.possible(text, at) for at, text in rest)
                else ""
            )
            look = Look(here, literal, until)
            if not look.shared():
                return Verdict(CHANGED if first else later)
            # The fetch may change the incoming revision. Check the merge
            # directory as for a pull, never against a stale tracking ref.
            op = operation.parse(["pull"] if fetched else args, look.revision)
            protect_ignored = (
                fetched or op.verb == "merge"
            ) and "--no-overwrite-ignore" in args
            advice = ""
            # --directory can hide the only ignored file alongside an
            # ordinary untracked sibling. An incoming path can hit just it.
            if (
                op.verb == "pull"
                and not protect_ignored
                and look.git(
                    "ls-files",
                    "--others",
                    "--ignored",
                    "--exclude-standard",
                    "-z",
                    top=True,
                )
            ):
                advice = (
                    "Incoming paths are unknown and Git can overwrite ignored files here. "
                    "Fetch separately and inspect the changes. For a fast-forward, "
                    "use git merge --ff-only --no-overwrite-ignore with the fetched ref."
                )
            elif op.verb == "add":
                return Verdict(later or look.advice(op))
            elif op.verb == "clean":
                advice = look.clean(op)
            elif op.verb == "submodule":
                if later or not look.no_submodules():
                    return Verdict(UNKNOWN)
            else:
                advice = look.tracked(op, protect_ignored=protect_ignored)
            if advice:
                if later:
                    advice += " Another Git operation follows. " + later
                return Verdict(advice)
            if not look.losses and op.verb != "submodule":
                return Verdict(CHANGED if first else later)
            snapshot = (here, op, look.facts.digest())
            if first is not None:
                if first != snapshot:
                    return Verdict(CHANGED)
                if op.verb == "submodule":
                    return Verdict()
                message = look.report()
                if time.monotonic() >= until:
                    raise TimeoutError
                return Verdict(refusal=message)
            first = snapshot
    return Verdict(UNKNOWN)
