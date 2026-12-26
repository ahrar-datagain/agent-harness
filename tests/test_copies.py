"""The copy of unfinished work: nothing of it is missing without a word, no secret is in it, and no repository is touched."""

import hashlib
import json
import os
import random
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.copies_repo import SERVER, Repo, change, skip_copy_sync
from tests.test_credential_text import BODY, KEY

from harness_cli.copies import run
from harness_core import (
    copies,
    copies_night,
    copies_text,
    paths,
    room,
    threads,
)
from harness_core.errors import HarnessError

# A copy is only written with 20 GB free, and a volume in memory never has that.
pytestmark = pytest.mark.on_disk

ADDRESS = "postgres://shop:" + "tr0ub4dor-and-3" + "@db.example/shop"


class T3:
    """The projects and threads of an invented T3."""

    def __init__(self) -> None:
        self.projects: list[Path] = []
        self.titles: dict[Path, tuple[str, str]] = {}

    def for_work(self) -> tuple[list[tuple[str, str]], list[str]]:
        return [("p", str(at)) for at in self.projects], []

    def look(self, _: float) -> Any:
        known = [
            SimpleNamespace(root="", folder=str(at), title=title, parent=parent, last=n)
            for n, (at, (title, parent)) in enumerate(self.titles.items())
        ]
        return SimpleNamespace(threads=known, moved={})


@pytest.fixture
def t3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_agent_environment: None
) -> T3:
    (tmp_path / "home").mkdir()
    skip_copy_sync(monkeypatch)
    made = T3()
    monkeypatch.setattr(threads, "look", made.look)
    monkeypatch.setattr(threads, "for_work", made.for_work)
    return made


@pytest.fixture
def repo(tmp_path: Path, t3: T3) -> Repo:
    made = Repo(tmp_path / "home/work/shop")
    made("remote", "add", "origin", SERVER)
    made.commit("app.py", "one\ntwo\nthree\n")
    made.published()
    t3.projects.append(made.at)
    return made


def copied(
    *only: str, told: tuple[str, ...] = (), ask: tuple[str, ...] = ()
) -> tuple[Path, dict[str, Any]]:
    return copies.write(paths.resolve(), only, told=told, ask=ask)


def the(state: dict[str, Any], name: str = "~/work/shop") -> dict[str, Any]:
    found = {piece["name"]: piece for piece in state["repos"][name]["pieces"].values()}
    assert len(found) == len(state["repos"][name]["pieces"])
    return found


def text(root: Path, piece: dict[str, Any]) -> str:
    return (root / f"{piece['text']}.txt").read_text()


def lacks(root: Path, piece: dict[str, Any]) -> list[str]:
    """What the text of a piece says that it lacks itself."""
    begin, _, rest = text(root, piece).partition("\nNOT IN THE COPY, OR NOT AS IT IS\n")
    assert bool(rest) == begin.startswith("NOT COMPLETE") == bool(piece["lacks"])
    return [one[2:] for one in rest.split("\n\n")[0].splitlines()]


def left(state: dict[str, Any]) -> dict[str, list[str]]:
    """What the list says that is missing."""
    found = copies_text.lacking(state)
    return {name: copies_text.counted(its) for name, its in found.items()}


def never(state: dict[str, Any], name: str = "~/work/shop") -> list[str]:
    """What the list says that never goes in."""
    return copies_text.counted(copies_text.by_rule(state["repos"][name]["lacks"]))


def missing(root: Path) -> list[str]:
    """The names in the second file."""
    return (root / "MISSING.txt").read_text().split("\n")[3:-1]


def table(root: Path, at: str) -> list[list[str]]:
    raw = (root / f"{at}.files").read_text()
    return [row.split("\t") for row in raw.partition("\n\n")[2].splitlines()]


def kept(root: Path) -> set[str]:
    """Which files the tables say that the copy has."""
    ends = {"in": ".txt", "cut": "-cut.txt"}
    return {
        row[3] + ends[row[4][:3].rstrip(":")]
        for one in root.rglob("*.files")
        for row in table(root, str(one.relative_to(root))[: -len(".files")])
        if row[4][:3].rstrip(":") in ends
    }


def everything(root: Path) -> Iterator[tuple[Path, bytes]]:
    for at in sorted(root.rglob("*")):
        if at.is_file():
            yield at, os.fsencode(at.relative_to(root)) + at.read_bytes()


