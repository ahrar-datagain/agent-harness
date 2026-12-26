"""A thread goes from one machine to another, with stand-ins for ssh and for T3, and with real Git on both sides.

Each machine is a home folder of its own. The stand-in for T3 speaks T3's line, keeps its store, and moves a folder the
way T3 does: it refuses what T3 refuses, and makes the folder and the thread on the other side.
"""

import os
import sqlite3
import sys
import time
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from tests.move_world import (
    World,
    begin_session,
    claimed,
    click,
    commit_all,
    from_afar,
    git,
    lies_there,
    names_everything,
    new_project,
    put,
    switched_off,
    works,
)
from tests.move_world import world as world

from harness_cli import move as command
from harness_core import (
    credential_text,
    move,
    move_code,
    move_projects,
    move_there,
    radar,
)
from harness_core.actor import Actor
from harness_core.move_there import No


def test_a_leftover_launcher_needs_a_live_server(world: World) -> None:
    data = world.home() / ".t3/userdata"
    (data / "server-runtime.json").write_text(f'{{"pid": {os.getpid()}}}')
    launcher = world.home() / ".t3/bin/t3"
    launcher.parent.mkdir()
    launcher.touch(mode=0o700)
    typed = world.base / "tools/t3"

    # The saved number now belongs to this test process.
    assert move_there.t3_program() == str(typed)
    with closing(sqlite3.connect(data / "server-owner.sqlite")) as owner:
        owner.execute("BEGIN EXCLUSIVE")
        assert move_there.t3_program() == str(launcher)
        owner.rollback()
        assert move_there.t3_program() == str(typed)


def test_an_update_does_not_turn_a_service_into_a_desktop_app(world: World) -> None:
    data = world.home() / ".t3/userdata"
    (data / "server-runtime.json").write_text('{"pid": 123}')
    launcher = world.home() / ".t3/bin/t3"
    launcher.parent.mkdir()
    launcher.touch(mode=0o700)
    service = world.home() / "t3"
    service.touch(mode=0o700)
    name = str(service)

    def executable(path: str) -> str:
        assert path == "/proc/123/exe"
        return name

    world.patch.setattr(sys, "platform", "linux")
    world.patch.setattr(os, "readlink", executable)
    # A different home can have a live service with the same file name and our old PID.
    typed = world.base / "tools/t3"
    assert move_there.t3_program() == str(typed)
    with closing(sqlite3.connect(data / "server-owner.sqlite")) as owner:
        owner.execute("BEGIN EXCLUSIVE")
        assert move_there.t3_program() == str(service)
        owner.rollback()
        assert move_there.t3_program() == str(typed)
        owner.execute("BEGIN EXCLUSIVE")
        # Linux keeps the old name with this suffix even after a new file takes its place.
        name = f"{service} (deleted)"
        assert move_there.t3_program() == str(typed)


