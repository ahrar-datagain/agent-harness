"""Bindings must distinguish what a process observed from a contact hint."""

from pathlib import Path

import pytest

from harness_core import files, paths, radar


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for key in (
        "T3CODE_HOME",
        "T3CODE_THREAD_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        "CODEX_SUBAGENT_ID",
        "CLAUDE_CODE_SUBAGENT_ID",
        "CLAUDE_CODE_AGENT_ID",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return paths.resolve()


def test_explicit_environment_and_payload_are_preserved(
    isolated: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    monkeypatch.setenv("CODEX_THREAD_ID", "ambient")
    actor = radar.current_actor(
        {"T3CODE_THREAD_ID": "host", "CLAUDE_CODE_SESSION_ID": "explicit"},
        session_id="payload",
    )
    assert radar.actor_ids(actor) == {"host", "explicit", "payload"}
    assert radar.actor_ids(radar.current_actor({}, session_id="ambient")) == {"ambient"}
    assert radar.current_actor({}).provider == "shell"


def test_all_observed_markers_survive_provider_priority(
    isolated: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {
        "T3CODE_THREAD_ID": "host",
        "CODEX_THREAD_ID": "cx",
        "CODEX_SESSION_ID": "second",
        "ANTIGRAVITY_CONVERSATION_ID": "ag",
        "CLAUDE_CODE_SESSION_ID": "cl",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    actor = radar.current_actor()
    assert radar.actor_ids(actor) == set(env.values())
    assert radar.owner_ids("cl") == set(env.values())
    assert radar.owner_ids("other") == {"other"}
    assert (
        radar.current_actor({**env, "T3CODE_THREAD_ID": ""}).provider == actor.provider
    )


def test_hook_payload_can_drain_and_release_native_state(
    isolated: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.radar import _pending_slot  # pyright: ignore[reportPrivateUsage]

    state = isolated.state / "radar"
    ws = tmp_path / "project"
    ws.mkdir()
    native = radar.current_actor(session_id="original")
    radar.claim_paths(isolated, ws, native, ["native.md"])
    isolated.ensure_state_dir(state / "pending")
    files.update_state(
        _pending_slot(state, "original"), lambda _: {"notice": "native update"}
    )
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    notice = radar.acp_context(
        "PreInvocation",
        {"hookEventName": "PreInvocation", "conversationId": "original"},
        state,
        config=isolated,
    )
    assert notice == "native update"
    radar.context(
        "SessionEnd",
        {"hook_event_name": "SessionEnd", "session_id": "original", "cwd": str(ws)},
        state,
        config=isolated,
    )
    assert not radar.active_claims(isolated, ws)[0]


def test_removed_checkout_releases_canonical_claims(
    isolated: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core.radar import _thread_index_slot  # pyright: ignore[reportPrivateUsage]

    # Simulate the backlink layout without creating another Git checkout.
    main = tmp_path / "main"
    gitdir = main / ".git" / "worktrees" / "linked"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").write_text("gitdir: " + str(gitdir) + "\n")
    who = radar.Actor("native", "agent", False)
    radar.claim_paths(isolated, linked, who, ["draft.md"])
    assert radar.active_claims(isolated, main)[0]
    (linked / ".git").unlink()
    linked.rmdir()
    assert radar.release_thread_everywhere(isolated, who.thread_id) == 1
    assert not radar.active_claims(isolated, main)[0]
    assert not _thread_index_slot(isolated, who.thread_id).exists()


def test_index_recovery_is_local_and_retryable(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from harness_core.radar import _thread_index_slot  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    monkeypatch.setenv("CODEX_THREAD_ID", "native")
    host = radar.current_actor()
    root = isolated.ensure_state_dir(isolated.state / "radar" / "threads")
    good = tmp_path / "good"
    good.mkdir()
    bad = _thread_index_slot(isolated, "native")
    files.update_state(bad, lambda _: {"workspaces": ["/bad\x00path"]})
    radar.claim_paths(isolated, good, host, ["draft.md"])
    assert radar.release_thread_everywhere(isolated, host.thread_id) == 1
    assert "warning" in capsys.readouterr().err
    assert not radar.active_claims(isolated, good)[0]
    files.atomic_write(bad, b'{"workspaces": [')
    radar.claim_paths(
        isolated, good, radar.Actor("native", "codex", False), ["draft.md"]
    )
    assert "warning" in capsys.readouterr().err
    assert files.read_state(bad) == {"workspaces": [str(good.resolve())]}
    assert radar.release_thread_everywhere(isolated, "host") == 1
    external = tmp_path / "elsewhere"
    external.write_text("untouched")
    bad.symlink_to(external)
    radar.claim_paths(
        isolated, good, radar.Actor("native", "codex", False), ["draft.md"]
    )
    radar.release_thread_everywhere(isolated, "host", extra_workspace=good)
    assert (
        bad.parent == root and bad.is_symlink() and external.read_text() == "untouched"
    )


@pytest.mark.parametrize("bound", [False, True])
def test_session_end_keeps_native_observations_and_redirects(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bound: bool,
) -> None:
    from harness_core import handoff_interval, watchdog

    repo = tmp_path / "repo"
    repo.mkdir()
    native = radar.current_actor(session_id="native")

    def edit() -> None:
        watchdog.record_tool_event(
            isolated, repo, native, tool_name="Edit", target="note", failed=False
        )

    edit()
    edit()
    with monkeypatch.context() as both:
        both.setenv("T3CODE_THREAD_ID", "host")
        if bound:
            watchdog.record_observation(
                isolated, repo, radar.current_actor(session_id="native"), kind="start"
            )
        radar.context(
            "SessionEnd",
            {"hook_event_name": "SessionEnd", "session_id": "native", "cwd": str(repo)},
            isolated.state / "radar",
            config=isolated,
        )
        counters = handoff_interval.status(isolated, "host")
        assert counters["available"] and counters["observed_edits"] == 2
    assert files.read_state(watchdog.thread_slot(isolated, "native")) == {
        "handoff_thread": "host"
    }
    edit()
    assert handoff_interval.status(isolated, "host")["observed_edits"] == 3
    radar.context(
        "SessionEnd",
        {"hook_event_name": "SessionEnd", "session_id": "native", "cwd": str(repo)},
        isolated.state / "radar",
        config=isolated,
    )
    assert files.read_state(watchdog.thread_slot(isolated, "native")) == {
        "handoff_thread": "host"
    }


def test_neutral_snapshot_never_infers_self(
    isolated: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    monkeypatch.setenv("CODEX_THREAD_ID", "native")
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    for tid in ("native", "host"):
        radar.claim_paths(
            isolated, repo, radar.Actor(tid, "codex", tid == "host"), ["path.md"]
        )
    neutral = radar.snapshot(isolated, repo, include_scratch=False)
    assert len(neutral["collisions"]) == 1 and not any(
        t["is_self"] for t in neutral["threads"]
    )
    own = radar.snapshot(isolated, repo, include_scratch=False, self_thread="host")
    assert (
        len(own["threads"]) == 2 and own["claimed_count"] == 1 and not own["collisions"]
    )
    assert "across 1 active thread" in radar.format_radar_text(own)


def test_shadow_lookup_is_scoped_indexed_and_read_only(
    isolated: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import actor

    ws = tmp_path / "project"
    ws.mkdir()
    with radar.open_db(isolated, ws) as db:
        assert db is None and not radar.shadow_links(db, {"native"}, now=10)
    with radar.open_db(isolated, ws, write=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    with radar.open_db(isolated, ws) as db:
        assert not radar.shadow_links(db, {"native"}, now=10)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    with radar.open_db(isolated, ws, write=True) as db:
        radar.ensure_actor_links(db)
        radar.ensure_actor_links(db)
        db.execute(
            """INSERT INTO actor_links(native_id,scope,provider,kind,host_id,observed_at,expires_at,source)
            VALUES('native',?, 'codex','CODEX_THREAD_ID','host',5,20,'cli')""",
            (actor.link_scope("codex"),),
        )
        steps: list[int] = []
        for n in (1, 1000):
            db.execute(
                """INSERT OR IGNORE INTO actor_links(native_id,scope,provider,kind,host_id,observed_at,expires_at,source)
                SELECT 'other' || j.value, ?, 'codex','CODEX_SESSION_ID','host',5,20,'cli'
                FROM json_each(?) j""",
                (actor.link_scope("codex"), str(list(range(n)))),
            )
            progress: list[int] = []
            db.set_progress_handler(lambda: progress.append(1) or 0, 1)
            assert radar.shadow_links(db, {"native"}, now=10) == {
                "native": ("matched", "host")
            }
            db.set_progress_handler(None, 0)
            steps.append(len(progress))
        print("Shadow lookup VM steps", steps)
        assert steps[1] <= steps[0] + 10
    with radar.open_db(isolated, ws) as db:
        assert radar.shadow_links(db, {"native"}, now=20) == {"native": ("expired", "")}
        monkeypatch.setenv("T3CODE_ENVIRONMENT_ID", "other")
        assert not radar.shadow_links(db, {"native"}, now=10)
        monkeypatch.delenv("T3CODE_ENVIRONMENT_ID")
        monkeypatch.setenv("CODEX_HOME", "other")
        assert not radar.shadow_links(db, {"native"}, now=10)
