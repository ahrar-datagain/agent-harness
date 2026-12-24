"""Random days of one item. Whoever closes it always hears of work that was left behind.

Every change carries a mark of its own, so the files alone say what is where. Nothing here
knows how the close finds out. A day that fails is printed as a list of events, and
`Day.live` runs such a list again.
"""

from __future__ import annotations

import json
import os
import random
import re
import shlex
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import colophon_tickets, paths, radar, work, work_scope
from harness_core.errors import HarnessError
from harness_core.leak.repository import git

LINE = "refs/remotes/origin/main"
WRITER = radar.Actor("author", "codex", True)
# The first is the item's. The others belong to it as well, or to somebody else: nobody can tell.
FILES = ("item", "helper", "other")
SLOTS = 7
type Event = tuple[str, ...]
type Slots = dict[tuple[str, str], str]


def text(repo: Path, *args: str, data: str = "", missing: bool = False) -> str:
    return git(repo, *args, data=data.encode(), missing=missing).decode().strip()


def put(content: str, slot: str, mark: str) -> str:
    return re.sub(rf"(?m)^slot {slot}\b.*$", f"slot {slot} {mark}".rstrip(), content)


class Wrong(AssertionError):
    """One of the statements does not hold. `rule` is its name."""

    def __init__(self, rule: str, why: str) -> None:
        super().__init__(f"{rule}: {why}")
        self.rule = rule


