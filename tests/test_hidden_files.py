"""Git can be told not to look at a file. Its changes are open work all the same, and finding them changes nothing."""

import os
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

import pytest
from tests.test_copies_pieces import Repo

from harness_core import copies_pieces, own_changes
from harness_core.copies_pieces import CHANGED, GONE, NEW, Checkout
from harness_core.leak.model import LeakError

SKIP = "--skip-worktree"
ASSUME = "--assume-unchanged"


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "shop")
    for name in ("skipped", "assumed", "both", "calm", "plain", "a name\nof two lines"):
        made.write(f"{name}.py", "1\n")
    made("add", ".")
    made("commit", "-q", "-m", "first")
    return made


def hide(repo: Repo, how: str, *names: str, at: Path | None = None) -> None:
    repo("update-index", how, "--", *(f"{one}.py" for one in names), at=at)


def found(repo: Repo, at: Path | None = None) -> dict[str, str]:
    (one,) = (one for one in checkouts(repo) if one.at == (at or repo.at))
    assert not one.trouble
    return {file.path: file.how for file in one.files}


def checkouts(repo: Repo) -> list[Checkout]:
    return [one.checkout for one in copies_pieces.read(repo.at).pieces if one.checkout]


def git_says(repo: Repo, at: Path | None = None) -> str:
    return repo("--no-optional-locks", "status", "--porcelain", at=at)


def inside(repo: Repo) -> dict[str, tuple[bytes, int]]:
    """Every file that Git keeps for itself, with its time."""
    files = (one for one in (repo.at / ".git").rglob("*") if one.is_file())
    return {str(one): (one.read_bytes(), one.stat().st_mtime_ns) for one in files}


def test_changes_that_git_was_told_not_to_see(repo: Repo) -> None:
    hide(repo, SKIP, "skipped", "both", "calm")
    hide(repo, ASSUME, "assumed", "both", "a name\nof two lines")
    for name in ("skipped", "assumed", "both", "a name\nof two lines"):
        repo.write(f"{name}.py", "2\n")
    assert not git_says(repo)
    before = inside(repo)
    assert found(repo) == {
        "skipped.py": CHANGED,
        "assumed.py": CHANGED,
        "both.py": CHANGED,
        "a name\nof two lines.py": CHANGED,
    }
    # What somebody told Git holds as before, and nothing that Git keeps has changed.
    assert inside(repo) == before and not git_says(repo)


def test_beside_what_git_shows_by_itself(repo: Repo) -> None:
    folder = repo.branch("side")
    hide(repo, SKIP, "skipped", at=folder)
    repo.write("skipped.py", "2\n", folder)
    repo.write("plain.py", "2\n", folder)
    repo.write("new.py", "x\n", folder)
    repo("add", "new.py", at=folder)
    repo.write("later.py", "x\n", folder)
    assert found(repo, folder) == {
        "skipped.py": CHANGED,
        "plain.py": CHANGED,
        "new.py": NEW,
        "later.py": NEW,
    }
    # The mark counts only in the folder that has it.
    assert found(repo) == {}


def test_a_hidden_file_that_is_not_there(repo: Repo) -> None:
    hide(repo, SKIP, "skipped")
    hide(repo, ASSUME, "assumed")
    (repo.at / "skipped.py").unlink()
    (repo.at / "assumed.py").unlink()
    # In a folder that has only a part of the files the others carry the first mark, and nobody has deleted them.
    assert found(repo) == {"assumed.py": GONE}


def test_a_folder_that_has_only_a_part_of_the_files(repo: Repo) -> None:
    for name in ("in/a.py", "out/b.py", "out/c.py"):
        repo.commit(name, "1\n")
    repo("sparse-checkout", "set", "in")
    assert not (repo.at / "out").exists()
    assert found(repo) == {}
    # Git itself looks at a file that is there all the same, unless it was told otherwise.
    repo.write("out/b.py", "2\n")
    assert found(repo) == {"out/b.py": CHANGED}
    repo("config", "sparse.expectFilesOutsideOfPatterns", "true")
    assert not git_says(repo)
    assert found(repo) == {"out/b.py": CHANGED}


def test_a_project_in_which_git_hides_every_file(repo: Repo) -> None:
    repo("config", "core.ignoreStat", "true")
    repo.write("plain.py", "2\n")
    repo("add", "plain.py")
    repo("commit", "-q", "-m", "second")
    repo.write("plain.py", "3\n")
    assert not git_says(repo)
    assert found(repo) == {"plain.py": CHANGED}


def test_a_change_of_the_same_size_in_the_same_moment(repo: Repo) -> None:
    """Such a file looks the same. Git compares it only because its list is no newer than the file."""
    then = 1_600_000_000, 1_600_000_000
    changed = [repo.at / "skipped.py", repo.at / "plain.py"]
    for file in changed:
        os.utime(file, then)
    repo("config", "core.trustctime", "false")
    repo("update-index", "--refresh")
    hide(repo, SKIP, "skipped", "calm")
    for file in changed:
        file.write_text("2\n")
        os.utime(file, then)
    os.utime(repo.at / ".git/index", then)
    assert found(repo) == {"skipped.py": CHANGED, "plain.py": CHANGED}


def test_a_list_in_two_parts_stays_as_it_is(repo: Repo) -> None:
    repo("config", "core.splitIndex", "true")
    # Most files stand only in the first part. By default Git would begin a new second one at the next chance.
    repo("config", "splitIndex.maxPercentChange", "100")
    repo("update-index", "--split-index")
    for n in range(12):
        repo.write(f"later/{n}.py", "1\n")
    repo("add", ".")
    repo("commit", "-q", "-m", "later")
    hide(repo, SKIP, "skipped")
    repo.write("skipped.py", "2\n")
    parts = [one for one in inside(repo) if "sharedindex" in one]
    assert parts
    assert found(repo) == {"skipped.py": CHANGED}
    assert [one for one in inside(repo) if "sharedindex" in one] == parts


