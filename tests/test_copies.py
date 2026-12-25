"""The copy of unfinished work: nothing of it is missing without a word, no secret is in it, and no repository is touched."""

import hashlib
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import tracemalloc
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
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
    copies_compare,
    copies_pieces,
    copies_text,
    credential_text,
    files,
    machines,
    paths,
    secret_files,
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


def rests(root: Path) -> list[str]:
    """What was cut out of files. For each the table must have the number of what is left of it."""
    kinds: list[str] = []
    for one in sorted(root.rglob("*.files")):
        for row in table(root, str(one.relative_to(root))[: -len(".files")]):
            if row[4].startswith("cut"):
                said, _, why = row[4].partition(": ")
                data = (root / f"files/{row[3][:2]}/{row[3]}-cut.txt").read_bytes()
                number = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
                assert said == f"cut {number}"
                kinds.append(why)
    return kinds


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
            assert state_["cut.py"].startswith("cut ") and "word" in state_["cut.py"]
            assert "dsn secret" in state_["cut.py"]
        assert each["shared"] == {"file* named like a secret": 1}
    # What the tables say is there, and nothing else.
    assert len(rests(root)) > 2
    assert kept(root) == {one.name for one in root.glob("files/*/*")}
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
    for place, name in (
        *((files, "atomic_write"), (os, "link"), (shutil, "rmtree")),
        *((Path, "replace"), (copies, "_on_disk"), (copies, "_keep")),
    ):
        for n in range(1, 9):
            left_ = itertools.count(n, -1)

            def fail(*args: Any, **named: Any) -> None:
                if not next(left_):
                    raise KeyboardInterrupt
                real_(*args, **named)

            # Each time the rule is another one again, so that there is something to do.
            monkeypatch.setattr(copies, "RULE", f"{name} {n}")
            with monkeypatch.context() as patch:
                real_ = getattr(place, name)
                patch.setattr(place, name, fail)
                with suppress(KeyboardInterrupt):
                    copied()
    _, state = copied()
    (one,) = state["repos"]["~/work/shop"]["gone"].values()
    assert one["lacks"] == {"file* with a password or key cut out": 4}
    assert rests(root) == ["word"] * 4 and len(table(root, one["text"])) == 4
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
    shared = "NOT IN IT: 1 file with a password or key cut out; not in it by rule: 3 archives"
    assert "\n~/work/shop: 10 pieces. Their texts" in listed
    assert f"  What many of them share: {shared}\n" in listed
    assert listed.count("3 archives") == 1
    # Nothing that needs a look hides behind others. Of what never goes in the most are named.
    assert "  ~/work/shop: 1 file with a password or key cut out\n" in listed
    top = " 18 files that never go in by rule: 8 PDFs, 4 archives, 1 database file, 1 font and 4 other kinds.\n"
    assert top in listed
    said = "not in it by rule: 8 PDFs, 1 archive, 1 database file, 1 font, 1 office file, 1 picture and 2 other kinds"
    assert said in " ".join(listed.split())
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
    assert "\n~/work/shop: 12 pieces. " in (root / "LIST.txt").read_text()
    # What a later line cleaned up or the piece took away is no longer missing.
    under = said.partition("COMMON LINE THAT IT STANDS ON\n")[2].partition("\n\n")[0]
    assert under.strip() == "./: 2 files, zip, a kind that is never copied"
    under = text(root, the(state)["low1"]).partition("THAT IT STANDS ON\n")[2]
    assert "key.py: a password or key was cut out" in under and "2 files" in under


def test_a_branch_without_a_folder_that_lacks_something_has_its_line(
    repo: Repo,
) -> None:
    for name, path in (("whole", "a.py"), ("kept", "a.zip"), ("part", "b.py")):
        repo("checkout", "-q", "-b", name, "origin/main")
        repo.commit(path, "x" * 2_000_001 if name == "part" else "1\n")
    repo("checkout", "-q", "main")
    root, _ = copied()
    rows = (root / "LIST.txt").read_text().splitlines()
    (at,) = (n for n, one in enumerate(rows) if "  branch part, 1 commit" in one)
    assert rows[at + 1].strip() == "NOT IN IT: 1 file over the limit"
    assert rows[at + 2].endswith("2 pieces without a folder: kept, whole")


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
        # The branch has what is only changed.
        assert its == (["a.json", "LICENSE"] * (word == "CHANGED")) + ["a.go"], word
    # Not even its lines are shown, and everybody hears of it.
    for at, data in everything(root):
        if "files" not in at.parts:
            assert b"CHANGED a.csv" not in data and b"KEPT a.json" not in data, at
    said = "json, a kind that goes in only from a commit"
    named = "\n".join(missing(root))
    for path in ("open/a.json", "staged/a.json", "kept/a.json"):
        assert f"  {path}: {said} [" in named
    (its,) = (one for one in missing(root) if one.startswith("  a.json: "))
    assert "stash" in its and "branch work" not in its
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
    assert "not in it by rule: 1 archive" in said.partition("NO LONGER")[2]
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


def test_a_file_that_the_commit_below_has_is_known(repo: Repo) -> None:
    """Another version of it goes in, open, staged, put aside or in an old state, unless it is of a kind that holds rows."""
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    names = ("a.json", "uv.lock", "LICENSE", "a.csv", "a.log", "a.png", ".env")
    for name in names:
        repo.write(name, f"BEFORE {name}\n")
    repo("add", "-f", "--", *names)
    repo("commit", "-q", "-m", "x")
    repo.published()
    folder = repo.branch("work")

    def write(word: str) -> None:
        for name in names:
            repo.write(name, f"{word} {name}\n", folder)

    write("KEPT")
    repo("commit", "-q", "-a", "-m", "x", at=folder)
    repo("update-ref", "refs/keep/one", "HEAD", at=folder)
    repo("reset", "-q", "--hard", "main", at=folder)
    write("ASIDE")
    repo("add", "-u", at=folder)
    write("STASH")
    repo("stash", "push", "-q", "-m", "s", at=folder)
    write("STAGED")
    repo("add", "-u", at=folder)
    write("OPEN")
    root, state = copied()
    stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
    for word in ("KEPT", "ASIDE", "STASH", "STAGED", "OPEN"):
        its = [name for name in names if f"{word} {name}\n".encode() in stored]
        assert its == ["a.json", "uv.lock", "LICENSE"], word
    work = text(root, the(state)["work"])
    assert "-BEFORE uv.lock\n+OPEN uv.lock\n" in work and "BEFORE a.csv" not in work
    # What a deleted one held is shown too, and a new one of the same kind still stays out.
    (folder / "uv.lock").unlink()
    repo.write("b.json", "NEW\n", folder)
    # A run with a new rule asks the tables alone. They know it too.
    state["rule"] = "before"
    (root / "state.json").write_text(json.dumps(state))
    root, state = copied()
    work = text(root, the(state)["work"])
    assert "-BEFORE uv.lock\n" in work and "+OPEN LICENSE\n" in work
    assert not [at for at, data in everything(root) if b"NEW\n" in data]
    said = "  b.json: json, a kind that goes in only from a commit [branch work]"
    assert said in missing(root)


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
        "  not in it by rule: 1 archive\n" in listed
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
        yield made, f"http://git.example:{http.server_port}/shop/.git"
        http.shutdown()
        thread.join()


def at_server(repo: Repo, url: str) -> None:
    """This machine is no server, so Git gets its address under the name of one."""
    port = url.split(":")[2].partition("/")[0]
    repo("config", "http.curloptResolve", f"git.example:{port}:127.0.0.1")
    repo("remote", "set-url", "origin", url)