class Day:
    def __init__(
        self,
        config: paths.HarnessPaths,
        base: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self.config, self.base, self.capsys = config, base, capsys
        self.root = base / "root"
        self.folders = {"root": self.root}
        self.events: list[Event] = []
        self.marks = 0
        self.wid = ""
        self.closed = False
        # What was there when the item was started: the commits, and how many marks.
        self.starts: list[str] = []
        self.before = 0
        # What was published by then. Once it was opened again, what was then and there.
        self.then: list[str] = []
        # The commit that each close before that was about. Empty where nobody knows it.
        self.ended: list[str] = []
        # Where the harness was told of the item: folder and branch.
        self.known: set[tuple[Path, str]] = set()
        # The last hand-in: where from, its commit where nothing was uncommitted, and what
        # the files had in it.
        self.handed: tuple[Path, str, str] | None = None
        self.offered: Slots = {}
        # The commit of the last hand-in or landing, the one that the last close was
        # given, and what landings made of theirs.
        self.meant = self.given = ""
        self.became: dict[str, str] = {}
        self.opened_again = False
        self.who = WRITER
        self._read: dict[str, Slots] = {}
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "Writer")
        git(self.root, "config", "user.email", "writer@example.org")
        git(self.root, "remote", "add", "origin", str(base / "offline"))
        blank = "".join(f"slot {n}\n-\n-\n-\n" for n in range(SLOTS))
        for name in FILES:
            (self.root / name).write_text(blank)
        git(self.root, "add", "--", *FILES)
        git(self.root, "commit", "-qm", "first")
        git(self.root, "update-ref", LINE, "HEAD")
        self.first = self.head(self.root)

    # What lies where, read from Git and from the files.

    def head(self, folder: Path) -> str:
        return text(folder, "rev-parse", "HEAD")

    def branch(self, folder: Path) -> str:
        return text(folder, "branch", "--show-current")

    @property
    def line(self) -> str:
        return text(self.root, "rev-parse", LINE)

    def branches(self) -> dict[str, str]:
        rows = text(
            self.root,
            "for-each-ref",
            "--format=%(refname:short) %(objectname)",
            "refs/heads",
        ).splitlines()
        return {name: tip for name, tip in map(str.split, rows)}

    def slots(self, *commits: str) -> list[Slots]:
        new = sorted(set(commits) - self._read.keys())
        self._read |= {commit: {} for commit in new}
        if new:
            how = ("grep", "-n", "-E", "^slot [0-9]+ m")
            for row in text(self.root, *how, *new, "--", missing=True).splitlines():
                commit, name, _, held = row.split(":")
                _, slot, mark = held.split()
                self._read[commit][name, slot] = mark
        return [self._read[commit] for commit in commits]

    def lying(self, folder: Path) -> Slots:
        found: Slots = {}
        for name in FILES:
            rows = re.findall(r"(?m)^slot (\d+) (m\d+)$", (folder / name).read_text())
            found |= {(name, slot): mark for slot, mark in rows}
        return found

    def edits(self, folder: Path) -> Slots:
        (committed,) = self.slots(self.head(folder))
        lying = self.lying(folder)
        return {
            at: lying.get(at, "")
            for at in lying.keys() | committed.keys()
            if lying.get(at) != committed.get(at)
        }

    def has(self, target: str, other: str, *files: str) -> bool:
        """Whether the target has each change that the other made since they parted, or each in these files."""
        ways = text(self.root, "merge-base", "--all", target, other, missing=True)
        if other in ways.split():
            return True
        there, own, *bases = self.slots(target, other, *ways.split())
        return bool(bases) and all(
            there.get(at) == own.get(at)
            for base in bases
            for at in own.keys() | base.keys()
            if own.get(at) != base.get(at) and at[0] in (files or FILES)
        )

    # What can happen. Each says whether it was possible.

    def _mark(self) -> str:
        self.marks += 1
        return f"m{self.marks}"

    def _try(self, folder: Path, *args: str) -> bool:
        try:
            git(folder, *args)
        except HarnessError:
            for stop in ("merge", "rebase", "cherry-pick"):
                try:
                    git(folder, stop, "--abort")
                except HarnessError:
                    continue
            return False
        return True

    def _write(self, folder: Path, name: str, slot: str, mark: str) -> None:
        (folder / name).write_text(put((folder / name).read_text(), slot, mark))

    def _tree_with(self, commit: str, name: str, slot: str, mark: str) -> str:
        content = put(
            git(self.root, "cat-file", "blob", f"{commit}:{name}").decode(), slot, mark
        )
        blob = text(self.root, "hash-object", "-w", "--stdin", data=content)
        rows = text(self.root, "ls-tree", commit).splitlines()
        rows = [
            f"100644 blob {blob}\t{name}" if row.endswith("\t" + name) else row
            for row in rows
        ]
        return text(self.root, "mktree", data="\n".join(rows) + "\n")

    def _publish(self, tree: str, *parents: str) -> bool:
        above = [word for parent in parents for word in ("-p", parent)]
        why = f"line {len(self.events)}"
        commit = text(self.root, "commit-tree", f"{tree}^{{tree}}", *above, "-m", why)
        git(self.root, "update-ref", LINE, commit)
        return True

    def folder(self, name: str, branch: str, base: str) -> bool:
        at = self.base / name
        start = LINE if base == "line" else "main"
        if name in self.folders or branch in self.branches():
            return False
        self.folders[name] = at
        return self._try(
            self.root, "worktree", "add", "-q", "-b", branch, str(at), start
        )

    def commit(self, name: str, file: str, slot: str) -> bool:
        self._write(self.folders[name], file, slot, mark := self._mark())
        return self._try(self.folders[name], "commit", "-q", "-m", mark, "--", file)

    def edit(self, name: str, file: str, slot: str) -> bool:
        self._write(self.folders[name], file, slot, self._mark())
        return True

    def undo(self, name: str, file: str, slot: str) -> bool:
        self._write(self.folders[name], file, slot, "")
        return self._try(self.folders[name], "commit", "-q", "-m", "undo", "--", file)

    def amend(self, name: str, file: str, slot: str) -> bool:
        folder = self.folders[name]
        if self.has(self.line, self.head(folder)):
            return False
        self._write(folder, file, slot, mark := self._mark())
        return self._try(folder, "commit", "-q", "--amend", "-m", mark, "--", file)

    def switch(self, name: str, branch: str) -> bool:
        how = [branch] if branch in self.branches() else ["-c", branch]
        return self._try(self.folders[name], "switch", "-q", "--no-guess", *how)

    def detach(self, name: str) -> bool:
        return self._try(self.folders[name], "switch", "-q", "--detach")

    def publish(self, name: str, how: str) -> bool:
        tip, line = self.head(self.folders[name]), self.line
        if text(self.root, "merge-base", line, tip, missing=True) in ("", tip):
            return False
        if how == "push":
            if text(self.root, "merge-base", line, tip) != line:
                return False
            git(self.root, "update-ref", LINE, tip)
            return True
        ways = ["merge-tree", "--write-tree", "-X", "theirs"]
        if how == "last commit":
            ways.append(f"--merge-base={tip}^")
        tree = text(self.root, *ways, line, tip).splitlines()[0]
        if how == "squash with a peer's":
            tree = self._tree_with(tree, "item", str(SLOTS - 1), self._mark())
        return self._publish(tree, line, *([tip] if how == "merge" else []))

    def peer(self, file: str, slot: str) -> bool:
        line = self.line
        return self._publish(self._tree_with(line, file, slot, self._mark()), line)

    def revert(self, file: str, slot: str) -> bool:
        line = self.line
        if (file, slot) not in self.slots(line)[0]:
            return False
        return self._publish(self._tree_with(line, file, slot, ""), line)

    def rewrite(self, how: str) -> bool:
        """The line gets another history, with the same files as it has now."""
        return self._publish(
            self.line, *([self.first] if how == "from the first" else [])
        )

    def pull(self, name: str) -> bool:
        return self._try(
            self.folders[name], "merge", "-q", "--no-edit", "-X", "theirs", LINE
        )

    def rebase(self, name: str) -> bool:
        return self._try(self.folders[name], "rebase", "-q", "-X", "theirs", LINE)

    def reset(self, name: str) -> bool:
        return self._try(self.folders[name], "reset", "-q", "--hard", LINE)

    def drop(self, name: str) -> bool:
        branch = self.branch(folder := self.folders.pop(name))
        git(self.root, "worktree", "remove", "--force", str(folder))
        return not branch or self._try(self.root, "branch", "-D", branch)

    # What the item's people do with the harness.

    def start(self, name: str) -> bool:
        if self.wid:
            return False
        self._begin(folder := self.folders[name])
        self.starts = [self.head(folder), self.head(self.root)]
        self.before, self.then = self.marks, [self.line]
        return True

    def _begin(self, folder: Path) -> None:
        self.wid = work.start_work(
            self.config,
            folder,
            self.who,
            title="a day",
            ticket_key="DAY-1",
            raw_files=["item"],
            offline=True,
        )["item"]["id"]
        self.known.add((folder, self.branch(folder)))
        if self.closed:
            # What was said of it before is of a time that is over.
            self.ended.append(self.judged())
            self.closed, self.handed = False, None
            self.meant = self.given = ""
            self.then = [self.head(folder), self.head(self.root)]
            # Nobody wrote down where 6731eaba started it. Then the line says nothing either.
            self.then += [self.line] if self.starts else []
            self.opened_again = True

    def again(self, name: str, by: str = "") -> bool:
        """Somebody goes on with it, and opens it again where it is closed."""
        if not self.wid:
            return False
        columns, then = "scope_json, landed_on_json, landed_sha", self.then
        with work.open_db(self.config, self.root) as db:
            scope, *kept = db.execute(f"SELECT {columns} FROM work_items").fetchone()
        self._begin(self.folders[name])
        if by == "6731eaba":
            # It added this folder, left all the rest, and did not say what it opened.
            self.then = then
            with work.open_db(self.config, self.root, write=True) as db:
                (now,) = db.execute("SELECT scope_json FROM work_items").fetchone()
                scope = work_scope.extend(scope, work_scope.decode(now))
                db.execute(
                    f"UPDATE work_items SET ({columns}) = (?, ?, ?)", (scope, *kept)
                )
                db.execute(
                    "UPDATE work_events SET meta_json=json_remove(meta_json, '$.opened_again')"
                )
                db.execute(
                    "UPDATE work_events SET meta_json=json_remove(meta_json, '$.lines', '$.heads')"
                    " WHERE id=(SELECT max(id) FROM work_events WHERE kind='start')"
                )
        return True

    def both(self, name: str) -> bool:
        """Two agents. One closes it once more, the other one starts it while that is judged."""
        if not self.closed:
            return False
        decide, asked = work.evaluate_completion_decision, list[int]()

        def meanwhile(*args: Any, **kwargs: Any) -> dict[str, Any]:
            decision = decide(*args, **kwargs)
            asked.append(1)
            if len(asked) == 2:
                self.who = radar.Actor("another", "codex", True)
                self._begin(self.folders[name])
            return decision

        with patch.object(work, "evaluate_completion_decision", meanwhile):
            code, said = self.run(
                f"harness work done {self.wid} --workspace {self.root}"
            )
        if not self.closed and not code:
            raise Wrong("the last word counts", f"closed under who opened it\n{said}")
        os.environ["T3CODE_THREAD_ID"] = self.who.thread_id
        return True

    def verify(self, name: str) -> bool:
        folder = self.folders[name]
        if not self.wid or self.closed:
            return False
        work.verify_work(
            self.config, folder, self.who, work_id=self.wid, run_tests=False
        )
        self.known.add((folder, self.branch(folder)))
        return True

    def forget(self) -> bool:
        """Until now it was 6731eaba. That one wrote down no commits for the item.

        Of its last landing it kept a row that does not name the item.
        """
        if not self.wid:
            return False
        with work.open_db(self.config, self.root, write=True) as db:
            (scope,) = db.execute("SELECT scope_json FROM work_items").fetchone()
            scope = work_scope.without_commits(scope)
            db.execute("UPDATE work_items SET scope_json=?", (scope,))
            db.execute("UPDATE work_events SET meta_json='{}'")
        with radar.open_db(self.config, self.root, write=True) as db:
            db.execute("DROP TABLE IF EXISTS landed")
        self.starts, self.handed, self.became = [], None, {}
        self.then, self.meant, self.given = [], "", ""
        self.ended = ["" for _ in self.ended]
        return True

    def submit(self, name: str) -> bool:
        if not self.wid or self.closed:
            return False
        at = self.folders[name]
        self._hand_in(f"harness work submit {self.wid} --no-comment --workspace {at}")
        return True

    def landing(self, name: str) -> bool:
        """The branch of a folder is landed for the item, and mostly not published yet."""
        branch = self.branch(folder := self.folders[name])
        if not self.wid or self.closed or name == "root" or not branch:
            return False
        tip = self.head(folder)
        code, said = self.run(
            f"harness land {branch} --apply --work {self.wid} --workspace {self.root}"
        )
        done = re.match(r"(ALREADY )?APPLIED, .*: commit ([0-9a-f]{40}) ", said)
        if not folder.exists():
            del self.folders[name]
        if not done or (code and done[1]):
            return bool(done)
        self.became[tip] = done[2]
        if not done[1]:
            self.meant = done[2]
            self.handed = folder, branch, done[2]
            self.offered = self.slots(done[2])[0]
            self.known.add((folder, branch))
        if not code:
            # It was on the line already, so this command closed the item too.
            self._closed(self.root, said, done[2])
            self.closed, self.given = True, done[2]
        return True

    def shut(self, name: str, which: str = "") -> bool:
        """Close it where nothing holds it, by a commit or as it is, and the day goes on."""
        at = self.folders[name]
        if not self.wid or self.closed:
            return False
        named = self.line if which == "line" else ""
        way = f"land {self.wid} --sha {named}" if named else f"done {self.wid}"
        code, said = self.run(f"harness work {way} --workspace {at}")
        if not code:
            self._closed(at, said, named)
        self.closed, self.given = not code, "" if code else named
        return self.closed

    def done(self, name: str) -> bool:
        at = self.folders[name]
        return self._close(f"harness work done {self.wid} --workspace {at}")

    def land(self, name: str, which: str) -> bool:
        """Close it by a commit that somebody names."""
        named = {"line": self.line, "first": self.first}
        named |= {"start": self.starts[0]} if self.starts else {}
        named |= {n: self.head(at) for n, at in self.folders.items()}
        if which not in named:
            return False
        way = f"harness work land {self.wid} --sha {named[which]}"
        return self._close(f"{way} --workspace {self.folders[name]}")

    def run(self, command: str) -> tuple[int, str]:
        """Run it as it is printed. It can begin with a switch in Git."""
        *before, last = (shlex.split(part) for part in command.split(" && "))
        for words in before:
            if not self._try(self.root, *words[1:]):
                return 1, f"Git refuses: {command}"
        self.capsys.readouterr()
        code = harness_cli.main(last[1:])
        return code, self.capsys.readouterr().out

    # What has to hold.

    def places(self, here: Path) -> tuple[list[Path], set[str]]:
        """Where the harness knows that the item was worked on: the folders, and the commits.

        That is this folder, and every folder and branch in which it was told of the item,
        as they are now, and what was handed in.
        """
        told = {here, *(folder for folder, _ in self.known)}
        folders = [folder for folder in self.folders.values() if folder in told]
        tips = self.branches()
        commits = {self.head(folder) for folder in folders}
        commits |= {tips[branch] for _, branch in self.known if branch in tips}
        commits |= {self.handed[2]} - {""} if self.handed else set[str]()
        return folders, commits

    def left(self, here: Path) -> dict[tuple[str, str], set[str]]:
        """Each mark that never was on the line, with its file, and the places that have it.

        A place is the start of a commit's ID, or a folder where it is in no commit.
        """
        folders, commits = self.places(here)
        history = text(self.root, "rev-list", LINE).split()
        there = {mark for one in self.slots(*history) for mark in one.values()}
        found: dict[tuple[str, str], set[str]] = {}
        for commit, held in zip(commits, self.slots(*commits), strict=True):
            for (file, _), mark in held.items():
                if mark not in there:
                    found.setdefault((mark, file), set()).add(commit[:12])
        for folder in folders:
            for (file, _), mark in self.edits(folder).items():
                # In the shared folder somebody else's open file is an ordinary day.
                if (
                    mark
                    and mark not in there
                    and (file == "item" or folder != self.root)
                ):
                    found.setdefault((mark, file), set()).add(repr(str(folder)))
        return found

    def _names(self, line: str, at: str) -> bool:
        return at in line and (at[0] != "'" or "ncommitted" in line)

    def published(self) -> bool:
        """Whether nothing is uncommitted, and the line has every change of every place."""
        tips = self.branches()
        commits = {self.head(folder) for folder in self.folders.values()}
        commits |= {tips[branch] for _, branch in self.known if branch in tips}
        commits |= {self.handed[2]} - {""} if self.handed else set[str]()
        return not any(map(self.edits, self.folders.values())) and all(
            self.has(self.line, commit) for commit in sorted(commits)
        )

    def holds_it(self, here: Path) -> bool:
        """Whether the line lacks anything of the item's own file, or of what was handed in."""
        folders, commits = self.places(here)
        handed = self.handed[2] if self.handed else ""
        return (
            any(at[0] == "item" for folder in folders for at in self.edits(folder))
            or any(not self.has(self.line, commit, "item") for commit in commits)
            or (bool(handed) and not self.has(self.line, handed))
        )

    def _own(self, held: Slots) -> Slots:
        return {at: mark for at, mark in held.items() if at[0] == "item"}

    def _untouched(self, commit: str, by: Sequence[str] = ()) -> bool:
        """Whether this commit has the item's file as it was when the item was started, or as `by` has it."""
        there = by or [*self.starts, *self.then]
        own, *before = map(self._own, self.slots(commit, *there))
        return own in before or any(self.has(start, commit) for start in there)

    def judged(self) -> str:
        """The commit that the last close was about. Empty where it is in none."""
        with work.open_db(self.config, self.root) as db:
            (wrote,) = db.execute(
                "SELECT meta_json FROM work_events WHERE kind='land' ORDER BY id DESC"
            ).fetchone()
        basis = json.loads(wrote).get("basis", {})
        return basis.get("commits", {}).get("root", "")

    def _closed(self, here: Path, said: str, named: str) -> None:
        if "[CLOSED-UNVERIFIED]" in said:
            return
        # The same command again means the commit that the close before it was given.
        named = named or self.given
        lies = "" if self.edits(here) else self.head(here)
        meant = named or self.meant or lies
        if (judged := self.judged()) not in (meant, self.became.get(meant)):
            raise Wrong("the last word counts", f"{judged} for {meant}\n{said}")
        # A fix from before the ticket is one of this round. What closed an earlier one is not.
        ended = self.ended if all(self.ended) else ()
        old = self.opened_again and judged and self._untouched(judged, ended)
        if old and self.certified(said):
            line, there = self.slots(self.line, judged)
            for at, mark in self._own(line).items():
                if there.get(at) != mark and int(mark[1:]) > self.before:
                    why = f"{mark} is on the line and not in {judged}\n{said}"
                    raise Wrong("never a false certificate", why)
        left = self.left(here)
        for (mark, file), names in left.items():
            if not any(
                self._names(line, at) for line in said.splitlines() for at in names
            ):
                raise Wrong(
                    "never silent", f"{mark} in {file} is only in {names}\n{said}"
                )
        held = self.slots(named)[0] if named else None
        if self.handed and self.handed[2] and self.certified(said):
            # Whoever hands something in says that it is the item's, whenever it was made.
            # Known: what was made before the start, where the line has other words since.
            by, offer = named or self.line, self.handed[2]
            past = self.slots(*text(self.root, "rev-list", by).split())
            got = {mark for one in past for mark in one.values()}
            base = text(self.root, "merge-base", by, offer, missing=True)
            now, was, own = self.slots(by, base or by, offer)
            for at, mark in self._own(own).items():
                if mark not in got and now.get(at) == was.get(at):
                    why = f"{mark} was handed in and is not published\n{said}"
                    raise Wrong("never a false certificate", why)
        if self.handed and (self.handed[2] or held == self.offered):
            # A commit of exactly what lay there at the hand-in is what was handed in.
            return
        own = {mark for mark, file in left if file == "item"}
        tips, there = self.branches(), self.folders.values()
        gone = {
            b or f for f, b in self.known if (b not in tips if b else f not in there)
        }
        if held is not None:
            # Which work is meant was said twice, and the last time without a commit.
            other = self.handed and self._own(held) != self._own(self.offered)
            gone = {"the last hand-in"} if other else set[str]()
        if (lost := own or gone) and self.certified(said):
            raise Wrong("never a false certificate", f"{lost} is not in it\n{said}")
        since = {mark for mark in own if int(mark[1:]) > self.before}
        if since and (not named or self._untouched(named)):
            raise Wrong(
                "the item's own work holds it", f"{since} is not published\n{said}"
            )

    def certified(self, said: str) -> bool:
        """Whether nothing took the certificate, except what this test does not supply."""
        given = "no_machine_proof|evaluation_missing|evaluation_family_unknown|judged_as_handed_in"
        given += (
            "|contracts_not_looked_for"  # There is no ticket program on these days.
        )
        return not re.search(rf"(?m)^  - (?!{given})", said)

    def _where(self, command: str) -> Path:
        return Path(re.findall(r"--workspace[= ](\S+)", command)[-1])

    def _hand_in(self, command: str, seen: tuple[str, ...] = ()) -> None:
        folder = self._where(command)
        code, said = self.run(command)
        same = self.handed and self.handed[:2] == (folder, self.branch(folder))
        if code:
            if said in seen:
                raise Wrong("what is printed works", f"the same refusal again\n{said}")
            folders, commits = self.places(folder)
            # Its own folder and branch can replace what was handed in from there.
            commits -= {self.handed[2]} if self.handed and same else set[str]()
            if all(
                self.has(self.head(folder), commit) for commit in commits
            ) and not any(
                file == "item"
                for at in folders
                if at != folder
                for file, _ in self.edits(at)
            ):
                raise Wrong("no false stop", f"it has all there is\n{said}")
            ways = re.findall(r"`((?:git [^`]*&& )?harness work submit [^`]*)`", said)
            for way in ways[:1]:
                self._hand_in(way, (*seen, said))
            return
        new, old = self.head(folder), self.handed[2] if self.handed else ""
        if old and not same and not self.has(new, old):
            raise Wrong("a hand-in loses nothing", f"{old} is not in {new}\n{said}")
        left = self.left(folder)
        mine = {new[:12], repr(str(folder))}
        own = {
            mark
            for (mark, file), names in left.items()
            if file == "item" and names & mine
        }
        others = {
            mark
            for mark, file in left
            if file == "item" and int(mark[1:]) > self.before
        }
        if others and not own:
            raise Wrong("a hand-in loses nothing", f"{others} is elsewhere\n{said}")
        # With any open file in the folder, what was handed in is in no commit.
        self.meant = "" if self.edits(folder) else new
        self.handed = folder, self.branch(folder), self.meant
        self.offered = self.lying(folder)
        self.known.add(self.handed[:2])

    def _close(self, command: str) -> bool:
        """Close it and check the answer, twice, and put everything back as it was."""
        if not self.wid:
            return False
        state = self.config.state
        kept = {at: at.read_bytes() for at in state.rglob("*") if at.is_file()}
        line, heads = self.line, {at: self.head(at) for at in self.folders.values()}
        given = self.given
        for _ in "first", "again":
            self._ask(command)
        self.given = given
        git(self.root, "update-ref", LINE, line)
        for folder, head in heads.items():
            if self.head(folder) != head:
                git(folder, "reset", "-q", head)
        for at in state.rglob("*"):
            if at.is_file() and at not in kept:
                at.unlink()
        for at, content in kept.items():
            at.write_bytes(content)
        return True

    def _ask(self, command: str, seen: tuple[str, ...] = ()) -> None:
        words = shlex.split(command)
        here = self._where(command)
        named = words[words.index("--sha") + 1] if "--sha" in words else ""
        code, said = self.run(command)
        if not code:
            self._closed(here, said, named)
            self.given = named or self.given
            return None
        if not (named or self.given or self.holds_it(here)):
            raise Wrong("no false stop", f"nothing of the item is left\n{said}")
        if said in seen or len(seen) > 5:
            raise Wrong("what is printed works", f"the same refusal again\n{said}")
        printed = re.findall(r"`(harness work (?:done|land) [^`]*)`", said)
        ways = [way for way in printed if "--unverified-close" not in way]
        # Do first what the text asks for: commit what is open, or publish what it names.
        open_ = [
            at
            for at in self.folders.values()
            if repr(str(at)) in said and self.edits(at)
        ]
        for folder in open_ if not ways else ():
            self._try(folder, "commit", "-qam", "what was open")
        way = (ways or ([command] if open_ else printed) or [command])[0]
        about = re.findall(r"\b[0-9a-f]{40}\b", way) or re.findall(
            r"\b[0-9a-f]{40}\b", said
        )
        if (
            re.search("publish|push", said)
            and about
            and not self.has(self.line, about[0])
        ):
            how = (
                "merge-tree",
                "--write-tree",
                "--allow-unrelated-histories",
                "-X",
                "theirs",
            )
            tree = text(self.root, *how, self.line, about[0]).splitlines()[0]
            self._publish(tree, self.line, about[0])
        way = way.replace("<commit>", self.line).replace("...", "given-up")
        return self._ask(way, (*seen, said))

    def live(self, events: Iterable[Event]) -> None:
        for event in events:
            how, *args = event
            if (
                how != "folder"
                and args
                and args[0] in NAMES
                and args[0] not in self.folders
            ):
                continue
            self.events.append(event)
            if not getattr(self, how)(*args):
                self.events.pop()


