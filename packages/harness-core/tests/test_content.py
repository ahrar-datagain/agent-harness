"""Content that travels: what arrives is the commit, byte by byte, and anything else is named with its side."""

import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from harness_core import content
from harness_core.errors import HarnessError


def git(folder: Path, *argv: str) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
    }
    who = ("-c", "user.name=A Person", "-c", "user.email=person@example.org")
    return subprocess.run(
        ["git", "-C", folder, *who, *argv],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Everything that `git archive`, `git add` or a filter would change or leave out."""
    folder = tmp_path / "here"
    (folder / "deep/er").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(folder))
    (folder / "deep/er/run.sh").write_text("#!/bin/sh\n")
    (folder / "deep/er/run.sh").chmod(0o755)
    (folder / "plain").write_text("one\n")
    (folder / "empty").touch()
    (folder / "to-folder").symlink_to("deep")
    (folder / "dangling").symlink_to("/no/such/place")
    (folder / "a name\nwith a line").write_text("x")
    if sys.platform != "darwin":  # It takes no such name.
        with open(os.fsencode(folder) + b"/not-utf8-\xff", "w") as stream:
            stream.write("y")
    (folder / "ignored").write_text("still tracked\n")
    (folder / ".gitignore").write_text("ignored\nbuilt/\n")
    (folder / "version").write_text("$Format:%H$\n")
    (folder / "left-out").write_text("z\n")
    (folder / ".gitattributes").write_text(
        "version export-subst\nleft-out export-ignore\n"
    )
    git(folder, "add", "-A", "-f")
    git(folder, "commit", "-qm", "first")
    git(folder, "commit", "-qm", "second", "--allow-empty")
    return folder


def carry(repo: Path, to: Path, commit: str = "HEAD") -> str:
    tree = content.tree_of(repo, commit)
    with content.pack(repo, tree) as sender:
        assert sender.stdout is not None
        content.unpack(sender.stdout, to, tree)
    assert sender.returncode == 0
    return tree


def compare(folder: Path, tree: str) -> list[tuple[content.Side, str]]:
    return content.differences(folder, content.listing(folder, tree))


def test_exactly_the_content_arrives_and_no_name_with_it(
    repo: Path, tmp_path: Path
) -> None:
    there = tmp_path / "there"
    tree = carry(repo, there)
    assert compare(there, tree) == []
    assert (there / "version").read_text() == "$Format:%H$\n"
    assert git(there, "status", "--porcelain") == ""
    assert git(there, "rev-parse", "HEAD^{tree}") == tree
    kinds = git(there, "cat-file", "--batch-all-objects", "--batch-check").splitlines()
    commits = [row.split()[0] for row in kinds if " commit " in row]
    assert len(commits) == 1
    raw = git(there, "cat-file", "commit", commits[0])
    assert "Person" not in raw and "example.org" not in raw and "parent" not in raw


def change(what: str, at: Path) -> None:
    match what:
        case "bytes":
            (at / "plain").write_text("two\n")
        case "bit":
            (at / "plain").chmod(0o755)
        case "no bit":
            (at / "deep/er/run.sh").chmod(0o644)
        case "gone" | "link" | "fifo":
            (at / "plain").unlink()
            if what == "link":
                (at / "plain").symlink_to("empty")
            if what == "fifo":
                os.mkfifo(at / "plain")
        case "target":
            (at / "dangling").unlink()
            (at / "dangling").symlink_to("/no/such/plece")
        case "new":
            (at / "deep/new").touch()
        case "new ignored":
            (at / "built").mkdir()
            (at / "built/x").touch()
        case "new inside":
            # Nobody looks into it. So it may be closed, and it may hold as much as it likes.
            (at / "deep/more/and/more").mkdir(parents=True)
            (at / "deep/more/and/x").touch()
            (at / "deep/more/and").chmod(0)
        case "in its place":
            (at / "plain").unlink()
            (at / "plain").mkdir()
        case "new link":
            (at / "more").symlink_to("deep")
        case _:
            (at / "deep/er").chmod(0)


@pytest.mark.parametrize(
    ("what", "said"),
    [
        ("bytes", [("differs", "plain")]),
        ("bit", [("differs", "plain")]),
        ("no bit", [("differs", "deep/er/run.sh")]),
        ("link", [("differs", "plain")]),
        ("target", [("differs", "dangling")]),
        ("fifo", [("differs", "plain")]),
        ("gone", [("only in the commit", "plain")]),
        ("new", [("only in the folder", "deep/new")]),
        ("new ignored", [("only in the folder", "built/")]),
        ("new inside", [("only in the folder", "deep/more/")]),
        (
            "in its place",
            [("only in the commit", "plain"), ("only in the folder", "plain/")],
        ),
        ("new link", [("only in the folder", "more")]),
        (
            "closed",
            [("unreadable", "deep/er"), ("only in the commit", "deep/er/run.sh")],
        ),
    ],
)
def test_every_difference_is_named_with_its_side(
    repo: Path, tmp_path: Path, what: str, said: list[tuple[str, str]]
) -> None:
    if what == "closed" and os.geteuid() == 0:
        pytest.skip("nothing is closed to root")
    there = tmp_path / "there"
    tree = carry(repo, there)
    change(what, there)
    try:
        assert compare(there, tree) == said
    finally:
        (there / "deep/er").chmod(0o700)
        with suppress(FileNotFoundError):
            (there / "deep/more/and").chmod(0o700)


def test_a_file_git_writes_in_another_way_is_no_proof(
    repo: Path, tmp_path: Path
) -> None:
    (repo / ".gitattributes").write_text("plain eol=crlf\n")
    git(repo, "commit", "-qam", "line ends")
    there = tmp_path / "there"
    assert compare(there, carry(repo, there)) == [("differs", "plain")]


def test_the_settings_and_replacements_here_change_nothing(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".gitconfig").write_text(
        "[core]\n\tautocrlf = true\n[user]\n\tname = A Person\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_DIR", "/nowhere")
    asked = git(repo, "rev-parse", "HEAD")
    (repo / "plain").write_text("other\n")
    git(repo, "commit", "-qam", "third")
    git(repo, "replace", asked, "HEAD")
    there = tmp_path / "there"
    assert compare(there, carry(repo, there, asked)) == []
    assert (there / "plain").read_text() == "one\n"


def test_a_pack_that_breaks_off_or_is_another_one_is_refused(
    repo: Path, tmp_path: Path
) -> None:
    tree = content.tree_of(repo, "HEAD")
    with content.pack(repo, tree) as sender:
        assert sender.stdout is not None
        whole = sender.stdout.read()
    (repo / "plain").write_text("other\n")
    git(repo, "commit", "-qam", "third")
    for n, (data, asked) in enumerate(
        [(whole[:-30], tree), (b"", tree), (whole, content.tree_of(repo, "HEAD"))]
    ):
        (tmp_path / "pack").write_bytes(data)
        with (
            (tmp_path / "pack").open("rb") as source,
            pytest.raises(HarnessError, match="content_git_failed"),
        ):
            content.unpack(source, tmp_path / str(n), asked)


def test_what_cannot_travel_is_refused_here(repo: Path, tmp_path: Path) -> None:
    for name in ("no-such-commit", "--all", ""):
        with pytest.raises(HarnessError, match="content_git_failed"):
            content.tree_of(repo, name)
    git(repo, "clone", "-q", str(repo), str(tmp_path / "part"))
    git(repo, "submodule", "add", "-q", str(tmp_path / "part"), "deep/part")
    git(repo, "commit", "-qm", "with a part")
    with pytest.raises(HarnessError, match="content_has_submodule"):
        content.tree_of(repo, "HEAD")


def test_a_file_behind_a_filter_is_refused_here(repo: Path) -> None:
    """Only its pointer would arrive. That could be proven, and a test that asks for the file would pass."""
    (repo / "deep/.gitattributes").write_text("*.bin filter=lfs\nplain.bin -filter\n")
    (repo / "deep/plain.bin").write_text("x")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "no file of that kind yet")
    content.tree_of(repo, "HEAD")
    (repo / "deep/a b.bin").write_text("x")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "one")
    # The commit asked for decides, not what the checkout is at now.
    git(repo, "rm", "-q", "deep/.gitattributes")
    git(repo, "commit", "-qm", "no filter any more")
    content.tree_of(repo, "HEAD")
    with pytest.raises(HarnessError, match="content_has_filter") as error:
        content.tree_of(repo, "HEAD~1")
    assert error.value.raw_paths == (str(repo / "deep/a b.bin"),)


def test_only_the_bytes_of_the_last_commit_are_committed(
    repo: Path, tmp_path: Path
) -> None:
    def there(folder: Path, *names: str) -> bool:
        files = {name: (folder / name).read_bytes() for name in names}
        return content.committed(folder, files)

    deep = repo / "deep/er"
    assert there(repo, "plain", "empty", "ignored") and there(deep, "run.sh")
    # Git itself then says that nothing has changed.
    git(repo, "update-index", "--assume-unchanged", "plain")
    (repo / "plain").write_text("two\n")
    assert git(repo, "status", "--porcelain") == ""
    assert not there(repo, "empty", "plain")
    (deep / "new").touch()
    assert not there(deep, "run.sh", "new")
    git(repo, "add", "-A")
    assert not there(deep, "new")
    (tmp_path / "alone").touch()
    assert not there(tmp_path, "alone")


def test_the_number_of_git_calls_does_not_grow_with_the_files(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts: list[int] = []
    started = 0
    original: Callable[..., None] = subprocess.Popen.__init__

    def counting(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal started
        started += 1
        original(self, *args, **kwargs)

    for more in (0, 1000):
        for n in range(more):
            (repo / f"deep/{n}").write_text(str(n))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "more", "--allow-empty")
        started, there = 0, tmp_path / f"there{more}"
        with monkeypatch.context() as patched:
            patched.setattr(subprocess.Popen, "__init__", counting)
            assert compare(there, carry(repo, there)) == []
        counts.append(started)
    assert counts[0] == counts[1] > 0