def test_the_server_is_asked_only_if_the_call_says_so(
    repo: Repo, server: tuple[Repo, str]
) -> None:
    there, url = server
    there("fetch", "-q", str(repo.at), "refs/remotes/origin/main:refs/heads/main", "-u")
    at_server(repo, url)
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
    # The server goes on, to a commit that is not here. It can have dropped everything that it had, so nothing counts as
    # finished. All that it had when somebody fetched is copied once, and the list says how that gets small again.
    away = there.commit("c.py", "3\n")
    stands("main", away)
    for ask in ("all",), ():
        assert run(*ask) == ({}, ["a.py", "b.py"])
        root, state = copied(ask=ask)
        ((at, line),) = state["repos"]["~/work/shop"]["lines"].items()
        assert at == base and [row[-1] for row in table(root, line["text"])] == [
            "app.py"
        ]
        ((said, _),) = copies_text.lacking(state)["~/work/shop"].items()
        assert f"moved origin/main on to {away[:12]}, which is not here" in said
        assert "`git fetch` there makes this small again" in said
        listed = " ".join((root / "LIST.txt").read_text().split())
        assert said in listed.partition("THE WORK")[0] and said in "\n".join(
            missing(root)
        )
        assert "at the last fetch and has moved on" in text(root, line)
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
    at_server(repo, url)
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
    at_server(repo, "http://git.example:9/shop.git")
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

    # Every 200 more are one more that compares them.
    few = questions(0, 1)
    assert questions(1, 1000) == few + 1000 // copies_pieces.AT_ONCE - 1 < 20


# ---- One gate for every content -----------------------------------------------------------------------------------------------


def test_what_was_only_looked_at_first_is_in_the_copy_when_it_is_needed(
    repo: Repo,
) -> None:
    """A version that stood somewhere before is looked at and not kept. Elsewhere it is the file itself."""
    may = 'password = "Winter-26"\n'
    repo.commit("a.py", may)
    repo.commit("was.py", "was = 1\n")
    repo.published()
    # The first folder changed it, the second one put it back, and in the third one it is open.
    first = repo.branch("a-first")
    repo.commit("a.py", "b = 1\n", first)
    repo.commit("was.py", "b = 3\n", first)
    copied()
    again = repo.branch("b-again")
    repo.commit("a.py", "b = 2\n", again)
    repo.commit("copy.py", may, again)
    repo.write("open.py", may, repo.branch("c-open"))
    root, state = copied()
    assert not left(state) and not state["repos"]["~/work/shop"]["trouble"]
    for one in the(state).values():
        for row in table(root, one["text"]):
            if row[4].startswith("in"):
                assert (root / f"files/{row[3][:2]}/{row[3]}.txt").is_file(), row
    assert kept(root) == {one.name for one in root.glob("files/*/*")}
    assert "-password = " in text(root, the(state)["a-first"])


@pytest.mark.parametrize("path", [".env", "passwords.txt", ".netrc", "clients.csv"])
@pytest.mark.parametrize("how", ["rm", "git rm", "commit"])
def test_what_a_deleted_file_held_is_not_shown(repo: Repo, path: str, how: str) -> None:
    repo.commit(path, "MARK = 1\nkim,Winter-26\n")
    repo.published()
    if how == "rm":
        (repo.at / path).unlink()
    else:
        repo("rm", "-q", path)
    if how == "commit":
        repo("commit", "-q", "-m", "away")
    root, state = copied()
    work = text(root, the(state)["main"])
    assert "  deleted     " + path in work
    # What was meant for others is shown from a commit only, as everywhere.
    shown = path == "clients.csv" and how == "commit"
    assert bool([at for at, data in everything(root) if b"MARK" in data]) == shown
    assert ("because of what stood there before" in work) != shown


