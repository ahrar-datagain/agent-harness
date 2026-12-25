"""Whoever has only the copy and a clone from the server gets every piece back as it was, or hears what is not as it was."""

import os
import random
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.copies_repo import SERVER, Repo, change
from tests.test_copies import ADDRESS, T3, copied, seen, table, the
from tests.test_copies import inside as inside
from tests.test_copies import repo as repo
from tests.test_copies import t3 as t3

from harness_cli.copies import run
from harness_core import (
    copies_back,
    copies_text,
    move_there,
    paths,
)
from harness_core.copies_back import (
    ABSENT,
    LAST,
    NOTE,
    NUMBER,
    OLDER,
    OTHER,
    Back,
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


@pytest.mark.parametrize("seed", [*range(6)][:1])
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


@pytest.mark.parametrize("step", ["commit-tree", "read-tree"])  # fmt: skip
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
