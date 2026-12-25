"""Everybody sees every migration: one map of the lines, all branches and all worktrees."""

import io
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from harness_core import (
    files,
    handoff,
    locks,
    migration_map,
    migration_view,
    parity,
    paths,
    radar,
    sensors,
    work,
    workspace_policy,
)
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

FOLDER = "alembic/versions"
POLICY = """[migrations]
live = "origin/main"
qa = "origin/qa"
placeholder = "9"
placeholder_digits = [4, 6]
"""


def text(number: str, parent: str | None, *sql: str, note: str = "") -> str:
    body = "".join(f"    op.execute({line!r})\n" for line in sql) or "    pass\n"
    return (
        f'"""{note}"""\nfrom alembic import op\n\nrevision = "{number}"\n'
        f"down_revision = {parent!r}\n\n\ndef upgrade():\n{body}"
    )


class World:
    """A repository with a published line, made with the Git that everybody uses, so branches have logs."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.repo = base / "app"
        self.repo.mkdir()
        self.config = paths.resolve({"HOME": str(base / "home")})
        self.clock = 1_790_000_000
        self.git("init", "-q", "-b", "main")
        (self.repo / ".harness.toml").write_text(POLICY)
        self.write("1155_first", text("1155", None, "CREATE TABLE first (id int)"))
        self.write("1156_second", text("1156", "1155", "CREATE TABLE second (id int)"))
        self.commit()
        self.publish("main")
        self.write("1157_third", text("1157", "1156", "CREATE TABLE third (id int)"))
        self.commit()
        self.publish("qa")

    def git(self, *args: str, at: Path | None = None) -> str:
        self.clock += 60
        stamp = f"{self.clock} +0000"
        return subprocess.run(
            ["git", "-c", "user.name=a", "-c", "user.email=a@example.org", *args],
            cwd=at or self.repo,
            env=os.environ | {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp},
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()

    def publish(self, line: str, commit: str = "HEAD") -> None:
        self.git("update-ref", f"refs/remotes/origin/{line}", commit)

    def branch(self, name: str, start: str = "origin/qa") -> Path:
        at = self.base / "trees" / name
        self.git("worktree", "add", "-q", "--no-track", "-b", name, str(at), start)
        return at

    def write(self, name: str, content: str, at: Path | None = None) -> Path:
        file = (at or self.repo) / FOLDER / f"{name}.py"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)
        return file

    def commit(self, at: Path | None = None) -> str:
        self.git("add", "-A", at=at)
        self.git("commit", "-qm", "work", at=at)
        return self.git("rev-parse", "HEAD", at=at)

    def add(self, at: Path, name: str, *args: str, parent: str = "1157") -> str:
        number = name.partition("_")[0]
        self.write(name, text(number, parent, *args), at)
        return self.commit(at)

    def map(self) -> dict[str, Any]:
        (found,) = migration_map.of_workspace(self.config, self.repo)
        return found

    def map_all(self) -> list[dict[str, Any]]:
        return migration_map.of_workspace(self.config, self.repo)

    def said(self, red: bool | None = None, place: str = "") -> list[str]:
        found = self.map()
        return [
            migration_view.say(w, place)
            for w in found["warnings"]
            if red in (None, w["red"]) and (not place or place in w["places"])
        ]

    def four(self, place: str, me: Collection[str] = ()) -> dict[str, Any]:
        found = self.map()
        part = migration_view.part(found, place) | {"reserved": found["reserved"]}
        return migration_view.four(part, me)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def open_rows(found: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The open migrations by number, where each has one state."""
    return {r["number"]: r for r in found["migrations"] if r["places"]}


def states(found: dict[str, Any], number: str) -> dict[str, list[str]]:
    """The owner of each state of one number, and where that state is."""
    rows = [r for r in found["migrations"] if r["places"] and r["number"] == number]
    return {r["owner"]: r["places"] for r in rows}


