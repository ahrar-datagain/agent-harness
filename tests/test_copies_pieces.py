"""What counts as unfinished work, and that whoever has only what is written down of it gets every file back."""

import os
import random
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

from harness_core import copies_compare, copies_pieces, own_changes
from harness_core.copies_compare import Comparison
from harness_core.copies_pieces import (
    BRANCH,
    CHANGED,
    CONFLICT,
    FOLDER,
    GONE,
    NEW,
    OLD,
    STAGED,
    STASH,
    UNTRACKED,
    Pair,
    Piece,
    Row,
    Work,
)
from harness_core.leak.model import LeakError

SERVER = "https://git.example/team/shop.git"


class Repo:
    def __init__(self, at: Path) -> None:
        self.at = at
        self.clock = 1_700_000_000
        at.mkdir(parents=True)
        self("init", "-q", "-b", "main")
        self("config", "user.name", "Somebody")
        self("config", "user.email", "somebody@example.com")

    def __call__(self, *args: str, at: Path | None = None, fine: bool = False) -> str:
        self.clock += 10
        when = f"@{self.clock} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        done = subprocess.run(
            ["git", *args], cwd=at or self.at, env=env, capture_output=True
        )
        assert fine or not done.returncode, done.stderr
        return os.fsdecode(done.stdout).strip()

    def write(self, path: str, text: str | bytes, at: Path | None = None) -> None:
        file = (at or self.at) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(text.encode() if isinstance(text, str) else text)

    def commit(self, path: str, text: str | bytes, at: Path | None = None) -> str:
        self.write(path, text, at)
        self("add", "--", path, at=at)
        self("commit", "-q", "-m", f"change {path}", at=at)
        return self("rev-parse", "HEAD", at=at)

    def published(self, commit: str = "HEAD", name: str = "origin/main") -> None:
        self("update-ref", f"refs/remotes/{name}", commit)

    def branch(self, name: str, at: str = "main") -> Path:
        folder = self.at.parent / name.replace("/", "-")
        self("worktree", "add", "-q", "-b", name, str(folder), at)
        return folder


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "shop")
    made("remote", "add", "origin", SERVER)
    made.commit("app.py", "one\ntwo\nthree\n")
    made.published()
    return made


def pieces(work: Work) -> dict[str, Piece]:
    return {one.name: one for one in work.pieces}


def files_at(repo: Repo, commit: str) -> dict[str, tuple[str, str]]:
    raw = repo("ls-tree", "-r", "-z", "--full-tree", commit) if commit else ""
    found: dict[str, tuple[str, str]] = {}
    for entry in raw.split("\0")[:-1]:
        about, _, path = entry.partition("\t")
        mode, _, oid = about.split()
        found[path] = mode, oid
    return found


def with_(
    files: dict[str, tuple[str, str]], rows: Iterable[Row]
) -> dict[str, tuple[str, str]]:
    new = dict(files)
    for row in rows:
        assert files.get(row.path, ("", "")) == (row.was, row.before)
        if row.oid:
            new[row.path] = row.mode, row.oid
        else:
            del new[row.path]
    return new


def brings_back(repo: Repo, work: Work) -> None:
    """Only with what the server has and with the tables, every piece has the files that it has in Git."""
    pairs = {one.pair for one in work.pieces if any(one.pair)}
    pairs |= {line.pair for line in work.shared.values()}
    tables = dict(copies_pieces.changes(repo.at, pairs)) | {("", ""): []}
    atserver = (
        {*repo("rev-list", *(one.oid for one in work.server.values())).split()}
        if work.server
        else set[str]()
    )
    for one in work.pieces:
        if not one.tip:
            continue
        # From the server up along the common line, as somebody would bring it back.
        base, chain = one.stands, list[Pair]()
        while base in work.shared:
            chain.append(work.shared[base].pair)
            base = work.shared[base].stands
        assert not base or base in atserver
        below = files_at(repo, base)
        for pair in reversed(chain):
            rows = tables[pair]
            assert rows is not None
            below = with_(below, rows)
        # Of a stash the files of its commits stand apart from what was put aside.
        under = [row for where, row in one.aside if where == copies_pieces.UNDER]
        assert bool(under) <= (one.kind == STASH)
        below = with_(below, under)
        rows = tables[one.pair]
        assert rows is not None
        assert with_(below, rows) == files_at(repo, one.tip), one.name


