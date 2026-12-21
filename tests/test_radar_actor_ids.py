"""An invocation and the native hook that preceded it may report different IDs."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import files, locks, paths, radar, watchdog


@pytest.fixture
def aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for key in (
        "T3CODE_HOME",
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "HARNESS_RADAR",
        "HARNESS_RADAR_WHISPERS",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    monkeypatch.setenv("CODEX_THREAD_ID", "native")
    monkeypatch.setenv("CODEX_SESSION_ID", "session")
    return paths.resolve()


@pytest.mark.parametrize(
    "env",
    [
        {"CODEX_THREAD_ID": "one", "CODEX_SESSION_ID": "two"},
        {"CLAUDE_CODE_SESSION_ID": "one"},
        {"ANTIGRAVITY_CONVERSATION_ID": "one"},
    ],
)
def test_actor_ids_require_co_present_identity(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    for key in (
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    expected = {"host", *env.values()}
    for value in expected:
        assert radar.actor_ids(radar.Actor(value, "agent", value == "host")) == expected
    assert radar.actor_ids(radar.Actor("other", "agent", False)) == {"other"}
    monkeypatch.delenv("T3CODE_THREAD_ID")
    assert radar.actor_ids(radar.current_actor()) == set(env.values())
    assert radar.actor_ids(radar.Actor("host", "agent", True)) == {"host"}


def test_peer_id_from_radar_is_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import paths

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = paths.resolve()
    repo = tmp_path / "project"
    repo.mkdir()
    peer = ":".join(["thread", "delegated-task", "example"])
    radar.claim_paths(cfg, repo, radar.Actor(peer, "agent", True), ["entry.py"])
    data = radar.snapshot(cfg, repo, include_scratch=False)
    assert data["threads"][0]["actor_ref"] == radar.actor_ref(peer) != peer
    assert data["threads"][0]["thread_id"] == peer
    assert peer in radar.format_radar_text(data)


def test_native_claim_is_mine_for_landing_and_release(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "a.md").write_text("draft")
    native = radar.Actor("native", "codex", False)
    radar.claim_paths(aliases, repo, native, ["a.md", "b.md"])
    actor = radar.current_actor()
    assert actor.thread_id == "host"
    report = radar.land_check(aliases, repo, actor, ["a.md"])
    assert report["ok"] and not report["collisions"]
    assert radar.land_check(aliases, repo, actor)["targets"] == ["a.md", "b.md"]
    assert radar.release_paths(aliases, repo, actor.thread_id, ["b.md"]) == 1
    assert radar.release_paths(aliases, repo, actor.thread_id) == 1
    assert not radar.active_claims(aliases, repo)[0]


def test_duplicate_own_claims_and_real_peer(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "a.md").write_text("draft")
    actor = radar.current_actor()
    native = radar.Actor("native", "codex", False)
    peer = radar.Actor("other", "codex", False)
    radar.claim_paths(aliases, repo, native, ["a.md"])
    assert not radar.claim_paths(aliases, repo, actor, ["a.md"])[1]
    assert radar.land_check(aliases, repo, actor)["targets"] == ["a.md"]
    snap = radar.snapshot(aliases, repo, self_thread="host", include_scratch=False)
    assert not snap["collisions"] and all(t["is_self"] for t in snap["threads"])
    text, _ = radar.build_brief(aliases, repo, self_thread="host")
    assert "Active peer threads" not in text
    radar.claim_paths(aliases, repo, peer, ["a.md"])
    result = radar.land_check(aliases, repo, actor)
    assert not result["ok"]
    assert [r["thread_id"] for r in result["collisions"][0]["peers"]] == ["other"]
    assert [
        c.thread_id for c in radar.claim_paths(aliases, repo, actor, ["a.md"])[1]
    ] == ["other"]
    assert radar.release_paths(aliases, repo, "native", ["a.md"]) == 2
    assert [c.thread_id for c in radar.active_claims(aliases, repo)[0]] == ["other"]


def test_alias_pending_once_and_session_cleanup(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core.radar import _pending_slot, _thread_index_slot  # pyright: ignore[reportPrivateUsage]

    repo = tmp_path / "project"
    repo.mkdir()
    state = aliases.state / "radar"
    aliases.ensure_state_dir(state / "pending")
    for tid in ("native", "session", "host", "other"):
        actor = radar.Actor(tid, "codex", tid == "host")
        radar.claim_paths(aliases, repo, actor, [tid + ".txt"])
        files.update_state(_pending_slot(state, tid), lambda _: {"notice": tid})
        watchdog.record_tool_event(
            aliases, repo, actor, tool_name="Edit", target="note", failed=True
        )
        locks.acquire_lock(aliases, repo, actor, tid, ttl_seconds=3600)
    with locks.open_db(aliases, repo, write=True) as db:
        db.execute("""INSERT INTO migration_slots(repo,revision,parent_revision,owner_thread,provider,created_at,updated_at)
                      SELECT 'repo', name, 'base',owner_thread,provider,acquired_at,acquired_at FROM resource_locks""")

    def take(_: int) -> str:
        return radar.acp_context(
            "PreInvocation",
            {"hookEventName": "PreInvocation", "conversationId": "native"},
            state,
            config=aliases,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        notices = list(pool.map(take, [0, 1]))
    assert sorted("\n".join(notices).split()) == ["host", "native", "session"]
    assert not take(2)
    assert _pending_slot(state, "other").is_file()
    files.update_state(
        _pending_slot(state, "native"),
        lambda _: {"collisions": ["same"], "watchdog": ["first"]},
    )
    files.update_state(
        _pending_slot(state, "session"),
        lambda _: {"collisions": ["same"], "watchdog": ["second"]},
    )
    assert sorted(take(3).split()) == ["first", "same", "second"]
    files.update_state(_pending_slot(state, "native"), lambda _: {"notice": "older"})
    assert not radar.context(
        "SessionEnd",
        {"hook_event_name": "SessionEnd", "cwd": str(tmp_path)},
        state,
        config=aliases,
    )
    assert [c.thread_id for c in radar.active_claims(aliases, repo)[0]] == ["other"]
    for tid in ("native", "session", "host"):
        assert not _pending_slot(state, tid).exists()
        assert not _thread_index_slot(aliases, tid).exists()
        slot = files.read_state(watchdog.thread_slot(aliases, tid))
        assert isinstance(slot, dict) and not slot.get("consecutive_failures")
    assert files.read_state(_pending_slot(state, "other")) == {"notice": "other"}
    expected = {"native", "session", "host", "other"}
    assert {row["owner_thread"] for row in locks.list_locks(aliases, repo)} == expected
    assert {
        row["owner_thread"] for row in locks.list_migrations(aliases, repo)
    } == expected


def test_damaged_alias_index_does_not_hide_valid_cleanup(
    aliases: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core.radar import _thread_index_slot  # pyright: ignore[reportPrivateUsage]

    repo = tmp_path / "project"
    repo.mkdir()
    radar.claim_paths(
        aliases, repo, radar.Actor("native", "agent", False), ["draft.md"]
    )
    damaged = _thread_index_slot(aliases, "host")
    files.atomic_write(damaged, b"{")
    radar.context(
        "SessionEnd",
        {"hook_event_name": "SessionEnd", "cwd": str(tmp_path)},
        aliases.state / "radar",
        config=aliases,
    )
    assert not radar.active_claims(aliases, repo)[0]
    assert (
        damaged.read_bytes() == b"{" and "state_file_invalid" in capsys.readouterr().err
    )


def test_alias_release_constant_statements(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    actor = radar.current_actor()
    native = radar.Actor("session", "codex", False)
    radar.claim_paths(aliases, repo, native, ["warmup"])
    radar.release_paths(aliases, repo, "session")
    connect = sqlite3.connect
    totals: list[tuple[int, int, int]] = []
    for n in (1, 1000):
        names = [f"{i}.md" for i in range(n)]
        statements: list[str] = []

        def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with patch("sqlite3.connect", side_effect=traced):
            radar.claim_paths(aliases, repo, native, names)
            first = len(statements)
            assert not radar.claim_paths(aliases, repo, actor, names)[1]
            second = len(statements)
            assert radar.release_paths(aliases, repo, "host", names) == 2 * n
            totals.append((first, second - first, len(statements) - second))
        assert not radar.active_claims(aliases, repo)[0]
    print("Claim, alias claim and release statements", totals)
    assert totals[0] == totals[1] and min(totals[0]) > 0


def test_alias_shell_edit_excludes_only_peers(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    from harness_core.radar import _recent_shell_dirty_paths  # pyright: ignore[reportPrivateUsage]

    repo = tmp_path / "project"
    repo.mkdir()
    dirty = tuple(radar.DirtyEntry(p, "project", " M") for p in ("mine", "theirs"))
    for tid, filename in (("native", "mine"), ("peer", "theirs")):
        (repo / filename).write_text("ok")
        radar.claim_paths(aliases, repo, radar.Actor(tid, "agent", False), [filename])
    with patch.object(
        radar,
        "_all_repo_statuses",
        return_value=[radar.RepoStatus("project", repo, "main", dirty)],
    ):
        assert _recent_shell_dirty_paths(
            aliases, repo, radar.current_actor(), max_age_s=300
        ) == ["mine"]


def test_claim_release_never_expands_a_contact_hint(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    radar.claim_paths(aliases, repo, radar.Actor("peer", "codex", False), ["shared.md"])
    radar.claim_paths(aliases, repo, radar.current_actor(), ["shared.md"])
    with radar.open_db(aliases, repo, write=True) as db:
        db.execute("INSERT INTO meta(key,value) VALUES ('contact:peer','host')")
    assert radar.release_paths(aliases, repo, "peer") == 1
    assert [r.thread_id for r in radar.active_claims(aliases, repo)[0]] == ["host"]
    with radar.open_db(aliases, repo) as db:
        assert (
            db.execute("SELECT value FROM meta WHERE key='contact:peer'").fetchone()
            is None
        )
