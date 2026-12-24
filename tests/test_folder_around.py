"""What is held for the folder around a project counts in the project: locks, reserved numbers and open work.

It is there because a session can stand in the folder of all projects, and because that folder was the workspace of each
of them until it merely held them.
"""

import os
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from harness_cli import radar as radar_cli
from harness_cli import workflow
from harness_core import (
    files,
    gc,
    handoff,
    inbox,
    locks,
    migration_map,
    paths,
    radar,
    unit_board,
    work,
)
from harness_core.actor import Actor
from harness_core.errors import HarnessError

ONE, TWO = Actor("one", "claude", True), Actor("two", "claude", True)
FIRST = 'revision = "0001"\ndown_revision = None\n\n\ndef upgrade():\n    pass\n'


def git(at: Path, *args: str) -> None:
    own = ("-c", "user.name=t", "-c", "user.email=t@localhost")
    subprocess.run(["git", *own, "-C", str(at), *args], check=True, capture_output=True)


def repository(folder: Path) -> Path:
    versions = folder / "alembic/versions"
    versions.mkdir(parents=True)
    (versions / "0001_first.py").write_text(FIRST)
    (folder / "a.py").touch()
    git(folder, "init", "-qb", "main")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "first")
    git(folder, "update-ref", "refs/remotes/origin/main", "HEAD")
    return folder


