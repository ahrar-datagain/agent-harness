"""Git can lose a commit that several fetches bring at once (docs/git-packs.md). All of it with the real Git."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import harness_cli
from harness_core import git_packs, land, paths, radar
from harness_core.errors import HarnessError
from harness_core.leak import repository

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


def lose(source: Path, shop: Path, *branches: str) -> list[str]:
    """New branches, fetched, and their pack is gone. Their names stand."""
    new: list[str] = []
    for branch in branches:
        git(source, "switch", "-qc", branch, "main")
        new.append(commit(source, branch))
    before = objects(shop)
    git(shop, "fetch", "-q", "origin")
    for file in objects(shop) - before:
        file.unlink()
    return new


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


@pytest.mark.parametrize("value", [None, "false", "0", "true", "yes", "maybe"])
def test_doctor_and_onboard_say_whether_it_is_set_and_write_nothing(
    home: Path, capsys: pytest.CaptureFixture[str], value: str | None
) -> None:
    file = home / ".gitconfig"
    text = f"[repack]\n\tpackKeptObjects = {value}\n" if value else "[user]\n"
    file.write_text(text)

    def told(*words: str) -> dict[str, str]:
        capsys.readouterr()
        harness_cli.main([*words, "--json"])
        said = json.loads(capsys.readouterr().out)
        assert not [x for x in said["changes"] if git_packs.SETTING in x]
        (found,) = (x for x in said["checks"] if x["code"] == "git.kept_packs")
        return found

    for words in (["doctor"], ["onboard"], ["doctor", "--fix"]):
        found = told(*words)
        assert file.read_text() == text
        assert (found["state"] == "ok") is (value in ("true", "yes"))
        if found["state"] != "ok":
            assert found["next"] == f"Run `{git_packs.SET}`."
            # Somebody's own decision is no step that is left.
            assert found["note"] is (value in ("false", "0"))
    run(git_packs.SET)
    assert told("doctor")["state"] == "ok"


def test_the_pages_say_the_same_command() -> None:
    for name in ("docs/git-packs.md", "README.md", "docs/setup-prompt.txt"):
        assert git_packs.SET in (ROOT / name).read_text()
    # The person sees it first.
    prompt = (ROOT / "docs/setup-prompt.txt").read_text()
    assert f"show me {git_packs.SET}, " in prompt and "run it after my yes" in prompt


# --- a name whose commit is missing ---------------------------------------------------------------------------------------


def files(folder: Path) -> dict[str, str]:
    every = (x for x in folder.rglob("*") if x.is_file() and ".git" not in x.parts)
    return {x.name: x.read_text() for x in every if x.name != ".git"}


def refused(repo: Path) -> bool:
    source = git(repo, "remote", "get-url", "origin")
    return "bad object" in git(repo, "fetch", source, "main:refs/heads/x", ok=False)


@pytest.mark.parametrize("nobody_has_it", [False, True])
@pytest.mark.parametrize("detached", [False, True])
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


@pytest.mark.parametrize("doing", ["", "merge", "cherry-pick", "rebase"])
def test_the_way_back_keeps_what_is_staged_and_what_had_stopped(
    two: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, doing: str
) -> None:
    _, shop = two
    monkeypatch.setenv("GIT_EDITOR", "true")

    def change(message: str, **texts: str) -> None:
        for name, text in texts.items():
            (shop / name).write_text(text)
        git(shop, "commit", "-qam", message)

    git(shop, "switch", "-qc", "side")
    change("side", f5="side")
    git(shop, "switch", "-qc", "mine", "main")
    change("own", f0="own")
    before = objects(shop)
    change("lost", f1="lost", f5="mine")
    lost = objects(shop) - before
    if doing:
        assert "CONFLICT" in run(f"git -C {shop} {doing} side", 1)
    if doing == "rebase":
        # It stands on a commit of its own.
        new = git(shop, "rev-parse", "HEAD")
        lost = {shop / ".git/objects" / new[:2] / new[2:]}
    (shop / "f2").write_text("staged")
    git(shop, "add", "f2")
    (shop / "f1").write_text("later")
    (shop / "f2").write_text("later")
    for file in lost:
        file.unlink()
    had, keep = files(shop), tmp_path / "keep"
    assert git_packs.lost(shop)

    told = run(page("diff-files"), 1, FOLDER=shop, KEEP=keep)
    assert ("unable to read" in told) is (doing != "rebase")
    assert ("f5 is unmerged" in told) is bool(doing)
    assert files(keep) == ({"f1": "lost"} if doing == "rebase" else {}) | {
        "f2": "staged"
    }
    run(page("update-ref HEAD"), FOLDER=shop)
    run(page("read-tree"), FOLDER=shop)
    assert git_packs.lost(shop) is None and files(shop) == had
    if not doing:
        run(page("diff --check"), FOLDER=shop)
        return
    assert "f5:1: leftover conflict marker" in run(page("diff --check"), 2, FOLDER=shop)
    (shop / "f5").write_text("both")
    git(shop, "add", ".")
    git(shop, doing, "--continue")
    assert files(shop) == had | {"f5": "both"} and not git(shop, "status", "--short")
    said = git(shop, "log", "-1", "--format=%s").split()[0]
    assert said == {"merge": "Merge", "cherry-pick": "side", "rebase": "lost"}[doing]
    parents = git(shop, "log", "-1", "--format=%P").split()
    assert len(parents) == (2 if doing == "merge" else 1)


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


def test_only_the_worktree_that_is_meant_is_forgotten(
    two: tuple[Path, Path], tmp_path: Path
) -> None:
    _, shop = two
    gone, away = tmp_path / "gone", tmp_path / "away"
    for folder in (gone, away):
        git(shop, "worktree", "add", "-q", "--detach", str(folder))
    (away / "new").write_text("staged")
    git(away, "add", "new")
    away.rename(tmp_path / "elsewhere")
    shutil.rmtree(gone)
    (shop / ".git/worktrees/gone/HEAD").write_text(GONE + "\n")
    assert refused(shop)
    run(page("worktree"), FOLDER=shop, GONE=gone)
    assert git_packs.lost(shop) is None and not refused(shop)
    (tmp_path / "elsewhere").rename(away)
    assert git(away, "status", "--short") == "A  new"


@pytest.mark.parametrize(
    "state", ["bare", "mirror", "promisor", "parent", "dropped", "stash"]
)
def test_other_states_that_git_refuses(
    two: tuple[Path, Path], tmp_path: Path, state: str
) -> None:
    source, shop = two
    (new,) = lose(source, shop, "side")
    if state == "bare":
        git(tmp_path, "clone", "-q", "--bare", "-b", "main", str(source), "store")
        shop = tmp_path / "store"
        git(shop, "update-ref", "-d", "refs/heads/side")
        git(shop, "gc", "-q", "--prune=now")
        (shop / "HEAD").write_text(new + "\n")
    elif state == "mirror":
        # All names are this remote's, and one is checked out here.
        git(shop, "config", "remote.origin.fetch", "+refs/*:refs/*")
        (shop / ".git/refs/heads/main").write_text(new + "\n")
    elif state == "stash":
        git(shop, "fetch", "-q", "--refetch", "origin")
        for text in ("one", "two"):
            (shop / "f0").write_text(text)
            git(shop, "stash", "-q")
        new = git(shop, "rev-parse", "stash")
        (shop / ".git/objects" / new[:2] / new[2:]).unlink()
    elif state == "promisor":
        # The last value counts.
        git(shop, "config", "remote.origin.promisor", "true")
        git(shop, "config", "--add", "remote.origin.promisor", "false")
    elif state == "parent":
        # The commit after it is here, so Git believes that this one is too.
        after = commit(source, "after")
        for file in (source / ".git/objects").glob("??/*"):
            if new not in file.parent.name + file.name:
                to = shop / ".git/objects" / file.parent.name
                to.mkdir(exist_ok=True)
                shutil.copy(file, to)
        git(shop, "update-ref", "refs/heads/after", after)
    gone = git_packs.lost(shop)
    assert gone and {oid for oid, _ in gone.names} == {new} and refused(shop)
    if state == "dropped":
        run(page("update-ref -d"), FOLDER=shop, REF="refs/remotes/origin/side")
    elif state == "stash":
        run(page("reflog"), FOLDER=shop)
        git(shop, "stash", "pop", "-q")
        assert (shop / "f0").read_text() == "one"
    elif state == "bare":
        assert gone.names[0][1] == f"HEAD of {shop}"
        run(page("symbolic-ref"), FOLDER=shop, BRANCH="main")
        assert git(shop, "rev-parse", "HEAD") == git(shop, "rev-parse", "main")
        assert git_packs.lost(shop) is None
        (shop / "HEAD").write_text(new + "\n")
    if state not in ("dropped", "stash"):
        run(gone.way.split("`")[1], ADDRESS=source)
    assert git_packs.lost(shop) is None and not refused(shop)


@pytest.mark.parametrize(
    "ref", ["refs/remotes/origin/main", "refs/heads/main", "refs/stash", "HEAD"]
)
def test_it_is_told_also_where_the_repository_cannot_be_read_for_it(
    two: tuple[Path, Path], capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    """Ahead and behind can't be counted without these. Then "not read" would be all that anybody hears."""
    _, shop = two
    (shop / ".git" / ref).write_text(GONE + "\n")
    (line,) = git_packs.said([shop])
    name = f"HEAD of {shop}" if ref == "HEAD" else ref
    assert line == (
        f"shop: the commit of {name} ({GONE[:12]}) is missing. Git can refuse to fetch there until it is back."
        f" Get it from any repository that still has it: `git -C {shop} fetch --refetch ADDRESS"
        f" +{GONE}:refs/keep/{GONE[:12]}`. If none has it, see docs/git-packs.md."
    )
    text, data = radar.build_brief(paths.resolve(), shop, quiet_if_clean=True)
    assert line in text.splitlines()
    assert f"MISSING COMMIT {line}" in radar.format_radar_text(data)
    harness_cli.main(["doctor", "--workspace", str(shop), "--json"])
    said = json.loads(capsys.readouterr().out)["checks"]
    (found,) = (x for x in said if x["code"] == "workspace.lost_commits")
    assert f"{found['message']} {found['next']}" == line


