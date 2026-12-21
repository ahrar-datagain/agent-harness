"""Synthetic files only. No user home, installed settings or shared scratch area."""

from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import paths, radar, receipts
from harness_core.errors import HarnessError
from harness_core.leak.repository import git

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "writer@example.org")
    git(repo, "commit", "--allow-empty", "-qm", "root")
    return repo


@pytest.mark.parametrize("kind", ["visual", "walkthrough"])
def test_pruning_rejects_redirected_root(
    workspace: Path, tmp_path: Path, kind: str
) -> None:
    cfg = paths.resolve()
    user = radar.Actor("author", "codex", True)
    fp = receipts.compute_tree_fingerprint(workspace, [])
    if kind == "visual":
        record = receipts.save_visual_receipt(
            cfg,
            workspace,
            user,
            fingerprint=fp,
            base_url="",
            routes=["/"],
            captures=[],
            ok=False,
            state="failed",
            now=1,
        )
        name = record["visual_id"]
        root = receipts.visual_proof_dir(cfg, workspace)
    else:
        record = receipts.save_walkthrough_receipt(
            cfg, workspace, user, fingerprint=fp, base_url="", routes=["/"], now=1
        )
        name = record["walkthrough_id"]
        root = receipts.walkthrough_proof_dir(cfg, workspace)
        with receipts.open_db(cfg, workspace, write=True) as db:
            db.execute("UPDATE walkthrough_receipts SET state='failed'")
    outside = tmp_path / "external"
    (outside / name).mkdir(parents=True)
    marker = outside / name / "sentinel"
    marker.write_text("protected")
    root.parent.mkdir(parents=True, exist_ok=True)
    root.symlink_to(outside)
    with (
        pytest.raises(HarnessError),
        receipts.open_db(cfg, workspace, write=True) as db,
    ):
        if kind == "visual":
            receipts._prune_visual_receipts(db, cfg, workspace, now=40 * 86400)  # pyright: ignore[reportPrivateUsage]
        else:
            receipts._prune_walkthrough_receipts(db, cfg, workspace, now=40 * 86400)  # pyright: ignore[reportPrivateUsage]
    assert marker.read_text() == "protected"


def test_file_cleanup_rejects_redirected_parent(tmp_path: Path) -> None:
    from harness_core import creds

    outside = tmp_path / "outside"
    outside.mkdir()
    original = outside / "test.dat"
    original.write_bytes(b"synthetic")
    (tmp_path / "alias").symlink_to(outside)
    with pytest.raises(HarnessError):
        creds._shred_unlink(tmp_path / "alias/test.dat")  # pyright: ignore[reportPrivateUsage]
    assert original.read_bytes() == b"synthetic"


def test_rechain_rejects_redirected_file(tmp_path: Path) -> None:
    from harness_core import land

    outside = tmp_path / "external.py"
    contents = "revision = 'new'\ndown_revision = 'old'\n"
    outside.write_text(contents)
    alias = tmp_path / "migration.py"
    alias.symlink_to(outside)
    with pytest.raises(HarnessError):
        land._rewrite_down_revision(alias, "old", "other")  # pyright: ignore[reportPrivateUsage]
    assert outside.read_text() == contents


def test_attach_does_not_follow_swapped_directory(
    workspace: Path, tmp_path: Path
) -> None:
    from harness_core import files, ui_proof

    cfg = paths.resolve()
    outside = tmp_path / "foreign"
    outside.mkdir()
    source = tmp_path / "capture.png"
    source.write_bytes(b"placeholder")
    original = files.ensure_private_dir

    def swap(path: Path, *, base: Path | None = None) -> Path:
        result = original(path, base=base)
        if path.name.startswith("vis-"):
            path.rename(tmp_path / "moved")
            path.symlink_to(outside)
        return result

    with (
        patch.object(files, "ensure_private_dir", side_effect=swap),
        patch.object(ui_proof, "_sha256_file", return_value=("a" * 64, 11, 1000, 800)),
    ):
        with pytest.raises(HarnessError):
            ui_proof.attach_visual_proof(
                cfg,
                workspace,
                radar.Actor("writer", "codex", True),
                route="/",
                image_path=source,
            )
    assert list(outside.iterdir()) == []


def test_runner_rechecks_output_identity_and_never_replaces_files(
    tmp_path: Path,
) -> None:
    import shutil

    from harness_core import files, ui_proof

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the capture runner")
    cfg = paths.resolve()
    folder = files.ensure_private_dir(cfg.state / "output", base=cfg.state)
    foreign = tmp_path / "outside"
    foreign.mkdir()
    info = folder.stat()
    settings = {
        "out_dir": str(folder),
        "dev": str(info.st_dev),
        "ino": str(info.st_ino),
        "other": str(foreign),
    }
    script = ui_proof._RUNNER_OUTPUT_JS  # pyright: ignore[reportPrivateUsage]
    script += r"""
const fs = require('fs');
const path = require('path');
output = JSON.parse(fs.readFileSync(process.argv[2]));
const name = path.join(output.out_dir, 'shot.png');
writeOutput(name, 'first');
try {
    writeOutput(name, 'second');
    throw new Error('overwrote a file');
} catch (error) {
    if (error.code !== 'EEXIST') throw error;
}
fs.renameSync(output.out_dir, output.out_dir + '-moved');
fs.symlinkSync(output.other, output.out_dir);
writeOutput(path.join(output.out_dir, 'extra.png'), 'never written');
"""
    code, _, error = ui_proof._run_capture(  # pyright: ignore[reportPrivateUsage]
        cfg, node, script, settings, folder, info, 10
    )
    assert code != 0 and "Artifact directory changed" in error
    assert (cfg.state / "output-moved/shot.png").read_text() == "first"
    assert list(foreign.iterdir()) == []
