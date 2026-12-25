"""On how many of the collected days does `harness radar who --commit` lead to whoever made a commit?

    uv run python tests/check_who_has.py [-v]

On 711 collected days a close was refused because of commits that are not the item's own.
They come down to the kinds of commits below. Each kind is made once here, the list is asked
for it, and that answer counts for all its days. On 24 December 2026 it was 613 of 711. On
seven nobody can say which commit was handed in. On the others somebody had deleted the
branch, and nobody had handed the commit in or landed it. So no trace was left that a list
could show.

A kind says who made the commit, where their branch is now, what was handed in, and what was
landed. With `-v` each list is printed as well.
"""

import itertools
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, Final

ROOT: Final = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(path) for path in sorted((ROOT / "packages").glob("*/src"))]

import harness_cli  # noqa: E402
from harness_core import paths, radar, who_has, work  # noqa: E402
from harness_core.leak.repository import git  # noqa: E402

LINE: Final = "refs/remotes/origin/main"
ACTOR: Final = radar.Actor("author", "codex", True)


class Day:
    """EX-1 or somebody else makes a commit, and EX-2 goes on from there."""

    def __init__(self, config: paths.HarnessPaths, at: Path) -> None:
        self.config, self.at, self.root = config, at, at / "repo"
        # Each step has a time of its own, and the last one comes before now.
        self.clock: Iterator[int] = itertools.count(int(time.time()) - 3600, 5)
        self.root.mkdir(parents=True)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "Writer")
        git(self.root, "config", "user.email", "writer@example.org")
        git(self.root, "remote", "add", "origin", str(at / "offline"))
        self.publish(self.commit(self.root, "item", "at first"))

    def git(self, folder: Path, *words: str) -> str:
        when = f"@{next(self.clock)} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        return os.fsdecode(git(folder, *words, env=env)).strip()

    def head(self, folder: Path) -> str:
        return self.git(folder, "rev-parse", "HEAD")

    def publish(self, commit: str) -> None:
        self.git(self.root, "update-ref", LINE, commit)

    def commit(self, folder: Path, name: str, text: str = "") -> str:
        """Each has a file of its own, so nothing ever clashes."""
        (folder / name).write_text(text or name)
        self.git(folder, "add", "--", name)
        self.git(folder, "commit", "-qm", text or f"add {name}")
        return self.head(folder)

    def folder(self, branch: str, base: str = "main") -> Path:
        at = self.at / branch
        self.git(self.root, "worktree", "add", "-qb", branch, str(at), base)
        return at

    def start(self, folder: Path, key: str) -> None:
        begun = work.start_work(
            self.config,
            folder,
            ACTOR,
            ticket_key=key,
            raw_files=["item"],
            offline=True,
            now=next(self.clock),
        )
        assert begun["item"]["id"] == key

    def submit(self, folder: Path, key: str) -> None:
        given = work.submit_work(
            self.config,
            folder,
            ACTOR,
            work_id=key,
            raw_paths=["item"],
            publish_comment=False,
            now=next(self.clock),
        )
        assert given["ok"], given["reasons"]

    def give_up(self, key: str) -> None:
        closed = work.done_work(
            self.config,
            self.root,
            ACTOR,
            work_id=key,
            unverified_close=True,
            unverified_reason="given up",
            now=next(self.clock),
        )
        assert closed["ok"]

    def land(self, branch: str, key: str = "") -> str:
        words = ["land", branch, "--apply", "--keep", "--workspace", str(self.root)]
        before, began = self.head(self.root), int(time.time())
        with redirect_stdout(StringIO()):
            harness_cli.main([*words, *(["--work", key] if key else [])])
        assert self.head(self.root) != before
        # It has the time of the clock on the wall.
        with radar.open_db(self.config, self.root, write=True) as db:
            db.execute(
                "UPDATE landed SET at=? WHERE at BETWEEN ? AND ?",
                (next(self.clock), began, int(time.time())),
            )
        return self.head(self.root)

    def store(self, asked: str, *values: Any) -> None:
        with work.open_db(self.config, self.root, write=True) as db:
            db.execute(asked, values)

    def item(self, key: str, branch: str, base: str) -> Path:
        """Another item that is started on this commit, goes on and hands in."""
        folder = self.folder(branch, base)
        self.start(folder, key)
        self.commit(folder, f"of-{key}")
        self.submit(folder, key)
        return folder

    def list(self, *asked: str, asks: str = "") -> list[str]:
        """The list as it is printed."""
        found = who_has.listing(self.config, self.root, asked, asks)
        return who_has.lines_of(found)