def test_a_branch_counts_until_it_is_at_the_server(repo: Repo) -> None:
    repo("branch", "same")
    folder = repo.branch("t3/fix")
    tip = repo.commit("app.py", "one\n2\nthree\n", folder)
    repo("merge", "-q", "t3/fix")
    work = copies_pieces.read(repo.at)
    # It has landed in the local main, which says nothing about the server. A branch at the server is no piece.
    assert {*pieces(work)} == {"main", "t3/fix"}
    one = pieces(work)["t3/fix"]
    assert (one.kind, one.tip, one.own) == (BRANCH, tip, [tip])
    assert (
        work.commits[tip].said == "change app.py" and one.when == work.commits[tip].when
    )
    assert one.checkout and one.checkout.at == folder and not one.checkout.files
    brings_back(repo, work)
    repo.published(tip)
    assert not copies_pieces.read(repo.at).pieces


@pytest.mark.parametrize(
    ("url", "server"),
    [
        (SERVER, True),
        ("https://name:" + "word@git.example:8443/team/shop.git", True),
        ("git@git.example:team/shop.git", True),
        ("forge:team/shop.git", True),
        ("ssh://git@git.example:2222/team/shop.git", True),
        ("box:team/shop.git", False),
        ("me@box:team/shop.git", False),
        ("ssh://me@box:22/team/shop.git", False),
        ("git.example:/srv/shop", False),
        ("me@git.example:~/shop", False),
        ("ssh://git.example/~/shop", False),
        ("/srv/shop.git", False),
        ("../shop", False),
        ("file:///srv/shop.git", False),
        # Our own machines, however somebody writes them, and this one.
        ("me@BOX:team/shop.git", False),
        ("https://Box/team/shop.git", False),
        ("http://127.0.0.1:8080/team/shop.git", False),
        ("ssh://git@127.0.1.1/team/shop.git", False),
        ("http://LocalHost/team/shop.git", False),
        ("http://[::1]:8080/team/shop.git", False),
        ("http://0.0.0.0/team/shop.git", False),
        ("https://127.0.0.1.git.example/team/shop.git", True),
    ],
)
def test_only_a_server_makes_a_commit_finished(
    repo: Repo, url: str, server: bool
) -> None:
    """Without one every commit is unfinished, and nobody takes the local main for it."""
    repo("remote", "set-url", "origin", url)
    work = copies_pieces.read(repo.at, mine=["box"])
    assert [*work.server] == (["origin/main"] if server else [])
    assert [*pieces(work)] == ([] if server else ["main"])
    if not server:
        assert work.others == {"refs/remotes/origin": 1}
        assert pieces(work)["main"].stands == ""
        brings_back(repo, work)


def test_a_project_and_the_call_can_name_more_that_is_at_the_server(repo: Repo) -> None:
    folder = repo.branch("next")
    tip = repo.commit("next.py", "x\n", folder)
    repo.published(tip, "origin/next")
    repo.published(tip, "box/next")
    repo("remote", "add", "box", "/srv/shop")
    # The branch of another remote and one that is no lasting line do not count.
    for lasting in ([], ["box/next"], ["origin/none"]):
        assert [*pieces(copies_pieces.read(repo.at, lasting))] == ["next"]
    for name in ("origin/next", "refs/remotes/origin/next"):
        work = copies_pieces.read(repo.at, [name])
        assert not work.pieces and {*work.server} == {"origin/main", "origin/next"}
    # What somebody says counts as long as there is no later news of the server.
    late = float(repo.clock + 1)
    known = copies_pieces.Known(told={tip: late, "0" * 39 + "1": late})
    work = copies_pieces.read(repo.at, known=known)
    assert not work.pieces and work.server[f"commit {tip[:12]}"] == (tip, late, "told")
    known = copies_pieces.Known(told={tip: 7.0})
    assert [*pieces(copies_pieces.read(repo.at, known=known))] == ["next"]


