"""Whoever has only the copy and a clone from the server gets every piece back as it was, or hears what is not as it was."""

import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.test_copies import ADDRESS, T3, TOKEN, copied, seen, table, the
from tests.test_copies import inside as inside
from tests.test_copies import repo as repo
from tests.test_copies import t3 as t3
from tests.test_copies_pieces import SERVER, Repo, change

from harness_cli.copies import run
from harness_core import (
    copies,
    copies_back,
    copies_pieces,
    copies_text,
    move_there,
    paths,
)
from harness_core.copies_back import (
    ABSENT,
    LAST,
    LINE,
    NAMELESS,
    NOTE,
    NUMBER,
    OLDER,
    OTHER,
    Back,
    told,
)
from harness_core.copies_back import SERVER as FROM_SERVER
from harness_core.move_there import No

PNG = b"\x89PNG\r\n\x1a\n\0"


def cloned(repo: Repo, name: str = "clone") -> Repo:
    """Another repository that has what the server has, and nothing else of this one."""
    made = Repo(repo.at.parent / name)
    main = "refs/remotes/origin/main"
    if repo("for-each-ref", main):
        fetch = ("-c", "maintenance.auto=false", "fetch", "-q", "--no-tags")
        made(*fetch, str(repo.at), f"{main}:{main}")
        # As in every clone, Git has written down at least one branch.
        made("update-ref", "refs/heads/main", main)
    return made


def back(
    name: str,
    clone: Repo,
    to: str = "back",
    project: str = "shop",
    repo: Path | None = None,
    branch: str = "",
) -> Back:
    at = clone.at.parent / to
    return copies_back.back(
        paths.resolve(), project, name, at, repo=repo or clone.at, branch=branch
    )


def lies(folder: Path) -> dict[str, tuple[Any, ...]]:
    """What lies in a folder, without what belongs to Git."""
    found: dict[str, tuple[Any, ...]] = {}
    for at in sorted(folder.rglob("*")):
        path = str(at.relative_to(folder))
        if path.split("/")[0] == ".git" or at.is_dir() and not at.is_symlink():
            continue
        link = at.is_symlink()
        found[path] = (
            ("link", os.readlink(at))
            if link
            else (at.stat().st_mode & 0o111 != 0, at.read_bytes())
        )
    return found


def state(repo: Repo, folder: Path) -> list[str]:
    """What Git says of the open files, with what is staged as well."""
    said = repo("status", "--porcelain=v2", "-z", "-uall", "--no-renames", at=folder)
    return sorted(filter(None, said.split("\0")))


def tree(repo: Repo, at: Path | None = None, commit: str = "HEAD") -> str:
    return repo("rev-parse", f"{commit}^{{tree}}", at=at)


def left(done: Back) -> list[tuple[str, str, str]]:
    return sorted((one.path, one.what, one.from_) for one in done.left)


# --- as it was --------------------------------------------------------------------------------------------------------------


def test_a_branch_comes_back_with_its_open_files(repo: Repo) -> None:
    for path in ("gone.py", "loose.py", "tool.sh", "d/a.py", "both.py"):
        repo.commit(path, f"{path}\n")
    repo.published()
    folder = repo.branch("t3/work")
    repo.commit("new.py", "one\r\ntwo\n", folder)
    repo("rm", "-q", "gone.py", at=folder)
    (folder / "tool.sh").chmod(0o755)
    (folder / "way.py").symlink_to("d/a.py")
    repo("add", "-A", at=folder)
    repo("commit", "-q", "-m", "Second\n\nWith a reason.", at=folder)
    # In no commit: changed, gone, new, a program, a link, a folder for a file, and a version that was staged.
    repo.write("app.py", "changed\r\n", folder)
    (folder / "loose.py").unlink()
    repo.write("e/ö \t.py", "new\n", folder)
    (folder / "e/ö \t.py").chmod(0o755)
    (folder / "to.py").symlink_to("../elsewhere")
    shutil.rmtree(folder / "d")
    repo.write("d", "a file now\n", folder)
    (folder / "d").rename(folder / "d.md")
    repo.write("d/a.py/b.py", "deeper\n", folder)
    repo.write("both.py", "staged\n", folder)
    repo("add", "both.py", at=folder)
    repo.write("both.py", "later\n", folder)
    copied()
    clone = cloned(repo)
    before = seen(clone.at)
    done = back("t3/work", clone)
    assert not done.left and done.list_ is None and not done.remarks
    assert lies(done.folder) == lies(folder)
    assert tree(clone, done.folder) == tree(repo, folder)
    assert clone("show", ":both.py", at=done.folder) == "staged"
    assert state(clone, done.folder) == state(repo, folder)
    assert clone("rev-parse", "HEAD^", at=done.folder) == repo("rev-parse", "main")
    assert clone("symbolic-ref", "HEAD", at=done.folder) == "refs/heads/t3/work"
    said = clone("log", "-1", "--format=%B", at=done.folder)
    assert said.startswith("Brought back from the copy: t3/work\n")
    assert "change new.py" in said
    assert re.search(
        r"  Second\n      With a reason\.\n\n  \w{12}  .*  change new\.py$", said
    )
    # Of what was there nothing is another one now. There is more of it.
    after = seen(clone.at)
    files = [at for at in before if Path(at).is_file()]
    assert [after[at][3] for at in files] == [before[at][3] for at in files]
    assert clone("config", "--list", "--local") == cloned(repo, "other")(
        "config", "--list", "--local"
    )


@pytest.mark.parametrize("seed", range(6))
def test_whatever_somebody_did_comes_back_or_is_named(
    tmp_path: Path, t3: T3, seed: int
) -> None:
    rnd = random.Random(seed)
    repo = Repo(tmp_path / "home/shop")
    t3.projects.append(repo.at)
    repo("remote", "add", "origin", SERVER)
    repo.commit("app.py", "one\n")
    repo.published()
    folders = [repo.at, *(repo.branch(f"b{n}") for n in range(7))]
    for _ in range(20):
        change(repo, rnd, rnd.choice(folders))
    for at in folders[::2]:
        change(repo, rnd, at)
        how = "--soft" if rnd.random() < 0.5 else "--mixed"
        repo("reset", "-q", how, "HEAD~1", at=at)
    root, its = copied()
    clone = cloned(repo)
    whole = 0
    for name, piece in the(its, "~/shop").items():
        folder = Path(piece["folder"]).expanduser()
        done = back(name, clone, f"back-{name}", branch=f"again-{name}")
        rows = table(root, piece["text"])
        off = {one.path for one in done.left}
        # What lies on top of the others counts, and the versions that were staged.
        last = {row[-1]: row for row in rows if row[0] == "committed"}
        last |= {row[-1]: row for row in rows if row[0] == "open"}
        its = [*last.values(), *(row for row in rows if row[0] == "staged")]
        assert off == {copies_text.unquoted(r[-1]) for r in its if r[4][:3] == "out"}
        there, here = lies(folder), lies(done.folder)
        for path in {*there, *here} - off:
            assert here.get(path) == there.get(path), path
        for one in done.left:
            assert (one.what == ABSENT) == (one.path not in here), one
        if not any(row[0] == "committed" and row[4][:3] == "out" for row in rows):
            assert tree(clone, done.folder) == tree(repo, folder)
            whole += 1
    assert whole