def test_before_mine_mine_after_mine_and_next_free(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    world.add(one, "1159_mine_too", "CREATE TABLE b (id int)", parent="1158")
    world.git("merge", "-q", "one", at=two)
    world.add(two, "1160_after", "CREATE TABLE c (id int)", parent="1159")
    mine = world.four("one")
    assert (mine["before"], mine["mine"]) == (["1157 (QA)"], "1158 > 1159")
    assert (mine["after"], mine["next"]) == (["1160 (two)"], "1161")
    theirs = world.four("two")
    # What was taken over is not one's own.
    assert theirs["mine"] == "1160" and theirs["others"] == "1158 > 1159"
    assert theirs["before"] == ["1159 (one)"]
    nobody = world.four("main")
    assert not nobody["mine"] and nobody["next"] == "1161" and not world.said()


def test_the_owner_goes_on_and_the_copy_stays_old(world: World) -> None:
    owner, taker = world.branch("owner"), world.branch("taker")
    world.add(owner, "9426_index", "CREATE INDEX i ON bills (a)")
    world.git("merge", "-q", "owner", at=taker)
    world.git("commit", "-q", "--allow-empty", "-m", "more", at=taker)
    assert open_rows(world.map())["9426"]["owner"] == "owner" and not world.said()
    world.add(owner, "9426_index", "CREATE INDEX i ON bills (a, b)", parent="1156")
    assert states(world.map(), "9426") == {"owner": ["owner"], "": ["taker"]}
    on = "9426 index on your branch is an earlier state of the one on owner"
    assert world.four("taker")["red"] == [on] and not world.four("owner")["red"]
    # What is said of the parent is what lies on that branch.
    assert world.four("taker")["before"] == ["1157 (QA)"]
    assert world.four("owner")["before"] == ["1156 (live)"]


def test_two_that_went_apart_hear_it_both_and_nobody_is_older(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "9426_index", "CREATE INDEX i ON bills (a)")
    world.git("merge", "-q", "one", at=two)
    world.add(one, "9426_index", "CREATE INDEX i ON bills (a, b)")
    world.add(two, "9426_index", "CREATE INDEX i ON bills (a, c)")
    said = "9426 is not the same everywhere: index (one), index (two). Compare them"
    assert world.four("one")["red"] == world.four("two")["red"] == [said]


def test_only_comments_differ_and_nothing_is_said(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    for at, note in ((one, "first words"), (two, "other words")):
        world.write("1158_a", text("1158", "1157", "UPDATE a SET b = 1", note=note), at)
        world.commit(at)
    assert states(world.map(), "1158") == {"one": ["one", "two"]} and not world.said()


def test_another_parent_is_another_state(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "9502_jobs", "CREATE TABLE jobs (id int)", parent="1156")
    world.git("merge", "-q", "one", at=two)
    world.add(two, "9502_jobs", "CREATE TABLE jobs (id int)", parent="1157")
    assert world.said() == ["9502 jobs on one is an earlier state of the one on two"]


def test_one_that_is_on_the_line_under_another_number(world: World) -> None:
    """A branch keeps its old number. That number even belongs to another migration by now."""
    late = world.branch("late", "origin/main")
    world.add(late, "1157_busy", "UPDATE jobs SET a = 1", parent="1156")
    world.add(world.repo, "1158_busy", "UPDATE jobs SET a = 1")
    world.publish("qa")
    assert world.said() == [
        "1157 busy on late is on the line as 1158 (QA), take it out"
    ]


def renumbered(world: World, before: str, after: str) -> None:
    """The line takes a migration in and gives it its number. Joining can change it a little."""
    joined = world.branch("joined")
    world.git("cherry-pick", "origin/qa..one", at=joined)
    world.git("mv", f"{FOLDER}/{before}.py", f"{FOLDER}/{after}.py", at=joined)
    world.add(joined, after, "CREATE INDEX i ON bills (a) WHERE a > 1")
    world.publish("qa", "joined")


def test_take_it_out_needs_proof_that_the_line_has_it(world: World) -> None:
    """This sentence can cost somebody an index. One name on both sides proves nothing."""
    one = world.branch("one")
    world.add(one, "9234_index", "CREATE INDEX i ON bills (a)")
    world.git("branch", "earlier", "one")
    world.add(one, "9234_index", "CREATE INDEX i ON bills (b)")
    renumbered(world, "9234_index", "1158_index")
    # The line went on from what is on both of them.
    take = "9234 index on {} is on the line as 1158 (QA), take it out"
    assert sorted(world.said()) == [take.format("earlier"), take.format("one")]
    # Whoever changes it afterwards has something that the line has not.
    world.add(one, "9234_index", "CREATE INDEX i ON bills (b, c)")
    compare = (
        "index is the name of 9234 (one) and 1158 (QA), which do different things."
        " Compare them, and keep both until then"
    )
    assert sorted(world.said()) == [take.format("earlier"), compare]
    assert world.four("one")["red"] == [compare]


def test_what_the_line_did_long_before_can_be_done_again(world: World) -> None:
    again = "CREATE TABLE second (id int)"
    world.add(world.branch("one"), "1158_once_more", again)
    assert not world.said()


def test_a_name_that_the_line_used_long_before_can_be_used_again(world: World) -> None:
    world.add(world.branch("one"), "1158_second", "ALTER TABLE second ADD COLUMN a int")
    assert not world.said()


def test_two_different_migrations_under_one_number(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_bills", "CREATE TABLE bills (id int)")
    world.add(two, "1158_people", "CREATE TABLE people (id int)")
    said = [
        "1158 is 2 different migrations: bills (one), people (two). One of them takes another number"
    ]
    assert world.said(red=True) == said
    assert world.four("one")["red"] == world.four("two")["red"] == said


def test_one_agent_with_two_under_one_placeholder_hears_it_too(world: World) -> None:
    """Who used a folder before says nothing about who wrote what."""
    at = world.branch("first")
    world.add(at, "9682_sites", "CREATE TABLE sites (id int)")
    world.git("checkout", "-q", "-b", "second", "origin/qa", at=at)
    world.add(at, "9682_offices", "CREATE TABLE offices (id int)")
    said = "9682 is 2 different migrations: sites (first), offices (second). One of them takes another number"
    for place in ("first", "second"):
        assert world.four(place)["red"] == [said]
    assert said in migration_view.render(world.map(), "", [], whole=True)


def test_a_branch_that_has_the_other_one_follows_the_other_one(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_bills", "CREATE TABLE bills (id int)")
    world.add(two, "1158_people", "CREATE TABLE people (id int)")
    more = world.branch("more", "one")
    world.add(more, "1159_more", "UPDATE bills SET a = 1", parent="1158")
    assert world.four("one")["after"] == ["1159 (more)"]
    assert world.four("two")["after"] == []


def test_only_a_real_parent_stands_before_another(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    world.add(one, "1159_b", "UPDATE b SET b = 1")
    world.add(one, "1160_c", "UPDATE c SET b = 1", parent="1158")
    mine = world.four("one")
    assert mine["mine"] == "1158 > 1160, 1159"
    said = "your branch has 2 ends, 1159, 1160: one has to follow the other"
    assert mine["red"] == [said]
    refused = ask(world, one, "me")
    assert not refused["ok"] and "1159 and 1160 are both ends" in refused["next"]
    assert ask(world, one, "me", base_ref="one~1")["ok"] is False
    assert ask(world, one, "me", base_ref="one~2")["down_revision"] == "1158"


def test_a_file_without_a_name_of_its_own_goes_by_its_content(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_migration", "CREATE TABLE bills (id int)")
    world.add(two, "1158_migration", "CREATE TABLE bills (id int, name text)")
    assert world.said(red=True) == [
        "1158 is not the same everywhere: without a name (one), without a name (two). Compare them"
    ]
    world.add(two, "1158_migration", "CREATE TABLE bills (id int)")
    assert not world.said(red=True)


def test_a_placeholder_never_counts_and_its_number_is_no_mistake(world: World) -> None:
    one, joined = world.branch("one"), world.branch("joined")
    world.add(one, "9405_linked", "ALTER TABLE bills ADD COLUMN a int")
    world.git("cherry-pick", "one", at=joined)
    world.git("mv", f"{FOLDER}/9405_linked.py", f"{FOLDER}/1158_linked.py", at=joined)
    world.add(joined, "1158_linked", "ALTER TABLE bills ADD COLUMN a bigint")
    found = world.map()
    assert found["next"] == "1159"
    assert open_rows(found)["9405"]["placeholder"] and not world.said(red=True)
    assert world.said() == [
        "linked is there under several numbers: 1158 (joined), 9405 (one)"
    ]
    world.publish("qa", "joined")
    assert [w["kind"] for w in world.map()["warnings"]] == ["out"]


def test_a_branch_that_the_line_has_taken_in_is_only_behind(world: World) -> None:
    one = world.branch("one")
    world.add(one, "9405_linked", "ALTER TABLE bills ADD COLUMN a int")
    world.git("merge", "-q", "--ff-only", "one")
    world.git("mv", f"{FOLDER}/9405_linked.py", f"{FOLDER}/1158_linked.py")
    world.add(world.repo, "1158_linked", "ALTER TABLE bills ADD COLUMN a int")
    world.publish("qa")
    assert not open_rows(world.map()) and not world.said()


@pytest.mark.parametrize("behind", [0, 9_999], ids=["right clock", "clock behind"])
def test_an_earlier_state_of_the_line_is_open_nowhere(
    world: World, behind: int
) -> None:
    """Whoever changed it on the line had a clock that was behind. What is on the line goes by no date."""
    world.add(world.repo, "1158_next", "CREATE TABLE next (id int)")
    world.branch("one", "main")
    world.clock -= behind
    for number in range(9):
        world.add(world.repo, "1158_next", f"CREATE TABLE next_{number} (id int)")
    world.publish("qa")
    world.clock += behind
    assert not open_rows(world.map()) and not world.said()


def test_two_real_numbers_for_one_migration_are_red(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_same", "CREATE TABLE bills (id int)")
    world.add(two, "1159_same", "CREATE TABLE bills (id int)")
    said = "same is there under several numbers: 1158 (one), 1159 (two)"
    assert world.said(red=True) == [said]


def test_a_parent_that_is_nowhere_and_one_that_has_its_number(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "9301_lost", "CREATE TABLE a (id int)", parent="9300")
    world.add(two, "9400_base", "CREATE TABLE b (id int)")
    world.add(two, "9401_next", "CREATE TABLE c (id int)", parent="9400")
    assert world.said(red=True) == [
        "9301 lost on one follows 9300, which is on no line and no branch"
    ]
    world.add(world.repo, "1158_base", "CREATE TABLE b (id int)")
    world.publish("qa")
    assert world.said(red=True)[1:] == [
        "9301 lost on one follows 9300, which is on no line and no branch",
        "9401 next on two follows 9400, which is 1158 by now",
    ]


def test_one_function_is_red_and_one_table_is_only_said(world: World) -> None:
    make = (
        "CREATE OR REPLACE FUNCTION {}() RETURNS int AS $$ UPDATE hidden SET a = 1 $$"
    )
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "9001_a", make.format("total"), "UPDATE bills SET a = 1")
    world.add(one, "9002_b", make.format("total"), parent="9001")
    assert not world.said()
    world.add(two, "9003_c", make.format("public.total"), "DELETE FROM bills")
    who = "9001 (one), 9002 (one), 9003 (two)"
    assert world.said() == [
        f"function total is written by {who}, and nobody follows the other",
        "table bills is changed by 9001 (one), 9003 (two), and nobody follows the other",
    ]
    assert [w["red"] for w in world.map()["warnings"]] == [True, False]


def test_what_a_branch_had_at_the_last_look(world: World) -> None:
    """A joined line is built anew without one unit. That can be meant, so it is said and not red."""
    unit, joined = world.branch("unit"), world.branch("joined")
    world.add(joined, "1158_waiting", "CREATE INDEX w ON bills (a)")
    world.map()
    world.git("reset", "-q", "--hard", "origin/qa", at=joined)
    found = world.map()
    assert [migration_view.say_dropped(d) for d in found["dropped"]] == [
        "1158 waiting is no longer on joined, and is on no branch"
    ]
    # Its number was seen, so it is not given out again.
    assert found["next"] == "1159"
    world.add(unit, "9684_waiting", "CREATE INDEX w ON bills (a)")
    said = "1158 waiting is no longer on joined, it is 9684 on unit"
    assert world.four("unit")["plain"] == [said] and world.four("joined")["plain"] == [
        said
    ]
    assert not world.map()["warnings"]
    world.git("merge", "-q", "unit", at=joined)
    assert not world.map()["dropped"]


def test_a_deleted_branch_is_said_once_it_is_nowhere_else(world: World) -> None:
    at = world.branch("gone")
    world.add(at, "1158_gone", "CREATE TABLE a (id int)")
    world.map()
    world.git("worktree", "remove", "--force", str(at))
    world.git("branch", "-D", "gone")
    found = world.map()
    assert [migration_view.say_dropped(d) for d in found["dropped"]] == [
        "1158 gone was on gone, which is deleted, and is on no branch"
    ]
    assert found["next"] == "1159"
    for file in (world.config.state / "migrations").iterdir():
        file.unlink()
    assert world.map()["next"] == "1159"


def test_files_in_no_commit_and_a_detached_worktree(world: World) -> None:
    one = world.branch("one")
    world.write("1158_new", text("1158", "1157", "UPDATE a SET b = 1"), one)
    row = open_rows(world.map())["1158"]
    assert (row["where"], row["owner"], row["loose"]) == (
        "not committed",
        "one",
        ["one"],
    )
    world.commit(one)
    assert open_rows(world.map())["1158"]["where"] == "branch"
    world.write("1158_new", text("1158", "1157", "UPDATE a SET b = 2"), one)
    assert open_rows(world.map())["1158"]["loose"] == ["one"]
    world.git("checkout", "-q", "--detach", at=one)
    assert states(world.map(), "1158") == {"one": ["one"], str(one): [str(one)]}


def test_only_what_is_on_no_line_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In 80 worktrees with 600 migrations each, all of them would be 48,000 files."""
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    new = world.write("1159_b", text("1159", "1158", "UPDATE a SET b = 2"), one)
    # A published one that somebody changes without a commit is not seen. The docs say so.
    world.write("1156_second", text("1156", "1155", "CREATE TABLE other (a int)"), one)
    read: list[str] = []
    real = Path.read_bytes

    def noted(self: Path) -> bytes:
        read.extend([self.name] if self.suffix == ".py" else [])
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", noted)
    assert set(open_rows(world.map())) == {"1158", "1159"}
    assert read == ["1158_a.py", "1159_b.py"]
    # As long as before, and with the time of before.
    was = new.stat()
    new.write_text(text("1160", "1158", "UPDATE a SET b = 2"))
    os.utime(new, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert set(open_rows(world.map())) == {"1158", "1160"}


def test_git_is_asked_as_often_for_200_branches_as_for_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, asked = subprocess.Popen, list[list[str]]()

    def noted(args: list[str], *more: Any, **named: Any) -> Any:
        asked.append([word for word in args if word[0] != "-"][:4])
        return cast(Any, real)(args, *more, **named)

    counts: list[tuple[int, int]] = []
    for many in (1, 200):
        for number in range(many):
            at = f"unit-{many}-{number}"
            world.git("branch", at, "origin/qa")
        tree = world.branch(f"last-{many}")
        world.add(tree, f"{1200 + many}_mine", f"UPDATE t{many} SET a = 1")
        monkeypatch.setattr(subprocess, "Popen", noted)
        assert len(world.map()["places"]) > many
        looked, asked[:] = len(asked), []
        assert ask(world, tree, "me")["ok"]
        counts.append((looked, len(asked)))
        asked.clear()
        monkeypatch.undo()
    # One of them is `git refs verify`, which finds what Git does not say itself.
    assert counts[0] == counts[1] and counts[0][0] == 8, counts


def test_the_owner_is_who_brought_it_in_and_never_a_joining_line(world: World) -> None:
    unit, joined = world.branch("unit"), world.branch("joined")
    world.add(unit, "9405_linked", "ALTER TABLE bills ADD COLUMN a int")
    world.git("merge", "-q", "--no-ff", "-m", "join", "unit", at=joined)
    world.add(joined, "9405_linked", "ALTER TABLE bills ADD COLUMN a bigint")
    assert states(world.map(), "9405") == {"unit": ["unit"], "": ["joined"]}
    assert world.four("unit")["red"] == [
        "9405 linked on your branch is an earlier state of the one on joined"
    ]
    # The unit goes on by itself, and is rebased.
    world.add(unit, "9406_more", "ALTER TABLE bills ADD COLUMN b int", parent="9405")
    world.add(world.repo, "1158_line", "CREATE TABLE line (id int)")
    world.publish("qa")
    world.git("rebase", "-q", "origin/qa", at=unit)
    assert states(world.map(), "9405")["unit"] == ["unit"]
    assert states(world.map(), "9406") == {"unit": ["unit"]}
    world.git("worktree", "remove", "--force", str(unit))
    world.git("branch", "-D", "unit")
    assert open_rows(world.map())["9405"]["owner"] == ""


def test_a_parent_that_the_line_itself_gave_another_number(world: World) -> None:
    """Nobody carries 9310 any more. The line's own history knows what became of it."""
    late, joined = world.branch("late"), world.branch("joined")
    world.add(joined, "9310_dismissal", "ALTER TABLE a ADD COLUMN b int")
    world.git(
        "mv", f"{FOLDER}/9310_dismissal.py", f"{FOLDER}/1158_dismissal.py", at=joined
    )
    world.add(joined, "1158_dismissal", "ALTER TABLE a ADD COLUMN b int")
    world.git("merge", "-q", "--no-ff", "-m", "join", "joined")
    world.publish("qa")
    world.git("worktree", "remove", "--force", str(joined))
    world.git("branch", "-D", "joined")
    world.add(late, "9654_text", "UPDATE b SET c = 1", parent="9310")
    for _ in range(2):
        assert world.said(red=True) == [
            "9654 text on late follows 9310, which is 1158 by now"
        ]


def test_a_computed_name_is_no_table(world: World) -> None:
    one = world.branch("one")
    lines = (
        "op.execute(f'DELETE FROM public.{name}')",
        "op.execute('DELETE FROM public.' + name)",
        "op.execute('DROP TABLE %s' % name)",
        "op.execute('CREATE FUNCTION public.{}() RETURNS int'.format(name))",
        "op.create_index('i', table, ['a'])",
        "op.create_table(name(), column)",
        "op.execute('UPDATE real SET a = 1')",
    )
    body = text("1158", "1157").replace(
        "    pass\n", "".join(f"    {x}\n" for x in lines)
    )
    world.write("1158_a", body, one)
    found = world.map()
    row = open_rows(found)["1158"]
    assert (row["tables"], row["functions"]) == (["real"], [])
    assert found["computed"] == ["1158_a.py on one"] and not found["unread"]


def test_who_had_it_by_a_commit_comes_before_who_was_made_there(world: World) -> None:
    """Both have it in the same second, and the name of the other one comes first."""
    world.add(world.branch("zebra"), "1158_a", "UPDATE a SET b = 1")
    world.clock -= 60
    world.git("branch", "alpha", "zebra")
    assert states(world.map(), "1158") == {"zebra": ["alpha", "zebra"]}


def test_a_log_is_read_again_only_when_its_branch_has_moved(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = world.branch("one"), world.branch("two")
    for at, name in ((one, "1158_a"), (two, "1159_b")):
        world.add(at, name, f"UPDATE {name} SET b = 1")
    real, read = parity.ref_moves, list[str]()

    def noted(repo: Path, ref: str) -> list[tuple[str, str, int, str]]:
        read.append(ref)
        return real(repo, ref)

    monkeypatch.setattr(parity, "ref_moves", noted)
    first = world.map()
    assert read == ["refs/heads/one", "refs/heads/two"]
    world.add(two, "1160_c", "UPDATE c SET b = 1", parent="1159")
    then = open_rows(world.map())
    assert read[2:] == ["refs/heads/two"]
    assert {n: r["owner"] for n, r in then.items()} == {
        "1158": "one",
        "1159": "two",
        "1160": "two",
    }
    assert open_rows(first)["1158"] == then["1158"] | {
        "group": open_rows(first)["1158"]["group"]
    }


def test_an_agent_sees_its_own_and_the_lead_sees_all(world: World) -> None:
    units = [world.branch(name) for name in ("one", "two", "three")]
    for number in ("9001", "9002"):
        world.add(units[0], f"{number}_n{number}", f"UPDATE t{number} SET a = 1")
    for at in units[1:]:
        world.git("merge", "-q", "one", at=at)
        world.git("commit", "-q", "--allow-empty", "-m", "more", at=at)
    for number in ("9001", "9002"):
        world.add(units[0], f"{number}_n{number}", f"UPDATE t{number} SET a = 2")
    world.add(units[1], "9003_mine", "UPDATE x SET a = 1", parent="9000")
    world.add(world.branch("else"), "9004_e", "UPDATE y SET a = 1", parent="9009")
    found = world.map()
    own = migration_view.render(found, "two", [])
    said = "9001 n9001 on your branch is an earlier state of the one on one"
    assert said in own and "9009" not in own
    assert own.endswith("4 red, 6 open, 0 not read. `--all` shows them.")
    whole = migration_view.render(found, "two", [], whole=True)
    # The same sentences, one for all branches that it concerns.
    assert "9001 n9001 on three, two is an earlier state of the one on one" in whole
    assert "9004 e on else follows 9009, which is on no line and no branch" in whole


def test_only_a_comment_is_changed_and_not_committed(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    before = open_rows(world.map())["1158"]
    world.write("1158_a", text("1158", "1157", "UPDATE a SET b = 1", note="new"), one)
    after = open_rows(world.map())["1158"]
    assert (after["loose"], after["written"]) == ([], before["written"])


def test_a_file_that_git_lacks_is_said_and_read_once_it_is_there(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    world.git("worktree", "remove", "--force", str(one))
    oid = world.git("rev-parse", f"one:{FOLDER}/1158_a.py")
    blob = world.repo / ".git/objects" / oid[:2] / oid[2:]
    blob.rename(world.base / "away")
    assert "1158_a.py: Git does not have it, on one" in world.map()["unread"]
    (world.base / "away").rename(blob)
    found = world.map()
    assert not found["unread"] and open_rows(found)["1158"]["parents"] == ["1157"]


def test_what_cannot_be_read_is_said(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.write("1158_half", "<<<<<<< ours\nrevision = '1158'\n", one)
    computed = text("1159", None).replace(
        "down_revision = None", "down_revision = ABOVE"
    )
    world.write("1159_computed", computed, one)
    world.add(two, "1160_named", "x")
    world.write(
        "1160_named", text("1160", "1157") + "op.execute(f'DROP TABLE {t}')\n", two
    )
    world.git("checkout", "-q", "--orphan", "empty")
    world.git("rm", "-rqf", ".")
    world.git("commit", "-q", "--allow-empty", "-m", "empty")
    (world.repo / ".harness.toml").write_text(POLICY)
    world.git("worktree", "add", "-q", str(world.base / "gone"), "main")
    subprocess.run(["rm", "-r", str(world.base / "gone")], check=True)
    said = world.map()["unread"]
    assert said == [
        f"the worktree {world.base / 'gone'} is not there",
        f"no folder {FOLDER} on empty",
        "1158_half.py: it cannot be parsed, on one",
        "1159_computed.py: its parent is computed or no text, on one",
    ]
    assert open_rows(world.map())["1158"]["places"] == ["one"]
    whole = migration_view.render(world.map(), "", [], whole=True)
    assert "1159 computed · follows nobody can read what" in whole
    world.write("1159_computed", computed.replace("ABOVE", "1158"), one)
    assert said == world.map()["unread"]


def test_ids_instead_of_numbers_have_no_next(world: World) -> None:
    for file in (world.repo / FOLDER).iterdir():
        file.unlink()
    world.write("1975ea83b712_a", text("1975ea83b712", None, "UPDATE a SET b = 1"))
    world.commit()
    for line in ("main", "qa"):
        world.publish(line)
    one = world.branch("one")
    world.write("44aa7ce0d111_b", text("44aa7ce0d111", "1975ea83b712"), one)
    mine = world.four("one")
    assert mine["next"] == "not clear, this folder has IDs and no numbers"
    assert mine["mine"] == "44aa7ce0d111"


def test_without_a_published_line(world: World) -> None:
    for line in ("main", "qa"):
        world.git("update-ref", "-d", f"refs/remotes/origin/{line}")
    one = world.branch("one", "main")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    found = world.map()
    assert [line["label"] for line in found["lines"]] == ["local main"]
    assert list(open_rows(found)) == ["1158"]
    assert "no published line here, measured against the local main" in found["unread"]


@pytest.mark.parametrize(
    "table",
    [
        "live = 'main'",
        "live = 3",
        "live = 'a/../b'",
        "placeholder = '9'",
        "placeholder = '9'\nplaceholder_digits = [6, 4]",
        "placeholder = 'x'\nplaceholder_digits = [4, 6]",
        "surprise = 1",
    ],
)
def test_a_setting_that_makes_no_sense_is_refused(world: World, table: str) -> None:
    (world.repo / ".harness.toml").write_text(f"[migrations]\n{table}\n")
    with pytest.raises(HarnessError, match="workspace_policy_invalid"):
        world.map()


def test_a_number_seen_under_other_settings_does_not_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the table 2405 is a number like any other. It must not be the highest one for ever."""
    world.add(world.branch("one"), "2405_linked", "UPDATE a SET b = 1")
    policy = world.repo / ".harness.toml"
    policy.unlink()
    assert world.map()["next"] == "2406"
    policy.write_text(POLICY.replace('"9"', '"2"'))
    assert world.map()["next"] == "1158"
    # In doubt about the settings the map is shown and not kept.
    world.add(world.branch("two"), "1158_new", "UPDATE b SET b = 1")

    def doubt(workspace: Path) -> Path | None:
        return workspace

    monkeypatch.setattr(workspace_policy, "doubt", doubt)
    found = world.map()
    assert found["next"] == "1159" and "not kept" in found["unread"][-1]
    monkeypatch.undo()
    world.git("worktree", "remove", "--force", str(world.base / "trees/two"))
    world.git("branch", "-D", "two")
    # Who has seen a number does not forget it, whatever the settings are.
    assert world.map()["next"] == "1159"


def test_placeholders_that_no_setting_names_leave_the_next_number_open(
    world: World, begun: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """Until the table is written, a placeholder looks like the highest number. Nobody is given the one after it."""
    import harness_cli

    one = world.branch("one")
    world.add(one, "1160_mine", "UPDATE a SET b = 1")
    world.add(one, "97760_later", "UPDATE b SET b = 1", parent="1160")
    policy = world.repo / ".harness.toml"
    policy.unlink()
    unclear = "not clear, 1161 or 97761, set `[migrations]`"
    assert world.map()["next"] == unclear
    assert f"next free {unclear}" in turn(world, one)[0]
    refused = ask(world, one, "me")
    assert (refused["ok"], refused["next"]) == (False, unclear)
    assert harness_cli.main(["migration", "next", "--workspace", str(one)]) == 3
    assert unclear in capsys.readouterr().out
    assert not locks.list_migrations(world.config, world.repo)
    policy.write_text(POLICY)
    assert world.map()["next"] == "1161" and ask(world, one, "me")["revision"] == "1161"


def test_numbers_made_of_dates_go_on_into_the_next_year(world: World) -> None:
    world.write("20251130_a", text("20251130", "1157", "UPDATE a SET b = 1"))
    world.commit()
    world.publish("qa")
    world.add(
        world.branch("one"), "20260105_b", "UPDATE c SET b = 1", parent="20251130"
    )
    assert world.map()["next"] == "20260106"


def test_another_project_with_other_lines_and_two_folders(world: World) -> None:
    (world.repo / ".harness.toml").write_text("[migrations]\nlive = 'origin/release'\n")
    other = world.repo / "jobs/migrations/versions"
    other.mkdir(parents=True)
    (other / "9000_a.py").write_text(text("9000", None, "UPDATE a SET b = 1"))
    world.commit()
    world.git("update-ref", "refs/remotes/origin/release", "HEAD")
    world.publish("qa")
    maps = migration_map.of_workspace(world.config, world.repo)
    assert [m["folder"] for m in maps] == [FOLDER, "jobs/migrations/versions"]
    # Each folder counts for itself, and nothing is a placeholder unless the project says so.
    assert [m["next"] for m in maps] == ["1158", "9001"]
    assert maps[0]["lines"][0]["ref"] == "origin/release"


# --- a number for whoever asks -----------------------------------------------------------------------------------------


def ask(world: World, at: Path, who: str, **more: Any) -> dict[str, Any]:
    actor = radar.Actor(who, "codex", True, observed=frozenset({who}))
    return locks.allocate_migration(world.config, at, actor, **more)


def test_next_gives_the_number_that_status_names(
    world: World, begun: list[Path]
) -> None:
    """Also what lies on another branch or in no commit counts, and a placeholder never does."""
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1160_far", "UPDATE a SET b = 1")
    world.add(one, "9700_later", "UPDATE b SET b = 1", parent="1160")
    world.write("1163_new", text("1163", "1157"), two)
    assert world.map()["next"] == "1164"
    given = ask(world, two, "me", slug="mine")
    # It follows what the branch has. Whoever has nothing follows the line.
    assert (given["revision"], given["down_revision"]) == ("1164", "1163")
    assert "next free 1165" in turn(world, world.branch("three"))[0]
    assert world.map()["next"] == "1165"
    given = ask(world, world.repo, "other")
    assert (given["revision"], given["down_revision"]) == ("1165", "1157")
    assert ask(world, two, "me", base_ref="origin/main")["down_revision"] == "1156"
    assert world.four("two", ["me"])["reserved"] == ["1164", "1166"]
    # A reservation stays at its number when its migration goes on under another one.
    world.add(two, "1170_mine", "UPDATE c SET b = 1", parent="1163")
    slots = {slot["revision"]: slot["now"] for slot in world.map()["reserved"]}
    assert slots == {"1164": "1170 (two)", "1165": "", "1166": ""}


def test_two_who_ask_at_the_same_moment_get_two_numbers(world: World) -> None:
    one = world.branch("one")
    named = world.map()["next"]

    def one_of_them(number: int) -> str:
        return ask(world, one, str(number))["revision"]

    with ThreadPoolExecutor(6) as pool:
        given = list(pool.map(one_of_them, range(6)))
    assert min(given) == named and sorted(given) == [str(1158 + n) for n in range(6)]
    assert world.map()["next"] == "1164"


def test_next_where_ids_are_used(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import harness_cli

    ids = World.__new__(World)
    ids.repo, ids.config, ids.clock = tmp_path / "ids", world.config, world.clock
    (ids.repo / FOLDER).mkdir(parents=True)
    ids.git("init", "-q", "-b", "main")
    ids.write("1975ea83b712_a", text("1975ea83b712", None, "UPDATE a SET b = 1"))
    ids.commit()
    assert not ask(ids, ids.repo, "me")["ok"]
    assert locks.list_migrations(ids.config, ids.repo) == []
    assert harness_cli.main(["migration", "next", "--workspace", str(ids.repo)]) == 3
    assert "Nothing reserved in" in capsys.readouterr().out


def test_no_number_is_given_while_the_settings_are_in_doubt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without them a placeholder counts as a number, and the wrong one would be reserved for good."""

    def doubted(workspace: Path) -> Any:
        raise workspace_policy.InDoubt(workspace)

    monkeypatch.setattr(workspace_policy, "location", doubted)
    with pytest.raises(HarnessError, match="workspace_policy_unreadable"):
        ask(world, world.repo, "me")
    monkeypatch.undo()
    assert locks.list_migrations(world.config, world.repo) == []


# --- what the independent reader found: a number that is taken is never given out ---------------------------------------


def test_a_number_in_the_graph_of_an_explicit_base_is_taken(world: World) -> None:
    ahead = world.branch("ahead")
    world.add(ahead, "1158_future", "UPDATE a SET b = 1")
    world.git("tag", "future", "ahead")
    world.git("worktree", "remove", "--force", str(ahead))
    world.git("branch", "-D", "ahead")
    given = ask(world, world.repo, "me", base_ref="future")
    assert (given["revision"], given["down_revision"]) == ("1159", "1158")
    # There a name can say another number than the content.
    ahead = world.branch("more", "future")
    world.write("1160_more", text("1158a", "1158"), ahead)
    world.commit(ahead)
    world.git("tag", "later", "more")
    world.git("worktree", "remove", "--force", str(ahead))
    world.git("branch", "-D", "more")
    assert ask(world, world.repo, "me", base_ref="later")["revision"] == "1161"


def test_the_first_number_after_the_line_can_look_like_a_placeholder(
    world: World,
) -> None:
    world.write("8999_last", text("8999", "1157", "UPDATE a SET b = 1"))
    world.commit()
    world.publish("qa")
    world.add(world.branch("one"), "9000_later", "UPDATE b SET b = 1", parent="8999")
    assert world.map()["next"] == "10000"
    assert [ask(world, world.repo, "me")["revision"] for _ in "ab"] == [
        "10000",
        "10001",
    ]


@pytest.mark.parametrize("name", ["1158", "1158-a", "1158add_b", "1158 a", "1158.old"])
def test_a_file_can_begin_with_its_number_in_many_ways(world: World, name: str) -> None:
    world.write(name, "# nothing in it yet", world.branch("one"))
    assert ask(world, world.repo, "me")["revision"] == "1159"


def test_a_worktree_that_is_gone_can_have_left_a_commit(world: World) -> None:
    one = world.branch("one")
    world.git("checkout", "-q", "--detach", at=one)
    world.add(one, "1158_nowhere_else", "UPDATE a SET b = 1")
    shutil.rmtree(one)
    assert ask(world, world.repo, "me")["revision"] == "1159"


def test_a_number_that_is_deleted_on_disk_is_still_in_the_commit(world: World) -> None:
    one = world.branch("one")
    world.write("add_status", text("1158", "1157", "UPDATE a SET b = 1"), one)
    world.commit(one)
    (one / FOLDER / "add_status.py").unlink()
    assert ask(world, world.repo, "me")["revision"] == "1159"


def test_an_older_look_that_is_kept_late_takes_nothing_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    does, meanwhile = migration_map._keep, [True]  # pyright: ignore[reportPrivateUsage]

    def slowly(*args: Any) -> str:
        if meanwhile and meanwhile.pop():
            one = world.branch("one")
            world.add(one, "1158_seen", "UPDATE a SET b = 1")
            assert world.map()["next"] == "1159"
            world.git("worktree", "remove", "--force", str(one))
            world.git("branch", "-D", "one")
        return does(*args)

    monkeypatch.setattr(migration_map, "_keep", slowly)
    world.map()
    assert ask(world, world.repo, "me")["revision"] == "1159"


def test_the_repository_and_the_folder_above_it_share_one_ledger(world: World) -> None:
    other = world.base / "other"
    other.mkdir()
    world.git("init", "-q", at=other)
    given = [
        ask(world, world.repo, "one"),
        ask(world, world.base, "two", repo_rel="app"),
        ask(world, world.branch("three"), "three"),
    ]
    assert [g["revision"] for g in given] == ["1158", "1159", "1160"]
    for root in (world.repo, world.base):
        kept = locks.list_migrations(world.config, root)
        assert [slot["revision"] for slot in kept] == ["1158", "1159", "1160"]


REST: dict[str, Any] = {"rest": True}
DAMAGE: dict[str, Callable[[Path], object]] = {
    "empty": lambda file: file.write_bytes(b""),
    "words": lambda file: file.write_text("hello\n"),
    "zeros": lambda file: file.write_text("0" * 40 + "\n"),
    "closed": lambda file: file.chmod(0),
}


def shy(world: World, folder: bool = False) -> Path:
    """A branch with a migration that nobody has looked at yet, and the file in which Git keeps where it stands."""
    at = world.branch("shy")
    world.add(at, "1158_shy", "UPDATE a SET b = 1")
    if not folder:
        world.git("worktree", "remove", str(at))
    return world.repo / ".git/refs/heads/shy"


@pytest.mark.parametrize("folder", [False, True], ids=["", "in a worktree"])
@pytest.mark.parametrize("how", DAMAGE)
def test_a_branch_that_git_cannot_read_can_have_any_number(
    world: World, how: str, folder: bool
) -> None:
    """Git leaves it out of every list with a warning. So its number was given out a second time."""
    file, stood = shy(world, folder), world.git("rev-parse", "shy")
    DAMAGE[how](file)
    refused = ask(world, world.repo, "me")
    assert not refused["ok"], refused
    way = f"Git cannot read the branch shy: `git -C {world.repo} rev-parse --verify --quiet 'refs/heads/shy^{{commit}}' || {{ mv {file} {world.repo}/.git/damaged-heads%2Fshy && "  # fmt: skip
    if how == "closed":
        said = "Git cannot read the branch shy, because nobody may read its file"
        way = f"{said}: `chmod u+r {file}`"
    assert refused["next"].startswith(f"not clear, {way}"), refused["next"]
    assert not locks.list_migrations(world.config, world.repo)
    found = world.map()
    assert found["next"] == refused["next"] and way in " ".join(found["unread"])
    assert "1158" not in ask(world, world.repo, "me")["next"]
    # What it says to do brings the branch back as it stood, and the number after it is free.
    command = ["sh", "-c", refused["next"].split("`")[1]]
    subprocess.run(command, check=True, cwd=world.base, timeout=20)
    assert world.git("rev-parse", "shy") == stood
    assert ask(world, world.repo, "me")["revision"] == "1159"


@pytest.mark.parametrize("gone", [False, True], ids=["", "the folder is gone"])
@pytest.mark.parametrize("how", DAMAGE)
def test_a_checkout_that_git_cannot_place_can_have_any_number(
    world: World, how: str, gone: bool
) -> None:
    """It was on no branch, so only its own `HEAD` has what it committed. Damaged, that reads like one before the first
    commit."""
    at = world.branch("loose")
    world.git("checkout", "-q", "--detach", at=at)
    stood = world.add(at, "1158_loose", "UPDATE a SET b = 1")
    (at / FOLDER / "1158_loose.py").unlink()
    if gone:
        shutil.rmtree(at)
    head = world.repo / ".git/worktrees/loose/HEAD"
    DAMAGE[how](head)
    refused = ask(world, world.repo, "me")
    assert not refused["ok"], refused
    said = f"Git cannot read what {at} stands on: {head} is damaged"
    if how == "closed":
        said = f"Git cannot read what {at} stands on, because nobody may read its file"
        assert f"`chmod u+r {head}` brings it back" in refused["next"]
    else:
        assert stood in refused["next"]
    assert refused["next"].startswith(f"not clear, {said}"), refused["next"]
    assert not locks.list_migrations(world.config, world.repo)
    found = world.map()
    assert found["next"] == refused["next"] and said in " ".join(found["unread"])
    head.chmod(0o644)
    head.write_text(stood + "\n")
    assert ask(world, world.repo, "me")["revision"] == "1159"


@pytest.mark.parametrize("how", DAMAGE)
def test_a_main_checkout_that_git_cannot_place_gives_no_number(
    world: World, how: str
) -> None:
    world.add(world.repo, "1158_mine", "UPDATE a SET b = 1")
    two, head = world.branch("two"), world.repo / ".git/HEAD"
    was = head.read_text()
    DAMAGE[how](head)
    for at in (world.repo, two):
        refused = ask(world, at, "me")
        assert not refused["ok"] and refused["next"].startswith("not clear"), refused
    head.chmod(0o644)
    head.write_text(was)
    assert ask(world, two, "me")["revision"] == "1159"


def test_what_nobody_can_name_can_have_any_number(world: World) -> None:
    """Git says nothing of a folder of branches that nobody may open. It looks as if there was none."""
    at = world.branch("team/shy")
    world.add(at, "1158_shy", "UPDATE a SET b = 1")
    world.git("worktree", "remove", str(at))
    folder = world.repo / ".git/refs/heads/team"
    folder.chmod(0)
    try:
        refused = ask(world, world.repo, "me")
        assert not refused["ok"], refused
        assert "not clear, Git cannot read every branch here" in refused["next"]
    finally:
        folder.chmod(0o755)
    assert ask(world, world.repo, "me")["revision"] == "1159"


def test_the_line_that_git_cannot_read_is_not_taken_for_one_that_is_not_here(
    world: World,
) -> None:
    file = world.repo / ".git/refs/remotes/origin/main"
    stood = file.read_text().strip()
    file.write_bytes(b"")
    kept, git = world.repo / ".git/damaged-remotes%2Forigin%2Fmain", f"git -C {world.repo}"  # fmt: skip
    line = "refs/remotes/origin/main"
    way = (
        f"Git cannot read origin/main: `{git} rev-parse --verify --quiet '{line}^{{commit}}' || {{ mv {file} {kept} &&"
        f" {{ {git} update-ref {line} {stood} {'0' * 40} || {{ mv {kept} {file}; false; }}; }}; }}` brings it back"
    )
    assert ask(world, world.repo, "me")["next"] == f"not clear, {way}"
    (world.repo / ".harness.toml").unlink()
    assert ask(world, world.repo, "me")["next"] == f"not clear, {way}"


def test_a_name_that_git_does_not_allow_can_have_any_number(world: World) -> None:
    """Some programs that copy a folder make a second file beside the first one."""
    file = world.repo / ".git/refs/heads/main 2"
    at = world.branch("shy")
    stood = world.add(at, "1158_shy", "UPDATE a SET b = 1")
    world.git("worktree", "remove", str(at))
    (world.repo / ".git/refs/heads/shy").rename(file)
    refused = ask(world, world.repo, "me")["next"]
    said = f"Git allows no branch called main 2. It has commit {stood[:12]}: `git "
    assert refused.startswith(f"not clear, {said}")
    # What it says to do keeps the commit, so its number stays taken.
    command = ["sh", "-c", refused.split("`")[1]]
    subprocess.run(command, check=True, cwd=world.base, timeout=20)
    assert not file.exists()
    assert ask(world, world.repo, "me")["revision"] == "1159"


def test_without_a_log_or_a_file_it_still_says_where_to_look(world: World) -> None:
    file = shy(world)
    log = world.repo / ".git/logs/refs/heads/shy"
    kept = log.read_bytes()
    file.write_bytes(b"")
    said = "not clear, Git cannot read the branch shy, and Git's log does not say where it stood. "
    look = (
        f"look with `git -C {world.repo} fsck` for commits that no branch has any more"
    )
    log.write_bytes(b"\0" * 40)
    for _ in range(2):
        refused = ask(world, world.repo, "me")["next"]
        assert refused.startswith(said) and refused.endswith(look)
        log.unlink(missing_ok=True)
    log.write_bytes(kept)
    file.unlink()
    # One that is in Git's own list of names has no file.
    stood, packed = world.git("rev-parse", "main"), world.repo / ".git/packed-refs"
    packed.write_text(f"{stood} refs/heads/a..b\n")
    said = (
        f"Git cannot read the branch a..b: `git -C {world.repo} refs verify` says why"
    )
    assert ask(world, world.repo, "me")["next"] == f"not clear, {said}"
    look = shlex.split(said.split("`")[1])
    ran = subprocess.run(look, capture_output=True, text=True, timeout=20)
    assert ran.returncode and "a..b" in ran.stderr


def test_what_git_says_of_it_is_read_in_every_language(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git speaks the language of whoever calls it, where it has the words."""
    shy(world).write_bytes(b"")
    git, real = tmp_path / "bin/git", shutil.which("git")
    git.parent.mkdir()
    other = f"{real} \"$@\" 2>&1 >&3 | sed 's/ignoring broken ref/ignoriere defekte Referenz/' >&2"
    git.write_text(
        f'#!/bin/sh\n[ "$LC_ALL" = C ] && exec {real} "$@"\nexec 3>&1\n{other}\n'
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{git.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    said = subprocess.run(["git", "branch"], cwd=world.repo, capture_output=True)
    assert b"ignoriere" in said.stderr
    assert "cannot read the branch shy" in ask(world, world.repo, "me")["next"]


def test_what_is_no_branch_holds_no_number_up(world: World) -> None:
    """`origin/HEAD` is only another name for a line, and nobody counts what is in a stash."""
    refs = world.repo / ".git/refs"
    (refs / "remotes/origin/HEAD").write_bytes(b"")
    (refs / "stash").write_bytes(b"")
    (refs / "t3").mkdir()
    (refs / "t3/one").write_bytes(b"")
    assert ask(world, world.repo, "me")["revision"] == "1158"


def test_a_branch_whose_commit_is_gone_is_named(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = shy(world)
    file.write_text("1" * 40 + "\n")
    refused = ask(world, world.repo, "me")
    why = "not clear, app: the commit of refs/heads/shy (111111111111) is missing"
    assert not refused["ok"] and refused["next"].startswith(why)

    def slow(*_: object, **__: object) -> None:
        raise HarnessError("leak_git_failed", detail={"reason": "timeout"})

    monkeypatch.setattr(migration_map, "_read", slow)
    refused = ask(world, world.repo, "me")
    said = "not clear, Git did not answer in time. Ask again"
    assert not refused["ok"] and refused["next"] == said


def test_a_branch_whose_history_is_gone_leads_to_what_is_missing(world: World) -> None:
    file = shy(world)
    stood = world.git("rev-parse", "shy^{tree}")
    (world.repo / ".git/objects" / stood[:2] / stood[2:]).unlink()
    refused = ask(world, world.repo, "me")
    assert not refused["ok"] and file.exists()
    look = shlex.split(refused["next"].split("`")[1])
    ran = subprocess.run(look, capture_output=True, text=True, timeout=20)
    assert ran.returncode and stood in ran.stdout + ran.stderr


def test_who_is_ahead_is_told_by_the_parents_and_not_by_the_name(world: World) -> None:
    """Live has one more than QA. And where both go on from one place, nobody can tell."""
    world.add(world.repo, "1158_hotfix", "UPDATE a SET b = 1")
    world.publish("main")
    assert ask(world, world.repo, "me")["down_revision"] == "1158"
    world.git("checkout", "-q", "--detach", "origin/qa")
    world.add(world.repo, "1160_other", "UPDATE c SET b = 1")
    world.publish("qa")
    refused = ask(world, world.repo, "me")
    assert not refused["ok"] and "1158 and 1160 are both ends" in refused["next"]
    given = ask(world, world.repo, "me", base_ref="origin/qa")
    assert (given["revision"], given["down_revision"]) == ("1161", "1160")


def test_nothing_is_given_out_where_something_is_not_known(world: World) -> None:
    policy = world.repo / ".harness.toml"
    policy.write_text(POLICY.replace("origin/main", "origin/mian"))
    refused = ask(world, world.repo, "me")
    assert refused["next"] == "not clear, origin/mian, the line for live, is not here"
    policy.write_text(POLICY)
    one = world.branch("one")
    file = world.write("add_status", "<<<<<<<", one)
    assert "add_status.py, it cannot be parsed" in ask(world, world.repo, "me")["next"]
    file.unlink()
    (one / FOLDER).chmod(0)
    assert "nobody can read the folder of one" in ask(world, world.repo, "me")["next"]
    (one / FOLDER).chmod(0o700)
    assert ask(world, world.repo, "me")["revision"] == "1158"
    ledger = locks.db_path(world.config, world.repo)
    ledger.write_bytes(b"this is no database" * 100)
    refused = ask(world, world.repo, "me")
    assert not refused["ok"] and "(DatabaseError)" in refused["next"]
    assert ledger.read_bytes().startswith(b"this is no database")


def test_ids_that_are_only_on_a_branch(world: World) -> None:
    for file in (world.repo / FOLDER).iterdir():
        file.unlink()
    world.commit()
    for line in ("main", "qa"):
        world.publish(line)
    world.write("1975ea83b712_a", text("1975ea83b712", None), world.branch("one"))
    assert "IDs and no numbers" in ask(world, world.repo, "me")["next"]


def test_two_folders_have_nothing_to_do_with_each_other(world: World) -> None:
    jobs = "jobs/migrations/versions"
    (world.repo / jobs).mkdir(parents=True)
    (world.repo / jobs / "0001_a.py").write_text(
        text("0001", None, "UPDATE a SET b = 1")
    )
    world.commit()
    world.publish("qa")
    assert ask(world, world.repo, "me")["revision"] == "1158"
    assert [
        m["next"] for m in migration_map.of_workspace(world.config, world.repo)
    ] == [
        "1159",
        "0002",
    ]
    given = ask(world, world.repo, "me", versions_dir=jobs, chain_reserved=True)
    assert (given["revision"], given["down_revision"]) == ("0002", "0001")
    # The second number of each lies beside that of the other one.
    given = ask(world, world.repo, "me", versions_dir=jobs, chain_reserved=True)
    assert (given["revision"], given["down_revision"]) == ("0003", "0002")


def test_what_was_reserved_before_is_read_along_and_can_be_given_back(
    world: World,
) -> None:
    """Sessions with the harness of before keep it under the folder they work in."""
    (world.base / "other").mkdir()
    world.git("init", "-q", at=world.base / "other")
    row = "(repo, revision, parent_revision, owner_thread, provider, created_at, updated_at)"
    for root, number in ((world.base, "1158"), (world.repo, "1159")):
        with locks.open_db(world.config, root, write=True) as db:
            db.execute(
                f"INSERT INTO migration_slots{row} VALUES('app', ?, '1157', 'old', 'x', 1, 1)",
                (number,),
            )
    assert ask(world, world.repo, "me")["revision"] == "1160"
    for root in (world.repo, world.base, world.branch("one")):
        kept = locks.list_migrations(world.config, root)
        assert [(s["repo"], s["revision"]) for s in kept] == [
            ("app", "1158"),
            ("app", "1159"),
            ("app", "1160"),
        ]
    me, old = (
        radar.Actor(n, "x", True, observed=frozenset({n})) for n in ("me", "old")
    )
    assert not locks.close_migration_slot(world.config, world.base, old, "1160")["ok"]
    for actor, root, number in ((old, world.repo, "1158"), (me, world.base, "1160")):
        closed = locks.close_migration_slot(world.config, root, actor, number)
        assert closed["updated"] == 1
    kept = locks.list_migrations(world.config, world.base)
    assert [s["revision"] for s in kept] == ["1159"]
    # Given back is not free again.
    assert ask(world, world.base, "me", repo_rel="app")["revision"] == "1161"


def test_a_repository_before_its_first_commit(world: World) -> None:
    new = World.__new__(World)
    new.base, new.config, new.clock = world.base, world.config, world.clock
    new.repo = world.base / "new one"
    new.repo.mkdir()
    new.git("init", "-q", "-b", "main")
    new.write("0001_initial", text("0001", None, "CREATE TABLE a (id int)"))
    given = ask(new, new.repo, "me")
    assert (given["revision"], given["down_revision"]) == ("0002", "0001")
    # A folder with a space in its name, that another line does not have.
    new.commit()
    new.publish("main")
    other = new.repo / "services/one app/alembic/versions"
    other.mkdir(parents=True)
    (other / "0007_a.py").write_text(text("0007", None, "UPDATE a SET b = 1"))
    new.commit()
    new.publish("qa")
    maps = migration_map.of_workspace(new.config, new.repo)
    assert {m["folder"]: m["next"] for m in maps} == {
        FOLDER: "0003",
        "services/one app/alembic/versions": "0008",
    }


# --- the reader's second round: five rules -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed",
    [
        "{at}/" + FOLDER,
        "alembic/../" + FOLDER,
        "./alembic//versions/",
        "{link}/" + FOLDER,
        "{tree}/" + FOLDER,
    ],
)
def test_a_folder_has_one_name_however_it_is_typed(world: World, typed: str) -> None:
    """Under another name nobody would find the numbers that are taken, or the one that is given out."""
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    world.add(one, "1159_b", "UPDATE b SET b = 1", parent="1158")
    world.git("init", "-q", str(world.base / "other"))
    (world.base / "link").symlink_to(world.repo)
    folder = typed.format(at=world.repo, link=world.base / "link", tree=one)
    given = [
        ask(world, world.repo, "me", versions_dir=folder),
        ask(world, world.base, "me", repo_rel="app", versions_dir=folder),
        ask(world, world.base, "me", versions_dir=folder),
    ]
    assert [g["revision"] for g in given] == ["1160", "1161", "1162"]
    assert {g["versions_dir"] for g in given} == {FOLDER}
    assert len(world.map()["reserved"]) == 3
    # Whoever stands in a worktree goes on from what is there.
    if typed != "alembic/../" + FOLDER:
        given = ask(world, one, "me", versions_dir=folder)
        assert given["down_revision"] == "1159"


def test_a_folder_behind_a_link_and_one_that_is_not_in_the_repository(
    world: World,
) -> None:
    (world.repo / "db").mkdir()
    (world.repo / "alembic/versions").rename(world.repo / "db/versions")
    (world.repo / "alembic/versions").symlink_to("../db/versions")
    world.commit()
    world.publish("qa")
    assert ask(world, world.repo, "me")["versions_dir"] == "db/versions"
    assert [m["folder"] for m in world.map_all()] == ["db/versions"]
    (world.base / "elsewhere").mkdir()
    other = world.base / "other"
    world.git("init", "-q", str(other))
    (other / FOLDER).mkdir(parents=True)
    for folder in (
        world.base / "elsewhere",
        "../elsewhere",
        "alembic/version",
        ".",
        other / FOLDER,
    ):
        refused = ask(world, world.repo, "me", versions_dir=str(folder))
        assert (
            not refused["ok"] and f"{folder} is no folder in there" in refused["next"]
        )
    # From the folder above the path in full says which repository is meant.
    assert not ask(world, world.base, "me", repo_rel="nothing")["ok"]
    given = ask(world, world.base, "me", versions_dir=str(other / FOLDER))
    assert (given["repo"], given["revision"]) == ("other", "0001")


FIX = "UPDATE first SET flag = true WHERE flag IS NULL"


@pytest.mark.parametrize("settings", [POLICY, "[work]\n"])
@pytest.mark.parametrize("name", ["1160_fix", "9001_again"])
@pytest.mark.parametrize("parent", ["1158", "1159"])
def test_whoever_follows_the_one_on_the_line_does_it_again_on_purpose(
    world: World, settings: str, name: str, parent: str
) -> None:
    (world.repo / ".harness.toml").write_text(settings)
    world.add(world.repo, "1158_fix", FIX)
    world.publish("qa")
    one = world.branch("one")
    world.add(one, "1159_between", "UPDATE b SET a = 1", parent="1158")
    world.add(one, name, FIX, parent=parent)
    assert not world.said()


def test_one_body_alone_proves_nothing(world: World) -> None:
    """A commit or a name has to connect them."""
    one = world.branch("one")
    world.add(one, "9234_other_words", FIX)
    world.add(world.repo, "1158_fix", FIX)
    world.publish("qa")
    said = "9234 other_words (one) and 1158 fix (QA) do the same. If that is meant, keep both"
    assert world.four("one")["plain"] == [said] and not world.said(red=True)
    world.git("mv", f"{FOLDER}/9234_other_words.py", f"{FOLDER}/9234_fix.py", at=one)
    world.commit(one)
    assert world.said() == ["9234 fix on one is on the line as 1158 (QA), take it out"]


def test_a_ring_is_red_and_nobody_can_follow_it(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1", parent="1159")
    world.add(one, "1159_b", "UPDATE b SET b = 1", parent="1158")
    said = "1158 and 1159 on your branch follow each other, so none of them can run"
    assert said in world.four("one")["red"]
    refused = ask(world, one, "me")
    assert not refused["ok"] and "1158 and 1159 follow each other" in refused["next"]
    # Also where something else could be followed.
    world.add(one, "1160_c", "UPDATE c SET b = 1")
    assert "follow each other" in ask(world, one, "me")["next"]
    assert "follow each other" in ask(world, world.repo, "me", base_ref="one")["next"]
    assert not locks.list_migrations(world.config, world.repo)
    # That is the way out, and nobody else is held up.
    assert ask(world, one, "me", base_ref="origin/qa")["down_revision"] == "1157"
    assert ask(world, world.repo, "me")["revision"] == "1162"


def test_one_revision_in_two_files_of_ones_own_folder(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    world.add(one, "1158_b", "UPDATE b SET b = 1")
    assert "1158 is the revision of two files" in ask(world, one, "me")["next"]
    # Also if one of them came from the line, or a third one follows.
    two = world.branch("two")
    world.write("1157_again", text("1157", "1156", "UPDATE c SET b = 1"), two)
    world.write("1159_c", text("1159", "1157", "UPDATE d SET b = 1"), two)
    assert "1157 is the revision of two files" in ask(world, two, "me")["next"]
    refused = ask(world, world.repo, "me", base_ref="one")
    assert "1158 is the revision of two files" in refused["next"]
    refused = ask(world, world.repo, "me", base_ref="nowhere")
    assert "nowhere cannot be read" in refused["next"]
    assert ask(world, one, "me", base_ref="origin/qa")["revision"] == "1160"


def test_what_nobody_can_read_can_have_any_number(world: World) -> None:
    one = world.branch("one")
    file = world.write("1156_pending", text("1158", "1157", FIX), one)
    file.chmod(0)
    refused = ask(world, world.repo, "me")
    said = "nobody can read 1156_pending.py in the folder of one: open, repair or remove it"
    assert not refused["ok"] and refused["next"] == f"not clear, {said}"
    assert "1156_pending.py in the folder of one" in world.map()["unread"]
    file.chmod(0o600)
    assert ask(world, world.repo, "me")["revision"] == "1159"
    # The folder around it cannot be entered.
    (one / "alembic").chmod(0)
    try:
        assert "the folder of one" in ask(world, world.repo, "me")["next"]
        assert "the folder of one" in world.map()["unread"]
    finally:
        (one / "alembic").chmod(0o700)
    # A number that is computed, and one that is said twice in the middle of a merge.
    body = text("1160", "1157")
    for bad in (
        body.replace('"1160"', '"11" + "60"'),
        f"<<<<<<<\n{body}=======\n{body.replace('1160', '1161')}",
    ):
        file = world.write("1159_draft", bad, one)
        assert "1159_draft.py, it" in ask(world, world.repo, "me")["next"]
    # An empty file is no riddle, and what cannot be parsed can still say it.
    world.write("empty", "", one)
    world.write("1159_draft", "<<<<<<<\n" + body, one)
    assert ask(world, world.repo, "me")["revision"] == "1161"


def test_a_turn_says_the_number_that_next_gives_in_a_new_folder(
    world: World, begun: list[Path]
) -> None:
    """Nothing in it is on the line yet."""
    folder = "migrations/versions"
    one = world.branch("one")
    (one / folder).mkdir(parents=True)
    for number, parent in (("0001", None), ("0002", "0001")):
        (one / folder / f"{number}_a.py").write_text(
            text(number, parent, f"UPDATE t{number} SET a = 1")
        )
    world.commit(one)
    for number in ("0003", "0004"):
        shown = {m["folder"]: m["next"] for m in world.map_all()}[folder]
        assert shown == number and f"next free {number}" in "\n".join(
            turn(world, one, number)
        )
        assert ask(world, one, "me", versions_dir=folder)["revision"] == number
        assert f"next free 000{int(number) + 1}" in "\n".join(
            turn(world, one, "x" + number)
        )


def test_nobody_closes_what_another_one_has_reserved_meanwhile(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = locks.list_migrations

    def slowly(*args: Any, **named: Any) -> Any:
        found = real(*args, **named)
        monkeypatch.setattr(locks, "list_migrations", real)
        assert ask(world, world.repo, "bob")["revision"] == "1158"
        return found

    monkeypatch.setattr(locks, "list_migrations", slowly)
    alice = radar.Actor("alice", "codex", True, observed=frozenset({"alice"}))
    closed = locks.close_migration_slot(world.config, world.repo, alice, "1158")
    assert closed["updated"] == 0
    assert [s["revision"] for s in real(world.config, world.repo)] == ["1158"]


def test_a_ledger_that_somebody_holds_is_said_in_words(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ask(world, world.repo, "me")["ok"]
    real = files.open_sqlite

    def briefly(*args: Any, **named: Any) -> Any:
        return real(*args, **named | {"timeout": 0.1})

    monkeypatch.setattr(files, "open_sqlite", briefly)
    with locks.open_db(world.config, world.repo, write=True) as db:
        db.execute("PRAGMA busy_timeout=0")
        refused = ask(world, world.repo, "me")
    assert not refused["ok"] and "database is locked" in refused["next"]


def test_a_ledger_that_is_just_being_made_holds_nothing(world: World) -> None:
    # Whoever makes it has the file a moment before the tables.
    ledger = locks.db_path(world.config, world.repo)
    ledger.parent.mkdir(parents=True, mode=0o700)
    ledger.touch(mode=0o600)
    assert not world.map()["unsure"]
    assert ask(world, world.repo, "me")["revision"] == "1158"


# --- the reader's third round: a copy is one only with all that it follows ---------------------------------------------

REFRESH = "REFRESH MATERIALIZED VIEW stats"
BOTH = "9002 refresh (b) and {} refresh (QA) do the same. If that is meant, keep both"


def chain(world: World, at: Path, *all_: tuple[str, str], parent: str = "1157") -> None:
    """Migrations that follow each other. One without SQL of its own refreshes what is before it."""
    for name, sql in all_:
        world.add(at, name, sql or REFRESH, parent=parent)
        parent = name.partition("_")[0]


def column(name: str) -> str:
    return f"ALTER TABLE source ADD COLUMN {name} int"


@pytest.mark.parametrize(
    "line",
    [
        [("1158_change_a", column("a")), ("1159_refresh", "")],
        # All that it follows is there, and comes too late for this one.
        [("1158_refresh", ""), ("1159_change_b", column("b"))],
        # The line has something else under that name.
        [("1158_change_b", column("c")), ("1159_refresh", "")],
    ],
)
def test_the_line_has_only_taken_it_together_with_what_it_follows(
    world: World, line: list[tuple[str, str]]
) -> None:
    """Whoever took this one out would have a column that nothing refreshes."""
    b = world.branch("b")
    chain(world, b, ("9001_change_b", column("b")), ("9002_refresh", ""))
    chain(world, world.repo, *line)
    world.publish("qa")
    number = next(name[:4] for name, sql in line if not sql)
    assert BOTH.format(number) in world.four("b")["plain"]
    assert not [w for w in world.said() if w[:4] == "9002" and "take it out" in w]


def test_what_the_line_has_taken_in_one_after_the_other_is_a_copy(
    world: World,
) -> None:
    """Also between others, on two branches, and where the next one follows it by its old number."""
    b = world.branch("b")
    chain(world, b, ("9001_change_b", column("b")), ("9002_refresh", ""))
    world.git("branch", "same", "b")
    chain(
        world,
        world.repo,
        ("1158_other", column("x")),
        ("1159_change_b", column("b")),
        ("1160_other_too", column("y")),
        ("1161_refresh", ""),
    )
    world.publish("qa")
    out = [
        "9001 change_b on b, same is on the line as 1159 (QA), take it out",
        "9002 refresh on b, same is on the line as 1161 (QA), take it out",
    ]
    assert world.said() == out
    # What is taken out is no longer in the way, and the other branch still hears both.
    (b / FOLDER / "9001_change_b.py").unlink()
    world.commit(b)
    assert (
        "9002 refresh on your branch is on the line as 1161 (QA), take it out"
        in (world.four("b")["red"])
    )
    assert len(world.four("same")["red"]) == 2


def test_the_line_has_changed_the_one_in_the_middle(world: World) -> None:
    b = world.branch("b")
    mine = ("9001_a", column("a")), ("9002_b", column("b")), ("9003_refresh", "")
    chain(world, b, *mine)
    chain(
        world,
        world.repo,
        ("1158_a", column("a")),
        ("1159_b", "ALTER TABLE source ADD COLUMN b text"),
        ("1160_refresh", ""),
    )
    world.publish("qa")
    red = world.four("b")["red"]
    assert "9001 a on your branch is on the line as 1158 (QA), take it out" in red
    assert any(said.startswith("b is the name of 9002 (b)") for said in red)
    assert not any("9003" in said for said in red)
    soft = "9003 refresh (b) and 1160 refresh (QA) do the same. If that is meant, keep both"
    assert world.four("b")["plain"] == [soft]
    # Once that is settled, the last one is a copy as well.
    chain(world, b, ("9002_b", "ALTER TABLE source ADD COLUMN b text"), parent="9001")
    assert len([s for s in world.four("b")["red"] if s.endswith("take it out")]) == 3


def test_what_it_follows_is_only_on_another_branch(world: World) -> None:
    chain(world, world.branch("a"), ("9001_change_a", column("a")))
    chain(world, world.branch("b"), ("9002_refresh", ""), parent="9001")
    chain(world, world.repo, ("1158_x", column("x")), ("1159_refresh", ""))
    world.publish("qa")
    assert world.said() == [BOTH.format("1159")]


def test_a_commit_proves_it_also_where_the_first_one_was_left_out(world: World) -> None:
    one = world.branch("one")
    chain(world, one, ("9001_a", column("a")), ("9234_index", REFRESH))
    joined = world.branch("joined")
    world.git("cherry-pick", "one", at=joined)
    world.git("mv", f"{FOLDER}/9234_index.py", f"{FOLDER}/1158_index.py", at=joined)
    world.add(joined, "1158_index", REFRESH + " WITH DATA")
    world.publish("qa", "joined")
    assert (
        "9234 index on your branch is on the line as 1158 (QA), take it out"
        in (world.four("one")["red"])
    )


def test_two_branches_refresh_each_after_its_own_change(world: World) -> None:
    """These are two, although both have a real number."""
    for name, first in (("b", 1158), ("c", 1160)):
        chain(
            world,
            world.branch(name),
            (f"{first}_change_{name}", column(name)),
            (f"{first + 1}_refresh", ""),
        )
    same = (
        "1159 refresh (b) and 1161 refresh (c) do the same. If that is meant, keep both"
    )
    assert same in world.said(red=False) and not world.said(red=True)
    # With the same before it, it is one.
    chain(
        world,
        world.branch("d"),
        ("1162_change_b", column("b")),
        ("1163_refresh", ""),
    )
    red = "refresh is there under several numbers: 1159 (b), 1163 (d)"
    assert red in world.said(red=True)


def lost(mine: list[tuple[str, str]], left: list[tuple[str, str]]) -> list[str]:
    """What a branch had made sure of and nothing does any more: its columns, and a refresh after each of them."""
    gone: list[str] = []
    own, now = [sql for _, sql in mine], [sql for _, sql in left]
    for at, sql in enumerate(own):
        after = now[now.index(sql) :] if sql in now else []
        if sql and (not after or ("" in own[at:] and "" not in after)):
            gone.append(sql)
    return gone


@pytest.mark.parametrize("seed", range(3))
def test_whoever_takes_out_what_is_red_loses_nothing(world: World, seed: int) -> None:
    """It does not know the rule. It does what the red sentence says, puts the rest behind the line, and looks."""
    some = random.Random(seed)
    pool = [(f"change_{name}", column(name)) for name in "abc"]
    pool += [("change_c", column("d")), ("refresh_too", ""), *[("refresh", "")] * 3]
    line = some.sample(pool, 5)
    chain(
        world,
        world.repo,
        *((f"{1158 + n}_{m}", sql) for n, (m, sql) in enumerate(line)),
    )
    world.publish("qa")
    branches: dict[str, list[tuple[str, str]]] = {}
    for number in range(8):
        # A part of what the line has, in some order, with something else in between.
        mine = some.sample(line, some.randint(1, 3)) + some.sample(pool, 1)
        some.shuffle(mine)
        mine += [("refresh", "")] * some.randint(0, 1)
        at = world.branch(f"b{number}", "origin/main")
        names = (
            (f"{9001 + 10 * number + n}_{m}", sql) for n, (m, sql) in enumerate(mine)
        )
        chain(world, at, *names, parent="1156")
        branches[at.name] = mine
    out = [w for w in world.map()["warnings"] if w["kind"] == "out"]
    assert out
    for number, (name, mine) in enumerate(branches.items()):
        gone = {
            int(w["number"]) - 9001 - 10 * number for w in out if name in w["places"]
        }
        left = line + [one for n, one in enumerate(mine) if n not in gone]
        assert not lost(mine, left), (name, mine, line, gone)


@pytest.mark.parametrize("settings", [POLICY, "[work]\n"])
def test_an_older_reservation_counts_where_its_parent_is(
    world: World, settings: str
) -> None:
    (world.repo / ".harness.toml").write_text(settings)
    jobs = "jobs/migrations/versions"
    (world.repo / jobs).mkdir(parents=True)
    (world.repo / jobs / "0001_a.py").write_text(text("0001", None, "UPDATE a SET b=1"))
    world.commit()
    world.publish("qa")
    row = "(repo, revision, parent_revision, owner_thread, provider, created_at, updated_at)"
    # The third one follows nothing that anybody knows. The folder above has one of them.
    old = (("1158", "1157"), ("1159", "1158"), ("0002", "0000"))
    for root, all_ in ((world.repo, old[:2]), (world.base, old[2:])):
        with locks.open_db(world.config, root, write=True) as db:
            db.executemany(
                f"INSERT INTO migration_slots{row} VALUES('app', ?, ?, 'old', 'x', 1, 1)",
                all_,
            )
    shown = {m["folder"]: (m["next"], len(m["reserved"])) for m in world.map_all()}
    assert shown == {FOLDER: ("1160", 2), jobs: ("0002", 0)}
    # It is not given once more either.
    given = ask(world, world.repo, "me", versions_dir=jobs, chain_reserved=True)
    assert (given["revision"], given["down_revision"]) == ("0003", "0001")
    given = ask(world, world.repo, "me", chain_reserved=True)
    assert (given["revision"], given["down_revision"]) == ("1160", "1159")
    actor = radar.Actor("old", "x", True, observed=frozenset({"old"}))
    assert locks.close_migration_slot(world.config, world.repo, actor, "1158")["ok"]
    assert {m["folder"]: m["next"] for m in world.map_all()} == {
        FOLDER: "1161",
        jobs: "0004",
    }


def test_a_folder_that_holds_no_migrations_gets_no_number(world: World) -> None:
    refused = ask(world, world.repo, "me", versions_dir="alembic")
    assert (
        refused["next"] == f"alembic is no folder of migrations. Known here: {FOLDER}"
    )
    docs = world.repo / "docs"
    docs.mkdir()
    (docs / "conf.py").write_text("x = 1\n")
    assert (
        "docs is no folder of migr"
        in ask(world, world.repo, "me", versions_dir="docs")["next"]
    )
    assert not locks.list_migrations(world.config, world.repo)
    # A new one is empty, or has what every package has.
    (docs / "conf.py").rename(docs / "__init__.py")
    assert ask(world, world.repo, "me", versions_dir="docs")["revision"] == "0001"


def test_one_that_cannot_be_parsed_is_the_reason_and_not_the_ends(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_ok", "UPDATE first SET a = 1")
    bad = text("1159", "1158", "UPDATE first SET a = 2")
    world.write("1159_bad", bad.replace("def up", "<<<<<<< HEAD\ndef up"), one)
    said = "1159_bad.py, it cannot be parsed"
    refused = ask(world, one, "me")["next"]
    assert said in refused and "ends" not in refused
    red = world.four("one")["red"]
    assert any(said in line for line in red) and not any("ends" in r for r in red)
    assert ask(world, one, "me", base_ref="one")["down_revision"] == "1158"
    # It holds up nobody else.
    assert ask(world, world.repo, "me")["revision"] == "1161"


# --- numbers that a person has given out ------------------------------------------------------------------------------


def give(world: World, who: str, *lines: str, **more: Any) -> dict[str, Any]:
    actor = radar.Actor(who, "codex", True, observed=frozenset({who}))
    return locks.give_migrations(world.config, world.repo, actor, lines, **more)


def give_back(world: World, who: str, number: str) -> dict[str, Any]:
    actor = radar.Actor(who, "codex", True, observed=frozenset({who}))
    return locks.close_migration_slot(world.config, world.repo, actor, number)


def listed(world: World) -> list[str]:
    """What the list of reservations says, for everybody."""
    text_ = migration_view.render(world.map(), "", [], whole=True)
    _, _, after = text_.partition("\nReserved (")
    return [line.strip() for line in after.splitlines()[1:] if line[:2] == "  "]


def works_on(world: World, ticket: str, thread: str, at: Path) -> None:
    scope = {"app": [{"checkout": str(at), "branch": at.name, "commit": ""}]}
    with work.open_db(world.config, world.repo, write=True) as db:
        db.execute(
            "INSERT INTO work_items(id, title, thread_id, scope_json, created_at, updated_at) VALUES(?, 'x', ?, ?, 1, 1)",
            (ticket, thread, json.dumps(scope)),
        )


def test_a_given_number_is_taken_from_then_on(world: World, begun: list[Path]) -> None:
    one = world.branch("one")
    world.map()
    assert "next free 1158" in turn(world, one)[0]
    page = (
        "",
        "1187-1189 = SHOP-775",
        "  1242 = 438's author columns ",
        "1244: checked price, 990/1015",
    )
    given = give(world, "lead", *page)
    assert given["ok"] and given["next"] == "1245"
    assert [*given["given"]] == "1187 1188 1189 1242 1244".split()
    # At once in every turn, and the gaps stay gaps.
    assert "next free 1245" in turn(world, one)[0]
    assert world.map()["next"] == "1245"
    assert listed(world)[-2:] == [
        "1242 · not on a branch yet · 438's author columns, given by lead",
        "1244 · not on a branch yet · checked price, 990/1015, given by lead",
    ]
    assert ask(world, one, "me", slug="own")["revision"] == "1245"
    # The other way round, whoever has the page finds in the same list what `next` gave.
    assert listed(world)[-1] == "1245 own · not on a branch yet · me"
    # The same page once more changes nothing.
    before = locks.list_migrations(world.config, world.repo, include_closed=True)
    assert give(world, "lead", *page)["ok"]
    after = locks.list_migrations(world.config, world.repo, include_closed=True)
    assert after == before


def test_all_or_nothing_and_it_says_who_has_the_others(world: World) -> None:
    one, gone = world.branch("one"), world.branch("gone")
    works_on(world, "SHOP-1", "mcp:launch:one", one)
    world.add(one, "1158_bills", "UPDATE a SET b = 1")
    assert ask(world, world.repo, "me")["revision"] == "1159"
    assert give(world, "lead", "1160 = SHOP-7", by="the owner")["ok"]
    world.add(gone, "1161_x", "UPDATE x SET b = 1")
    world.map()
    world.git("worktree", "remove", "--force", str(gone))
    world.git("branch", "-D", "gone")
    page = "1157-1163 = SHOP-9"
    before = locks.list_migrations(world.config, world.repo)
    refused = give(world, "lead", page)
    whose = [
        "1158 bills is on one, of SHOP-1",
        "1159 belongs to me",
        "1160 belongs to SHOP-7, given by the owner",
        "1161 was here before or is on another machine",
    ]
    assert not refused["ok"] and refused["why"].startswith("others have some")
    assert [*refused["left"].values()] == whose
    assert not refused["given"] and not refused["done"]
    assert locks.list_migrations(world.config, world.repo) == before
    assert world.map()["next"] == "1162"
    given = give(world, "lead", page, rest=True)
    assert given["ok"] and [*given["left"].values()] == whose
    assert given["done"] == {"1157": "1157 third is on QA"}
    assert given["next"] == world.map()["next"] == "1164"
    assert [line[:4] for line in listed(world)] == "1159 1160 1162 1163".split()


def test_a_number_that_has_its_file_already_is_simply_done(world: World) -> None:
    """On the first day most numbers of a page have one, and its words can be anything."""
    one, two = world.branch("one"), world.branch("two")
    works_on(world, "SHOP-776", "mcp:launch:one", one)
    world.add(one, "1158_bills", "UPDATE a SET b = 1")
    world.add(two, "1159_rows", "UPDATE b SET b = 1")
    page = "1158 = SHOP-776 part 2", "1159 = its index", "1160 = later"
    given = give(world, "lead", *page)
    done = ["1158 bills is on one, of SHOP-776", "1159 rows is on two"]
    assert given["ok"] and [*given["done"].values()] == done and not given["left"]
    said = "1158 · is 1158 (one) · SHOP-776 part 2, given by lead"
    assert listed(world)[0] == said and not world.said()


def test_it_is_settled_once_the_file_is_there(world: World) -> None:
    one = world.branch("one")
    give(world, "lead", "1158-1160 = me")
    mine = [f"{n} (given by lead)" for n in ("1158", "1159", "1160")]
    assert world.four("one", ["me"])["reserved"] == mine
    world.write("1158_a", text("1158", "1157", "UPDATE a SET b = 1"), one)
    assert world.four("one", ["me"])["reserved"] == mine[1:]
    assert listed(world)[0] == "1158 · is 1158 (one) · me, given by lead"
    # On the line there is nothing left to say, and nobody has to close it.
    world.commit(one)
    world.publish("qa", "one")
    assert [line[:4] for line in listed(world)] == ["1159", "1160"]
    slots = locks.list_migrations(world.config, world.repo, include_closed=True)
    assert [s["status"] for s in slots] == ["landed", "reserved", "reserved"]
    assert give(world, "lead", "1158 = me")["ok"] and len(listed(world)) == 2
    assert ask(world, one, "me")["revision"] == "1161"


@pytest.mark.parametrize("whom", ["SHOP-438", "mcp:launch:two"])
def test_a_file_of_somebody_else_under_a_given_number_is_red(
    world: World, whom: str
) -> None:
    """That is the clash which this is for. Three hear it: whoever gave it, whoever it is for, and whoever took it."""
    one, two = world.branch("one"), world.branch("two")
    works_on(world, "SHOP-776", "mcp:launch:one", one)
    works_on(world, "SHOP-438", "mcp:launch:two", two)
    give(world, "lead", f"1158 = {whom}")
    world.add(one, "1158_rows", "UPDATE a SET b = 1")
    but = f", but 1158 belongs to {whom}, given by lead"
    for _ in range(2):
        for place, who, at in (
            ("one", "mcp:launch:one", "your branch"),
            ("two", "mcp:launch:two", "one, of SHOP-776"),
            ("main", "lead", "one, of SHOP-776"),
        ):
            assert world.four(place, [who])["red"] == [f"1158 rows is on {at}{but}"]
        assert not world.four("main", ["nobody"])["red"]
        # It is not settled by that.
        reserved = world.four("two", ["mcp:launch:two"])["reserved"]
        assert reserved == ["1158 (given by lead)"]
        # The same page once more does not make it good.
        give(world, "lead", f"1158 = {whom}")
    # Neither a closed ticket nor landing makes it good.
    with work.open_db(world.config, world.repo, write=True) as db:
        db.execute("UPDATE work_items SET status = 'done' WHERE id = 'SHOP-776'")
    at = f"1158 rows is on one{but}"
    assert world.four("main", ["lead"])["red"] == [at]
    world.publish("qa", "one")
    for _ in range(2):
        for who in ("mcp:launch:two", "lead"):
            place = "two" if who != "lead" else "main"
            assert world.four(place, [who])["red"] == [f"1158 rows is on QA{but}"]
        assert listed(world) == [f"1158 · not on a branch yet · {whom}, given by lead"]
    assert give_back(world, "lead", "1158")["updated"] == 1
    assert not world.said() and not listed(world)


def test_whoever_has_given_numbers_hears_what_next_gave(
    world: World, begun: list[Path]
) -> None:
    one = world.branch("one")
    ask(world, one, "early", now=int(time.time()) - 60)
    give(world, "lead", "1190 = SHOP-7")
    world.map()
    assert len(turn(world, world.repo, "lead")) == 1
    assert ask(world, one, "me", slug="late")["revision"] == "1191"
    world.map()
    heard = turn(world, world.repo, "lead")
    assert heard[1] == "Also: 1191 went to me by `next` meanwhile"
    # Once, and it is no news for anybody else.
    assert len(turn(world, world.repo, "lead")) == 1
    assert "1191" not in "".join(turn(world, one, "nobody"))
    # What the lead takes for itself is no news either.
    assert ask(world, world.repo, "lead")["revision"] == "1192"
    assert not [t for t in world.four("main", ["lead"])["plain"] if "1192" in t]


def test_the_branch_of_a_ticket_reads_its_number(
    world: World, begun: list[Path]
) -> None:
    one = world.branch("one")
    works_on(world, "SHOP-438", "somebody", one)
    give(world, "lead", "1190 = SHOP-438")
    world.map()
    said = "Migrations: reserved for you 1190 (given by lead) · next free 1191"
    assert turn(world, one, "another") == [said]


def test_a_page_for_another_folder(world: World) -> None:
    """In one repository a number can be reserved only once, also for the same one."""
    jobs = "jobs/migrations/versions"
    (world.repo / jobs).mkdir(parents=True)
    (world.repo / jobs / "0001_a.py").write_text(text("0001", None, "UPDATE a SET b=1"))
    world.commit()
    world.publish("qa")
    assert give(world, "lead", "2-3 = me", versions_dir=jobs)["next"] == "0004"
    assert {m["folder"]: m["next"] for m in world.map_all()} == {
        FOLDER: "1158",
        jobs: "0004",
    }
    again = give(world, "lead", "0003 = me", "1158 = me", rest=True)
    assert again["left"] == {"0003": "0003 belongs to me, given by lead"}
    assert [*again["given"]] == ["1158"]


def test_who_can_give_a_given_number_back(world: World) -> None:
    give(world, "lead", "1190-1192 = me")
    assert not give_back(world, "other", "1190")["ok"]
    assert give_back(world, "lead", "1190")["updated"] == 1
    assert give_back(world, "me", "1191")["updated"] == 1
    # When whoever gave them has finished, they are still given.
    locks.release_thread_resources_batch(world.config, world.repo, "lead")
    assert [line[:4] for line in listed(world)] == ["1192"]
    # Nobody else gets it, and whoever had it can have it again.
    assert world.map()["next"] == "1193"
    belongs = {"1190": "1190 belongs to me, given by lead"}
    assert give(world, "lead", "1190 = you")["left"] == belongs
    assert give(world, "lead", "1190 = me")["ok"]
    # The list goes by time, and this one has been given a moment later.
    assert sorted(line[:4] for line in listed(world)) == ["1190", "1192"]


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("1190", "'1190' is not like `1242 = WHOM` or `1240-1242 = WHOM`"),
        ("next = me", "'next = me' is not like `1242 = WHOM`"),
        ("1192-1190 = me", "'1192-1190 = me' is not like"),
        # Several in one line, as a person writes them. Nobody would notice that only the first one is taken.
        ("1191 = 776 part 2, 1192 = 919 (F)", "is not like"),
        ("1191 and 1192 = me", "is not like"),
        ("1191 1192", "is not like"),
        ("1191, 1192 = me", "is not like"),
        ("1189-1191 = you", "1190 is there for me and for you"),
        # A number is never free again, so one digit too many would stay for good.
        ("12420 = me", "'12420 = me' goes too far beyond 1157"),
        ("1191-99999999 = me", "goes too far"),
    ],
)
def test_what_makes_no_sense_gives_nothing(world: World, line: str, why: str) -> None:
    # Also `rest` leaves out only what somebody has.
    refused = give(world, "lead", "1190 = me", line, rest=True)
    assert not refused["ok"] and why in refused["why"] and not refused["given"]
    assert not locks.list_migrations(world.config, world.repo)
    assert world.map()["next"] == "1158"


@pytest.mark.parametrize(
    "damage", ["branch", "commit", "checkout", "folder", "file", "line"]
)
def test_a_person_gives_no_number_where_next_gives_none(
    world: World, damage: str
) -> None:
    """What nobody can read can have the very number. The same reason stands there, and the same way out."""
    at = world.branch("team/shy")
    if damage == "checkout":
        world.git("checkout", "-q", "--detach", at=at)
    world.add(at, "1158_shy", "UPDATE a SET b = 1")
    store = world.repo / ".git"
    file = {
        "checkout": store / "worktrees/shy/HEAD",
        "folder": store / "refs/heads/team",
        "file": at / FOLDER / "1158_shy.py",
        "line": world.repo / ".harness.toml",
    }.get(damage, store / "refs/heads/team/shy")
    if damage == "file":
        world.write("1159_open", text("1159", "1158"), at)
        file = file.with_name("1159_open.py")
    elif damage != "line":
        shutil.rmtree(at)
    mode, was = file.stat().st_mode, b"" if file.is_dir() else file.read_bytes()
    if damage in ("folder", "file"):
        file.chmod(0)
    else:
        file.write_bytes(
            {"commit": b"1" * 40 + b"\n", "line": was.replace(b"main", b"mian")}.get(
                damage, b""
            )
        )
    why = ask(world, world.repo, "me")["next"]
    assert why.startswith("not clear")
    # Neither `rest` nor a number that nobody has seen changes that.
    for line, more in (("1158 = me", {}), ("1170 = me", {}), ("1158 = me", REST)):
        refused = give(world, "lead", line, **more)
        assert not refused["ok"] and refused["why"] == why, refused
        assert not refused["given"] and not refused["done"]
    file.chmod(mode)
    assert not locks.list_migrations(world.config, world.repo)
    if was:
        file.write_bytes(was)
    given = give(world, "lead", "1158 = me", "1170 = me", rest=True)
    assert given["ok"] and given["given"] == {"1170": "me"}
    # Of a checkout whose folder is gone nobody knows whose it is.
    has = "left" if damage == "checkout" else "done"
    assert [*given[has]] == ["1158"]


def test_a_page_goes_in_before_there_are_settings(world: World) -> None:
    """Until then a placeholder looks like the highest number. One digit too many is refused all the same."""
    (world.repo / ".harness.toml").unlink()
    world.add(world.branch("one"), "9776_later", "UPDATE a SET b = 1")
    unclear = "not clear, 1158 or 9777, set `[migrations]`"
    assert ask(world, world.repo, "me")["next"] == unclear
    assert not give(world, "lead", "12420 = me")["ok"]
    given = give(world, "lead", "1158-1233 = up to E", "1244 = checked price")
    assert given["ok"] and given["next"] == unclear.replace("1158", "1245")
    (world.repo / ".harness.toml").write_text(POLICY)
    assert ask(world, world.repo, "me")["revision"] == "1245"


def test_what_is_on_the_line_already_is_not_written_down(world: World) -> None:
    """On a branch it is: then the list says where it is."""
    world.add(world.branch("one"), "1158_bills", "UPDATE a SET b = 1")
    given = give(world, "lead", "1157-1159 = me")
    assert [*given["done"]] == ["1157", "1158"] and [*given["given"]] == ["1159"]
    slots = locks.list_migrations(world.config, world.repo, include_closed=True)
    assert [s["revision"] for s in slots] == ["1158", "1159"]


def test_given_again_after_a_release_it_is_a_new_one(world: World) -> None:
    give(world, "first", "1190 = me")
    with locks.open_db(world.config, world.repo, write=True) as db:
        db.execute("UPDATE migration_slots SET created_at = 1, updated_at = 1")
    assert give_back(world, "first", "1190")["updated"] == 1
    assert give(world, "second", "1190 = me")["ok"]
    (slot,) = locks.list_migrations(world.config, world.repo)
    assert slot["given_by"] == "second" and slot["folder"] == FOLDER
    assert min(slot["created_at"], slot["updated_at"]) > 1


def test_names_from_outside_cannot_write_into_a_turn(world: World) -> None:
    """They stand in the text that every agent reads."""
    given = give(world, "lead", "1190 = me\x1b[31m\tnow\x07", by="a\nRED: b\x9b")
    assert given["given"] == {"1190": "me [31m now"}
    (slot,) = locks.list_migrations(world.config, world.repo)
    assert (slot["owner_thread"], slot["given_by"]) == ("me [31m now", "a RED: b")


def test_a_placeholder_is_never_given(world: World) -> None:
    world.add(world.repo, "8999_far", "UPDATE a SET b = 1")
    world.publish("qa")
    refused = give(world, "lead", "8998-9001 = me", rest=True)
    assert refused["why"] == "9000 is a placeholder" and not refused["given"]
    # What was left out belongs to somebody, so the next number goes on after it all the same.
    assert ask(world, world.repo, "me")["revision"] == "10000"
    given = give(world, "lead", "10000-10001 = you", rest=True)
    assert [*given["left"]] == ["10000"] and given["next"] == "10002"


def test_a_number_whose_file_nobody_saw_on_a_branch(
    world: World, begun: list[Path]
) -> None:
    """The branch lies on another machine. Its file is seen only when it has landed."""
    a = world
    give(a, "lead", "1158-1159 = SHOP-438")
    a.map()
    a.add(a.repo, "1158_rows", "UPDATE a SET b = 1")
    a.publish("qa")
    said = "1158 rows is on QA, nobody saw whose it is, and 1158 was for SHOP-438, given by lead"
    a.map()
    assert a.four("main", ["lead"])["plain"] == [said] and not a.said(red=True)
    a.map()
    heard = turn(a, a.repo, "lead")
    assert heard[1] == f"Also: {said}" and len(turn(a, a.repo, "lead")) == 1
    assert not a.four("main", ["nobody"])["plain"]
    assert [s["revision"] for s in a.map()["reserved"]] == ["1159"]
    with locks.open_db(a.config, a.repo, write=True) as db:
        db.execute("UPDATE migration_slots SET updated_at = 1 WHERE revision = '1158'")
    a.map()
    assert not a.said()


def test_a_file_that_was_seen_on_a_branch_lands_without_a_word(world: World) -> None:
    a = world
    give(a, "lead", "1158 = SHOP-438")
    one = a.branch("one")
    a.add(one, "1158_rows", "UPDATE a SET b = 1")
    a.map()
    a.publish("qa", "one")
    assert not a.said() and not a.map()["reserved"]


def test_far_above_is_twice_as_high_and_a_thousand_on_top(world: World) -> None:
    """Whatever the numbers of a project are. If the line reaches such a number, it counts again."""
    one, two = world.branch("one"), world.branch("two")
    world.add(two, "3314_far", "UPDATE b SET b = 1")
    assert [w["number"] for w in world.map()["warnings"]] == ["3314"]
    assert world.map()["next"] == "1158"
    # With one between them it is not far above the next lower one, and whoever does as it says is never told off.
    world.add(one, f"{1157 * 2 + 999}_near", "UPDATE a SET b = 1")
    assert not world.said() and world.map()["next"] == "3315"
    number = ask(world, one, "me")["revision"]
    world.add(one, f"{number}_mine", "UPDATE d SET b = 1", parent="3313")
    assert number == "3315" and not world.said(red=True)
    world.add(two, "20261224_a_day", "UPDATE c SET b = 1", parent="3314")
    assert world.said(red=True)[0].startswith("20261224 a_day is far above")
    assert world.map()["next"] == "3316"
    # Where all numbers are dates, the line is as high as they are.
    world.publish("qa", "two")
    world.add(world.branch("three"), "20270105_next_year", "UPDATE e SET b = 1")
    assert not [w for w in world.map()["warnings"] if w["kind"] == "far"]
    assert world.map()["next"] == "20270106"


def test_the_number_itself_is_given_to_nobody_either(world: World) -> None:
    give(world, "lead", "3313 = me")
    world.add(world.branch("far"), "3314_far", "UPDATE b SET b = 1")
    assert ask(world, world.repo, "me")["revision"] == "3315"


def test_the_first_numbers_of_a_folder(world: World) -> None:
    """Whatever counts as a placeholder there."""
    zero = POLICY.replace('"9"', '"0"').replace("[4, 6]", "[1, 6]")
    (world.repo / ".harness.toml").write_text(zero)
    (world.repo / "migrations/versions").mkdir(parents=True)
    page = {"versions_dir": "migrations/versions"}
    refused = give(world, "lead", "12420 = me", **page)
    assert refused["why"] == "'12420 = me' goes too far beyond 0"
    assert give(world, "lead", "1-3 = me", **page)["why"] == "0001 is a placeholder"


def test_nobody_gets_a_number_that_is_being_given(world: World) -> None:
    """Two give the same ones and four take one, all at the same moment."""
    # The list is there. While several make it for the first time, one of them can hear that it is busy.
    world.map()

    def one_of_them(n: int) -> list[str]:
        if n < 2:
            return [*give(world, f"lead{n}", f"1158-1167 = for {n}")["given"]]
        return [ask(world, world.repo, f"w{n}")["revision"]]

    with ThreadPoolExecutor(6) as pool:
        got = [number for all_ in pool.map(one_of_them, range(6)) for number in all_]
    assert len(got) == len({*got}) and len(got) in (4, 14)


def test_a_thousand_numbers_cost_as_much_as_one(
    world: World, monkeypatch: pytest.MonkeyPatch, begun: list[Path]
) -> None:
    one = world.branch("one")
    asked: list[str] = []
    real = files.open_sqlite

    def noted(*args: Any, **named: Any) -> Any:
        db = real(*args, **named)
        db.set_trace_callback(asked.append)
        return db

    def cost(call: Any) -> int:
        asked.clear()
        monkeypatch.setattr(files, "open_sqlite", noted)
        call()
        monkeypatch.setattr(files, "open_sqlite", real)
        return len(asked)

    def size() -> int:
        """What is kept for the turns, one part for each checkout."""
        kept = migration_view.store(world.config.state, world.repo / ".git")
        with migration_view.opened(kept) as db:
            assert db
            parts = "SELECT sum(length(said)) FROM kept WHERE name GLOB 'at:*'"
            return db.execute(parts).fetchone()[0]

    give(world, "lead", "1189 = you")
    few = cost(lambda: give(world, "lead", "1190 = me")), cost(world.map), size()
    many = cost(lambda: give(world, "lead", "1201-2200 = me")), cost(world.map), size()
    # The numbers are in none of the parts, but once beside them.
    assert few[:2] == many[:2] and many[2] < few[2] + 200
    line = turn(world, one)[0]
    assert "reserved for you 1190 (given by lead), 1201 (given by lead)" in line
    assert " more · next free 2201" in line and len(line) < 400
    # A thousand that are done cost no more either.
    slots = locks.list_migrations(world.config, world.repo)
    assert len(slots) == 1002 and give(world, "lead", "1201-2200 = me")["ok"]


def test_a_map_from_before_the_update_is_read_again(
    world: World, begun: list[Path]
) -> None:
    """It has the reservations in each part, and does not say who gave them."""
    one = world.branch("one")
    ask(world, one, "me")
    world.map()
    kept = migration_view.store(world.config.state, world.repo / ".git")
    with migration_view.writing(world.config.state, kept) as db:
        db.execute("DELETE FROM kept WHERE name = 'reserved'")
    assert turn(world, one) == [] and begun == [one]
    world.map()
    assert "reserved for you 1158 · next free 1159" in turn(world, one)[0]


def test_a_list_from_before_gets_the_new_column(world: World) -> None:
    assert ask(world, world.repo, "me")["ok"]
    with locks.open_db(world.config, world.repo, write=True) as db:
        db.execute("ALTER TABLE migration_slots DROP COLUMN given_by")
    assert locks.list_migrations(world.config, world.repo)[0]["given_by"] == ""
    assert listed(world) == ["1158 · not on a branch yet · me"]
    assert give(world, "lead", "1159 = you")["ok"] and len(listed(world)) == 2


def test_given_numbers_hold_up_no_hand_off(world: World) -> None:
    """They are written down for whoever comes next, and the text says how many there are."""
    give(world, "lead", "1190-1192 = SHOP-7")
    ask(world, world.repo, "me")
    actor = radar.Actor("another", "codex", True, observed=frozenset({"another"}))
    state = handoff.collect_state(world.config, world.repo, actor, full=True)
    reasons = handoff.safe_point(state)["reasons"]
    held = [r["subject"] for r in reasons if r["code"] == "migration_reserved"]
    assert held == ["app:1193"]
    text_ = handoff.render(state | {"draft": True}, handoff.safe_point(state), None)
    assert "Numbers given out: 3, see `migration status --all`" in text_


def test_the_command_takes_a_page_and_says_what_became_of_it(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness_cli

    def run(*args: str, page: str = "") -> tuple[int, str]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(page))
        code = harness_cli.main(["migration", "give", *args])
        said = capsys.readouterr()
        return code, said.out + said.err

    monkeypatch.chdir(world.repo)
    world.add(world.branch("one"), "1158_bills", "UPDATE a SET b = 1")
    page = "1157 = old\n1158 = its bills\n1159-1161 = SHOP-7\n"
    assert run("--by", "the owner", page=page) == (
        0,
        "3 numbers given out in app: next free 1162.\n"
        "On a branch or line, so done (2):\n  1157 third is on QA\n  1158 bills is on one\n",
    )
    new = ("1161", "1162", "--for", "SHOP-8")
    assert run(*new) == (
        3,
        "0 numbers given out in app: others have some of them, --rest gives the rest.\n"
        "Left out (1):\n  1161 belongs to SHOP-7, given by the owner\n",
    )
    code, said = run(*new, "--rest", "--json")
    data = json.loads(said)
    assert (code, data["given"]) == (0, {"1162": "SHOP-8"}) and len(data["left"]) == 1
    code, said = run("12420", "--for", "me")
    assert code == 3 and "goes too far" in said and "--rest" not in said
    assert run(page="") == (0, "0 numbers given out in app: next free 1163.\n")
    for wrong in (["1170"], ["--for", "me"]):
        code, said = run(*wrong, page=page)
        assert code == 2 and "--for" in said


class Days:
    """Random days in one repository. It knows by itself which numbers were ever there, by names and by contents."""

    def __init__(self, world: World, seed: int) -> None:
        self.world, self.random = world, random.Random(seed)
        self.ever: set[str] = set()
        self.last = 1157
        world.git("init", "-q", str(world.base / "other"))
        self.names = iter(range(1000))
        self.shut: list[Path] = []
        (world.base / "link").symlink_to(world.repo)

    def trees(self) -> list[Path]:
        return [at for at in sorted((self.world.base / "trees").glob("*"))]

    def drafts(self) -> list[Path]:
        said = [
            self.world.git("ls-files", "-om", FOLDER, at=at).split()
            for at in self.trees()
        ]
        return [at / f for at, fs in zip(self.trees(), said, strict=True) for f in fs]

    def scan(self) -> None:
        """All that is there now, read as simply as possible."""
        world = self.world
        refs = world.git("for-each-ref", "--format=%(objectname)").split()
        heads = [world.git("rev-parse", "HEAD", at=at) for at in self.trees()]
        for commit in {*refs, *heads}:
            names = world.git("ls-tree", "-r", "--name-only", commit, FOLDER)
            self.ever |= {*re.findall(r"/(\d+)_[^/\n]*\.py", names)}
            found = subprocess.run(
                ["git", "grep", "-h", "^revision = ", commit, "--", FOLDER],
                cwd=world.repo,
                capture_output=True,
                text=True,
            ).stdout
            self.ever |= {*re.findall(r'"(\d+)"', found)}
        for at in self.trees():
            for file in (at / FOLDER).glob("*.py"):
                self.ever |= {*re.findall(r"^(\d+)_", file.name)}
        for file in self.drafts():
            if file.exists() and os.access(file, os.R_OK):
                self.ever |= {*re.findall(r'revision = "(\d+)"', file.read_text())}

    def step(self) -> str:
        world, pick = self.world, self.random.choice
        while self.shut:
            self.shut.pop().chmod(0o700)
        what = pick(
            "branch branch draft draft draft draft commit commit renumber unlink lock hide"
            " remove remove delete detach publish push settings forget break old give give".split()
        )
        trees, drafts = self.trees(), self.drafts()
        branches = world.git("for-each-ref", "--format=%(refname:short)", "refs/heads")
        new = str(pick([self.last + pick([1, 1, 2, 3]), pick([9, 95]) * 100 + 7]))
        name = f"n{next(self.names)}"
        if what == "branch":
            world.branch(name, pick(["origin/qa", "origin/main", *branches.split()]))
        elif what == "draft" and trees:
            file = pick([f"{new}_{name}", f"add_{name}"])
            world.write(
                file, text(new, "1157", f"UPDATE {name} SET a = 1"), pick(trees)
            )
        elif what == "commit" and trees:
            at = pick(trees)
            for file in (at / FOLDER).glob("*.py"):
                file.chmod(0o600)
            world.git("add", "-A", at=at)
            world.git("commit", "-q", "--allow-empty", "-m", "work", at=at)
        elif what == "renumber" and drafts:
            file = pick(drafts)
            if file.exists() and file.name[:4] not in ("1155", "1156", "1157"):
                file.chmod(0o600)
                file.write_text(text(new, "1157", f"UPDATE {name} SET a = 2"))
        elif what == "unlink" and trees:
            if files_ := sorted((pick(trees) / FOLDER).glob("*.py")):
                pick(files_).unlink()
        elif what in ("lock", "hide") and trees:
            # Its name says another number, or none. Or nobody can enter the folder around it.
            at = pick(trees)
            file = pick([f"1150_{name}", f"add_{name}", f"{new}_{name}"])
            made = world.write(file, text(new, "1157", f"UPDATE {name} SET a = 1"), at)
            self.shut.append(made if what == "lock" else at / "alembic")
        elif what == "remove" and trees:
            world.git("worktree", "remove", "--force", str(pick(trees)))
        elif what == "delete":
            at = world.git("worktree", "list", "--porcelain")
            for branch in branches.split():
                if f"refs/heads/{branch}\n" not in at + "\n":
                    world.git("branch", "-D", branch)
        elif what == "detach" and trees:
            world.git("checkout", "-q", "--detach", at=pick(trees))
        elif what in ("publish", "push"):
            line = "qa" if what == "publish" else name
            world.publish(line, pick(["origin/qa", *branches.split()]))
        elif what == "settings":
            table = pick([POLICY, "", "[migrations]\nqa = 'origin/qa'\n", POLICY])
            (world.repo / ".harness.toml").write_text(table)
        elif what in ("forget", "break"):
            kept = migration_view.store(world.config.state, world.repo / ".git")
            if what == "forget":
                kept.unlink(missing_ok=True)
            elif kept.exists():
                kept.write_bytes(b"no database" * 100)
        elif what == "give":
            # Beside them lie others, so sometimes only the rest can be given.
            low = self.last + pick([-2, 1, 2])
            page = f"{low}-{low + pick([0, 3])} = {name}"
            found = give(world, "lead", page, rest=pick([True, False]))
            got = {*found["given"]}
            assert not got & self.ever, (got, self.ever)
            self.ever |= got
        elif what == "old":
            # A session with the harness of before, for the folder above.
            with locks.open_db(world.config, world.base, write=True) as db:
                db.execute(
                    """INSERT OR IGNORE INTO migration_slots(repo, revision, parent_revision, owner_thread, provider,
                       created_at, updated_at) VALUES('app', ?, '1157', 'old', 'agent', 1, 1)""",
                    (new,),
                )
            self.ever.add(new)
        return what

    def ask(self) -> list[dict[str, Any]]:
        """One or two agents ask at once, from the repository, from a worktree or from the folder above."""
        world, pick = self.world, self.random.choice
        roots = [world.repo, world.base, *self.trees()]
        asked = [pick(roots) for _ in range(pick([1, 1, 2]))]
        base = pick(["", "", "", "origin/main", "origin/qa"])

        def one(at: Path) -> dict[str, Any]:
            whole = {} if at == world.base else {"versions_dir": f"{at}/{FOLDER}"}
            ways = [
                {},
                whole,
                {"versions_dir": f"{world.base}/link/{FOLDER}"},
                {"versions_dir": f"alembic/../{FOLDER}/"},
            ]
            repo = "app" if at == world.base else ""
            return ask(world, at, at.name, repo_rel=repo, base_ref=base, **pick(ways))

        with ThreadPoolExecutor(2) as pool:
            return [*pool.map(one, asked)]


@pytest.mark.parametrize("seed", range(3))
def test_whatever_happens_no_number_is_given_out_that_was_ever_there(
    world: World, seed: int
) -> None:
    days = Days(world, seed)
    done: list[str] = []
    given = 0
    for _ in range(30):
        done.append(days.step())
        for shut in days.shut:
            shut.chmod(0)
        days.scan()
        for answer in days.ask():
            # What cannot be read can have any number. Once it can, it counts, if it is still there.
            assert not (answer["ok"] and days.shut), done
            if answer["ok"]:
                number, parent = answer["revision"], answer["down_revision"]
                assert number not in days.ever, (done, number)
                assert parent in days.ever, (done, number, parent)
                days.ever.add(number)
                days.last = max(days.last, int(number)) if len(number) == 4 else 1157
                given += 1
    # Refusing everything would be no way out.
    assert given > 10, done


# --- at the start of a turn -------------------------------------------------------------------------------------------


@pytest.fixture
def begun(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Which readers were started. None of them runs."""
    found: list[Path] = []
    monkeypatch.setattr(migration_view, "_begin", found.append)
    return found


def turn(world: World, at: Path, who: str = "me", later: float = 0) -> list[str]:
    now = time.time() + later
    return migration_view.turn(world.config.state, at, [who], now).splitlines()


def test_a_turn_in_the_folder_of_a_thread_that_has_arrived(
    tmp_path: Path, begun: list[Path]
) -> None:
    """Of a project with several repositories. T3 moves a thread only into a repository, so its folder there is a checkout
    of an empty one, and the checkouts of the project lie in it."""
    project = tmp_path / "shop"
    project.mkdir()
    world = World(project)

    def arrived(name: str, into: Path) -> Path:
        world.git("init", "-q", str(into))
        (into / ".git/info/exclude").write_text("*\n")
        world.git("commit", "-q", "--allow-empty", "-m", "x", at=into)
        came = tmp_path / f"threads/{name}"
        world.git("worktree", "add", "-q", "-b", name, str(came), at=into)
        return came

    came = arrived("came", tmp_path / "shop_moved")
    lib = project / "lib"
    world.git("init", "-q", str(lib))
    world.git("commit", "-q", "--allow-empty", "-m", "x", at=lib)
    assert turn(world, came, "before") == []
    for main in (world.repo, lib):
        at = str(came / main.name)
        world.git("worktree", "add", "-q", "-b", "came", at, at=main)
    world.add(came / world.repo.name, "1158_mine", "UPDATE a SET b = 1")
    world.map()
    (came / "notes").mkdir()
    (said, *_) = turn(world, came, "thread")
    assert "yours 1158" in said
    assert turn(world, came / "notes", "below")[0] == said
    assert turn(world, came / world.repo.name, "in the repository")[0] == said
    # Nobody may list it. Then it says what it said before, and that is no error.
    came.chmod(0o300)
    try:
        assert turn(world, came, "closed") == []
    finally:
        came.chmod(0o700)
    # A repository that only has such a name is one like any other, also with a checkout in it.
    other = arrived("other", tmp_path / "else_moved")
    at = str(other / world.repo.name)
    world.git("worktree", "add", "-q", "-b", "other", at, at=world.repo)
    assert [at for at, _ in migration_view.checkouts(other)] == [other]
    # So is one whose Git folder only lies in the empty one.
    apart = tmp_path / "threads/apart"
    store = tmp_path / "shop_moved/apart.git"
    world.git("init", "-q", f"--separate-git-dir={store}", str(apart))
    at = str(apart / world.repo.name)
    world.git("worktree", "add", "-q", "-b", "apart", at, at=world.repo)
    assert migration_view.checkouts(apart) == [(apart, store)]


def test_full_at_the_first_turn_and_when_something_changed(
    world: World, begun: list[Path]
) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_mine", "CREATE FUNCTION f() RETURNS int")
    world.map()
    assert turn(world, one) == [
        "Migrations: before yours 1157 (QA) · yours 1158 · next free 1159"
    ]
    short = "Migrations: before yours 1157 (QA) · yours 1158 · next free 1159"
    assert turn(world, one) == turn(world, one) == [short]
    world.add(two, "1159_other", "CREATE FUNCTION f() RETURNS text")
    world.map()
    assert turn(world, one) == [
        "Migrations: before yours 1157 (QA) · yours 1158 · next free 1160",
        "RED: function f is also written by 1159 (two), and nobody follows the other",
    ]
    assert turn(world, one) == [
        short.replace("1159", "1160") + " · RED: 1 open, see `harness migration status`"
    ]
    # Whoever has none hears of it once, and again when the line or the next number moves.
    for _ in range(2):
        world.map()
        heard = turn(world, world.repo)
        assert len(heard) == (_ == 0)
    world.add(two, "1160_more", "UPDATE t SET a = 1", parent="1159")
    world.map()
    assert "next free 1161" in turn(world, world.repo)[0]
    # A session that lost its context starts again.
    migration_view.forget(world.config.state, one, ["me"])
    assert len(turn(world, one)) == 2 and not begun


def test_a_turn_asks_git_nothing_and_leaves_at_once_without_migrations(
    world: World, begun: list[Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    (plain / ".git").mkdir(parents=True)
    group = tmp_path / "group"
    (group / "docs").mkdir(parents=True)
    world.map()

    def never(*args: Any, **more: Any) -> None:
        raise AssertionError(args)

    monkeypatch.setattr(subprocess, "Popen", never)
    state = world.config.state
    before = sorted(state.rglob("*"))
    for at in (plain, group, tmp_path / "deleted"):
        assert migration_view.turn(state, at, ["me"], 0) == ""
    assert sorted(state.rglob("*")) == before
    assert turn(world, world.repo)
    # The names a turn looks for are the ones the map knows.
    assert migration_view.FOLDERS == tuple(map("/".join, sensors.MIGRATION_FOLDERS))


def test_the_folder_of_an_agent_is_deleted(world: World, begun: list[Path]) -> None:
    """Its thread goes on for a while. It hears nothing, and nothing goes wrong."""
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    world.map()
    assert turn(world, one)
    shutil.rmtree(one)
    assert turn(world, one) == []
    # Only its folder of migrations: then the branch still has them.
    world.add(two, "1159_two", "CREATE TABLE b (id int)")
    shutil.rmtree(two / "alembic")
    world.map()
    assert "yours 1159" in "\n".join(turn(world, two))
    # The folder is there, and Git has forgotten the worktree.
    shutil.rmtree(world.repo / ".git/worktrees/two")
    assert turn(world, two) == []


def test_one_reader_for_twenty_turns_at_once(world: World, begun: list[Path]) -> None:
    one = world.branch("one")
    world.map()

    def one_turn(number: int) -> bool:
        return bool(turn(world, one, f"t{number}", 61))

    with ThreadPoolExecutor(20) as pool:
        assert all(pool.map(one_turn, range(20)))
    assert begun == [one]
    turn(world, one, later=100)
    assert len(begun) == 1
    turn(world, one, later=122)
    assert len(begun) == 2


def test_a_busy_or_broken_store_does_not_cost_the_text(
    world: World, begun: list[Path]
) -> None:
    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    world.map()
    state = world.config.state
    file = migration_view.store(state, world.repo / ".git")

    def broken_text() -> None:
        with migration_view.writing(state, file) as db:
            db.execute("UPDATE kept SET said = '{'")

    with migration_view.writing(state, file):
        for _ in range(2):
            assert "next free 1159" in turn(world, one)[0]
    # Whoever made the file was ended before anything was in it.
    file.write_bytes(b"")
    for end in ("-wal", "-shm"):
        Path(f"{file}{end}").unlink(missing_ok=True)
    assert turn(world, one) == [] and world.map()["next"] == "1159"
    # A broken one costs a turn and no more. Then it is made anew, and no number is forgotten.
    for bad in (lambda: file.write_bytes(b"this is no database" * 100), broken_text):
        world.map()
        bad()
        begun.clear()
        assert turn(world, one) == [] and begun == [one]
        radar.build_brief(world.config, one, shm_root=world.base / "none")
        found = world.map()
        assert not found["unread"] and found["next"] == "1159"
        assert "yours 1158" in turn(world, one)[0]


def test_what_was_written_here_since_then_is_said(
    world: World, begun: list[Path]
) -> None:
    one = world.branch("one")
    world.map()
    time.sleep(0.02)
    world.write("1158_new", text("1158", "1157"), one)
    assert "something changed here since then" in turn(world, one)[-1]
    assert begun == [one]


def run_reader(world: World, at: Path, limit: int = 60) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            *(sys.executable, "-c"),
            f"from harness_core import migration_map as m; m.READER_S = {limit}; m.reader()",
            *("lib", str(at)),
        ],
        env=os.environ | {"HOME": str(world.base / "home")},
        stderr=subprocess.PIPE,
    )


def test_the_reader_reads_and_one_that_was_ended_leaves_no_harm(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    file = migration_view.store(world.config.state, world.repo / ".git")
    for wait in (0.0, 0.2, 0.4):
        ended = run_reader(world, one)
        time.sleep(wait)
        ended.kill()
        ended.communicate()
    whole = run_reader(world, one)
    assert whole.communicate(timeout=30)[1] == b"" and whole.returncode == 0
    with migration_view.opened(file) as db:
        assert db is not None
        (kept,) = migration_view.kept(db, "look")["look"]["maps"]
    assert kept["next"] == "1159"
    # While one reads, another one leaves at once.
    with files.exclusive_lock(file.with_suffix(".lock")):
        second = run_reader(world, one)
        assert second.communicate(timeout=30)[1] == b"" and second.returncode == 0


def test_the_time_limit_ends_the_reader_whatever_it_is_doing(world: World) -> None:
    """A file that never answers. Who takes the end of time for one that cannot be read would go on, without a limit."""
    one = world.branch("one")
    before = world.map()
    os.mkfifo(one / FOLDER / "1158_never.py")
    began = time.monotonic()
    ended = run_reader(world, one, limit=1)
    said = ended.communicate(timeout=20)[1].decode()
    assert ended.returncode and "Late" in said and time.monotonic() - began < 10
    file = migration_view.store(world.config.state, world.repo / ".git")
    with migration_view.opened(file) as db:
        assert db is not None
        assert migration_view.kept(db, "look")["look"]["maps"][0]["at"] == before["at"]


def test_a_warning_counts_as_told_only_when_it_was_shown(
    world: World, begun: list[Path]
) -> None:
    """Three lines for a turn, and three folders that each need two."""
    folders = [f"{name}/migrations/versions" for name in "abc"]

    def add(at: Path, name: str, sql: str, parent: str | None) -> None:
        for folder in folders:
            (at / folder).mkdir(parents=True, exist_ok=True)
            (at / folder / f"{name}.py").write_text(text(name[:4], parent, sql))
        world.commit(at)

    add(world.repo, "0001_first", "CREATE TABLE a (id int)", None)
    world.publish("qa")
    one, two = world.branch("one"), world.branch("two")
    add(one, "0002_one", "CREATE TABLE b (id int)", "0001")
    add(two, "0002_two", "CREATE TABLE c (id int)", "0001")
    world.map_all()
    heard = [turn(world, one) for _ in range(3)]
    assert all(len(lines) <= 3 for lines in heard)
    assert "2 more folders" in heard[0][-1] and "1 more folders" in heard[1][-1]
    # Each one is heard in full once, and with the folder that it is about.
    whole = "\n".join(line for lines in heard for line in lines)
    for folder in folders:
        assert f"Migrations in {folder}: " in whole
    assert whole.count("RED: 0002 is 2 different migrations") == 3


def test_the_history_is_rewritten_while_it_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    ask = parity.worktrees
    times: list[int] = []

    def rewritten(repo: Path) -> list[dict[str, str]]:
        found = ask(repo)
        if not times:
            times.append(1)
            world.git("reset", "-q", "--hard", "origin/qa", at=one)
            world.add(one, "1158_mine", "CREATE TABLE b (id int)")
            world.git("reflog", "expire", "--expire=now", "--all")
            world.git("gc", "-q", "--prune=now")
        return found

    monkeypatch.setattr(parity, "worktrees", rewritten)
    row = open_rows(world.map())["1158"]
    assert row["tables"] == ["b"] and times == [1]


def test_nothing_that_goes_wrong_ends_a_turn(
    world: World,
    begun: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world.map()
    state = world.config.state
    payload = {"cwd": str(world.repo), "session_id": "me"}
    ask = "UserPromptSubmit"
    assert migration_view.at_event(ask, payload, state).startswith("Migrations:")
    for bad in ({}, {"cwd": 3}, {"cwd": ""}, {"cwd": "/nowhere"}):
        assert migration_view.at_event(ask, bad, state) == ""

    def slow(*_: object) -> str:
        time.sleep(5)
        return "late"

    monkeypatch.setattr(migration_view, "turn", slow)
    began = time.monotonic()
    assert migration_view.at_event(ask, payload, state) == ""
    assert time.monotonic() - began < 2
    assert "Migrations not shown (Late)" in capsys.readouterr().err


@pytest.mark.parametrize("moment", ["switched off", "handler back"])
def test_a_time_that_is_up_in_the_moment_the_answer_is_there_harms_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], moment: str
) -> None:
    """Seen in four turns: it went off while it was being switched off, and the hook ended with a traceback."""
    switch, handler = signal.setitimer, signal.signal
    before, hits = signal.getsignal(signal.SIGALRM), list[str]()

    def hit(now: str) -> None:
        if now == moment:
            hits.append(now)
            os.kill(os.getpid(), signal.SIGALRM)

    def off(which: int, seconds: float) -> tuple[float, float]:
        left = switch(which, seconds)
        if not seconds:
            hit("switched off")
        return left

    def back(which: int, what: Any) -> Any:
        if what == before:
            hit("handler back")
        return handler(which, what)

    monkeypatch.setattr(signal, "setitimer", off)
    monkeypatch.setattr(signal, "signal", back)

    def wrong() -> str:
        raise ValueError

    said = migration_view.in_time(lambda: "the answer", "Migrations")
    assert said == "the answer" and capsys.readouterr().err == ""
    assert migration_view.in_time(wrong, "Migrations") == ""
    assert "not shown (ValueError)" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGALRM) == before
    assert switch(signal.ITIMER_REAL, 0) == (0.0, 0.0), "none is left running"
    assert len(hits) == 2


def test_brief_and_radar_show_it_too(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    world.map()
    line = "Migrations: before yours 1157 (QA) · yours 1158 · next free 1159"
    said, data = radar.build_brief(world.config, one, shm_root=world.base / "none")
    assert line in said and line in radar.format_radar_text(data)
    begins, _ = radar.build_brief(
        world.config, one, advisory=True, shm_root=world.base / "none"
    )
    assert line not in begins


@pytest.fixture(scope="module")
def shaped(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    """A repository with the shape of a large project: 164 branches, and what really went wrong on them."""
    shape = json.loads(Path(__file__).with_name("migration_shape.json").read_text())
    repo = tmp_path_factory.mktemp("shaped") / "app"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    out: list[str] = []
    marks: dict[tuple[str, int, str | None], int] = {}

    def commit(ref: str, files_: dict[str, str], *parents: int) -> int:
        mark = len(out) + 1
        clock = 1_790_000_000 + mark * 60
        out.append(
            f"commit {ref}\nmark :{mark}\ncommitter a <a@example.org> {clock} +0000\ndata 4\nwork\n"
            + "".join(
                f"{'merge' if n else 'from'} :{p}\n" for n, p in enumerate(parents)
            )
            + "".join(
                f"M 100644 inline {FOLDER}/{name}\ndata {len(body.encode())}\n{body}\n"
                if body
                else f"D {FOLDER}/{name}\n"
                for name, body in files_.items()
            )
        )
        return mark

    def file(
        number: str, parent: str | None, name: int, content: int
    ) -> dict[str, str]:
        body = text(number, parent, f"UPDATE table_{name} SET a = {content}")
        return {f"{number}_change_{name}.py": body}

    tip, parent, at = 0, None, dict[str, int]()
    was = {(s[0], s[2]): s for s in shape["open"]}
    for number, name, content in shape["line"]:
        new = file(number, parent, name, content)
        if before := shape["became"].get(number):
            # It came with a placeholder. One commit gave it its number, and changed it a little.
            old = file(*was[before, name][:4])
            tip = commit("refs/heads/line", old, tip)
            new |= dict.fromkeys(old, "")
        tip = at[number] = commit("refs/heads/line", new, *([tip] if tip else []))
        parent = number
    live = at[shape["line"][shape["live"] - 1][0]]
    # Some branches only have what the line has had.
    states_ = [s for s in shape["open"] if [s[0], *s[2:4]] not in shape["line"]]
    # The state on the most branches is the newest one.
    for number, parent, name, content, _ in sorted(
        states_, key=lambda s: (s[0], len(s[4]))
    ):
        base = marks.get((number, 0, None), at.get(parent, live))
        new = commit("refs/heads/line", file(number, parent, name, content), base)
        marks[number, content, parent] = marks[number, 0, None] = new
    for branch in range(shape["branches"]):
        mine = [s for s in states_ if branch in s[4]]
        base = live if mine and "1163" not in {s[1] for s in mine} else tip
        files_ = {k: v for s in mine for k, v in file(*s[:4]).items()}
        brought = dict.fromkeys(marks[s[0], s[3], s[1]] for s in mine)
        commit(f"refs/heads/unit-{branch}", files_, base, *brought)
    out += [
        f"reset refs/remotes/origin/main\nfrom :{live}\n",
        f"reset refs/remotes/origin/qa\nfrom :{tip}\n",
        "reset refs/heads/main\nfrom refs/remotes/origin/main\n",
        "reset refs/heads/line\nfrom 0000000000000000000000000000000000000000\n",
    ]
    stream = "\n".join(out).encode()
    fill = ["git", "-C", str(repo), "fast-import", "--quiet", "--force"]
    subprocess.run(fill, input=stream, check=True)
    (repo / ".harness.toml").write_text(POLICY)
    return repo, shape


def test_the_shape_of_a_large_project(
    shaped: tuple[Path, dict[str, Any]], tmp_path: Path
) -> None:
    repo, shape = shaped
    config = paths.resolve({"HOME": str(tmp_path / "home")})
    (found,) = migration_map.of_workspace(config, repo)
    assert [line["heads"] for line in found["lines"]] == [["1156"], ["1163"]]
    assert len(shape["line"]) == 588 and found["next"] == "1169"
    kinds: dict[str, set[str]] = {}
    for w in found["warnings"]:
        kinds.setdefault(w["kind"], set()).add(w["number"])
    # Ten are on the line under their real number. One of them, 1133, belongs to another migration there.
    assert kinds["out"] == set("1133 9001 9232 9256 9286 9310 9374 9380 9424".split())
    # The tenth was taken in without the four that it follows, and nothing here tells it from one that was meant.
    assert kinds["again"] == {"9263"}
    given = {w["number"]: w["to"] for w in found["warnings"] if w["kind"] == "out"}
    assert (given["1133"], given["9256"]) == ("1136", "1154")
    assert (
        len({p for w in found["warnings"] if w["kind"] == "out" for p in w["places"]})
        == 15
    )
    # Six do the same there. Three came with a placeholder and were changed a little when they got their number.
    assert {*shape["became"].values()} == {"9232", "9310", "9424"} <= kinds["out"]
    assert kinds["clash"] == {"1131"} and "numbers" not in kinds
    older = "1106 9302 9311 9336 9405 9419 9426 9437 9439 9497 9502 9674 9682 9776"
    assert kinds["older"] == set(older.split())
    # Six are open under a number and under a placeholder. Nothing here proves that they are the same.
    alike = [w for w in found["warnings"] if w["kind"] == "alike"]
    assert len(alike) == 6 and not any(w["red"] for w in alike)
    assert {
        (w["parent"], w["to"]) for w in found["warnings"] if w["kind"] == "parent"
    } >= {
        ("9001", "1144"),
        ("9256", "1154"),
        ("9310", "1156"),
    }
    assert not found["unread"] and not kinds.keys() & {"function", "table"}


def test_a_line_with_a_longer_name_is_a_shared_checkout(world: World) -> None:
    world.git("update-ref", "refs/remotes/origin/release/qa", "origin/qa")
    policy = world.repo / ".harness.toml"
    policy.write_text(POLICY.replace("origin/qa", "origin/release/qa"))
    shared = world.branch("release/qa")
    file = world.add(shared, "1158_of_another", "CREATE TABLE a (id int)")
    assert file and world.four("release/qa", ["me"])["mine"] == "1158"
    part = migration_view.part(world.map(), "release/qa")
    for row in part["migrations"]:
        row["threads"] = ["another"]
    mine = migration_view.four(part, ["me"])
    assert (mine["mine"], mine["others"]) == ("", "1158")


def test_the_command_shows_it_as_text_and_as_json(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness_cli

    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    monkeypatch.chdir(one)
    assert harness_cli.main(["migration", "status"]) == 0
    out = capsys.readouterr().out
    assert "live 1156, QA 1157 (origin/main, origin/qa) · next free 1159" in out
    assert "You (one): before yours 1157 (QA) · yours 1158 · next free 1159" in out
    # From elsewhere, and wherever the folder is named.
    monkeypatch.chdir(world.base)
    for asked in (["status", "--workspace", str(one)], ["--workspace", str(one)]):
        assert harness_cli.main(["migration", *asked]) == 0
        assert "You (one): before yours 1157 (QA)" in capsys.readouterr().out
    monkeypatch.chdir(one)
    assert harness_cli.main(["migration", "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["migrations"] == [] and data["maps"][0]["next"] == "1159"
    assert radar.workspace_id(one) == radar.workspace_id(world.repo)
