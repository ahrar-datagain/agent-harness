"""What the existing release export and a plain Git status can miss."""

import contextlib
import os
from collections.abc import Generator
from pathlib import Path

import pytest

from harness_cli import release_check
from harness_core.errors import HarnessError
from harness_core.leak.repository import Repository, git
from harness_evidence.workspace import export_verified, snapshot


def repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str = "sha1"
) -> Repository:
    root = tmp_path / "source"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git(root, "init", "-q", "--object-format=" + kind)
    repo = Repository.current()
    (root / "case.py").write_text("value = 1\n")
    (root / ".gitignore").write_text("/ignored\n")
    commit(repo)
    return repo


def commit(repo: Repository) -> None:
    repo.run("add", "--", ".")
    repo.run(
        "-c",
        "user.name=Example",
        "-c",
        "user.email=example@example.com",
        "commit",
        "-qm",
        "example",
    )


@contextlib.contextmanager
def candidate(repo: Repository, dest: Path) -> Generator[None]:
    with export_verified(repo, dest, snapshot(repo)):
        yield


def test_single_export_helper() -> None:
    assert release_check.export.__module__ == "harness_core.leak.repository"


@pytest.mark.parametrize("kind", ["sha1", "sha256"])
def test_export_tracks_the_pinned_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    repo = repository(tmp_path, monkeypatch, kind)
    (repo.root / "case.py").write_text("value = 2\n")
    dest = tmp_path / "export"
    with candidate(repo, dest):
        assert (dest / "case.py").read_text() == "value = 1\n"


@pytest.mark.parametrize(
    "change", ["ignore", "substitute", "pointer", "collision", "link", "sensitive"]
)
def test_unsafe_input_never_reaches_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    repo = repository(tmp_path, monkeypatch)
    root = repo.root
    if change == "ignore":
        (root / ".gitattributes").write_text("case.py export-ignore\n")
    if change == "substitute":
        (root / ".gitattributes").write_text("case.py export-subst\n")
        (root / "case.py").write_text("$Format:%H$\n")
    if change == "pointer":
        (root / "case.py").write_text(
            "version https://git-lfs.github.com/spec/v1\noid sha256:"
            + "0" * 64
            + "\nsize 10\n"
        )
    if change == "collision":
        if (root / "CASE.py").exists():
            pytest.skip("case insensitive filesystem")
        (root / "CASE.py").write_text("value = 4\n")
    if change == "link":
        (root / "link").symlink_to("case.py")
    if change == "sensitive":
        (root / (".en" + "v")).touch()
    commit(repo)
    with pytest.raises(HarnessError):
        with candidate(repo, tmp_path / "copy"):
            pytest.fail("unverified input reached the runner")


@pytest.mark.parametrize(
    "change", ["bytes", "mode", "removed", "extra", "link", "replaced"]
)
def test_mutation_loses_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    repo = repository(tmp_path, monkeypatch)
    dest = tmp_path / "export"
    path = dest / "case.py"
    with pytest.raises(HarnessError):
        with candidate(repo, dest):
            if change == "bytes":
                path.write_text("value = 0\n")
            if change == "replaced":
                replacement = dest / "replacement"
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
            if change == "mode":
                path.chmod(0o755)
            if change == "removed":
                path.unlink()
            if change == "extra":
                (dest / "created.py").write_text("changed")
            if change == "link":
                path.unlink()
                path.symlink_to(repo.root / "case.py")
    assert (repo.root / "case.py").read_text() == "value = 1\n"


@pytest.mark.parametrize(
    "change", ["hidden", "staged", "new", "ignored", "mode", "rename"]
)
def test_dirty_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    repo = repository(tmp_path, monkeypatch)
    path = repo.root / "case.py"
    if change == "hidden":
        repo.run("update-index", "--assume-unchanged", "case.py")
        path.write_text("value = 0\n")
    if change == "staged":
        path.write_text("value = 0\n")
        repo.run("add", "--", "case.py")
        path.write_text("value = 1\n")
    if change in ("new", "ignored"):
        (repo.root / change).write_text("new")
    if change == "mode":
        repo.run("config", "core.filemode", "false")
        path.chmod(0o755)
    if change == "rename":
        path.rename(path.with_name("moved"))
    dirty = snapshot(repo).dirty
    assert dirty is (change != "ignored")
