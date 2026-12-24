"""Bindings must distinguish what a process observed from a contact hint."""

import json
import sqlite3
from pathlib import Path
from typing import Any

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
    assert not neutral["collisions"] and not any(
        t["is_self"] for t in neutral["threads"]
    )
    own = radar.snapshot(isolated, repo, include_scratch=False, self_thread="host")
    assert (
        len(own["threads"]) == 1 and own["claimed_count"] == 1 and not own["collisions"]
    )
    assert "across 1 active thread" in radar.format_radar_text(own)


@pytest.mark.parametrize("hook_first", [False, True])
def test_one_claim_for_the_hook_and_its_command(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hook_first: bool,
) -> None:
    import harness_cli

    repo = tmp_path / "project"
    repo.mkdir()
    path = repo / "note.md"
    path.touch()
    host = "thread:one"

    def edit() -> str:
        return radar.context(
            "PostToolUse",
            dict(
                hook_event_name="PostToolUse",
                session_id="native",
                cwd=str(repo),
                tool_name="Edit",
                tool_input={"file_path": str(path)},
            ),
            isolated.state / "radar",
            config=isolated,
        )

    if hook_first:
        assert not edit()
    with monkeypatch.context() as cli:
        cli.setenv("T3CODE_THREAD_ID", host)
        cli.setenv("CODEX_THREAD_ID", "native")
        _, collisions = radar.claim_paths(
            isolated, repo, radar.current_actor(), [path], goal="Edit note"
        )
        assert not collisions
    if not hook_first:
        assert not edit()
    native = radar.current_actor(session_id="native")
    assert not radar.land_check(isolated, repo, native, [path])["collisions"]
    text, report = radar.build_brief(isolated, repo, self_thread="observer")
    assert "File collision" not in text and not report["collisions"]
    (thread,) = report["threads"]
    assert thread["thread_id"] == host and thread["goal"] == "Edit note"
    assert not thread["is_self"] and thread["paths"] == [path.name]
    assert (
        harness_cli.main(
            ["radar", "who", path.name, "--workspace", str(repo), "--json"]
        )
        == 0
    )
    (holder,) = json.loads(capsys.readouterr().out)["paths"][0]["holders"]
    assert holder["thread_id"] == host
    observer = radar.Actor("observer", "codex", False)
    (collision,) = radar.land_check(isolated, repo, observer, [path])["collisions"]
    assert [p["thread_id"] for p in collision["peers"]] == [host]
    # Display links grant neither implicit targets nor release rights.
    assert radar.actor_ids(native) == {"native"}
    assert radar.release_paths(isolated, repo, "native") == 1
    assert [r.thread_id for r in radar.active_claims(isolated, repo)[0]] == [host]


@pytest.mark.parametrize("case", ["missing", "expired", "conflict", "other_scope"])
def test_unconfirmed_claim_names_stay_distinct(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    with monkeypatch.context() as cli:
        cli.setenv("T3CODE_THREAD_ID", "host")
        if case != "missing":
            cli.setenv("CODEX_THREAD_ID", "native")
        radar.claim_paths(isolated, repo, radar.current_actor(), ["same"], now=10)
        if case == "conflict":
            cli.setenv("T3CODE_THREAD_ID", "second")
            radar.remember_message_target(isolated, repo, radar.current_actor(), now=11)
    if case == "other_scope":
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "another"))
    now = 10 + radar.DEFAULT_LEASE_MINUTES * 60 if case == "expired" else 12
    _, peers = radar.claim_paths(
        isolated,
        repo,
        radar.current_actor(session_id="native"),
        ["same"],
        source="auto",
        now=now,
    )
    assert [p.thread_id for p in peers] == ["host"]
    view = radar.snapshot(isolated, repo, include_scratch=False, now=now)
    assert len(view["collisions"][0]["holders"]) == 2