def test_a_large_file_is_not_even_read(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("huge.dat", b"a" * 30_000_000, folder)
    repo.commit("huge.dat", "small\n", folder)
    repo.commit("huge.bin", b"a" * 30_000_000, folder)
    repo.commit("last.py", "x = 1\n", folder)
    tracemalloc.start()
    root, state = copied()
    most = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert most < 15_000_000
    assert left(state) == {"~/work/shop": ["1 file over the limit"]}
    assert "x = 1" in text(root, the(state)["work"])
    # Another limit is asked again.
    repo.write(".harness.toml", "[copies]\nfile_mb = 40\n")
    _, state = copied()
    assert not left(state)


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


def test_many_changes_are_compared_in_parts(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in "ab":
        folder = repo.branch(name)
        for n in range(9):
            repo.write(f"{n}.py", f"{name}{n}\n" * 3, folder)
        repo("add", ".", at=folder)
        repo("commit", "-q", "-m", "x", at=folder)
        repo.write("app.py", f"one\n{name}\nthree\n", folder)
    root, state = copied()
    whole = {name: text(root, one) for name, one in the(state).items()}
    assert all(f"+{name}{n}\n" in whole[name] for name in "ab" for n in range(9))
    for most, so_much in (("_MANY", 4), ("MUCH", 200)):
        monkeypatch.setattr(copies_compare, most, so_much)
        shutil.rmtree(root)
        root, state = copied()
        assert {name: text(root, one) for name, one in the(state).items()} == whole


def test_a_text_shows_so_many_lines(repo: Repo) -> None:
    repo.write(".harness.toml", "[copies]\npiece_mb = 0.01\n")
    repo.commit("a.py", "a" * 4000 + "\n")
    repo.commit("b.py", "b" * 1000 + "\n")
    repo.published()
    folder = repo.branch("work")
    repo.write("a.py", "A" * 4000 + "\n", folder)
    repo.write("b.py", "B" * 1100 + "\n", folder)
    root, state = copied()
    # The files are in the copy all the same.
    said = text(root, the(state)["work"])
    assert not the(state)["work"]["lacks"] and "+AAAA" in said and "+BBBB" not in said
    assert "Its lines are not shown, because this text is too long already." in said


def test_a_folder_in_the_place_of_a_file(repo: Repo) -> None:
    repo.commit("thing", "1\n")
    repo.published()
    (repo.at / "thing").unlink()
    repo.write("thing/part.py", "x = 1\n")
    root, state = copied()
    rows = {row[-1]: row for row in table(root, the(state)["main"]["text"])}
    assert rows["thing"][1:5] == ["deleted", "-", "-", ""]
    assert rows["thing/part.py"][4] == "in" and not left(state)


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


def test_after_a_new_rule_nothing_of_a_word_is_left(
    repo: Repo, t3: T3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also in what the last run wrote down of a piece that is gone, and in the names of our own files."""
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    other = Repo(repo.at.parent.parent / "away/NEWSECRET")
    other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    for name in ("NEWSECRET-gone", "NEWSECRET-here"):
        folder = repo.branch(name)
        t3.titles[folder] = ("About NEWSECRET", "")
        repo.commit(f"{name}.py", f"x = '{name[-4:]}'\n", folder)
        repo.commit(f"{name}2.py", "x = 1\n", folder)
        repo("update-ref", f"refs/keep/{name}", "HEAD~1", at=folder)
        repo("rm", "-q", "app.py", at=folder)
        repo("mv", f"{name}2.py", "NEWSECRET.py", at=folder)
        repo("commit", "-q", "-m", "x", at=folder)
        repo("rm", "-q", "NEWSECRET.py", at=folder)
    copied()
    repo("worktree", "remove", "--force", str(repo.at.parent / "NEWSECRET-gone"))
    repo("branch", "-D", "NEWSECRET-gone")
    root, state = copied()
    assert "NEWSECRET" in (root / "LIST.txt").read_text()
    real = credential_text.find

    def find(said: str) -> list[Any]:
        found = [
            credential_text.Found(*one.span(), "word", True)
            for one in re.finditer("NEWSECRET", said)
        ]
        return sorted(found + real(said))

    monkeypatch.setattr(credential_text, "find", find)
    monkeypatch.setattr(copies, "RULE", "another")

    def cut_off(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, suppress(KeyboardInterrupt):
        # From the moment on when it is applied nothing is left, wherever that run ends.
        patch.setattr(copies, "_places", cut_off)
        copied()
    assert not [at for at, data in everything(root) if b"NEWSECRET" in data]
    # This call leaves the other project out.
    root, state = copied("work/shop")
    for at, data in everything(root):
        assert b"NEWSECRET" not in data, at
    assert not [*root.rglob("*NEWSECRET*")]
    for repo_ in state["repos"].values():
        for part in ("pieces", "gone", "old"):
            for one in repo_[part].values():
                assert text(root, one) and table(root, one["text"])
    (gone,) = state["repos"]["~/work/shop"]["gone"].values()
    assert gone["name"] == "[word removed]-gone"
    assert gone["thread"] == "About [word removed]"
    row = ["open", "deleted", "-", "-", f"out: {copies_allowed.SAID}"]
    assert [*row, "[word removed].py"] in table(root, gone["text"])
    before = {str(at) for at in root.rglob("*")}
    # A run for all of them finds each where it is, under its new name.
    root, state = copied()
    assert {str(at) for at in root.rglob("*")} == before and len(state["repos"]) == 2
    assert len(state["repos"]["~/work/shop"]["gone"]) == 1


@pytest.mark.parametrize(
    ("said", "clean"),
    [
        ("Fix auth token: expired handling", "Fix auth token: [] handling"),
        ("password=Winter-26, then go on", "password[], then go on"),
        (f"Use {TOKEN} here", "Use [] here"),
        (f"Add file_{TOKEN}.py and a_b_{TOKEN}", "Add file_[].py and a_b_[]"),
        (f"old_{TOKEN}_{TOKEN}", "old_[]_[]"),
        (
            "a_" + "eyJhbGciOiJIUzI1NiJ9." + "a1B2c3D4" * 9 + "." + "a1B2c3D4" * 5,
            "a_[]",
        ),
        ("Rename test_a_file_that_is_named_like_a_secret.py", "="),
        ("A new password page", "A new password page"),
    ],
)
def test_no_half_of_a_word_is_left(said: str, clean: str) -> None:
    clean = said if clean == "=" else clean
    assert re.sub(r"\[[^]]+\]", "[]", copies_allowed.safe(said)) == clean


# ---- What can lie in no other piece -------------------------------------------------------------------------------------------


def test_a_state_that_a_branch_went_on_from_is_a_piece_of_its_own(repo: Repo) -> None:
    """Of a branch only its last commit is copied. What it deleted on the way lies nowhere else."""
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    folder = repo.branch("work")
    first = repo.commit("exp.py", "MARK = 1\n", folder)
    repo("update-ref", "refs/keep/first", first)
    alone = repo.at.parent / "alone"
    repo("worktree", "add", "-q", "--detach", str(alone), first)
    repo("rm", "-q", "exp.py", at=folder)
    repo("commit", "-q", "-m", "away", at=folder)
    repo("update-ref", "refs/keep/same", "work")
    root, state = copied()
    assert {*the(state)} == {"main", "work", "~/work/alone"}
    assert "+MARK = 1" in text(root, the(state)["~/work/alone"])
    stored = [data for at, data in everything(root) if "files" in at.parts]
    assert sum(data.endswith(b"MARK = 1\n") for data in stored) == 1
    # Without the folder the old state is what holds it. What is exactly another piece is not said twice.
    assert state["repos"]["~/work/shop"]["held"] == 2
    repo("worktree", "remove", str(alone))
    root, state = copied()
    ((_, week),) = state["repos"]["~/work/shop"]["old"].items()
    assert week["states"] == 1 and state["repos"]["~/work/shop"]["held"] == 1
    assert "refs/keep/first" in text(root, week)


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


@pytest.mark.parametrize("staged", [True, False])
def test_the_commit_of_a_submodule_is_noted(
    inside: tuple[Repo, Path], staged: bool
) -> None:
    repo, sub = inside
    tip = repo.commit("lib.py", "two\n", sub)
    if staged:
        repo("add", "sub")
    root, state = copied()
    (row,) = table(root, the(state)["main"]["text"])
    assert row[:4] == ["open", "changed", "160000", tip] and row[-1] == "sub"
    assert row[4].startswith("out: ") and "only its commit is noted" in row[4]
    assert never(state) == ["1 submodule, of which only the commit is noted"]
    assert not left(state)
    (one,) = the(state, "~/work/shop/sub").values()
    assert one["tip"] == tip and "+two" in text(root, one)
    # A call for the project brings those in it along, also in one of its other folders.
    folder = repo.branch("work")
    allow = "-c", "protocol.file.allow=always"
    repo(*allow, "submodule", "update", "-q", "--init", at=folder)
    repo.write("new.py", "MARK = 2\n", folder / "sub")
    root, state = copied("work/shop")
    assert "+MARK = 2" in "".join(
        text(root, one) for one in the(state, "~/work/work/sub").values()
    )


def test_a_submodule_that_is_gone_stays_in_the_copy(inside: tuple[Repo, Path]) -> None:
    repo, sub = inside
    repo.commit("lib.py", "two\n", sub)
    copied()
    repo("submodule", "deinit", "-q", "-f", "sub")
    root, state = copied()
    (one,) = state["repos"]["~/work/shop/sub"]["gone"].values()
    assert "+two" in text(root, one) and not the(state, "~/work/shop/sub")


# ---- What is known of the server ----------------------------------------------------------------------------------------------


def test_what_somebody_said_ends_with_the_news_of_the_server(repo: Repo) -> None:
    repo("remote", "remove", "origin")
    first = repo.commit("a.py", "1\n")
    copied(told=(first,))
    assert not the(copied()[1])
    # Somebody takes it back.
    with pytest.raises(HarnessError, match="copies_commit_unknown"):
        copied(told=("none", first))
    _, state = copied(told=("none",))
    assert [*the(state)] == ["main"]
    assert [*the(copied()[1])] == ["main"]
    copied(told=(first,))
    # Then the project gets a server, and a fetch says that it is not that far.
    repo.clock = int(time.time()) + 60
    repo("remote", "add", "origin", SERVER)
    repo.published(f"{first}~1")
    _, state = copied()
    assert [*the(state)] == ["main"]
    assert [*state["repos"]["~/work/shop"]["server"]] == ["origin/main"]


def test_a_commit_that_one_project_has_says_nothing_of_the_others(
    repo: Repo, t3: T3
) -> None:
    other = Repo(repo.at.parent / "other")
    tip = other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    repo("remote", "remove", "origin")
    first = repo("rev-parse", "HEAD")
    copied(told=(first,))
    _, state = copied(told=(tip,))
    assert not the(state) and not the(state, "~/work/other")


@pytest.mark.parametrize("part", ["machines", "helpers"])
def test_a_machine_of_ours_is_no_server(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    def load(_: Any, which: str = "machines") -> dict[str, Any]:
        return {"box": {"ssh": "me@Box.example"}} if which == part else {}

    monkeypatch.setattr(machines, "load", load)
    repo("remote", "set-url", "origin", "ssh://git@box.EXAMPLE/team/shop.git")
    _, state = copied()
    assert not state["repos"]["~/work/shop"]["server"] and [*the(state)] == ["main"]


# ---- The folder, once more ----------------------------------------------------------------------------------------------------


def test_a_first_run_that_was_cut_off_goes_on(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    for n in range(3):
        repo.commit(f"{n}.py", f"{n}\n", folder)
    config = paths.resolve()
    real = files.atomic_write
    whole = len(seen(copied()[0]))
    n = 0
    for n in range(1, 20):
        to = tmp_path / f"copy{n}"
        left_ = itertools.count(n, -1)

        def fail(*args: Any, **named: Any) -> None:
            if not next(left_):
                raise KeyboardInterrupt
            real(*args, **named)

        with monkeypatch.context() as patch:
            patch.setattr(files, "atomic_write", fail)
            with suppress(KeyboardInterrupt):
                copies.write(config, to=to)
                break
        assert (to / ".lock").exists()
        # Until all of it is there, nobody takes it for a copy.
        found = copies.look(config, to)[1]
        assert not found or found["repos"]
        root, state = copies.write(config, to=to)
        assert "+2" in text(root, the(state)["work"]) and not left(state)
        assert len(seen(root)) == whole
    assert n > 8


def test_a_second_run_hears_that_one_is_at_work_also_the_first_time(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    config, to = paths.resolve(), tmp_path / "copy"
    codes: list[str] = []
    real = files.atomic_write

    def second(*args: Any, **named: Any) -> None:
        real(*args, **named)
        with pytest.raises(HarnessError) as told:
            pool.submit(copies.write, config, to=to).result()
        codes.append(told.value.code)

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(files, "atomic_write", second)
        copies.write(config, to=to)
    assert len(codes) > 5 and {*codes} == {"state_lock_busy"}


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


def test_only_the_disk_of_the_copy_is_waited_for(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def every() -> None:
        raise AssertionError

    if sys.platform == "linux":
        monkeypatch.setattr(os, "sync", every)
    assert copied()[0].is_dir()


# ---- What the list says, once more --------------------------------------------------------------------------------------------


def test_what_needs_a_look_is_never_behind_others(repo: Repo) -> None:
    folder = repo.branch("work")
    for n, end in enumerate("png pdf zip xlsx docx mp4 woff2 db".split()):
        for m in range(n + 2):
            repo.commit(f"{m}/a.{end}", "1\n", folder)
    repo.commit("z/huge.py", "x" * 2_000_001, folder)
    repo.commit("z/old.txt", "ü\n".encode("latin-1"), folder)
    repo.commit("z/raw.bin", b"\0", folder)
    repo.write("z/open.json", "{}\n", folder)
    oid = repo.commit("z/lost.py", "gone = 1\n", folder)
    blob = repo("rev-parse", f"{oid}:z/lost.py")
    (repo.at / ".git/objects" / blob[:2] / blob[2:]).unlink()
    root, state = copied()
    needs = [
        "1 file over the limit",
        "1 file: Git has lost it",
        "1 json file held back",
        "1 text file that cannot be read",
    ]
    assert sorted(left(state)["~/work/shop"]) == needs
    listed = " ".join((root / "LIST.txt").read_text().split())
    for part in listed.split("THE WORK, THE NEWEST FIRST"):
        assert all(one in part for one in needs)
    assert "4 things need a look" in listed and "1 binary file" in never(state)
    first = [one.split("/")[0].strip() for one in missing(root)[1:]]
    assert first == ["z"] * 4 + sorted(first[4:])


def test_old_states_do_not_count_as_the_work_of_today(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep/"]\n')
    folder = repo.branch("work")
    base = repo("rev-parse", "HEAD")
    repo.commit("huge.py", "x" * 2_000_001, folder)
    repo("update-ref", "refs/keep/one", repo.commit("a.zip", "1\n", folder))
    repo("reset", "-q", "--hard", base, at=folder)
    repo.commit("a.py", "1\n", folder)
    assert run(["write"]) == 0
    said = capsys.readouterr().out
    assert said.splitlines()[1] == "Everything is in it."
    assert "Of the old states that projects keep 1 file needs a look." in said
    assert "huge.py" in "".join(missing(copies.folder(paths.resolve())))


def test_a_folder_that_is_gone_says_nothing_of_1970(repo: Repo) -> None:
    shutil.rmtree(repo.branch("work"))
    root, state = copied()
    listed = (root / "LIST.txt").read_text()
    assert "1970" not in listed + text(root, the(state)["work"])
    (row,) = (one for one in listed.splitlines() if "  branch work, " in one)
    assert "no date" in row and "no commit of its own" in row
    assert left(state) == {"~/work/shop": ["its open files (the folder is gone)"]}


# ---- A run that ends at any moment ---------------------------------------------------------------------------------------------


def test_a_new_rule_counts_also_after_a_first_run_that_was_cut_off(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "word = NEWSECRET\nx = 1\n", folder)

    def cut_off(_: Path) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, suppress(KeyboardInterrupt):
        patch.setattr(copies, "_on_disk", cut_off)
        copied()
    root = copies.folder(paths.resolve())
    assert not copies.look(paths.resolve())[1]
    assert [at for at, data in everything(root) if b"NEWSECRET" in data]
    real = credential_text.in_code

    def in_code(said: str) -> list[Any]:
        at = said.find("NEWSECRET")
        found = credential_text.Found(at, at + 9, "word", True)
        return [found] if at >= 0 else real(said)

    monkeypatch.setattr(credential_text, "in_code", in_code)
    monkeypatch.setattr(copies, "RULE", "another")
    root, state = copied()
    assert not [at for at, data in everything(root) if b"NEWSECRET" in data]
    assert rests(root) == ["word"] and "+x = 1" in text(root, the(state)["work"])


def test_that_a_new_rule_was_applied_is_written_down_after_it_is_on_the_disk(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    copied()
    calls: list[str] = []
    for name in ("_text_again", "_on_disk", "_keep", "_put_in_place"):

        def said(
            *args: Any, name: str = name, real: Any = getattr(copies, name)
        ) -> Any:
            calls.append(name)
            return real(*args)

        monkeypatch.setattr(copies, name, said)
    monkeypatch.setattr(copies, "RULE", "another")
    copied()
    # Without electricity in between nobody would look at it again.
    assert calls == [
        *("_put_in_place", "_text_again", "_on_disk", "_keep"),
        *("_put_in_place", "_on_disk", "_on_disk", "_keep"),
    ]


def test_what_a_killed_run_left_half_done_goes_away(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    root, state = copied()
    place = (root / f"{the(state)['work']['text']}.txt").parent
    half = "0123456789abcdef.tmp"
    left_ = [root / f".LIST.txt.{half}", root / f"lists/.2026-01-01.txt.{half}"]
    left_ += [place / f".work.files.{half}", root / ".now/a/1", root / ".now/b/1"]
    left_ += [next(root.glob("files/*")) / f".x.txt.{half}"]
    for at in left_:
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text("MARK")
    (root / ".mine").write_text("mine")

    def full(_: Path) -> SimpleNamespace:
        return SimpleNamespace(free=0)

    # Also if this run copies nothing.
    monkeypatch.setattr(shutil, "disk_usage", full)
    root, _ = copied()
    assert not [at for at, data in everything(root) if b"MARK" in data]
    assert not (root / ".now").exists() and (root / ".mine").exists()


def test_a_file_that_grows_while_it_is_read_is_not_called_whole(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.write("log.py", "x\n" * 900_000, folder)
    real = os.open

    def open_(path: Any, *more: Any, **named: Any) -> int:
        if str(path).endswith("log.py"):
            with Path(path).open("a") as file:
                file.write("y\n" * 900_000)
        return real(path, *more, **named)

    monkeypatch.setattr(os, "open", open_)
    root, state = copied()
    assert left(state) == {"~/work/shop": ["1 file over the limit"]}
    assert not [at for at, data in everything(root) if b"y\ny\n" in data]


def test_a_name_that_was_taken_out_stays_named_after_the_next_rule(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.commit(f"{TOKEN}.py", "1\n")
    repo.published()
    folder = repo.branch("work")
    (folder / f"{TOKEN}.py").unlink()
    copied()
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "work")
    _, state = copied()
    for rule in ("second", "third"):
        monkeypatch.setattr(copies, "RULE", rule)
        root, state = copied()
        (gone,) = state["repos"]["~/work/shop"]["gone"].values()
        assert gone["lacks"] == {"file* with a password or key in the name": 1}
        ((*_, said, _),) = table(root, gone["text"])
        assert said == f"out: {copies_allowed.SAID}"


# ---- After a new rule the copy is made anew -----------------------------------------------------------------------------------


def words(monkeypatch: pytest.MonkeyPatch, rule: str = "another") -> None:
    """A new rule, which finds `NEWSECRET` in names and in files."""
    for name in ("find", "in_code"):
        real = getattr(credential_text, name)

        def found(said: str, real: Any = real) -> list[Any]:
            its = re.finditer("NEWSECRET", said)
            new = [credential_text.Found(*one.span(), "word", True) for one in its]
            return sorted(new + real(said))

        monkeypatch.setattr(credential_text, name, found)
    monkeypatch.setattr(copies, "RULE", rule)


def nowhere(root: Path) -> None:
    assert not [at for at, data in everything(root) if b"NEWSECRET" in data]
    assert not [*root.rglob("*NEWSECRET*")]


def test_what_only_something_gone_needs_comes_along_under_its_new_name(
    tmp_path: Path, t3: T3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A common line that nobody stands on any more, and a week of old states that no repository has any more."""
    repo = Repo(tmp_path / "home/away/NEWSECRET")
    t3.projects.append(repo.at)
    repo("remote", "add", "origin", SERVER)
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    repo.commit("app.py", "one\n")
    repo.published()
    base = repo("rev-parse", "HEAD")
    repo.commit("old.py", "old = 1\n")
    repo("update-ref", "refs/keep/NEWSECRET", "HEAD")
    repo("reset", "-q", "--hard", base)
    repo.commit("shared.py", "shared = 1\n")
    for n in range(5):
        repo("branch", f"n{n}")
    repo.commit("own.py", "own = 1\n", repo.branch("work"))
    copied()
    repo("worktree", "remove", "--force", str(repo.at.parent / "work"))
    repo("branch", "-D", *(f"n{n}" for n in range(5)), "work")
    repo("reset", "-q", "--hard", base)
    repo("update-ref", "-d", "refs/keep/NEWSECRET")
    root, state = copied()
    # Its settings lie there in no commit.
    assert [*the(state, "~/away/NEWSECRET")] == ["main"]
    words(monkeypatch)
    for _ in range(2):
        root, state = copied()
        nowhere(root)
        ((name, one),) = state["repos"].items()
        place = name.removeprefix("~/")
        assert re.fullmatch(r"away/\[word removed\] [0-9a-f]{8}", place)
        ((_, week),) = one["old"].items()
        assert week["states"] == 1 and "old.py" in text(root, week)
        assert [row[-1] for row in table(root, week["text"])] == ["old.py"]
        gone = {its["name"]: its for its in one["gone"].values()}
        about = (root / f"{gone['work']['text']}.files").read_text()
        (line,) = re.findall(r"^line\t(\w+)$", about, re.M)
        assert table(root, f"lines/{place}/{line[:12]}")[0][-1] == "shared.py"
        stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
        for said in (b"old = 1", b"shared = 1", b"own = 1"):
            assert said in stored


def test_an_old_state_that_is_gone_stays_beside_the_others_of_its_week(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    base = repo("rev-parse", "HEAD")
    commits: dict[str, str] = {}
    for n, name in enumerate(("one", "two", "NEWSECRET")):
        commits[name] = repo.commit(f"{n}.py", f"state_{n} = 1\n")
        repo("update-ref", f"refs/keep/{name}", "HEAD")
        repo("reset", "-q", "--hard", base)
    repo.commit("a.zip", "1\n")
    repo("update-ref", "refs/keep/zip", "HEAD")
    repo("reset", "-q", "--hard", base)

    root = copies.folder(paths.resolve())

    def week(states: int, earlier: int) -> str:
        _, state = copied()
        ((key, its),) = state["repos"]["~/work/shop"]["old"].items()
        assert (its["states"], its["earlier"]) == (states, earlier)
        assert its["lacks"] == {"archive*": 1}
        raw = (root / f"{its['text']}.files").read_bytes()
        assert len(copies_text.rows(raw)) == states
        stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
        assert all(f"state_{n} = 1".encode() in stored for n in range(3))
        some = f", {earlier} of them only from an earlier run" if earlier else ""
        said = f"~/work/shop, {key}: {states} states{some} -> {its['text']}.txt"
        assert said in (root / "LIST.txt").read_text()
        said = text(root, its)
        # The newest first, whether they are there or not.
        at = [said.index(commits[name][:12]) for name in commits]
        assert at == sorted(at, reverse=True)
        return said

    assert "earlier" not in week(4, 0)
    repo("update-ref", "-d", "refs/keep/one")
    # The same name for something else.
    repo.commit("three.py", "three = 1\n")
    repo("update-ref", "refs/keep/two", "HEAD")
    repo("reset", "-q", "--hard", base)
    for rule in ("", "another"):
        if rule:
            words(monkeypatch, rule)
        for _ in range(2):
            said = week(5, 2)
            for n, name in enumerate(("one", "two")):
                (its,) = re.findall(
                    rf"\n(.*  {commits[name][:12]}.*)\n    (.*)\n", said
                )
                assert its[0].endswith("  only from an earlier run"), name
                assert its[1] == f"change {n}.py"
            assert said.count("only from an earlier run") == 2
            if rule:
                nowhere(root)
    # Also without any of them.
    for name in ("two", "NEWSECRET", "zip"):
        repo("update-ref", "-d", f"refs/keep/{name}")
    assert week(5, 5).count("only from an earlier run") == 5
    # One that comes back is one of today again.
    repo("update-ref", "refs/keep/back", commits["one"])
    assert week(5, 4).count("only from an earlier run") == 4
    # Somebody took the table of a week away of which nothing is there any more.
    repo("update-ref", "-d", "refs/keep/back")
    week(5, 5)
    (at,) = root.glob("old/**/*.files")
    at.unlink()
    for _ in range(2):
        _, state = copied()
        ((_, its),) = state["repos"]["~/work/shop"]["old"].items()
        assert its["states"] == 5
        assert missing(root)[1].startswith(f"  somebody took {at.relative_to(root)}")


@pytest.mark.parametrize("rule", ["", "another"])
def test_a_table_that_was_cut_off_ends_no_run(
    repo: Repo, t3: T3, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    """Without electricity a file can lose its end. What is left of it stays, and what it lacks is named."""
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    base = repo("rev-parse", "HEAD")
    for n in range(3):
        repo.commit(f"{n}.py", f"state_{n} = 1\n")
        repo("update-ref", f"refs/keep/{n}", "HEAD")
        repo("reset", "-q", "--hard", base)
    other = Repo(repo.at.parent / "work-of-others")
    other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    copied()
    repo("update-ref", "-d", "refs/keep/0")
    root, _ = copied()
    (at,) = root.glob("old/**/*.files")
    raw = at.read_bytes()
    whole = seen(root)
    first, second, third = (one.start() for one in re.finditer(b"form\t", raw))
    gone = re.findall(rb"commit\t(\w+)", raw)[2].decode()
    away = [f"its table has lost 1 older state: {gone[:12]}"]
    # The oldest one stands last. It is in no repository any more.
    for end, said in (
        (0, away),
        (len("form\t1\nkind\told\n"), away),
        (raw.index(b"when\t", first) + 5, away),
        (second, away),
        (third, away),
        (raw.index(b"commit\t", third), away),
        (raw.index(b"commit\t", third) + 47, away),
        (raw.index(b"when\t", third) + 5, [copies_text.CUT_OFF]),
        (raw.index(b"\n\n", third) + 2, [copies_text.CUT_OFF]),
        (len(raw) - 1, [copies_text.CUT_OFF]),
        (len(raw), []),
    ):
        lost = said == away
        at.write_bytes(raw[:end])
        if rule:
            monkeypatch.setattr(copies, "RULE", f"{rule}{end}")
        for _ in range(2):
            _, state = copied()
            assert left(state).keys() <= {"~/work/shop"}, end
            assert [*the(state, "~/work/work-of-others")] == ["main"]
            assert not state["repos"]["~/work/shop"]["trouble"], end
            ((_, week),) = state["repos"]["~/work/shop"]["old"].items()
            assert (week["states"], week["earlier"]) == (3 - lost, 1 - lost), end
            assert [*week["lacks"]] == said, end
            for name in ("LIST.txt", "MISSING.txt") if said else ():
                assert said[0] in " ".join((root / name).read_text().split())
        # Everything as it was before.
        shutil.rmtree(root)
        repo("update-ref", "refs/keep/0", gone)
        copied()
        repo("update-ref", "-d", "refs/keep/0")
        copied()
        assert at.read_bytes() == raw and seen(root).keys() == whole.keys()


@pytest.mark.parametrize("rule", ["", "another"])
def test_a_table_of_something_gone_that_lost_its_end_is_named(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    folder = repo.branch("work")
    for n in range(3):
        repo.commit(f"{n}.py", f"{n}\n", folder)
    copied()
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "work")
    root, state = copied()
    ((_, gone),) = state["repos"]["~/work/shop"]["gone"].items()
    at = root / f"{gone['text']}.files"
    raw = at.read_bytes()
    first = raw.replace(b"files\t3\n", b"")
    assert first != raw and not left(state)
    for n, (data, cut) in enumerate(
        (
            (raw, False),
            # The first tables did not say how many files they have.
            (first, False),
            (b"", True),
            (raw[:30], True),
            (raw[: raw.index(b"\n\n") + 1], True),
            (raw[: raw.index(b"\n\n") + 2], True),
            (raw[:-1], True),
            (raw[: raw.rindex(b"committed")], True),
        )
    ):
        at.write_bytes(data)
        if rule:
            monkeypatch.setattr(copies, "RULE", f"{rule}{n}")
        for _ in range(2):
            _, state = copied()
            assert not state["repos"]["~/work/shop"]["trouble"]
            said = "somebody took" if rule and not data else copies_text.CUT_OFF
            assert any(said in one for one in missing(root)) == cut, n
            listed = " ".join((root / "LIST.txt").read_text().split())
            assert (said in listed) == cut, n
            assert ("Of 1 piece that is no longer" in listed) == cut, n
            (its,) = state["repos"]["~/work/shop"]["gone"].values()
            assert its["text"] == gone["text"]
            if rule:
                assert text(root, its).startswith("NOT COMPLETE") == cut, n


@pytest.mark.parametrize(
    ("knows", "after", "new_rule"),
    [(one, b"commit\t", False) for one in ("both", "no commits", "no week", "one")]
    + [(one, b"files\t", False) for one in ("both", "no commits", "no week")]
    + [(one, b"commit\t", True) for one in ("both", "no commits", "one")]
    + [(one, b"files\t", True) for one in ("both", "no commits")],
)
def test_a_week_that_lost_a_state_says_so_whatever_the_list_knew(
    repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
    knows: str,
    after: bytes,
    new_rule: bool,
) -> None:
    """After a run that was cut off, or one of an earlier version, only the table says which states there were."""
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    base = repo("rev-parse", "HEAD")
    for name in ("older", "newer"):
        repo.commit(f"{name}.py", f"{name} = 1\n")
        repo("update-ref", f"refs/keep/{name}", "HEAD")
        repo("reset", "-q", "--hard", base)
    gone = repo("rev-parse", "refs/keep/older")[:12]
    root, state = copied()
    ((week, its),) = state["repos"]["~/work/shop"]["old"].items()
    old = state["repos"]["~/work/shop"]["old"]
    if knows == "no commits":
        del old[week]["commits"]
    elif knows == "no week":
        del old[week]
    elif knows == "one":
        old[week]["commits"].remove(gone)
    (root / "state.json").write_text(json.dumps(state))
    # The second one in the table has lost its name, or it is gone and the first one has lost its files.
    at = root / f"{its['text']}.files"
    raw = at.read_bytes()
    end = raw.rindex(after) if after == b"commit\t" else raw.index(after) + 10
    at.write_bytes(raw[:end])
    repo("update-ref", "-d", "refs/keep/older")
    said = f"lost 1 older state: {gone}" if knows == "both" else copies_text.CUT_OFF
    if new_rule:
        # After an update the copy is made anew before anybody looks at a table.
        words(monkeypatch, "another")
    for _ in range(3):
        root, state = copied()
        assert state["repos"]["~/work/shop"]["old"][week]["states"] == 1
        assert any(said in one for one in missing(root))
        listed = (root / "LIST.txt").read_text()
        assert "Of the old states that projects keep 1 file needs a look." in listed


def test_a_week_that_lost_a_state_that_is_still_there_has_lost_nothing(
    repo: Repo,
) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    base = repo("rev-parse", "HEAD")
    for name in ("one", "two"):
        repo.commit(f"{name}.py", f"{name} = 1\n")
        repo("update-ref", f"refs/keep/{name}", "HEAD")
        repo("reset", "-q", "--hard", base)
    root, state = copied()
    (its,) = state["repos"]["~/work/shop"]["old"].values()
    at = root / f"{its['text']}.files"
    raw = at.read_bytes()
    second = raw.index(b"form\t", 10)
    for end in (0, 3, second + 7, raw.index(b"commit\t", second), len(raw) - 1):
        at.write_bytes(raw[:end])
        root, state = copied()
        (its,) = state["repos"]["~/work/shop"]["old"].values()
        assert at.read_bytes() == raw and not its["lacks"], end


@pytest.mark.parametrize("how", ["closed", "folder"])
def test_a_table_that_cannot_be_read_ends_no_run(
    repo: Repo, t3: T3, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    other = Repo(repo.at.parent / "other")
    other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    folder = repo.branch("work")
    repo.commit("a.py", "a = 1\n", folder)
    copied()
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "work")
    root, state = copied()
    ((_, gone),) = state["repos"]["~/work/shop"]["gone"].items()
    at = root / f"{gone['text']}.files"
    raw = at.read_bytes()
    if how == "closed":
        at.chmod(0)
    else:
        at.unlink()
        at.mkdir()
    other.commit("later.py", "later = 1\n")
    try:
        root, state = copied()
        assert copies.state_of(root)["at"] == state["at"]
        assert the(state, "~/work/other")["main"]["commits"] == 2
        assert not [one for one in state["repos"].values() if one["trouble"]]
        said = f"{gone['text']}.files could not be read"
        assert any(said in one for one in missing(root))
        assert said in " ".join((root / "LIST.txt").read_text().split())
        # Made anew it would be gone for good, so there the one before stays as it is.
        before = (root / "state.json").read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(copies, "RULE", "another")
            with pytest.raises(HarnessError):
                copied()
        assert (root / "state.json").read_bytes() == before
        assert os.path.lexists(at) and not (root / ".new").exists()
    finally:
        at.chmod(0o700)
    if how == "folder":
        at.rmdir()
        at.write_bytes(raw)
    _, state = copied()
    for name in ("LIST.txt", "MISSING.txt"):
        assert "could not be read" not in (root / name).read_text()
    assert not left(state)


def test_a_version_that_somebody_takes_away_during_a_run_is_not_shown_as_empty(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("app.py", "one\n", folder)
    copied()
    repo.commit("b.py", "1\n", folder)
    real = files.read_bytes

    def read_bytes(at: Any, **named: Any) -> bytes | None:
        return None if "files" in Path(at).parts else real(at, **named)

    monkeypatch.setattr(files, "read_bytes", read_bytes)
    _, state = copied()
    (said,) = state["repos"]["~/work/shop"]["trouble"]
    assert said.startswith("it could not be read (FileNotFoundError)")


def test_an_error_that_nobody_thought_of_hides_no_other_repository(
    repo: Repo, t3: T3, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Repo(repo.at.parent / "other")
    other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    copied()
    real = copies_pieces.read

    def read(main: Path, *more: Any) -> Any:
        if main == other.at:
            raise KeyError
        return real(main, *more)

    monkeypatch.setattr(copies_pieces, "read", read)
    repo.commit("b.py", "1\n")
    _, state = copied()
    assert the(state)["main"]["commits"] == 1
    assert left(state) == {
        "~/work/other": [
            "it could not be read (KeyError). It stands as it was copied last."
        ]
    }
    assert [*the(state, "~/work/other")] == ["main"]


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


def test_a_name_with_two_rules_behind_it_is_still_found(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each rule takes something else out of it, and the third nothing at all."""
    away = repo.at.parent.parent / "away"
    its = Repo(away / f"NEWSECRET-x-{TOKEN}")
    its.commit("a.py", "a = 1\n")
    alone = its.at.parent / "alone-NEWSECRET"
    its("worktree", "add", "-q", "--detach", str(alone))
    its.commit("b.py", "b = 1\n", alone)
    its.commit("c.py", "c = 1\n", its.branch("gone"))
    copied(str(its.at))
    its("worktree", "remove", "--force", str(its.at.parent / "gone"))
    its("branch", "-D", "gone")
    (first,) = (one for one in copied()[1]["repos"] if "away" in one)
    number = first[-8:]

    def same(rule: str) -> str:
        monkeypatch.setattr(copies, "RULE", rule)
        root, state = copied()
        (name,) = (one for one in state["repos"] if "away" in one)
        (gone,) = state["repos"][name]["gone"].values()
        assert gone["name"] == "gone" and gone["project"] == name, rule
        assert not state["repos"][name]["trouble"]
        found = the(state, name)
        assert len(found) == 2 and all(
            table(root, one["text"]) for one in found.values()
        )
        return name

    before = credential_text.find
    words(monkeypatch)
    second = same("second")
    assert second.endswith(f" {number}") and second.count("removed]") == 2
    assert same("third") == second
    monkeypatch.setattr(credential_text, "find", before)
    assert same("fourth") == first

    def nothing(_: str) -> list[Any]:
        return []

    monkeypatch.setattr(credential_text, "find", nothing)
    assert same("fifth") == f"~/away/{its.at.name}"


def test_a_folder_that_is_not_there_any_more_keeps_its_number(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    its = Repo(repo.at.parent.parent / f"away/NEWSECRET-x-{TOKEN}")
    its.commit("a.py", "a = 1\n")
    copied(str(its.at))
    shutil.rmtree(its.at)
    _, state = copied()
    (first,) = (one for one in state["repos"] if "away" in one)
    words(monkeypatch)
    for rule in ("another", "third"):
        monkeypatch.setattr(copies, "RULE", rule)
        root, state = copied()
        nowhere(root)
        (name,) = (one for one in state["repos"] if "away" in one)
        assert re.fullmatch(
            rf"~/away/\[word removed\]-x-\[.* removed\] {first[-8:]}", name
        )
        (gone,) = state["repos"][name]["gone"].values()
        assert gone["project"] == name and table(root, gone["text"])


def test_a_new_copy_that_was_killed_on_its_way_in_gets_there(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "a = 1\n", folder)
    copied()
    # What is gone can come from nowhere but the copy.
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "work")
    monkeypatch.setattr(copies, "RULE", "first")
    root, _ = copied()
    was = {at.relative_to(root) for at in root.rglob("*")}
    real, n = Path.replace, 0
    for n in range(20):
        count = itertools.count(n, -1)

        def replace(at: Path, to: Path) -> Path:
            if not next(count):
                raise KeyboardInterrupt
            return real(at, to)

        monkeypatch.setattr(copies, "RULE", f"rule {n}")
        with monkeypatch.context() as patch, suppress(KeyboardInterrupt):
            patch.setattr(Path, "replace", replace)
            copied()
            break
        root, state = copied()
        assert {at.relative_to(root) for at in root.rglob("*")} == was, n
        assert state["rule"] == f"rule {n}" and not left(state)
        (gone,) = state["repos"]["~/work/shop"]["gone"].values()
        assert [row[-1] for row in table(root, gone["text"])] == ["a.py"]
        assert kept(root) == {at.name for at in root.glob("files/*/*")} != set()
    # Five folders go aside, and five others, two lists and the state take their place.
    assert n == 13


def test_what_a_new_rule_could_not_finish_takes_no_room(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    for n in range(3):
        repo.commit(f"{n}.py", f"x = {n}\n", folder)
    root, _ = copied()
    was = {at: data for at, data in everything(root)}
    real = files.atomic_write
    n = 0
    for n in range(20):
        count = itertools.count(n, -1)

        def full(*args: Any, **named: Any) -> None:
            if next(count) <= 0:
                raise HarnessError("file_no_space")
            real(*args, **named)

        with monkeypatch.context() as patch:
            patch.setattr(copies, "RULE", "another")
            patch.setattr(files, "atomic_write", full)
            with pytest.raises(HarnessError, match="file_no_space"):
                copied()
        if copies.state_of(root)["rule"] == "another":
            break
        assert not (root / ".new").exists() and dict(everything(root)) == was, n
    assert n > 3
    assert not (root / ".new").exists() and not (root / ".old").exists()


def test_the_copy_is_never_away_for_long(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the one before goes away, which can take long, the new one is there already."""
    repo.commit("a.py", "x = 1\n", repo.branch("work"))
    root, _ = copied()
    real: Any = shutil.rmtree
    ours = {one.name for one in root.iterdir()}
    times: list[str] = []

    def rmtree(at: Path, **named: Any) -> None:
        assert ours <= {one.name for one in root.iterdir()}
        if at.parent == root and at.name in (".new", ".old") and not times:
            times.append(at.name)
            raise KeyboardInterrupt
        real(at, **named)
        assert ours <= {one.name for one in root.iterdir()}

    monkeypatch.setattr(copies, "RULE", "another")
    monkeypatch.setattr(shutil, "rmtree", rmtree)
    with pytest.raises(KeyboardInterrupt):
        copied()
    assert copies.state_of(root)["rule"] == "another" and (root / ".old").exists()
    root, state = copied()
    assert not (root / ".old").exists() and not (root / ".new").exists()
    assert [*the(state)] == ["work"] and not left(state)


@pytest.mark.parametrize("first", [True, False])
def test_what_a_run_that_was_cut_off_has_left_does_not_come_along(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    if not first:
        copied()
    folder = repo.branch("NEWSECRET-work")
    repo.commit("a.py", "1\n", folder)

    def cut_off(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, suppress(KeyboardInterrupt):
        patch.setattr(copies, "_on_disk", cut_off)
        copied()
    root = copies.folder(paths.resolve())
    assert [*root.rglob("*NEWSECRET*")]
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "NEWSECRET-work")
    words(monkeypatch)
    root, _ = copied()
    nowhere(root)


def test_the_state_has_no_old_word_as_soon_as_it_says_that_the_rule_is_new(
    repo: Repo, t3: T3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also for what it only names: a repository that no project knows, one that no call has named yet, other names in Git,
    and lines of the server."""
    repo("update-ref", "refs/NEWSECRET/one", repo.commit("a.py", "1\n"))
    repo.published("HEAD~1", "origin/NEWSECRET")
    repo.write(".harness.toml", '[copies]\nlines = ["origin/NEWSECRET"]\n')
    Repo(repo.at.parent / "NEWSECRET-stranger").commit("a.py", "1\n")
    other = Repo(repo.at.parent.parent / "away/NEWSECRET-waits")
    other.commit("a.py", "1\n")
    t3.projects.append(other.at)
    root, state = copied("shop")
    assert state["unknown"] and state["waiting"]
    row = state["repos"]["~/work/shop"]
    assert "refs/NEWSECRET" in row["others"] and "origin/NEWSECRET" in row["server"]
    words(monkeypatch)

    def cut_off(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, suppress(KeyboardInterrupt):
        patch.setattr(copies, "_places", cut_off)
        copied()
    assert copies.state_of(root)["rule"] == "another"
    nowhere(root)


def test_a_folder_that_gets_another_name_is_still_the_same_piece(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    alone = repo.at.parent / "alone-NEWSECRET"
    repo("worktree", "add", "-q", "--detach", str(alone))
    repo.commit("a.py", "1\n", alone)
    copied()
    words(monkeypatch)
    root, state = copied()
    nowhere(root)
    ((name, piece),) = the(state).items()
    assert re.fullmatch(r"~/work/alone-\[word removed\] [0-9a-f]{8}", name)
    assert piece["folder"] == name and not state["repos"]["~/work/shop"]["gone"]


def test_a_new_rule_after_a_first_run_without_a_list(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    root, _ = copied()
    shutil.rmtree(root / "lists")
    (root / "LIST.txt").unlink()
    words(monkeypatch)
    root, state = copied()
    assert (root / "LIST.txt").exists() and [*the(state)] == ["work"]


@pytest.mark.parametrize("links", [True, False])
def test_what_stays_the_same_is_not_written_twice(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, links: bool
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "a = 1\n", folder)
    repo.commit("b.py", "b = 'NEWSECRET'\n", folder)
    repo.commit("c.py", "c = 1\n", folder)
    copied()
    # What is gone from the repository can come from nowhere else.
    repo("reset", "-q", "--hard", "HEAD~1", at=folder)
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "work")
    root, _ = copied()
    before = {at.name: at.stat().st_ino for at in root.glob("files/*/*")}
    words(monkeypatch)
    if not links:

        def no(*_: object, **__: object) -> None:
            raise OSError

        monkeypatch.setattr(os, "link", no)
    root, state = copied()
    now = {at.name: at.stat() for at in root.glob("files/*/*")}
    same = [name for name in now if before.get(name) == now[name].st_ino]
    assert {*now} == kept(root) and (len(now), len(same)) == (3, 2 * links)
    # Nothing of the one before is left that could still lead to them.
    assert {one.st_nlink for one in now.values()} == {1}
    assert not (root / ".new").exists() and rests(root) == ["word"]
    (gone,) = state["repos"]["~/work/shop"]["gone"].values()
    assert gone["lacks"] == {"file* with a password or key cut out": 1}


def test_a_version_that_is_not_there_is_not_called_whole(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    copied()
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "work")
    root, _ = copied()
    for at in root.glob("files/*/*"):
        at.unlink()
    monkeypatch.setattr(copies, "RULE", "another")
    root, state = copied()
    (gone,) = state["repos"]["~/work/shop"]["gone"].values()
    ((*_, said, _),) = table(root, gone["text"])
    assert said == "out: it is no longer in the copy" and gone["lacks"]


def test_a_piece_without_its_table_is_named(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    root, state = copied()
    (root / f"{the(state)['work']['text']}.files").unlink()
    repo("worktree", "remove", "--force", str(folder))
    repo("branch", "-D", "work")
    monkeypatch.setattr(copies, "RULE", "another")
    root, state = copied()
    (gone,) = state["repos"]["~/work/shop"]["gone"].values()
    assert not gone["lacks"] and gone["table"].startswith("somebody took pieces/")
    assert text(root, gone).startswith(
        f"NOT COMPLETE. Not in the copy, or not as it is: {copies.NO_TABLE}"
    )
    assert "a.py" in text(root, gone)
    listed = " ".join((root / "LIST.txt").read_text().split())
    assert gone["table"] in listed and "Of 1 piece that is no longer" in listed


@pytest.mark.parametrize("deep", ["", "/shop"])
def test_a_folder_with_a_secret_in_its_name_is_found_again(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, deep: str
) -> None:
    """Nobody writes its name down, and no project knows it."""
    away = repo.at.parent.parent / "away"
    # One beside it differs only in the secret.
    other = Repo(away / f"x-{'ghp_' + 'b2C3d4E5f6A1' * 3}{deep}")
    other.commit("a.py", "1\n")
    its, new = (Repo(away / f"x-{one}{deep}") for one in (TOKEN, "NEWSECRET"))
    for one in (its, new):
        one.commit("a.py", "a = 1\n")
        copied(str(one.at))
    words(monkeypatch)
    for n in (2, 3):
        its.write("a.py", f"a = {n}\n")
        new.write("a.py", f"b = {n}\n")
        root, state = copied()
        nowhere(root)
        stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
        assert f"a = {n}\n".encode() in stored and f"b = {n}\n".encode() in stored
        assert [len(one["pieces"]) for one in state["repos"].values()] == [1, 1, 0]
        assert not [one for one in state["repos"].values() if one["gone"]]
    # One that Git cannot read at the moment is not gone.
    (its.at / ".git/HEAD").rename(its.at / ".git/away")
    _, state = copied()
    assert not [one for one in state["repos"].values() if one["gone"]]
    shutil.rmtree(its.at)
    _, state = copied()
    assert sorted(len(one["gone"]) for one in state["repos"].values()) == [0, 0, 1]


# ---- What Git lacks, and submodules ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tree", "where"),
    [
        ("stash^1:deep", copies_pieces.UNDER),
        ("stash^2:deep", copies_pieces.STAGED),
        ("stash^3:new", copies_pieces.UNTRACKED),
    ],
)
def test_a_stash_of_which_git_lacks_a_part_is_named(
    repo: Repo, tree: str, where: str
) -> None:
    folder = repo.branch("work")
    repo.commit("deep/one.py", "one = 1\n", folder)
    repo.write("deep/one.py", "one = 2\n", folder)
    repo("add", "-u", at=folder)
    repo.write("deep/one.py", "one = 3\n", folder)
    repo.write("new/loose.py", "loose = 1\n", folder)
    repo("stash", "push", "-q", "-u", at=folder)
    repo("reset", "-q", "--hard", "origin/main", at=folder)
    _, state = copied()
    assert not left(state)
    oid = repo("rev-parse", tree)
    (repo.at / ".git/objects" / oid[:2] / oid[2:]).unlink()
    root, state = copied()
    (piece,) = (one for name, one in the(state).items() if name != "work")
    said = f"{copies_text.WHERE[where].lower()}: {copies.LOST}"
    assert piece["lacks"][said] == 1 and said in left(state)["~/work/shop"]
    assert said in " ".join((root / "LIST.txt").read_text().split())
    assert text(root, piece).startswith("NOT COMPLETE")
    # The rest of it is still there.
    stored = b"".join(data for at, data in everything(root) if "files" in at.parts)
    assert (b"loose = 1" in stored) and (b"one = 1" in stored)


def test_the_servers_of_submodules_are_asked_too(
    inside: tuple[Repo, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, sub = inside
    tip = repo.commit("lib.py", "two\n", sub)
    asked: list[Path] = []

    def ask(at: Path, *_: object) -> tuple[dict[str, str], list[str]]:
        asked.append(at)
        return {"origin/main": tip} if at != repo.at else {}, []

    monkeypatch.setattr(copies_pieces, "ask_servers", ask)
    copied()
    assert not asked
    for only, whom in ((), "all"), (("work/shop",), "work/shop"):
        shutil.rmtree(copies.folder(paths.resolve()))
        _, state = copied(*only, ask=(whom,))
        assert asked == [repo.at, sub], whom
        its = state["repos"]["~/work/shop/sub"]
        assert its["server"]["origin/main"][0] == tip and not its["pieces"]
        asked.clear()
    # A later run knows it from the start, and asks it once, also if the call only names the project around it.
    for whom in ("all", "work/shop"):
        copied(ask=(whom,))
        assert sorted(asked) == [repo.at, sub], whom
        asked.clear()
    # So it is if its turn comes before that of the project.
    folder = repo.at.parent / "a-folder"
    repo("worktree", "add", "-q", "--detach", str(folder))
    allow = "-c", "protocol.file.allow=always"
    repo(*allow, "submodule", "update", "-q", "--init", at=folder)
    repo("remote", "set-url", "origin", "https://git.example/b.git", at=folder / "sub")
    copied()
    assert not asked
    _, state = copied(ask=("work/shop",))
    assert sorted(asked) == [folder / "sub", repo.at, sub]
    # It is a clone of its own that does not have the commit, so the list says so.
    its = state["repos"]["~/work/a-folder/sub"]
    assert its["asked"]["origin/main"][0] == tip
    assert "has moved origin/main on to" in its["trouble"][0]
    assert [*state["repos"]] == [
        "~/work/a-folder/sub",
        "~/work/shop",
        "~/work/shop/sub",
    ]


def test_a_submodule_that_was_staged_and_went_on_has_both_commits(
    inside: tuple[Repo, Path],
) -> None:
    repo, sub = inside
    first = repo.commit("lib.py", "two\n", sub)
    repo("add", "sub")
    second = repo.commit("lib.py", "three\n", sub)
    root, state = copied()
    rows = table(root, the(state)["main"]["text"])
    assert [row[:4] for row in rows] == [
        ["open", "changed", "160000", second],
        ["staged", "changed", "160000", first],
    ]
    assert not left(state)