def test_what_many_branches_share_is_there_once(repo: Repo) -> None:
    line = repo.commit("line.py", "x\n")
    for n in range(copies_pieces.SHARED - 2):
        repo.commit(f"own{n}.py", "x\n", repo.branch(f"b{n}"))
    # With main these are one less than it takes.
    work = copies_pieces.read(repo.at)
    assert not work.shared and all(len(one.own) in (1, 2) for one in work.pieces)
    repo("branch", "last")
    work = copies_pieces.read(repo.at)
    assert [*work.shared] == [line]
    assert work.shared[line].base == work.server["origin/main"].oid
    assert work.shared[line].own == [line]
    assert pieces(work)["b0"].stands == line and len(pieces(work)["b0"].own) == 1
    # One that has nothing else is named all the same: the server lacks it.
    assert pieces(work)["last"].stands == line and pieces(work)["last"].own == []
    brings_back(repo, work)


def test_a_common_line_holds_only_what_comes_on_top_of_the_next(repo: Repo) -> None:
    """Else the same files are written down again for each commit on which something stands."""
    line: list[str] = []
    for n in range(30):
        line.append(repo.commit(f"{n}.py", "x\n"))
        if n % 10 == 9:
            for m in range(copies_pieces.SHARED):
                repo("branch", f"b{n}-{m}", line[-1])
    work = copies_pieces.read(repo.at)
    first, second, third = line[9], line[19], line[29]
    # The lowest stands first, so whoever goes through them knows what is below.
    assert [*work.shared] == [first, second, third]
    assert [one.stands for one in work.shared.values()] == [
        work.server["origin/main"].oid,
        first,
        second,
    ]
    assert work.shared[third].own == line[:19:-1]
    assert {one.base for one in work.shared.values()} == {
        work.server["origin/main"].oid
    }
    tables = dict(
        copies_pieces.changes(repo.at, [one.pair for one in work.shared.values()])
    )
    assert [len(rows or []) for rows in tables.values()] == [10, 10, 10]
    brings_back(repo, work)


def test_every_stash_with_what_was_staged_and_what_is_new(repo: Repo) -> None:
    repo.write("app.py", "one\nstaged\nthree\n")
    repo("add", "app.py")
    repo.write("app.py", "one\nlater\nthree\n")
    repo.write("new.py", "new\n")
    repo.write("whole.py", "whole\n")
    repo("add", "whole.py")
    repo("stash", "push", "-q", "-u", "-m", "first")
    repo.write("app.py", "one\nagain\nthree\n")
    repo("stash", "push", "-q", "-m", "second")
    work = copies_pieces.read(repo.at)
    second, first = work.pieces
    assert {first.kind, second.kind} == {STASH}
    said = [work.commits[one.tip].said for one in (first, second)]
    assert said == ["On main: first", "On main: second"]
    assert first.own == [first.tip] and first.stands == work.server["origin/main"].oid
    aside = [
        (kind, row.path, repo("cat-file", "-p", row.oid)) for kind, row in first.aside
    ]
    # What was staged and is in the files too is not said twice.
    assert aside == [
        (STAGED, "app.py", "one\nstaged\nthree"),
        (UNTRACKED, "new.py", "new"),
    ]
    assert not second.aside
    brings_back(repo, work)


def test_a_stash_made_on_commits_that_the_server_lacks(repo: Repo) -> None:
    on = repo.commit("below.py", "1\n")
    repo.write("app.py", "one\nlater\nthree\n")
    repo("stash", "push", "-q")
    work = copies_pieces.read(repo.at)
    (stash,) = [one for one in work.pieces if one.kind == STASH]
    # What was put aside is not mixed with what the commits had.
    assert [(where, row.path) for where, row in stash.aside] == [("under", "below.py")]
    tables = dict(copies_pieces.changes(repo.at, [stash.pair]))
    assert [row.path for row in tables[stash.pair] or []] == ["app.py"]
    assert stash.under[1] == stash.pair[0] == repo("rev-parse", f"{on}^{{tree}}")
    brings_back(repo, work)