def test_a_thread_arrives_with_all_its_work_and_leaves_its_folder_as_it_was(
    world: World,
) -> None:
    project = world.project("shop", "api", "web")
    folder = world.thread(project)
    (folder / "PLAN.md").write_text("lies beside the repositories")
    kept = git(
        project / "web", "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "kept aside"
    )
    git(project / "web", "update-ref", "refs/keep/one", kept)
    notes = world.base / "memory/notes"
    (notes / "sub").mkdir(parents=True)
    (notes / "sub/state.md").write_text(f"goes on from {kept[:9]}")
    (notes / ".env").write_text("KEY=1")
    (notes / ".netrc").write_text("nothing in it tells")
    (notes / ".kube").mkdir()
    (notes / ".kube/config").write_text("its folder tells")
    (notes / "secrets-plan.md").write_text("only a text about it")
    radar.claim_paths(
        world.config, folder / "api", Actor("t1", "claude", True), ["a.txt"]
    )
    files = {
        one: one.read_bytes()
        for one in folder.rglob("*")
        if one.is_file() and ".git" not in one.name
    }

    record = world.go(notes=[notes])

    there = Path(record["arrived"]["folder"])
    works(there)
    assert git(there / "web", "branch", "--show-current") == "fix/it"
    assert (there / "RULES.md").readlink() == world.home(
        "b"
    ) / "Documents/shop/RULES.md"
    assert (there / "PLAN.md").read_text() == "lies beside the repositories"
    assert not (there / "api/ignored").exists()
    assert (
        git(
            world.home("b") / "Documents/shop/web",
            "rev-parse",
            f"refs/keep/moved/{kept}",
        )
        == kept
    )
    assert all(one["right"] and not one["said"] for one in record["arrived"]["repos"])
    assert record["kept"] == {
        f"{notes}/{one}": "such files hold secrets"
        for one in (".env", ".netrc", ".kube/config")
    }
    assert move.address(record).split("\n    ") == [
        f"https://app.t3.codes/threads/env-b/{record['there'].replace(':', '%3A')}",
        f"environmentId env-b, threadId {record['there']}",
    ]
    # Here nothing is lost, and the branch is free for the way back.
    assert {one: one.read_bytes() for one in files} == files
    assert git(folder / "api", "status", "--porcelain").splitlines() == [
        "M a.txt",
        "A  s.txt",
        '?? "n w.txt"',
    ]
    assert (
        git(folder / "api", "branch", "--show-current")
        == ""
        == git(folder / "web", "branch", "--show-current")
    )
    assert not (folder / ".git").exists() and not (folder / ".harness-move").exists()
    assert not claimed(world, folder / "api")
    for name in "ab":
        for repo in ("api", "web"):
            assert "harness-move" not in git(
                world.home(name) / "Documents/shop" / repo, "for-each-ref"
            )
    assert not list((world.home("b") / ".local/state/agent-harness/arriving").glob("*"))
    assert (world.home() / "t3.log").read_text().count("auth session issue") == 1
    assert (world.home() / "t3.log").read_text().count("auth session revoke") == 1


@pytest.mark.parametrize("repos", [()])
def test_a_thread_comes_back_and_goes_again(
    world: World, repos: tuple[str, ...]
) -> None:
    world.thread(world.project("shop", *repos))
    record = world.go()
    folder = first = Path()
    for at, name in enumerate("bab", 1):
        world.use(name)
        folder = Path(record["arrived"]["folder"])
        first = folder / "api" if repos else folder
        (first / f"more{at}.txt").write_text("made here")
        git(first, "add", f"more{at}.txt")
        git(first, "commit", "-qm", f"new in stay {at}", "--", f"more{at}.txt")
        if at < 3:
            record = world.go(record["there"], to="a" if name == "b" else "b")
    works(folder)
    assert {"more1.txt", "more2.txt", "more3.txt"} <= {
        one.name for one in first.iterdir()
    }
    # A path from the first stay here, whose folder was left behind, and one that was only ever a link of ours.
    said = {one["path"]: one.get("why") for one in record["arrived"]["paths"]}
    assert len(said) == 3


@pytest.mark.parametrize("step", ["send"])
def test_whoever_dies_in_the_middle_leaves_it_to_the_next_look(
    world: World, step: str
) -> None:
    folder = world.thread(world.project("shop", "api", "web"))
    before = world.picture("a"), world.picture("b")
    real = getattr(move, step)

    def dies(*args: Any, **more: Any) -> Any:
        if step in ("_hold", "send"):
            real(*args, **more)
        raise KeyboardInterrupt

    world.patch.setattr(move, step, dies)
    with pytest.raises(KeyboardInterrupt):
        world.go()
    world.patch.setattr(move, step, real)
    (record,) = move.bring_to_an_end(world.config)
    if step == "_went":
        assert record["stage"] == "done"
        works(Path(record["arrived"]["folder"]))
        works(folder, branch="")
    else:
        assert (world.picture("a"), world.picture("b")) == before
        works(Path(world.go()["arrived"]["folder"]))