# How many days hold which kinds. Of a day with several the reader needs each one.
DAYS: Final = (
    (117, "nobody | there | not handed in"),
    (71, "nobody | gone | not handed in"),
    (68, "nobody | at the server | not handed in"),
    (68, "item | at the server | handed in"),
    (50, "item | gone | handed in"),
    (42, "item | there | handed in", "nobody | there | not handed in"),
    (40, "item | at the server | handed in", "nobody | there | not handed in"),
    (40, "nobody | at the server | not handed in", "nobody | there | not handed in"),
    (37, "item | there | handed in"),
    (22, "nobody | without it | not handed in"),
    (22, "item | without it | handed in"),
    (13, "item | without it | handed in", "nobody | there | not handed in"),
    (13, "nobody | gone | not handed in", "nobody | there | not handed in"),
    (13, "item | gone | handed in", "nobody | there | not handed in"),
    (13, "nobody | there | not handed in", "nobody | without it | not handed in"),
    (7, "item | gone | handed in, again without it | for an item, as a copy"),
    (6, "item | gone | handed in | for nobody, as a copy"),
    (5, "landing | gone | handed in | for nobody, as a copy"),
    (4, "item | gone | handed in | for nobody, as it was"),
    (3, "item | gone | handed in, again without it"),
    (4, "item | gone | handed in | for nobody, as a copy, lost"),
    (
        4,
        "by hand",
        "item | gone | handed in | for an item, as it was",
        "item | there | handed in | for an item, as it was",
    ),
    (3, "item | gone | not handed in"),
    (3, "item | gone | handed in, which nobody can read"),
    (
        3,
        "item | gone | handed in | for nobody, as a copy, lost | for nobody, as a copy",
    ),
    (3, "by hand"),
    (3, "item | gone | handed in", "item | gone | not handed in"),
    (
        3,
        "item | gone | handed in | for an item, as it was",
        "item | there | handed in | for an item, as it was",
    ),
    (2, "item | gone | handed in, given up"),
    (2, "by hand", "landing | gone | handed in | for an item, as a copy"),
    (2, "landing | gone | handed in | for an item, as a copy"),
    (2, "item | gone | not handed in | for an item, as a copy"),
    (2, "item | gone | handed in, given up | for nobody, as a copy"),
    (
        2,
        "nobody | gone | not handed in | for an item, as a copy",
        "nobody | there | not handed in | for an item, as a copy",
    ),
    (4, "item | gone | handed in, by an older version"),
    (
        1,
        "by hand",
        "item | gone | handed in, again without it | for an item, as a copy, lost | for an item, as a copy",
        "landing | gone | handed in | for an item, as a copy, lost",
    ),
    (1, "by hand", "landing | gone | handed in | for nobody, as a copy"),
    (1, "item | gone | handed in | for an item, as it was"),
    (1, "item | gone | not handed in | for nobody, as it was"),
    (1, "item | gone | not handed in | for an item, as it was"),
    (1, "item | gone | handed in, again without it | for an item, as a copy, lost"),
    (1, "item | gone | handed in", "item | gone | handed in | for nobody, as a copy"),
    (1, "item | there | handed in | for an item, as a copy"),
    (
        1,
        "item | gone | handed in | for an item, as a copy",
        "item | there | handed in | for an item, as a copy",
    ),
    (1, "item | gone | handed in", "nobody | gone | not handed in"),
    (1, "item | gone | not handed in | for an item, as a copy, lost"),
    (
        1,
        "item | gone | handed in | for an item, as it was",
        "item | there | handed in",
        "item | there | handed in | for an item, as it was",
    ),
    (1, "by hand", "item | there | handed in | for an item, as it was"),
    (
        1,
        "item | gone | handed in",
        "item | gone | not handed in | for an item, as a copy",
    ),
    (
        1,
        "item | gone | handed in, again without it | for an item, as a copy",
        "item | there | handed in, again without it | for an item, as a copy",
    ),
)
KINDS: Final = tuple(dict.fromkeys(kind for _, *kinds in DAYS for kind in kinds))