def test_the_open_files_of_every_folder(repo: Repo) -> None:
    folder = repo.branch("open")
    for name in ("both.py", "gone.py", "kept.py", "back.py", "staged.py", "lost.py"):
        repo.commit(name, "1\n", folder)
    before = repo("rev-parse", "HEAD:both.py", at=folder)
    repo.published(repo("rev-parse", "HEAD", at=folder))
    repo.write("both.py", "2\n", folder)
    repo.write("staged.py", "2\n", folder)
    repo.write("lost.py", "2\n", folder)
    repo("add", "both.py", "staged.py", "lost.py", at=folder)
    twice = repo("rev-parse", ":both.py", at=folder)
    repo.write("both.py", "3\n", folder)
    (folder / "gone.py").unlink()
    (folder / "lost.py").unlink()
    repo("rm", "-q", "--cached", "back.py", at=folder)
    repo.write("sub/a name\nof two lines.py", "x\n", folder)
    work = copies_pieces.read(repo.at)
    # The branch itself is at the server. Its files are not.
    (one,) = work.pieces
    assert (
        one.kind == BRANCH and one.own == [] and one.stands == one.tip and one.checkout
    )
    found = {file.path: file for file in one.checkout.files}
    assert {path: file.how for path, file in found.items()} == {
        "both.py": CHANGED,
        "staged.py": CHANGED,
        "gone.py": GONE,
        "lost.py": GONE,
        "back.py": CHANGED,
        "sub/a name\nof two lines.py": NEW,
    }
    assert {file.before for file in found.values()} == {before, ""}
    assert (
        found["both.py"].oid == twice == found["lost.py"].oid
        and not found["staged.py"].oid
    )


def test_a_folder_without_a_branch_and_work_that_is_half_done(repo: Repo) -> None:
    one, two = repo.branch("one"), repo.branch("two")
    base = repo("rev-parse", "HEAD")
    repo.commit("app.py", "one\n1\nthree\n", one)
    repo.commit("app.py", "one\n2\nthree\n", two)
    repo("merge", "one", at=two, fine=True)
    alone = repo.at.parent / "alone"
    repo("worktree", "add", "-q", "--detach", str(alone), "one")
    rebased = repo.at.parent / "rebased"
    repo("worktree", "add", "-q", "-b", "three", str(rebased), "two")
    repo("rebase", "one", at=rebased, fine=True)
    work = copies_pieces.read(repo.at)
    found = pieces(work)
    assert {*found} == {"one", "two", "three", str(rebased)}
    merging = found["two"].checkout
    assert merging and merging.busy == "a merge"
    assert [(file.path, file.how) for file in merging.files] == [("app.py", CONFLICT)]
    folder = found[str(rebased)]
    assert (
        folder.kind == FOLDER and folder.checkout and folder.checkout.busy == "a rebase"
    )
    # A folder on a commit of a branch has nothing of its own, until somebody commits there.
    tip = repo.commit("more.py", "x\n", alone)
    work = copies_pieces.read(repo.at)
    assert pieces(work)[str(alone)].tip == tip and pieces(work)[str(alone)].base == base
    brings_back(repo, work)


