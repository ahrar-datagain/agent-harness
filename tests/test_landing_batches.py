"""The landing decision uses committed inputs and set-based migration operations."""

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import land, locks, paths, radar
from harness_core.leak.repository import git


@pytest.fixture
def project(tmp_path: Path) -> Path:
    site = tmp_path / "project"
    site.mkdir()
    git(site, "init", "-q", "-b", "main")
    git(site, "config", "user.name", "Writer")
    git(site, "config", "user.email", "writer@example.org")
    git(site, "commit", "--allow-empty", "-qm", "root")
    git(site, "update-ref", "refs/remotes/origin/main", "HEAD")
    return site


def test_preview_scans_the_pinned_commit(project: Path, tmp_path: Path) -> None:
    folder = tmp_path / "topic"
    git(project, "worktree", "add", "-qb", "topic", str(folder))
    note = folder / "feature.py"
    note.write_text("try:\n    save()\nexcept Exception:\n    pass\n")
    git(folder, "add", "--", note.name)
    git(folder, "commit", "-qm", "topic")
    note.write_text("save()\n")
    for apply in (False, True):
        result = land.land_branch(
            paths.resolve(),
            project,
            radar.current_actor(),
            str(folder),
            apply=apply,
            cleanup=False,
        )
        assert result["verdict"] == "BLOCKED", result
        assert result["sensor_findings"]
    assert not (project / note.name).exists()


def test_migration_inspection_is_batched(project: Path) -> None:
    versions = project / "alembic" / "versions"
    versions.mkdir(parents=True)
    (versions / "base.py").write_text("revision='base'\ndown_revision=None\n")
    git(project, "add", "--", "alembic")
    git(project, "commit", "-qm", "baseline")
    git(project, "branch", "baseline")
    counts: list[int] = []
    for size in (1, 4, 1000):
        for i in range(size):
            parent = "base" if i == 0 else f"rev{i - 1}"
            (versions / f"rev{i}.py").write_text(
                f"revision='rev{i}'\ndown_revision='{parent}'\n"
            )
        git(project, "add", "--", "alembic")
        git(project, "commit", "-qm", "revisions")
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs:
            result = land._inspect_range_migrations(  # pyright: ignore[reportPrivateUsage]
                project, "baseline", "HEAD", "baseline"
            )
        assert len(result["added"]) == size
        assert result["target_heads"] == {"alembic/versions": ["base"]}
        assert not result["rechain_needed"]
        counts.append(runs.call_count)
        assert counts[-1] == counts[0]
    print(f"Git subprocess counts for 1, 4, 1000 migrations = {counts}")


def test_close_migration_slots_is_batched(project: Path) -> None:
    cfg = paths.resolve()
    actor = radar.current_actor()
    connect = sqlite3.connect
    counts: list[int] = []
    for size in (1, 1000):
        ids = [f"rev{size}_{i}" for i in range(size)]
        with locks.open_db(cfg, project, write=True) as db:
            db.execute(
                """INSERT INTO migration_slots(repo,revision,parent_revision,owner_thread,provider,created_at,updated_at)
                   SELECT 'api',value,'base','writer','agent',1,1 FROM json_each(?)""",
                (json.dumps(ids),),
            )
        statements: list[str] = []

        def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(sqlite3, "connect", side_effect=traced):
            result = locks.close_migration_slots(
                cfg, project, actor, ids, repo_rel="api", status="landed", force=True
            )
        assert result["updated"] == size
        counts.append(len(statements))
        assert counts[-1] == counts[0]
        assert (
            sum(query.startswith("UPDATE migration_slots") for query in statements) == 1
        )
        assert not locks.close_migration_slots(
            cfg, project, actor, ids, repo_rel="api", status="landed", force=True
        )["updated"]
    print(f"SQL counts for 1 and 1000 migrations = {counts}")


def test_invalid_migration_encoding_names_source_without_raw_decode_error(
    project: Path,
) -> None:
    from harness_core.errors import HarnessError

    name = "alembic/versions/other.py"
    source = project / name
    source.parent.mkdir(parents=True)
    source.write_bytes(
        b"# coding: latin-1\n# caf\xe9\nrevision='new'\ndown_revision=None\n"
    )
    git(project, "add", "--", name)
    git(project, "commit", "-qm", "migration")
    with pytest.raises(HarnessError) as failure:
        locks.git_alembic_graph_at_ref(project, "alembic/versions", "HEAD")
    assert failure.value.code == "invalid_migration_source"
    assert failure.value.detail["reason"] == "invalid_utf8"
    assert failure.value.raw_paths == (name,)
    assert failure.value.__suppress_context__