def test_real_delegates_collide_once_per_path_at_both_sizes(
    isolated: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    original = sqlite3.connect
    statements: list[str] = []

    def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = original(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)
    hosts = ["thread:one", "thread:two"]
    counts: list[int] = []
    for n in (1, 1000):
        names = [f"{n}-{i}.md" for i in range(n)]
        for i, host in enumerate(hosts):
            with monkeypatch.context() as cli:
                cli.setenv("T3CODE_THREAD_ID", host)
                cli.setenv("CODEX_THREAD_ID", f"session-{i}")
                radar.claim_paths(isolated, repo, radar.current_actor(), names)
            statements.clear()
            _, peers = radar.claim_paths(
                isolated,
                repo,
                radar.current_actor(session_id=f"session-{i}"),
                names,
                source="auto",
            )
            if i:
                counts.append(len(statements))
                assert [(p.path, p.thread_id) for p in peers] == [
                    (name, hosts[0]) for name in sorted(names)
                ]
            else:
                assert not peers
    print("Paired claim SQL", counts)
    assert counts[0] == counts[1] > 0
    view = radar.snapshot(isolated, repo, include_scratch=False)
    assert len(view["collisions"]) == 1001
    assert all(
        sorted(h["thread_id"] for h in c["holders"]) == hosts
        for c in view["collisions"]
    )


def test_conflicting_command_does_not_hide_the_original_native_claim(
    isolated: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "note.md").touch()
    monkeypatch.setenv("CODEX_THREAD_ID", "native")
    radar.claim_paths(isolated, repo, radar.current_actor(), ["note.md"], source="auto")
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread:first")
    radar.remember_message_target(isolated, repo, radar.current_actor())
    monkeypatch.setenv("T3CODE_THREAD_ID", "thread:second")
    actor = radar.current_actor()
    _, peers = radar.claim_paths(isolated, repo, actor, ["note.md"])
    assert [p.thread_id for p in peers] == ["native"]
    assert radar.land_check(isolated, repo, actor, ["note.md"])["collisions"]
    view = radar.snapshot(
        isolated, repo, self_thread=actor.thread_id, include_scratch=False
    )
    assert len(view["collisions"]) == 1
    assert "across 2 active thread" in radar.format_radar_text(view)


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


def test_contact_requires_one_live_direct_pairing(
    isolated: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import watchdog

    ws = tmp_path / "project"
    ws.mkdir()
    with monkeypatch.context() as cli:
        cli.setenv("T3CODE_THREAD_ID", "host")
        cli.setenv("CODEX_THREAD_ID", "native")
        cli.setenv("CODEX_SESSION_ID", "session")
        radar.remember_message_target(isolated, ws, radar.current_actor(), now=10)
        cli.setenv("CODEX_THREAD_ID", "sibling")
        cli.delenv("CODEX_SESSION_ID")
        radar.remember_message_target(isolated, ws, radar.current_actor(), now=10)
        radar.claim_paths(isolated, ws, radar.current_actor(), ["host.txt"], now=10)

    for tid in ("native", "session", "sibling"):
        radar.claim_paths(
            isolated, ws, radar.current_actor(session_id=tid), ["note.md"], now=11
        )

    def contacts(now: int) -> dict[str, str]:
        return {
            r.thread_id: r.message_thread_id
            for r in radar.active_claims(isolated, ws, now=now)[0]
        }

    assert contacts(12) == {
        "native": "host",
        "session": "host",
        "sibling": "host",
        "host": "host",
    }
    # A shared message destination alone does not join different sessions.
    visible = radar.snapshot(isolated, ws, now=12, include_scratch=False)
    assert {h["thread_id"] for h in visible["collisions"][0]["holders"]} == {
        "native",
        "session",
        "sibling",
    }
    assert contacts(10 + radar.DEFAULT_LEASE_MINUTES * 60)["native"] == ""
    other = tmp_path / "other"
    other.mkdir()
    with radar.open_db(isolated, other) as conn:
        assert not radar.shadow_links(conn, {"native"}, now=12)
    native = radar.current_actor(session_id="native")
    assert radar.actor_ids(native) == {"native"}
    assert radar.release_thread_everywhere(isolated, native) == 1
    assert set(contacts(12)) == {"session", "sibling", "host"}

    monkeypatch.setenv("T3CODE_THREAD_ID", "other-host")
    monkeypatch.setenv("CODEX_THREAD_ID", "sibling")
    radar.remember_message_target(isolated, ws, radar.current_actor(), now=13)
    assert contacts(14)["sibling"] == ""
    snapshot = radar.snapshot(isolated, ws, now=14, include_scratch=False)
    assert "no known contact" in radar.format_radar_text(snapshot)
    monkeypatch.delenv("T3CODE_THREAD_ID")
    monkeypatch.delenv("CODEX_THREAD_ID")
    with radar.open_db(isolated, ws, write=True) as db:
        db.execute("UPDATE actor_links SET expires_at=4102444800")
    radar.context(
        "PostToolUse",
        {
            "hook_event_name": "PostToolUse",
            "session_id": "session",
            "cwd": str(ws),
            "tool_name": "Read",
        },
        isolated.state / "radar",
        config=isolated,
    )
    slot = files.read_state(watchdog.thread_slot(isolated, "session"))
    assert isinstance(slot, dict) and slot["identity_shadow"] == {"matched": 1}
    assert not watchdog.thread_slot(isolated, "host").exists()


@pytest.mark.parametrize("kind", ["child", "mixed", "anonymous"])
def test_untrusted_or_child_pairing_is_ignored(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    if kind in {"child", "mixed"}:
        monkeypatch.setenv("CODEX_THREAD_ID", "native")
        monkeypatch.setenv(
            "CODEX_SUBAGENT_ID" if kind == "child" else "CLAUDE_CODE_SESSION_ID",
            "child",
        )
    radar.remember_message_target(
        isolated, ws, radar.current_actor(session_id="native")
    )
    with radar.open_db(isolated, ws) as conn:
        assert conn is None


@pytest.mark.parametrize(
    ("root", "child"),
    [("session", False), ("parent", True), (None, False), ("", False)],
)
def test_antigravity_root_and_native_child(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root: str | None,
    child: bool,
) -> None:
    from harness_core import actor

    ws = tmp_path / "project"
    ws.mkdir()
    monkeypatch.setenv("T3CODE_THREAD_ID", "host")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "session")
    if root is not None:
        monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", root)
    assert actor.is_native_child() is child
    radar.remember_message_target(isolated, ws, radar.current_actor(), now=10)
    with radar.open_db(isolated, ws) as db:
        result = radar.shadow_links(db, {"session"}, now=11)
    assert result == ({} if child else {"session": ("matched", "host")})
    # ACP may pass both IDs only in the payload. A child must not record a root probe.
    from harness_core import watchdog

    for key in (
        "T3CODE_THREAD_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
    ):
        monkeypatch.delenv(key, raising=False)
    radar.acp_context(
        "PostToolUse",
        {
            "hookEventName": "PostToolUse",
            "conversationId": "session",
            "rootConversationId": root,
            "cwd": str(ws),
            "toolCall": {
                "name": "edit_file",
                "args": {"file_path": str(ws / "note.md")},
            },
        },
        isolated.state / "radar",
        config=isolated,
    )
    slot = files.read_state(watchdog.thread_slot(isolated, "session"))
    assert isinstance(slot, dict)
    assert ("identity_shadow" in slot) is not child


@pytest.mark.parametrize("explicit_writer", [False, True])
def test_default_home_matches_between_cli_and_hook(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    explicit_writer: bool,
) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    home = str(isolated.home / ".t3")
    with monkeypatch.context() as cli:
        cli.setenv("T3CODE_THREAD_ID", "host")
        cli.setenv("CODEX_THREAD_ID", "native")
        if explicit_writer:
            cli.setenv("T3CODE_HOME", home)
        radar.remember_message_target(isolated, ws, radar.current_actor(), now=10)
    if not explicit_writer:
        monkeypatch.setenv("T3CODE_HOME", home)
    with radar.open_db(isolated, ws) as db:
        assert radar.shadow_links(db, {"native"}, now=11) == {
            "native": ("matched", "host")
        }
        monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "other"))
        assert not radar.shadow_links(db, {"native"}, now=11)


