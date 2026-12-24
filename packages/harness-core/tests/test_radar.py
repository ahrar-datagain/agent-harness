"""Unit and scale tests for harness_core.radar (shared-checkout radar, brief, land-check, hooks)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from harness_core import locks, paths, radar
from harness_core.coordination import commands, delivery, engine, updates
from harness_core.coordination.store import Store, actor_for_thread
from harness_core.coordination.view import View


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)


def _cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve({"HOME": str(tmp_path)})


def test_actor_uses_direct_t3_thread_id() -> None:
    a = radar.current_actor(
        {
            "T3CODE_THREAD_ID": "0ba0a7b0-5b76-4f3b-b264-c8f269104bdc",
            "ANTIGRAVITY_CONVERSATION_ID": "conv-1",
        }
    )
    assert a.thread_id == "0ba0a7b0-5b76-4f3b-b264-c8f269104bdc"
    assert a.provider == "antigravity"
    assert a.steerable is True


def test_multi_repo_discovery_and_unified_workspace(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "mono"
    _init_git(ws)
    be = ws / "backend"
    fe = ws / "frontend"
    _init_git(be)
    _init_git(fe)

    repos = radar.discover_repos(ws)
    assert repos == [ws.resolve(), be.resolve(), fe.resolve()]
    # Resolving from inside a child repo unifies to the parent mono-workspace.
    nested_dir = be / "app" / "routes"
    nested_dir.mkdir(parents=True)
    assert radar.resolve_workspace(nested_dir, config=cfg) == ws.resolve()


def _link(checkout: Path, main: Path) -> Path:
    checkout.mkdir(parents=True)
    slot = main / ".git" / "worktrees" / checkout.name
    (checkout / ".git").write_text(f"gitdir: {os.path.relpath(slot, checkout)}\n")
    return checkout


@pytest.mark.parametrize("count", [1, 2, 15])
def test_linked_neighbours_are_one_repository(tmp_path: Path, count: int) -> None:
    cfg = _cfg(tmp_path)
    main = tmp_path / "source"
    _init_git(main)
    holder = tmp_path / "checkouts"
    copies = [_link(holder / f"task-{i}", main) for i in range(count)]
    here = copies[0]
    (here / "src").mkdir()
    root = radar.resolve_workspace(here / "src", config=cfg)
    assert root == here
    assert radar.workspace_id(root) == radar.workspace_id(main)
    assert set(radar.discover_repos(holder)) == set(copies)
    main.rename(tmp_path / "moved")
    assert radar.resolve_workspace(here, config=cfg) == here


def test_main_and_its_links_need_a_second_owner_to_share(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    parent = tmp_path / "group"
    main = parent / "source"
    _init_git(main)
    link = _link(parent / "task", main)
    other_link = _link(parent / "copy", main)
    assert radar.resolve_workspace(main, config=cfg) == main
    assert radar.resolve_workspace(link, config=cfg) == link
    radar.claim_paths(cfg, link, radar.Actor("one", "codex", True), [link / "file.py"])
    _, conflicts = radar.claim_paths(
        cfg,
        radar.resolve_workspace(other_link, config=cfg),
        radar.Actor("two", "claude", True),
        [other_link / "file.py"],
    )
    assert [(c.thread_id, c.path) for c in conflicts] == [("one", "file.py")]
    second = parent / "other"
    _init_git(second)
    peer = _link(parent / "peer", second)
    for member in (main, link, other_link, second, peer):
        assert radar.resolve_workspace(member, config=cfg) == parent


def test_board_precedes_markers_and_distinct_owners(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    parent = tmp_path / "group"
    main = tmp_path / "source"
    _init_git(main)
    link = _link(parent / "task", main)
    (parent / "t3.json").write_text("{}")
    assert radar.resolve_workspace(link, config=cfg) == parent
    _init_git(parent / "other")
    board = cfg.teams_dir / radar.workspace_id(main)
    board.mkdir(parents=True)
    (board / "work.sqlite3").touch()
    assert radar.resolve_workspace(link, config=cfg) == link


def test_unreadable_pointer_does_not_establish_a_second_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    main = tmp_path / "group" / "source"
    _init_git(main)
    link = _link(main.parent / "task", main)
    read = Path.read_text

    def unreadable(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == link / ".git":
            raise PermissionError
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert radar.resolve_workspace(main, config=cfg) == main
    assert radar.resolve_workspace(link, config=cfg) == link


def test_workspace_walk_shares_reads_only_within_one_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    main = tmp_path / "source"
    _init_git(main)
    parent = tmp_path / "copies"
    here = _link(parent / "0000", main)
    reads: list[Path] = []
    read = Path.read_text

    def counted(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.name == ".git":
            reads.append(path)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    assert radar.resolve_workspace(here, config=cfg) == here
    assert not reads
    for i in range(1, 1000):
        _link(parent / f"{i:04}", main)
    (cfg.teams_dir / "unrelated").mkdir(parents=True)
    assert radar.resolve_workspace(here, config=cfg) == here
    assert len(reads) == len(set(reads)) == 1000
    reads.clear()
    (cfg.teams_dir / "unrelated").rmdir()
    _init_git(tmp_path / "other")
    (parent / "0001/.git").write_text(f"gitdir: {tmp_path}/other/.git/worktrees/peer\n")
    assert radar.resolve_workspace(here, config=cfg) == parent
    assert len(reads) == 2


def test_claim_collision_release_and_configurable_lease(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "repo"
    _init_git(ws)
    (ws / "app.py").write_text("print('hi')\n")

    a1 = radar.Actor("thread-alpha", "antigravity", True)
    a2 = radar.Actor("thread-beta", "codex", True)

    # Configure custom lease (30m) and confirm it persists across reads and isolates other workspaces.
    saved = radar.configure(cfg, ws, lease_minutes=30, scratch_warn_mb=128)
    assert saved == {
        "lease_minutes": 30,
        "scratch_warn_mb": 128,
        "scratch_cache_seconds": radar.DEFAULT_SCRATCH_CACHE_SECONDS,
        "session_step_budget": 1_200_000,
        "enabled": True,
        "whispers": True,
    }
    other = tmp_path / "other"
    _init_git(other)
    _, other_cfg = radar.active_claims(cfg, other)
    assert other_cfg["lease_minutes"] == radar.DEFAULT_LEASE_MINUTES

    t0 = 1_800_000_000
    claimed, col1 = radar.claim_paths(
        cfg, ws, a1, ["app.py"], goal="Refactor catalog", now=t0
    )
    assert claimed == ["app.py"]
    assert col1 == []

    # Second thread claiming the same file sees immediate peer collision with steerable thread ID.
    _, col2 = radar.claim_paths(
        cfg, ws, a2, ["app.py", "extra.py"], goal="Add field", now=t0 + 60
    )
    assert len(col2) == 1
    assert col2[0].thread_id == "thread-alpha"
    assert col2[0].goal == "Refactor catalog"

    snap = radar.snapshot(
        cfg, ws, self_thread="thread-beta", include_scratch=False, now=t0 + 120
    )
    assert len(snap["collisions"]) == 1
    assert snap["collisions"][0]["path"] == "app.py"
    text = radar.format_radar_text(snap)
    assert "COLLISIONS (1)" in text and "thread-alpha" in text and "thread-beta" in text

    # After lease expires (30m = 1800s), alpha's claim auto-prunes cleanly.
    pruned = radar.prune_expired(cfg, ws, now=t0 + 1900)
    assert pruned >= 1
    remaining, _ = radar.active_claims(cfg, ws, now=t0 + 1900)
    assert remaining == []

    # Explicit release works cleanly.
    radar.claim_paths(cfg, ws, a1, ["app.py", "b.py"], now=t0 + 2000)
    assert radar.release_paths(cfg, ws, "thread-alpha", ["app.py"]) == 1
    left, _ = radar.active_claims(cfg, ws, now=t0 + 2001)
    assert [c.path for c in left] == ["b.py"]
    assert radar.release_paths(cfg, ws, "thread-alpha") == 1


def test_claim_and_release_constant_sql_1_vs_1000(tmp_path: Path) -> None:
    """Scale Architect check: SQL statement count stays identical for 1 path vs 1,000 paths."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "scale-repo"
    _init_git(ws)
    actor = radar.Actor("thread-scale", "antigravity", True)

    # Warm up DB schema once so DDL statements aren't counted.
    radar.claim_paths(cfg, ws, actor, ["warmup.py"], now=1_800_000_000)
    radar.release_paths(cfg, ws, actor.thread_id)

    orig_open = radar.open_db

    def count_sql(fn: object, *args: object, **kwargs: object) -> int:
        stmts: list[str] = []

        @contextmanager
        def tracked(c: paths.HarnessPaths, w: Path, *, write: bool = False):
            with orig_open(c, w, write=write) as conn:
                if conn is not None:
                    conn.set_trace_callback(stmts.append)
                try:
                    yield conn
                finally:
                    if conn is not None:
                        conn.set_trace_callback(None)

        radar.open_db = tracked  # type: ignore[assignment]
        try:
            assert callable(fn)
            fn(*args, **kwargs)
        finally:
            radar.open_db = orig_open  # type: ignore[assignment]
        # Exclude transaction control statements.
        return sum(
            1
            for s in stmts
            if not s.strip()
            .upper()
            .startswith(("PRAGMA", "BEGIN", "COMMIT", "ROLLBACK"))
        )

    one_claim = count_sql(
        radar.claim_paths, cfg, ws, actor, ["src/f0.py"], now=1_800_000_010
    )
    many_paths = [f"src/dir{i % 10}/file_{i}.py" for i in range(1000)]
    thousand_claim = count_sql(
        radar.claim_paths, cfg, ws, actor, many_paths, now=1_800_000_020
    )
    assert one_claim == thousand_claim

    one_rel = count_sql(radar.release_paths, cfg, ws, actor.thread_id, ["src/f0.py"])
    thousand_rel = count_sql(radar.release_paths, cfg, ws, actor.thread_id, many_paths)
    assert one_rel == thousand_rel


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "no_project",
        "healthy",
        "bad_json",
        "null",
        "incomplete",
        "broken_db",
        "cycle",
        "missing_edge",
    ],
)
def test_team_count_failure_is_visible_even_in_quiet_brief(
    tmp_path: Path, case: str
) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "workspace"
    ws.mkdir()
    empty_shm = tmp_path / "shm"
    empty_shm.mkdir()
    store = Store(cfg, ws)
    lead = actor_for_thread("lead")
    if case != "missing":
        commands.initialize(
            store,
            lead,
            name="example",
            tenant=actor_for_thread("tenant"),
            project_key=actor_for_thread("project"),
        )
        if case == "broken_db":
            store.file.write_bytes(b"invalid")
        else:
            with store.open(write=True) as db:
                if case == "no_project":
                    db.execute("DELETE FROM project")
                else:
                    # Incomplete legacy data is injected only after initialization.
                    db.execute(
                        """INSERT INTO events VALUES
                       (2,1,?,1,'work','one','request','d','{"note":"private-marker"}')""",
                        (lead,),
                    )
                    db.execute(
                        """INSERT INTO tasks(id,created,seq,owner,reviewer,objective,done_when,cancelled,input_pins)
                        VALUES('one',2,2,?,?,'inspect','checked',0,?)""",
                        (
                            lead,
                            actor_for_thread("judge"),
                            {"bad_json": "[", "null": "null"}.get(case, "[]"),
                        ),
                    )
                    if case != "healthy":
                        db.execute("""INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
                           SELECT id,seq,seq,owner,'record','passed','pass',reviewer,seq FROM tasks""")
                    if case == "incomplete":
                        db.execute("""INSERT INTO mandates(task,workflow,source,objective,done_when,applied_at)
                            VALUES('one','change','a','observe','checked',2)""")
            if case in ("cycle", "missing_edge"):
                with closing(sqlite3.connect(store.file)) as db:
                    db.execute("PRAGMA foreign_keys=OFF")
                    if case == "cycle":
                        db.execute(
                            """INSERT INTO tasks(id,created,seq,owner,objective,done_when,cancelled,input_pins)
                                    VALUES('two',3,2,?,'inspect','checked',0,'[]')""",
                            (lead,),
                        )
                        db.execute("INSERT INTO requires VALUES ('two','one')")
                    db.execute("INSERT INTO requires VALUES ('one','two')")
                    db.commit()

    text, snapshot = radar.build_brief(cfg, ws, quiet_if_clean=True, shm_root=empty_shm)
    hook = radar.context(
        "SessionStart",
        {"hook_event_name": "SessionStart", "cwd": str(ws)},
        cfg.state / "radar",
        config=cfg,
    )
    if case in ("missing", "no_project", "healthy"):
        assert "team_error" not in snapshot
        assert not text
        assert "unavailable" not in hook
        if case == "healthy":
            assert snapshot["team"]["open_tasks"] == 1
        else:
            assert snapshot["team"] is None
    else:
        assert snapshot["team"] is None
        assert snapshot["team_error"] == "open_count_unavailable"
        for message in (text, hook):
            assert "Team board open count unavailable." in message.splitlines()
            assert "private-marker" not in message and len(message.splitlines()) <= 10
    if case == "missing":
        assert not store.file.exists()


