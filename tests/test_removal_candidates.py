"""Safety controls for transient Git indexes, spill files and installer operations."""

import io
import os
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import colophon_tickets, leak
from harness_core.errors import HarnessError
from harness_core.leak import scan
from harness_core.leak.repository import git


def bundle(name: str, data: bytes) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(name, data)
    return stream.getvalue()


def test_only_spill_cleanup_fails_after_a_completed_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    limits = leak.ArchiveLimits(memory_bytes=4, spill_dir=cache)
    payload = bundle("inner.zip", bundle("file.txt", b"ordinary content"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "writer@example.org")
    (repo / "leak-allow-binary").write_text("bundle.zip fixture\n")
    (repo / "bundle.zip").write_bytes(payload)
    markers = (
        "packages/harness-cli/pyproject.toml",
        "packages/harness-core/pyproject.toml",
        "skills/manifest.json",
    )
    for marker in markers:
        (repo / marker).parent.mkdir(parents=True, exist_ok=True)
        (repo / marker).write_text("fixture")
    git(repo, "add", "--", "leak-allow-binary", "bundle.zip", *markers)
    git(repo, "commit", "-qm", "fixture")
    monkeypatch.chdir(repo)
    original = os.rmdir

    def refuse(path: str, *, dir_fd: int | None = None) -> None:
        if Path(path).name.startswith("leak-spill-"):
            raise PermissionError("test cleanup refusal")
        original(path, dir_fd=dir_fd)

    with patch.object(os, "rmdir", side_effect=refuse):
        result = leak.scan_archive(
            leak.Ruleset.local(), payload, path="fixture", limits=limits
        )
        assert result.ok and result.stat("archive_cleanup_failures") == 1
        assert any("archive_cleanup_failed" in note for note in result.notes)
        capsys.readouterr()
        with patch.object(scan, "ArchiveLimits", return_value=limits):
            code = harness_cli.main(["leak", "scan", "--tree"])
        capture = capsys.readouterr()
        diagnostic = capture.err
        assert code == 0, capture
        assert diagnostic.count("archive_cleanup_failed") == 1
        assert str(cache) not in diagnostic
    assert len(list(cache.iterdir())) == 2
    assert all(not list(directory.iterdir()) for directory in cache.iterdir())


@pytest.mark.parametrize("returncode", [0, 3])
def test_description_cleanup_does_not_remove_a_replacement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], returncode: int
) -> None:
    preserved = tmp_path / "held"
    replacement = tmp_path / "replacement"
    replacement.write_text("someone else's file")

    def substitute(
        args: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        name = Path(args[args.index("--description-file") + 1])
        name.rename(preserved)
        name.symlink_to(replacement)
        return subprocess.CompletedProcess(
            args, returncode, '{"key":"EX-7"}', "refused"
        )

    with (
        patch("tempfile.tempdir", str(tmp_path)),
        patch.object(colophon_tickets, "_run_colophon", side_effect=substitute),
    ):
        if returncode:
            with pytest.raises(colophon_tickets.TicketCallError) as error:
                colophon_tickets.create_issue(
                    "EX", "summary", description="public text"
                )
            assert error.value.code == "colophon_create_failed"
            assert error.value.reason == "refused"
        else:
            issue = colophon_tickets.create_issue(
                "EX", "summary", description="public text"
            )
            assert issue["key"] == "EX-7"
    assert capsys.readouterr().err == "warning colophon_description_cleanup_failed\n"
    assert preserved.read_text() == "public text"
    assert replacement.read_text() == "someone else's file"
    assert [p for p in tmp_path.rglob("*") if p.is_symlink()]


def test_policy_replaced_while_hooks_change_is_preserved(tmp_path: Path) -> None:
    from harness_core import fs

    path = tmp_path / "policy.json"
    path.write_text("original")
    removal = fs.plan_removal(path, root=tmp_path)
    assert removal is not None
    path.rename(tmp_path / "original")
    path.write_text("replacement")
    with pytest.raises(HarnessError):
        removal.apply()
    assert path.read_text() == "replacement"


def test_invalid_policy_alias_refused_before_removal(tmp_path: Path) -> None:
    from harness_core import fs

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "policy").write_text("protected")
    root = tmp_path / "config"
    root.mkdir()
    (root / "inbox").symlink_to(outside)
    with pytest.raises(HarnessError):
        fs.plan_removal(root / "inbox/policy", root=root)
    assert (outside / "policy").read_text() == "protected"