# ---- No secret ------------------------------------------------------------------------------------------------------------

FORMS = {
    "whole": KEY + "\n",
    "in a setting": "key: |\n    " + KEY.replace("\n", "\n    ") + "\nnext: 1\n",
    "in one line": 'KEY = "' + KEY.replace("\n", "\\n") + '"\n',
    "from Windows": KEY.replace("\n", "\r\n") + "\r\n",
    "without an end": "\n".join(KEY.split("\n")[:-1]) + "\n",
    "twice": f"{KEY}\nand\n{KEY}\n",
    "beside an address": f"{KEY}\nURL = '{ADDRESS}'\n",
}


@pytest.mark.parametrize("form", FORMS)
def test_nothing_of_a_key_is_left_in_any_part(repo: Repo, form: str) -> None:
    secret = FORMS[form]
    # In a commit, taken out by the next one, and beside a change of something else.
    repo.commit("was.py", f"a = 1\n{secret}b = 1\n")
    repo.commit("kept.py", f"a = 1\n{secret}b = 1\n")
    repo.published()
    folder = repo.branch("work")
    repo.commit("was.py", "a = 1\nb = 2\n", folder)
    repo.commit("kept.py", f"a = 1\n{secret}b = 2\n", folder)
    repo.commit("between.py", secret, folder)
    repo.commit("between.py", "clean = 1\n", folder)
    repo.commit("new.py", f"{secret}new = 1\n", folder)
    repo("commit", "-q", "--allow-empty", "-m", f"Say it\n\n{secret}", at=folder)
    # In no commit, in the index only, and in a stash.
    repo.write("open.py", f"{secret}open = 1\n", folder)
    repo.write("kept.py", f"a = 1\n{secret}b = 3\n", folder)
    repo.write("new.py", "new = 2\n", folder)
    repo.write("staged.py", f"{secret}staged = 1\n", folder)
    repo("add", "staged.py", at=folder)
    repo.write("staged.py", "staged = 2\n", folder)
    repo.write("app.py", f"{secret}stash = 1\n")
    repo.write("loose.py", f"{secret}stash = 2\n")
    repo("stash", "push", "-q", "-u", "-m", "s")
    root, state = copied()
    for at, data in everything(root):
        for line in (*BODY, "tr0ub4dor"):
            assert line[:16].encode() not in data, (at, line)
    # What stands beside it is still there, and it is said that something is missing.
    paths_ = "kept.py", "new.py", "open.py", "staged.py", "app.py", "loose.py"
    for path in paths_:
        said = f"  {path}: a password or key was cut out ("
        assert any(one.startswith(said) for one in missing(root))
    assert left(state) == {"~/work/shop": ["6 files with a password or key cut out"]}
    stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
    for kept in (b"b = 3", b"new = 1", b"open = 1", b"staged = 1", b"stash = 2"):
        assert kept in stored
    work = text(root, the(state)["work"])
    # What stood there before went through the same gate.
    was = work.partition("=== was.py (changed)\n")[2].partition("\n===")[0]
    assert "-b = 1\n+b = 2" in was and "private key removed]" in was


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "a/.env.example",
        ".ssh/config.yml",
        "id_rsa",
        "secrets.yml",
        ".gnupg/a.py",
    ]
    + ["x/.lead-instruments/a.py", ".aws/a.toml", "client_secret.json"],
)
def test_a_file_that_is_named_like_a_secret_stays_out(repo: Repo, path: str) -> None:
    folder = repo.branch("work")
    repo.commit("fine.py", "x = 1\n", folder)
    repo.write(path, "MARK = 1\n", folder)
    repo("add", "-f", "--", path, at=folder)
    repo("commit", "-q", "-m", "x", at=folder)
    repo.write(path, "MARK = 2\n", folder)
    (folder / "link.py").symlink_to(path)
    repo.write(path, "MARK = 3\n")
    root, state = copied()
    assert not [at for at, data in everything(root) if b"MARK" in data]
    said = f"  {path}: its name says that it holds secrets [branch main, branch work]"
    assert missing(root) == ["~/work/shop", said]
    # The one in the last commit and the one that is open are one file.
    assert the(state)["work"]["lacks"] == {"file* named like a secret": 1}
    assert not left(state) and never(state) == ["1 file named like a secret"]
    # Of a link only stands there where it leads to.
    (link,) = (
        row for row in table(root, the(state)["work"]["text"]) if row[-1] == "link.py"
    )
    assert (root / f"files/{link[3][:2]}/{link[3]}.txt").read_text() == path


