"""Git can lose a commit that several fetches bring at once (docs/git-packs.md). All of it with the real Git."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from harness_core import git_packs, land
from harness_core.errors import HarnessError

REAL = shutil.which("git") or "git"
ROOT = Path(__file__).parents[1]
PAGE = (ROOT / "docs/git-packs.md").read_text()
GONE = "12345678" * 5


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A person with Git settings of their own, and none of the machine's."""
    folder = tmp_path / "home"
    folder.mkdir()
    for name in [one for one in os.environ if one.startswith(("GIT_", "XDG_", "T3"))]:
        monkeypatch.delenv(name)
    for name, value in {
        "HOME": str(folder),
        "GIT_CONFIG_NOSYSTEM": "1",
        "HARNESS_COLOPHON_BIN": "/nonexistent/x",
        **{f"GIT_{a}_NAME": "x" for a in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{a}_EMAIL": "x@example.invalid" for a in ("AUTHOR", "COMMITTER")},
    }.items():
        monkeypatch.setenv(name, value)
    return folder


def git(repo: Path, *args: str, ok: bool = True) -> str:
    done = subprocess.run(
        [REAL, "-C", str(repo), *args], capture_output=True, text=True
    )
    assert not ok or not done.returncode, done.stderr
    return done.stdout.strip() if ok else done.stderr


def commit(repo: Path, name: str) -> str:
    for n in range(6):
        (repo / f"f{n}").write_text(f"{name} {n}\n" * 50)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


def packs(repo: Path) -> set[Path]:
    return {*(repo / ".git/objects/pack").glob("pack-*")}


@pytest.fixture
def two(tmp_path: Path) -> tuple[Path, Path]:
    """A repository, and one that fetches from it. Each fetch leaves a pack of its own."""
    source, shop = tmp_path / "source", tmp_path / "work/shop"
    for repo in (source, shop):
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
    commit(source, "one")
    git(shop, "config", "fetch.unpackLimit", "1")
    git(shop, "config", "maintenance.auto", "false")
    git(shop, "remote", "add", "origin", str(source))
    git(shop, "fetch", "-q")
    git(shop, "switch", "-q", "main")
    return source, shop


def objects(repo: Path) -> set[Path]:
    return {x for x in (repo / ".git/objects").rglob("*") if x.is_file()}


def run(command: str, code: int = 0, **words: object) -> str:
    """A command as it is printed, with the words in capitals filled in, from a folder that is none of these."""
    for word, value in words.items():
        command = command.replace(word, str(value))
    done = subprocess.run(
        ["sh", "-c", command], cwd="/", capture_output=True, text=True
    )
    assert done.returncode == code, done.stderr
    return done.stdout + done.stderr


def page(start: str) -> str:
    """The one command of the page that begins like this."""
    (found,) = re.findall(rf"[`\n](git -C FOLDER {re.escape(start)}[^`\n]*)", PAGE)
    return found


# --- what Git does --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["maintenance run --auto --quiet", "gc -q"])
@pytest.mark.parametrize("protected", [False, True])
def test_the_setting_keeps_a_commit_that_is_fetched_again_while_git_packs(
    two: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    protected: bool,
) -> None:
    """The exact moment, and no luck: the mark of the second fetch comes after Git has listed the packs.

    If this fails without the setting (`protected` is False), Git has mended it. Then the setting can go.
    """
    source, shop = two
    for name in ("two", "three"):
        commit(source, name)
        git(shop, "fetch", "-q")
    before = packs(shop)
    new = commit(source, "four")
    git(shop, "fetch", "-q")
    (mark,) = (
        x.with_suffix(".keep") for x in packs(shop) - before if x.suffix == ".pack"
    )
    if protected:
        run(git_packs.SET)
    wrap = tmp_path / "exec"
    wrap.mkdir()
    for file in Path(git(shop, "--exec-path")).iterdir():
        if file.name != "git":
            (wrap / file.name).symlink_to(file)
    (wrap / "git").write_text(
        f'#!/bin/sh\ncase "$1" in pack-objects) : > "{mark}";; esac\nexec "{REAL}" "$@"\n'
    )
    (wrap / "git").chmod(0o755)
    with monkeypatch.context() as during:
        during.setenv("GIT_EXEC_PATH", str(wrap))
        git(shop, "config", "maintenance.autoDetach", "false")
        git(shop, *command.split())
    assert mark.exists() is False
    assert (git_packs.lost(shop) is None) is protected
    listed = git(shop, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    assert (new in listed) is protected


# --- the setting ----------------------------------------------------------------------------------------------------------


# --- a name whose commit is missing ---------------------------------------------------------------------------------------


def files(folder: Path) -> dict[str, str]:
    every = (x for x in folder.rglob("*") if x.is_file() and ".git" not in x.parts)
    return {x.name: x.read_text() for x in every if x.name != ".git"}


def refused(repo: Path) -> bool:
    source = git(repo, "remote", "get-url", "origin")
    return "bad object" in git(repo, "fetch", source, "main:refs/heads/x", ok=False)


@pytest.mark.parametrize("nobody_has_it", [True])
@pytest.mark.parametrize("detached", [False])
@pytest.mark.parametrize("where", ["main", "linked", "gone", "nowhere"])
def test_the_way_back_loses_nothing(
    two: tuple[Path, Path],
    tmp_path: Path,
    where: str,
    detached: bool,
    nobody_has_it: bool,
) -> None:
    """The lost commit has changed, added and deleted a file, and somebody has gone on working since then."""
    _, shop = two
    folder = shop if where in ("main", "nowhere") else tmp_path / "other"
    if folder == shop:
        git(shop, "switch", "-qc", "mine")
    else:
        git(shop, "worktree", "add", "-q", "-b", "mine", str(folder))
    if detached:
        git(folder, "switch", "-q", "--detach")
    git(folder, "commit", "-q", "--allow-empty", "-m", "own")
    old, before = git(folder, "rev-parse", "HEAD"), objects(shop)
    (folder / "f0").write_text("changed")
    (folder / "f1").unlink()
    (folder / "new").write_text("new")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "lost")
    new = git(folder, "rev-parse", "HEAD")
    if not detached:
        # Where the folder stood before is not where the branch stood.
        git(folder, "switch", "-q", "--detach", "main")
        git(folder, "switch", "-q", "mine")
    git(tmp_path, "clone", "-q", "--mirror", str(shop), "safe")
    git(tmp_path / "safe", "fetch", "-q", str(shop), f"+{new}:refs/heads/safe")
    if where == "nowhere":
        git(shop, "switch", "-q", "main")
        if detached:
            git(shop, "update-ref", "refs/agents/one", new)
    for file in objects(shop) - before:
        file.unlink()
    (folder / "f2").write_text("not committed")
    (folder / "f3").unlink()
    (folder / "untracked").write_text("untracked")
    had = files(folder)
    if where == "gone":
        shutil.rmtree(folder)

    name = "refs/heads/mine"
    if detached:
        name = "refs/agents/one" if where == "nowhere" else f"HEAD of {folder}"
    gone = git_packs.lost(shop)
    assert refused(shop) and gone and gone.names == ((new, name),)
    if not nobody_has_it:
        run(gone.way.split("`")[1], ADDRESS=tmp_path / "safe")
        assert git(shop, "rev-parse", f"{new}^") == old
    elif where in ("main", "linked"):
        run(page("update-ref HEAD"), FOLDER=folder)
        run(page("read-tree"), FOLDER=folder)
        assert git(folder, "rev-parse", "HEAD") == old
        assert not git(folder, "diff", "--cached", "--name-only")
        status = git(folder, "status", "--short").splitlines()
        assert [x.split() for x in status] == [
            *(["M", "f0"], ["D", "f1"], ["M", "f2"], ["D", "f3"]),
            *(["??", "new"], ["??", "untracked"]),
        ]
    elif detached:
        way = page("worktree" if where == "gone" else "update-ref -d")
        run(way, FOLDER=shop, REF="refs/agents/one", GONE=folder)
    else:
        run(page("update-ref refs"), FOLDER=shop, BRANCH="mine")
        assert git(shop, "rev-parse", "mine") == old
    assert git_packs.lost(shop) is None and not refused(shop)
    if where != "gone":
        assert files(folder) == had
        git(folder, "add", ".")
        git(folder, "commit", "-qm", "again")
        assert files(folder) == had and not git(folder, "status", "--short")


@pytest.mark.parametrize(
    "where", ["packed-refs", "refs/heads/side", "worktrees/other/HEAD", "HEAD"]
)
def test_a_name_with_only_zeros_has_no_commit_that_anybody_could_fetch(
    two: tuple[Path, Path], tmp_path: Path, where: str
) -> None:
    """The name is damaged. That is somebody else's to tell (`damaged_names`), and no commit is missing."""
    _, shop = two
    git(shop, "branch", "side")
    git(shop, "worktree", "add", "-q", "--detach", str(tmp_path / "other"))
    file, stood = shop / ".git" / where, git(shop, "rev-parse", "side")
    if where == "packed-refs":
        git(shop, "pack-refs", "--all")
    text = file.read_text() if where == "packed-refs" else f"{stood}\n"
    file.write_text(text.replace(stood, "0" * 40))
    assert git_packs.lost(shop) is None and refused(shop)
    # Beside it another one can be missing all the same.
    if where != "HEAD":
        (shop / ".git/refs/heads/gone").write_text(GONE + "\n")
        gone = git_packs.lost(shop)
        assert gone and gone.names == ((GONE, "refs/heads/gone"),)


def test_a_name_that_can_hold_a_secret_is_not_shown(two: tuple[Path, Path]) -> None:
    """What is said here goes to other machines too, and stays in the store."""
    _, shop = two
    secret = "fix-ghp_" + "0123456789abcdef" * 2 + "0123"
    for branch, oid in ((secret, GONE), ("side", GONE[::-1])):
        (shop / ".git/refs/heads" / branch).write_text(oid + "\n")
    gone = git_packs.lost(shop)
    assert gone and len(gone.names) == 2
    said = f"{gone} {gone.way}"
    assert "ghp_" not in said and "ghp_" not in str(git_packs.said([shop]))
    # The number says which one it is, and `git for-each-ref` its name.
    assert f"a name that can hold a secret ({GONE[:12]})" in said
    assert "refs/heads/side (" in said


@pytest.mark.parametrize("kind", ["--depth=1", "--filter=blob:none", "--filter=tree:0"])
def test_a_clone_without_everything_has_lost_nothing(
    two: tuple[Path, Path], tmp_path: Path, kind: str
) -> None:
    source, _ = two
    git(source, "config", "uploadpack.allowFilter", "true")
    commit(source, "two")
    git(tmp_path, "clone", "-q", "--no-checkout", kind, f"file://{source}", "part")
    assert git_packs.lost(tmp_path / "part") is None
    commit(source, "three")
    git(tmp_path / "part", "fetch", "-q")
    assert git_packs.lost(tmp_path / "part") is None
    (tmp_path / "part/.git/refs/heads/mine").write_text(commit(source, "four") + "\n")
    gone = git_packs.lost(tmp_path / "part")
    assert gone
    run(gone.way.split("`")[1], ADDRESS=source)
    assert git_packs.lost(tmp_path / "part") is None


def test_an_empty_repository_and_none_at_all(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "new")
    assert git_packs.lost(tmp_path / "new") is None
    assert git_packs.said([tmp_path / "new", tmp_path / "none"]) == []
    with pytest.raises(HarnessError):
        git_packs.lost(tmp_path)


# --- our own fetches ------------------------------------------------------------------------------------------------------


def test_a_landing_fetches_a_submodule_commit_with_a_name_and_keeps_one(
    two: tuple[Path, Path],
) -> None:
    source, shop = two
    names = ("for-each-ref", "--format=%(refname:lstrip=3)", "refs/harness/landing")
    for step in ("two", "three", "four"):
        new = commit(source, step)
        lacking = land.Lacking("libs/shop", new, shop, source)
        assert land._bring(lacking) == ""  # pyright: ignore[reportPrivateUsage]
        assert git(shop, *names) == new
    # Another line keeps its own.
    git(source, "switch", "-qc", "side", "main~2")
    other = commit(source, "side")
    lacking = land.Lacking("libs/shop", other, shop, source)
    assert land._bring(lacking) == ""  # pyright: ignore[reportPrivateUsage]
    assert {*git(shop, *names).split()} == {new, other}