def make(day: Day, kind: str) -> tuple[str, list[str]]:
    """A commit of this kind, and the names that lead to whoever made it."""
    if kind == "by hand":
        commit = day.commit(day.root, "item", "by hand")
        day.item("EX-2", "b2", commit)
        return commit, ["'main'"]
    who, branch, given, *landings = kind.split(" | ")
    there = day.folder("b1")
    if who != "nobody":
        day.start(there, "EX-1")
    elif landings:
        # The item has nothing to do with what is landed for it.
        day.start(day.root, "EX-1")
    commit = day.commit(there, "item", "wanted")
    if given != "not handed in":
        day.submit(there, "EX-1")
    for landing in landings:
        if "a copy" in landing:
            day.commit(day.root, f"ahead-{next(day.clock)}")
        before = day.head(day.root)
        landed = day.land("b1", "EX-1" if "for an item" in landing else "")
        assert (landed != commit) is ("a copy" in landing)
        if "lost" in landing and who != "landing":
            day.git(day.root, "reset", "-q", "--hard", before)
    if "again" in given:
        day.git(there, "reset", "-q", "--hard", f"{commit}~1")
        day.commit(there, "other")
        day.submit(there, "EX-1")
    elif "given up" in given:
        day.give_up("EX-1")
    elif "older version" in given:
        day.store("UPDATE work_events SET meta_json='{}' WHERE kind='submit'")
    elif "nobody can read" in given:
        day.store("UPDATE work_events SET meta_json='[]' WHERE kind='submit'")
    if who == "landing":
        commit = day.head(day.root)
    day.item("EX-2", "b2", commit)
    if who == "landing" and "lost" in kind:
        day.git(day.root, "reset", "-q", "--hard", f"{commit}~1")
    if branch == "without it":
        day.git(there, "commit", "-q", "--amend", "-m", "again")
    elif branch != "there":
        if branch == "at the server":
            day.git(day.root, "update-ref", "refs/remotes/origin/b1", "b1")
        day.git(day.root, "worktree", "remove", "--force", str(there))
        day.git(day.root, "branch", "-qD", "b1")
    return commit, ["'b1'", "'origin/b1'", *(["EX-1"] if who == "item" else [])]


def leads(day: Day, kind: str) -> tuple[bool, list[str]]:
    """Whether what the list says of this commit has one of these names, and the list."""
    commit, names = make(day, kind)
    said = day.list(commit, asks="EX-2")
    facts = "\n".join(line for line in said if line.startswith("    "))
    return any(name in facts for name in names), said


def main() -> int:
    with tempfile.TemporaryDirectory() as folder:
        for name in [
            name for name in os.environ if name.startswith(("XDG_", "T3CODE_"))
        ]:
            del os.environ[name]
        os.environ |= {
            "HOME": f"{folder}/home",
            "HARNESS_COLOPHON_BIN": "/nonexistent",
            "T3CODE_THREAD_ID": ACTOR.thread_id,
        }
        answers = dict[str, bool]()
        for n, kind in enumerate(KINDS):
            day = Day(paths.resolve(), Path(folder) / str(n))
            answers[kind], said = leads(day, kind)
            print("found    " if answers[kind] else "not found", kind)
            if "-v" in sys.argv:
                print(*(f"    {line}" for line in said), sep="\n")
        found = sum(n for n, *kinds in DAYS if all(answers[kind] for kind in kinds))
    print(f"On {found} of {sum(n for n, *_ in DAYS)} days the list leads to the maker.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
