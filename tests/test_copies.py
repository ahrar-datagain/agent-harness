"""The copy of unfinished work: nothing of it is missing without a word, no secret is in it, and no repository is touched."""

import hashlib
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tests.test_copies_pieces import SERVER, Repo, change
from tests.test_credential_text import BODY, KEY

from harness_cli.copies import run
from harness_core import (
    copies,
    copies_allowed,
    copies_text,
    credential_text,
    files,
    paths,
    secret_files,
    threads,
)
from harness_core.errors import HarnessError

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


def missing(root: Path) -> list[str]:
    """The names in the second file."""
    return (root / "MISSING.txt").read_text().split("\n")[3:-1]


def table(root: Path, at: str) -> list[list[str]]:
    raw = (root / f"{at}.files").read_text()
    return [row.split("\t") for row in raw.partition("\n\n")[2].splitlines()]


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
    assert "=== was.py (changed)\nIts lines are not shown" in work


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
    assert left(state) == {"~/work/shop": ["1 file named like a secret"]}
    # Of a link only stands there where it leads to.
    (link,) = (
        row for row in table(root, the(state)["work"]["text"]) if row[-1] == "link.py"
    )
    assert (root / f"files/{link[3][:2]}/{link[3]}.txt").read_text() == path


def test_a_link_to_a_folder_is_not_followed(repo: Repo, tmp_path: Path) -> None:
    folder = repo.branch("work")
    repo.commit("sub/app.py", "x = 1\n", folder)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/app.py").write_text("MARK\n")
    shutil.rmtree(folder / "sub")
    (folder / "sub").symlink_to(tmp_path / "outside")
    os.mkfifo(folder / "pipe.py")
    root, state = copied()
    assert not [at for at, data in everything(root) if b"MARK" in data]
    rows = {
        row[-1]: row
        for row in table(root, the(state)["work"]["text"])
        if row[0] == "open"
    }
    assert rows["sub"][2] == "120000" and rows["sub/app.py"][1] == "deleted"