def test_a_repository_that_cannot_be_sent_keeps_all_three_here(world: World) -> None:
    folder = world.thread(world.project("shop", "api", "docs", "web"))
    (folder / "web/big.txt").write_text("this one will be missing")
    git(folder / "web", "add", "big.txt")
    git(folder / "web", "commit", "-qm", "with a file that Git has lost")
    blob = git(folder / "web", "rev-parse", "HEAD:big.txt")
    git(folder / "web", "rm", "-q", "big.txt")
    git(folder / "web", "commit", "-qm", "and without it again")
    (world.home() / "Documents/shop/web/.git/objects" / blob[:2] / blob[2:]).unlink()
    before = world.picture("b")
    with pytest.raises(No, match="web: git"):
        world.go()
    assert world.picture("b") == before
    works(folder)
    assert "prepare" not in (world.base / "asked").read_text()
    assert "harness-move" not in git(folder / "web", "for-each-ref")


@pytest.mark.parametrize(
    ("mode", "said"),
    [
        ("refuse", "Not today"),
    ],
)
def test_if_t3_does_not_move_it_everything_is_as_before(
    world: World, mode: str, said: str
) -> None:
    world.thread(world.project("shop", "api", "web"))
    before = world.picture("a"), world.picture("b")
    world.mode = mode
    world.patch.setattr(move, "_NOTICE_S", 0.5)
    with pytest.raises(No, match=said):
        world.go()
    assert (world.picture("a"), world.picture("b")) == before
    assert not world.row("a", "t1").get("handoff")
    assert (world.home() / "t3.log").read_text().count("revoke") >= 1
    record = move.records(world.config)[0]
    assert (record["stage"], said in record["why"]) == ("stayed", True)


@pytest.mark.parametrize("then", ["called off", "cut off", "tried again"])
def test_what_could_not_be_cleared_over_there_is_not_forgotten(
    world: World, then: str
) -> None:
    """T3 refuses, as somebody writes to the thread just then, and at that moment the other machine can't be reached."""
    world.thread(world.project("shop", "api"))
    before = world.picture("b")
    ask, cleared = move.ask, list[str]()

    def asks(name: str, machine: Any, job: Mapping[str, Any], *more: Any, **how: Any):
        if job["do"] == "undo":
            cleared.append(job["move"])
            if len(cleared) == 1:
                raise move.Unreached("It is switched off.")
        return ask(name, machine, job, *more, **how)

    def heard(line: str) -> None:
        if not line.startswith("Waiting") or world.asked:
            return
        world.asked.append(line)
        if then == "called off":
            move.back(world.config, record["move"])
        if then == "cut off":
            raise KeyboardInterrupt
        world.turn("t1", "completed")

    def writes() -> None:
        if not cleared:
            world.turn("t1")

    world.patch.setattr(move, "ask", asks)
    world.before = writes
    record = move.begin(world.config, "b", "t1", [])
    until = time.monotonic() + 20
    if then == "tried again":
        works(Path(move.leave(world.config, record, until, heard)["arrived"]["folder"]))
        return
    with pytest.raises(KeyboardInterrupt if then == "cut off" else move.CalledOff):
        move.leave(world.config, record, until, heard)
    (record,) = move.bring_to_an_end(world.config)
    assert (record["stage"], len(cleared)) == ("stayed", 2)
    assert world.picture("b") == before