NAMES = ("root", "one", "two")


def something(rng: random.Random, day: Day) -> Event:
    """One of the things that can happen next, some more often than others."""
    name = rng.choice([*day.folders])
    file, slot = rng.choices(FILES, (5, 3, 1))[0], str(rng.randrange(SLOTS - 1))
    branch = rng.choice(("b1", "b2", "b3"))
    chances: dict[Event, float] = {
        ("commit", name, file, slot): 6,
        ("edit", name, file, slot): 1.5,
        ("undo", name, file, slot): 0.5,
        ("amend", name, file, slot): 0.7,
        ("folder", rng.choice(NAMES[1:]), branch, rng.choice(("line", "main"))): 3,
        ("switch", name, branch): 1.2,
        ("detach", name): 0.3,
        (
            "publish",
            name,
            rng.choice(
                ("push", "merge", "squash", "squash with a peer's", "last commit")
            ),
        ): 3,
        ("peer", file, slot): 1,
        ("revert", file, slot): 0.5,
        ("rewrite", rng.choice(("from the first", "from nothing"))): 0.15,
        ("pull", name): 1.5,
        ("rebase", name): 0.5,
        ("reset", name): 0.7,
        ("drop", rng.choice(NAMES[1:])): 0.5,
        ("start", name): 5,
        ("verify", name): 2.5,
        ("forget",): 0.2,
        ("submit", name): 1.5,
        ("landing", name): 0.4,
        ("shut", name): 0.4,
        ("shut", name, "line"): 0.3,
        ("both", name): 0.2,
        ("again", name): 0.4,
        ("again", name, "6731eaba"): 0.2,
    }
    return rng.choices([*chances], [*chances.values()])[0]