def test_a_folder_that_is_gone_or_does_not_answer_is_named(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone, slow = repo.branch("gone"), repo.branch("slow")
    repo.write("new.py", "x\n")
    for file in sorted(gone.iterdir()):
        file.unlink()
    gone.rmdir()
    real = own_changes.ask

    def ask(
        at: Path, *args: str, data: bytes = b"", env: Mapping[str, str] | None = None
    ) -> str:
        if at == slow and args[0] == "status":
            raise LeakError("leak_git_failed", detail={"reason": "timeout"})
        return real(at, *args, data=data, env=env)

    monkeypatch.setattr(own_changes, "ask", ask)
    work = copies_pieces.read(repo.at)
    said = {one.name: one.checkout.trouble for one in work.pieces if one.checkout}
    assert said == {
        "main": "",
        "gone": "the folder is gone",
        "slow": "no answer in time",
    }


def test_old_states_that_nothing_else_holds(repo: Repo) -> None:
    folder = repo.branch("work")
    first = repo.commit("app.py", "1\n", folder)
    repo("update-ref", "refs/keep/held", first)
    repo("update-ref", "refs/keep/server", "main")
    repo.commit("app.py", "2\n", folder)
    old = repo("rev-parse", "HEAD", at=folder)
    repo("update-ref", "refs/keep/a", old)
    repo("update-ref", "refs/keep/b", old)
    repo("update-ref", "refs/keeper/c", old)
    repo("reset", "-q", "--hard", first, at=folder)
    repo("tag", "-m", "x", "v1", old)
    work = copies_pieces.read(repo.at, old=["refs/keep"])
    state = work.pieces[-1]
    assert (len(work.pieces), state.kind, state.tip, state.own) == (2, OLD, old, [old])
    assert work.held == 2 and work.others == {"refs/keeper": 1, "refs/tags": 1}
    brings_back(repo, work)


def test_what_git_has_lost_hides_nothing_else(repo: Repo) -> None:
    for n in range(4):
        folder = repo.branch(f"b{n}")
        repo.commit(f"{n}.py", "1\n", folder)
        repo.commit(f"{n}.py", "2\n", folder)

    def lose(name: str) -> None:
        oid = repo("rev-parse", name)
        (repo.at / ".git/objects" / oid[:2] / oid[2:]).unlink()

    lose("b0")
    lose("b1~1")
    lose("b2^{tree}")
    # Git ends at this one, and says nothing of all that come after it.
    for n in range(4, 9):
        repo.commit(f"d/{n}.py", "1\n", repo.branch(f"b{n}"))
    lose("b6:d")
    work = copies_pieces.read(repo.at)
    assert (
        work.lost
        == ["branch b0", "branch b1", "folder " + str(repo.at.parent / "b0")][:2]
    )
    tables = dict(
        copies_pieces.changes(
            repo.at, [one.pair for one in work.pieces if any(one.pair)]
        )
    )
    assert {*tables} == {one.pair for one in work.pieces if any(one.pair)}
    assert [rows is None for rows in tables.values()].count(True) == 2
    whole = tables[pieces(work)["b3"].pair]
    assert whole is not None and [row.path for row in whole] == ["3.py"]


def test_before_the_first_commit(tmp_path: Path) -> None:
    empty = Repo(tmp_path / "empty")
    assert not copies_pieces.read(empty.at).pieces
    empty.write("new.py", "x\n")
    (one,) = copies_pieces.read(empty.at).pieces
    assert (one.kind, one.tip, one.stands) == (FOLDER, "", "")
    assert (
        one.checkout
        and one.checkout.branch == "main"
        and one.checkout.files[0].how == NEW
    )


# ---- What changed ----------------------------------------------------------------------------------------------------------

ODD = [
    "a b.py",
    "ü.py",
    'q"uote\\.py',
    "two\nlines.py",
    "tab\t.py",
    "dir/@@ -1 +1 @@.py",
]
TEXTS = [
    "",
    "x",
    "x\n",
    "one\ntwo\n",
    "one\ntwo\nthree",
    "--- a\n+++ b\n@@ -1 +1 @@\ndiff --git a/x b/x\n",
    "deadbeef cafe\n:100644\n\n\n",
    "a\r\nb\r\n",
    "\\ No newline at end of file\n",
    "\n",
]


def change(repo: Repo, rnd: random.Random, at: Path) -> None:
    for path in rnd.sample([*ODD, "app.py", "x.py", "y.py"], 3):
        file = at / path
        file.parent.mkdir(exist_ok=True)
        how = rnd.randrange(6)
        if file.is_symlink() or file.exists():
            if how == 0:
                file.unlink()
                continue
            if how == 1 and not file.is_symlink():
                file.chmod(0o755 if not os.access(file, os.X_OK) else 0o644)
                continue
            if file.is_symlink() or how == 2:
                file.unlink()
        if how == 2:
            file.symlink_to("app.py")
        else:
            data = rnd.choice(TEXTS).encode()
            file.write_bytes(
                data + b"\0\xff" if how == 3 else data * rnd.randrange(1, 4)
            )
    repo("add", "-A", at=at)
    repo("commit", "-q", "--allow-empty", "-m", f"m {rnd.random()}", at=at)


@pytest.mark.parametrize("seed", range(6))
def test_any_history_comes_back_and_reads_as_git_shows_it(
    tmp_path: Path, seed: int
) -> None:
    rnd = random.Random(seed)
    repo = Repo(tmp_path / "shop")
    repo("remote", "add", "origin", SERVER)
    repo.commit("app.py", "one\n")
    names = ["main"]
    for n in range(24):
        repo("checkout", "-q", rnd.choice(names))
        if len(names) < 9 and rnd.random() < 0.5:
            names.append(f"b{n}")
            repo("checkout", "-q", "-b", names[-1])
        change(repo, rnd, repo.at)
        if rnd.random() < 0.3:
            repo("merge", "-q", "-X", "ours", "-m", "m", rnd.choice(names), fine=True)
            if repo("status", "--porcelain"):
                repo("merge", "--abort")
        if rnd.random() < 0.15:
            repo.published(rnd.choice(names))
    work = copies_pieces.read(repo.at)
    assert len(work.pieces) > 2 and not work.lost
    brings_back(repo, work)

    pairs = {one.pair for one in work.pieces if any(one.pair)}
    tables = dict(copies_pieces.changes(repo.at, pairs))
    shown = 0
    with Comparison(tmp_path) as both:
        for (a, b), rows in tables.items():
            for row in rows or ():
                texts = [
                    subprocess.check_output(["git", "cat-file", "-p", oid], cwd=repo.at)
                    if oid
                    else b""
                    for oid in (row.before, row.oid)
                ]
                if any(b"\0" in one for one in texts):
                    # The gate lets none of these through.
                    continue
                at = both.add(*texts)
                args = "diff-tree", "-r", "-p", "--no-renames", a, b, "--", row.path
                env = {**os.environ, "GIT_LITERAL_PATHSPECS": "1"}
                raw = subprocess.check_output(["git", *args], cwd=repo.at, env=env)
                # Only the head of a section begins like this. Each line of a file has a sign before it.
                sections = (b"\n" + raw).split(b"\ndiff --git ")[1:]
                hunks = [part.partition(b"\n@@ ")[1:] for part in sections]
                if row.was[:2] == row.mode[:2] or not (row.was and row.mode):
                    whole = b"".join(b"@@ " + part[1] for part in hunks if part[0])
                    assert both.lines().get(at, "").encode().strip() == whole.strip()
                    shown += bool(whole)
    assert shown and not (tmp_path / ".now").exists()


def test_a_comparison_that_did_not_end_is_no_text_without_a_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    how: tuple[str, ...] = ("git", "nonsense")
    with Comparison(tmp_path) as both:
        for more in (how, ("sleep", "9")):
            monkeypatch.setattr(copies_compare, "_HOW", more)
            monkeypatch.setattr(copies_compare, "GIT_S", 0.2 if more != how else 9)
            both.add(b"1\n", b"2\n")
            with pytest.raises(LeakError, match="leak_git_failed"):
                both.lines()


def test_the_number_of_questions_does_not_grow(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = list[str]()
    real, popen = subprocess.Popen, subprocess.Popen.__init__

    def count(
        self: subprocess.Popen[bytes], args: list[str], *more: object, **named: object
    ) -> None:
        asked.append(" ".join(args[1:]))
        popen(self, args, *more, **named)  # pyright: ignore[reportCallIssue, reportArgumentType]

    def questions() -> int:
        asked.clear()
        with monkeypatch.context() as patch:
            patch.setattr(real, "__init__", count)
            work = copies_pieces.read(repo.at, old=["refs/keep"])
            pairs = {one.pair for one in work.pieces if any(one.pair)}
            assert None not in dict(copies_pieces.changes(repo.at, pairs)).values()
        return len(asked)

    def add(first: int, last: int) -> None:
        new = "".join(
            f"commit refs/{kind}/n{n}\ncommitter A <a@b> 1700000{n:03} +0000\ndata 1\nx\n"
            f"from refs/remotes/origin/main\nM 100644 inline {kind}{n}.py\ndata 2\nx\n\n"
            for n in range(first, last)
            for kind in ("heads", "keep")
        )
        subprocess.run(
            ["git", "fast-import", "--quiet"],
            cwd=repo.at,
            input=new.encode(),
            check=True,
        )

    add(0, 1)
    few = questions()
    add(1, 1000)
    # 2,000 more of them are 10 more that compare them, because so many answers at once would fill the memory.
    assert questions() == few + 2 * 1000 // copies_pieces.AT_ONCE - 1 < 22