def test_no_file_that_holds_secrets_by_its_name_goes_or_stays_in_silence(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    holds, shown = names_everything("HOLDS"), names_everything("SHOWN")
    folder = world.thread(world.project("shop", "api", "web"))
    notes, web = world.home() / "notes", folder / "web"
    (web / ".gitignore").write_text("/hidden/*\n!/hidden/.gitignore\n")
    places = notes, folder / "beside", web / "open", web / "hidden"
    for one in places:
        put(one, holds + shown)
    from_afar(world)
    words = ["thread", "--thread", "t1", "--to", "b", "--notes", str(notes)]
    assert command.run(words) == 0
    out = capsys.readouterr().out
    record = move.records(world.config)[-1]
    there = Path(record["arrived"]["folder"])
    why = "such files hold secrets"
    assert record["kept"] == {
        **{str(at / one): why for at in places[:2] for one in holds},
        **{str(web / "hidden" / one): f"Git ignores it, and {why}" for one in holds},
    }
    assert {one for one in record["left"] if "open work" in one} == {
        f"web/open/{one} goes along as open work, and {why}" for one in holds
    }
    # The first ones are printed, and all are noted.
    for path, reason in [*record["kept"].items()][:10]:
        assert f"- stays here: {path} ({reason})\n" in out
    for one in [one for one in record["left"] if "open work" in one][:10]:
        assert f"- {one}\n" in out
    assert "has to be brought over, by the thread or by a person" in out
    assert (
        lies_there(there / "beside")
        == {*shown}
        == lies_there(world.home("b") / "notes")
    )
    assert lies_there(there / "web/open") == {*holds, *shown}
    assert not (there / "web/hidden").exists()
    # The thread hears the first ones, and where all of them are.
    world.use("b")
    told = begin_session(world, there)
    assert f"{next(iter(record['kept']))} ({why})" in told
    assert f"and {3 * len(holds) - 10} more, all in " in told
    assert "has to be brought over, by you or by a person." in told


def test_stashes_stay_and_the_thread_hears_of_them_before_and_after(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Everybody who works in a repository shares one list. So none is taken along, and no list changes."""

    def stash(repo: Path, text: str) -> str:
        (repo / "a.txt").write_text(text)
        git(repo, "stash", "push", "-qm", text)
        return git(repo, "rev-parse", "refs/stash")

    project = world.project("shop", "api")
    folder = world.thread(project)
    home, there = project / "api", world.home("b") / "Documents/shop/api"
    stash(folder / "api", "mine")
    commit_all(folder / "api")
    git(home, "switch", "-q", "--detach")
    needed = stash(home, "on no branch")
    git(home, "switch", "-qc", "short")
    stash(home, "on a branch that is gone")
    git(home, "switch", "-q", "main")
    git(home, "branch", "-qD", "short")
    stash(there, "theirs")
    world.say("t1", f"needs {needed}")
    lists = [git(one, "stash", "list") for one in (home, there)]
    switched_off(world)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    here, out = move.here(world.config), capsys.readouterr().out
    said = [
        f"api: 1 stash(es) made on your branch stay on {here}: “On fix/it: mine”",
        f"api: 2 stash(es) of other branches stay on {here}",
    ]
    assert f"- {said[0]}\n- {said[1]}\nIf you need one of the stashes, apply" in out
    (record,) = move.records(world.config)
    click(world, record["project_id"])
    world.use("b")
    ((new,),) = world.ask(
        "b", "SELECT thread_id FROM orchestration_v2_projection_threads"
    )
    told = begin_session(world, Path(world.row("b", new)["worktreePath"]))
    assert f"{said[0]}. {said[1]}." in told and "before you move" not in told
    assert [git(one, "stash", "list") for one in (home, there)] == lists
    # One whose number was mentioned goes along like any other commit, and nothing else does.
    assert git(there, "for-each-ref", "--format=%(refname)", "refs/keep").split() == [
        f"refs/keep/moved/{needed}"
    ]
    # Without a branch none is the thread's own.
    row = {"name": "api", "path": str(home), "branch": ""}
    assert move_code.stashes(row, "x") == [
        "api: 3 stash(es) of other branches stay on x"
    ]


def test_a_password_in_the_conversation_is_said_and_never_shown(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.thread(world.project("solo"))
    value = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    world.say("t1", f"take this one: {value}", "user")
    world.say("t1", "thanks")
    world.ask(
        "a",
        "INSERT INTO scheduled_tasks(thread_id, title, enabled) VALUES('t1', 'look every morning', 1)",
    )
    world.set(
        "a", "t1", pullRequests=[{"repository": "o/r", "number": 7, "watching": True}]
    )
    team = world.home() / ".local/state/agent-harness/teams/shop/work.sqlite3"
    team.parent.mkdir(parents=True, mode=0o700)
    with closing(sqlite3.connect(team)) as db:
        db.execute("CREATE TABLE routes(actor TEXT PRIMARY KEY, thread TEXT)")
        db.execute("INSERT INTO routes VALUES('WRITER', 't1')")
        db.commit()
    team.chmod(0o600)
    assert command.run(["thread", "--thread", "t1", "--to", "b"]) == 0
    out = capsys.readouterr().out
    assert "The conversation goes along with a " in out and "24 Dec" in out
    assert "the team ledger here still has its old address as WRITER" in out
    assert "“look every morning” stays here" in out and "o/r#7 stays here" in out
    everything = out + "".join(
        one.read_text()
        for one in world.base.rglob("*.json")
        if "agent-harness" in str(one)
    )
    assert value not in everything


def test_notes_never_replace_what_lies_there(world: World) -> None:
    world.thread(world.project("solo"))
    notes = world.base / "memory"
    notes.mkdir()
    (notes / "same.md").write_text("same")
    (notes / "mine.md").write_text("from here")
    (notes / "key.md").write_text("ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")
    record = move.begin(world.config, "b", "t1", [notes])
    # Both machines are this one here, so their file has to come between the packing and the laying.
    ask = move.ask

    def asked(
        name: str, machine: Any, job: Mapping[str, Any], *args: Any, **more: Any
    ) -> Any:
        if job["do"] == "prepare":
            (notes / "mine.md").write_text("theirs")
        return ask(name, machine, job, *args, **more)

    world.patch.setattr(move, "ask", asked)
    record = move.leave(world.config, record, time.monotonic() + 20, print)
    (laid,) = record["laid"]
    assert laid["other"] == 1
    assert (notes / "mine.md").read_text() == "theirs"
    assert (Path(laid["beside"]) / "mine.md").read_text() == "from here"
    assert record["kept"] == {
        str(notes / "key.md"): "may hold a secret: github secret in line 1"
    }


def test_a_project_is_set_up_over_there_and_a_second_time_does_no_harm(
    world: World,
) -> None:
    root = new_project(world)
    (root / "api/pins.undo").write_text("1234")
    (root / "api/.docker").mkdir()
    (root / "api/.docker/config.json").write_text("{}")
    (root / "api/id_ed25519_sk").write_text("not in the history")
    (root / "api/id_ed25519_sk.pub").write_text("meant to be shown")
    (root / "api/ignored").write_text("large, and no secret")
    (root / "notes.txt").write_text("ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8")
    (root / "outside").symlink_to(world.base / "tools")
    other = world.home("b") / "Documents/.arriving/new"
    other.mkdir(parents=True)
    (other / "of somebody").touch()
    # Only names count. What lies in 20 GB of files would take the better part of an hour to search.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(credential_text, "find", pytest.fail)
        told = move_projects.carry(world.config, root, "b")
    there = world.home("b") / "Documents/new"
    assert (told["stood"], told["many"], told["back"]) == (False, True, "ready")
    assert told["stays"] == [
        "api/.env",
        "api/id_ed25519_sk",
        "api/pins.undo",
        "api/.docker/config.json",
        "web/.env",
    ]
    assert (there / "notes.txt").read_bytes() == (root / "notes.txt").read_bytes()
    assert sorted(one.name for one in (there / "api").iterdir()) == [
        ".docker",
        ".env.example",
        ".git",
        ".gitignore",
        ".npmrc",
        "a.txt",
        "id_ed25519_sk.pub",
        "ignored",
        "test.pem",
    ]
    assert git(there / "api", "for-each-ref") == git(root / "api", "for-each-ref")
    assert git(there / "api", "worktree", "list").count("\n") == 0
    assert (there.parent / ".arriving/new/of somebody").exists()
    assert os.readlink(there / "outside") == str(world.base / "tools")
    assert sorted(one.name for one in there.parent.iterdir()) == [
        ".arriving",
        "new",
        "new_moved",
    ]
    (there / "RULES.md").write_text("changed there")
    again = move_projects.carry(world.config, root, "b")
    assert again["stood"] and (there / "RULES.md").read_text() == "changed there"
    assert len(world.ask("b", "SELECT 1 FROM projection_projects")) == 2
    folder = world.thread(root)
    works(Path(world.go()["arrived"]["folder"]))
    works(folder, branch="")
