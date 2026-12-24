"""Synthetic files only. No user home, installed settings or shared scratch area."""

from pathlib import Path
from typing import Any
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
        creds._shred_unlink(tmp_path / "alias/test.dat", root=tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert original.read_bytes() == b"synthetic"


def test_rechain_rejects_redirected_file(tmp_path: Path) -> None:
    from harness_core import land

    outside = tmp_path / "external.py"
    contents = "revision = 'new'\ndown_revision = 'old'\n"
    outside.write_text(contents)
    alias = tmp_path / "migration.py"
    alias.symlink_to(outside)
    with pytest.raises(HarnessError):
        land._rewrite_down_revision(alias, "old", "other", root=tmp_path)  # pyright: ignore[reportPrivateUsage]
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


def test_task_directory_moved_before_unlink_keeps_all_links(tmp_path: Path) -> None:
    import os

    from harness_core import gc

    parent = tmp_path / "worktrees/project"
    task = parent / "t3-unit"
    task.mkdir(parents=True)
    (task / "mirror").symlink_to(tmp_path / "missing")
    parked = parent / "preserved"
    original = task.stat()
    listing = os.listdir

    def change(fd: int) -> list[str]:
        names = listing(fd)
        if os.path.samestat(original, os.fstat(fd)) and not parked.exists():
            task.rename(parked)
            task.mkdir()
            (task / "other").symlink_to(tmp_path)
        return names

    with patch.object(os, "listdir", side_effect=change):
        with pytest.raises(HarnessError):
            gc._remove_task_folder(task, root=parent.parent)  # pyright: ignore[reportPrivateUsage]
    assert (parked / "mirror").is_symlink()
    assert (task / "other").is_symlink()


def test_handle_requires_a_registered_boundary(tmp_path: Path) -> None:
    import inspect

    from harness_core import fs

    assert (
        inspect.signature(fs.SafeDir.open).parameters["root"].default
        is inspect.Parameter.empty
    )


def test_registered_link_and_physical_descendant_are_equivalent(tmp_path: Path) -> None:
    from harness_core import fs

    real = tmp_path / "disk"
    sub = real / "workspace/private"
    sub.mkdir(parents=True)
    alias = tmp_path / "volume"
    alias.symlink_to(real)
    for path in (sub, alias / "workspace/private"):
        with fs.SafeDir.open(path, root=alias / "workspace") as area:
            assert area.path == sub
    (real / "workspace/redirect").symlink_to(sub)
    with (
        pytest.raises(HarnessError),
        fs.SafeDir.open(alias / "workspace/redirect", root=alias / "workspace"),
    ):
        pytest.fail("untrusted descendant was followed")


def test_fingerprint_in_setgid_temporary_directory(
    workspace: Path, tmp_path: Path
) -> None:
    parent = tmp_path / "private"
    parent.mkdir()
    parent.chmod(0o2700)
    (workspace / "file").write_text("tracked\n")
    git(workspace, "add", "--", "file")
    git(workspace, "commit", "-qm", "fixture")
    expected = git(workspace, "rev-parse", "HEAD^{tree}").decode().strip()
    with patch("tempfile.tempdir", str(parent)):
        assert (
            receipts.compute_tree_fingerprint(workspace, ["file"]).tree_sha == expected
        )
    assert not list(parent.iterdir())


@pytest.mark.parametrize("recursive", [False, True])
def test_bad_temp_permissions_are_rejected_after_cleanup(
    tmp_path: Path, recursive: bool
) -> None:
    import tempfile

    from harness_core import fs

    original = tempfile.mkdtemp

    def wrong_mode(*, prefix: str, dir: Path) -> str:
        created = original(prefix=prefix, dir=dir)
        Path(created).chmod(0o750)
        return created

    with (
        patch("tempfile.mkdtemp", side_effect=wrong_mode),
        pytest.raises(HarnessError) as err,
        fs.temporary_area("example-", parent=tmp_path, recursive=recursive),
    ):
        pytest.fail("unsafe permissions accepted")
    assert err.value.code == "file_identity_changed"
    assert not list(tmp_path.glob("example-*"))


@pytest.mark.parametrize("stage", [False, True])
def test_removal_never_deletes_a_folder_that_took_the_name(
    tmp_path: Path, stage: bool
) -> None:
    """Swap the folder before each file system call in turn, so no gap between a check and its use is missed."""
    import os
    from itertools import count

    from harness_core import fs

    calls = (
        "open",
        "stat",
        "lstat",
        "scandir",
        "listdir",
        "fstat",
        "fchmod",
        "unlink",
        "rmdir",
    )
    refused = 0
    for turn in count(1):
        case = tmp_path / str(turn)
        ours, stranger, aside = case / "run", case / "stranger", case / "aside"
        (ours / "deep/er").mkdir(parents=True)
        for file in ("one", "deep/two", "deep/er/three"):
            (ours / file).write_text("ours")
        (ours / "link").symlink_to(tmp_path)
        (stranger / "deep").mkdir(parents=True)
        for file in ("one", "deep/two"):
            (stranger / file).write_text("theirs")
        if stage:
            (ours / "deep").chmod(0o500)
            stranger.chmod(0o500)
        seen: list[str] = []

        def swapping(name: str, original: Any) -> Any:
            def call(*args: Any, **kwargs: Any) -> Any:
                seen.append(name)
                if len(seen) == turn:
                    ours.rename(aside)
                    stranger.rename(ours)
                return original(*args, **kwargs)

            return call

        with fs.SafeDir.open(case, root=case) as area:
            expected = area.info("run", directory=True)
            assert expected is not None
            with pytest.MonkeyPatch.context() as patched:
                for name in calls:
                    patched.setattr(os, name, swapping(name, getattr(os, name)))
                try:
                    if stage:
                        area.remove_tree("run", expected, stage=True)
                    else:
                        area.remove_tree("run", expected)
                    removed = True
                except HarnessError, OSError:
                    removed = False
        if (aside / "deep").is_dir():
            (aside / "deep").chmod(0o700)
        if stage:
            untouched = stranger if stranger.exists() else ours
            assert untouched.stat().st_mode & 0o777 == 0o500
            untouched.chmod(0o700)
        if len(seen) < turn:
            # The removal ended before the swap, so every call has had its turn.
            assert removed and not ours.exists() and stranger.exists()
            break
        assert not removed, f"swap before call {turn}, {seen[turn - 1]}"
        kept = {p.relative_to(ours).as_posix() for p in ours.rglob("*")}
        assert kept == {"one", "deep", "deep/two"}, seen[turn - 1]
        assert (ours / "deep/two").read_text() == "theirs"
        refused += 1
    assert refused > 8


def _task_member(tmp_path: Path) -> tuple[Path, Path, Path]:
    config = paths.resolve()
    ws = tmp_path / "workspace"
    repo = ws / "member"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.org")
    git(repo, "config", "user.name", "Writer")
    git(repo, "commit", "--allow-empty", "-qm", "root")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    project = paths.t3_home(home=config.home) / "worktrees/project"
    task = project / "t3-unit"
    task.mkdir(parents=True)
    linked = task / repo.name
    git(repo, "worktree", "add", "-qb", "feature", str(linked))
    return ws, task, linked


@pytest.mark.parametrize("left", ["mirrors", "file", "nothing"])
def test_a_missing_task_member_does_not_hide_its_folder(
    tmp_path: Path, left: str
) -> None:
    from harness_core import gc

    ws, task, linked = _task_member(tmp_path)
    destination = tmp_path / "destination"
    destination.write_text("owner")
    mirror = task / "mirror"
    mirror.symlink_to(destination)
    if left == "nothing":
        task.rename(tmp_path / "parked")
    else:
        linked.rename(tmp_path / "parked")
        if left == "file":
            (task / "draft").write_text("held")
    report = gc.cleanup_worktrees_and_branches(ws, config=paths.resolve(), apply=True)
    assert [row["path"] for row in report["removed_worktrees"]] == [str(linked)]
    assert report["removed_folders"] == ([str(task)] if left == "mirrors" else [])
    assert report["skipped_folders"] == ([str(task)] if left == "file" else [])
    assert destination.read_text() == "owner"
    if left == "file":
        assert (task / "draft").read_text() == "held" and mirror.is_symlink()
    else:
        assert not task.exists()


@pytest.mark.parametrize("changed", ["task", "project", "mirror", "new"])
def test_task_identity_predates_git_removal(tmp_path: Path, changed: str) -> None:
    from harness_core import gc, parity

    config = paths.resolve()
    ws, task, linked = _task_member(tmp_path)
    project = task.parent
    mirror = task / "mirror"
    mirror.symlink_to(tmp_path / "original")
    read = parity.read

    def replace(root: Path, *args: str, **kwargs: Any) -> bytes:
        result = read(root, *args, **kwargs)
        if args[:2] == ("worktree", "remove"):
            if changed in ("task", "project"):
                directory = task if changed == "task" else project
                directory.rename(directory.with_name("parked"))
                task.mkdir(parents=True)
            elif changed == "mirror":
                mirror.rename(tmp_path / "old")
            else:
                (task / "later").symlink_to(tmp_path / "new")
                return result
            mirror.symlink_to(tmp_path / "new")
        return result

    with patch.object(parity, "read", replace):
        report = gc.cleanup_worktrees_and_branches(ws, config=config, apply=True)
    assert not linked.exists() and report["removed_worktrees"]
    assert mirror.is_symlink() and str(task) in report["skipped_folders"]
    if changed == "new":
        assert (task / "later").is_symlink()


def test_task_mirror_cleanup_uses_one_inventory_per_member(tmp_path: Path) -> None:
    import sqlite3
    import subprocess

    from harness_core import gc

    config = paths.resolve()
    connect = sqlite3.connect
    counts: list[tuple[int, int]] = []
    for n in (1, 1000):
        ws, task, linked = _task_member(tmp_path / str(n))
        kept = tmp_path / "destination"
        kept.write_text("owner")
        for i in range(n):
            (task / f"mirror-{i}").symlink_to(kept)
        statements: list[str] = []

        def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with (
            patch.object(sqlite3, "connect", trace),
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs,
        ):
            report = gc.cleanup_worktrees_and_branches(ws, config=config, apply=True)
        counts.append((runs.call_count, len(statements)))
        assert not linked.exists() and not task.exists() and kept.read_text() == "owner"
        assert (
            report["removed_folders"] == [str(task)] and not report["skipped_folders"]
        )
    print("Git and SQL at 1 and 1000 task mirrors", counts)
    assert counts[0] == counts[1]


def test_empty_directory_remove_race_keeps_new_entry(tmp_path: Path) -> None:
    import os

    from harness_core import fs

    stage = tmp_path / "stage"
    stage.mkdir()
    original = stage.stat()
    rmdir = os.rmdir

    def add_first(name: str, *, dir_fd: int) -> None:
        (stage / "arrived").write_text("new")
        rmdir(name, dir_fd=dir_fd)

    with fs.SafeDir.open(tmp_path, root=tmp_path) as area:
        with patch.object(os, "rmdir", add_first), pytest.raises(OSError):
            area.remove_tree("stage", original)
        assert (stage / "arrived").read_text() == "new"
        area.remove_tree("stage", original)
        assert not stage.exists()


def test_only_private_stage_changes_directory_modes(tmp_path: Path) -> None:
    import os

    from harness_core import fs

    stage = tmp_path / "stage"
    inner = stage / "deep"
    inner.mkdir(parents=True)
    (inner / "item").write_text("staged")
    external = tmp_path / "outside"
    external.mkdir()
    (external / "keep").write_text("original")
    (inner / "other").symlink_to(external)
    (inner / "up").symlink_to("..")
    os.mkfifo(inner / "pipe")
    inner.chmod(0o555)
    stage.chmod(0o500)
    try:
        with fs.SafeDir.open(tmp_path, root=tmp_path) as area:
            expected = stage.stat()
            if os.geteuid():
                with (
                    patch.object(
                        os, "fchmod", side_effect=AssertionError("mode changed")
                    ),
                    pytest.raises(PermissionError),
                ):
                    area.remove_tree("stage", expected)
            area.remove_tree("stage", expected, stage=True)
            area.remove_tree("stage", expected, stage=True)
        assert not stage.exists() and (external / "keep").read_text() == "original"
    finally:
        for folder in (stage, inner):
            if folder.exists():
                folder.chmod(0o700)


@pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="descriptor inventory unavailable"
)
def test_stage_denies_unreadable_directory_and_leaves_no_open_handles(
    tmp_path: Path,
) -> None:
    import os

    from harness_core import fs

    if os.geteuid() == 0:
        pytest.skip("Root can open a folder without read permission")
    child = tmp_path / "stage" / "locked"
    child.mkdir(parents=True)
    (child / "keep").write_text("protected")
    target = child.parent.stat()
    child.chmod(0)
    try:
        with fs.SafeDir.open(tmp_path, root=tmp_path) as area:
            before = set(os.listdir("/proc/self/fd"))
            with pytest.raises(PermissionError) as error:
                area.remove_tree("stage", target, stage=True)
            assert error.value.filename == "locked"
            assert before == set(os.listdir("/proc/self/fd"))
    finally:
        child.chmod(0o700)
    assert (child / "keep").read_text() == "protected"