def test_what_many_branches_share_is_a_commit_of_its_own(repo: Repo) -> None:
    folder = repo.branch("shared")
    repo.commit("line.py", "1\n", folder)
    repo.commit("d.png", PNG, folder)
    for n in range(5):
        folder = repo.branch(f"w{n}", "shared")
        repo.commit(f"w{n}.py", "1\n", folder)
    repo.commit("line.py", "2\n", folder)
    root, its = copied()
    piece = the(its)["w4"]
    assert piece["line"]
    clone = cloned(repo)
    done = back("w4", clone)
    log = clone("log", "--format=%s", "origin/main..", at=done.folder).splitlines()
    assert log == [
        "Brought back from the copy: w4",
        "Brought back from the copy: what many branches share",
    ]
    names = clone("show", "--format=", "--name-only", "HEAD", at=done.folder)
    assert names.split() == ["line.py", "w4.py"]
    assert left(done) == [("d.png", ABSENT, "")]
    said = clone("log", "-1", "--format=%B", "HEAD^", at=done.folder)
    assert "lines/" in said and piece["line"][:12] in said and "  d.png  (png" in said
    (
        root / f"{its['repos']['~/work/shop']['lines'][piece['line']]['text']}.files"
    ).unlink()
    with pytest.raises(No, match="lacks a part of the common line"):
        back("w4", clone, "again", branch="again")


def test_a_stash_comes_back_on_the_commit_that_it_was_made_on(repo: Repo) -> None:
    folder = repo.branch("work")
    repo.commit("below.py", "1\n", folder)
    repo.commit("a.json", "{}\n", folder)
    repo.write("app.py", "staged\n", folder)
    repo("add", "app.py", at=folder)
    repo.write("app.py", "later\n", folder)
    repo.write("new.py", "new\n", folder)
    was, how = lies(folder), state(repo, folder)
    made_on = tree(repo, folder)
    repo("stash", "push", "-q", "-u", at=folder)
    root, its = copied()
    (stash,) = [one for one in the(its).values() if one["kind"] == "stash"]
    rows = [(row[0], row[-1]) for row in table(root, stash["text"])]
    assert ("under", "below.py") in rows and ("kept", "below.py") not in rows
    # Its own text shows only what was put aside.
    text = (root / f"{stash['text']}.txt").read_text()
    assert "FILES IN THE COMMITS THAT IT WAS MADE ON" in text and "+1\n" not in text
    assert not stash["lacks"]
    clone = cloned(repo)
    done = back(stash["name"], clone)
    assert done.branch == f"back/stash-{stash['name']}" and not done.left
    assert lies(done.folder) == was and state(clone, done.folder) == how
    assert tree(clone, done.folder) == made_on
    assert done.remarks == ["What was in the stash lies in the folder as open files."]
    # On a commit of the server there is nothing to be made for it.
    repo.write("app.py", "other\n")
    repo("stash", "push", "-q")
    copied()
    name = repo("rev-parse", "stash@{0}")[:12]
    done = back(name, clone, "second")
    assert done.commit == clone("rev-parse", "origin/main")
    assert [row[:5] for row in state(clone, done.folder)] == ["1 .M "]


def test_an_old_state_and_a_folder_without_a_branch(repo: Repo) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    folder = repo.branch("work")
    for name in ("one", "two"):
        repo.commit(f"{name}.py", f"{name}\n", folder)
        repo("update-ref", f"refs/keep/{name}", "HEAD", at=folder)
        repo("reset", "-q", "--hard", "main", at=folder)
    repo("checkout", "-q", "--detach", at=folder)
    repo.commit("three.py", "three\n", folder)
    copied()
    clone = cloned(repo)
    for n, name in enumerate(("refs/keep/two", "keep/one")):
        done = back(name, clone, f"old{n}")
        assert done.branch == f"back/keep/{name[-3:]}" and not done.left
        assert {*lies(done.folder)} == {"app.py", f"{name[-3:]}.py"}
        said = clone("log", "-1", "--format=%B", at=done.folder)
        assert f"What its commits said:\n\nchange {name[-3:]}.py" in said
    for n, name in enumerate(("work", "~/work/work")):
        done = back(name, clone, f"folder{n}", branch=f"f{n}")
        assert lies(done.folder) == lies(folder)
    assert back("work", clone, "third").branch == "back/work"


def test_without_a_server_it_has_no_history(repo: Repo) -> None:
    repo("remote", "remove", "origin")
    repo.commit("a.py", "1\n")
    copied()
    clone = Repo(repo.at.parent / "empty")
    done = back("main", clone, branch="again")
    assert not done.left and lies(done.folder) == {
        path: one for path, one in lies(repo.at).items()
    }
    assert clone("rev-list", "--count", "HEAD", at=done.folder) == "1"


def test_open_files_before_the_first_commit(tmp_path: Path, t3: T3) -> None:
    repo = Repo(tmp_path / "home/work/fresh")
    t3.projects.append(repo.at)
    repo.write("a.py", "1\n")
    _, its = copied()
    (name,) = the(its, "~/work/fresh")
    clone = Repo(tmp_path / "home/work/empty")
    done = back(name, clone, project="fresh", branch="again")
    assert not done.left and not done.commit
    assert lies(done.folder) == lies(repo.at)
    assert clone("symbolic-ref", "HEAD", at=done.folder) == "refs/heads/again"


def test_with_the_long_numbers(tmp_path: Path, t3: T3) -> None:
    def long(name: str) -> Repo:
        made = Repo(tmp_path / "home" / name)
        shutil.rmtree(made.at / ".git")
        made("init", "-q", "-b", "main", "--object-format=sha256")
        made("config", "user.name", "Somebody")
        made("config", "user.email", "somebody@example.com")
        return made

    repo = long("shop")
    t3.projects.append(repo.at)
    repo("remote", "add", "origin", SERVER)
    repo.commit("app.py", "one\n")
    repo.commit("gone.py", "one\n")
    repo.published()
    folder = repo.branch("work")
    repo("rm", "-q", "gone.py", at=folder)
    repo.commit("a.py", "1\n", folder)
    repo.write("b.py", "2\n", folder)
    copied()
    clone = long("clone")
    main = "refs/remotes/origin/main"
    clone("fetch", "-q", "--no-tags", str(repo.at), f"{main}:{main}")
    done = back("work", clone)
    assert not done.left and lies(done.folder) == lies(folder)
    with pytest.raises(No, match="numbers its files in another way"):
        back("work", Repo(tmp_path / "home/short"), "other")


# --- not as it was ----------------------------------------------------------------------------------------------------------


