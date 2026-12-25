"""Terminal work decisions on local temporary repositories, without remote ticket calls."""

import json
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import (
    colophon_tickets,
    merge_preview,
    paths,
    radar,
    telemetry,
    work,
)
from harness_core.errors import HarnessError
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
        ("parity_item_dirty", "web"),
    ], result
    assert result["issues"][-1]["paths"] == ["web/item"]
    assert result["work_elsewhere"][0].why == "gone"
    assert result["warnings"]


def test_projection_cost_for_one_and_a_thousand_paths(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    import sqlite3
    import subprocess

    from harness_core import work_scope

    counts: dict[tuple[int, int], int] = {}
    statements: list[str] = []
    sizes: set[int] = set()
    connect = sqlite3.connect

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    ws = tmp_path / "group"
    for size in (1, 10):
        for i in range(0 if size == 1 else 1, size):
            init(ws / f"member-{i}")
        with radar.open_db(config, ws, write=True):
            pass
        for count in (1, 1000):
            names = [f"member-{i}/file-{j}" for i in range(size) for j in range(count)]
            for name in names:
                (ws / name).write_text(name)
            statements.clear()
            with (
                patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs,
                patch.object(sqlite3, "connect", trace),
            ):
                scope = work_scope.bind(ws, names)
                result = work_scope.close_projection(
                    config, ws, {"files": names, "scope": scope}
                )
            assert not result["ok"]
            assert sorted(
                p for issue in result["issues"] for p in issue["paths"]
            ) == sorted(names)
            counts[size, count] = runs.call_count
            sizes.add(len(statements))
    print("SQL statements per projection", sizes)
    assert len(sizes) == 1 and 0 not in sizes
    print("Git calls by repository count and paths per repository", counts)
    assert counts[1, 1] == counts[1, 1000]
    assert counts[10, 1] == counts[10, 1000] == 10 * counts[1, 1]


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
    api = init(ws / "api")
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

    def handed_in(commit: str) -> dict[str, Any]:
        """The same checkouts and branches. What is committed there has its commit, unfinished edits have none."""
        (source,) = first["scope"]["api"]
        assert source["commit"] == "" and first["scope"]["web"][0]["commit"] == ""
        return {**first["scope"], "api": [{**source, "commit": commit}]}

    # The whole item is handed in, whichever of its files the command names.
    assert final["scope"] == handed_in(git(api, "rev-parse", "HEAD").decode().strip())
    # So the next hand-in is of the commit that is there by then.
    newer = change(api, "newer")
    again = work.submit_work(
        config, ws, WRITER, work_id=wid, raw_paths=["web/submitted.md"]
    )
    assert again["ok"], again
    last = work.status_work(config, ws, WRITER, include_remote=False)["local_items"][0]
    assert last["scope"] == handed_in(newer)


def change(repo: Path, text: str, name: str = "item") -> str:
    (repo / name).write_text(text)
    git(repo, "add", "--", name)
    git(repo, "commit", "-qm", text)
    return git(repo, "rev-parse", "HEAD").decode().strip()


def remote(tmp_path: Path) -> Path:
    root = init(tmp_path / "repo")
    git(root, "remote", "add", "origin", str(tmp_path / "offline"))
    return root


def saved(config: paths.HarnessPaths, root: Path) -> tuple[object, ...]:
    with work.open_db(config, root) as db:
        item = tuple(db.execute("SELECT * FROM work_items").fetchone())
        events = db.execute("SELECT count(*) FROM work_events").fetchone()[0]
    return item, events, radar.active_claims(config, root)[0]


def test_a_missing_unsubmitted_source_is_not_the_root(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    tip = change(linked, "lost")
    git(root, "worktree", "remove", "--", str(linked))
    git(root, "branch", "-D", "topic")
    assert git(root, "rev-parse", LINE).decode().strip() != tip
    result = work.done_work(config, root, WRITER, work_id=wid, on_screen=True)
    assert result["ok"] and not result["certified"]
    assert result["decision"]["certification"]["state"] == "verified"
    assert "source_gone" in str(result["decision"]["certification"])
    assert "topic" in str(result["decision"]["certification"])
    assert tip not in str(result["decision"]["parity"]["commits"])


def test_a_recorded_line_survives_a_switch_and_never_falls_back(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    import shlex

    root = init(tmp_path / "shared repo")
    # Use this local fixture as the fetch source too. No server or network.
    git(root, "remote", "add", "origin", str(root))
    stage = "refs/remotes/origin/stage"
    git(root, "update-ref", stage, "HEAD")
    git(root, "branch", "--set-upstream-to=origin/stage", "main")
    settings = root / ".harness.toml"
    settings.write_text(
        '[land.environments.stage]\nbase_url = "https://app.example.org"\n'
        'require_deployed_on = ["origin/stage"]\n'
    )
    wid = start(config, root, "item")
    tip = change(root, "applied")
    work.await_deployment(
        config,
        root,
        WRITER,
        work_id=wid,
        landed_sha=tip,
        landed_repo=root.name,
        environment="stage",
    )
    assert work.get_contract_spec(config, root, WRITER, work_id=wid)["item"][
        "landed_on"
    ] == {root.name: stage}

    # The checkout now follows another line, which already has the commit.
    git(root, "update-ref", LINE, tip)
    git(root, "branch", "--set-upstream-to=origin/main", "main")
    settings.write_text('[parity.repos]\n"shared repo" = "origin/main"\n')

    def close():
        return work.land_work(
            config, root, WRITER, work_id=wid, landed_sha=tip, on_screen=True
        )

    before = saved(config, root)
    refused = close()
    assert not refused["ok"], refused["status"]
    assert stage in str(refused["reasons"]) and "HEAD:refs/heads/stage" in str(
        refused["reasons"]
    )
    git(root, "checkout", "-q", "--detach")
    git(root, "update-ref", "-d", stage)
    missing = close()
    assert not missing["ok"] and saved(config, root) == before
    (issue,) = missing["decision"]["parity"]["issues"]
    assert issue["code"] == "parity_line_missing" and stage in issue["message"]
    assert shlex.split(issue["next_command"]) == [
        "git",
        "-C",
        str(root),
        "fetch",
        "origin",
        f"refs/heads/stage:{stage}",
    ]
    command = next(part for part in issue["message"].split("`") if "<new-name>" in part)
    git(root, "branch", "release", tip)
    words = shlex.split(command.replace("<new-name>", "release"))
    assert words == ["git", "-C", str(root), "fetch", "origin", f"release:{stage}"]
    git(root, *words[1:])
    assert git(root, "rev-parse", stage).decode().strip() == tip
    assert close()["ok"]


def test_a_topic_created_in_the_root_is_still_the_source(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    wid = start(config, root, "item")
    tip = change(root, "only local")
    git(root, "switch", "-q", "main")
    result = work.done_work(config, root, WRITER, work_id=wid, on_screen=True)
    assert not result["ok"], result["status"]
    assert tip in str(result["reasons"]) and "feature" in str(result["reasons"])
    assert "push origin" not in str(result["decision"]["parity"])
    git(root, "merge", "--ff-only", "feature")
    git(root, "update-ref", LINE, tip)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]
    assert git(root, "branch", "--list", "feature")


def test_a_peers_edit_neither_hides_nor_blocks_publication(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    tip = change(root, "not published")
    submit(config, root, wid)
    (root / "unrelated").write_text("another owner")
    before = saved(config, root)
    result = work.done_work(config, root, WRITER, work_id=wid, on_screen=True)
    assert not result["ok"], result["status"]
    assert saved(config, root) == before
    assert tip in str(result["reasons"]) and "push origin" in str(
        result["decision"]["parity"]
    )
    git(root, "update-ref", LINE, tip)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]
    assert (root / "unrelated").read_text() == "another owner"


def test_a_retained_replay_needs_the_exact_landed_pair(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import land

    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    source = change(linked, "feature")
    change(root, "advance", "other")
    git(root, "update-ref", LINE, "HEAD")
    result = land.land_branch(config, root, WRITER, "topic", apply=True, cleanup=False)
    assert result["ok"], result
    tip = result["landed_sha"]
    assert source != tip and git(root, "rev-parse", "HEAD").decode().strip() == tip
    assert not work.land_work(config, root, WRITER, work_id=wid, landed_sha=tip)["ok"]
    git(root, "update-ref", LINE, tip)
    closed = work.land_work(
        config, root, WRITER, work_id=wid, landed_sha=tip, on_screen=True
    )
    assert closed["ok"], closed["reasons"]
    assert linked.exists() and git(root, "branch", "--list", "topic")


def test_an_old_sha_cannot_mask_an_unpublished_root_commit(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    old = git(root, "rev-parse", "HEAD").decode().strip()
    tip = change(root, "first")
    refused = work.land_work(
        config, root, WRITER, work_id=wid, landed_sha=old, on_screen=True
    )
    assert not refused["ok"] and tip in str(refused["reasons"])
    # The result on the line can be a squash. Only the matching named tree counts.
    squash = (
        git(root, "commit-tree", "HEAD^{tree}", "-p", old, "-m", "squashed")
        .decode()
        .strip()
    )
    git(root, "update-ref", LINE, squash)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


def test_a_submission_outlives_the_source_and_rejects_an_older_sha(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    tip = change(linked, "submitted")
    assert work.submit_work(config, linked, WRITER, work_id=wid, raw_paths=["item"])[
        "ok"
    ]
    git(root, "worktree", "remove", "--", str(linked))
    git(root, "branch", "-D", "topic")
    # Removing a folder cannot let a hand-in from the unchanged root
    # silently discard the one commit that still identifies the work.
    before = saved(config, root)
    with pytest.raises(
        work.LocalRefusal, match="item_source_unclear"
    ) as refused_submit:
        work.submit_work(config, root, WRITER, work_id=wid, publish_comment=False)
    said = refused_submit.value.said
    assert tip in said and saved(config, root) == before
    assert "merge -s ours" in said and "are then no longer asked for" in said
    old = git(root, "rev-parse", "HEAD").decode().strip()
    refused = work.land_work(config, root, WRITER, work_id=wid, landed_sha=old)
    assert not refused["ok"] and tip in str(refused["reasons"])
    git(root, "update-ref", LINE, tip)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


def test_only_the_item_paths_block_and_no_resource_is_released(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import locks

    root = remote(tmp_path)
    wid = work.start_work(
        config,
        root,
        WRITER,
        title="move",
        raw_files=["item", "new"],
        ticket_key="EX-1",
        offline=True,
    )["item"]["id"]
    git(root, "mv", "item", "new")
    (root / "elsewhere").write_text("held")
    locks.acquire_lock(config, root, WRITER, "test-slot")
    before = saved(config, root)
    with patch.object(
        colophon_tickets,
        "whoami",
        side_effect=AssertionError("contacted a ticket service"),
    ):
        result = work.done_work(config, root, WRITER, work_id=wid, on_screen=True)
    assert not result["ok"] and saved(config, root) == before
    assert locks.list_locks(config, root)
    (issue,) = result["decision"]["parity"]["issues"]
    assert issue["code"] == "parity_item_dirty" and issue["paths"] == ["item", "new"]
    assert "status --short" in issue["next_command"]
    abandoned = work.done_work(
        config,
        root,
        WRITER,
        work_id=wid,
        unverified_close=True,
        unverified_reason="discarded experiment",
    )
    assert abandoned["status"] == "closed_unverified" and not abandoned["certified"]


@pytest.mark.parametrize("later", [False, True], ids=["this commit", "a later one"])
@pytest.mark.usefixtures("candidate_enabled")
def test_a_published_pair_answers_for_that_commit_and_gives_no_right_to_remove(
    config: paths.HarnessPaths, tmp_path: Path, later: bool
) -> None:
    from harness_core import land, landings

    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    source = change(linked, "feature")
    change(root, "advance", "other")
    onto = git(root, "rev-parse", "HEAD").decode().strip()
    # Combined with others and pushed: no landing here has made this commit.
    comes = land.plan(root, onto, source)
    tip, _ = land.prepare(root, comes)
    git(root, "merge", "-q", "--ff-only", tip)
    git(root, "update-ref", LINE, tip)
    if later:
        source = change(linked, "second")

    def close() -> dict[str, Any]:
        return work.land_work(
            config, root, WRITER, work_id=wid, landed_sha=tip, on_screen=True
        )

    if later:
        refused = work.done_work(config, root, WRITER, work_id=wid)
        assert not refused["ok"] and source in str(refused["reasons"])
    with radar.open_db(config, root, write=True) as db:
        kept = list(db.execute("SELECT key,value FROM meta ORDER BY key").fetchall())
        pair = landings.Published(comes.source, tip, onto, "origin/main")
        landings.publish(db, root.name, [pair])
        assert list(db.execute("SELECT key,value FROM meta ORDER BY key")) == kept
        found = landings.read(db, [root.name])[root.name]
    assert not found.landed and found.became(comes.source) == [tip]
    report = land.land_branch(config, root, WRITER, "topic", apply=not later)
    if later:
        # What came with the combined line is left out, and only the rest comes in.
        assert (report["verdict"], report["ahead"]) == ("READY", 1), report
        # Whoever names the published commit means it. What stays outside is said.
        assert source in left_outside(close())
        return
    assert (report["verdict"], report["ok"]) == ("UP_TO_DATE", True), report
    assert (
        f"topic was published as {tip[:12]} and not landed here, so it stays. Review it"
        " with checkout-audit." in report["warnings"]
    )
    assert linked.is_dir() and git(root, "branch", "--list", "topic")
    closed = close()
    assert closed["ok"], closed["reasons"]


def test_a_later_commit_on_the_retained_source_is_not_the_one_that_landed(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import land

    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    change(linked, "feature")
    applied = land.land_branch(config, root, WRITER, "topic", apply=True, cleanup=False)
    assert applied["ok"], applied
    git(root, "update-ref", LINE, "HEAD")
    tip = change(linked, "second")
    result = work.land_work(
        config, root, WRITER, work_id=wid, landed_sha=applied["landed_sha"]
    )
    assert result["ok"], result["reasons"]
    assert git(linked, "rev-parse", "HEAD").decode().strip() == tip


def test_an_unrelated_path_in_a_linked_caller_does_not_hide_its_tip(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    tip = change(linked, "linked")
    (linked / "other").write_text("other")
    result = work.done_work(config, linked, WRITER, work_id=wid)
    assert not result["ok"] and tip in str(result["reasons"])


def test_local_only_close_still_needs_no_submit(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = init(tmp_path / "local")
    git(root, "update-ref", "-d", LINE)
    wid = start(config, root, "item")
    change(root, "local")
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize("name", ["item", "helper"])
def test_without_a_line_every_place_is_compared_with_what_is_judged(
    config: paths.HarnessPaths, tmp_path: Path, name: str
) -> None:
    root = init(tmp_path / "local")
    git(root, "update-ref", "-d", LINE)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, root, "item")
    tip = change(linked, "only there", name)
    work.verify_work(
        config, linked, WRITER, work_id=wid, raw_paths=["item"], run_tests=False
    )
    closed = work.done_work(config, root, WRITER, work_id=wid)
    if name == "item":
        assert not closed["ok"] and tip in str(closed["reasons"])
        git(root, "merge", "-q", "--ff-only", "topic")
        closed = work.done_work(config, root, WRITER, work_id=wid)
        assert closed["ok"] and not closed["decision"]["parity"]["work_elsewhere"]
    else:
        said = left_outside(closed)
        assert f"{tip} has changes that this commit does not have: 'helper'" in said
        # There is nowhere to publish it.
        why = " ".join(closed["decision"]["certification"]["reasons"])
        assert "bring all of it into one checkout" in why and "publish" not in why


def test_a_fileless_item_does_not_inherit_the_repositories_work(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root)
    change(root, "unrelated")
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize("submitted", [True, False])
def test_an_unrelated_local_commit_points_to_the_items_published_result(
    config: paths.HarnessPaths,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    submitted: bool,
) -> None:
    import harness_cli

    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    ws = tmp_path / "shared folder"
    repo = init(ws / "api")
    init(ws / "web")
    git(repo, "remote", "add", "origin", str(tmp_path / "offline"))
    files = ["api/item", "web/item"]
    wid = start(config, ws, *files)
    mine = change(repo, "published")
    if submitted:
        assert work.submit_work(config, ws, WRITER, work_id=wid, raw_paths=files)["ok"]
    git(repo, "update-ref", LINE, mine)
    other = change(repo, "local", "elsewhere")
    capsys.readouterr()
    assert harness_cli.main(["work", "done", wid, "--workspace", str(ws)]) == 0, (
        capsys.readouterr()
    )
    assert "push origin" not in capsys.readouterr().out
    assert (
        work.get_contract_spec(config, ws, WRITER, work_id=wid)["item"]["status"]
        == "done"
    )
    assert git(repo, "rev-parse", LINE).decode().strip() == mine
    assert git(repo, "rev-parse", "HEAD").decode().strip() == other


@pytest.mark.usefixtures("candidate_enabled")
def test_the_member_chosen_for_proof_follows_the_submission_and_its_release(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import landings, work_scope

    root = remote(tmp_path)
    wid = start(config, root, "item")
    git(root, "switch", "-qc", "feature")
    source = change(root, "submitted")
    submitted = work.submit_work(config, root, WRITER, work_id=wid, raw_paths=["item"])
    assert submitted["ok"]
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    change(root, "next")
    git(root, "switch", "-q", "main")
    onto = change(root, "another", "other")
    release = change(root, "submitted")
    assert release != source
    with radar.open_db(config, root, write=True) as db:
        landings.publish(
            db, root.name, [landings.Published(source, release, onto, LINE)]
        )
    # A combined build might never be released. Merely having its ID proves nothing.
    assert work_scope.results(config, root, item, {}) == {root.name: source}
    git(root, "update-ref", LINE, release)
    assert work_scope.results(config, root, item, {}) == {root.name: release}
    assert work_scope.results(config, root, item, {root.name: onto}) == {}


def test_only_the_item_landed_can_use_a_record_for_a_gone_branch(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import landings, work_scope

    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    wid = start(config, root, "item")
    source = change(root, "feature")
    git(root, "switch", "-q", "main")
    git(root, "branch", "-D", "feature")
    result = change(root, "landed")
    git(root, "update-ref", LINE, result)
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    row = landings.Landing(
        "feature",
        result,
        source,
        ["feature"],
        line=LINE,
        work_id=wid,
        branch="feature",
        applied=True,
    )
    with radar.open_db(config, root, write=True) as db:
        landings.remember(db, root.name, row)
    assert work_scope.results(config, root, item, {}) == {root.name: result}
    assert work_scope.results(config, root, {**item, "id": "another"}, {}) == {}


def left_outside(closed: dict[str, Any]) -> str:
    """What a close says that it leaves outside, where it goes through and certifies nothing."""
    assert closed["ok"] and not closed["certified"], closed["reasons"]
    decision = closed["decision"]
    reasons = [r.partition(":")[0] for r in decision["certification"]["reasons"]]
    assert "work_elsewhere" in reasons, reasons
    return " ".join(
        w["message"]
        for w in decision["parity"]["warnings"]
        if w["code"] == "parity_work_elsewhere"
    )


def with_ticket(
    config: paths.HarnessPaths, at: Path, actor: radar.Actor = WRITER
) -> str:
    """Start the item of a ticket, go on with it, or open it again where it is closed."""
    return work.start_work(
        config,
        at,
        actor,
        title="update a path",
        ticket_key="ABC-1",
        raw_files=["item"],
        offline=True,
    )["item"]["id"]


def submit(config: paths.HarnessPaths, root: Path, wid: str, *names: str) -> None:
    result = work.submit_work(
        config,
        root,
        WRITER,
        work_id=wid,
        raw_paths=names or ["item"],
        publish_comment=False,
    )
    assert result["ok"], result["reasons"]


@pytest.mark.parametrize("gone", [False, True])
def test_tests_on_an_ancestor_cannot_publish_the_source(
    config: paths.HarnessPaths, tmp_path: Path, gone: bool
) -> None:
    import sys

    ws = tmp_path / "shared"
    root = init(ws / "api")
    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (root / ".git/info/exclude").write_text(".venv\n")
    (ws / ".harness.toml").write_text(
        '[verify.mappings]\n"api/a.txt"=["api/common.py"]\n[verify.commands.api]\npytest=[".venv/bin/python","-m","pytest","-q"]\n'
    )
    (root / "common.py").write_text("def test_local():\n    assert True\n")
    (root / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n")
    git(root, "add", "--", "common.py", "pytest.ini")
    old = change(root, "before", "a.txt")
    git(root, "update-ref", LINE, old)
    git(root, "switch", "-qc", "feature")
    wid = start(config, ws, "api/a.txt")
    work.define_contract(
        config,
        ws,
        WRITER,
        work_id=wid,
        criteria=[{"code": "AC-1", "text": "Checks pass", "proof_class": "test"}],
    )
    tip = change(root, "never published", "a.txt")
    git(root, "switch", "-q", "main")
    if gone:
        git(root, "branch", "-D", "feature")
    verified = work.verify_work(config, ws, WRITER, work_id=wid, use_cache=False)
    assert verified["ok"] and verified["verify"]["receipt"]["run_tests"], verified[
        "verify"
    ]
    before = saved(config, ws)
    refused = work.land_work(config, ws, WRITER, work_id=wid, landed_sha=old)
    if gone:
        assert refused["ok"] and not refused["decision"]["parity"]["work_elsewhere"]
        return
    assert (
        not refused["ok"]
        and saved(config, ws) == before
        and tip in str(refused["reasons"])
    )
    git(root, "update-ref", LINE, tip)
    decided = work.done_work(config, ws, WRITER, work_id=wid, on_screen=True)
    assert decided["ok"] and not decided["certified"]
    assert decided["decision"]["certification"]["state"] == "verified"
    assert "work_elsewhere" in str(decided["decision"]["certification"])
    assert decided["decision"]["parity"]["commits"] == {"api": old}


@pytest.mark.parametrize(
    "later", ["dirty", "committed", "diverged", "revert", "second item"]
)
def test_a_published_hand_in_is_independent_of_later_work(
    config: paths.HarnessPaths, tmp_path: Path, later: str
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    mine = change(root, "mine")
    submit(config, root, wid)
    git(root, "update-ref", LINE, mine)
    if later == "dirty":
        (root / "item").write_text("another draft")
    elif later == "diverged":
        git(root, "switch", "-qc", "elsewhere")
        change(root, "advance", "remote")
        git(root, "update-ref", LINE, "HEAD")
        git(root, "switch", "-q", "main")
        change(root, "other", "peer")
    elif later == "revert":
        change(root, "initial")
        git(root, "update-ref", LINE, "HEAD")
    elif later == "second item":
        other = work.start_work(
            config, root, WRITER, title="other", raw_files=["item"], offline=True
        )["item"]["id"]
        change(root, "later")
        submit(config, root, other)
        assert not work.done_work(config, root, WRITER, work_id=other)["ok"]
    else:
        change(root, "peer")
    closed = work.done_work(config, root, WRITER, work_id=wid)
    assert closed["ok"], closed["reasons"]
    assert closed["decision"]["parity"]["commits"] == {"repo": mine}
    if later == "revert":
        assert "parity_item_changed_since" in str(
            closed["decision"]["parity"]["warnings"]
        )


@pytest.mark.parametrize("dirty", [True, False])
def test_resubmission_replaces_the_old_result_even_when_dirty(
    config: paths.HarnessPaths, tmp_path: Path, dirty: bool
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    first = change(root, "first")
    submit(config, root, wid)
    git(root, "update-ref", LINE, first)
    (root / "item").write_text("fix")
    fixed = "" if dirty else change(root, "fix")
    submit(config, root, wid)
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    assert item["scope"]["repo"][0]["commit"] == fixed
    if dirty:
        assert not work.done_work(config, root, WRITER, work_id=wid)["ok"]
        fixed = change(root, "fix")
    else:
        older = work.land_work(config, root, WRITER, work_id=wid, landed_sha=first)
        assert not older["ok"] and fixed in str(older["reasons"])
    git(root, "update-ref", LINE, fixed)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize("since", ["open", "committed", "published", "thrown away"])
def test_a_commit_that_is_older_than_the_last_hand_in_certifies_nothing(
    config: paths.HarnessPaths, tmp_path: Path, since: str
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    first = change(root, "first")
    submit(config, root, wid)
    git(root, "update-ref", LINE, first)
    (root / "item").write_text("fix")
    submit(config, root, wid)
    if since == "thrown away":
        git(root, "checkout", "-q", "--", "item")
    elif since != "open":
        change(root, "fix")
        if since == "published":
            git(root, "update-ref", LINE, "HEAD")
    said = left_outside(
        work.land_work(config, root, WRITER, work_id=wid, landed_sha=first)
    )
    assert "The last hand-in names no commit" in said


@pytest.mark.parametrize("first", ["unverified", "with nothing done"])
def test_a_second_close_asks_what_the_first_one_asked(
    config: paths.HarnessPaths, tmp_path: Path, first: str
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    how: dict[str, Any] = {}
    if first == "unverified":
        change(root, "never published")
        how = {"unverified_close": True, "unverified_reason": "given up"}
        assert not work.done_work(config, root, WRITER, work_id=wid)["ok"]
    assert work.done_work(config, root, WRITER, work_id=wid, **how)["ok"]
    if first != "unverified":
        change(root, "after the close")
    tip = git(root, "rev-parse", "HEAD").decode().strip()
    before = saved(config, root)
    again = work.done_work(config, root, WRITER, work_id=wid)
    assert not again["ok"] and tip in str(again["reasons"])
    status = "closed_unverified" if first == "unverified" else "done"
    assert again["reasons"][-1] == f"{wid} stays closed as it was: {status}."
    assert saved(config, root) == before
    git(root, "update-ref", LINE, tip)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize("after", ["committed", "handed in", "has no ticket"])
def test_a_hand_in_without_a_commit_counts_until_the_item_is_opened_again(
    config: paths.HarnessPaths, tmp_path: Path, after: str
) -> None:
    root = remote(tmp_path)
    ticket = after != "has no ticket"
    wid = with_ticket(config, root) if ticket else start(config, root, "item")
    first = change(root, "first")
    git(root, "update-ref", LINE, first)
    (root / "item").write_text("fix")
    submit(config, root, wid)
    git(root, "checkout", "-q", "--", "item")
    # Somebody goes on with it. It was open, so what was said of it still counts.
    assert not ticket or with_ticket(config, root) == wid
    way = ""
    # The same command again is no new hand-in.
    for _ in range(2):
        closed = work.land_work(config, root, WRITER, work_id=wid, landed_sha=first)
        assert "The last hand-in names no commit" in left_outside(closed)
        (way,) = [
            why
            for why in closed["decision"]["certification"]["reasons"]
            if why.startswith("work_elsewhere: ")
        ]
        assert "harness work land" not in way and "harness work submit" not in way
    if not ticket:
        assert "start a fresh item for its files" in way
        return
    assert "`harness work start --ticket ABC-1`" in way
    assert with_ticket(config, root) == wid
    if after == "handed in":
        submit(config, root, wid)
        closed = work.done_work(config, root, WRITER, work_id=wid)
    else:
        git(root, "update-ref", LINE, fixed := change(root, "fix"))
        closed = work.land_work(config, root, WRITER, work_id=wid, landed_sha=fixed)
    assert closed["ok"] and not closed["decision"]["parity"]["work_elsewhere"]


# What was said of an item, one after the other, and which commit a close that names none
# judges then. All of them are published. The last one is judged as it lies: nobody named it.
LAST_SAID = {
    "closed by another commit than the one handed in, then closed again": (
        "commit, hand in, commit, name, commit, close, commit",
        1,
    ),
    "opened again": (
        "commit, land cut off, commit, land, commit, hand in, commit, name, start, commit",
        -1,
    ),
    "opened again and landed": (
        "commit, hand in, close, start, commit, land, commit",
        1,
    ),
    # 6731eaba writes down no commit. It leaves the one that this version wrote.
    "handed in and landed under 6731eaba": (
        "commit, hand in, as 6731eaba, land as 6731eaba, commit",
        -1,
    ),
    "opened again and handed in under 6731eaba": (
        "commit, land, close, start as 6731eaba, commit, hand in as 6731eaba, commit",
        -1,
    ),
    "opened again under 6731eaba, then handed in": (
        "commit, hand in, close, start as 6731eaba, commit, hand in, commit",
        1,
    ),
    "opened again under 6731eaba, then landed": (
        "commit, hand in, close, start as 6731eaba, commit, land, commit",
        1,
    ),
}


@pytest.mark.usefixtures("compared_once")
@pytest.mark.parametrize("name", LAST_SAID)
def test_a_close_judges_what_was_said_last(
    config: paths.HarnessPaths, tmp_path: Path, name: str
) -> None:
    from harness_core import landings

    root = remote(tmp_path)
    wid = with_ticket(config, root)
    said, expected = LAST_SAID[name]
    commits: list[str] = []

    def stored(*changes: str) -> tuple[int, str]:
        with work.open_db(config, root, write=True) as db:
            for sql in changes:
                db.execute(sql)
            asked = "SELECT version, scope_json FROM work_items"
            return tuple(db.execute(asked).fetchone())

    def close(sha: str = "") -> str:
        done = work.land_work(config, root, WRITER, work_id=wid, landed_sha=sha)
        assert done["ok"], done["reasons"]
        return done["decision"]["parity"]["commits"]["repo"]

    for step in said.split(", "):
        version, before = stored()
        if step == "commit":
            name = f"part {len(commits)}" if commits else "item"
            commits.append(change(root, "work", name))
            git(root, "update-ref", LINE, "HEAD")
        elif step.startswith("hand in"):
            submit(config, root, wid)
        elif step in ("name", "close"):
            close(commits[-1] if step == "name" else "")
        elif step.startswith("start"):
            assert with_ticket(config, root) == wid
        elif step == "as 6731eaba":
            stored(
                "UPDATE work_items SET scope_json=json_set(scope_json,'$.repo[0].commit','')",
                "UPDATE work_events SET meta_json='{}'",
            )
        elif step == "land as 6731eaba":
            row = json.dumps(["main", commits[-1], commits[-1], ["main"]])
            with radar.open_db(config, root, write=True) as db:
                db.execute("INSERT INTO meta VALUES('last_apply:repo',?)", (row,))
        else:
            tip, names = commits[-1], ["main", "refs/heads/main", str(root)]
            row = landings.Landing(
                "main", tip, tip, names, line=LINE, work_id=wid, applied=True
            )
            with radar.open_db(config, root, write=True) as db:
                landings.remember(db, "repo", row)
            judged = {"work_id": wid, "item_version": version}
            if step == "land":
                assert work.remember_integrated(
                    config, root, judged, repo="repo", source="main", commit=tip
                )
        if step.endswith("in as 6731eaba") or step == "start as 6731eaba":
            stored(
                f"UPDATE work_items SET scope_json='{before}'",
                "UPDATE work_events SET meta_json='{}'"
                " WHERE id=(SELECT max(id) FROM work_events)",
            )
    assert commits.index(close()) == expected % len(commits)


def test_a_close_after_a_named_commit_leaves_the_same_outside(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    git(root, "update-ref", LINE, first := change(root, "first"))
    tip = change(root, "never published")
    named = work.land_work(config, root, WRITER, work_id=wid, landed_sha=first)
    again = work.done_work(config, root, WRITER, work_id=wid)
    assert tip in left_outside(named) and left_outside(again) == left_outside(named)


def test_an_item_that_is_opened_again_starts_with_nothing_said(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    fork = git(root, "rev-parse", "HEAD").decode().strip()
    wid = with_ticket(config, root)
    first = change(root, "first")
    submit(config, root, wid)
    # It waited for a deployment, and the line it was landed on was kept with it.
    stage = "refs/remotes/origin/stage"
    git(root, "update-ref", stage, first)
    with work.open_db(config, root, write=True) as db:
        kept = json.dumps({"repo": stage})
        db.execute("UPDATE work_items SET landed_on_json=?", (kept,))
    assert work.land_work(config, root, WRITER, work_id=wid, landed_sha=first)["ok"]
    assert with_ticket(config, root) == wid
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    assert not (item["landed_on"] or item["landed_sha"])
    # The first round took a wrong way. The second one begins where that one began.
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked), fork)
    second = change(linked, "second")
    submit(config, linked, wid)
    git(root, "update-ref", LINE, second)
    closed = work.done_work(config, linked, WRITER, work_id=wid)
    assert closed["decision"]["parity"]["commits"] == {"repo": second}
    assert "stage" not in str(closed["reasons"])


@pytest.mark.usefixtures("compared_once")
@pytest.mark.parametrize(
    ("after", "refused"), [(1, "work_item_thread_mismatch"), (2, "work_item_changed")]
)
def test_a_closed_item_that_is_opened_during_a_close_stays_open(
    config: paths.HarnessPaths, tmp_path: Path, after: int, refused: str
) -> None:
    """Two agents. One closes it once more, the other one starts it while that is judged."""
    root = remote(tmp_path)
    wid = with_ticket(config, root)
    git(root, "update-ref", LINE, change(root, "first"))
    submit(config, root, wid)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]
    decide, asked = work.evaluate_completion_decision, list[int]()
    other = radar.Actor("other", "claudeAgent", True)

    def meanwhile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        decision = decide(*args, **kwargs)
        asked.append(1)
        if len(asked) == after:
            assert with_ticket(config, root, other) == wid
        return decision

    with (
        patch.object(work, "evaluate_completion_decision", meanwhile),
        pytest.raises(HarnessError) as stopped,
    ):
        work.done_work(config, root, WRITER, work_id=wid)
    assert stopped.value.code == refused
    item = work.get_contract_spec(config, root, other, work_id=wid)["item"]
    assert (item["status"], item["thread_id"]) == ("in_progress", "other")
    git(root, "update-ref", LINE, second := change(root, "second"))
    closed = work.done_work(config, root, other, work_id=wid)
    assert closed["decision"]["parity"]["commits"] == {"repo": second}


# What was open at the hand-in, whether the run it rested on is known, whether its folder
# is still there, and what the close says of it.
OLDER_HAND_INS = {
    "all committed, then squashed": ("", True, False, ""),
    "a fix was open": ("fix", True, False, "The last hand-in names no commit"),
    "nobody knows, the folder is gone": ("", False, False, "An older version took"),
    "nobody knows, the folder is there": ("", False, True, ""),
}


@pytest.mark.parametrize("name", OLDER_HAND_INS)
def test_a_hand_in_that_an_older_version_took(
    config: paths.HarnessPaths, tmp_path: Path, name: str
) -> None:
    left_open, known, there, says = OLDER_HAND_INS[name]
    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    change(linked, "work")
    if left_open:
        (linked / "item").write_text(left_open)
    ran = work.verify_work(config, linked, WRITER, work_id=wid, run_tests=False)
    submit(config, linked, wid)
    receipt = ran["verify"]["receipt"]["receipt_id"] if known else ""
    with work.open_db(config, root, write=True) as db:
        # As that version wrote it.
        db.execute(
            "UPDATE work_events SET meta_json=? WHERE work_id=? AND kind='submit'",
            (json.dumps({"receipt_id": receipt, "review_ref": ""}), wid),
        )
        db.execute(
            "UPDATE work_items SET scope_json=json_set(scope_json,'$.repo[0].commit','') WHERE id=?",
            (wid,),
        )
    if not there:
        git(root, "worktree", "remove", "--force", str(linked))
        git(root, "branch", "-D", "topic")
    change(root, "a peer's", "other")
    git(root, "update-ref", LINE, squash := change(root, "work"))
    closed = work.land_work(config, root, WRITER, work_id=wid, landed_sha=squash)
    if says:
        assert says in left_outside(closed)
    else:
        assert closed["ok"] and not closed["decision"]["parity"]["work_elsewhere"]


def test_the_pushed_topic_cannot_certify_itself(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    wid = start(config, root, "item")
    tip = change(root, "feature")
    git(root, "update-ref", "refs/remotes/origin/feature", tip)
    git(root, "branch", "--set-upstream-to=origin/feature", "feature")
    result = work.done_work(config, root, WRITER, work_id=wid)
    assert not result["ok"] and LINE in str(result["reasons"])
    assert "push origin" not in str(result["reasons"])
    git(root, "update-ref", LINE, tip)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


def test_a_close_never_reads_status_of_an_unrelated_checkout(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import parity, work_scope

    root = remote(tmp_path)
    wid = start(config, root, "item")
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    for i in range(3):
        git(root, "worktree", "add", "-qb", f"peer-{i}", str(tmp_path / f"peer-{i}"))
    with patch.object(parity, "dirty_entries", wraps=parity.dirty_entries) as read:
        assert work_scope.close_projection(config, root, item)["ok"]
    assert [call.args[0] for call in read.call_args_list] == [root]


def test_an_external_squash_may_change_other_files_only(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    wid = start(config, root, "item")
    change(root, "mine")
    submit(config, root, wid)
    git(root, "switch", "-q", "main")
    git(root, "mv", "item", "successor")
    git(root, "commit", "-qm", "rename")
    git(root, "update-ref", LINE, "HEAD")
    assert not work.done_work(config, root, WRITER, work_id=wid)["ok"]
    change(root, "mine")
    git(root, "update-ref", LINE, "HEAD")
    result = work.done_work(config, root, WRITER, work_id=wid)
    assert result["ok"], result["reasons"]


def test_unrelated_commits_in_two_repositories_do_not_send_a_close_in_circles(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "shared"
    a, b = init(ws / "alpha"), init(ws / "beta")
    files = ["alpha/item", "beta/item"]
    wid = start(config, ws, *files)
    tips = {r.name: change(r, r.name) for r in (a, b)}
    submit(config, ws, wid, *files)
    git(a, "update-ref", LINE, "HEAD")
    refused = work.done_work(config, ws, WRITER, work_id=wid)
    assert not refused["ok"] and [
        i["repo"] for i in refused["decision"]["parity"]["issues"]
    ] == ["beta"]
    git(b, "update-ref", LINE, "HEAD")
    for repo in (a, b):
        change(repo, "another", "other")
    closed = work.done_work(config, ws, WRITER, work_id=wid)
    assert closed["ok"] and closed["decision"]["parity"]["commits"] == tips


@pytest.mark.parametrize("saved_tree", [True, False])
def test_a_named_published_commit_can_close_after_legacy_cleanup(
    config: paths.HarnessPaths, tmp_path: Path, saved_tree: bool
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    wid = start(config, root, "item")
    tip = change(root, "mine")
    if saved_tree:
        submit(config, root, wid)
    git(root, "switch", "-q", "main")
    git(root, "merge", "--ff-only", "feature")
    git(root, "branch", "-d", "feature")
    newer = change(root, "other")
    git(root, "update-ref", LINE, newer)
    # Both older versions stored only the source name and one overwritten last_apply.
    with work.open_db(config, root, write=True) as db:
        db.execute(
            "UPDATE work_items SET scope_json=json_set(scope_json,'$.repo[0].commit','') WHERE id=?",
            (wid,),
        )
    with radar.open_db(config, root, write=True) as db:
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            ("last_apply:repo", json.dumps(["second", newer, newer, ["second"]])),
        )
    result = work.land_work(
        config, root, WRITER, work_id=wid, landed_sha=tip if saved_tree else newer
    )
    assert result["ok"] and not result["decision"]["parity"]["work_elsewhere"]
    assert result["decision"]["parity"]["commits"] == {
        "repo": tip if saved_tree else newer
    }


def test_an_item_claim_does_not_authorize_pushing_an_unknown_commit(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    later = change(root, "somebody else")
    refused = work.done_work(config, root, WRITER, work_id=wid)
    assert not refused["ok"] and later in str(refused["reasons"])
    assert "push origin" not in str(refused["reasons"])
    assert "lead" in str(refused["reasons"])


def test_a_close_does_not_send_another_writer_to_push(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    tip = change(root, "unpublished")
    submit(config, root, wid)
    result = work.done_work(
        config,
        root,
        radar.Actor("peer", "codex", True),
        work_id=wid,
        allow_cross_thread=True,
    )
    assert not result["ok"] and "push origin" not in str(result["reasons"])
    assert "lead" in str(result["reasons"]) and tip in str(result["reasons"])


def test_an_older_named_commit_cannot_close_a_published_hand_in(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    old = git(root, "rev-parse", "HEAD").decode().strip()
    wid = start(config, root, "item")
    tip = change(root, "published")
    submit(config, root, wid)
    git(root, "update-ref", LINE, tip)
    result = work.land_work(config, root, WRITER, work_id=wid, landed_sha=old)
    assert not result["ok"] and tip in str(result["reasons"])


@pytest.mark.parametrize("asked", ["done", "old commit", "legacy", "published"])
def test_bound_work_in_a_second_folder_decides_the_close(
    config: paths.HarnessPaths, tmp_path: Path, asked: str
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    before = git(root, "rev-parse", "HEAD").decode().strip()
    linked = tmp_path / "second area"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    tip = change(linked, "only there")
    work.verify_work(
        config, linked, WRITER, work_id=wid, raw_paths=["item"], run_tests=False
    )
    if asked == "legacy":
        with work.open_db(config, root, write=True) as db:
            db.execute("UPDATE work_items SET status='submitted' WHERE id=?", (wid,))
    if asked == "published":
        git(root, "update-ref", LINE, tip)
        item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
        subject = work.close_subject(config, root, item)
        assert subject.commits == {"repo": before} and not subject.chosen
        assert [(p.why, p.commit) for p in subject.work_elsewhere] == [
            ("published", tip)
        ]
        closed = work.done_work(config, root, WRITER, work_id=wid)
        assert (
            closed["ok"] and closed["decision"]["certification"]["state"] == "verified"
        )
        assert "work_elsewhere" in str(closed["decision"]["certification"])
        return
    kept = saved(config, root)
    result = (
        work.land_work(config, root, WRITER, work_id=wid, landed_sha=before)
        if asked == "old commit"
        else work.done_work(config, root, WRITER, work_id=wid)
    )
    assert not result["ok"] and saved(config, root) == kept
    assert "feature" in str(result["reasons"]) and "work land" in str(result["reasons"])
    assert str(linked) in str(result["reasons"])


def test_wrong_folder_cannot_replace_the_work_at_submission(
    config: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import shlex

    import harness_cli

    root = remote(tmp_path)
    linked = tmp_path / "real source"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    wid = start(config, linked, "item")
    tip = change(linked, "new work")
    before = saved(config, root)
    capsys.readouterr()
    assert (
        harness_cli.main(
            [
                "work",
                "submit",
                wid,
                "--allow-cross-thread",
                "--no-comment",
                "--files=item",
                "--note=review changes",
                "--workspace",
                str(root),
            ]
        )
        != 0
    )
    answer = capsys.readouterr().out
    assert saved(config, root) == before and "feature" in answer
    command = next(
        text for text in answer.split("`") if text.startswith("harness work submit ")
    )
    words = shlex.split(command)
    assert str(linked) in command and wid in words
    assert {
        "--files=item",
        "--note=review changes",
        "--no-comment",
        "--allow-cross-thread",
    } <= set(words)
    assert harness_cli.main(words[1:]) == 0, capsys.readouterr()
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    assert item["scope"]["repo"][0]["commit"] == tip
    assert not work.done_work(config, root, WRITER, work_id=wid)["ok"]


def no_shared_memory(at: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """As on a Mac: no `/dev/shm`, and a link on the way to the temporary folder."""
    folder = at / "private/temporary"
    folder.mkdir(parents=True)
    (at / "var").symlink_to(at / "private")
    monkeypatch.setattr(merge_preview, "SCRATCH_ROOT", at / "missing")
    monkeypatch.setattr(tempfile, "tempdir", str(at / "var/temporary"))
    return folder


def test_without_shared_memory_a_hand_in_and_a_close_compare_as_ever(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = no_shared_memory(tmp_path, monkeypatch)
    root = remote(tmp_path)
    wid = start(config, root, "item")
    linked = tmp_path / "second area"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    tip = change(linked, "only there")
    with patch.object(merge_preview, "compare", wraps=merge_preview.compare) as asked:
        assert work.submit_work(
            config,
            linked,
            WRITER,
            work_id=wid,
            raw_paths=["item"],
            publish_comment=False,
        )["ok"]
        refused = work.done_work(config, root, WRITER, work_id=wid)
        assert "parity_item_unpublished" in str(refused["reasons"]), refused
        git(root, "update-ref", LINE, tip)
        assert work.done_work(config, root, WRITER, work_id=wid)["ok"]
    assert any(call.args[1] for call in asked.call_args_list)
    assert not list(folder.iterdir())


def test_a_close_names_the_folder_that_it_cannot_compare_in(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is wrong with the repository then, so nobody is sent to look there."""
    root = remote(tmp_path)
    linked = tmp_path / "second area"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    wid = start(config, linked, "item")
    change(linked, "only there")
    no_shared_memory(tmp_path, monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    refused = work.done_work(config, root, WRITER, work_id=wid)
    (said,) = [r for r in refused["reasons"] if "parity_scan_failed" in r]
    assert f"no folder to compare in (tried: {str(root)!r})" in said
    assert not refused["ok"] and "fsck" not in said
    with pytest.raises(work.LocalRefusal) as stopped:
        work.submit_work(
            *(config, root, WRITER),
            work_id=wid,
            raw_paths=["item"],
            publish_comment=False,
        )
    assert "no folder to compare in" in stopped.value.said


def test_separate_sources_for_the_same_item_require_a_hand_in(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    wid = start(config, root, "item")
    main = change(root, "one")
    change(linked, "two")
    work.verify_work(
        config, linked, WRITER, work_id=wid, raw_paths=["item"], run_tests=False
    )
    git(root, "update-ref", LINE, main)
    result = work.done_work(config, root, WRITER, work_id=wid)
    assert (
        not result["ok"]
        and "feature" in str(result["reasons"])
        and "main" in str(result["reasons"])
    )
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    assert work.close_subject(config, root, item).commits == {"repo": main}
    # What is published already does not put the unpublished work of another folder aside.
    with pytest.raises(work.LocalRefusal, match="item_source_unclear") as wrong:
        submit(config, root, wid)
    assert "feature" in wrong.value.said and str(linked) in wrong.value.said
    named = work.land_work(config, root, WRITER, work_id=wid, landed_sha=main)
    assert str(linked) in left_outside(named)


@pytest.mark.parametrize(
    "how",
    ["helper", "named", "test added", "renamed", "squash", "squash, one file left out"],
)
def test_a_submission_includes_what_its_commit_brought(
    config: paths.HarnessPaths,
    tmp_path: Path,
    how: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shlex

    import harness_cli

    root = remote(tmp_path)
    linked = tmp_path / "feature"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    if how == "test added":
        first = change(linked, "feature")
        submit(config, linked, wid)
        git(root, "merge", "--ff-only", first)
        git(root, "update-ref", LINE, first)
        change(linked, "def test_it(): pass\n", "test_it.py")
    elif how == "renamed":
        git(linked, "mv", "item", "moved")
        change(linked, "feature", "moved")
        git(root, "mv", "item", "other-name")
        git(root, "commit", "-qm", "different rename")
        git(root, "update-ref", LINE, "HEAD")
    else:
        if how.startswith("squash"):
            change(linked, "feature")
        change(linked, "work", "helper")
    submit(config, linked, wid)
    other = ""
    if how == "named" or how.startswith("squash"):
        other = change(root, "separate", "outside")
        git(root, "update-ref", LINE, other)
    if how == "named":
        result = work.land_work(config, root, WRITER, work_id=wid, landed_sha=other)
    elif how == "squash":
        (root / "helper").write_text("work")
        git(root, "add", "--", "helper")
        squash = change(root, "feature")
        change(root, "later", "helper")
        git(root, "update-ref", LINE, "HEAD")
        # The line had both files just as they were handed in. Somebody went on with one.
        result = work.done_work(config, root, WRITER, work_id=wid)
        assert result["ok"] and not result["decision"]["parity"]["work_elsewhere"]
        assert work.land_work(config, root, WRITER, work_id=wid, landed_sha=squash)[
            "ok"
        ]
        return
    elif how.startswith("squash"):
        # The line never had this helper, only what somebody else put there.
        squash = change(root, "feature")
        change(root, "later", "helper")
        git(root, "update-ref", LINE, "HEAD")
        result = work.done_work(config, root, WRITER, work_id=wid)
        assert (
            not result["ok"]
            and "work land" in str(result["reasons"])
            and "--sha" in str(result["reasons"])
        )
        # Nor does the squash close it by its name, until a commit there has the rest.
        monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
        issue = result["decision"]["parity"]["issues"][0]
        rest = change(root, "work", "helper")
        git(root, "update-ref", LINE, "HEAD")
        for commit, code in (squash, 3), (rest, 0):
            words = shlex.split(issue["next_command"].replace("<commit>", commit))
            assert words[:3] == ["harness", "work", "land"] and commit in words
            assert harness_cli.main(words[1:]) == code, commit
        return
    else:
        result = work.done_work(config, root, WRITER, work_id=wid)
    assert not result["ok"], result["status"]


@pytest.mark.parametrize(
    "case", ["legacy", "same second", "removed", "interrupted", "landed"]
)
def test_a_name_only_landing_must_be_applied_and_recent(
    config: paths.HarnessPaths, tmp_path: Path, case: str
) -> None:
    from harness_core import landings

    root = remote(tmp_path)
    onto = git(root, "rev-parse", "HEAD").decode().strip()
    old = change(root, "previous", "other")
    git(root, "update-ref", LINE, old)
    when = int(git(root, "show", "-s", "--format=%ct", old))
    linked = tmp_path / "area"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    wid = work.start_work(
        config,
        linked,
        WRITER,
        title="new",
        raw_files=["item"],
        offline=True,
        now=when + 1 if case in {"legacy", "removed"} else when,
    )["item"]["id"]
    if case != "landed":
        change(linked, "new")
    if case not in {"legacy", "same second"}:
        git(root, "worktree", "remove", "--", str(linked))
        git(root, "branch", "-D", "feature")
    names = ["feature", "refs/heads/feature", str(linked)]
    with radar.open_db(config, root, write=True) as db:
        if case in {"legacy", "same second"}:
            db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                ("last_apply:repo", json.dumps(["feature", old, old, names])),
            )
        else:
            row = landings.Landing(
                "feature",
                old,
                old,
                names,
                onto=onto,
                line=LINE,
                branch="feature",
                checkout=str(linked),
                applied=case != "interrupted",
            )
            landings.remember(db, root.name, row)
    result = work.done_work(config, root, WRITER, work_id=wid)
    if case in {"legacy", "same second"}:
        assert not result["ok"] and "feature" in str(result["reasons"])
    else:
        assert (
            result["ok"] and result["decision"]["certification"]["state"] == "verified"
        )
        assert "source_gone" in str(result["decision"]["certification"])


@pytest.mark.parametrize("split", [False, True])
def test_the_close_counts_the_same_result_as_the_landing(
    config: paths.HarnessPaths, tmp_path: Path, split: bool
) -> None:
    from harness_core import landings

    root = remote(tmp_path)
    fork = git(root, "rev-parse", "HEAD").decode().strip()
    git(root, "switch", "-qc", "feature")
    wid = start(config, root, "item")
    tip = change(root, "work")
    submit(config, root, wid)
    git(root, "switch", "-q", "main")
    first = change(root, "first", "one")
    if split:
        git(root, "switch", "-qc", "side", fork)
    second = change(root, "second", "two")
    if split:
        git(root, "switch", "-q", "main")
        git(root, "merge", "--no-edit", "side")
    git(root, "update-ref", LINE, "HEAD")
    with radar.open_db(config, root, write=True) as db:
        for commit in (first, second):
            row = landings.Landing(
                "feature",
                commit,
                tip,
                ["feature"],
                onto=fork,
                line=LINE,
                work_id=wid,
                applied=True,
            )
            landings.remember(db, root.name, row)
    answer = work.done_work(config, root, WRITER, work_id=wid)
    if split:
        assert not answer["ok"] and "item_source_unclear" in str(answer["reasons"])
        assert all(commit in str(answer["reasons"]) for commit in (first, second))
    else:
        assert answer["ok"] and answer["decision"]["parity"]["commits"] == {
            "repo": first
        }


def test_no_folder_touched_the_item_after_the_fork(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    linked = tmp_path / "second"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    change(linked, "other", "outside")
    work.verify_work(
        config, linked, WRITER, work_id=wid, raw_paths=["item"], run_tests=False
    )
    result = work.done_work(config, root, WRITER, work_id=wid)
    assert result["ok"], result["reasons"]
    assert "parity_item_unchanged" in {
        i["code"] for i in result["decision"]["parity"]["warnings"]
    }


def test_a_push_that_would_take_someone_elses_commit_is_for_the_lead(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    change(root, "other", "outside")
    change(root, "mine")
    submit(config, root, wid)
    result = work.done_work(config, root, WRITER, work_id=wid)
    assert (
        not result["ok"]
        and "push origin" not in str(result["reasons"])
        and "lead" in str(result["reasons"])
    )


def test_a_switch_during_submission_cannot_hand_in_the_wrong_branch(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    wid = start(config, root, "item")
    change(root, "my work")
    before = saved(config, root)
    check = radar.land_check

    def switch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        checked = check(*args, **kwargs)
        git(root, "switch", "-q", "main")
        return checked

    with (
        patch.object(radar, "land_check", side_effect=switch),
        pytest.raises(work.LocalRefusal, match="item_source_unclear"),
    ):
        work.submit_work(config, root, WRITER, work_id=wid, publish_comment=False)
    assert saved(config, root) == before


def test_a_close_rechecks_the_folder_it_judged(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core import work_scope

    root = remote(tmp_path)
    wid = start(config, root, "item")
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "feature", str(linked))
    tip = change(linked, "first")
    work.verify_work(
        config, linked, WRITER, work_id=wid, raw_paths=["item"], run_tests=False
    )
    git(root, "update-ref", LINE, tip)
    check = work_scope.close_projection

    def advance(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("by_commit"):
            change(linked, "later")
        return check(*args, **kwargs)

    before = saved(config, root)
    with patch.object(work_scope, "close_projection", side_effect=advance):
        answer = work.done_work(config, root, WRITER, work_id=wid)
    assert not answer["ok"] and "parity_item_unpublished" in str(answer["reasons"])
    assert git(linked, "rev-parse", "HEAD").decode().strip() in str(answer["reasons"])
    assert saved(config, root) == before


def test_wrong_folder_cannot_hide_a_dirty_source(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    area = tmp_path / "work"
    git(root, "worktree", "add", "-qb", "feature", str(area))
    wid = start(config, area, "item")
    (area / "item").write_text("only copy")
    before = saved(config, root)
    with pytest.raises(work.LocalRefusal, match="item_source_unclear"):
        work.submit_work(config, root, WRITER, work_id=wid, publish_comment=False)
    assert saved(config, root) == before and (area / "item").read_text() == "only copy"


def test_an_unsubmitted_item_on_a_diverged_root_can_close_by_its_own_commit(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    mine = change(root, "published")
    git(root, "switch", "-qc", "published")
    later = change(root, "somebody else")
    git(root, "update-ref", LINE, later)
    git(root, "switch", "-q", "main")
    change(root, "unpublished", "other")
    result = work.land_work(config, root, WRITER, work_id=wid, landed_sha=mine)
    assert result["ok"], result["reasons"]


def test_source_selection_batches_tips_and_paths(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    import subprocess

    from harness_core import work_scope

    root = remote(tmp_path)
    wid = start(config, root, "item")
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    initial = git(root, "rev-parse", "HEAD").decode().strip()
    git(root, "switch", "-qc", "feature")
    tip = change(root, "the work")
    git(root, "switch", "-q", "main")
    counts: list[int] = []
    stamp = int(git(root, "show", "-s", "--format=%ct", tip))
    for size in (1, 1000):
        branches = [f"copy-{size}-{n}" for n in range(size)]
        payload = "".join(
            f"commit refs/heads/{name}\ncommitter Writer <writer@example.org> {stamp} +0000\ndata 4\ntest\nfrom {initial}\nM 100644 inline {name}\ndata 5\nother\n\n"
            for name in branches
        )
        git(root, "fast-import", "--quiet", data=payload.encode())
        state = {**item, "files": ["item", *[f"area/{n}" for n in range(size)]]}
        state["scope"] = {
            "repo": [
                {"checkout": str(root), "branch": name, "commit": ""}
                for name in [*branches, "feature"]
            ]
        }
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as calls:
            assert work_scope.results(config, root, state, {}) == {}
            projected = work_scope.close_projection(
                config, root, state, starts={"repo": [initial]}
            )
            assert not projected["ok"] and tip in str(projected["issues"])
        counts.append(calls.call_count)
    assert counts[0] == counts[1]
    print("Git calls choosing a result at 1 and 1,000 bindings and paths", counts)


@pytest.mark.parametrize(
    "when", ["middle", "tip", "rebase", "slow clock", "older root"]
)
def test_source_dates_do_not_hide_work(
    config: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    from harness_core import work_scope

    start_time = 1_700_000_000

    def clock(offset: int) -> None:
        for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(name, f"@{start_time + offset} +0000")

    clock(-100)
    root = remote(tmp_path)
    fork = git(root, "rev-parse", "HEAD").decode().strip()
    if when == "older root":
        clock(-50)
        change(root, "before the item")
        git(root, "update-ref", LINE, "HEAD")
    wid = work.start_work(
        config,
        root,
        WRITER,
        title="work",
        raw_files=["item"],
        offline=True,
        now=start_time,
    )["item"]["id"]
    git(root, "switch", "-qc", "feature", fork)
    clock(-20 if when == "slow clock" else 10)
    change(root, "the work")
    clock(-10)
    if when == "rebase":
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{start_time + 15} +0000")
    if when == "middle":
        git(root, "commit", "--allow-empty", "-qm", "empty connector")
    change(root, "note", "other")
    if when not in {"tip", "slow clock"}:
        clock(20)
        change(root, "later", "another")
    if when == "rebase":
        git(root, "switch", "-q", "main")
        change(root, "separate", "outside")
        git(root, "update-ref", LINE, "HEAD")
        git(root, "switch", "-q", "feature")
        git(root, "rebase", "--committer-date-is-author-date", "main")
        assert int(git(root, "show", "-s", "--format=%ct", "HEAD^")) == start_time - 10
    tip = git(root, "rev-parse", "HEAD").decode().strip()
    work.verify_work(
        config, root, WRITER, work_id=wid, raw_paths=["item"], run_tests=False
    )
    git(root, "switch", "-q", "main")
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    before = saved(config, root)
    refused = work.done_work(config, root, WRITER, work_id=wid)
    assert not refused["ok"] and saved(config, root) == before
    why = str(refused["reasons"])
    assert "feature" in why and "work land" in why and "parity_scan_failed" not in why
    with pytest.raises(work.LocalRefusal, match="item_source_unclear"):
        work.submit_work(config, root, WRITER, work_id=wid, publish_comment=False)
    assert work_scope.results(config, root, item, {}) == {}
    git(root, "update-ref", LINE, tip)
    git(root, "switch", "-q", "feature")
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize(
    ("later", "had_it"),
    [
        ("", True),
        ("helper", True),
        ("other", True),
        ("helper", False),
        ("other", False),
    ],
)
def test_publication_compares_every_merge_base(
    config: paths.HarnessPaths, tmp_path: Path, later: str, had_it: bool
) -> None:
    root = remote(tmp_path)
    fork = git(root, "rev-parse", "HEAD").decode().strip()
    b = change(root, "side", "other")
    git(root, "switch", "-qc", "feature", fork)
    wid = start(config, root, "item")
    a = change(root, "work", "helper")
    git(root, "merge", "--no-ff", "-qm", "join on feature", b)
    # Only edits on top of the combined base belong to the hand-in.
    if later:
        change(root, "submitted", later)
    source = git(root, "rev-parse", "HEAD").decode().strip()
    submit(config, root, wid)
    git(root, "switch", "-q", "main")
    git(root, "merge", "--no-ff", "-qm", "join on main", a)
    if later and had_it:
        change(root, "submitted", later)
    joined = git(root, "rev-parse", "HEAD").decode().strip()
    assert set(
        git(root, "merge-base", "--all", source, joined).decode().splitlines()
    ) == {a, b}
    assert had_it == (not git(root, "diff", "--name-only", source, joined))
    if later:
        change(root, "afterwards", later)
    git(root, "update-ref", LINE, "HEAD")
    result = work.done_work(config, root, WRITER, work_id=wid)
    if had_it:
        # The line had every file as it was handed in. What came after takes nothing back.
        assert result["ok"], result["reasons"]
        assert not result["decision"]["parity"]["work_elsewhere"]
    else:
        assert not result["ok"] and "parity_item_unpublished" in str(result["reasons"])
        assert "work land" in str(result["reasons"]) and "doctor" not in str(
            result["reasons"]
        )
    named = work.land_work(config, root, WRITER, work_id=wid, landed_sha=joined)
    assert named["ok"] is had_it, named["reasons"]


def test_unrelated_histories_name_the_missing_base_and_the_escape(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shlex

    import harness_cli

    root = remote(tmp_path)
    wid = start(config, root, "item")
    tip = change(root, "source")
    submit(config, root, wid)
    line = (
        git(root, "commit-tree", "HEAD^{tree}", "-m", "another history")
        .decode()
        .strip()
    )
    git(root, "update-ref", LINE, line)
    result = work.done_work(config, root, WRITER, work_id=wid)
    assert not result["ok"]
    (issue,) = result["decision"]["parity"]["issues"]
    assert (
        issue["code"] == "parity_base_unknown" and "common ancestor" in issue["message"]
    )
    assert tip in issue["message"] and line in issue["message"]
    assert "doctor" not in str(result["reasons"])
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    monkeypatch.chdir(root)
    words = shlex.split(issue["next_command"].replace("...", "unrelated"))
    assert "--unverified-close" in words and harness_cli.main(words[1:]) == 0
    assert (
        work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]["status"]
        == "closed_unverified"
    )


def test_a_shallow_boundary_cannot_be_bridged_by_the_saved_start(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    base = git(root, "rev-parse", "HEAD").decode().strip()
    wid = start(config, root, "item")
    tip = change(root, "work")
    submit(config, root, wid)
    tree = ("commit-tree", "HEAD^{tree}", "-p", base, "-m", "rewritten")
    line = git(root, *tree).decode().strip()
    git(root, "update-ref", LINE, line)
    shallow = root / ".git/shallow"
    shallow.write_text(line + "\n")
    assert git(root, "rev-parse", "--is-shallow-repository").strip() == b"true"
    assert not git(root, "merge-base", tip, line, missing=True)
    before = saved(config, root)
    refused = work.done_work(config, root, WRITER, work_id=wid)
    assert not refused["ok"] and saved(config, root) == before
    assert "parity_base_unknown" in str(refused["reasons"])
    shallow.unlink()
    assert git(root, "merge-base", tip, line).decode().strip() == base
    closed = work.done_work(config, root, WRITER, work_id=wid)
    assert closed["ok"], closed["reasons"]


@pytest.mark.parametrize("where", ["here", "another folder", "a named commit"])
def test_work_without_a_common_history_is_never_taken_for_published(
    config: paths.HarnessPaths, tmp_path: Path, where: str
) -> None:
    root = remote(tmp_path)
    linked = tmp_path / "linked"
    git(root, "worktree", "add", "-qb", "topic", str(linked))
    wid = start(config, linked, "item")
    # The start is an ancestor of the work, and the line has neither.
    change(linked, "work")
    tree = git(root, "commit-tree", "topic^{tree}", "-m", "another history")
    git(root, "update-ref", LINE, tree.decode().strip())
    git(root, "reset", "-q", "--hard", LINE)
    if where == "a named commit":
        tip = git(linked, "rev-parse", "HEAD").decode().strip()
        closed = work.land_work(config, root, WRITER, work_id=wid, landed_sha=tip)
    else:
        folder = linked if where == "here" else root
        closed = work.done_work(config, folder, WRITER, work_id=wid)
    assert not closed["ok"] and "parity_base_unknown" in str(closed["reasons"])


@pytest.mark.parametrize("handed", [True, False])
def test_a_base_that_was_changed_in_review_is_named(
    config: paths.HarnessPaths, tmp_path: Path, handed: bool
) -> None:
    root = remote(tmp_path)
    fork = git(root, "rev-parse", "HEAD").decode().strip()
    change(root, "inherited", "parent")
    wid = start(config, root, "item")
    tip = change(root, "work")
    if handed:
        submit(config, root, wid)
    git(root, "switch", "-qc", "line", fork)
    change(root, "reviewed", "parent")
    git(root, "update-ref", LINE, change(root, "work"))
    git(root, "switch", "-q", "main")
    closed = work.done_work(config, root, WRITER, work_id=wid)
    assert closed["ok"], closed["reasons"]
    said = [
        w["message"]
        for w in closed["decision"]["parity"]["warnings"]
        if w["code"] == "parity_work_elsewhere"
    ]
    assert len(said) == 1 and tip in said[0] and "'parent'" in said[0]
    assert "'item'" not in said[0]
    # After a hand-in it is only said. Without one it can be the item's.
    assert bool(closed["decision"]["parity"]["work_elsewhere"]) is not handed


def test_a_helper_from_before_the_start_is_named_where_the_hand_in_was_replaced(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    fork = git(root, "rev-parse", "HEAD").decode().strip()
    shared = change(root, "needed", "helper")
    change(root, "unrelated", "elsewhere")
    wid = start(config, root, "item")
    git(root, "switch", "-qc", "topic", shared)
    tip = change(root, "work")
    submit(config, root, wid)
    git(root, "switch", "-qc", "line", fork)
    line = change(root, "work")
    git(root, "update-ref", LINE, line)
    closed = work.land_work(config, root, WRITER, work_id=wid, landed_sha=line)
    assert closed["ok"], closed["reasons"]
    assert any(
        tip in w["message"] and "'helper'" in w["message"]
        for w in closed["decision"]["parity"]["warnings"]
    )


@pytest.mark.parametrize("broken", ["the saved line", "the checkout"])
def test_a_repository_that_cannot_be_read_stops_the_close_and_not_the_page(
    config: paths.HarnessPaths, tmp_path: Path, broken: str
) -> None:
    from harness_core import parity

    root = remote(tmp_path)
    wid = start(config, root, "item")
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    check = parity.checked_checkout
    if broken == "the saved line":
        # In no form that any version writes.
        with work.open_db(config, root, write=True) as db:
            kept = json.dumps({root.name: "nowhere"})
            db.execute("UPDATE work_items SET landed_on_json=?", (kept,))
        item["landed_on"] = {root.name: "nowhere"}

    def unsafe(path: Path, *, main: Path | None = None) -> Path:
        if broken == "the checkout":
            raise parity.UnsafeCheckout(path)
        return check(path, main=main)

    with patch.object(parity, "checked_checkout", side_effect=unsafe):
        stops = work.close_subject(config, root, item).stops
        refused = work.done_work(config, root, WRITER, work_id=wid)
    assert [repo for repo, _ in stops] == [root.name] * len(stops) and stops
    assert not refused["ok"] and stops[0][1] in str(refused["reasons"])


def test_only_other_claims_stop_a_hand_in_for_the_owner(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    change(root, "work")
    lead, peer = radar.Actor("lead", "codex", True), radar.Actor("peer", "codex", True)

    def hand_in() -> dict[str, Any]:
        return work.submit_work(
            config,
            root,
            lead,
            work_id=wid,
            raw_paths=["item"],
            publish_comment=False,
            allow_cross_thread=True,
        )

    held, _ = radar.active_claims(config, root)
    assert {c.thread_id for c in held} == {WRITER.thread_id}
    assert hand_in()["ok"]
    radar.claim_paths(config, root, peer, ["item"])
    refused = hand_in()
    assert not refused["ok"]
    (collision,) = refused["land_check"]["collisions"]
    assert [p["thread_id"] for p in collision["peers"]] == [peer.thread_id]


def test_history_cost_follows_unshared_work(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    import subprocess

    from harness_core import parity, work_scope

    root = remote(tmp_path)
    wid = start(config, root, "item")
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    stamp = item["created_at"]
    first = git(root, "rev-parse", "HEAD").decode().strip()

    def chain(branch: str, parent: str, count: int, date: int, path: str) -> str:
        commits: list[str] = []
        for n in range(count):
            value = f"{n} on {branch}"
            start_at = f"from {parent}\n" if not n else ""
            commits.append(
                f"commit refs/heads/{branch}\ncommitter Writer <writer@example.org> {date} +0000\n"
                f"data 4\ntest\n{start_at}M 100644 inline {path}\ndata {len(value)}\n{value}\n\n"
            )
        git(root, "fast-import", "--quiet", data="".join(commits).encode())
        return git(root, "rev-parse", branch).decode().strip()

    read = parity.read
    walks: list[int] = []

    def measured(repo: Path, *args: str, **kwargs: Any) -> bytes:
        data = read(repo, *args, **kwargs)
        if args[0] == "rev-list":
            walks.append(len(data.splitlines()))
        return data

    counts: dict[tuple[int, int], int] = {}
    for common in (1, 10_000):
        base = f"shared-{common}"
        fork = chain(base, first, common, stamp - 1, "history")
        git(root, "switch", "-q", base)
        git(root, "update-ref", LINE, fork)
        for size in (1, 1000):
            branch = f"work-{common}-{size}"
            tip = chain(branch, fork, size, stamp, "item")
            scope = {
                "repo": [
                    {"checkout": str(root), "branch": name, "commit": ""}
                    for name in (base, branch)
                ]
            }
            with (
                patch.object(parity, "read", side_effect=measured),
                patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs,
            ):
                projected = work_scope.close_projection(
                    config, root, {**item, "scope": scope}, starts={"repo": [fork]}
                )
                assert not projected["ok"] and tip in str(projected["issues"])
            counts[common, size] = runs.call_count
    # Each close reads its own work, first to see whether the line has it. It reads nothing of
    # what both have, and nothing of a branch that has none of that work.
    own = [read for size in (1, 1000) for read in (0, size, size, 0)]
    assert walks == own * 2 and len(set(counts.values())) == 1
    print(
        "Source Git calls by shared and unshared counts", counts, "commits read", walks
    )


@pytest.mark.parametrize("chosen", [False, True], ids=["as it lies", "named"])
@pytest.mark.parametrize(
    ("judged", "newer"),
    [
        ("what was there at the opening", True),
        ("an older one on the line", True),
        ("that and another file since", True),
        ("where nobody wrote down what was there", True),
        ("a fix of this round", False),
        ("a fix from before the opening", False),
        ("a fix from before it, by what one of two closes wrote", True),
        ("a fix from before it, by what the last of two closes wrote", False),
        ("a fix from before it, and Git has no more what was closed", True),
    ],
)
def test_only_what_is_from_before_an_opening_is_asked_for_newer_changes_on_the_line(
    config: paths.HarnessPaths, tmp_path: Path, judged: str, newer: bool, chosen: bool
) -> None:
    """The item was first started on a branch of its own, and a peer has gone on with the file."""
    from harness_core import work_scope

    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    first = change(root, "not published")
    git(root, "switch", "-q", "main")
    older = change(root, "first round")
    opened = change(root, "first round, better")
    ended = [older] if "before" in judged else [older, opened]
    if "one of two" in judged:
        ended = [older, ""]
    elif "last of two" in judged:
        # M-40: the first one was closed by 6731eaba, which wrote nothing down.
        ended = ["", older]
    elif "no more" in judged:
        ended = ["1" * 40]
    said = work_scope.Said(again=True, there={"repo": [opened]}, ended={"repo": ended})
    commit = older if "older" in judged else opened
    if "another file" in judged:
        commit = change(root, "other", "other")
    elif "of this round" in judged:
        commit = change(root, "second round")
    elif "nobody" in judged:
        said = work_scope.Said(again=True, older=True)
    line = change(root, "a peer's")
    git(root, "update-ref", LINE, line)
    git(root, "reset", "-q", "--hard", commit)
    scope = {"repo": [{"checkout": str(root), "branch": "main", "commit": ""}]}
    projected = work_scope.close_projection(
        config,
        root,
        {"id": "ITEM-1", "files": ["item"], "scope": scope},
        commits={"repo": commit},
        landed={"repo"} if chosen else (),
        starts={"repo": [first] if said.older else [first, opened]},
        said=said,
    )
    assert projected["ok"], projected["issues"]
    asked = [work_scope.WorkElsewhere("repo", "newer", line, LINE)]
    assert projected["work_elsewhere"] == (asked if newer else [])


@pytest.mark.parametrize(
    "asked", ["done", "by the line", "by an older commit", "on a parent branch"]
)
def test_the_cost_of_a_close_is_the_same_for_one_place_and_for_many(
    config: paths.HarnessPaths, tmp_path: Path, asked: str
) -> None:
    import subprocess

    root = remote(tmp_path)
    if asked == "on a parent branch":
        # Each place has a commit from before the start that nobody has published.
        git(root, "switch", "-qc", "parent")
        change(root, "unfinished", "helper")
    first = git(root, "rev-parse", "HEAD").decode().strip()
    wid = start(config, root, "item")
    git(root, "switch", "-q", "main")
    work.verify_work(config, root, WRITER, work_id=wid, run_tests=False)
    peer = change(root, "peer", "other")
    git(root, "update-ref", LINE, change(root, "ours"))
    named = {"by the line": LINE, "by an older commit": peer}.get(asked, "")
    counts: list[int] = []
    for size in (1, 200):
        # One half has the item's file changed, and the other half something else.
        names = [f"{size}-{n}" for n in range(2 * size)]
        payload = "".join(
            f"commit refs/heads/{name}\ncommitter Writer <writer@example.org> 1800000000 +0000\n"
            f"data 4\ntest\nfrom {first}\nM 100644 inline {('item', 'other')[n % 2]}\n"
            f"data {len(name)}\n{name}\n\n"
            for n, name in enumerate(names)
        )
        git(root, "fast-import", "--quiet", data=payload.encode())
        places = [
            {"checkout": str(root), "branch": name, "commit": ""}
            for name in ["main", *names]
        ]
        with work.open_db(config, root, write=True) as db:
            scope = json.dumps({"repo": places})
            db.execute("UPDATE work_items SET scope_json=?", (scope,))
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs:
            if named:
                sha = git(root, "rev-parse", named).decode().strip()
                closed = work.land_work(
                    config, root, WRITER, work_id=wid, landed_sha=sha
                )
            else:
                closed = work.done_work(config, root, WRITER, work_id=wid)
        # Refused, except where the commit that has the work is named.
        assert closed["ok"] is (asked == "by the line"), closed["reasons"]
        assert str(closed["decision"]["parity"]).count(names[-2]) >= 1
        # The titles of the commits from before the start are read for all places at once.
        titles = [c for c in runs.call_args_list if "--no-walk=unsorted" in c.args[0]]
        assert bool(titles) == (asked == "on a parent branch")
        counts.append(runs.call_count)
        with work.open_db(config, root, write=True) as db:
            db.execute("UPDATE work_items SET status='in_progress'")
    assert counts[0] == counts[1]
    print("Processes of a close at 2 and 400 places", asked, counts)


def test_an_unreachable_commit_in_the_walk_stops_a_close(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    import shlex

    from harness_core import parity, work_scope

    root = remote(tmp_path)
    wid = start(config, root, "item")
    item = work.get_contract_spec(config, root, WRITER, work_id=wid)["item"]
    git(root, "switch", "-qc", "feature")
    change(root, "topic")
    work_scope.add_source(item["scope"], root.name, str(root), "feature")
    git(root, "switch", "-q", "main")
    read = parity.read

    def disconnected(repo: Path, *args: str, **kwargs: Any) -> bytes:
        data = read(repo, *args, **kwargs)
        # One more than the commits that the branch and the line lead to.
        return data + b"0 " + b"0" * 40 + b"\n" if "--timestamp" in args else data

    with patch.object(parity, "read", side_effect=disconnected):
        result = work_scope.close_projection(config, root, item)
    assert not result["ok"]
    (issue,) = result["issues"]
    assert issue["code"] == "parity_scan_failed"
    assert shlex.split(issue["next_command"]) == [
        "git",
        "-C",
        str(root),
        "fsck",
        "--connectivity-only",
    ]


def follow(command: str, expected: int = 0) -> None:
    import shlex

    import harness_cli

    words = shlex.split(command)
    assert words[0] == "harness" and harness_cli.main(words[1:]) == expected


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("verify", [False, True])
def test_the_live_branch_is_judged_after_a_switch(
    config: paths.HarnessPaths, tmp_path: Path, linked: bool, verify: bool
) -> None:
    root = remote(tmp_path)
    area = root
    if linked:
        area = tmp_path / "writer"
        git(root, "worktree", "add", "-qb", "feat1", str(area))
    wid = start(config, area, "a.py")
    git(area, "switch", "-qc", "feat2")
    tip = change(area, "x = 2\n", "a.py")
    if verify:
        work.verify_work(config, area, WRITER, work_id=wid, run_tests=False)
    item = work.get_contract_spec(config, area, WRITER, work_id=wid)["item"]
    subject = work.close_subject(config, area, item)
    assert not subject.chosen and subject.commits == {"repo": tip}
    before = saved(config, root)
    refused = work.done_work(config, area, WRITER, work_id=wid)
    assert not refused["ok"] and tip in str(refused["reasons"])
    assert saved(config, root) == before
    git(root, "update-ref", LINE, tip)
    assert work.done_work(config, area, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize("later", ["peer", "revert", "revert root", "older main"])
def test_a_published_folder_never_inherits_a_different_commit(
    config: paths.HarnessPaths, tmp_path: Path, later: str
) -> None:
    root = remote(tmp_path)
    area = tmp_path / "writer"
    git(root, "worktree", "add", "-qb", "feature", str(area))
    if later == "older main":
        change(root, "earlier")
    wid = start(config, root, "item")
    tip = change(area, "mine")
    work.verify_work(config, area, WRITER, work_id=wid, run_tests=False)
    if later == "older main":
        git(root, "update-ref", LINE, tip)
    else:
        git(root, "merge", "--ff-only", tip)
        if later.startswith("revert"):
            change(root, "initial")
        else:
            change(root, "other", "outside")
        git(root, "update-ref", LINE, "HEAD")
    if later == "revert root":
        with pytest.raises(work.LocalRefusal, match="item_source_unclear"):
            submit(config, root, wid)
        root_result = work.done_work(config, root, WRITER, work_id=wid)
        assert root_result["ok"] and "work_elsewhere" in str(
            root_result["decision"]["certification"]
        )
        assert root_result["decision"]["certification"]["state"] == "verified"
        return
    closed = work.done_work(config, area, WRITER, work_id=wid)
    assert closed["ok"], closed["reasons"]
    projection = closed["decision"]["parity"]
    assert projection["commits"] == {"repo": tip}
    codes = {i["code"] for i in projection["warnings"]}
    assert "parity_item_unchanged" not in codes
    assert ("parity_item_changed_since" in codes) is (later == "revert")


@pytest.mark.parametrize("how", ["squash", "rebase", "stacked"])
def test_an_integrated_rewrite_does_not_need_the_old_branch_deleted(
    config: paths.HarnessPaths, tmp_path: Path, how: str
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    if how == "stacked":
        change(root, "base", "base.txt")
    wid = start(config, root, "item")
    change(root, "first")
    change(root, "second")
    if how == "stacked":
        submit(config, root, wid)
    else:
        work.verify_work(config, root, WRITER, work_id=wid, run_tests=False)
    git(root, "switch", "-q", "main")
    change(root, "reviewed", "base.txt")
    if how == "rebase":
        change(root, "first")
    merged = change(root, "second")
    git(root, "update-ref", LINE, merged)
    if how == "stacked":
        assert work.land_work(config, root, WRITER, work_id=wid, landed_sha=merged)[
            "ok"
        ]
    else:
        result = work.done_work(config, root, WRITER, work_id=wid)
        assert result["ok"], result["reasons"]
    assert git(root, "branch", "--list", "feature")


@pytest.mark.parametrize("other", ["dirty", "committed"])
def test_a_lead_can_name_the_published_tip_over_competing_work(
    config: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    other: str,
) -> None:
    root = remote(tmp_path)
    area = tmp_path / "linked folder"
    git(root, "worktree", "add", "-qb", "feature", str(area))
    wid = start(config, root, "item")
    tip = change(area, "mine")
    work.verify_work(config, area, WRITER, work_id=wid, run_tests=False)
    git(root, "update-ref", LINE, tip)
    if other == "dirty":
        (root / "item").write_text("peer")
    else:
        change(root, "peer")
    lead = radar.Actor("lead", "codex", True)
    result = work.done_work(config, area, lead, work_id=wid, allow_cross_thread=True)
    assert not result["ok"]
    assert str(root) in str(result["reasons"]) and tip in str(result["reasons"])
    if other == "dirty":
        assert "uncommitted" in str(result["reasons"]).lower() and "another" in str(
            result["reasons"]
        )
    issue = next(
        i
        for i in result["decision"]["parity"]["issues"]
        if "work land" in i["next_command"]
    )
    command = issue["next_command"]
    assert "--allow-cross-thread" in command and tip in command
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    follow(command)
    assert (root / "item").read_text() == "peer"


@pytest.mark.parametrize("folder", ["root", "linked"])
def test_no_refusal_sends_anybody_into_the_root_for_a_merge(
    config: paths.HarnessPaths, tmp_path: Path, folder: str
) -> None:
    """It would stop at the conflict and leave the shared root in the middle of a merge."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "worktree", "add", "-qb", "feature", str(area))
    mine, peers = (root, area) if folder == "root" else (area, root)
    wid = start(config, mine, "item")
    change(mine, "mine")
    submit(config, mine, wid)
    line = change(peers, "peer")
    git(root, "update-ref", LINE, line)
    refused = work.land_work(config, root, WRITER, work_id=wid, landed_sha=line)
    (issue,) = refused["decision"]["parity"]["issues"]
    assert "It does not carry the hand-in" in issue["message"]
    way = issue["next_command"]
    if folder == "root":
        assert " merge " not in way and "--unverified-close" in way
    else:
        assert way.startswith(f"git -C {area} merge ")


@pytest.mark.parametrize("by", ["done", "commit", "hand-in"])
def test_work_from_before_the_start_counts_in_a_folder_of_the_item(
    config: paths.HarnessPaths, tmp_path: Path, by: str
) -> None:
    """M-41: it was published from a task folder, and then the item was started in a root that is behind."""
    root, area = remote(tmp_path), tmp_path / "area"
    behind = git(root, "rev-parse", "HEAD").decode().strip()
    git(root, "worktree", "add", "-qb", "topic", str(area))
    finished = change(area, "the work")
    git(root, "update-ref", LINE, finished)
    wid = start(config, root, "item")
    work.verify_work(config, area, WRITER, work_id=wid, run_tests=False)
    if by == "hand-in":
        with pytest.raises(work.LocalRefusal, match="item_source_unclear") as wrong:
            submit(config, root, wid)
        assert str(area) in wrong.value.said
        submit(config, area, wid)
        assert work.done_work(config, root, WRITER, work_id=wid)["ok"]
    elif by == "commit":
        named = work.land_work(
            config, root, WRITER, work_id=wid, landed_sha=behind, landed_repo="repo"
        )
        assert not named["ok"] and f"--sha {finished}" in str(named["reasons"])
    else:
        closed = work.done_work(config, root, WRITER, work_id=wid)
        (place,) = closed["decision"]["parity"]["work_elsewhere"]
        assert closed["ok"] and place.why == "published" and place.commit == finished


def listed_by_the_only_command(said: str, root: Path) -> str:
    """A refusal prints one to look with, and none that takes a commit out of a branch."""
    import shlex
    from contextlib import redirect_stdout
    from io import StringIO

    import harness_cli

    ways = [
        shlex.split(p) for p in said.split("`")[1::2] if "unverified-close" not in p
    ]
    [way] = [way for way in ways if way[0] == "git" or way[1] == "radar"]
    assert way[:4] == ["harness", "radar", "who", "--commit"] and " rebase " not in said
    with redirect_stdout(StringIO()) as out:
        assert harness_cli.main([*way[1:], "--workspace", str(root)]) == 0
    assert ", which asks, handed " in out.getvalue()
    return out.getvalue()


# What became of the branch that an item was started on, and whether its log still says that it
# made its commit.
STACKED = {
    "is as it was": True,
    "has gone on": True,
    "has taken over the item's work": True,
    "is gone, and its item handed the commit in": False,
    "is only on the remote": False,
    "was rebased": False,
    "was rebased, except for its first commit": False,
    "went on, and the item was rebased onto it": False,
    "is gone": False,
    "is gone, and this item's own branch was pushed": False,
    "changed the line beside it": False,
}


@pytest.mark.parametrize("by", ["done", "commit"])
@pytest.mark.parametrize("parent", STACKED)
def test_what_an_item_was_started_on_stays_with_that_branch(
    config: paths.HarnessPaths, tmp_path: Path, parent: str, by: str
) -> None:
    """The line has this item's change alone. Nobody has published the branch below it."""
    root, above, area = remote(tmp_path), tmp_path / "above", tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "worktree", "add", "-qb", "parent", str(above))
    base = "1\n2\n3\n4\nunfinished\n"
    if "beside" in parent:
        base = "1\nunfinished\n3\n4\n5\n"
    if "except" in parent:
        change(above, "unfinished too", "helper")
    below, first = change(above, base), {}
    if "handed" in parent:
        first = work.start_work(
            config, above, WRITER, title="below", raw_files=["item"], offline=True
        )
        submit(config, above, first["item"]["id"])
    git(root, "worktree", "add", "-qb", "topic", str(area), below)
    wid = start(config, area, "item")
    assert not first or wid != first["item"]["id"]
    tip = change(area, base.replace("1", "mine"))
    if "onto it" in parent:
        change(above, "unfinished too", "helper")
        git(area, "rebase", "-q", "parent")
    submit(config, area, wid)
    line = change(root, "mine\n2\n3\n4\n5\n")
    git(root, "update-ref", LINE, line)
    if "gone on" in parent:
        change(above, "2\n")
    elif "taken over" in parent:
        # A fast-forward. Only the log of that branch still says that it had its commit before.
        git(above, "merge", "-q", "--ff-only", "topic")
    elif parent.startswith("was rebased"):
        git(above, "commit", "-q", "--amend", "-m", "rebased")
    elif "gone" in parent or "remote" in parent:
        git(root, "worktree", "remove", "--", str(above))
        git(root, "branch", "-D", "parent")
    if "remote" in parent:
        git(root, "update-ref", "refs/remotes/origin/parent", below)
    if "pushed" in parent:
        git(root, "update-ref", "refs/remotes/origin/topic", tip)

    def close() -> dict[str, Any]:
        if by == "done":
            return work.done_work(config, root, WRITER, work_id=wid)
        return work.land_work(
            config, root, WRITER, work_id=wid, landed_sha=line, landed_repo="repo"
        )

    closed = close()
    decided = closed["decision"]["parity"]
    if STACKED[parent]:
        assert closed["ok"] and decided["work_elsewhere"] == []
        assert "does not have" in str(decided["warnings"])
        return
    # Git cannot tell any more whose it was. So nobody publishes it unseen.
    [issue] = decided["issues"]
    said = issue["message"]
    assert not closed["ok"] and "commits from before the start" in said
    assert below[:7] in said and "unfinished" in said
    # The list leads to whoever made it, as long as anything is left of that.
    trace = "Made on 'parent'"
    if first:
        trace = f"{first['item']['id']} handed it in, open."
    elif "gone" in parent:
        trace = "This list knows no more of it."
    elif "remote" in parent:
        trace = "'origin/parent'"
    shown = listed_by_the_only_command(said, root)
    assert f"{below[:7]}  " in shown and trace in shown
    assert "hand in a commit without them, or close unverified" in said
    # Only somebody who knows whose they are leaves them out.
    git(area, "reset", "-q", "--hard", LINE)
    submit(config, area, wid)
    closed = close()
    assert closed["ok"] and closed["decision"]["parity"]["work_elsewhere"] == []


def test_a_parent_branch_that_was_landed_and_removed_takes_one_step(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    """The usual day. The landing has another commit, and the line has the item's change alone."""
    root, above, area = remote(tmp_path), tmp_path / "above", tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "branch", "next", LINE)
    git(root, "worktree", "add", "-qb", "parent", str(above), LINE)
    below = change(above, "1\n2\n3\n4\nof the parent\n")
    git(root, "worktree", "add", "-qb", "topic", str(area), "parent")
    wid = start(config, area, "item")
    change(area, "mine\n2\n3\n4\nof the parent\n")
    submit(config, area, wid)
    git(above, "switch", "-q", "next")
    change(above, "somebody else's", "other")
    git(above, "cherry-pick", below)
    git(root, "worktree", "remove", "--", str(above))
    git(root, "branch", "-D", "parent")
    git(root, "update-ref", LINE, change(root, "mine\n2\n3\n4\n5\n"))
    refused = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = refused["decision"]["parity"]["issues"]
    assert not refused["ok"] and f"{below[:7]} " in issue["message"]
    assert "leave them in: have the lead publish that landing too" in issue["message"]
    git(root, "merge", "-q", "--no-edit", "next")
    git(root, "update-ref", LINE, "main")
    closed = work.done_work(config, root, WRITER, work_id=wid)
    assert closed["ok"] and closed["decision"]["parity"]["work_elsewhere"] == []


@pytest.mark.parametrize("known", [True, False])
def test_nobody_is_sent_to_publish_what_an_item_was_started_on(
    config: paths.HarnessPaths, tmp_path: Path, known: bool
) -> None:
    """The item's own change is not published. What lies below it would come along."""
    root, above, area = remote(tmp_path), tmp_path / "above", tmp_path / "area"
    git(root, "worktree", "add", "-qb", "parent", str(above))
    below = change(above, "unfinished", "helper")
    git(root, "worktree", "add", "-qb", "topic", str(area), below)
    wid = start(config, area, "item")
    if not known:
        git(root, "worktree", "remove", "--", str(above))
        git(root, "branch", "-D", "parent")
    change(area, "mine")
    submit(config, area, wid)
    closed = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = closed["decision"]["parity"]["issues"]
    assert "publish the result first" in issue["message"]
    assert f"{below[:7]} unfinished" in issue["message"]


# What there was in the same folder before the item, and whether the first commit is of that.
FIRST = {
    "an open item": True,
    "a closed item": True,
    "an open item in another folder": False,
    "an item that was closed before": False,
    "an item that was closed in the same second": False,
    "an item that was started in the same second, and closed": False,
    "no item": False,
}


@pytest.mark.parametrize("by", ["done", "commit"])
@pytest.mark.parametrize("first", FIRST)
def test_a_commit_of_the_branch_itself_is_of_whichever_item_was_open_there(
    config: paths.HarnessPaths,
    tmp_path: Path,
    first: str,
    by: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also where an integration branch has the commit. The line has the second change alone."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "worktree", "add", "-qb", "topic", str(area))
    ago, above = int(time.time()) - 100, ""

    def commit(when: int) -> str:
        with monkeypatch.context() as clock:
            clock.setenv("GIT_COMMITTER_DATE", f"@{when} +0000")
            return change(area, "1\n2\n3\n4\nfirst\n")

    older, there = commit(ago) if "started" in first else "", area
    if "another folder" in first:
        there = tmp_path / "there"
        git(root, "worktree", "add", "-qb", "other", str(there))
    if first != "no item":
        above = work.start_work(
            config, there, WRITER, title="1", raw_files=["item"], offline=True, now=ago
        )["item"]["id"]

    def give_up(at: int) -> None:
        closed = work.done_work(
            config,
            area,
            WRITER,
            work_id=above,
            unverified_close=True,
            unverified_reason="given up",
            now=at,
        )
        assert closed["ok"]

    if "closed" in first and not FIRST[first]:
        give_up(ago + 50)
    older = older or commit(ago + 50 if "closed in" in first else int(time.time()))
    if first == "a closed item":
        give_up(int(time.time()) + 1)
    git(root, "branch", "integration", older)
    wid = start(config, area, "item")
    change(area, "second\n2\n3\n4\nfirst\n")
    submit(config, area, wid)
    line = change(root, "second\n2\n3\n4\n5\n")
    git(root, "update-ref", LINE, line)

    def close() -> dict[str, Any]:
        if by == "done":
            return work.done_work(config, root, WRITER, work_id=wid)
        return work.land_work(
            config, root, WRITER, work_id=wid, landed_sha=line, landed_repo="repo"
        )

    closed = close()
    decided = closed["decision"]["parity"]
    if FIRST[first]:
        assert closed["ok"] and decided["work_elsewhere"] == []
        assert "does not have" in str(decided["warnings"])
        return
    # It is this item's then. Nobody is told how to take it out of the branch.
    [issue] = decided["issues"]
    others, _, own = issue["message"].partition("made these before the start")
    assert not closed["ok"] and f"{older[:7]} 1 2 3 4 first" in own
    assert "somebody else's" not in others and "--unverified-close" in own
    assert " rebase " not in own
    git(root, "merge", "-qX", "theirs", "topic")
    line = git(root, "rev-parse", "HEAD").decode().strip()
    git(root, "update-ref", LINE, line)
    closed = close()
    assert closed["ok"] and closed["decision"]["parity"]["work_elsewhere"] == []


# How the item's first change came to lie among the commits of a parent branch, if there is one.
FIRST_CHANGE = (
    "the parent went on from it",
    "the parent went on from it since the start",
    "it was amended before that",
    "it was rebased before that",
    "it was picked before that",
    "it was made on no branch, and the parent is gone",
    "it was made on no branch, and the parent has it",
    "it was made in a folder that is gone, like the parent",
    "it was made in a folder that is gone, on top of the parent",
    "Git's log is gone",
    "there is no parent",
    "it was merged with the parent",
    "it was rebased onto the parent, which is gone",
    "it was rebased onto the parent",
)


@pytest.mark.parametrize("first", FIRST_CHANGE)
def test_a_refusal_names_the_first_change_and_takes_nothing_out(
    config: paths.HarnessPaths, tmp_path: Path, first: str
) -> None:
    """The line has the item's second change alone. The first one is published nowhere."""

    def edit(folder: Path, old: str, new: str) -> str:
        return change(folder, (folder / "item").read_text().replace(old, new))

    root, above, area = remote(tmp_path), tmp_path / "above", tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    if below := "on top of the parent" in first:
        git(root, "worktree", "add", "-qb", "parent", str(above))
        edit(above, "5", "unfinished")
    onto = "parent" if below else LINE
    detached = "no branch" in first or "folder" in first
    made = tmp_path / "made" if "in a folder that is gone" in first else area
    how = ["--detach"] if detached else ["-b", "topic"]
    git(root, "worktree", "add", "-q", *how, str(made), onto)
    wid = start(config, area, "item") if "since" in first else ""
    own = edit(made, "3", "own")
    if "amended" in first:
        git(area, "commit", "-q", "--amend", "-m", "own")
    if "before that" in first:
        git(root, "update-ref", LINE, change(root, "of a peer", "other"))
    if "rebased before" in first:
        git(area, "rebase", "-q", LINE)
    if "picked" in first:
        git(area, "reset", "-q", "--hard", LINE)
        git(area, "cherry-pick", own)
    if detached:
        git(made, "switch", "-qc", "topic")
    if made != area:
        # The log of its HEAD goes with the folder. That of the branch only says where it began.
        git(root, "worktree", "remove", "--", str(made))
        git(root, "worktree", "add", "-q", str(area), "topic")
    if not below and "no parent" not in first:
        joins = "rebased onto" in first or "merged" in first
        base = LINE if joins else "topic"
        git(root, "worktree", "add", "-qb", "parent", str(above), base)
        edit(above, "5", "unfinished")
        way = ["rebase", "-q"] if "rebased onto" in first else ["merge", "-q"]
        git(area, *way, "parent")
    if "is gone" in first and not below and above.exists():
        git(root, "worktree", "remove", "--", str(above))
        git(root, "branch", "-D", "parent")
    wid = wid or start(config, area, "item")
    edit(area, "1", "mine")
    submit(config, area, wid)
    if "Git's log" in first:
        git(root, "reflog", "expire", "--expire=now", "--all")
    line = edit(root, "1", "mine")
    git(root, "update-ref", LINE, line)
    refused = work.land_work(config, root, WRITER, work_id=wid, landed_sha=line)
    [issue] = refused["decision"]["parity"]["issues"]
    said, own = issue["message"], git(area, "rev-parse", ":/own").decode().strip()
    assert not refused["ok"] and "--unverified-close" in said and own[:7] in said
    if "If they are somebody else's" in said:
        assert f"{own[:7]}  " in listed_by_the_only_command(said, root)
        assert "item's own among them has to be published too" in said
    assert "`git " not in said.partition("made these before the start")[2]


@pytest.mark.parametrize("up", [True, False])
@pytest.mark.parametrize("since", [True, False])
def test_a_landed_commit_is_named_and_nothing_takes_it_out(
    config: paths.HarnessPaths, tmp_path: Path, since: bool, up: bool
) -> None:
    """A writer's branch went into the item's by a fast-forward, and is gone.

    Another writer goes on from there. So somebody else has the commit, and no log shows who
    made it. The line has the item's own change alone, or nothing.
    """
    root, area = remote(tmp_path), tmp_path / "area"
    one, two = tmp_path / "one", tmp_path / "two"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "worktree", "add", "-qb", "topic", str(area))
    wid = start(config, area, "item") if since else ""
    git(root, "worktree", "add", "-qb", "one", str(one), "topic")
    landed = change(one, "1\n2\nlanded\n4\n5\n")
    git(area, "merge", "-q", "--ff-only", "one")
    git(root, "worktree", "remove", "--", str(one))
    git(root, "branch", "-D", "one")
    git(root, "worktree", "add", "-qb", "two", str(two), "topic")
    change(two, "still open", "more")
    wid = wid or start(config, area, "item")
    change(area, "mine\n2\nlanded\n4\n5\n")
    submit(config, area, wid)
    line = "mine\n2\n3\n4\n5\n" if up else "1\n2\n3\n4\nof a peer\n"
    git(root, "update-ref", LINE, change(root, line))
    closed = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = closed["decision"]["parity"]["issues"]
    said = issue["message"]
    assert not closed["ok"] and f"{landed[:7]} " in said
    assert f"{landed[:7]}  " in listed_by_the_only_command(said, root)


def finished_before(root: Path, area: Path, made: str) -> str:
    """The branch of an item with a commit from before the start, which its log can show."""
    first = area if "branch" in made else area.with_name("made")
    how = ["-b", "topic"] if first == area else ["--detach"]
    git(root, "worktree", "add", "-q", *how, str(first), LINE)
    own = change(first, "1\n2\nown\n4\n5\n")
    if first != area:
        git(first, "switch", "-qc", "topic")
        git(root, "worktree", "remove", "--", str(first))
        git(root, "worktree", "add", "-q", str(area), "topic")
    return own


# Who has the item's older commit by now, and where that was made. Where the log or the folder is
# gone, no log shows it.
NO_LOG = ("in a branch whose log is gone", "in a folder that is gone")
BY_NOW = [
    *((has, "in the branch") for has in ("an item on it", "a branch on it")),
    *(
        (has, made)
        for has in ("an item on top", "a branch on top", "a remote copy")
        for made in ("in the branch", *NO_LOG)
    ),
]


@pytest.mark.parametrize("alone", [True, False])
@pytest.mark.parametrize(("has", "made"), BY_NOW)
def test_who_got_a_commit_from_the_item_does_not_say_whose_it_is(
    config: paths.HarnessPaths, tmp_path: Path, has: str, made: str, alone: bool
) -> None:
    """The line has the item's second change alone, or nothing. The first is published nowhere."""
    root, area, above = remote(tmp_path), tmp_path / "area", tmp_path / "above"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    own = finished_before(root, area, made)
    wid = start(config, area, "item")
    tip = change(area, "mine\n2\nown\n4\n5\n")
    submit(config, area, wid)
    if "remote" in has:
        git(root, "update-ref", "refs/remotes/origin/next", tip)
    else:
        git(
            root,
            "worktree",
            "add",
            "-qb",
            "next",
            str(above),
            tip if "top" in has else own,
        )
        later = work.start_work(
            config, above, WRITER, title="on top", raw_files=["item"], offline=True
        )
        assert later["item"]["id"] != wid
        change(above, (above / "item").read_text().replace("5", "on top"))
        if "item" in has:
            submit(config, above, later["item"]["id"])
    if "log is gone" in made:
        git(root, "reflog", "expire", "--expire=now", "--all")
    line = "mine\n2\n3\n4\n5\n" if alone else "1\n2\n3\n4\nof a peer\n"
    git(root, "update-ref", LINE, change(root, line))
    closed = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = closed["decision"]["parity"]["issues"]
    assert not closed["ok"] and own[:7] in issue["message"]
    assert " rebase " not in issue["message"]


# Who had the item's older commit before the item's own branch had it.
HAD = (
    "a branch",
    "a branch that was reset to it",
    "a branch that was fast-forwarded to it",
    "a remote branch",
    "another item's hand-in",
)


@pytest.mark.parametrize("has", HAD)
def test_whoever_only_has_a_commit_does_not_say_whose_it_is(
    config: paths.HarnessPaths, tmp_path: Path, has: str
) -> None:
    """No log shows who made it. The line has the item's own change alone.

    A thread that moves to another machine comes there without its logs. So whatever was
    there before looks older than the item's own branch.
    """
    root, area, there = remote(tmp_path), tmp_path / "area", tmp_path / "there"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "worktree", "add", "-q", "--detach", str(there), LINE)
    older = change(there, "1\n2\n3\n4\nolder\n")
    if "hand-in" in has:
        begun = work.start_work(
            config, there, WRITER, title="other", raw_files=["item"], offline=True
        )
        submit(config, there, begun["item"]["id"])
    git(root, "worktree", "remove", "--", str(there))
    if "that was" in has:
        git(root, "worktree", "add", "-qb", "other", str(there), LINE)
        how = ["reset", "--hard"] if "reset" in has else ["merge", "--ff-only"]
        git(there, how[0], "-q", how[1], older)
    elif "remote" in has:
        git(root, "update-ref", "refs/remotes/origin/other", older)
    elif "hand-in" not in has:
        git(root, "branch", "other", older)
    git(root, "worktree", "add", "-qb", "topic", str(area), older)
    wid = start(config, area, "item")
    change(area, "mine\n2\n3\n4\nolder\n")
    submit(config, area, wid)
    git(root, "update-ref", LINE, change(root, "mine\n2\n3\n4\n5\n"))
    closed = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = closed["decision"]["parity"]["issues"]
    assert not closed["ok"] and f"{older[:7]} " in issue["message"]


@pytest.mark.parametrize("how", ["renamed", "copied", "copied twice"])
def test_a_log_that_was_taken_along_still_speaks_for_the_items_branch(
    config: paths.HarnessPaths, tmp_path: Path, how: str
) -> None:
    """A backup has the log of the item's branch, which was made again after that."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    older = finished_before(root, area, "in the branch")
    if how == "renamed":
        git(area, "branch", "-m", "topic", "backup")
    else:
        git(area, "branch", "-c", "topic", "backup")
        if "twice" in how:
            git(area, "branch", "-c", "backup", "second")
            git(area, "branch", "-D", "backup")
        git(area, "switch", "-q", "--detach")
        git(area, "branch", "-D", "topic")
    git(area, "switch", "-qc", "topic")
    wid = start(config, area, "item")
    change(area, "mine\n2\nown\n4\n5\n")
    submit(config, area, wid)
    git(root, "update-ref", LINE, change(root, "mine\n2\n3\n4\n5\n"))
    closed = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = closed["decision"]["parity"]["issues"]
    said = issue["message"].partition("made these before the start")[2]
    assert not closed["ok"] and f"{older[:7]} " in said


@pytest.mark.parametrize("other", ["picked it", "is the parent"])
def test_what_two_logs_say_that_they_made_is_the_items(
    config: paths.HarnessPaths, tmp_path: Path, other: str
) -> None:
    """A pick onto the same parent in the same second gives the very same commit.

    And `git branch -c` copies the log. If the item's branch is such a copy of the parent,
    this refuses too much: the commit is the parent's.
    """
    root, area, there = remote(tmp_path), tmp_path / "area", tmp_path / "there"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "worktree", "add", "-qb", "other", str(there), LINE)
    with patch.dict("os.environ", GIT_COMMITTER_DATE="@1700000000 +0000"):
        if "picked" in other:
            git(root, "worktree", "add", "-qb", "topic", str(area), LINE)
            older = change(area, "1\n2\n3\n4\nolder\n")
            git(there, "cherry-pick", older)
        else:
            older = change(there, "1\n2\n3\n4\nolder\n")
            git(there, "branch", "-c", "topic")
            git(root, "worktree", "add", "-q", str(area), "topic")
    assert git(there, "rev-parse", "HEAD").decode().strip() == older
    wid = start(config, area, "item")
    change(area, "mine\n2\n3\n4\nolder\n")
    submit(config, area, wid)
    git(root, "update-ref", LINE, change(root, "mine\n2\n3\n4\n5\n"))
    closed = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = closed["decision"]["parity"]["issues"]
    said = issue["message"].partition("made these before the start")[2]
    assert not closed["ok"] and f"{older[:7]} " in said


@pytest.mark.parametrize("open_then", [False, True])
@pytest.mark.parametrize("closes", [0, 1])
def test_two_items_that_handed_in_the_same_commit_are_no_proof_for_each_other(
    config: paths.HarnessPaths, tmp_path: Path, closes: int, open_then: bool
) -> None:
    """One commit can do the work of two items. Nobody has published it."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "a peer's", "other"))
    git(root, "worktree", "add", "-qb", "topic", str(area), LINE)
    own, wids = "" if open_then else change(area, "the work of both"), list[str]()
    for title in ("one", "two"):
        begun = work.start_work(
            config, area, WRITER, title=title, raw_files=["item"], offline=True
        )
        wids.append(begun["item"]["id"])
        own = own or change(area, "the work of both")
        submit(config, area, wids[-1])
    git(root, "update-ref", LINE, change(root, "of a peer", "more"))
    closed = work.done_work(config, root, WRITER, work_id=wids[closes])
    assert wids[0] != wids[1] and not closed["ok"]
    assert "does not contain it" in str(closed["decision"]["parity"]["issues"])
    git(root, "merge", "-q", "--no-edit", own)
    git(root, "update-ref", LINE, "main")
    assert work.done_work(config, root, WRITER, work_id=wids[closes])["ok"]


# What another item in the same folder hands in. Its hand-in has the first item's older commit.
SECOND = (
    "its own commit",
    "the older commit",
    "the older commit, from the same branch",
)


@pytest.mark.parametrize("hands_in", SECOND)
def test_no_other_item_outranks_the_log_by_its_hand_in(
    config: paths.HarnessPaths, tmp_path: Path, hands_in: str
) -> None:
    """Git's log says that the first item's branch made that commit. Nobody has published it."""

    def edit(folder: Path, old: str, new: str) -> str:
        return change(folder, (folder / "item").read_text().replace(old, new))

    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    older, same = finished_before(root, area, "in the branch"), "same" in hands_in

    def second() -> None:
        begun = work.start_work(
            config, area, WRITER, title="second", raw_files=["item"], offline=True
        )
        if "own" in hands_in:
            edit(area, "5", "of the second")
        submit(config, area, begun["item"]["id"])

    if same:
        second()
    wid = start(config, area, "item")
    edit(area, "1", "mine")
    submit(config, area, wid)
    if not same:
        git(area, "switch", "-qc", "side", older)
        second()
        git(area, "switch", "-q", "topic")
    line = edit(root, "1", "mine")
    if "own" in hands_in:
        line = edit(root, "5", "of the second")
    git(root, "update-ref", LINE, line)
    closed = work.done_work(config, root, WRITER, work_id=wid)
    [issue] = closed["decision"]["parity"]["issues"]
    said = issue["message"].partition("made these before the start")[2]
    assert not closed["ok"] and f"{older[:7]} " in said


def test_two_items_with_the_same_hand_in_say_nothing_of_what_lies_below(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    """No log shows who made the first commit. The line has the second one alone, which both handed in."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    lost = finished_before(root, area, "in a folder that is gone")
    change(area, "of both\n2\nown\n4\n5\n")
    wids = list[str]()
    for title in ("one", "two"):
        begun = work.start_work(
            config, area, WRITER, title=title, raw_files=["item"], offline=True
        )
        wids.append(begun["item"]["id"])
        submit(config, area, wids[-1])
    git(root, "update-ref", LINE, change(root, "of both\n2\n3\n4\n5\n"))
    for wid in wids:
        closed = work.done_work(config, root, WRITER, work_id=wid)
        [issue] = closed["decision"]["parity"]["issues"]
        assert not closed["ok"] and f"{lost[:7]} " in issue["message"]


def test_an_item_does_not_take_over_what_it_was_only_started_on(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    """It changed nothing itself, and its hand-in names the unpublished commit of a parent."""
    root, above, area = remote(tmp_path), tmp_path / "above", tmp_path / "area"
    git(root, "worktree", "add", "-qb", "parent", str(above))
    change(above, "unfinished")
    git(root, "worktree", "add", "-qb", "topic", str(area), "parent")
    wid = start(config, area, "item")
    submit(config, area, wid)
    git(root, "update-ref", LINE, change(root, "of a peer", "other"))
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


def test_an_item_does_not_take_over_what_another_one_made_in_the_same_folder(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    """It hands in the commit unchanged. The folder is on no branch, so no log says who made it."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "worktree", "add", "-q", "--detach", str(area), LINE)
    now = int(time.time())
    first = work.start_work(
        config,
        area,
        WRITER,
        title="first",
        raw_files=["item"],
        offline=True,
        now=now - 100,
    )["item"]["id"]
    change(area, "of the first")
    given_up = work.done_work(
        config,
        area,
        WRITER,
        work_id=first,
        unverified_close=True,
        unverified_reason="given up",
        now=now + 5,
    )
    wid = start(config, area, "item")
    submit(config, area, wid)
    git(root, "update-ref", LINE, change(root, "of a peer", "other"))
    assert given_up["ok"] and wid != first
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize(
    "log",
    ["expired", "never kept", "of no branch", "of a branch that is gone", "in main"],
)
def test_a_silent_log_never_says_that_a_commit_is_somebody_elses(
    config: paths.HarnessPaths, tmp_path: Path, log: str
) -> None:
    """The work was finished before the start, handed in and never published."""
    root, area = remote(tmp_path), tmp_path / "area"
    first = git(root, "rev-parse", "HEAD").decode().strip()
    if log == "never kept":
        git(root, "config", "core.logAllRefUpdates", "false")
    if log == "in main":
        # A clone has the branch of the line where the other repository had it.
        finished = change(root, "the work")
        git(root, "worktree", "add", "-qb", "topic", str(area))
    else:
        git(root, "worktree", "add", "-q", "--detach", str(area))
        if log != "of no branch":
            git(area, "switch", "-qc", "scratch" if "gone" in log else "topic")
        finished = change(area, "the work")
    if "of" in log:
        git(area, "switch", "-qc", "topic")
    if "gone" in log:
        git(root, "branch", "-D", "scratch")
    wid = start(config, area, "item")
    submit(config, area, wid)
    if log == "expired":
        git(root, "reflog", "expire", "--expire=now", "--all")
    peers = ("commit-tree", first + "^{tree}", "-p", first, "-m", "of a peer")
    line = git(root, *peers).decode().strip()
    git(root, "update-ref", LINE, line)
    refused = work.land_work(config, root, WRITER, work_id=wid, landed_sha=line)
    assert not refused["ok"] and f"{finished[:7]} the work" in str(refused["reasons"])


@pytest.mark.parametrize("newer", [False, True])
def test_a_second_branch_does_not_take_the_items_only_work_away(
    config: paths.HarnessPaths, tmp_path: Path, newer: bool
) -> None:
    """It was finished on the item's own branch. Then somebody made another one of that."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "worktree", "add", "-qb", "topic", str(area))
    work_done = tip = change(area, "the work\n2\n3\n4\n5\n")
    git(root, "branch", "integration", "topic")
    wid = start(config, area, "item")
    line = "1\n2\n3\n4\n5\n"
    if newer:
        line = "1\n2\n3\n4\nmore\n"
        tip = change(area, line.replace("1", "the work"))
    submit(config, area, wid)
    published = change(root, line) if newer else git(root, "rev-parse", LINE).decode()
    published = published.strip()
    git(root, "update-ref", LINE, published)
    refused = [
        work.done_work(config, root, WRITER, work_id=wid),
        work.land_work(config, root, WRITER, work_id=wid, landed_sha=published),
    ]
    for one in refused:
        assert not one["ok"] and f"{work_done[:7]} the work" in str(one["reasons"])
    git(root, "update-ref", LINE, tip)
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]


@pytest.mark.parametrize(
    "how", ["rebase", "pull", "cherry-pick", "patch", "revert", "rebase, then amend"]
)
def test_a_copy_that_the_items_branch_made_is_its_work_whoever_has_it(
    config: paths.HarnessPaths, tmp_path: Path, how: str
) -> None:
    """The first of two older commits is published nowhere. The line has the second alone."""
    root, area = remote(tmp_path), tmp_path / "area"
    first = change(root, "1\n2\n3\n4\n5\n")
    git(root, "update-ref", LINE, first)
    git(root, "worktree", "add", "-qb", "topic", str(area))
    own = change(area, "own\n2\n3\n4\n5\n")
    if "rebase" in how:
        change(area, "own\n2\n3\n4\nnext\n")
    git(root, "update-ref", LINE, change(root, "of a peer", "other"))
    if "rebase" in how:
        git(area, "rebase", "-q", LINE)
    elif how == "pull":
        git(area, "pull", "-q", "--rebase", ".", "main")
    elif how == "revert":
        # The peer's change is the one that the item is to take back.
        git(root, "update-ref", LINE, change(root, "own\n2\n3\n4\n5\n"))
        git(area, "reset", "-q", "--hard", LINE)
        git(area, "revert", "--no-edit", "HEAD")
    else:
        patch = git(root, "format-patch", "--stdout", "-1", own)
        git(area, "reset", "-q", "--hard", LINE)
        if how == "patch":
            git(area, "am", "-q", data=patch)
        else:
            git(area, "cherry-pick", own)
    if "amend" in how:
        # Now only the log of the rebase leads to the first of the two.
        git(area, "commit", "-q", "--amend", "-m", "in other words")
    older = git(area, "rev-list", "--reverse", LINE + "..HEAD").decode().split()
    git(root, "branch", "integration", "topic")
    wid = start(config, area, "item")
    mine = (area / "item").read_text().replace("3", "mine")
    change(area, mine)
    submit(config, area, wid)
    line = git(root, "show", LINE + ":item").decode().replace("3", "mine")
    if "rebase" in how:
        line = line.replace("5", "next")
    sha = change(root, line)
    git(root, "update-ref", LINE, sha)
    for closed in (
        work.land_work(config, root, WRITER, work_id=wid, landed_sha=sha),
        work.done_work(config, root, WRITER, work_id=wid),
    ):
        assert not closed["ok"] and older[0][:7] in str(closed["reasons"])


@pytest.mark.parametrize(
    "how",
    ["rebase", "own work rebased", "rebase in place", "fast-forward", "reset", "merge"],
)
def test_what_the_items_branch_only_took_over_stays_with_the_parent_branch(
    config: paths.HarnessPaths, tmp_path: Path, how: str
) -> None:
    """The parent's commit came by this way before the start. The line has all but that one."""
    root, above, area = remote(tmp_path), tmp_path / "above", tmp_path / "area"
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    git(root, "worktree", "add", "-qb", "topic", str(area))
    if how in ("own work rebased", "merge"):
        change(area, "own\n2\n3\n4\n5\n")
    git(root, "worktree", "add", "-qb", "parent", str(above), LINE)
    below = change(above, "1\n2\n3\n4\nunfinished\n")
    if how == "rebase in place":
        # It takes the second of three commits out. The parent's below that stays as it is.
        git(area, "reset", "-q", "--hard", "parent")
        git(area, "commit", "-q", "--allow-empty", "-m", "too much")
        change(area, "own\n2\n3\n4\nunfinished\n")
        git(area, "-c", "sequence.editor=sed -i 2d", "rebase", "-qi", LINE)
        assert git(area, "rev-parse", "HEAD~").decode().strip() == below
    else:
        ways = {
            "fast-forward": "merge --ff-only",
            "reset": "reset --hard",
            "merge": "merge",
        }
        git(area, *ways.get(how, "rebase").split(), "-q", "parent")
    text = (area / "item").read_text()
    assert "unfinished" in text and below in git(area, "rev-list", "HEAD").decode()
    wid = start(config, area, "item")
    change(area, text.replace("3", "mine"))
    submit(config, area, wid)
    sha = change(root, text.replace("3", "mine").replace("unfinished", "5"))
    git(root, "update-ref", LINE, sha)
    closed = work.land_work(config, root, WRITER, work_id=wid, landed_sha=sha)
    decided = closed["decision"]["parity"]
    assert closed["ok"] and decided["work_elsewhere"] == [], closed["reasons"]
    assert "does not have" in str(decided["warnings"])


@pytest.mark.parametrize("by", ["done", "hand-in"])
def test_a_fix_from_before_an_opening_does_not_make_older_work_of_a_peer_count(
    config: paths.HarnessPaths, tmp_path: Path, by: str
) -> None:
    """M-39: the opening found both, the fix in its folder and a peer's newer change in the root."""
    root, area = remote(tmp_path), tmp_path / "area"
    git(root, "worktree", "add", "-qb", "topic", str(area))
    wid = with_ticket(config, root)
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\n5\n"))
    assert work.done_work(config, root, WRITER, work_id=wid)["ok"]
    git(area, "merge", "-q", "--ff-only", LINE)
    fix = change(area, "the fix\n2\n3\n4\n5\n")
    git(root, "update-ref", LINE, change(root, "1\n2\n3\n4\na peer's\n"))
    assert with_ticket(config, area) == wid
    git(area, "switch", "-q", "--detach")
    git(area, "merge", "-q", "--no-edit", LINE)
    git(area, "update-ref", LINE, "HEAD")
    git(area, "switch", "-q", "topic")
    if by == "hand-in":
        submit(config, area, wid)
    closed = work.done_work(config, area, WRITER, work_id=wid)
    decided = closed["decision"]["parity"]
    assert closed["ok"] and decided["commits"] == {"repo": fix}
    assert decided["work_elsewhere"] == []


def test_changes_after_submission_are_named_but_do_not_revoke_it(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item")
    pin = change(root, "first")
    submit(config, root, wid)
    git(root, "update-ref", LINE, pin)
    git(root, "switch", "-qc", "next")
    later = change(root, "second")
    closed = work.done_work(config, root, WRITER, work_id=wid)
    assert closed["ok"] and closed["decision"]["parity"]["commits"] == {"repo": pin}
    said = str(closed["decision"]["parity"]["warnings"])
    assert all(value in said for value in (pin, later, "next", str(root)))


def test_an_unobserved_branch_is_not_claimed_and_the_start_is_reported(
    config: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import harness_cli

    root = remote(tmp_path)
    base = git(root, "rev-parse", "HEAD").decode().strip()
    wid = start(config, root, "item")
    git(root, "switch", "-qc", "unseen")
    change(root, "other")
    git(root, "switch", "-q", "main")
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    capsys.readouterr()
    assert harness_cli.main(["work", "done", wid, "--workspace", str(root)]) == 0
    warning = capsys.readouterr().out.splitlines()[1]
    assert (
        base in warning
        and "parity_item_unchanged" in warning
        and "unseen" not in warning
    )


@pytest.mark.parametrize("handed", [False, True])
def test_squash_keeps_an_independent_edit_in_the_same_file(
    config: paths.HarnessPaths, tmp_path: Path, handed: bool
) -> None:
    root = remote(tmp_path)
    middle = "middle\n" * 12
    before = change(root, "old\n" + middle + "end\n")
    git(root, "update-ref", LINE, before)
    wid = start(config, root, "item", "other")
    git(root, "switch", "-qc", "feature")
    change(root, "new\n" + middle + "end\n")
    if handed:
        submit(config, root, wid, "item", "other")
    else:
        work.verify_work(config, root, WRITER, work_id=wid, run_tests=False)
    git(root, "switch", "-q", "main")
    change(root, "peer", "other")
    merged = change(root, "new\n" + middle + "peer\n")
    git(root, "update-ref", LINE, merged)
    objects = set((root / ".git/objects").glob("*/*"))
    answer = work.done_work(config, root, WRITER, work_id=wid)
    assert answer["ok"] and not answer["decision"]["parity"]["work_elsewhere"]
    assert objects == set((root / ".git/objects").glob("*/*"))


@pytest.mark.parametrize("case", ["clean", "helper", "conflict"])
def test_a_stack_that_merged_the_line_uses_both_inherited_bases(
    config: paths.HarnessPaths, tmp_path: Path, case: str
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "-qc", "feature")
    change(root, "base", "base.txt")
    wid = start(config, root, "item")
    git(root, "switch", "-q", "main")
    peer = change(
        root, "first on line", "base.txt" if case == "conflict" else "peer.txt"
    )
    git(root, "switch", "-q", "feature")
    # Integrate the line, deliberately resolving the base conflict in our favour.
    git(root, "merge", "-q", "--no-edit", "-Xours", peer)
    source = change(root, "work")
    if case == "helper":
        source = change(root, "only here", "helper")
    submit(config, root, wid)
    git(root, "switch", "-q", "main")
    change(root, "reviewed", "base.txt")
    change(root, "work")
    merged = change(root, "another edit", "peer.txt")
    git(root, "update-ref", LINE, merged)
    result = work.land_work(config, root, WRITER, work_id=wid, landed_sha=merged)
    if case == "clean":
        assert result["ok"], result["reasons"]
    else:
        assert not result["ok"]
        assert source in str(result["reasons"]) and merged in str(result["reasons"])
        if case == "conflict":
            assert "could not merge" in str(result["reasons"])


@pytest.mark.parametrize("legacy", [False, True])
def test_two_published_folders_cannot_certify_each_others_work(
    config: paths.HarnessPaths, tmp_path: Path, legacy: bool
) -> None:
    root = remote(tmp_path)
    wid = start(config, root, "item", "second")
    first = tmp_path / "one"
    second = tmp_path / "two"
    for area in (first, second):
        git(root, "worktree", "add", "-qb", area.name, str(area))
    mine = change(first, "one")
    theirs = change(second, "two", "second")
    for area in (first, second):
        work.verify_work(config, area, WRITER, work_id=wid, run_tests=False)
    git(root, "merge", "--ff-only", mine)
    git(root, "merge", "--no-edit", theirs)
    git(root, "update-ref", LINE, "HEAD")
    if legacy:
        with work.open_db(config, root, write=True) as db:
            db.execute(
                "UPDATE work_events SET meta_json='{}' WHERE kind='start' AND work_id=?",
                (wid,),
            )
    closed = work.done_work(config, first, WRITER, work_id=wid)
    assert closed["ok"] and not closed["certified"]
    assert closed["decision"]["certification"]["state"] == "verified"
    projection = closed["decision"]["parity"]
    assert projection["commits"] == {"repo": mine}
    assert theirs in {p.commit for p in projection["work_elsewhere"]}


def test_naming_a_peer_commit_cannot_hide_work_after_a_detached_start(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = remote(tmp_path)
    git(root, "switch", "--detach", "-q")
    wid = start(config, root, "item")
    git(root, "switch", "-qc", "topic")
    tip = change(root, "work")
    git(root, "switch", "-q", "main")
    peer = change(root, "unrelated", "peer")
    git(root, "update-ref", LINE, peer)
    git(root, "switch", "-q", "topic")
    refused = work.land_work(config, root, WRITER, work_id=wid, landed_sha=peer)
    assert not refused["ok"]
    (issue,) = refused["decision"]["parity"]["issues"]
    assert tip in issue["next_command"] and "--unverified-close" in issue["message"]
    git(root, "update-ref", LINE, tip)
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    follow(issue["next_command"])


def test_close_cost_does_not_depend_on_the_number_of_items(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    import sqlite3
    import subprocess

    root = remote(tmp_path)
    wid = start(config, root, "item")
    git(root, "switch", "-qc", "feature")
    tip = change(root, "only here")
    work.verify_work(config, root, WRITER, work_id=wid, run_tests=False)
    git(root, "switch", "-q", "main")

    def refuse() -> None:
        out = work.done_work(config, root, WRITER, work_id=wid)
        assert not out["ok"] and tip in str(out["reasons"])

    refuse()
    connect = sqlite3.connect
    queries: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(queries.append)
        return db

    costs: list[tuple[int, int]] = []
    for size in (1, 1000):
        with work.open_db(config, root, write=True) as db:
            if size > 1:
                db.execute(
                    "WITH RECURSIVE seq(i) AS (SELECT 2 UNION ALL SELECT i+1 FROM seq WHERE i<1000) "
                    "INSERT INTO work_items(id,title,thread_id,created_at,updated_at) "
                    "SELECT 'unit-'||i,'Other','peer',1,1 FROM seq"
                )
            assert db.execute("SELECT count(*) FROM work_items").fetchone()[0] == size
        queries.clear()
        with (
            patch.object(sqlite3, "connect", traced),
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs,
        ):
            refuse()
        costs.append((runs.call_count, len(queries)))
    assert costs[0] == costs[1] and all(costs[0])
    print("Close processes and SQL at 1 and 1,000 items", costs)