def test_with_a_new_rule_everything_is_looked_at_anew(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, gone = repo.branch("work"), repo.branch("gone")
    repo.commit("a.py", "word = NEWSECRET\nx = 1\n", folder)
    repo.commit("b.py", "word = NEWSECRET\nx = 2\n", gone)
    root, state = copied()
    assert sum(b"NEWSECRET" in data for _, data in everything(root)) == 4
    repo("worktree", "remove", "--force", str(gone))
    repo("branch", "-D", "gone")
    copied()
    real = credential_text.in_code

    def in_code(said: str) -> list[Any]:
        at = said.find("NEWSECRET")
        found = credential_text.Found(at, at + 9, "word", True)
        return [found] if at >= 0 else real(said)

    monkeypatch.setattr(credential_text, "in_code", in_code)
    assert sum(b"NEWSECRET" in data for _, data in everything(root)) == 4
    monkeypatch.setattr(copies, "RULE", "another")
    _, state = copied()
    assert not [at for at, data in everything(root) if b"NEWSECRET" in data]
    assert lacks(root, the(state)["work"]) == [
        "a.py: a password or key was cut out (word)"
    ]
    # Of the piece that is gone the files and its table are still there.
    (last,) = state["repos"]["~/work/shop"]["gone"].values()
    (row,) = table(root, last["text"])
    assert "x = 2" in (root / f"files/{row[3][:2]}/{row[3]}-cut.txt").read_text()


def test_a_new_rule_counts_for_all_that_was_copied_before(
    repo: Repo, t3: T3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also for what is gone since, for what was cut already, for names, for sql, and for a project that this call leaves
    out."""
    other = Repo(repo.at.parent.parent / "away/other")
    t3.projects.append(other.at)
    for at in (repo, other):
        for n in range(5):
            at("branch", f"n{n}") if n else at.commit("shared.yml", "NEWNAME shared\n")
        for name in ("here", "gone"):
            folder = at.branch(name)
            cut = f"U = '{ADDRESS}'\nw = NEWSECRET\n# {name}\n"
            at.commit("cut.py", cut, folder)
            at.commit("key.yml", f"u: {ADDRESS}\n# {name}\n", folder)
            at.commit("whole.py", f"w = NEWSECRET\n# {name}\n", folder)
            at.commit("vault.yml", f"NEWNAME {name}\n", folder)
            at.commit("same.md", f"NEWNAME {name}\n", folder)
            at.commit("make.sql", f"create table {name} (a int);\n", folder)
            at.commit("fine.py", f"fine = '{name}'\n", folder)
        copied()
        at("worktree", "remove", "--force", str(folder))
        at("branch", "-D", "gone")
    root, state = copied()
    rows = [one for each in state["repos"].values() for one in each["gone"].values()]
    assert [one["lacks"] for one in rows] == [
        {"file* with a password or key cut out": 2}
    ] * 2
    stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
    assert stored.count(b"NEWSECRET") == 4 and stored.count(b"NEWNAME") == 3

    in_code, by_path = credential_text.in_code, secret_files.by_path

    def word(said: str) -> list[Any]:
        at = said.find("NEWSECRET")
        found = [credential_text.Found(at, at + 9, "word", True)] if at >= 0 else []
        return sorted(found + in_code(said))

    monkeypatch.setattr(credential_text, "in_code", word)

    def name_(path: str) -> bool:
        return path.endswith(".yml") or by_path(path)

    def no(_: str) -> bool:
        return False

    monkeypatch.setattr(secret_files, "by_path", name_)
    monkeypatch.setattr(copies_allowed, "only_defines", no)
    monkeypatch.setattr(copies, "RULE", "another")
    root, state = copied("shop")
    for at, data in everything(root):
        assert b"NEWSECRET" not in data, at
        assert b"NEWNAME shared" not in data, at
    stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
    # The same content under a name that may go in is still there.
    assert stored.count(b"NEWNAME") == 2 and b"create table" not in stored
    assert stored.count(b"fine = ") == 2
    lacks_ = {
        "file* with a password or key cut out": 2,
        "file* named like a secret": 2,
        "sql file* that may hold data": 1,
    }
    for name, each in state["repos"].items():
        found = {one["name"]: one for one in each["pieces"].values()}
        for one in (found["here"], *each["gone"].values()):
            assert one["lacks"] == lacks_, (name, one["name"])
            said = text(root, one)
            assert said.startswith("NOT COMPLETE. ") and "1 sql file" in said
            state_ = {row[-1]: row[4] for row in table(root, one["text"])}
            assert state_["same.md"] == state_["fine.py"] == "in"
            assert state_["cut.py"].startswith("cut: ") and "word" in state_["cut.py"]
            assert "dsn secret" in state_["cut.py"]
        assert each["shared"] == {"file* named like a secret": 1}
    # What the tables say is there, and nothing else.
    ends = {"in": ".txt", "cut": "-cut.txt"}
    there = {
        row[3] + ends[row[4].partition(":")[0]]
        for one in root.rglob("*.files")
        for row in table(root, str(one.relative_to(root))[: -len(".files")])
        if row[4].partition(":")[0] in ends
    }
    assert there == {one.name for one in root.glob("files/*/*")}
    before = seen(root / "files")
    _, state = copied()
    assert seen(root / "files") == before


def test_a_new_rule_that_was_cut_off_is_applied_again(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("gone")
    for n in range(4):
        repo.commit(f"{n}.py", f"w = NEWSECRET\nx = {n}\n", folder)
    root, _ = copied()
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "gone")
    copied()
    real = credential_text.in_code

    def word(said: str) -> list[Any]:
        at = said.find("NEWSECRET")
        found = [credential_text.Found(at, at + 9, "word", True)] if at >= 0 else []
        return sorted(found + real(said))

    monkeypatch.setattr(credential_text, "in_code", word)
    monkeypatch.setattr(copies, "RULE", "another")
    # Wherever it ends, the next run has what it needs to say of each file what is there.
    for name in ("atomic_write", "unlink"):
        for n in range(1, 9):
            left_ = itertools.count(n, -1)

            def fail(*args: Any, **named: Any) -> None:
                if not next(left_):
                    raise KeyboardInterrupt
                real_(*args, **named)

            with monkeypatch.context() as patch:
                place = files if name == "atomic_write" else Path
                real_ = getattr(place, name)
                patch.setattr(place, name, fail)
                with suppress(KeyboardInterrupt):
                    copied()
    _, state = copied()
    (one,) = state["repos"]["~/work/shop"]["gone"].values()
    assert one["lacks"] == {"file* with a password or key cut out": 4}
    assert [row[4] for row in table(root, one["text"])] == ["cut: word"] * 4
    assert not [at for at, data in everything(root) if b"NEWSECRET" in data]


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


def test_every_path_fits_into_one_line() -> None:
    odd = [
        "a b",
        'say "x"',
        '"x"',
        "back\\slash",
        "two\nlines",
        "tab\t",
        "ü",
        "\udcff",
        "\u2028",
    ]
    for path in odd:
        said = copies_text.quoted(path)
        assert plain(said) == path and len(said.splitlines()) == 1 and "\t" not in said


@pytest.mark.parametrize("seed", range(5))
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
    (its,) = copies_text.lacking(state).values()
    assert sum(its.values()) == len(out)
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
    assert listed.splitlines()[1] == "5 things are not in it, see below."
    assert "  ~/work/shop: 2 PDFs, 2 archives, 1 file over the limit\n" in listed
    # One line for each piece, and below it what that one lacks. The names are in the second file.
    assert "\n~/work/shop: 2 pieces, 1 not complete\n" in listed
    rows = listed.splitlines()
    (at,) = (n for n, one in enumerate(rows) if "  branch work, " in one)
    assert rows[at].endswith('  branch work, 6 commits: "Repair the till"')
    said = "NOT IN IT: 2 PDFs, 2 archives, 1 file over the limit"
    assert rows[at + 1].strip() == said
    assert "1 piece without a folder: done" in listed
    assert "b.zip" not in listed
    kind = "a kind that is never copied [branch work]"
    assert missing(root) == [
        "~/work/shop",
        f"  c.pdf: pdf, {kind}",
        f"  docs/a.zip: zip, {kind}",
        f"  docs/b.zip: zip, {kind}",
        "  huge.py: 2.0 MB, more than the 2 MB that go in [branch work]",
        f"  later.pdf: pdf, {kind}",
    ]
    capsys.readouterr()
    assert run(["status"]) == 1 and "5 things are not in it" in capsys.readouterr().out
    assert run(["status", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["missing"] == left(copies.state_of(root))
    work = the(copies.state_of(root))["work"]
    said = said.removeprefix("NOT IN IT: ")
    assert text(root, work).startswith(
        f"NOT COMPLETE. Not in the copy, or not as it is: {said}.\n"
    )
    assert "docs/: 2 files, zip, a kind that is never copied" in lacks(root, work)
    assert "+1\n" in text(root, work)


def test_every_kind_that_stays_out_always_has_a_word_of_its_own() -> None:
    for end in copies_allowed.NEVER:
        why = copies_allowed.why_not(f"a.{end}", "100644", True)
        one = copies_text.File("committed", "new", "100644", "1", "out", why, "a")
        (said,) = copies_text.lacks(copies_text.reasons([one]))
        assert not said.startswith(f"{end} "), end


def test_what_many_branches_share_and_lack_is_said_once(repo: Repo) -> None:
    for name in "abc":
        repo.commit(f"{name}.zip", "1\n")
    repo.commit("key.py", f"URL = '{ADDRESS}'\n")
    for n in range(8):
        repo("branch", f"n{n}")
    folder = repo.branch("work")
    # This one has its own version of a file, so what the common line lacks of it says nothing here.
    repo.commit("key.py", "clean = 1\n", folder)
    for n in range(8):
        repo.commit(f"p{n}.pdf", "1\n", folder)
    for end in ("png", "docx", "xlsx", "zip", "mp4", "woff2", "db"):
        repo.commit(f"q.{end}", "1\n", folder)
    root, state = copied()
    listed = (root / "LIST.txt").read_text()
    shared = "3 archives, 1 file with a password or key cut out"
    assert "\n~/work/shop: 10 pieces, 1 not complete\n" in listed
    assert f"  What many of them share, NOT IN IT: {shared}\n" in listed
    assert listed.count("3 archives") == 1
    assert "  ~/work/shop: 8 PDFs, 4 archives, 1 database file, " in listed
    said = "NOT IN IT: 8 PDFs, 1 archive, 1 database file, 1 font, 1 office file, 1 picture and 2 more\n"
    assert said in listed
    under = text(root, the(state)["work"]).partition("COMMON LINE THAT IT STANDS ON\n")
    assert under[2].partition("\n\n")[0].strip() == (
        "./: 3 files, zip, a kind that is never copied"
    )
    assert "  a.zip: zip, a kind that is never copied [what many branches share]" in (
        missing(root)
    )


def test_what_a_piece_lacks_of_all_common_lines_below_it(repo: Repo) -> None:
    lines = [
        ("old.zip", "1\n"),
        ("again.zip", "1\n"),
        ("key.py", f"U = '{ADDRESS}'\n"),
    ]
    for path, said in lines:
        repo.commit(path, said)
    for n in range(5):
        repo("branch", f"low{n}")
    repo.commit("key.py", "clean = 1\n")
    repo.commit("new.zip", "1\n")
    for n in range(5):
        repo("branch", f"high{n}")
    folder = repo.branch("work")
    repo("rm", "-q", "again.zip", at=folder)
    repo("commit", "-q", "-m", "less", at=folder)
    root, state = copied()
    assert len(state["repos"]["~/work/shop"]["lines"]) == 2
    said = text(root, the(state)["work"])
    assert said.startswith("COMPLETE but for the common line that it stands on")
    assert "\n~/work/shop: 12 pieces\n" in (root / "LIST.txt").read_text()
    # What a later line cleaned up or the piece took away is no longer missing.
    under = said.partition("COMMON LINE THAT IT STANDS ON\n")[2].partition("\n\n")[0]
    assert under.strip() == "./: 2 files, zip, a kind that is never copied"
    under = text(root, the(state)["low1"]).partition("THAT IT STANDS ON\n")[2]
    assert "key.py: a password or key was cut out" in under and "2 files" in under


def test_a_branch_without_a_folder_that_lacks_something_has_its_line(
    repo: Repo,
) -> None:
    for name, path in (("whole", "a.py"), ("part", "a.zip")):
        repo("checkout", "-q", "-b", name, "origin/main")
        repo.commit(path, "1\n")
    repo("checkout", "-q", "main")
    root, _ = copied()
    rows = (root / "LIST.txt").read_text().splitlines()
    (at,) = (n for n, one in enumerate(rows) if "  branch part, 1 commit" in one)
    assert rows[at + 1].strip() == "NOT IN IT: 1 archive"
    assert rows[at + 2].endswith("1 piece without a folder: whole")


def test_of_a_commit_all_text_goes_in_and_of_the_rest_what_is_on_the_list(
    repo: Repo,
) -> None:
    """Whoever commits a file means it for others. What lies about in a folder or was put aside can be anything."""
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    folder = repo.branch("work")
    base = repo("rev-parse", "HEAD")
    names = ("a.json", "a.csv", "LICENSE", "a.go", "a.png")
    for name in names:
        repo.write(f"kept/{name}", f"KEPT {name}\n", folder)
        repo.write(name, f"STASH {name}\n")
    repo("stash", "push", "-q", "-u", "-m", "s", "--", *names)
    repo("add", "kept", at=folder)
    repo("commit", "-q", "-m", "x", at=folder)
    repo("update-ref", "refs/keep/one", "HEAD", at=folder)
    repo("reset", "-q", "--hard", base, at=folder)
    for name in names:
        repo.commit(name, f"COMMIT {name}\n", folder)
    for name in names:
        repo.write(f"open/{name}", f"OPEN {name}\n", folder)
        repo.write(name, f"CHANGED {name}\n", folder)
        repo.write(f"staged/{name}", f"STAGED {name}\n", folder)
        repo("add", f"staged/{name}", at=folder)
        repo.write(f"staged/{name}", f"LATER {name}\n", folder)
    root, state = copied()
    stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
    for name in names[:4]:
        assert f"COMMIT {name}\n".encode() in stored
    assert b"COMMIT a.png" not in stored
    for word in ("OPEN", "CHANGED", "STAGED", "LATER", "STASH", "KEPT"):
        its = [name for name in names if f"{word} {name}\n".encode() in stored]
        assert its == ["a.go"], word
    # Not even its lines are shown, and everybody hears of it.
    for at, data in everything(root):
        if "files" not in at.parts:
            assert b"CHANGED a.json" not in data and b"KEPT a.csv" not in data, at
    said = "json, a kind that goes in only from a commit"
    named = "\n".join(missing(root))
    for path in ("a.json", "open/a.json", "staged/a.json", "kept/a.json"):
        assert f"  {path}: {said} [" in named
    assert "  a.png: png, a kind that is never copied [" in named
    # Of what is gone a new rule asks the tables alone, and they know what was meant for others.
    before = seen(root / "files")
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-q", "-D", "work")
    state["rule"] = "before"
    (root / "state.json").write_text(json.dumps(state))
    copied()
    assert {*seen(root / "files")} == {*before}


def test_a_file_that_may_hold_a_password_is_there_and_named(repo: Repo) -> None:
    for n in range(5):
        repo("branch", f"n{n}") if n else repo.commit("ci.yml", "token: Winter-26\n")
    folder = repo.branch("work")
    repo.commit("tests/a.py", 'password = "Winter-26"\n', folder)
    repo.commit("fine.py", "password: str\n", folder)
    cut = f"U = '{ADDRESS}'\npassword = 'Winter-26'\n"
    repo.commit("both.py", cut, folder)
    repo.write("open.py", 'password = "Winter-26"\n', folder)
    root, state = copied()
    # It is there as it is, so it doesn't count as missing.
    assert left(state) == {"~/work/shop": ["1 file with a password or key cut out"]}
    title = "IN THE COPY AS IT IS, BUT MAY HOLD A PASSWORD\n"
    said = text(root, the(state)["work"]).partition(title)[2].partition("\n\n")[0]
    assert said.split() == ["open.py", "both.py", "tests/a.py"]
    title = "IN THE COPY AS THEY ARE, BUT THEY MAY HOLD A PASSWORD\n\n"
    listed = (root / "LIST.txt").read_text().partition(title)[2]
    assert listed.startswith("  ~/work/shop: 4 files\n")
    names = (root / "MISSING.txt").read_text().partition(title)[2]
    assert names.splitlines() == [
        "~/work/shop",
        "  both.py [branch work]",
        "  ci.yml [what many branches share]",
        "  open.py [branch work]",
        "  tests/a.py [branch work]",
    ]
    stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
    assert stored.count(b"Winter-26") == 3 and b"tr0ub4dor" not in stored


def test_a_file_that_is_gone_says_when(repo: Repo) -> None:
    (repo.at / "app.py").unlink()
    os.utime(repo.at, (1_750_000_000, 1_750_000_000))
    _, state = copied()
    assert the(state)["main"]["when"] == 1_750_000_000


def test_a_table_that_somebody_took_away_is_named(repo: Repo, t3: T3) -> None:
    other = Repo(repo.at.parent / "other")
    other.commit("a.zip", "1\n")
    t3.projects.append(other.at)
    root, state = copied()
    at = f"{the(state, '~/work/other')['main']['text']}.files"
    (root / at).unlink()
    copied("shop")
    assert missing(root)[1] == f"  somebody took {at} away [branch main]"
    copied()
    assert missing(root)[1].startswith("  a.zip: ")


def test_repositories_that_no_project_knows_are_named(
    repo: Repo, tmp_path: Path
) -> None:
    Repo(repo.at.parent / "stranger").commit("a.py", "1\n")
    Repo(tmp_path / "home/far/away").commit("a.py", "1\n")
    repo.branch("tree")
    root, state = copied()
    assert left(state) == {"~/work/stranger": ["not copied, no project knows it"]}
    assert "~/work/stranger" in (root / "LIST.txt").read_text()
    assert missing(root) == ["~/work/stranger", "  not copied, no project knows it"]
    # Whoever names one by its folder has it from then on.
    _, state = copied(str(tmp_path / "home/far/away"))
    _, state = copied()
    assert {*state["repos"]} == {"~/work/shop", "~/far/away"}


def test_a_call_for_one_project_leaves_the_others_as_they_were(
    repo: Repo, t3: T3, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every look at the clock takes a minute, as if a run took long.
    clock = itertools.count(1_790_000_000, 60)
    slow = SimpleNamespace(time=lambda: next(clock), strftime=time.strftime)
    monkeypatch.setattr(copies, "time", slow)
    other = Repo(repo.at.parent.parent / "other/shop2")
    other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    _, state = copied("shop2")
    ((name, (said,)),) = left(state).items()
    assert name == "~/work/shop" and "not copied yet" in said
    root, state = copied()
    assert not copies_text.lacking(state)
    assert "It was not copied since." not in (root / "LIST.txt").read_text()
    at = state["repos"]["~/other/shop2"]["at"]
    root, state = copied("work/shop")
    assert state["repos"]["~/other/shop2"]["at"] == at
    assert (root / "LIST.txt").read_text().count("It was not copied since.") == 1
    with pytest.raises(HarnessError, match="copies_project_unknown"):
        copied("hop")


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


def test_what_is_gone_and_lacks_something_is_said_on_top_and_by_name(
    repo: Repo,
) -> None:
    folder = repo.branch("dropped")
    repo.commit("only.zip", "1\n", folder)
    repo.commit("a.py", "1\n", repo.branch("fine"))
    copied()
    for name in ("dropped", "fine"):
        repo("worktree", "remove", str(repo.at.parent / name))
        repo("branch", "-D", name)
    root, state = copied()
    # Nothing can bring it back any more, so it doesn't count as missing in the work of today.
    assert not left(state)
    said = (root / "LIST.txt").read_text()
    assert "\nEverything is in it.\n" in said
    top = "Of 2 pieces that are no longer on this machine, 1 lacks something."
    assert top in said.partition("THE WORK")[0]
    assert "NOT IN IT: 1 archive" in said.partition("NO LONGER")[2]
    kind = "zip, a kind that is never copied"
    assert missing(root)[1:] == [f"  only.zip: {kind} [branch dropped, no longer here]"]


def test_what_is_the_matter_with_a_whole_piece_is_in_both_lists(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    (folder / ".git").write_text("gitdir: /nowhere\n")
    root, state = copied()
    (said,) = left(state)["~/work/shop"]
    assert said == "its open files (it could not be read)"
    assert missing(root)[1] == f"  {said} [branch work]"
    assert said in (root / "LIST.txt").read_text()
    assert lacks(root, the(state)["work"]) == [said]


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


def test_only_the_main_folder_says_what_a_project_wants(repo: Repo) -> None:
    folder = repo.branch("work")
    repo.write(
        ".harness.toml",
        '[copies]\nlines = ["origin/none"]\n[migrations]\nqa = "origin/next"\n',
    )
    tip = repo.commit("a.py", "x" * 4000 + "\n", folder)
    repo("update-ref", "refs/keep/old", tip)
    repo.commit("a.py", "1\n", folder)
    repo("reset", "-q", "--hard", "HEAD~1", at=folder)
    root, state = copied()
    assert not state["repos"]["~/work/shop"]["old"]
    wide = '[copies]\npaths = ["**/*.json"]\nold = ["refs/keep"]\nfile_mb = 0.003\n'
    repo.write(".harness.toml", wide)
    repo.write(".harness.toml", wide.replace("0.003", "0.001"), folder)
    repo.write("data.json", "MARK\n", folder)
    repo.write("b.py", "y" * 2000 + "\n", folder)
    _, state = copied()
    said = lacks(root, the(state)["work"])
    assert "a.py: 0.0 MB, more than the 0.003 MB that go in" in said
    assert not any("b.py" in one for one in said)
    assert not [at for at, data in everything(root) if b"MARK" in data]
    listed = (root / "LIST.txt").read_text()
    assert "nobody has confirmed it yet: **/*.json" in listed
    repo.write(".harness.toml", "[copies]\npath = []\n")
    _, state = copied()
    assert (
        "its settings could not be read" in state["repos"]["~/work/shop"]["trouble"][0]
    )


def test_a_piece_has_room_for_so_much(repo: Repo) -> None:
    folder = repo.branch("work")
    repo.write(".harness.toml", "[copies]\npiece_mb = 0.01\n")
    for name in "abc":
        repo.commit(f"{name}.py", name * 4000, folder)
    repo.write("z.py", "z" * 4000, folder)
    root, state = copied()
    # What is in no commit goes first, because nobody else has it.
    said = lacks(root, the(state)["work"])
    assert [one[:5] for one in said] == ["b.py:", "c.py:"]
    assert left(state) == {"~/work/shop": ["2 files over the limit of one piece"]}
    # The same limit counts for open files among each other.
    repo.write("y.py", "y" * 7000, folder)
    root, state = copied()
    said = lacks(root, the(state)["work"])
    assert [one[:5] for one in said] == ["z.py:", "a.py:", "b.py:", "c.py:"]


def test_old_states_by_week(repo: Repo) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep/"]\n')
    folder = repo.branch("work")
    base = repo("rev-parse", "HEAD")
    for n in range(4):
        repo.clock += 4 * 86_400
        repo("update-ref", f"refs/keep/s{n}", repo.commit(f"{n}.py", f"{n}\n", folder))
        repo("reset", "-q", "--hard", base, at=folder)
    repo("update-ref", "refs/keep/zip", repo.commit("a.zip", "1\n", folder))
    repo("reset", "-q", "--hard", base, at=folder)
    root, state = copied()
    old = state["repos"]["~/work/shop"]["old"]
    assert sum(week["states"] for week in old.values()) == 5 and len(old) in (2, 3)
    last = max(old)
    assert old[last]["lacks"] == {"archive*": 1}
    listed = (root / "LIST.txt").read_text()
    assert (
        f"~/work/shop, {last}: {old[last]['states']} states -> {old[last]['text']}.txt"
        "  NOT IN IT: 1 archive\n" in listed
    )
    said = (root / f"{old[last]['text']}.txt").read_text()
    assert "refs/keep/zip" in said and "a kind that is never copied" in said


# ---- The folder ----------------------------------------------------------------------------------------------------------------


def test_the_folder_is_only_for_its_owner_and_in_no_repository(
    repo: Repo, tmp_path: Path
) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    old = os.umask(0)
    try:
        root, _ = copied()
    finally:
        os.umask(old)
    assert root.is_relative_to(paths.resolve().state)
    for at in (root, *root.rglob("*")):
        assert not at.stat().st_mode & 0o077, at
    config = paths.resolve()
    for to, code in (
        (repo.at / "a/b", "copies_folder_in_repository"),
        (repo.at.parent / "work/b", "copies_folder_in_repository"),
        (repo.at.parent, "copies_folder_not_empty"),
    ):
        before = seen(repo.at.parent)
        with pytest.raises(HarnessError, match=code):
            copies.write(config, to=to)
        assert seen(repo.at.parent) == before
    root, state = copies.write(config, to=tmp_path / "elsewhere/copy")
    assert root == tmp_path / "elsewhere/copy" and state["repos"]
    data = (root / "state.json").read_text().replace('"form":1', '"form":2')
    (root / "state.json").write_text(data)
    with pytest.raises(HarnessError, match="copies_form_changed"):
        copies.write(config, to=root)


def test_one_run_at_a_time_and_only_with_room_on_the_disk(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    root, _ = copied()
    held, over = threading.Event(), threading.Event()

    def hold() -> None:
        with files.exclusive_lock(root / ".lock"):
            held.set()
            over.wait(20)

    other = threading.Thread(target=hold)
    other.start()
    held.wait(20)
    try:
        assert run(["write"]) == 1 and "Another run" in capsys.readouterr().err
    finally:
        over.set()
        other.join()

    def full(_: Path) -> SimpleNamespace:
        return SimpleNamespace(free=int(19.9e9))

    monkeypatch.setattr(shutil, "disk_usage", full)
    _, state = copied()
    (((said,),)) = left(state).values()
    assert said.startswith("less than 20 GB") and "as it was copied last" in said
    assert [*the(state)] == ["work"]


def test_a_run_that_was_cut_off_leaves_the_old_list(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    root, _ = copied()
    before = (root / "LIST.txt").read_bytes(), (root / "state.json").read_bytes()
    repo.commit("a.py", "2\n", folder)
    with monkeypatch.context() as patch:
        patch.setattr(os, "sync", lambda: (_ for _ in ()).throw(KeyboardInterrupt))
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


def test_a_commit_that_the_call_puts_at_the_server(repo: Repo) -> None:
    repo("remote", "remove", "origin")
    tip = repo("rev-parse", "HEAD")
    repo.commit("a.py", "1\n")
    _, state = copied()
    assert the(state)["main"]["commits"] == 2 and not the(state)["main"]["base"]
    _, state = copied(told=(tip[:10],))
    assert the(state)["main"]["commits"] == 1 and the(state)["main"]["base"] == tip
    with pytest.raises(HarnessError, match="copies_commit_unknown"):
        copied(told=("0123456",))


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[Repo, str]]:
    """A server that Git really asks, and its address."""
    bare = tmp_path / "server"
    made = Repo(bare / "shop")

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args, directory=str(bare))

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, args=(0.02,))
        thread.start()
        yield made, f"http://127.0.0.1:{http.server_port}/shop/.git"
        http.shutdown()
        thread.join()


def test_the_server_is_asked_only_if_the_call_says_so(
    repo: Repo, server: tuple[Repo, str]
) -> None:
    there, url = server
    there("fetch", "-q", str(repo.at), "refs/remotes/origin/main:refs/heads/main", "-u")
    repo("remote", "set-url", "origin", url)
    repo.write(".harness.toml", '[copies]\nlines = ["origin/next"]\n')
    folder = repo.branch("work")
    one = repo.commit("a.py", "1\n", folder)
    repo.commit("b.py", "2\n", folder)
    base = repo("rev-parse", "origin/main")

    def stands(line: str, oid: str = "") -> None:
        there("fetch", "-q", str(repo.at), "+refs/heads/*:refs/tmp/*")
        there("update-ref", *([f"refs/heads/{line}", oid] if oid else ["-d", line]))
        there("update-server-info")

    def fetched(line: str, oid: str, when: int) -> None:
        """As a fetch leaves it here."""
        log = repo.at / ".git/logs/refs/remotes/origin" / line
        log.parent.mkdir(parents=True, exist_ok=True)
        repo("update-ref", f"refs/remotes/origin/{line}", oid)
        log.write_text(f"{'0' * 40} {oid} A <a@b> {when} +0000\tfetch\n")

    def run(*ask: str) -> tuple[dict[str, tuple[str, str]], list[str]]:
        root, state = copied(ask=ask)
        its = state["repos"]["~/work/shop"]["server"]
        left = [row[-1] for row in table(root, the(state)["work"]["text"])]
        return {line: (oid, how) for line, (oid, _, how) in its.items()}, left

    now = int(time.time())
    fetched("main", base, now - 90_000)
    stands("main", one)
    before = seen(repo.at)
    assert run() == ({"origin/main": (base, "fetched")}, ["a.py", "b.py"])
    # What the server has since then is no unfinished work any more. Nothing is fetched for that, and later runs know it.
    for ask in ("shop",), ():
        assert run(*ask) == ({"origin/main": (one, "asked")}, ["b.py"])
    assert seen(repo.at) == before
    listed = " ".join((copied()[0] / "LIST.txt").read_text().split())
    assert f"origin/main at {one[:12]}, as the server said on " in listed
    # The server goes on, to a commit that is not here. Then what was fetched counts, because there is nothing better.
    stands("main", there.commit("c.py", "3\n"))
    for ask in ("all",), ():
        assert run(*ask) == ({"origin/main": (base, "fetched")}, ["a.py", "b.py"])
    # A line that the server does not have any more does not last, although an earlier fetch still shows it.
    stands("main", base)
    fetched("next", one, now - 90_000)
    for ask in ("shop",), ():
        assert run(*ask) == ({"origin/main": (base, "asked")}, ["a.py", "b.py"])
    # Nor does what somebody has taken back from a line there.
    stands("next", base)
    for ask in ("shop",), ():
        said, left = run(*ask)
        assert said["origin/next"] == (base, "asked") and left == ["a.py", "b.py"]
    # What a fetch brings after the answer is newer.
    fetched("next", one, now + 90)
    said, left = run()
    assert said["origin/next"] == (one, "fetched") and left == ["b.py"]
    # If Git does not know when it came, the answer counts.
    (repo.at / ".git/logs/refs/remotes/origin/next").unlink()
    assert run()[0]["origin/next"] == (base, "asked")


def test_a_line_that_nobody_asked_for_counts_as_it_was_fetched(
    repo: Repo, server: tuple[Repo, str]
) -> None:
    there, url = server
    base = repo("rev-parse", "origin/main")
    there("fetch", "-q", str(repo.at), f"{base}:refs/heads/main", "-u")
    there("update-server-info")
    repo("remote", "set-url", "origin", url)
    tip = repo.commit("a.py", "1\n", repo.branch("work"))
    copied(ask=("shop",))
    # The project names this line only now. The earlier answer says nothing about it.
    repo("update-ref", "refs/remotes/origin/next", tip)
    repo.write(".harness.toml", '[copies]\nlines = ["origin/next"]\n')
    _, state = copied()
    assert state["repos"]["~/work/shop"]["server"]["origin/next"][::2] == [
        tip,
        "fetched",
    ]


def test_a_server_that_does_not_answer_is_named_and_holds_nothing_up(
    repo: Repo,
) -> None:
    repo("remote", "set-url", "origin", "http://127.0.0.1:9/shop.git")
    repo.commit("a.py", "1\n", repo.branch("work"))
    begin = time.monotonic()
    root, state = copied(ask=("all",))
    assert time.monotonic() - begin < 10
    assert state["repos"]["~/work/shop"]["silent"] == ["origin"]
    listed = (root / "LIST.txt").read_text()
    assert "origin did not answer" in listed and [*the(state)] == ["work"]
    with pytest.raises(HarnessError, match="copies_project_unknown"):
        copied(ask=("nobody",))


def test_what_somebody_said_of_the_server_is_remembered(repo: Repo) -> None:
    repo("remote", "remove", "origin")
    first = repo.commit("a.py", "1\n")
    second = repo.commit("b.py", "2\n", repo.branch("work"))
    root, state = copied()
    listed = (root / "LIST.txt").read_text()
    # Without a server the list says at the top that all work is in it.
    top = "For 1 repository no server is known here, so all of their work is in this list."
    assert top in listed.partition("THE WORK")[0]
    # A call that names none goes on with what the last one said. So a wrong commit can be put right.
    copied(told=(first, second))
    _, state = copied()
    assert not the(state)
    copied(told=(first,))
    root, state = copied()
    assert [*the(state)] == ["work"]
    known = state["repos"]["~/work/shop"]["server"]
    assert [one[::2] for one in known.values()] == [[first, "told"]]
    listed = " ".join((root / "LIST.txt").read_text().split())
    assert f"commit {first[:12]}, as somebody said on " in listed
    assert "no server is known" not in listed


def test_what_is_known_from_earlier_days_is_said_at_the_top(repo: Repo) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    log = repo.at / ".git/logs/refs/remotes/origin/main"
    log.parent.mkdir(parents=True, exist_ok=True)
    oid = repo("rev-parse", "origin/main")
    log.write_text(f"{'0' * 40} {oid} A <a@b> 1750000000 +0000\tfetch\n")
    root, state = copied()
    known = state["repos"]["~/work/shop"]["server"]
    assert known == {"origin/main": [oid, 1_750_000_000, "fetched"]}
    listed = (root / "LIST.txt").read_text()
    top = "For 1 repository the last news of the server is more than two days old"
    assert top in listed.partition("THE WORK")[0]
    end = listed.partition("COUNTS AS THE SERVER")[2]
    assert "last moved by a fetch on 15 Jun 2025" in end


def test_the_number_of_processes_does_not_grow(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = list[str]()
    begin = subprocess.Popen.__init__

    def count(self: Any, args: list[str], *more: Any, **named: Any) -> None:
        asked.append(" ".join(args))
        cast(Any, begin)(self, args, *more, **named)

    def questions(first: int, last: int) -> int:
        new = "".join(
            f"commit refs/heads/n{n}\ncommitter A <a@b> 1700000{n:03} +0000\ndata 1\nx\n"
            f"from refs/remotes/origin/main\nM 100644 inline {n}.py\ndata 2\n{n % 10}\n\n"
            for n in range(first, last)
        )
        args = ["git", "fast-import", "--quiet"]
        subprocess.run(args, cwd=repo.at, input=new.encode(), check=True)
        for n in range(first, last):
            repo.write(f"open{n}.py", f"{n}\n")
        asked.clear()
        with monkeypatch.context() as patch:
            patch.setattr(subprocess.Popen, "__init__", count)
            _, state = copied()
        assert len(the(state)) == last + 1 and not copies_text.lacking(state)
        return len(asked)

    assert questions(0, 1) == questions(1, 1000)