def test_several_come_back_with_one_command(
    two: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, shop = two
    asked: list[str] = []
    real = repository.git

    def counted(repo: Path, *args: str, **more: object) -> bytes:
        asked.append(args[0])
        return real(repo, *args, **more)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(git_packs, "git", counted)
    new = lose(source, shop, "a", "b", "c")
    for n in range(300):
        (shop / f".git/refs/heads/n{n}").write_text(new[0] + "\n")
    gone = git_packs.lost(shop)
    assert gone and len(gone.names) == 303 and "and 300 more is missing" in str(gone)
    assert len(asked) == 5
    keep = " ".join(f"+{oid}:refs/keep/{oid[:12]}" for oid in new)
    way = page("fetch --refetch ADDRESS").replace("+COMMIT:refs/keep/NAME", keep)
    assert gone.way.split("`")[1] == way.replace("FOLDER", str(shop))
    run(way, FOLDER=shop, ADDRESS=source)
    asked.clear()
    assert git_packs.lost(shop) is None and asked == ["rev-list"]
    # For more than that the page has it all.
    lose(source, shop, "d", "e", "f", "g")
    gone = git_packs.lost(shop)
    assert gone and gone.way == "docs/git-packs.md has the way back."
    run(page("fetch --refetch origin"), FOLDER=shop)
    assert git_packs.lost(shop) is None
    # Git keeps what a refused fetch has brought. So they can also come one by one.
    for left, oid in zip((1, 0), lose(source, shop, "h", "i"), strict=True):
        name = f"+{oid}:refs/keep/{oid[:12]}"
        git(shop, "fetch", "--refetch", str(source), name, ok=False)
        gone = git_packs.lost(shop)
        assert len(gone.names if gone else ()) == left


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