def test_a_folder_that_nobody_may_read_goes_only_if_that_is_asked(
    tmp_path: Path,
) -> None:
    from harness_core import fs

    stage, other = tmp_path / "stage", tmp_path / "other"
    (stage / "shut/in/deep").mkdir(parents=True)
    (stage / "shut/in/deep/file").touch()
    other.mkdir()
    (other / "keep").touch()
    (stage / "shut/link").symlink_to(other)
    for folder in ("shut/in/deep", "shut/in", "shut", ""):
        (stage / folder).chmod(0)
    with fs.SafeDir.open(tmp_path, root=tmp_path) as area:
        area.remove_tree("stage", stage.stat(), stage=True, shut=True)
    assert not stage.exists() and (other / "keep").exists()


def test_stage_walk_only_visits_selected_subtree(tmp_path: Path) -> None:
    import os
    import subprocess

    from harness_core import fs

    counts: list[tuple[int, int, int]] = []
    with fs.SafeDir.open(tmp_path, root=tmp_path) as area:
        for size in (1, 1000):
            for i in range(size):
                (tmp_path / f"unrelated-{i}").touch()
            stage = tmp_path / "staged"
            (stage / "child").mkdir(parents=True)
            (stage / "child/one").write_text("owned")
            expected = stage.stat()
            (stage / "child").chmod(0o500)
            with (
                patch.object(os, "open", wraps=os.open) as opened,
                patch.object(os, "listdir", wraps=os.listdir) as listed,
                patch.object(os, "fchmod", wraps=os.fchmod) as changed,
                patch.object(
                    subprocess, "Popen", side_effect=AssertionError("unexpected child")
                ),
            ):
                area.remove_tree("staged", expected, stage=True)
            counts.append((opened.call_count, listed.call_count, changed.call_count))
            assert not stage.exists() and (tmp_path / f"unrelated-{size - 1}").exists()
    assert counts == [(2, 2, 1), (2, 2, 1)]