def test_brief_land_check_and_scratch_warnings(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "proj"
    _init_git(ws)
    clean_file = ws / "ok.py"
    clean_file.write_text("x = 1\n")
    secret_file = ws / "bad.py"
    # Synthetic non-example AWS-like key assembled at runtime for leak scanner calibration.
    fake_token = "".join(["AK", "IA", "98765432", "10ABCDEF"])
    secret_file.write_text(f"KEY = '{fake_token}'\n")
    neighbor_file = ws / "neighbor.py"
    neighbor_file.write_text("y = 2\n")

    # Clean solo brief stays silent under quiet_if_clean when no peers/warnings/20+ dirty files.
    empty_shm = tmp_path / "shm"
    empty_shm.mkdir()
    quiet_text, _ = radar.build_brief(
        cfg, ws, self_thread="me", quiet_if_clean=True, shm_root=empty_shm
    )
    assert quiet_text == ""

    # Peer claim + large scratch triggers concise <10-line brief.
    peer = radar.Actor("peer-thread-99", "codex", True)
    me = radar.Actor("my-thread-1", "antigravity", True)
    radar.claim_paths(cfg, ws, peer, ["neighbor.py"], goal="Editing neighbor")
    stale_dir = empty_shm / "stale-check"
    stale_dir.mkdir()
    blob = stale_dir / "blob.bin"
    with blob.open("wb") as fh:
        fh.truncate(17 * 1024 * 1024)
    old_ts = 1_700_000_000
    os.utime(stale_dir, (old_ts, old_ts))
    radar.configure(cfg, ws, scratch_warn_mb=16)

    brief, _ = radar.build_brief(
        cfg, ws, self_thread=me.thread_id, quiet_if_clean=True, shm_root=empty_shm
    )
    assert brief
    assert len(brief.splitlines()) <= 10
    assert "peer-thread-99" in brief
    assert "Scratch warning" in brief

    # land_check passes on clean owned file, counts unrelated dirty files, suggests path-scoped git add.
    radar.claim_paths(cfg, ws, me, ["ok.py"])
    ok_res = radar.land_check(cfg, ws, me, shm_root=empty_shm)
    assert ok_res["ok"] is True
    assert ok_res["safe_git_add"] == "git add -- ok.py"
    assert ok_res["unrelated_dirty_count"] == 2

    # land_check blocks on active peer collision.
    col_res = radar.land_check(cfg, ws, me, ["neighbor.py"], shm_root=empty_shm)
    assert col_res["ok"] is False
    assert col_res["collisions"][0]["path"] == "neighbor.py"

    # land_check blocks on leak hit (calibrated red!).
    leak_res = radar.land_check(cfg, ws, me, ["bad.py"], shm_root=empty_shm)
    assert leak_res["ok"] is False
    assert leak_res["leak_hits"]


def test_news_never_push_out_what_can_hurt_somebody_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, ws = _cfg(tmp_path), tmp_path / "work"
    _init_git(ws)
    (ws / "shared.py").write_text("a = 1\n")
    one, two = (radar.Actor(f"writer-{n}", "codex", True) for n in "12")
    for writer in (one, two):
        radar.claim_paths(cfg, ws, writer, ["shared.py"], goal="the same file")
    locks.acquire_lock(cfg, ws, one, "deploy")
    news = [f"Model news {n}" for n in range(6)]

    def model_news(_config: paths.HarnessPaths) -> list[str]:
        return news[:amount]

    monkeypatch.setattr(radar, "_model_reminders", model_news)

    def brief() -> list[str]:
        return radar.build_brief(cfg, ws, shm_root=tmp_path / "no")[0].splitlines()

    amount = 6
    lines = brief()
    collision, lock, first = (
        next(n for n, line in enumerate(lines) if line.startswith(begin))
        for begin in ("File collision", "Active locks", "Model news")
    )
    assert max(collision, lock) < first and len(lines) <= 10
    more = "4 more about model versions: harness roster"
    assert lines[first : first + 3] == [*news[:2], more]
    amount = 3
    assert brief()[first : first + 3] == news[:3]


def test_advisory_hooks_auto_claim_and_defer_collision_on_acp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    ws = tmp_path / "work"
    _init_git(ws)
    target = ws / "shared.py"
    target.write_text("a = 1\n")

    peer = radar.Actor("peer-live-1", "codex", True)
    radar.claim_paths(cfg, ws, peer, ["shared.py"], goal="Peer edit")

    monkeypatch.setenv("T3CODE_THREAD_ID", "acp-me-2")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-2")
    state = cfg.state / "radar"

    # ACP PostToolUse auto-claims and defers the advisory collision notice to PreInvocation.
    out_post = radar.acp_context(
        "PostToolUse",
        {
            "hookEventName": "PostToolUse",
            "conversationId": "conv-2",
            "cwd": str(tmp_path),  # cross-cwd! resolved from edited absolute Path
            "toolCall": {"name": "edit_file", "args": {"Path": str(target)}},
        },
        state,
        config=cfg,
    )
    assert out_post == ""
    notice = radar.acp_context(
        "PreInvocation",
        {"hookEventName": "PreInvocation", "conversationId": "conv-2"},
        state,
        config=cfg,
    )
    assert "peer-live-1" in notice and "shared.py" in notice
    # Delivered once (cleared after PreInvocation).
    assert (
        radar.acp_context(
            "PreInvocation",
            {"hookEventName": "PreInvocation", "conversationId": "conv-2"},
            state,
            config=cfg,
        )
        == ""
    )


def test_settled_and_cancelled_tasks_pruned_from_member_and_outbox(
    tmp_path: Path,
) -> None:
    """Fix for stale 'Delivery pending' rows from settled/cancelled tasks (like entry-check-1219)."""
    cfg = _cfg(tmp_path)
    ws = tmp_path / "team-repo"
    ws.mkdir()
    store = Store(cfg, ws)
    lead = actor_for_thread("t3-lead")
    worker = actor_for_thread("t3-worker")
    commands.initialize(store, lead, name="demo", host_project="proj-1")
    engine.execute(
        store,
        lead,
        {
            "op": "settings",
            "generation": 1,
            "position": 1,
            "request": "enable-delivery",
            "delivery": True,
        },
    )
    engine.execute(
        store,
        lead,
        {
            "op": "work",
            "id": "old-task",
            "generation": 1,
            "request": "w1",
            "objective": "Rehearsal",
            "done_when": "Done",
            "owner": worker,
        },
    )
    updates.connect(store, worker, "t3-worker")
    with store.open(write=True) as db:
        head = db.execute("SELECT updated FROM project").fetchone()[0]
        db.execute(
            "INSERT OR REPLACE INTO outbox(actor,upto,status,retry,next_retry_at) VALUES(?,?,'ready',0,0)",
            (worker, head),
        )
        # Mark the task settled (e.g., completed rehearsal).
        db.execute("UPDATE tasks SET settled=1 WHERE id='old-task'")

    # Settled-only worker is no longer an active member, so status & relay exclude and prune it!
    with store.open() as db:
        st = updates.status(View(store, db, lead))
        assert [r["actor"] for r in st["recipients"]] == []

    summary = delivery.relay(
        store,
        lead,
        transport=lambda _doc: (_ for _ in ()).throw(
            AssertionError("should not transport")
        ),
    )
    assert (
        summary["steered"] == 0 and summary["deferred"] == 0 and not summary["pending"]
    )
    with store.open() as db:
        leftover = db.execute(
            "SELECT * FROM outbox WHERE actor=?", (worker,)
        ).fetchall()
        assert leftover == []


def test_session_end_releases_cross_workspace_claims_and_scratch_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    ws_a = tmp_path / "repo-a"
    ws_b = tmp_path / "repo-b"
    _init_git(ws_a)
    _init_git(ws_b)
    (ws_a / "a.py").write_text("a = 1\n")
    (ws_b / "b.py").write_text("b = 2\n")

    monkeypatch.setenv("T3CODE_THREAD_ID", "ephemeral-thread-1")
    actor = radar.current_actor()
    radar.claim_paths(cfg, ws_a, actor, ["a.py"], source="auto")
    radar.claim_paths(cfg, ws_b, actor, ["b.py"], source="auto")

    # SessionEnd hook fired from ws_a releases claims in BOTH ws_a and ws_b.
    out = radar.context(
        "SessionEnd",
        {"hook_event_name": "SessionEnd", "cwd": str(ws_a)},
        cfg.state / "radar",
        config=cfg,
    )
    assert out == ""
    assert radar.active_claims(cfg, ws_a)[0] == []
    assert radar.active_claims(cfg, ws_b)[0] == []

    # Scratch TTL cache serves warm hits and invalidates on expiry or threshold change.
    shm = tmp_path / "shm"
    shm.mkdir()
    big = shm / "old-dir"
    big.mkdir()
    with (big / "data.bin").open("wb") as fh:
        fh.truncate(20 * 1024 * 1024)
    os.utime(big, (1_700_000_000, 1_700_000_000))

    calls = 0
    orig_scan = radar.scratch_warnings

    def counting_scan(**kwargs: object) -> list[radar.ScratchWarning]:
        nonlocal calls
        calls += 1
        return orig_scan(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(radar, "scratch_warnings", counting_scan)
    first = radar.cached_scratch_warnings(
        cfg, shm_root=shm, warn_mb=16, cache_ttl_s=600, now=2_000_000_000.0
    )
    second = radar.cached_scratch_warnings(
        cfg, shm_root=shm, warn_mb=16, cache_ttl_s=600, now=2_000_000_100.0
    )
    assert len(first) == 1 and second == first and calls == 1
    # Expired TTL triggers fresh scan.
    radar.cached_scratch_warnings(
        cfg, shm_root=shm, warn_mb=16, cache_ttl_s=600, now=2_000_000_700.0
    )
    assert calls == 2
    # Different warn_mb invalidates cache immediately.
    radar.cached_scratch_warnings(
        cfg, shm_root=shm, warn_mb=32, cache_ttl_s=600, now=2_000_000_710.0
    )
    assert calls == 3