def test_what_the_copy_lacks_is_named_with_where_the_older_one_is_from(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("server.png", "line.png", "last.png", "gone.png"):
        repo.commit(name, PNG + b"1")
    repo.commit("data.csv", "1\n")
    repo.commit("staged.csv", "1\n")
    repo.published()
    folder = repo.branch("work")
    repo.commit("server.png", PNG + b"2", folder)
    repo.commit("data.csv", "2\n", folder)
    repo.commit("staged.csv", "2\n", folder)
    repo.commit("new.pdf", b"%PDF\0", folder)
    repo.commit("secret.py", f"U = '{ADDRESS}'\nx = 1\n", folder)
    repo("rm", "-q", "gone.png", at=folder)
    repo("commit", "-q", "-m", "gone", at=folder)
    repo.write("data.csv", "3\n", folder)
    repo.write("open.json", "3\n", folder)
    repo.write("staged.csv", "3\n", folder)
    repo("add", "staged.csv", at=folder)
    repo.write("staged.csv", "4\n", folder)
    copied()
    clone = cloned(repo)
    done = back("work", clone)
    assert left(done) == [
        ("data.csv", OLDER, LAST),
        ("new.pdf", ABSENT, ""),
        ("open.json", ABSENT, ""),
        ("secret.py", NOTE, ""),
        ("server.png", OLDER, FROM_SERVER),
        ("staged.csv", ABSENT, ""),
        ("staged.csv", OLDER, LAST),
    ]
    here = lies(done.folder)
    assert here["server.png"][1] == PNG + b"1" and here["data.csv"][1] == b"2\n"
    assert b"x = 1" in here["secret.py"][1] and b"tr0ub4dor" not in here["secret.py"][1]
    assert "gone.png" not in here and "new.pdf" not in here
    said = clone("log", "-1", "--format=%B", at=done.folder)
    older = (
        "OLDER VERSION FROM THE SERVER. The copy lacks the one that belongs there:\n"
    )
    assert f"{older}  server.png  (png, a kind that is never copied)\n" in said
    assert "  new.pdf  (" in said and "  secret.py  (" in said
    # What was in no commit is not the matter of the commit.
    assert "open.json" not in said and "LAST COMMIT" not in said
    assert done.list_ and "open.json" in done.list_.read_text()
    argv = ["back", "shop", "work", "--repo", str(clone.at), "--branch", "again"]
    assert run([*argv, "--to", str(clone.at.parent / "again")]) == 1
    out = capsys.readouterr().out
    assert out.startswith("NOT EVERYTHING IS BACK. 6 files are not as before.")
    assert out.index("OLDER VERSION FROM") < out.index("NOT THERE.")
    assert "OLDER VERSION FROM ITS LAST COMMIT" in out


def test_a_staged_version_that_is_not_in_the_copy_keeps_no_open_file_back(
    repo: Repo,
) -> None:
    """The one that was staged is too large, and the one in the folder is not. That one is the work of today."""
    repo.commit("gone.py", "1\n")
    repo.commit("same.py", "1\n")
    repo.published()
    folder = repo.branch("work")
    names = ("app.py", "new.py", "gone.py", "same.py")
    for name in names:
        repo.write(name, "x" * 2_500_000, folder)
    repo("add", *names, at=folder)
    repo.write("app.py", "good\n", folder)
    repo.write("new.py", "good\n", folder)
    (folder / "gone.py").unlink()
    copied()
    clone = cloned(repo)
    done = back("work", clone)
    here = lies(done.folder)
    assert here["app.py"][1] == here["new.py"][1] == b"good\n"
    assert "gone.py" not in here
    # This one was staged as it lay there, and only the older version is known.
    assert here["same.py"][1] == b"1\n"
    assert ("same.py", OLDER, FROM_SERVER) in left(done)
    assert [one for one in left(done) if one[1] == ABSENT] == [
        (name, ABSENT, "") for name in ("app.py", "gone.py", "new.py")
    ]


def test_an_older_version_from_the_common_line(repo: Repo) -> None:
    repo.commit("a.csv", "1\n")
    repo.published()
    folder = repo.branch("shared")
    repo.commit("a.csv", "2\n", folder)
    for n in range(5):
        folder = repo.branch(f"w{n}", "shared")
        repo.commit(f"w{n}.py", "1\n", folder)
    repo.write("a.csv", "3\n", folder)
    copied()
    done = back("w4", cloned(repo))
    assert left(done) == [("a.csv", OLDER, LINE)]
    assert lies(done.folder)["a.csv"][1] == b"2\n"


def test_what_is_left_of_a_file_is_what_was_written(repo: Repo) -> None:
    text = f"U = '{ADDRESS}'\nx = 1\n"
    folder = repo.branch("work")
    repo.commit("a.py", text, folder)
    repo.write("b.py", f"{text}y = 2\n", folder)
    root, its = copied()
    # The same number again in a run that reads no file.
    assert copied()[0] == root
    clone = cloned(repo)
    done = back("work", clone)
    assert left(done) == [("a.py", NOTE, ""), ("b.py", NOTE, "")]
    assert "nobody could check" not in done.left[0].why
    files = {row[-1]: row for row in table(root, the(its)["work"]["text"])}
    for path, row in files.items():
        cut = root / f"files/{row[3][:2]}/{row[3]}-cut.txt"
        rest = subprocess.run(["git", "hash-object", str(cut)], capture_output=True)
        assert row[4].startswith(f"cut {rest.stdout.decode().strip()}: "), path
        again = broken(root, str(cut.relative_to(root)), "x = 1", "x = 7")
        nothing(clone, lambda: back("work", clone, "2", branch="2"), "is damaged")
        again()
    # An earlier version of the harness didn't write the number down.
    at = root / f"{the(its)['work']['text']}.files"
    for row in files.values():
        at.write_text(
            at.read_text().replace(row[4], f"cut: {row[4].partition(': ')[2]}")
        )
    done = back("work", clone, "3", branch="3")
    assert all("nobody could check the rest" in one.why for one in done.left)
    at.write_text(at.read_text().replace("cut: ", "cut 12ab: ", 1))
    nothing(clone, lambda: back("work", clone, "4", branch="4"), "nothing sensible")


def test_names_that_are_hard_to_say(repo: Repo) -> None:
    odd = ["Icon\r.py", "a\nb.py", "back\\slash.py", " .py"]
    odd += ['"q".py', "-n.py", ":(top).py", "é.py"]
    # A Mac has no names that are no text.
    odd += [] if sys.platform == "darwin" else [os.fsdecode(b"\xff.py")]
    for path in odd:
        repo.write(path, "1\n")
    repo("add", "-A")
    repo.commit("old\r.png", PNG + b"1")
    repo.published()
    folder = repo.branch("work")
    for n, path in enumerate(odd):
        repo.write(path, "2\n", folder)
        if n % 2:
            repo("--literal-pathspecs", "add", "--", path, at=folder)
    repo("commit", "-q", "-m", "x", at=folder)
    repo.commit("old\r.png", PNG + b"2", folder)
    for path in odd:
        repo.write(f"d/{path}", "3\n", folder)
    copied()
    done = back("work", cloned(repo))
    assert left(done) == [("old\r.png", OLDER, FROM_SERVER)]
    was = lies(folder) | {"old\r.png": (False, PNG + b"1")}
    assert lies(done.folder) == was


def test_a_file_and_a_folder_that_took_each_others_place(repo: Repo) -> None:
    for path in ("file.py", "folder.py/a.py", "folder.py/b/c.py", "both.py"):
        repo.commit(path, "1\n")
    (repo.at / "link").symlink_to("folder.py")
    repo("add", "link")
    repo("commit", "-q", "-m", "link")
    repo.published()
    folder = repo.branch("work")
    repo.commit("both.py", "2\n", folder)
    for path in ("file.py", "link", "both.py"):
        (folder / path).unlink()
        repo.write(f"{path}/new.py", "3\n", folder)
    shutil.rmtree(folder / "folder.py")
    repo.write("folder.py", "a file\n", folder)
    root, its = copied()
    rows = {
        row[-1]: row[1]
        for row in table(root, the(its)["work"]["text"])
        if row[0] == "open"
    }
    assert {path for path, how in rows.items() if how == "deleted"} == {
        "file.py", "link", "both.py", "folder.py/a.py", "folder.py/b/c.py",
    }  # fmt: skip
    clone = cloned(repo)
    done = back("work", clone)
    assert not done.left and lies(done.folder) == lies(folder)
    # The same in a commit.
    repo("add", "-A", at=folder)
    repo("commit", "-q", "-m", "all", at=folder)
    copied()
    done = back("work", clone, "again", branch="again")
    assert not done.left and lies(done.folder) == lies(folder)
    assert tree(clone, done.folder) == tree(repo, folder)


def test_a_conflict_and_a_half_done_rebase(repo: Repo) -> None:
    folder = repo.branch("work")
    repo.commit("app.py", "mine\n", folder)
    repo.commit("app.py", "theirs\n")
    repo("rebase", "main", at=folder, fine=True)
    was = lies(folder)
    assert b"<<<<<<<" in was["app.py"][1]
    _, its = copied()
    (name,) = [name for name in the(its) if name.endswith("/work")]
    done = back(name, cloned(repo), branch="again")
    assert not done.left and lies(done.folder) == was
    (remark,) = done.remarks
    assert remark.startswith("It was in the middle of a rebase when it was copied.")


def test_a_repository_inside_this_one(repo: Repo) -> None:
    inner = Repo(repo.at.parent / "inner")
    first = inner.commit("a.py", "1\n")
    folder = repo.branch("work")
    allow = ("-c", "protocol.file.allow=always")
    repo(*allow, "submodule", "add", "-q", str(inner.at), "libs/inner", at=folder)
    repo("commit", "-q", "-m", "with", at=folder)
    other = Repo(folder / "nested")
    other.commit("b.py", "1\n")
    copied()
    clone = cloned(repo)
    done = back("work", clone)
    assert left(done) == [
        ("libs/inner", copies_back.NUMBER, ""),
        ("nested/", ABSENT, ""),
    ]
    assert tree(clone, done.folder) == tree(repo, folder)
    assert first in clone("ls-tree", "HEAD", "libs/inner", at=done.folder)
    assert not clone("status", "--porcelain", at=done.folder)


def test_work_in_a_submodule_and_the_commit_of_it_that_was_staged(
    inside: tuple[Repo, Path],
) -> None:
    repo, sub = inside
    first = repo.commit("lib.py", "two\n", sub)
    repo("add", "sub")
    second = repo.commit("lib.py", "three\n", sub)
    repo.write("new.py", "new\n", sub)
    copied()
    done = back("main", cloned(repo), branch="again")
    assert left(done) == [("sub", NUMBER, ""), ("sub", NUMBER, "")]
    assert [one.why.startswith("the version that was staged") for one in done.left] == [
        False,
        True,
    ]
    said = repo("ls-files", "--stage", "sub", at=done.folder)
    assert said.split()[:2] == ["160000", first]
    # What was in it is a piece of its own, and here its repository is the clone.
    before = lies(repo.at), state(repo, sub)
    done = back("main", repo, "sub-back", "shop/sub", sub, "again")
    assert not done.left and tree(repo, done.folder) == tree(repo, sub, second)
    assert lies(done.folder)["lib.py"][1] == b"three\n"
    assert state(repo, done.folder) == ["? new.py"] == state(repo, sub)
    assert (lies(repo.at), state(repo, sub)) == before


def test_a_submodule_whose_folder_is_gone(inside: tuple[Repo, Path]) -> None:
    repo, sub = inside
    shutil.rmtree(sub)
    copied()
    done = back("main", cloned(repo), branch="again")
    assert not done.left and lies(done.folder) == lies(repo.at)
    assert state(repo, done.folder) == state(repo, repo.at)


def test_a_clone_that_goes_into_its_submodules_by_itself(
    inside: tuple[Repo, Path], tmp_path: Path
) -> None:
    """What is set up in there counts only in there, and what is in there is a piece of its own."""
    repo, _ = inside
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    copied()
    clone = cloned(repo)
    allow = "-c", "protocol.file.allow=always"
    clone("checkout", "-q", "--detach", "origin/main")
    clone(*allow, "submodule", "update", "-q", "--init")
    clone("config", "submodule.recurse", "true")
    sub, ran = clone.at / "sub", tmp_path / "ran"
    clone("config", "filter.in.smudge", f"echo in >> {ran}; cat", at=sub)
    clone("config", "hook.in.command", f"echo hook >> {ran}", at=sub)
    clone("config", "hook.in.event", "post-index-change", at=sub)
    its = Path(clone("rev-parse", "--absolute-git-dir", at=sub)) / "info"
    its.mkdir(exist_ok=True)
    (its / "attributes").write_text("* filter=in\n")
    before = state(clone, sub), lies(sub)
    assert "hook" in ran.read_text()
    ran.unlink()
    done = back("work", clone)
    assert not done.left and not ran.exists()
    assert not [*(done.folder / "sub").iterdir()]
    assert (state(clone, sub), lies(sub)) == before
    assert lies(done.folder)["a.py"][1] == b"1\n"


def test_a_file_whose_name_was_left_out(repo: Repo) -> None:
    """The copy says that there was one. Nobody can say which, so whatever the server has under that name stays."""
    for name in ("changed", "gone"):
        repo.commit(f"{name}-{TOKEN}.py", "server\n")
    repo.published()
    folder = repo.branch("work")
    repo.commit(f"changed-{TOKEN}.py", "mine\n", folder)
    repo("rm", "-q", f"gone-{TOKEN}.py", at=folder)
    repo("commit", "-q", "-m", "gone", at=folder)
    repo.commit("fine.py", "fine\n", folder)
    repo.write(f"open-{TOKEN}.py", "open\n", folder)
    copied()
    clone = cloned(repo)
    done = back("work", clone)
    assert [what for _, what, _ in left(done)] == [NAMELESS] * 3
    assert TOKEN not in told(done.left)
    here = lies(done.folder)
    assert here["fine.py"][1] == b"fine\n"
    assert {path for path in here if TOKEN in path} == {
        f"{name}-{TOKEN}.py" for name in ("changed", "gone")
    }
    assert here[f"changed-{TOKEN}.py"][1] == b"server\n"
    assert not state(clone, done.folder)
    # The commit names those that belong to it.
    said = clone("log", "-1", "--format=%B", at=done.folder)
    assert "ITS NAME WAS LEFT OUT" in said
    assert "changed-" in said and "gone-" in said and "open-" not in said


def test_an_old_state_that_is_only_in_the_copy(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    base = repo("rev-parse", "HEAD")
    trees: dict[str, str] = {}
    for name in ("one", "two"):
        repo.commit(f"{name}.py", f"{name}\n")
        repo("update-ref", f"refs/keep/{name}", "HEAD")
        trees[name] = tree(repo)
        repo("reset", "-q", "--hard", base)
    copied()
    repo("update-ref", "-d", "refs/keep/one")
    copied()
    monkeypatch.setattr(copies, "RULE", "another")
    root, _ = copied()
    clone = cloned(repo)
    for name in trees:
        done = back(f"refs/keep/{name}", clone, name)
        assert not done.left and tree(clone, done.folder) == trees[name]
        assert f"What its commits said:\n\nchange {name}.py" in clone(
            "log", "-1", "--format=%B", at=done.folder
        )
    (at,) = root.glob("old/**/*.txt")
    assert "harness copies back work/shop NAME --to FOLDER" in at.read_text()


def test_a_piece_whose_commits_or_files_nobody_could_read(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    repo.write("b.py", "2\n", folder)
    real = copies_pieces.changes

    def lost(at: Path, pairs: Any) -> Any:
        return ((pair, None) for pair, _ in real(at, pairs))

    monkeypatch.setattr(copies_pieces, "changes", lost)
    copied()
    done = back("work", cloned(repo))
    ((path, what, _),) = left(done)
    assert (path, what) == ("", OTHER) and copies.LOST in done.left[0].why
    assert {*lies(done.folder)} == {"app.py", "b.py"}


# --- refused, and nothing is left behind ------------------------------------------------------------------------------------


def nothing(
    clone: Repo, call: Callable[[], Any], match: str, *, objects: bool = False
) -> None:
    """The call is refused, and beside the clone and in it everything is as it was."""

    def there() -> dict[str, Any]:
        found = seen(clone.at.parent)
        return {
            at: one[1:2] + one[3:]
            for at, one in found.items()
            if objects or "/.git/objects" not in at
        }

    before = there()
    with pytest.raises(No, match=match):
        call()
    assert there() == before


def test_where_it_must_not_lie(repo: Repo, tmp_path: Path) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    root, _ = copied()
    clone = cloned(repo)
    beside = clone.at.parent
    (beside / "there").mkdir()
    (beside / "way").symlink_to(clone.at)
    (beside / "to-copy").symlink_to(root / "pieces")
    bare = beside / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    for to, why in {
        "there": "is there already",
        "way": "is there already",
        "clone/new": "would lie in a repository",
        "way/new": "would lie in a repository",
        "clone/.git/new": "would lie in a repository",
        "bare.git/new": "would lie in a repository",
        "to-copy/new": "would lie in the copy",
        str(root / "new"): "would lie in the copy",
        "none/new": "There is no folder",
    }.items():
        nothing(clone, lambda to=to: back("work", clone, to), why, objects=True)


def test_a_name_that_nobody_or_several_have(repo: Repo, t3: T3) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    folder = repo.branch("work")
    repo.commit("b.py", "1\n", folder)
    repo("update-ref", "refs/keep/work", "HEAD", at=folder)
    repo.commit("a.py", "1\n", folder)
    repo("branch", "refs/keep/work", "main")
    repo("reset", "-q", "--soft", "main", at=folder)
    repo("commit", "-q", "-m", "x", at=folder)
    repo("update-ref", "refs/heads/refs/keep/work", "HEAD", at=folder)
    other = Repo(repo.at.parent.parent / "other/shop")
    t3.projects.append(other.at)
    other.commit("a.py", "1\n")
    other("branch", "-M", "work")
    copied()
    clone = cloned(repo)
    nothing(clone, lambda: back("none", clone), "is called none")
    nothing(clone, lambda: back("work", clone, project="nope"), "of a project nope")
    nothing(clone, lambda: back("work", clone), "more of the project's folder")
    twice = lambda: back("refs/keep/work", clone, project="work/shop")  # noqa: E731
    with pytest.raises(No, match="the last part of its line") as said:
        twice()
    texts = [row.split()[-1] for row in str(said.value).splitlines()[1:]]
    assert len(texts) == 2
    done = back(texts[0], clone, project="work/shop")
    assert done.branch == "refs/keep/work"


def test_two_old_states_of_one_name(repo: Repo) -> None:
    """A name that a project moves on keeps many states in one week. Each has its commit."""
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    folder = repo.branch("work")
    commits: list[str] = []
    for n in (1, 2):
        repo.commit("a.py", f"{n}\n", folder)
        commits.append(repo("rev-parse", "HEAD", at=folder))
        repo("update-ref", "refs/keep/snap", "HEAD", at=folder)
        repo("reset", "-q", "--hard", "main", at=folder)
        root, _ = copied()
    clone = cloned(repo)
    for name in ("snap", "refs/keep/snap"):
        with pytest.raises(No, match="the last part of its line") as said:
            back(name, clone)
        for commit in commits:
            assert f"  old state refs/keep/snap  {commit[:12]}\n" in f"{said.value}\n"
    (week,) = (root / "old").rglob("*.txt")
    text = week.read_text()
    assert "NAME can also be the number of its commit" in text
    for n, commit in enumerate(commits, 1):
        assert commit[:12] in text
        done = back(commit[:12], clone, f"to{n}", branch=f"b{n}")
        assert lies(done.folder)["a.py"][1] == f"{n}\n".encode()
        again = back(commit, clone, f"all{n}", branch=f"c{n}")
        assert tree(clone, again.folder) == tree(clone, done.folder)
    # A few signs could be a word, and so are not taken for a commit.
    nothing(clone, lambda: back(commits[0][:6], clone), "is called")


def test_a_branch_that_is_there_and_a_clone_that_does_not_fit(repo: Repo) -> None:
    repo.commit("a.py", "1\n", repo.branch("t3/work"))
    copied()
    clone = cloned(repo)
    for there in ("t3/work", "t3", "t3/work/more", "T3/Work"):
        clone("update-ref", f"refs/heads/{there}", "origin/main")
        nothing(clone, lambda: back("t3/work", clone), "has a branch")
        clone("update-ref", "-d", f"refs/heads/{there}")
    for name in ("a..b", "-x", "@{-1}"):
        nothing(clone, lambda name=name: back("t3/work", clone, branch=name), "no name")
    empty = Repo(repo.at.parent / "empty")
    nothing(empty, lambda: back("t3/work", empty), repo("rev-parse", "main"))
    none = repo.at.parent / "none"
    nothing(clone, lambda: back("t3/work", clone, repo=none), "is no repository")
    # On the machine itself the project's own folder is the clone.
    at = clone.at.parent / "home"
    done = copies_back.back(paths.resolve(), "shop", "t3/work", at, branch="again")
    assert repo("rev-parse", "again") == done.commit


def test_a_branch_that_only_a_folder_has(repo: Repo) -> None:
    """Of a branch without a commit there is no name yet, and still somebody works on it."""
    repo.commit("a.py", "1\n", repo.branch("t3/work"))
    copied()
    clone = cloned(repo)
    other = clone.at.parent / "other"
    clone("worktree", "add", "-q", "--orphan", "-b", "t3/work", str(other))
    before = (clone.at / ".git/worktrees/other/HEAD").read_bytes()
    nothing(clone, lambda: back("t3/work", clone), "has a branch t3/work")
    nothing(clone, lambda: back("t3/work", clone, branch="T3/Work/x"), "has a branch")
    assert (clone.at / ".git/worktrees/other/HEAD").read_bytes() == before
    assert back("t3/work", clone, branch="free").branch == "free"


def test_two_that_begin_the_same_branch_at_once(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other one began it after this one had looked."""
    repo("remote", "remove", "origin")
    folder = repo.at.parent / "new"
    repo("worktree", "add", "-q", "--orphan", "-b", "empty", str(folder))
    repo.write("a.py", "1\n", folder)
    repo.commit("b.py", "1\n", repo.branch("work"))
    _, its = copied()
    (empty,) = [name for name in the(its) if name.endswith("/new")]
    clone = cloned(repo)
    real = copies_back._Made._folder  # pyright: ignore[reportPrivateUsage]
    for name, piece in (("one", empty), ("two", "work")):

        def begins(made: Any, name: str = name) -> None:
            add = ("worktree", "add", "-q", "--orphan", "-b", made.branch)
            clone(*add, str(clone.at.parent / name))
            real(made)

        monkeypatch.setattr(copies_back._Made, "_folder", begins)  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(No, match="has a branch"):
            back(piece, clone, f"to-{name}")
        assert not (clone.at.parent / f"to-{name}").exists()
        assert (clone.at.parent / name).is_dir()
        assert not clone("for-each-ref", "refs/heads/work", "refs/heads/back")


def broken(root: Path, at: str, old: str, new: str) -> Callable[[], None]:
    file = root / at
    before = file.read_bytes()
    assert old.encode() in before
    file.write_bytes(before.replace(old.encode(), new.encode(), 1))
    return lambda: (file.write_bytes(before), None)[1]


def test_a_copy_that_somebody_changed(repo: Repo) -> None:
    folder = repo.branch("work")
    oid = repo.commit("sub/a.py", "1\n", folder) and repo("hash-object", "sub/a.py", at=folder)  # fmt: skip
    repo.write("open.py", "2\n", folder)
    root, its = copied()
    at = f"{the(its)['work']['text']}.files"
    clone = cloned(repo)
    call = lambda: back("work", clone)  # noqa: E731
    for old, new, why in (
        ("sub/a.py", "../a.py", "names a path"),
        ("sub/a.py", "sub/.GIT/a.py", "names a path"),
        ("sub/a.py", "/a.py", "names a path"),
        ("sub/a.py", '"sub/a\\000.py"', "names a path"),
        ("open.py", "../open.py", "names a path"),
        ("sub/a.py", "sub/b.py", "does not give the files that Git had"),
        (f"100644\t{oid}", f"100755\t{oid}", "does not give the files that Git had"),
        ("100644", "100600", "nothing sensible"),
        (oid, "../../../../state", "nothing sensible"),
        ("\tin\t", "\tyes\t", "nothing sensible"),
        ("form\t1", "form\t2", "another version of the harness"),
        ("form\t1", "open\tnew\nform\t1", "is no table of a copy"),
        ("committed", "elsewhere", "does not know: elsewhere"),
        ("base\t", "base\tx", "no number of Git"),
    ):
        again = broken(root, at, old, new)
        nothing(clone, call, why, objects=True)
        again()
    file = f"files/{oid[:2]}/{oid}.txt"
    again = broken(root, file, "1", "2")
    nothing(clone, call, "is damaged", objects=True)
    again()
    (root / file).rename(root / "away")
    nothing(clone, call, "lacks a file", objects=True)
    (root / file).symlink_to(root / "away")
    nothing(clone, call, "lacks a file", objects=True)
    (root / file).unlink()
    (root / "away").rename(root / file)
    # Without the state and the texts it comes back all the same.
    (root / "state.json").unlink()
    (root / f"{the(its)['work']['text']}.txt").unlink()
    done = back("work", clone)
    assert not done.left and lies(done.folder) == lies(folder)
    assert "What its commits said" not in clone("log", "-1", "--format=%B", "work")


def test_a_table_that_lost_its_end_gives_what_is_left_of_it(repo: Repo) -> None:
    folder = repo.branch("work")
    for n in range(3):
        repo.commit(f"{n}.py", f"{n}\n", folder)
    repo.write("open.py", "open\n", folder)
    root, its = copied()
    at = root / f"{the(its)['work']['text']}.files"
    raw = at.read_bytes()
    clone = cloned(repo)
    # The open files stand first, then those of its commits.
    for n, (end, there) in enumerate(
        (
            (raw.index(b"\n\n") + 1, set[str]()),
            (raw.index(b"\n\n") + 2, set[str]()),
            (raw.index(b"open.py\n") + 8, {"open.py"}),
            (raw.index(b"\t0.py\n") + 6, {"open.py", "0.py"}),
            (len(raw) - 1, {"open.py", "0.py", "1.py"}),
        )
    ):
        at.write_bytes(raw[:end])
        done = back("work", clone, f"back{n}", branch=f"b{n}")
        assert left(done) == [("", OTHER, "")], n
        assert done.left[0].why == copies_text.CUT_OFF
        assert {*lies(done.folder)} == {"app.py"} | there, n
        assert "NOT AS IT WAS" in copies_back.summary(done)
        # The table is no file, so only files count that are named.
        told = copies_back.summary(done).splitlines()[0]
        assert told.startswith("NOT EVERYTHING IS BACK. All else is back, in "), n
    for end in (raw.index(b"\nfiles\t") + 1, raw.index(b"base\t") + 7, 9, 0):
        at.write_bytes(raw[:end])
        nothing(clone, lambda: back("work", clone), "is called work", objects=True)
        with pytest.raises(No, match="1 table could not be read:\n.*/work-"):
            back("work", clone)


def test_a_common_line_without_its_end(repo: Repo) -> None:
    folder = repo.branch("shared")
    for n in range(2):
        repo.commit(f"line{n}.py", "1\n", folder)
    for n in range(5):
        repo.commit(f"w{n}.py", "1\n", repo.branch(f"w{n}", "shared"))
    root, _ = copied()
    (at,) = root.glob("lines/**/*.files")
    raw = at.read_bytes()
    clone = cloned(repo)
    at.write_bytes(raw[: raw.rindex(b"committed\t")])
    done = back("w4", clone)
    assert [one.why for one in done.left] == [copies_text.CUT_OFF]
    assert lies(done.folder).keys() == {"app.py", "line0.py", "w4.py"}
    at.write_bytes(raw[: raw.index(b"files\t")])
    nothing(clone, lambda: back("w4", clone, "x", branch="x"), "has lost its end")


@pytest.mark.parametrize("how", ["cut", "empty", "closed", "folder", "form"])
def test_a_broken_table_keeps_no_other_piece_back(repo: Repo, how: str) -> None:
    repo.write(".harness.toml", '[copies]\nold = ["refs/keep"]\n')
    base = repo("rev-parse", "HEAD")
    for name in ("one", "two"):
        repo.commit(f"{name}.py", f"{name}\n")
        repo("update-ref", f"refs/keep/{name}", "HEAD")
        repo("reset", "-q", "--hard", base)
    for name in ("work", "other"):
        repo.commit("a.py", f"{name}\n", repo.branch(name))
    root, its = copied()
    at = root / f"{the(its)['other']['text']}.files"
    raw = at.read_bytes()
    clone = cloned(repo)
    if how == "folder":
        at.unlink()
        at.mkdir()
    elif how == "closed":
        at.chmod(0)
    else:
        new = {"cut": raw[:40], "empty": b"", "form": b"form\t2\n" + raw[7:]}
        at.write_bytes(new[how])
    try:
        done = back("work", clone)
        assert not done.left and lies(done.folder)["a.py"] == (False, b"work\n")
        (said,) = done.remarks
        assert (
            said.startswith("1 table of the copy could not be read")
            and "other-" in said
        )
        nothing(clone, lambda: back("other", clone, "x"), "1 table could not be read")
    finally:
        at.chmod(0o700)
    # Of a week the others are still there.
    (week,) = root.glob("old/**/*.files")
    raw = week.read_bytes()
    second = raw.index(b"form\t", 9)
    first, last = re.findall(rb"name\trefs/keep/(\w+)", raw)
    week.write_bytes(raw[: raw.index(b"commit\t", second)])
    done = back(f"refs/keep/{first.decode()}", clone, "old")
    assert not done.left and f"{first.decode()}.py" in lies(done.folder)
    more = "1 table" if how == "closed" else "2 tables"
    assert f"{more} of the copy could not be read" in done.remarks[0]
    nothing(
        clone, lambda: back(f"refs/keep/{last.decode()}", clone, "y"), f"{more} could"
    )


def test_a_table_that_is_only_a_link(repo: Repo, tmp_path: Path) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    root, its = copied()
    (piece,) = the(its).values()
    at = root / f"{piece['text']}.files"
    (at.parent / "link.files").symlink_to(at)
    os.mkfifo(at.parent / "pipe.files")
    clone = cloned(repo)
    done = back("work", clone)
    assert not done.left
    assert "2 tables of the copy could not be read" in done.remarks[0]


@pytest.mark.skipif(sys.platform == "darwin", reason="this disk takes only text")
@pytest.mark.parametrize("helps", [True, False])
def test_a_folder_whose_name_is_no_text_goes_away_too(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, helps: bool
) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    copied()
    clone = cloned(repo)
    name, other = os.fsdecode(b"t\xff "), os.fsdecode(b"o\xff ")
    assert back("work", clone, name, branch="fine").folder.name == name
    before = seen(clone.at / ".git/worktrees").keys()
    real = move_there.run_git

    def git(at: Path, *args: str, **more: Any) -> str:
        if "status" in args:
            raise No("the disk is full")
        # Git does not always take away what it has made.
        return real(at, *args, **more) if helps or "remove" not in args else ""

    monkeypatch.setattr(copies_back, "run_git", git)
    with pytest.raises(No, match="disk is full"):
        back("work", clone, other)
    assert not os.path.lexists(clone.at.parent / other)
    assert (clone.at.parent / name).is_dir()
    assert seen(clone.at / ".git/worktrees").keys() == before


def test_an_open_file_below_a_link(repo: Repo, tmp_path: Path) -> None:
    folder = repo.branch("work")
    (tmp_path / "out").mkdir()
    (folder / "way").symlink_to(tmp_path / "out")
    repo("add", "way", at=folder)
    repo("commit", "-q", "-m", "way", at=folder)
    repo.write("other/a.py", "1\n", folder)
    root, its = copied()
    clone = cloned(repo)
    again = broken(root, f"{the(its)['work']['text']}.files", "other/a.py", "way/a.py")
    nothing(clone, lambda: back("work", clone), "below a link")
    assert not [*(tmp_path / "out").iterdir()]
    again()
    # A folder that took the place of a link is no such thing.
    (folder / "way").unlink()
    repo.write("way/a.py", "1\n", folder)
    copied()
    # What lies there under the same name belongs to somebody else.
    (tmp_path / "out/a.py").write_text("theirs\n")
    done = back("work", clone)
    assert not done.left and lies(done.folder) == lies(folder)
    assert (tmp_path / "out/a.py").read_text() == "theirs\n"


@pytest.mark.parametrize("step", ["commit-tree", "worktree", "read-tree", "status", "update-ref", "symbolic-ref"])  # fmt: skip
@pytest.mark.parametrize("how", ["fails", "signal"])
def test_whatever_happens_in_the_middle_nothing_stays(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, step: str, how: str
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    repo.write("b.py", "2\n", folder)
    copied()
    clone = cloned(repo)
    # The entry of somebody else, whose folder is not here at the moment.
    other = clone.at.parent / "other"
    clone("worktree", "add", "-q", "--detach", str(other), "origin/main")
    other.rename(clone.at.parent / "moved")
    real = move_there.run_git
    armed = True

    def git(at: Path, *args: str, **more: Any) -> str:
        nonlocal armed
        now = armed and step in args and (step != "read-tree" or "-u" in args)
        now = now and "list" not in args
        armed = armed and not now
        if now and how == "fails":
            raise No("the disk is full")
        said = real(at, *args, **more)
        if now:
            os.kill(os.getpid(), 15)
        return said

    monkeypatch.setattr(copies_back, "run_git", git)
    before = {at: one[1:2] + one[3:] for at, one in seen(clone.at.parent).items() if "/objects" not in at}  # fmt: skip
    if how == "signal" and step == "symbolic-ref":
        # There is nothing left to be done.
        assert not back("work", clone).left
        return
    with pytest.raises(No if how == "fails" else KeyboardInterrupt):
        back("work", clone)
    after = {at: one[1:2] + one[3:] for at, one in seen(clone.at.parent).items() if "/objects" not in at}  # fmt: skip
    assert after == before
    monkeypatch.undo()


# --- whatever the clone is like ---------------------------------------------------------------------------------------------


def test_settings_of_the_clone_change_nothing(repo: Repo, tmp_path: Path) -> None:
    repo.commit(".gitattributes", "*.py text eol=crlf\n*.dat filter=no\n")
    repo.published()
    folder = repo.branch("work")
    repo.commit("a.py", "1\n2\n", folder)
    repo.commit("both.sql", "-- 1\r\n-- 2\r\n", folder)
    repo.write("open.py", "1\n2\n", folder)
    copied()
    clone = cloned(repo)
    clone("config", "core.autocrlf", "input")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("post-checkout", "reference-transaction", "post-index-change"):
        (hooks / name).write_text(f"#!/bin/sh\necho {name} >> {tmp_path}/ran\n")
        (hooks / name).chmod(0o755)
    clone("config", "core.hooksPath", str(hooks))
    clone("config", "extensions.worktreeConfig", "true")
    clone("config", "core.sparseCheckout", "true")
    (clone.at / ".git/info").mkdir(exist_ok=True)
    (clone.at / ".git/info/sparse-checkout").write_text("/none\n")
    # So are the files of the copy called, and Git would take this for them too.
    (clone.at / ".git/info/attributes").write_text("*.txt text\n")
    done = back("work", clone)
    assert not done.left and not (tmp_path / "ran").exists()
    here = lies(done.folder)
    # Git writes a file of a commit as the project wants it. An open file is written as it was.
    assert here["a.py"][1] == b"1\r\n2\r\n" and here["open.py"][1] == b"1\n2\n"
    assert here["both.sql"][1] == b"-- 1\r\n-- 2\r\n"
    assert tree(clone, done.folder) == tree(repo, folder)


def test_no_program_of_the_clone_has_a_hand_in_what_comes_back(
    repo: Repo, tmp_path: Path
) -> None:
    """A filter can put anything in the place of a file and take it away again when Git compares."""
    repo.commit(
        ".gitattributes",
        "*.py filter=own\n*.md filter=lfs\n*.sql filter=sql\n*.js filter=js\n",
    )
    repo.published()
    folder = repo.branch("work")
    for name in ("a.py", "b.md", "c.sql", "d.js", "e.py"):
        repo.commit(name, "-- line1\n", folder)
    # An open file lies there as it lay, and so does one that no filter writes.
    repo.write("e.py", "-- line1, changed\n", folder)
    repo.write("open.py", "-- line1\n", folder)
    copied()
    clone = cloned(repo)
    ran = tmp_path / "ran"
    for name in ("own", "lfs"):
        for way, old, new in (
            ("smudge", "line1", "OTHER"),
            ("clean", "OTHER", "line1"),
        ):
            tell = f"echo {name}-{way} >> {ran}; sed s/{old}/{new}/"
            clone("config", f"filter.{name}.{way}", tell)
        clone("config", f"filter.{name}.required", "true")
    for event in ("post-checkout", "reference-transaction", "post-index-change"):
        clone("config", f"hook.a=b{event}.command", f"echo {event} >> {ran}")
        clone("config", f"hook.a=b{event}.event", event)
    clone("config", "filter.js.clean", f"echo js >> {ran}; cat")
    # These count only in a folder beside the clone.
    more = tmp_path / "more"
    more.write_text(
        f'[filter "sql"]\nsmudge = "echo sql >> {ran}; cat"\n'
        f'[hook "more"]\nevent = post-index-change\nevent = reference-transaction\n'
        f'event = post-checkout\ncommand = "echo more >> {ran}"\n'
    )
    clone("config", "includeIf.gitdir:**/worktrees/**.path", str(more))
    done = back("work", clone)
    assert not ran.exists() and not done.left
    assert lies(done.folder) == lies(folder)
    (said,) = done.remarks
    assert said.startswith("4 files go through a program of this clone (lfs, own, sql)")
    # Whoever wants the program lets Git write the file again.
    (done.folder / "a.py").unlink()
    clone("checkout", "--", "a.py", at=done.folder)
    assert lies(done.folder)["a.py"][1] == b"-- OTHER\n"


@pytest.mark.parametrize("bare", [True, False])
def test_no_hook_that_counts_only_in_the_new_folder_sees_a_piece_without_a_commit(
    tmp_path: Path, t3: T3, bare: bool
) -> None:
    repo = Repo(tmp_path / "home/work/fresh")
    t3.projects.append(repo.at)
    repo.write("a.py", "1\n")
    _, its = copied()
    (name,) = the(its, "~/work/fresh")
    clone = Repo(tmp_path / "home/work/empty")
    if not bare:
        clone.commit("b.py", "1\n")
    ran, more = tmp_path / "ran", tmp_path / "more"
    more.write_text(
        f'[hook "more"]\nevent = reference-transaction\nevent = post-checkout\n'
        f'event = post-index-change\ncommand = "echo more >> {ran}"\n'
    )
    clone("config", "includeIf.gitdir:**/worktrees/**.path", str(more))
    done = back(name, clone, project="fresh", branch="again")
    assert not ran.exists() and not done.left and not done.commit
    assert lies(done.folder) == lies(repo.at)
    assert state(clone, done.folder) == ["? a.py"]
    assert clone("symbolic-ref", "HEAD", at=done.folder) == "refs/heads/again"
    assert not clone("for-each-ref", "refs/heads/again")
    # It is the hook of whoever goes on there.
    clone("commit", "-q", "--allow-empty", "-m", "x", at=done.folder)
    assert ran.exists()


def test_line_ends_are_those_of_the_commit(repo: Repo) -> None:
    """What somebody has set for his own checkouts makes no difference here. What the project wants does, and it is said."""
    rules = "*.bat text eol=crlf\n*.sql working-tree-encoding=UTF-16LE\n"
    repo.commit(".gitattributes", rules)
    repo.published()
    folder = repo.branch("work")
    for name in ("a.py", "b.bat", '"q\n\xe4.bat'):
        repo.commit(name, "1\n2\n", folder)
    repo.write("c.sql", "--1\n".encode("utf-16-le"), folder)
    repo("add", "c.sql", at=folder)
    repo("commit", "-q", "-m", "x", at=folder)
    # Whoever changes the rules has not yet written all files anew.
    repo.write(".gitattributes", rules.partition("\n")[2], folder)
    repo.write("open.py", "1\n2\n", folder)
    copied()
    clone = cloned(repo)
    clone("config", "core.autocrlf", "true")
    clone("config", "core.eol", "crlf")
    done = back("work", clone)
    here = lies(done.folder)
    assert here["a.py"][1] == here["open.py"][1] == b"1\n2\n"
    assert here["b.bat"][1] == b"1\r\n2\r\n"
    assert here['"q\n\xe4.bat'][1] == b"1\r\n2\r\n"
    assert here["c.sql"][1] == "--1\n".encode("utf-16-le")
    assert not done.left
    (said,) = done.remarks
    assert said.startswith("3 files have other line ends or another encoding")


def _no_change(_at: Path, _mode: int) -> None:
    pass


def _refused(_at: Path, _mode: int) -> None:
    raise PermissionError("no such marks here")


@pytest.mark.parametrize("disk", [None, _no_change, _refused])
def test_a_disk_that_does_not_know_what_can_be_run(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, disk: Any
) -> None:
    """A disk of Windows has no such mark. To name every file for it would hide what matters."""
    # Git writes one of them with other line ends, and that says nothing about the mark.
    repo.commit(".gitattributes", "*.bat text eol=crlf\n")
    repo.published()
    folder = repo.branch("work")
    for name in ("run.sh", "run.bat", "open.sh", "a.py"):
        repo.write(name, "1\n", folder)
        (folder / name).chmod(0o755)
    repo("add", "run.sh", "run.bat", at=folder)
    repo("commit", "-q", "-m", "x", at=folder)
    copied()
    clone = cloned(repo)
    clone("config", "core.fileMode", "false")
    real = copies_back._Made._open  # pyright: ignore[reportPrivateUsage]

    def lost(made: Any, copy: Any, plan: Any) -> None:
        real(made, copy, plan)
        for name in ("run.sh", "run.bat", "open.sh"):
            (made.folder / name).chmod(0o644)
        if disk:
            monkeypatch.setattr(Path, "chmod", disk)

    monkeypatch.setattr(copies_back._Made, "_open", lost)  # pyright: ignore[reportPrivateUsage]
    done = back("work", clone)
    if not disk:
        names = ("open.sh", "run.bat", "run.sh")
        assert left(done) == [(name, OTHER, "") for name in names]
        assert not done.remarks and (done.folder / ".git").stat().st_mode & 0o111 == 0
        return
    assert not done.left
    ends, bits = done.remarks
    assert ends.startswith("1 file has other line ends or another encoding")
    assert bits.startswith("This disk does not know which files can be run. 3 files")


def test_what_lies_there_in_the_end_is_compared_with_the_copy(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever goes wrong on the way, it does not count as back."""
    folder = repo.branch("work")
    repo.commit(".gitattributes", "open.py text\n", folder)
    for name in ("a.py", "b.py", "c.py", "d.py"):
        repo.commit(name, "1\n", folder)
    repo.commit("c.py", "", folder)
    for name in ("b.py", "open.py", "late.py"):
        repo.write(name, "2\n", folder)
    (folder / "d.py").unlink()
    (folder / "to.py").symlink_to("a.py")
    copied()
    clone = cloned(repo)
    # Then `git status` sees nothing of all this.
    clone("config", "core.ignoreStat", "true")
    real = copies_back._Made._open  # pyright: ignore[reportPrivateUsage]

    def other(made: Any, copy: Any, plan: Any) -> None:
        real(made, copy, plan)
        repo.write("a.py", "3\n", made.folder)
        repo.write("open.py", "2\r\n", made.folder)
        repo.write("d.py", "1\n", made.folder)
        repo.write("odd.py", "1\n", made.folder)
        (made.folder / "late.py").unlink()
        (made.folder / "app.py").unlink()
        # Read as a file, a pipe is as empty as this one was.
        (made.folder / "c.py").unlink()
        os.mkfifo(made.folder / "c.py")
        (made.folder / "b.py").chmod(0o755)
        (made.folder / "to.py").unlink()
        repo.write("to.py", "a.py", made.folder)

    monkeypatch.setattr(copies_back._Made, "_open", other)  # pyright: ignore[reportPrivateUsage]
    done = back("work", clone)
    names = "a.py app.py b.py c.py d.py late.py odd.py open.py to.py".split()
    assert left(done) == [(name, OTHER, "") for name in names]


def test_a_clone_without_a_checkout_and_one_of_its_folders(repo: Repo) -> None:
    folder = repo.branch("work")
    repo.commit("d/a.py", "1\n", folder)
    copied()
    clone = cloned(repo)
    clone("config", "core.bare", "true")
    assert lies(back("work", clone).folder) == lies(folder)
    clone("config", "core.bare", "false")
    inside = clone.at.parent / "back" / "d"
    done = back("work", clone, "second", repo=inside, branch="b")
    assert lies(done.folder) == lies(folder)


def test_two_files_that_this_disk_takes_for_one(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = repo.branch("work")
    repo.commit("a.py", "1\n", folder)
    copied()
    clone = cloned(repo)
    real = move_there.run_git

    def git(at: Path, *args: str, **more: Any) -> str:
        said = real(at, *args, **more)
        if "-u" in args:
            (at / "a.py").write_text("of the other one\n")
        return said

    monkeypatch.setattr(copies_back, "run_git", git)
    done = back("work", clone)
    assert left(done) == [("a.py", OTHER, "")]


def test_the_number_of_processes_does_not_grow(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = cloned(repo)
    real = move_there.run_git
    asked = 0

    def count(at: Path, *args: str, **more: Any) -> str:
        nonlocal asked
        asked += 1
        return real(at, *args, **more)

    monkeypatch.setattr(copies_back, "run_git", count)
    numbers: list[int] = []
    for n in (1, 300):
        folder = repo.branch(f"n{n}")
        for m in range(n):
            repo.write(f"d{m % 7}/{m}.py", f"{m}\n", folder)
        repo("add", "-A", at=folder)
        repo("commit", "-q", "-m", "x", at=folder)
        for m in range(n):
            repo.write(f"o{m % 7}/{m}.py", f"{m}\n", folder)
        copied()
        asked = 0
        done = back(f"n{n}", clone, f"back{n}")
        numbers.append(asked)
        assert not done.left and lies(done.folder) == lies(folder)
    assert numbers[0] == numbers[1] < 30


def test_the_command_that_a_text_gives(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = repo.branch("it's;new")
    repo.commit("a.py", "1\n", folder)
    root, its = copied()
    (piece,) = the(its).values()
    text = (root / f"{piece['text']}.txt").read_text()
    (row,) = [row for row in text.splitlines() if row.startswith("Back ")]
    words = shlex.split(row.removeprefix("Back"))
    assert words[:3] == ["harness", "copies", "back"] and words[-1] == "FOLDER"
    clone = cloned(repo)
    to = clone.at.parent / "to"
    assert run([*words[2:-1], str(to), "--repo", str(clone.at)]) == 0
    said = capsys.readouterr().out
    assert said == f"Everything is back, in {to}, on the branch it's;new.\n"
    assert run([*words[2:-1], str(to), "--repo", str(clone.at)]) == 1
    error = capsys.readouterr().err
    assert "is there already" in error and error.endswith("Nothing was changed.\n")
    more = ["--branch", "other", "--repo", str(clone.at), "--json"]
    assert run([*words[2:-1], f"{to}2", *more]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said == {
        "folder": f"{to}2",
        "branch": "other",
        "commit": clone("rev-parse", "other"),
        "left": [],
        "remarks": [],
    }


def test_a_folder_that_does_not_go_away_is_named(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit("a.py", "1\n", repo.branch("work"))
    copied()
    clone = cloned(repo)
    real = move_there.run_git

    def git(at: Path, *args: str, **more: Any) -> str:
        if "read-tree" in args and "-u" in args:
            raise No("the disk is full.")
        return "" if "remove" in args else real(at, *args, **more)

    monkeypatch.setattr(copies_back, "run_git", git)

    def kept(_: Path, *, ignore_errors: bool = False) -> None:
        """It says nothing, as with a file that nobody may delete."""

    monkeypatch.setattr(copies_back, "shutil", SimpleNamespace(rmtree=kept))
    to = clone.at.parent / "to"
    argv = ["back", "shop", "work", "--repo", str(clone.at), "--to", str(to)]
    assert run(argv) == 1
    said = capsys.readouterr().err
    assert said == f"the disk is full. {to} could not be taken away.\n"
