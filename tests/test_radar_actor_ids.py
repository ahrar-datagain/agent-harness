"""An invocation and the native hook that preceded it may report different IDs."""

import json
import sqlite3
import subprocess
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
    radar.remember_message_target(aliases, repo, actor)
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


def test_alias_claim_consumers(
    aliases: paths.HarnessPaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_cli import main
    from harness_core import context_pack, tasks, verify

    repo = tmp_path / "project"
    repo.mkdir()
    actor = radar.current_actor()
    files = ["one.md", "two.md"]
    for path in files:
        (repo / path).write_text("ok")
    radar.claim_paths(aliases, repo, radar.Actor("native", "agent", False), files)
    radar.claim_paths(aliases, repo, actor, files[:1])
    radar.claim_paths(aliases, repo, radar.Actor("peer", "codex", False), ["third.md"])
    tasks.add_task(aliases, repo, actor, title="Docs", raw_files=[*files, "third.md"])
    ready = tasks.ready_tasks(aliases, repo, self_thread=actor.thread_id)
    assert ready[0]["radar_overlaps"] == [{"path": "third.md", "peers": ["peer"]}]
    assert (
        verify.verify_changed(aliases, repo, actor, run_tests=False)["targets"] == files
    )
    assert context_pack.build_work_context(aliases, repo, actor)["targets"] == files
    assert main(["sensors", "--workspace", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["targets"] == files
    assert main(["sensors", "--workspace", str(repo), "--json", "one.md"]) == 0
    assert json.loads(capsys.readouterr().out)["targets"] == ["one.md"]


def test_aliased_locks_and_mixed_revisions(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    actor = radar.current_actor()
    native = radar.Actor("native", "codex", False)
    stranger = radar.Actor("peer", "codex", False)
    assert locks.acquire_lock(aliases, tmp_path, native, "deploy")["ok"]
    assert locks.acquire_lock(aliases, tmp_path, actor, "deploy")["renewed"]
    assert not locks.acquire_lock(aliases, tmp_path, stranger, "deploy")["ok"]
    assert not locks.release_lock(aliases, tmp_path, stranger, "deploy")["ok"]
    assert locks.release_lock(aliases, tmp_path, actor, "deploy")["released"]
    assert locks.acquire_lock(aliases, tmp_path, actor, "deploy")["ok"]
    assert locks.release_lock(aliases, tmp_path, native, "deploy")["released"]
    with locks.open_db(aliases, tmp_path, write=True) as db:
        db.execute("""INSERT INTO migration_slots(repo, revision, parent_revision, owner_thread, provider, created_at, updated_at)
                    VALUES('one','001','base','native','agent',1,1),
                          ('two','001','base','peer','agent',1,1)""")
    denied = locks.close_migration_slot(aliases, tmp_path, actor, "001")
    assert not denied["ok"] and denied["owner_thread"] == "peer"
    assert (
        locks.close_migration_slot(aliases, tmp_path, actor, "001", repo_rel="one")[
            "updated"
        ]
        == 1
    )
    assert [r["repo"] for r in locks.list_migrations(aliases, tmp_path)] == ["two"]


def test_scoped_cleanup_cost_by_alias(
    aliases: paths.HarnessPaths, tmp_path: Path
) -> None:
    connect = sqlite3.connect
    counts: list[int] = []
    for n in (1, 1000):
        ws = tmp_path / f"repo{n}"
        ws.mkdir()
        with locks.open_db(aliases, ws, write=True) as db:
            db.execute(
                """INSERT INTO resource_locks(name,owner_thread,provider,acquired_at,expires_at)
                       SELECT value, CASE key%3 WHEN 0 THEN 'native' WHEN 1 THEN 'host' ELSE 'session' END,
                       'agent',1,4000000000 FROM json_each(?)""",
                (json.dumps([f"L{i}" for i in range(n)]),),
            )
            db.execute("""INSERT INTO migration_slots(repo,revision,parent_revision,owner_thread,provider,created_at,updated_at)
                       SELECT 'one',name,'base',owner_thread,provider,1,1 FROM resource_locks""")
            db.execute("""INSERT INTO migration_slots(repo,revision,parent_revision,owner_thread,provider,created_at,updated_at,status)
                        VALUES ('two','same','base','native','agent',1,1,'reserved'),
                               ('three','same','base','host','agent',1,1,'reserved'),
                               ('one','peer','base','peer','agent',1,1,'reserved'),
                               ('one','past','base','session','agent',1,1,'released')""")
        locks.acquire_lock(aliases, ws, radar.Actor("peer", "agent", False), "other")
        seen: list[str] = []

        def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db = connect(*args, **kwargs)
            db.set_trace_callback(seen.append)
            return db

        with patch("sqlite3.connect", side_effect=traced):
            result = locks.release_thread_resources_batch(
                aliases, ws, "host", repo="one"
            )
        counts.append(len(seen))
        assert result == {"locks": n, "migrations": n}
        assert [r["owner_thread"] for r in locks.list_locks(aliases, ws)] == ["peer"]
        assert locks.release_thread_resources_batch(
            aliases, ws, "native", repos=["two", "three"], release_migrations=False
        ) == {"locks": 0, "migrations": 0}
        assert locks.release_thread_resources_batch(
            aliases, ws, "native", repos=["two", "three"], migration_status="released"
        ) == {"locks": 0, "migrations": 2}
        assert locks.release_thread_resources_batch(aliases, ws, "host") == {
            "locks": 0,
            "migrations": 0,
        }
        assert [r["owner_thread"] for r in locks.list_migrations(aliases, ws)] == [
            "peer"
        ]
    assert counts[0] == counts[1] > 0
    print("Resource cleanup statements", counts)


@pytest.fixture
def project(tmp_path: Path, aliases: paths.HarnessPaths) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Dev",
                "-c",
                "user.email=dev@example.com",
                *args,
            ],
            capture_output=True,
            check=True,
            timeout=10,
        )

    git("init", "-q", "-b", "main")
    (repo / "note.md").write_text("ok")
    git("add", "--", "note.md")
    git("commit", "-qm", "init")
    return repo


@pytest.mark.parametrize("explicit", [True, False])
def test_work_close_under_other_id(
    aliases: paths.HarnessPaths, project: Path, explicit: bool
) -> None:
    from harness_core import work
    from harness_core.errors import HarnessError

    host = radar.current_actor()
    native = radar.Actor("native", "agent", False)
    peer = radar.Actor("peer", "agent", False)
    owner, closer = (native, host) if explicit else (host, native)
    wid = work.start_work(
        aliases,
        project,
        owner,
        title="Review note",
        raw_files=["note.md"],
        offline=True,
        now=100,
    )["item"]["id"]
    radar.claim_paths(aliases, project, closer, ["note.md", "keep.md"], now=101)
    radar.claim_paths(aliases, project, peer, ["note.md"], now=101)
    locks.acquire_lock(aliases, project, closer, "deploy", now=101)
    locks.acquire_lock(aliases, project, peer, "another", now=101)
    with locks.open_db(aliases, project, write=True) as db:
        db.execute("""INSERT INTO migration_slots(repo,revision,parent_revision,owner_thread,provider,created_at,updated_at)
                    VALUES('project','001','base','session','codex',100,100),('other','001','base','native','codex',100,100)""")
    with pytest.raises(HarnessError) as err:
        work.done_work(aliases, project, peer, work_id=wid, now=102)
    assert err.value.code == "work_item_thread_mismatch"
    result = work.done_work(
        aliases, project, closer, work_id=wid if explicit else "", now=103
    )
    assert result["ok"] and result["status"] == "done", result
    assert result["released"] == {"radar_claims": 2, "locks": 1, "migrations": 1}
    remaining = radar.active_claims(aliases, project, now=104)[0]
    assert {(c.path, c.thread_id) for c in remaining} == {
        ("note.md", "peer"),
        ("keep.md", closer.thread_id),
    }
    assert [lk["name"] for lk in locks.list_locks(aliases, project, now=104)] == [
        "another"
    ]
    assert [slot["repo"] for slot in locks.list_migrations(aliases, project)] == [
        "other"
    ]


def test_recover_newest_aliased_item(
    aliases: paths.HarnessPaths, project: Path
) -> None:
    from harness_core import work

    with work.open_db(aliases, project, write=True) as db:
        db.execute("""INSERT INTO work_items(id,thread_id,title,status,active_contract_gen,created_at,updated_at)
                    VALUES ('a','host','A','in_progress',1,1,1),
                           ('b','session','B','submitted',2,1,2),
                           ('c','native','C','in_progress',0,1,3),
                           ('d','session','D','done',3,1,4),
                           ('e','peer','E','in_progress',1,1,5)""")
    mine = work.open_items_for_thread(aliases, project, "host")
    assert [item["id"] for item in mine] == ["c", "b", "a"]
    assert (
        work.get_contract_spec(aliases, project, radar.current_actor())["item"]["id"]
        == "c"
    )
    ptr = work.read_recovery_pointer(aliases, project, "host")
    assert ptr and ptr["work_id"] == "b"
    assert work.open_items_for_thread(aliases, project, "stranger") == []
    assert work.read_recovery_pointer(aliases, project, "stranger") is None


def test_open_items_are_found_without_walking_the_other_items(
    aliases: paths.HarnessPaths, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work of the look-up follows the open items in the answer, and no others.

    The thread goes by three IDs here. Its items stand under all of them.
    """
    from harness_core import work

    names = ["host", "native", "session"]
    connect = sqlite3.connect
    asked: list[str] = []
    steps = 0

    def counted(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)

        def step() -> int:
            nonlocal steps
            steps += 1
            return 0

        db.set_progress_handler(step, 1)
        db.set_trace_callback(asked.append)
        return db

    def read() -> tuple[list[str], int, str]:
        """The items, how many steps they took, and the one statement on them."""
        nonlocal steps
        steps = 0
        asked.clear()
        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", counted)
            found = work.open_items_for_thread(aliases, project, "host")
        (statement,) = [line for line in asked if "work_items" in line]
        return [item["id"] for item in found], steps, statement

    def add(prefix: str, owners: list[str], status: str, first: int) -> None:
        """1,000 items, newer from one to the next, owned by these in turn."""
        with work.open_db(aliases, project, write=True) as db:
            db.execute(
                """INSERT INTO work_items(id,thread_id,title,status,created_at,updated_at)
                   SELECT ?1 || value, json_extract(?2, '$[' || (value % ?3) || ']'),
                          'Item', ?4, 1, ?5 + value
                     FROM json_each(?6)""",
                (
                    prefix,
                    json.dumps(owners),
                    len(owners),
                    status,
                    first,
                    json.dumps(list(range(1000))),
                ),
            )

    with work.open_db(aliases, project, write=True) as db:
        db.execute(
            """INSERT INTO work_items(id,thread_id,title,status,created_at,updated_at)
               VALUES ('a','host','A','in_progress',1,1),
                      ('b','session','B','submitted',1,2),
                      ('c','native','C','landed_awaiting_deployment',1,3)"""
        )
    found, few, statement = read()
    assert found == ["c", "b", "a"]
    with work.open_db(aliases, project, write=False) as db:
        plan = [str(row[3]) for row in db.execute("EXPLAIN QUERY PLAN " + statement)]
    assert any("work_items USING INDEX work_active_thread (" in at for at in plan)
    assert not any(at.startswith("SCAN w") for at in plan), plan
    # Items that are not in the answer cost nothing: closed ones, and those of others.
    add("closed-", names, "done", 100)
    add("others-", ["peer"], "in_progress", 100)
    assert read()[:2] == (found, few)
    # With more open items than are read, the newest are in the answer, and one more than
    # can be told apart. For each ID as many are looked at as can be in it.
    add("open-", names, "in_progress", 100)
    many, more, _ = read()
    assert many == [f"open-{n}" for n in range(999, 978, -1)]
    assert len(many) == work.OPEN_ITEMS_READ + 1 and more < 20 * few


def test_watchdog_uses_latest_aliased_pass(
    aliases: paths.HarnessPaths, project: Path
) -> None:
    from harness_core import receipts

    actor = radar.current_actor()
    with receipts.open_db(aliases, project, write=True) as db:
        db.execute("""INSERT INTO receipts(receipt_id,repo,tree_sha,targets_hash,files_digest,policy_hash,thread_id,ok,created_at)
                    VALUES ('1','project','a','b','c','d','host',1,5),
                           ('2','project','a','b','c','d','session',1,11),
                           ('3','project','a','b','c','d','native',0,20),
                           ('4','project','a','b','c','d','peer',1,30)""")
    assert receipts.latest_passing_ts(aliases, project, "host") == 11
    assert receipts.latest_passing_ts(aliases, project, "peer") == 30
    assert receipts.latest_passing_ts(aliases, project, "unrelated") == 0
    notices = [
        watchdog.record_tool_event(
            aliases,
            project,
            actor,
            tool_name="Edit",
            target="note.md",
            failed=False,
            now=t,
        )
        for t in range(10, 21)
    ]
    assert not any(notices[:-1]) and "edit-churn" in notices[-1]


@pytest.mark.usefixtures("aliases", "review_catalog")
def test_consult_implicit_paths_from_native(
    aliases: paths.HarnessPaths, project: Path
) -> None:
    from harness_core import consult, receipts

    actor = radar.current_actor()
    radar.claim_paths(
        aliases, project, radar.Actor("native", "agent", False), ["note.md"]
    )
    radar.claim_paths(
        aliases, project, radar.Actor("peer", "agent", False), ["peer.md"]
    )
    packet = consult.build_consult_packet(
        aliases,
        project,
        actor,
        author_provider="codex",
        mode="second-opinion",
        include_visual=False,
    )
    assert packet["targets"] == ["note.md"]
    # Stop at the existing review recorder. This test exercises path selection only.
    with (
        patch.object(
            receipts,
            "save_review_receipt",
            side_effect=RuntimeError("recorder reached"),
        ) as save,
        pytest.raises(RuntimeError, match="recorder reached"),
    ):
        consult.record_review_outcome(
            aliases, project, actor, author_provider="codex", reviewer_provider="claude"
        )
    assert save.call_args.kwargs[
        "fingerprint"
    ].targets_hash == receipts.targets_hash_for(["note.md"])
