"""Terminal work decisions on local temporary repositories, without remote ticket calls."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import colophon_tickets, paths, radar, telemetry, work
from harness_core.leak.repository import git

LINE = "refs/remotes/origin/main"
WRITER = radar.Actor("author", "codex", True)


@pytest.fixture
def config(
    isolated_agent_environment: None, monkeypatch: pytest.MonkeyPatch
) -> paths.HarnessPaths:
    def offline(*, binary: str | None = None) -> colophon_tickets.ColophonStatus:
        return colophon_tickets.ColophonStatus(False, False, False, reason="offline")

    monkeypatch.setattr(colophon_tickets, "whoami", offline)
    return paths.resolve()


def init(repo: Path) -> Path:
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Writer")
    git(repo, "config", "user.email", "writer@example.org")
    (repo / "item").write_text("initial")
    git(repo, "add", "--", "item")
    git(repo, "commit", "-qm", "root")
    git(repo, "update-ref", LINE, "HEAD")
    return repo


def start(config: paths.HarnessPaths, ws: Path, *files: str) -> str:
    return work.start_work(
        config, ws, WRITER, title="update a path", raw_files=list(files), offline=True
    )["item"]["id"]


def test_projection_reads_bound_members_after_one_link_is_gone(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import work_scope

    ws = tmp_path / "main"
    task = tmp_path / "topic"
    for name in ("api", "web"):
        site = init(ws / name)
        git(site, "worktree", "add", "-qb", "topic", str(task / name))
    files = ["api/item", "web/item"]
    scope = work_scope.bind(task, files)
    assert work_scope.decode(json.dumps(scope)) == scope
    assert set(scope) == {"api", "web"}
    git(ws / "api", "worktree", "remove", "--", str(task / "api"))
    git(ws / "api", "branch", "-d", "topic")
    (ws / "api/unrelated").write_text("another owner")
    (ws / "web/item").write_text("other")
    result = work_scope.close_projection(config, ws, {"files": files, "scope": scope})
    assert not result["ok"], result
    assert [(issue["code"], issue["repo"]) for issue in result["issues"]] == [
        ("parity_item_worktree", "web"),
        ("parity_item_branch", "web"),
        ("parity_item_dirty", "web"),
    ], result
    assert result["issues"][-1]["paths"] == ["web/item"]
    assert result["warnings"]


def test_projection_cost_for_one_and_a_thousand_paths(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    import subprocess

    from harness_core import work_scope

    counts: list[int] = []
    for count in (1, 1000):
        repo = init(tmp_path / f"repo-{count}")
        names = [f"file-{i}" for i in range(count)]
        for name in names:
            (repo / name).write_text(name)
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs:
            scope = work_scope.bind(repo, names)
            result = work_scope.close_projection(
                config, repo, {"files": names, "scope": scope}
            )
        assert not result["ok"]
        assert result["issues"][0]["paths"] == sorted(names)
        counts.append(runs.call_count)
    assert counts[0] == counts[1]
    print(f"Git subprocess counts for 1 and 1000 item paths = {counts}")


def test_stats_show_unverified_even_without_other_work_activity(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    telemetry.record(
        config, repo, WRITER, "work_closed_unverified", strict=True, now=4000
    )
    stats = telemetry.summarize(config, workspace=repo, now=4100)
    assert stats["work"]["closed_unverified"] == 1
    assert "unverified-close=1" in telemetry.format_stats_text(stats)


def test_old_reader_and_named_insert_survive_additive_migration(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    old_insert = """INSERT INTO work_items(
                     id, colophon_key, colophon_workspace_id, project_key, title, status, thread_id, provider,
                     checkout, branch, repo, files_json, synced, pending_sync_json,
                     created_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

    def values(label: str) -> tuple[object, ...]:
        return (
            label,
            "",
            "",
            "",
            "legacy",
            "in_progress",
            "author",
            "codex",
            "root",
            "main",
            repo.name,
            '["item"]',
            0,
            "[]",
            1,
            1,
        )

    with work.open_db(config, repo, write=True) as db:
        if any(
            row["name"] == "scope_json"
            for row in db.execute("PRAGMA table_info(work_items)")
        ):
            db.execute("ALTER TABLE work_items DROP COLUMN scope_json")
        db.execute(old_insert, values("old"))
    state = work.status_work(config, repo, WRITER, include_remote=False)
    assert state["local_items"][0]["scope"] == {}
    with work.open_db(config, repo) as db:
        assert all(
            row["name"] != "scope_json"
            for row in db.execute("PRAGMA table_info(work_items)")
        )
    with work.open_db(config, repo, write=True) as db:
        db.execute(old_insert, values("other-build"))
        assert [
            row["scope_json"] for row in db.execute("SELECT scope_json FROM work_items")
        ] == ["{}", "{}"]


def test_rebind_retains_all_sources_and_expands_paths(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    feature = tmp_path / "feature"
    git(repo, "worktree", "add", "-qb", "topic", str(feature))
    first = work.start_work(
        config,
        feature,
        WRITER,
        title="feature",
        ticket_key="EX-1",
        raw_files=["item"],
        offline=True,
    )
    again = work.start_work(
        config,
        repo,
        WRITER,
        title="feature",
        ticket_key="EX-1",
        raw_files=["other"],
        offline=True,
    )
    assert first["item"]["id"] == again["item"]["id"]
    item = again["item"]
    assert item["files"] == ["item", "other"]
    assert {source["checkout"] for source in item["scope"]["repo"]} == {
        str(feature),
        str(repo),
    }
    assert item["scope"]["repo"][0]["branch"] == "topic"


def test_status_displays_unverified_reason_without_listing_it_as_active(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = init(tmp_path / "repo")
    wid = start(config, repo, "item")
    outcome = work.done_work(
        config,
        repo,
        WRITER,
        work_id=wid,
        require_proof=True,
        unverified_close=True,
        unverified_reason="discarded experiment",
    )
    assert outcome["status"] == "closed_unverified", outcome
    status = work.status_work(config, repo, WRITER, include_remote=False)
    assert not status["local_items"]
    assert status["closed_unverified"][0]["reason"] == "discarded experiment"


def test_verification_and_submission_expand_scope_without_rebinding(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "main"
    init(ws / "api")
    site = init(ws / "web")
    wid = start(config, ws, "api/item")
    (site / "verified.md").write_text("verify")
    (site / "submitted.md").write_text("submit")
    work.verify_work(
        config, ws, WRITER, work_id=wid, raw_paths=["web/verified.md"], run_tests=False
    )
    first = work.status_work(config, ws, WRITER, include_remote=False)["local_items"][0]
    assert set(first["scope"]) == {"api", "web"}
    assert first["files"] == ["api/item", "web/verified.md"]
    submitted = work.submit_work(
        config, ws, WRITER, work_id=wid, raw_paths=["web/submitted.md"]
    )
    assert submitted["ok"], submitted
    final = work.status_work(config, ws, WRITER, include_remote=False)["local_items"][0]
    assert final["files"] == ["api/item", "web/submitted.md", "web/verified.md"]
    assert final["scope"] == first["scope"]