@pytest.mark.parametrize("operation", ["sweep", "area", "plan", "state", "skill"])
def test_search_only_ancestor(tmp_path: Path, operation: str) -> None:
    import os
    import sys

    from harness_core import files, fs
    from harness_core.skills import tree

    if sys.platform != "linux" or os.geteuid() == 0:
        pytest.skip("requires Linux search-only directories as an unprivileged user")
    parent = tmp_path.resolve() / "search"
    leaf = parent / "private"
    leaf.mkdir(parents=True, mode=0o700)
    target = leaf / "item"
    target.write_text("kept")
    parent.chmod(0o111)
    try:
        # Same effective access as someone else's searchable 0711 home.
        with pytest.raises(PermissionError):
            os.listdir(parent)
        assert target.read_text() == "kept"
        if operation == "sweep":
            assert files.sweep_stale_temps(leaf) == 0
        elif operation == "area":
            with fs.temporary_area("scratch-", parent=leaf) as area:
                assert area.path.is_dir()
        elif operation == "plan":
            assert fs.plan_removal(target, root=leaf) is not None
        elif operation == "state":
            with files.open_dir_below(leaf, base=parent) as fd:
                assert fd is not None and os.listdir(fd) == ["item"]
        else:
            with tree.directory(leaf, owned=True) as fd:
                assert os.listdir(fd) == ["item"]
        assert list(leaf.iterdir()) == [target]
    finally:
        parent.chmod(0o700)


def test_atomic_write_reports_a_linked_parent(tmp_path: Path) -> None:
    from harness_core import files

    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(HarnessError) as failure:
        files.atomic_write(alias / "file", b"never written")
    assert (
        failure.value.code == "file_unsafe"
        and failure.value.detail["reason"] == "symlink"
    )
    assert not list(real.iterdir())


def test_atomic_write_preserves_other_parent_errors(tmp_path: Path) -> None:
    import os

    from harness_core import files

    parent = tmp_path / "parent"
    with pytest.raises(HarnessError) as missing:
        files.atomic_write(parent / "item", b"never written")
    assert missing.value.code == "file_not_found"
    parent.touch()
    with pytest.raises(HarnessError) as ordinary:
        files.atomic_write(parent / "item", b"never written")
    assert ordinary.value.code == "file_io_error"
    assert ordinary.value.detail["errno"] == "ENOTDIR"
    if os.geteuid():
        folder = tmp_path / "locked"
        folder.mkdir(mode=0o111)
        try:
            with pytest.raises(HarnessError) as denied:
                files.atomic_write(folder / "item", b"never written")
            assert denied.value.code == "file_permission_denied"
        finally:
            folder.chmod(0o700)