def test_nothing_of_the_project_is_started(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git starts a hook as soon as it writes an index, wherever that one lies. Newer ones also know hooks by a name."""
    ran = tmp_path / "ran"
    hook = repo.at / ".git/hooks/post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho a file >> '{ran}'\n")
    hook.chmod(0o755)

    settings = {
        "hook.mine.event": "post-index-change",
        "hook.mine.command": f"echo a name >> '{ran}'",
    }
    # In the repository, in the settings of whoever asks, and handed over by whoever has called.
    mine = tmp_path / "me" / ".gitconfig"
    mine.parent.mkdir()
    for key, value in settings.items():
        repo("config", key, value)
        repo("config", "--file", str(mine), key.replace("mine", "yours"), value)
    monkeypatch.setenv("HOME", str(mine.parent))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(settings)))
    for n, (key, value) in enumerate(settings.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", key.replace("mine", "given"))
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", value)
    hide(repo, SKIP, "skipped", "both")
    hide(repo, ASSUME, "assumed", "both")
    assert ran.exists()
    ran.unlink()
    repo.write("both.py", "2\n")
    assert found(repo) == {"both.py": CHANGED}
    assert not ran.exists()


def test_a_list_that_names_whole_folders(repo: Repo) -> None:
    for name in ("in/a.py", "out/b.py", "out/c.py"):
        repo.commit(name, "1\n")
    repo("sparse-checkout", "set", "--cone", "--sparse-index", "in")
    repo("config", "sparse.expectFilesOutsideOfPatterns", "true")
    repo.write("out/b.py", "2\n")
    hide(repo, ASSUME, "calm")
    assert not git_says(repo)
    assert found(repo) == {"out/b.py": CHANGED}


def test_in_a_repository_with_the_longer_numbers(tmp_path: Path) -> None:
    at = tmp_path / "long"
    subprocess.run(["git", "init", "-q", "--object-format=sha256", str(at)], check=True)
    (at / "a.py").write_text("1\n")
    who = "-c", "user.name=Somebody", "-c", "user.email=somebody@example.com"
    for how in (
        ("add", "."),
        (*who, "commit", "-q", "-m", "first"),
        ("update-index", SKIP, "a.py"),
    ):
        subprocess.run(["git", *how], cwd=at, check=True)
    (at / "a.py").write_text("2\n")
    (one,) = (one.checkout for one in copies_pieces.read(at).pieces if one.checkout)
    assert [(file.path, file.how) for file in one.files] == [("a.py", CHANGED)]


def test_a_submodule_on_another_commit(repo: Repo, tmp_path: Path) -> None:
    part = Repo(tmp_path / "part")
    part.commit("a.py", "1\n")
    new = part.commit("a.py", "2\n")
    allowed = "-c", "protocol.file.allow=always"
    repo(*allowed, "submodule", "add", "-q", str(part.at), "part")
    repo("commit", "-q", "-m", "with a part")
    repo("checkout", "-q", "HEAD~1", at=repo.at / "part")
    repo("update-index", ASSUME, "part")
    assert not git_says(repo)
    (one,) = checkouts(repo)
    (file,) = one.files
    assert (file.path, file.how) == ("part", CHANGED) and file.stands != new
    assert one.inside == [repo.at / "part"]


def test_what_git_is_asked(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing more as long as nobody hid anything, and then three more questions, however many files it are."""
    asked = list[str]()
    popen = subprocess.Popen.__init__

    def count(
        self: subprocess.Popen[bytes], args: list[str], *more: object, **named: object
    ) -> None:
        asked.append(" ".join(args[1:]))
        popen(self, args, *more, **named)  # pyright: ignore[reportCallIssue, reportArgumentType]

    def questions() -> int:
        asked.clear()
        with monkeypatch.context() as patch:
            patch.setattr(subprocess.Popen, "__init__", count)
            copies_pieces.read(repo.at)
        return len(asked)

    few = questions()
    hide(repo, SKIP, "skipped")
    hide(repo, ASSUME, "assumed")
    assert questions() == few + 3
    names = [f"many/{n}" for n in range(300)]
    for name in names:
        repo.write(f"{name}.py", "1\n")
    repo("add", ".")
    repo("commit", "-q", "-m", "many")
    hide(repo, SKIP, *names)
    assert questions() == few + 3


def test_no_copy_of_the_list_stays_behind(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spare = tmp_path / "spare"
    spare.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spare))
    hide(repo, SKIP, "skipped")
    repo.write("skipped.py", "2\n")
    real, seen = own_changes.ask, list[int]()

    def ask(
        at: Path, *args: str, data: bytes = b"", env: Mapping[str, str] | None = None
    ) -> str:
        if args[0] == "status":
            seen.append(len([*spare.iterdir()]))
            if len(seen) > 1:
                raise LeakError("leak_git_failed", detail={"reason": "timeout"})
        return real(at, *args, data=data, env=env)

    monkeypatch.setattr(own_changes, "ask", ask)
    assert found(repo) == {"skipped.py": CHANGED}
    assert [one.trouble for one in checkouts(repo)] == ["no answer in time"]
    assert seen == [1, 1] and not [*spare.iterdir()]


def test_a_copy_that_cannot_be_made_is_named(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hide(repo, SKIP, "skipped")
    repo.write("skipped.py", "2\n")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "none"))
    assert [one.trouble for one in checkouts(repo)] == ["it could not be read"]