def test_direct_and_legacy_host_contacts(
    isolated: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    typed = ("mcp:origin", "thread:work", "node:leader")
    for tid in (*typed, "host", "native"):
        # Legacy claims predate contact metadata. Only the plain host needs a marker.
        radar.claim_paths(
            isolated, ws, radar.Actor(tid, "codex", tid == "host"), [tid + ".md"]
        )
    snapshot = radar.snapshot(isolated, ws, include_scratch=False)
    contacts = {t["thread_id"]: t["message_thread_id"] for t in snapshot["threads"]}
    assert contacts == {**{t: t for t in typed}, "host": "host", "native": None}
    assert radar.format_radar_text(snapshot).count("[no known contact]") == 1
    assert radar.actor_ids(radar.current_actor(session_id="native")) == {"native"}
    assert radar.release_paths(isolated, ws, "host") == 1
    with radar.open_db(isolated, ws) as db:
        assert (
            db.execute("SELECT value FROM meta WHERE key='contact:host'").fetchone()
            is None
        )


@pytest.mark.parametrize("expiry", ["claim", "prune", "gc"])
def test_claim_expiry_removes_legacy_contact(
    isolated: paths.HarnessPaths, tmp_path: Path, expiry: str
) -> None:
    from harness_core.gc import _prune_one_radar_db  # pyright: ignore[reportPrivateUsage]
    from harness_core.radar import _db_path  # pyright: ignore[reportPrivateUsage]

    ws = tmp_path / "project"
    ws.mkdir()
    radar.claim_paths(
        isolated, ws, radar.current_actor(session_id="old"), ["old.md"], now=1
    )
    with radar.open_db(isolated, ws, write=True) as db:
        db.execute("INSERT INTO meta VALUES('contact:old','host')")
    if expiry == "claim":
        radar.claim_paths(
            isolated, ws, radar.current_actor(session_id="new"), ["new.md"], now=99999
        )
    elif expiry == "prune":
        assert radar.prune_expired(isolated, ws, now=99999) == 1
    else:
        assert _prune_one_radar_db(_db_path(isolated, ws), now=99999, apply=True) == 1
    with radar.open_db(isolated, ws) as db:
        assert not db.execute(
            "SELECT key FROM meta WHERE key GLOB 'contact:*'"
        ).fetchall()


@pytest.mark.parametrize(
    "marker",
    ["CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"],
)
def test_scoped_pairing_expires_and_cannot_grant_host_authority(
    isolated: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker: str,
) -> None:
    ws = tmp_path / "project"
    ws.mkdir()
    with monkeypatch.context() as cli:
        cli.setenv("T3CODE_THREAD_ID", "host")
        cli.setenv(marker, "hook")
        if marker == "ANTIGRAVITY_CONVERSATION_ID":
            cli.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "hook")
        radar.remember_message_target(isolated, ws, radar.current_actor(), now=2)
    with radar.open_db(isolated, ws, write=True) as db:
        assert radar.shadow_links(db, {"hook"}, now=3) == {"hook": ("matched", "host")}
        db.execute("UPDATE actor_links SET source='legacy'")
        assert radar.shadow_links(db, {"hook"}, now=3) == {"hook": ("conflict", "")}
        db.execute("UPDATE actor_links SET source='cli'")
    assert radar.actor_ids(radar.current_actor(session_id="hook")) == {"hook"}
    assert radar.owner_ids("host") == {"host"}
    radar.prune_expired(isolated, ws, now=2 + radar.DEFAULT_LEASE_MINUTES * 60)
    with radar.open_db(isolated, ws) as db:
        assert not db.execute("SELECT native_id FROM actor_links").fetchall()