def test_a_change_that_git_was_told_not_to_show(repo: Repo) -> None:
    folder = repo.branch("work")
    repo.commit("fine.py", "x = 1\n", folder)
    repo.commit("local.toml", "port = 1\n", folder)
    repo.write(".env", "MARK = 1\n", folder)
    repo("add", "-f", "--", ".env", at=folder)
    repo("commit", "-q", "-m", "x", at=folder)
    repo("update-index", "--skip-worktree", ".env", at=folder)
    repo("update-index", "--assume-unchanged", "local.toml", at=folder)
    repo.write(".env", "MARK = 2\n", folder)
    repo.write("local.toml", "port = 2\n", folder)
    assert not repo("status", "--porcelain", at=folder)
    root, state = copied()
    work = the(state)["work"]
    # One goes in and one does not. Both are treated like any other open file.
    assert work["open"] == 2
    assert "port = 2" in text(root, work)
    assert not [at for at, data in everything(root) if b"MARK" in data]
    assert work["lacks"] == {"file* named like a secret": 1}


# ---- Nothing is missing without a word ---------------------------------------------------------------------------------------


def plain(path: str) -> str:
    """A path as it was before it was `quoted`."""
    if not path.startswith('"'):
        return path
    parts = re.split(r"\\([0-7]{3}|.)", path[1:-1])
    raw = b"".join(
        bytes([int(one, 8)]) if n % 2 and len(one) == 3 else os.fsencode(one)
        for n, one in enumerate(parts)
    )
    return os.fsdecode(raw)