@pytest.fixture
def everything(
    isolated_agent_environment: None, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The folder of all projects: two repositories, and a project that has two of its own."""
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", "/nonexistent")
    here = Path.home().resolve() / "Documents"
    for name in ("tool", "game", "shop/api", "shop/web"):
        repository(here / name)
    return here


@pytest.fixture
def thread(everything: Path) -> Path:
    """The worktree of a thread that works on one of them."""
    at = Path.home().resolve() / ".t3/worktrees/tool/fix"
    git(everything / "tool", "worktree", "add", "-q", "-b", "fix", str(at))
    return at


def names(where: Path) -> list[tuple[str, str]]:
    found = locks.list_locks(paths.resolve(), where, strict=True)
    return [(lock["name"], lock["owner_thread"]) for lock in found]


def test_a_lock_of_the_folder_around_holds_in_the_project(
    everything: Path, thread: Path
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    locks.acquire_lock(config, everything, ONE, "qa-deploy", ttl_seconds=600)
    for here in (tool, thread, everything / "game"):
        assert names(here) == [("qa-deploy", "one")]
        refused = locks.acquire_lock(config, here, TWO, "qa-deploy")
        assert (refused["ok"], refused["holder"]["owner_thread"]) == (False, "one")
        given = locks.release_lock(config, here, TWO, "qa-deploy")
        assert (given["ok"], given["released"]) == (False, False)
    # Its owner has one lock, and not a second one here.
    renewed = locks.acquire_lock(config, thread, ONE, "qa-deploy", ttl_seconds=900)
    assert (renewed["ok"], renewed["renewed"]) == (True, True)
    assert renewed["lock"]["remaining_s"] == 900
    assert names(tool) == names(everything) == [("qa-deploy", "one")]
    assert locks.release_lock(config, thread, ONE, "qa-deploy")["released"]
    assert names(tool) == names(everything) == []
    # A new one is for the project alone.
    assert locks.acquire_lock(config, tool, TWO, "qa-deploy")["ok"]
    assert names(thread) == [("qa-deploy", "two")]
    assert names(everything / "game") == names(everything) == []


def test_a_project_of_several_repositories_never_waited_for_the_folder_around_it(
    everything: Path,
) -> None:
    config, shop = paths.resolve(), everything / "shop"
    locks.acquire_lock(config, everything, ONE, "qa-deploy")
    assert names(shop) == []
    assert locks.acquire_lock(config, shop, TWO, "qa-deploy")["ok"]


def test_a_lock_ends_there_as_it_ends_here(everything: Path) -> None:
    config, tool, now = paths.resolve(), everything / "tool", int(time.time())
    locks.acquire_lock(config, everything, ONE, "deploy", ttl_seconds=60, now=now)
    assert not locks.list_locks(config, tool, now=now + 61)
    assert not locks.release_lock(config, tool, ONE, "deploy", now=now + 61)["released"]
    assert locks.acquire_lock(config, tool, TWO, "deploy", now=now + 61)["ok"]


def test_whoever_took_it_in_both_gives_both_back(everything: Path) -> None:
    config, tool = paths.resolve(), everything / "tool"
    # The version before this one did not see that it was held already.
    locks.acquire_lock(config, tool, ONE, "deploy")
    locks.acquire_lock(config, everything, ONE, "deploy")
    assert locks.release_lock(config, tool, ONE, "deploy")["released"]
    assert names(tool) == names(everything) == []
    # Somebody has taken the same name for the folder around since. Whoever renews the one here hears of it.
    locks.acquire_lock(config, tool, ONE, "deploy")
    locks.acquire_lock(config, everything, TWO, "deploy")
    for asks, holds in ((ONE, "two"), (TWO, "one"), (Actor("x", "t3", True), "one")):
        refused = locks.acquire_lock(config, tool, asks, "deploy")
        assert (refused["ok"], refused["holder"]["owner_thread"]) == (False, holds)
    assert locks.release_lock(config, tool, ONE, "deploy")["released"]
    assert names(tool) == [("deploy", "two")]
    # What is mine goes, also if the one here is somebody else's.
    locks.acquire_lock(config, tool, TWO, "third")
    locks.acquire_lock(config, everything, ONE, "third")
    assert locks.release_lock(config, tool, ONE, "third")["released"]
    assert ("third", "two") in names(tool)
    assert ("third", "one") not in names(tool)
    # By force only the first one goes.
    locks.acquire_lock(config, everything / "game", ONE, "other")
    locks.acquire_lock(config, everything, TWO, "other")
    game = everything / "game"
    assert locks.release_lock(config, game, ONE, "other", force=True)["released"]
    assert ("other", "two") in names(game)


@pytest.mark.parametrize("held", [1, 1000])
def test_the_close_of_an_item_gives_back_all_of_a_thread(
    everything: Path, held: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    with locks.open_db(config, everything, write=True) as db:
        db.executemany(
            "INSERT INTO resource_locks VALUES(?,'one','claude','','',1,?)",
            [(f"lock-{n}", int(time.time()) + 600) for n in range(held)],
        )
    locks.acquire_lock(config, everything, TWO, "theirs")
    locks.acquire_lock(config, tool, ONE, "here")
    asked: list[str] = []
    connect = files.open_sqlite

    def counted(*args: Any, **more: Any) -> Any:
        db = connect(*args, **more)
        db.set_trace_callback(asked.append)
        return db

    monkeypatch.setattr(files, "open_sqlite", counted)
    freed = locks.release_thread_resources_batch(config, tool, "one")
    assert freed["locks"] == held + 1
    assert sum("DELETE FROM resource_locks" in query for query in asked) == 2
    assert names(tool) == [("theirs", "two")]


def test_a_worktree_beside_its_repository_gives_a_number_once(everything: Path) -> None:
    config, shop = paths.resolve(), everything / "shop"
    git(shop / "api", "worktree", "add", "-q", "-b", "fix", str(shop / "a_fix"))
    given = locks.give_migrations(config, shop, ONE, ["0002 = one"])
    assert (given["ok"], given["repo"]) == (True, "api")
    held = locks.list_migrations(config, shop, strict=True)
    assert [(slot["repo"], slot["revision"]) for slot in held] == [("api", "0002")]
    # Whoever stands in the worktree calls it by that.
    by_name = locks.list_migrations(config, shop, repo_rel="a_fix", strict=True)
    assert by_name == held
    assert locks.close_migration_slot(config, shop, ONE, "0002", repo_rel="a_fix")["ok"]
    assert not locks.list_migrations(config, shop, strict=True)


def test_a_number_has_both_names_where_only_a_worktree_lies(everything: Path) -> None:
    config, desk = paths.resolve(), everything / "desk"
    desk.mkdir()
    git(everything / "tool", "worktree", "add", "-q", "-b", "fix", str(desk / "only"))
    repository(desk / "other")
    assert locks.give_migrations(config, desk, ONE, ["0002 = one"], repo_rel="only")[
        "ok"
    ]
    for name in ("only", "tool"):
        (slot,) = locks.list_migrations(config, desk, repo_rel=name, strict=True)
        assert slot["revision"] == "0002"
    maps = migration_map.of_workspace(config, desk, only="tool")
    assert [found["reserved"][0]["revision"] for found in maps] == ["0002"]


def start(where: Path, who: Actor, title: str, *files: str, now: int = 0) -> str:
    at = now or int(time.time())
    started = work.start_work(
        paths.resolve(),
        where,
        who,
        title=title,
        raw_files=files,
        project_key="DEMO",
        offline=True,
        now=at,
    )
    return str(started["item"]["id"])


def test_open_work_of_the_folder_around_is_seen_in_the_project(
    everything: Path, thread: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    mine = start(everything, ONE, "Mine", "tool/a.py", now=1000)
    start(everything, ONE, "Of another project", "game/a.py", now=2000)
    for here in (tool, thread):
        (item,) = work.status_work(config, here, ONE, include_remote=False)[
            "local_items"
        ]
        assert (item["id"], item["kept_for"]) == (mine, str(everything))
        said, _ = radar.build_brief(config, here, self_thread="one")
        assert f"Work: 1 active ({mine}: Mine [in_progress], 1 pending sync)" in said
        assert f"harness work --workspace={everything} status" in said
    units = unit_board.observe(config, tool)
    assert [u["work"][0]["id"] for u in units["units"] if u["kind"] == "work"] == [mine]
    assert units["work_count"] == 1
    assert not [i for i in units["unknowns"] if i["reason"] == "scope_unresolved"]
    state = handoff.collect_state(config, tool, ONE, full=True)
    assert [row["id"] for row in state["work"]] == [mine]
    assert not state["unavailable"]
    # What names no file can be about each of the repositories, but not about a project that was never a part of it.
    open_to_all = start(everything, TWO, "Without files")
    seen = work.status_work(config, tool, ONE, include_remote=False)["local_items"]
    assert [item["id"] for item in seen] == [open_to_all, mine]
    # That it is about the others too leaves nothing open here.
    units = unit_board.observe(config, tool)
    assert units["work_count"] == 2
    assert not [i for i in units["unknowns"] if i["reason"] == "scope_unresolved"]
    # An item can be about the whole project, and another one can have a name that begins like it.
    (everything / "toolbox").mkdir()
    for files_, seen_in in (('["tool"]', 2), ('["toolbox"]', 1)):
        with work.open_db(config, everything, write=True) as db:
            asked = "UPDATE work_items SET files_json=? WHERE id=?"
            db.execute(asked, (files_, open_to_all))
        assert len(work.items_around(config, tool)[1]) == seen_in
    assert not work.items_around(config, everything / "shop")[1]


def test_own_work_and_that_of_the_folder_around_are_counted_together(
    everything: Path,
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    kept = start(everything, ONE, "Kept", "tool/a.py")
    own = start(tool, ONE, "Own", "a.py")
    summary = work.read_summary(config, tool)
    assert summary and (summary["active_count"], summary["kept_count"]) == (2, 1)
    assert summary["top_id"] == own
    seen = work.status_work(config, tool, ONE, include_remote=False)["local_items"]
    assert [item["id"] for item in seen] == [own, kept]
    board = unit_board.observe(config, tool)
    assert board["work_count"] == 2
    # The other way round nothing changes: what is of the project stays there.
    around = work.read_summary(config, everything)
    assert around and (around["active_count"], around["kept_for"]) == (1, "")


@pytest.fixture(params=["damaged", "closed", "empty"])
def broken(request: pytest.FixtureRequest, everything: Path) -> Path:
    """A project with a claim, a lock and work of its own. All that is kept for the folder around it cannot be read."""
    config, tool = paths.resolve(), everything / "tool"
    kept = f"{inbox.identity(everything)}.sqlite3"
    for where in (everything, tool):
        below = "tool/" if where == everything else ""
        radar.claim_paths(config, where, TWO, [f"{below}{where.name}.py"])
        radar.claim_paths(config, where, ONE, [below + "a.py"])
        locks.acquire_lock(config, where, ONE, f"of-{where.name}")
        start(where, ONE, f"Of {where.name}", below + "a.py")
    for kind in ("radar", "locks", "work"):
        store = config.state / kind / kept
        assert store.is_file()
        if request.param == "closed":
            store.chmod(0)
            continue
        for part in store.parent.glob(store.name + "*"):
            part.unlink()
        if request.param == "damaged":
            store.write_bytes(b"this is no database " * 90)
        else:
            sqlite3.connect(store).execute("PRAGMA user_version=7").connection.close()
    return tool


def test_a_broken_store_of_the_folder_around_takes_nothing_from_a_hook(
    broken: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state = paths.resolve(), paths.resolve().state / "radar"

    def hook(event: str, **more: Any) -> str:
        data = {"hook_event_name": event, "session_id": "one", "cwd": str(broken)}
        return radar.context(event, data | more, state)

    said = hook("SessionStart")
    for own in ("of-tool=one", "Of tool", "two (tool.py)"):
        assert own in said
    (line,) = [line for line in said.splitlines() if "Not readable" in line]
    for kind, what in (("radar", "claims"), ("locks", "locks"), ("work", "open work")):
        around = config.state / kind / f"{inbox.identity(broken.parent)}.sqlite3"
        assert f"{what} ({around})" in line
    edited = {"file_path": str(broken / "tool.py")}
    collision = hook("PostToolUse", tool_name="Edit", tool_input=edited)
    assert "two" in collision and "tool.py" in collision
    assert "warning radar around" in capsys.readouterr().err
    # The end of the session gives back what is its own here, and says that it could not everywhere.
    assert hook("SessionEnd") == ""
    assert "warning radar release" in capsys.readouterr().err
    with radar.open_db(config, broken) as db:
        left = db.execute("SELECT path, thread_id FROM claims").fetchall()
    assert [tuple(row) for row in left] == [("tool.py", "two")]


def test_a_command_says_that_it_cannot_read_the_folder_around(
    broken: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, here = paths.resolve(), f"--workspace={broken}"
    for command in (
        lambda: workflow.run_lock([here, "status"]),
        lambda: radar_cli.run_radar([here]),
        lambda: radar_cli.run_radar([here, "--check"]),
        lambda: gc.run_gc(config, broken),
    ):
        with pytest.raises(HarnessError, match="around_unreadable"):
            command()
    assert capsys.readouterr().out == ""
    with pytest.raises((sqlite3.Error, OSError)):
        radar.active_claims(config, broken)
    with pytest.raises((sqlite3.Error, OSError)):
        locks.acquire_lock(config, broken, TWO, "deploy")
    state = handoff.collect_state(config, broken, ONE, full=False)
    assert {"claims", "locks", "work"} <= {*state["unavailable"]}
    board = unit_board.observe(config, broken)
    unknown = {i["reason"] for i in board["unknowns"]}
    assert {"claims_around_unavailable", "work_around_unavailable"} <= unknown
    # What is claimed here is still there. That of the first thread stands with its work.
    assert [u["kind"] for u in board["units"]].count("claim") == 1


def test_a_project_of_several_repositories_only_needs_the_claims_from_there(
    broken: Path,
) -> None:
    config, shop = paths.resolve(), broken.parent / "shop"
    around = config.state / "radar" / f"{inbox.identity(broken.parent)}.sqlite3"
    with pytest.raises(HarnessError) as refused:
        radar.require_around(config, shop)
    assert refused.value.raw_paths == (str(around),)
    around.unlink()
    radar.require_around(config, shop)
    assert workflow.run_lock([f"--workspace={shop}", "status"]) == 0


def test_a_damaged_store_of_the_folder_around_hides_no_own_work(
    everything: Path,
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    start(everything, ONE, "Kept", "tool/a.py")
    own = start(tool, ONE, "Own", "a.py")
    for left in (config.state / "work").glob(inbox.identity(everything) + "*"):
        left.write_bytes(b"no database, but long enough to be read as one" * 9)
    board = unit_board.observe(config, tool)
    assert [u["work"][0]["id"] for u in board["units"] if u["kind"] == "work"] == [own]
    assert "work_around_unavailable" in {i["reason"] for i in board["unknowns"]}
    summary = work.read_summary(config, tool)
    assert summary and summary["top_id"] == own


def test_a_command_that_does_not_find_it_says_where_it_is(
    everything: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    actor = radar.current_actor()
    mine = start(everything, actor, "Mine", "tool/a.py")
    said = (
        f"Kept for {everything}: {mine}. "
        f"Go on there: `harness work --workspace={everything} status`\n"
    )
    for command in (["submit"], ["done", mine]):
        with pytest.raises(HarnessError, match="work_item_not_found"):
            workflow.run_work([f"--workspace={tool}", *command])
        assert capsys.readouterr().out == said
    # This one needs no item, so it says that its run is for none, and which one of this thread it could be for.
    start(everything, TWO, "Of another thread", "tool/a.py")
    verify = [f"--workspace={tool}", "verify", "--no-tests", "--files=a.py"]
    assert workflow.run_work(verify) == 0
    assert f"  For no work item. {said}" in capsys.readouterr().out
    start(tool, actor, "Here", "a.py")
    assert workflow.run_work(verify) == 0
    assert "For no work item" not in capsys.readouterr().out
    assert workflow.run_work([f"--workspace={tool}", "status"]) == 0
    assert f", {mine}. Go on there: " in capsys.readouterr().out
    # The command that it names does what it says.
    assert workflow.run_work([f"--workspace={everything}", "status"]) == 0
    assert "Kept for" not in capsys.readouterr().out
    assert not work.items_around(config, everything)[1]


def test_nobody_waits_for_the_store_of_the_folder_around_because_of_others(
    everything: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    radar.claim_paths(config, everything, TWO, ["tool/a.py"])
    radar.claim_paths(config, tool, ONE, ["b.py"])
    written: list[str] = []
    connect = files.open_sqlite

    def seen(path: Path, *args: Any, write: bool = False, **more: Any) -> Any:
        if write:
            written.append(path.stem)
        return connect(path, *args, write=write, **more)

    monkeypatch.setattr(files, "open_sqlite", seen)
    assert radar.release_paths(config, tool, "one") == 1
    assert written == [inbox.identity(tool)]
    written.clear()
    assert radar.release_paths(config, tool, "two") == 1
    assert inbox.identity(everything) in written


def test_a_claim_of_ones_own_under_another_name_is_no_collision(
    everything: Path,
) -> None:
    config, tool = paths.resolve(), everything / "tool"
    radar.claim_paths(config, everything, ONE, ["tool/a.py"])
    radar.claim_paths(config, everything, TWO, ["tool/a.py"])
    same = Actor("session", "claude", False, observed=frozenset({"session", "one"}))
    _, collisions = radar.claim_paths(config, tool, same, ["a.py"])
    assert [c.thread_id for c in collisions] == ["two"]


def test_nothing_around_costs_no_file(everything: Path) -> None:
    config, tool = paths.resolve(), everything / "tool"
    assert names(tool) == []
    assert work.read_summary(config, tool) is None
    assert not locks.release_lock(config, tool, ONE, "deploy")["released"]
    assert locks.acquire_lock(config, tool, ONE, "deploy")["ok"]
    assert os.listdir(config.state / "locks") == [inbox.identity(tool) + ".sqlite3"]