def a_day(day: Day, seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(rng.randint(8, 22)):
        day.live([something(rng, day)])
    if not day.wid:
        day.live([("start", "root")])
    day.live([("done", name) for name in day.folders] if day.published() else [])
    day.live([("done", rng.choice([*day.folders]))])
    day.live(
        [
            (
                "land",
                rng.choice([*day.folders]),
                rng.choice(("line", "first", "start", *NAMES)),
            )
        ]
    )


@pytest.fixture
def day(
    isolated_agent_environment: None,
    compared_once: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Day:
    def offline(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        return colophon_tickets.ColophonStatus(False, False, False, reason="offline")

    monkeypatch.setattr(colophon_tickets, "whoami", offline)
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    return Day(paths.resolve(), tmp_path, capsys)


# Days that went wrong once, by the finding of the review that named them.
WENT_WRONG: dict[str, list[Event]] = {
    "work from before the start": [
        ("folder", "one", "b1", "line"),
        ("commit", "one", "item", "0"),
        ("start", "one"),
        ("commit", "one", "helper", "1"),
        ("done", "one"),
        ("peer", "other", "2"),
        ("pull", "root"),
        ("done", "root"),
    ],
    "a hand-in from the wrong folder over an earlier one": [
        ("start", "root"),
        ("folder", "one", "b1", "line"),
        ("commit", "one", "item", "1"),
        ("submit", "one"),
        ("peer", "item", "5"),
        ("pull", "root"),
        ("submit", "root"),
    ],
    "a hand-in from the wrong folder": [
        ("start", "root"),
        ("folder", "one", "b1", "line"),
        ("commit", "one", "item", "1"),
        ("verify", "one"),
        ("peer", "item", "5"),
        ("pull", "root"),
        ("submit", "root"),
    ],
    "a hand-in from another branch of the same folder": [
        ("start", "root"),
        ("switch", "root", "b1"),
        ("commit", "root", "item", "1"),
        ("submit", "root"),
        ("switch", "root", "main"),
        ("switch", "root", "b2"),
        ("commit", "root", "item", "2"),
        ("submit", "root"),
    ],
    "a helper that was not pushed": [
        ("folder", "one", "b1", "line"),
        ("start", "one"),
        ("commit", "one", "item", "1"),
        ("publish", "one", "merge"),
        ("commit", "one", "helper", "2"),
        ("done", "one"),
    ],
    "a start that was not pushed": [
        ("commit", "root", "item", "1"),
        ("start", "root"),
        ("folder", "one", "b1", "main"),
        ("verify", "one"),
        ("reset", "root"),
        ("peer", "other", "1"),
        ("pull", "root"),
        ("done", "root"),
    ],
    "the printed command closed the start": [
        ("start", "root"),
        ("folder", "one", "b1", "main"),
        ("verify", "one"),
        ("edit", "one", "item", "1"),
        ("done", "root"),
    ],
    "named over a later hand-in without a commit": [
        ("start", "root"),
        ("commit", "root", "item", "1"),
        ("submit", "root"),
        ("publish", "root", "push"),
        ("edit", "root", "item", "2"),
        ("submit", "root"),
        ("land", "root", "line"),
    ],
    "named where no start was written down": [
        ("start", "root"),
        ("forget",),
        ("folder", "one", "b1", "main"),
        ("commit", "one", "item", "1"),
        ("verify", "one"),
        ("land", "root", "line"),
    ],
    "a branch that is gone": [
        ("folder", "one", "b1", "main"),
        ("start", "one"),
        ("commit", "one", "item", "1"),
        ("drop", "one"),
        ("done", "root"),
    ],
    "named twice after a hand-in without a commit": [
        ("start", "root"),
        ("commit", "root", "item", "1"),
        ("publish", "root", "push"),
        ("edit", "root", "item", "2"),
        ("submit", "root"),
        ("reset", "root"),
        ("land", "root", "line"),
    ],
    "closed by a commit of exactly what was handed in": [
        ("folder", "one", "b1", "main"),
        ("start", "one"),
        ("edit", "one", "item", "1"),
        ("edit", "root", "item", "2"),
        ("submit", "root"),
        ("done", "root"),
    ],
    "closed again after more work": [
        ("start", "root"),
        ("shut", "root"),
        ("commit", "root", "item", "1"),
        ("done", "root"),
    ],
    "a second round, closed by the first one's hand-in": [
        ("start", "root"),
        ("commit", "root", "item", "1"),
        ("submit", "root"),
        ("publish", "root", "push"),
        ("shut", "root"),
        ("again", "root"),
        ("commit", "root", "item", "2"),
        ("publish", "root", "push"),
        ("done", "root"),
    ],
    "a second round after a landing, opened while somebody closed the first one": [
        ("start", "root"),
        ("folder", "one", "b1", "line"),
        ("commit", "one", "item", "1"),
        ("landing", "one"),
        ("publish", "root", "push"),
        ("shut", "root"),
        ("both", "root"),
        ("commit", "root", "item", "2"),
        ("publish", "root", "push"),
        ("done", "root"),
    ],
    "a second round that is only on the line": [
        ("start", "root"),
        ("commit", "root", "item", "1"),
        ("submit", "root"),
        ("publish", "root", "push"),
        ("shut", "root"),
        ("again", "root"),
        ("peer", "item", "2"),
        ("done", "root"),
    ],
    "closed by a later commit, then by the hand-in before it": [
        ("start", "root"),
        ("commit", "root", "item", "1"),
        ("submit", "root"),
        ("commit", "root", "helper", "2"),
        ("publish", "root", "push"),
        ("shut", "root", "line"),
        ("peer", "other", "3"),
        ("done", "root"),
    ],
    "handed in and landed by 6731eaba": [
        ("start", "root"),
        ("folder", "one", "b1", "line"),
        ("commit", "one", "item", "1"),
        ("submit", "one"),
        ("landing", "one"),
        ("forget",),
        ("publish", "root", "push"),
        ("done", "root"),
    ],
    "opened again by 6731eaba after a hand-in and a landing": [
        ("start", "root"),
        ("folder", "one", "b1", "line"),
        ("commit", "one", "item", "1"),
        ("submit", "one"),
        ("landing", "one"),
        ("publish", "root", "push"),
        ("done", "root"),
        ("shut", "root"),
        ("again", "root", "6731eaba"),
        ("commit", "root", "item", "2"),
        ("publish", "root", "push"),
        ("done", "root"),
    ],
    "handed in from before the start, and never published": [
        ("commit", "root", "item", "1"),
        ("start", "root"),
        ("submit", "root"),
        ("peer", "other", "2"),
        ("land", "root", "line"),
        ("done", "root"),
    ],
    "named after a squash": [
        ("start", "root"),
        ("switch", "root", "b1"),
        ("commit", "root", "item", "1"),
        ("publish", "root", "squash with a peer's"),
        ("land", "root", "root"),
    ],
}


# A minute of computing time is what everybody waits for with each change of the rule. These
# are much like another day and only run by hand, with every other day and as many random
# ones as asked for: CLOSE_WALKS="0 1000" pytest tests/test_close_walks.py
BY_HAND = os.environ.get("CLOSE_WALKS", "")
MUCH_LIKE_ANOTHER = {
    "a hand-in from the wrong folder",
    "a hand-in from another branch of the same folder",
    "named over a later hand-in without a commit",
    "a branch that is gone",
    "a second round that is only on the line",
    "closed by a later commit, then by the hand-in before it",
    "handed in and landed by 6731eaba",
    "opened again by 6731eaba after a hand-in and a landing",
    "named after a squash",
    "the same, closed by the commit that is",
    "the same, handed in before",
    "handed in beside somebody's open file, closed by its commit",
    "somebody's open file in the shared folder",
    "squashed, closed from the branch",
    "squashed, closed from the line",
    "two people, one of them not pushed",
    "two people, both pushed",
    "two people, closed where both are",
}


def days(all_: Iterable[str]) -> list[str]:
    return [name for name in all_ if BY_HAND or name not in MUCH_LIKE_ANOTHER]


@pytest.mark.parametrize("name", days(WENT_WRONG))
def test_a_day_that_went_wrong(day: Day, name: str) -> None:
    day.live(WENT_WRONG[name])


# What a day looks like for the people of an item: what they do, how it is closed, which
# files the close names as left outside, and whether the certificate stays. None: refused.
ALL_PUSHED: list[Event] = [
    ("start", "root"),
    ("commit", "root", "item", "1"),
    ("publish", "root", "push"),
]
SQUASHED: list[Event] = [
    ("start", "root"),
    ("switch", "root", "b1"),
    ("commit", "root", "item", "1"),
    ("verify", "root"),
    ("publish", "root", "squash"),
    ("peer", "other", "2"),
]
STACKED: list[Event] = [
    ("switch", "root", "b1"),
    ("commit", "root", "helper", "0"),
    ("start", "root"),
    ("commit", "root", "item", "1"),
    ("publish", "root", "last commit"),
]
TWO_FOLDERS: list[Event] = [
    ("start", "root"),
    ("folder", "one", "b1", "line"),
    ("commit", "one", "item", "1"),
    ("verify", "one"),
    ("folder", "two", "b2", "line"),
    ("commit", "two", "item", "2"),
    ("verify", "two"),
    ("publish", "one", "merge"),
]
ORDINARY: dict[str, tuple[list[Event], Event, list[str] | None, bool]] = {
    "one person, all pushed": (ALL_PUSHED, ("done", "root"), [], True),
    "one other file is not pushed": (
        [*ALL_PUSHED, ("commit", "root", "helper", "2")],
        ("done", "root"),
        ["helper"],
        False,
    ),
    "the same, closed by the commit that is": (
        [*ALL_PUSHED, ("commit", "root", "helper", "2")],
        ("land", "root", "line"),
        ["helper"],
        True,
    ),
    "the same, handed in before": (
        [*ALL_PUSHED, ("submit", "root"), ("commit", "root", "helper", "2")],
        ("done", "root"),
        ["helper"],
        True,
    ),
    "handed in beside somebody's open file, closed by its commit": (
        [*ALL_PUSHED, ("edit", "root", "helper", "2"), ("submit", "root")],
        ("land", "root", "line"),
        [],
        True,
    ),
    "somebody's open file in the shared folder": (
        [*ALL_PUSHED, ("edit", "root", "helper", "2")],
        ("done", "root"),
        [],
        True,
    ),
    "somebody's open file in a folder of the item": (
        [
            ("folder", "one", "b1", "line"),
            ("start", "one"),
            ("commit", "one", "item", "1"),
            ("publish", "one", "push"),
            ("edit", "one", "helper", "2"),
        ],
        ("done", "one"),
        ["helper"],
        False,
    ),
    "one other file in another folder is not pushed": (
        [
            ("start", "root"),
            ("folder", "one", "b1", "line"),
            ("commit", "one", "item", "1"),
            ("publish", "one", "push"),
            ("commit", "one", "helper", "2"),
            ("verify", "one"),
        ],
        ("done", "root"),
        ["helper"],
        False,
    ),
    "squashed, closed from the branch": (SQUASHED, ("done", "root"), [], True),
    "squashed, closed from the line": (
        [*SQUASHED, ("switch", "root", "main"), ("pull", "root")],
        ("done", "root"),
        [],
        True,
    ),
    "the fix first, then the ticket again, and a peer goes on": (
        [
            *ALL_PUSHED,
            ("shut", "root"),
            ("commit", "root", "item", "2"),
            ("publish", "root", "push"),
            ("again", "root"),
            ("peer", "item", "3"),
        ],
        ("done", "root"),
        [],
        True,
    ),
    # The hand-in is a commit of its own, and nobody publishes that: it only has the line.
    "squashed, the line merged into the branch, closed by the line": (
        [*SQUASHED, ("pull", "root"), ("submit", "root")],
        ("land", "root", "line"),
        [],
        True,
    ),
    "published before the start, closed in a folder that is behind": (
        [
            ("folder", "one", "b1", "line"),
            ("commit", "one", "item", "1"),
            ("publish", "one", "push"),
            ("start", "root"),
            ("verify", "one"),
        ],
        ("done", "root"),
        [],
        False,
    ),
    "a stacked branch, its base not pushed": (
        STACKED,
        ("done", "root"),
        ["helper"],
        False,
    ),
    "two people, one of them not pushed": (TWO_FOLDERS, ("done", "one"), None, False),
    "two people, both pushed": (
        [*TWO_FOLDERS, ("publish", "two", "merge")],
        ("done", "one"),
        [],
        False,
    ),
    "two people, closed where both are": (
        [*TWO_FOLDERS, ("publish", "two", "merge"), ("pull", "root")],
        ("done", "root"),
        [],
        True,
    ),
}


@pytest.mark.parametrize("name", days(ORDINARY))
def test_an_ordinary_day(day: Day, name: str) -> None:
    events, (how, at, *which), outside, certified = ORDINARY[name]
    day.live(events)
    assert day.events == events
    named = f" --sha {day.line}" if which else ""
    code, said = day.run(
        f"harness work {how} {day.wid}{named} --workspace {day.folders[at]}"
    )
    if outside is None:
        assert code == 3 and "parity_item_unpublished" in said, said
        return
    lines = [row for row in said.splitlines() if "parity_work_elsewhere" in row]
    assert code == 0 and len(lines) == len(outside), said
    assert all(f"'{file}'" in row for file, row in zip(outside, lines, strict=True))
    assert day.certified(said) is certified, said


@pytest.mark.parametrize("seed", range(*map(int, (BY_HAND or "1 2").split())))
def test_a_random_day(day: Day, seed: int) -> None:
    try:
        a_day(day, seed)
    except Wrong as wrong:
        raise AssertionError(f"{wrong}\n{day.events}") from None