@pytest.mark.parametrize("seed", [*range(5)][:1])
def test_each_file_is_in_the_copy_or_named(
    tmp_path: Path, t3: T3, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    rnd = random.Random(seed)
    repo = Repo(tmp_path / "home/shop")
    t3.projects.append(repo.at)
    repo("remote", "add", "origin", SERVER)
    repo.commit("app.py", "one\n")
    repo.published()
    folders = [repo.at, *(repo.branch(f"b{n}") for n in range(7))]
    for _ in range(20):
        at = rnd.choice(folders)
        change(repo, rnd, at)
        if rnd.random() < 0.3:
            repo.commit(f"data{rnd.randrange(3)}.zip", str(rnd.random()), at)
    for at in folders[::2]:
        change(repo, rnd, at)
        repo(
            "reset",
            "-q",
            "--soft" if rnd.random() < 0.5 else "--mixed",
            "HEAD~1",
            at=at,
        )
    root, state = copied()
    pieces = [
        piece for one in state["repos"].values() for piece in one["pieces"].values()
    ]
    assert len(pieces) > 5

    def git(at: Path, *args: str) -> list[str]:
        raw = subprocess.run(["git", *args], cwd=at, capture_output=True, check=True)
        return os.fsdecode(raw.stdout).split("\0")[:-1]

    for piece in pieces:
        at = Path(piece["folder"]).expanduser()
        rows = [(*row[:-1], plain(row[-1])) for row in table(root, piece["text"])]
        # In Git's own words: what differs from the commit below, and what is open.
        below = piece["line"] or piece["base"]
        how = "diff-tree", "-r", "-z", "--no-renames", "--name-only"
        inside = git(at, *how, below, "HEAD")
        assert sorted(row[-1] for row in rows if row[0] == "committed") == sorted(
            inside
        )
        loose = git(at, "status", "--porcelain", "-z", "-uall", "--no-renames")
        assert {row[-1] for row in rows if row[0] == "open"} == {
            one[3:] for one in loose
        }
        named = "\n".join(lacks(root, piece))
        for where, how, mode, oid, kept, path in rows:
            if how == "deleted":
                continue
            if kept != "in":
                folder = path.rpartition("/")[0] or "."
                assert copies_text.quoted(path) in named or f"{folder}/: " in named
                continue
            data = (root / f"files/{oid[:2]}/{oid}.txt").read_bytes()
            assert hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == oid
            if where == "open":
                file = at / path
                link = mode == "120000"
                assert data == (
                    os.readlink(file).encode() if link else file.read_bytes()
                )
    # The second file has the same names as the tables, and the numbers of the list are those of the tables too.
    out = {
        row[-1]
        for one in root.rglob("*.files")
        for row in table(root, str(one.relative_to(root))[: -len(".files")])
        if row[4] not in ("", "in")
    }
    assert {one[2:].partition(": ")[0] for one in missing(root)[1:]} == out
    (one,) = state["repos"].values()
    assert sum(one["lacks"].values()) == len(out)
    assert "archive" in (root / "LIST.txt").read_text()


def seen(at: Path) -> dict[str, tuple[Any, ...]]:
    found: dict[str, tuple[Any, ...]] = {}
    for one in sorted(at.rglob("*")):
        info = one.lstat()
        data = one.read_bytes() if one.is_file() and not one.is_symlink() else b""
        found[str(one)] = info.st_ino, info.st_mode, info.st_mtime_ns, data
    return found


def test_a_repository_stays_as_it_is(repo: Repo) -> None:
    folder = repo.branch("work")
    for n in range(6):
        repo.commit(f"{n}.py", "x\n", repo.branch(f"b{n}"))
    repo.commit("a.py", "1\n", folder)
    repo.write("a.py", "2\n", folder)
    repo("add", "a.py", at=folder)
    repo.write("a.py", "3\n", folder)
    repo.write("app.py", "stash\n")
    repo("stash", "push", "-q")
    # Git would like to write into the index here that this file is as it was.
    os.utime(folder / "app.py", (1, 1))
    before = seen(repo.at.parent)
    copied()
    copied()
    assert seen(repo.at.parent) == before


def test_the_same_again_writes_only_the_list(repo: Repo) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    repo.write("b.py", "2\n", folder)
    for n in range(5):
        repo("branch", f"n{n}", "work")
    root, _ = copied()
    before = seen(root)
    root, _ = copied()
    after = seen(root)
    names = {
        "state.json",
        "LIST.txt",
        "MISSING.txt",
        *(f"lists/{one.name}" for one in root.glob("lists/*")),
    }
    assert {at for at in after if after[at] != before.get(at)} <= {
        str(root / one) for one in names
    } | {str(root), str(root / "lists")}
    # A new state of one piece writes this one alone.
    repo.write("b.py", "3\n", folder)
    _, state = copied()
    last = seen(root)
    new = {
        str(Path(at).relative_to(root))
        for at in last
        if Path(at).is_file() and last[at][3] != after.get(at, (0,) * 4)[3]
    }
    piece = the(state)["work"]["text"]
    assert {one for one in new if not one.startswith("files/")} - names == {
        f"{piece}.txt",
        f"{piece}.files",
    }
    assert sum(one.startswith("files/") for one in new) == 1


# ---- What the list says -------------------------------------------------------------------------------------------------------


def test_the_list_begins_with_what_is_missing(
    repo: Repo, t3: T3, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    t3.titles = {folder: ("Helper", "a parent"), folder.parent: ("Other", "")}
    t3.titles[folder] = ("Repair the till", "")
    assert run(["status"]) == 1 and "There is no copy" in capsys.readouterr().out
    assert run(["write"]) == 0
    said = capsys.readouterr().out
    assert (
        "Everything is in it." in said
        and "It has 1 piece of work from 1 repository" in said
    )
    root = copies.folder(paths.resolve())
    listed = (root / "LIST.txt").read_text()
    assert listed.splitlines()[1] == "Everything is in it."
    assert 'branch work, 1 commit: "Repair the till"' in listed
    repo.commit("docs/a.zip", "1\n", folder)
    repo.commit("docs/b.zip", "1\n", folder)
    repo.commit("c.pdf", "1\n", folder)
    repo.commit("later.pdf", "1\n", folder)
    repo.commit("huge.py", "x" * 2_000_001, folder)
    repo("branch", "done", "origin/main")
    repo("checkout", "-q", "done")
    repo.commit("done.py", "1\n")
    repo("checkout", "-q", "main")
    assert run(["write"]) == 1
    listed = (root / "LIST.txt").read_text()
    # What somebody has to look at stands apart from what never goes in, and before it.
    assert listed.splitlines()[1:3] == [
        "1 thing needs a look, because the copy lacks it or has it in another way. See below.",
        "It also lacks 4 files that never go in by rule: 2 PDFs, 2 archives.",
    ]
    assert "  ~/work/shop: 1 file over the limit\n" in listed
    # One line for each piece with the name of its text, and below it what that one lacks. The names are in the second file.
    where = "Their texts are in pieces/work/shop/"
    assert f"\n~/work/shop: 2 pieces, 1 needs a look. {where}\n" in listed
    rows = listed.splitlines()
    (at,) = (n for n, one in enumerate(rows) if "  branch work, " in one)
    name = the(copies.state_of(root))["work"]["text"].rpartition("/")[2]
    assert rows[at].endswith(
        f'  branch work, 6 commits: "Repair the till" -> {name}.txt'
    )
    said = "NOT IN IT: 1 file over the limit; not in it by rule: 2 PDFs, 2 archives"
    assert rows[at + 1].strip() == said
    assert "1 piece without a folder: done" in listed
    assert "b.zip" not in listed
    kind = "a kind that is never copied [branch work]"
    assert missing(root) == [
        "~/work/shop",
        "  huge.py: 2.0 MB, more than the 2 MB that go in [branch work]",
        f"  c.pdf: pdf, {kind}",
        f"  docs/a.zip: zip, {kind}",
        f"  docs/b.zip: zip, {kind}",
        f"  later.pdf: pdf, {kind}",
    ]
    capsys.readouterr()
    assert run(["status"]) == 1 and "1 thing needs a look" in capsys.readouterr().out
    assert run(["status", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["missing"] == left(copies.state_of(root))
    work = the(copies.state_of(root))["work"]
    assert text(root, work).startswith(
        "NOT COMPLETE. Not in the copy, or not as it is: 1 file over the limit, 2 PDFs, 2 archives.\n"
    )
    assert "docs/: 2 files, zip, a kind that is never copied" in lacks(root, work)
    assert "+1\n" in text(root, work)


def test_what_is_gone_stays_in_the_copy(repo: Repo, tmp_path: Path) -> None:
    done, dropped = repo.branch("done"), repo.branch("dropped")
    one, two = repo.commit("a.py", "1\n", done), repo.commit("b.py", "2\n", dropped)
    root, state = copied()
    piece = the(state)["dropped"]
    repo.published(one)
    for name, folder in (("done", done), ("dropped", dropped)):
        repo("worktree", "remove", str(folder))
        repo("branch", "-D", name)
    _, state = copied()
    gone = {
        row["name"]: row["reached"]
        for row in state["repos"]["~/work/shop"]["gone"].values()
    }
    assert gone == {"done": True, "dropped": False} and not the(state)
    listed = (root / "LIST.txt").read_text()
    assert f"It is not at the server -> {piece['text']}.txt" in listed
    assert "+2\n" in text(root, piece)
    repo("branch", "dropped", two)
    _, state = copied()
    assert [*the(state)] == ["dropped"] and len(
        state["repos"]["~/work/shop"]["gone"]
    ) == 1
    # The same for a repository as a whole.
    shutil.rmtree(repo.at)
    _, state = copied()
    assert not the(state) and len(state["repos"]["~/work/shop"]["gone"]) == 2


def test_a_broken_repository_hides_no_other(repo: Repo, t3: T3) -> None:
    other = Repo(repo.at.parent / "other")
    other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    (repo.at / ".git/HEAD").rename(repo.at / ".git/HEAD.away")
    _, state = copied()
    assert [*the(state, "~/work/other")] == ["main"]
    ((name, (said,)),) = left(state).items()
    assert (
        name == "~/work/shop"
        and "could not be read" in said
        and "Nothing of it was copied" in said
    )
    (repo.at / ".git/HEAD.away").rename(repo.at / ".git/HEAD")
    _, state = copied()
    assert not copies_text.lacking(state)


# ---- Settings ----------------------------------------------------------------------------------------------------------------


# ---- The folder ----------------------------------------------------------------------------------------------------------------


def test_a_run_that_was_cut_off_leaves_the_old_list(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    root, _ = copied()
    before = (root / "LIST.txt").read_bytes(), (root / "state.json").read_bytes()
    repo.commit("a.py", "2\n", folder)

    def cut_off(_: Path) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(copies, "_on_disk", cut_off)
        with pytest.raises(KeyboardInterrupt):
            copied()
    assert (
        (root / "LIST.txt").read_bytes(),
        (root / "state.json").read_bytes(),
    ) == before
    lost = next(at for at in root.glob("files/*/*") if at.read_text() == "2\n")
    lost.rename(lost.with_name(f".{lost.name}.0123456789abcdef.tmp"))
    _, state = copied()
    assert lost.read_text() == "2\n" and "+2\n" in text(root, the(state)["work"])
    assert not [*root.glob("files/*/.*")]
    # A file that somebody took out of the copy comes back too.
    lost.unlink()
    copied()
    assert lost.read_text() == "2\n"


# ---- One gate for every content -----------------------------------------------------------------------------------------------


def test_no_setting_of_git_changes_what_is_shown(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = "".join(f"{n}\n\n" for n in range(9))
    repo.commit("a.py", lines)
    repo.published()
    folder = repo.branch("work")
    repo.commit("a.py", lines.replace("4\n", "four\n"), folder)
    repo.write("a.py", lines.replace("5\n", "five\n"), folder)
    wanted = "@@ -6,7 +6,7 @@\n \n 3\n \n-4\n+four\n \n 5\n \n"
    root, state = copied()
    assert wanted in text(root, the(state)["work"])
    before = text(root, the(state)["work"])
    said = """
        [diff]\nsuppressBlankEmpty = true\nnoprefix = true\nmnemonicPrefix = true\ncontext = 0\nexternal = false
        interHunkContext = 9\nalgorithm = patience\nrenames = copies\n[color]\nui = always\n[core]\nattributesFile = {0}
        [diff "x"]\ntextconv = false\nbinary = true\n"""
    (tmp_path / "attributes").write_text("* diff=x\n* -text\n")
    everywhere = Path.home() / ".gitconfig"
    everywhere.write_text(said.format(tmp_path / "attributes"))
    with (repo.at / ".git/config").open("a") as mine:
        mine.write(everywhere.read_text())
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(everywhere))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'diff.context'='0'")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "false")
    monkeypatch.setenv("GIT_DIFF_OPTS", "-u0")
    shutil.rmtree(root)
    root, state = copied()
    assert text(root, the(state)["work"]) == before
    assert not (root / ".now").exists()


# ---- One rule for every word --------------------------------------------------------------------------------------------------

TOKEN = "ghp_" + "a1B2c3D4e5F6" * 3


def test_a_secret_in_a_name_is_nowhere(repo: Repo, t3: T3) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    folder = repo.branch(f"fix/{TOKEN}")
    base = repo("rev-parse", "HEAD")
    repo.commit(f"docs/{TOKEN}.py", "x = 1\n", folder)
    repo("update-ref", f"refs/keep/{TOKEN}", "HEAD", at=folder)
    repo.commit("fine.py", "x = 2\n", folder)
    repo("reset", "-q", "--hard", base, at=folder)
    repo.commit(f"docs/{TOKEN}.py", "x = 3\n", folder)
    repo("update-ref", f"refs/keep/old_{TOKEN}", "HEAD", at=folder)
    repo.commit(f"docs/file_{TOKEN}.py", "x = 3\n", folder)
    repo.write(f"open/{TOKEN}.py", "x = 4\n", folder)
    alone = repo.at.parent / f"alone-{TOKEN}"
    repo("worktree", "add", "-q", "--detach", str(alone))
    repo.commit("a.py", "x = 5\n", alone)
    (alone / "app.py").unlink()
    other = Repo(repo.at.parent / f"shop-{TOKEN}")
    other.commit(f"{TOKEN}.py", "x = 6\n")
    (other.at / f"{TOKEN}.py").unlink()
    t3.projects.append(other.at)
    # Two folders that differ only in their secret are still two, and a submodule with one in its path is found.
    second = "ghp_" + "b2C3d4E5f6A1" * 3
    same = Repo(repo.at.parent / f"shop-{second}")
    same.commit("a.py", "x = 7\n")
    t3.projects.append(same.at)
    allow = "-c", "protocol.file.allow=always"
    same(*allow, "submodule", "add", "-q", str(other.at), f"lib-{TOKEN}")
    same.write("new.py", "x = 8\n", same.at / f"lib-{TOKEN}")
    t3.titles[folder] = (f"Use {TOKEN}", "")
    Repo(repo.at.parent / f"stranger-{TOKEN}").commit("a.py", "1\n")
    # What Git has lost is named too.
    lost = repo.commit("lost.py", "1\n", repo.branch(f"lost-{TOKEN}"))
    (repo.at / ".git/objects" / lost[:2] / lost[2:]).unlink()
    copied()
    root, state = copied()
    for at, data in everything(root):
        assert TOKEN[4:20].encode() not in data and second[4:20].encode() not in data, (
            at
        )
    # Everybody hears of it, and the rest of the name is still there.
    lost, *_, names = left(state)["~/work/shop"]
    assert "Git lacks a part of it" in lost
    assert names == "3 files with a password or key in the name"
    named = "\n".join(missing(root))
    said = "its name has a password or key in it"
    assert re.search(
        rf"  docs/\[.+ removed\]\.py: {said} \[branch fix/\[.+ removed\], old", named
    )
    assert [len(one["pieces"]) for one in state["repos"].values()] == [4, 1, 1, 1]
    stored = [data for at, data in everything(root) if "files" in at.parts]
    assert sum(data.endswith((b"x = 7\n", b"x = 8\n")) for data in stored) == 2


# ---- What can lie in no other piece -------------------------------------------------------------------------------------------


@pytest.fixture
def inside(repo: Repo) -> tuple[Repo, Path]:
    """A submodule that is checked out in the project, and its folder there."""
    lib = Repo(repo.at.parent.parent / "server/lib")
    lib.commit("lib.py", "one\n")
    allow = "-c", "protocol.file.allow=always"
    repo(*allow, "submodule", "add", "-q", str(lib.at), "sub")
    repo("commit", "-q", "-m", "sub")
    repo.published()
    at = repo.at / "sub"
    for key, value in (("user.name", "A"), ("user.email", "a@b")):
        repo("config", key, value, at=at)
    repo("remote", "set-url", "origin", "https://git.example/team/lib.git", at=at)
    return repo, at


def test_open_work_in_a_submodule_is_copied(inside: tuple[Repo, Path]) -> None:
    repo, sub = inside
    _, state = copied()
    assert not the(state) and not the(state, "~/work/shop/sub")
    repo.write("lib.py", "two\n", sub)
    repo.write("new.py", "MARK = 1\n", sub)
    before = seen(repo.at)
    root, state = copied()
    assert seen(repo.at) == before
    # Its folder is one of its own, with its own pieces. The project itself has nothing open.
    assert not the(state)
    (one,) = the(state, "~/work/shop/sub").values()
    assert {row[-1] for row in table(root, one["text"])} == {"lib.py", "new.py"}
    assert "+MARK = 1" in text(root, one)
    # A call can name it alone.
    repo.write("new.py", "MARK = 2\n", sub)
    root, state = copied("shop/sub")
    (one,) = the(state, "~/work/shop/sub").values()
    assert "+MARK = 2" in text(root, one)


# ---- What is known of the server ----------------------------------------------------------------------------------------------


# ---- The folder, once more ----------------------------------------------------------------------------------------------------


def test_a_folder_of_somebody_else_is_refused(repo: Repo, tmp_path: Path) -> None:
    place = tmp_path / "place"
    place.mkdir()
    config = paths.resolve()
    repo.commit("a.py", "1\n", repo.branch("work"))
    # One with a file that `ls` doesn't show, one in a repository without a checkout, and copies with a link in them.
    hidden = place / "hidden"
    hidden.mkdir(mode=0o755)
    (hidden / ".env").write_text("A=1\n")
    mixed = place / "mixed"
    mixed.mkdir()
    for name in (".lock", "notes.txt"):
        (mixed / name).write_text("mine\n")
    bare = place / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    away = place / "away"
    away.mkdir()
    (away / ".mine").write_text("mine\n")
    linked, state_ = place / "linked", place / "state"
    copies.write(config, to=linked)
    shutil.rmtree(linked / "files")
    (linked / "files").symlink_to(away)
    copies.write(config, to=state_)
    (state_ / "state.json").rename(away / "state.json")
    (state_ / "state.json").symlink_to(away / "state.json")
    for to, code in (
        (hidden, "copies_folder_not_empty"),
        (mixed, "copies_folder_not_empty"),
        (bare / "copy", "copies_folder_in_repository"),
        (linked, "copies_folder_has_link"),
        (state_, "copies_folder_has_link"),
    ):
        before = seen(place)
        mode = hidden.stat().st_mode
        with pytest.raises(HarnessError, match=code):
            copies.write(config, to=to)
        assert seen(place) == before and hidden.stat().st_mode == mode
    # Of a link on the way to it counts where it leads. A Mac has one before its own /tmp.
    (place / "way").symlink_to(away)
    root, _ = copies.write(config, to=place / "way/copy")
    assert (away / "copy/LIST.txt").is_file() and not root.stat().st_mode & 0o077
    (repo.at / "docs").mkdir()
    (place / "in").symlink_to(repo.at / "docs")
    with pytest.raises(HarnessError, match="copies_folder_in_repository"):
        copies.write(config, to=place / "in/copy")


# ---- What the list says, once more --------------------------------------------------------------------------------------------


# ---- A run that ends at any moment ---------------------------------------------------------------------------------------------


# ---- After a new rule the copy is made anew -----------------------------------------------------------------------------------


@pytest.mark.parametrize("rule", ["", "another"])
def test_a_link_in_the_copy_leads_nobody_out_of_it(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "a = 1\n", folder)
    root, state = copied()
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "notes").write_text("mine alone\n")
    piece = the(state)["work"]["text"]
    version = next(at for at in root.glob("files/*/*") if at.read_text() == "a = 1\n")
    if rule:
        monkeypatch.setattr(copies, "RULE", rule)
    before = {at.name: at.read_bytes() for at in mine.iterdir()}
    for at in (
        *(version, version.parent, root / f"{piece}.files", root / f"{piece}.txt"),
        *((root / piece).parent, next(root.glob("lists/*"))),
    ):
        aside = at.with_name(f"{at.name}-aside")
        at.rename(aside)
        at.symlink_to(mine if aside.is_dir() else mine / "notes")
        was = seen(root)
        with pytest.raises(HarnessError, match="copies_folder_has_link") as told:
            copied()
        assert str(at) in str(told.value.raw_paths) and seen(root) == was
        assert {one.name: one.read_bytes() for one in mine.iterdir()} == before
        at.unlink()
        aside.rename(at)
    # What somebody has put beside our own is no matter of ours.
    (root / "way").symlink_to(mine)
    copied()
    assert (root / "way").is_symlink()


# ---- What Git lacks, and submodules ---------------------------------------------------------------------------------------------


def test_every_night_it_runs_by_itself_after_the_daily_text(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = paths.resolve()
    config.ensure_config_dir(config.history_toml.parent)
    config.history_toml.write_text('time_zone = "Asia/Kolkata"\nnightly = "23:58"\n')
    service, timer = copies_night.units().values()
    assert "\nOnCalendar=*-*-* 00:03:00 Asia/Kolkata\n" in timer
    assert "\nAfter=harness-history.service\n" in service
    assert f'"{config.home}/.local/bin/harness" copies write --gives-way\n' in service
    # A checkout changes nothing on its machine.
    with pytest.raises(HarnessError, match="copies_not_installed"):
        copies_night.apply()
    # There is something to look at, which is no failure of the run.
    (repo.at / "keys.py").write_text(f'KEY = "{KEY}"\n')
    assert (run(["write"]), run(["write", "--gives-way"])) == (1, 0)
    assert "1 thing" in copies_night.last(config)
    # systemd starts one that ends with 75 again.

    def busy(*_: object) -> None:
        raise HarnessError("state_lock_busy")

    with monkeypatch.context() as patch:
        patch.setattr(copies, "write", busy)
        assert (run(["write"]), run(["write", "--gives-way"])) == (1, 75)

    def held(_: object) -> bool:
        return True

    with monkeypatch.context() as patch:
        patch.setattr(room, "paused", held)
        assert run(["write", "--gives-way"]) == 75
    assert "The nightly run tries it again." in capsys.readouterr().err
    # A run that could copy nothing is one, and then a person hears of it.
    monkeypatch.setattr(copies, "FREE_GB", 10**9)
    assert run(["write", "--gives-way"]) == 1
