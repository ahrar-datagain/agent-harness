"""Everybody sees every migration: one map of the lines, all branches and all worktrees."""

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    files,
    locks,
    migration_map,
    migration_view,
    parity,
    paths,
    radar,
    sensors,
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

    def map(self, fresh: bool = False) -> dict[str, Any]:
        (found,) = migration_map.of_workspace(self.config, self.repo, fresh=fresh)
        return found

    def said(self, red: bool | None = None, place: str = "") -> list[str]:
        found = self.map()
        return [
            migration_view.say(w, place)
            for w in found["warnings"]
            if red in (None, w["red"]) and (not place or place in w["places"])
        ]

    def four(self, place: str, me: Collection[str] = ()) -> dict[str, Any]:
        return migration_view.four(migration_view.part(self.map(), place), me)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def open_rows(found: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["number"]: r for r in found["migrations"] if r["places"]}


def test_before_mine_mine_after_mine_and_next_free(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    world.add(one, "1159_mine_too", "CREATE TABLE b (id int)", parent="1158")
    world.git("merge", "-q", "one", at=two)
    world.add(two, "1160_after", "CREATE TABLE c (id int)", parent="1159")
    mine = world.four("one")
    assert (mine["before"], mine["mine"]) == (["1157 (QA)"], ["1158", "1159"])
    assert (mine["after"], mine["next"]) == (["1160 (two)"], "1161")
    theirs = world.four("two")
    # What was taken over is not one's own.
    assert theirs["mine"] == ["1160"] and theirs["others"] == ["1158", "1159"]
    assert theirs["before"] == ["1159 (one)"]
    nobody = world.four("main")
    assert not nobody["mine"] and nobody["next"] == "1161" and not world.said()


def test_the_owner_goes_on_and_the_copy_stays_old(world: World) -> None:
    owner, taker = world.branch("owner"), world.branch("taker")
    world.add(owner, "9426_index", "CREATE INDEX i ON bills (a)")
    world.git("merge", "-q", "owner", at=taker)
    world.git("commit", "-q", "--allow-empty", "-m", "more", at=taker)
    assert open_rows(world.map())["9426"]["owner"] == "owner" and not world.said()
    world.add(owner, "9426_index", "CREATE INDEX i ON bills (a, b)")
    row = open_rows(world.map())["9426"]
    assert (row["states"], row["owner"], row["newest"]) == (2, "owner", ["owner"])
    assert world.said(red=True) == ["9426 index on taker is older than owner"]
    for place, said in (
        ("taker", "9426 index on your branch is older than owner"),
        ("owner", "9426 index on taker is older than yours"),
    ):
        assert world.four(place)["red"] == [said]


def test_only_comments_differ_and_nothing_is_said(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    for at, note in ((one, "first words"), (two, "other words")):
        world.write("1158_a", text("1158", "1157", "UPDATE a SET b = 1", note=note), at)
        world.commit(at)
    row = open_rows(world.map())["1158"]
    assert row["states"] == 1 and row["places"] == ["one", "two"] and not world.said()


def test_another_parent_is_another_state(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "9502_jobs", "CREATE TABLE jobs (id int)", parent="1156")
    world.git("merge", "-q", "one", at=two)
    world.add(two, "9502_jobs", "CREATE TABLE jobs (id int)", parent="1157")
    assert world.said() == ["9502 jobs on one follows another parent than two (1157)"]


def test_one_that_is_on_the_line_under_another_number(world: World) -> None:
    """A branch keeps its old number. That number even belongs to another migration by now."""
    late = world.branch("late", "origin/main")
    world.add(late, "1157_busy", "UPDATE jobs SET a = 1", parent="1156")
    world.add(world.repo, "1158_busy", "UPDATE jobs SET a = 2")
    world.publish("qa")
    assert world.said(place="late", red=True) == [
        "1157 busy on your branch is on the line as 1158 (QA), take it out"
    ]
    assert len(world.said()) == 1


def test_two_different_migrations_under_one_number(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_bills", "CREATE TABLE bills (id int)")
    world.add(two, "1158_people", "CREATE TABLE people (id int)")
    said = ["1158 is two different migrations: bills (one) and people (two)"]
    assert world.said(red=True) == said
    assert world.four("one")["red"] == world.four("two")["red"] == said


@pytest.mark.parametrize(
    ("other", "clash"),
    [("CREATE INDEX i ON people (a)", True), ("CREATE INDEX j ON bills (b)", False)],
)
def test_one_name_is_one_migration_unless_nothing_is_shared(
    world: World, other: str, clash: bool
) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_add_indexes", "CREATE INDEX i ON bills (a)")
    world.add(two, "1158_add_indexes", other)
    kinds = [w["kind"] for w in world.map()["warnings"]]
    assert kinds == (["clash"] if clash else ["older"])


def test_a_file_without_a_name_of_its_own_goes_by_its_content(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_migration", "CREATE TABLE bills (id int)")
    world.add(two, "1158_migration", "CREATE TABLE bills (id int, name text)")
    assert world.said(red=True) == [
        "1158 is two different migrations: without a name (one) and without a name (two)"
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
        "linked is there under its number and its placeholder: 1158 (joined), 9405 (one)"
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


def test_two_real_numbers_for_one_migration_are_red(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_same", "CREATE TABLE bills (id int)")
    world.add(two, "1159_other_name", "CREATE TABLE bills (id int)")
    assert world.said(red=True) == [
        "same is there under 2 numbers: 1158 (one), 1159 (two)"
    ]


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
    assert world.map(fresh=True)["next"] == "1158"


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
    row = open_rows(world.map())["1158"]
    assert row["loose"] == [str(one)] and row["places"] == [str(one), "one"]


def test_only_what_is_on_no_line_is_read_and_only_once(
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
    world.map()
    assert len(read) == 2
    new.write_text(text("1159", "1158", "UPDATE a SET b = 30"))
    world.map()
    assert read[2:] == ["1159_b.py"]


def test_the_owner_is_who_brought_it_in_and_never_a_joining_line(world: World) -> None:
    unit, joined = world.branch("unit"), world.branch("joined")
    world.add(unit, "9405_linked", "ALTER TABLE bills ADD COLUMN a int")
    world.git("merge", "-q", "--no-ff", "-m", "join", "unit", at=joined)
    world.add(joined, "9405_linked", "ALTER TABLE bills ADD COLUMN a bigint")
    row = open_rows(world.map())["9405"]
    assert (row["owner"], row["newest"]) == ("unit", ["joined"])
    assert world.four("unit")["red"] == [
        "9405 linked on your branch is older than joined"
    ]
    # The unit goes on by itself, and is rebased.
    world.add(unit, "9406_more", "ALTER TABLE bills ADD COLUMN b int", parent="9405")
    world.add(world.repo, "1158_line", "CREATE TABLE line (id int)")
    world.publish("qa")
    world.git("rebase", "-q", "origin/qa", at=unit)
    assert {r["owner"] for r in open_rows(world.map()).values()} == {"unit"}
    world.git("worktree", "remove", "--force", str(unit))
    world.git("branch", "-D", "unit")
    assert open_rows(world.map())["9405"]["owner"] == ""


def test_one_agent_with_two_under_one_placeholder_hears_it_alone(world: World) -> None:
    at = world.branch("first")
    world.add(at, "9682_sites", "CREATE TABLE sites (id int)")
    world.git("checkout", "-q", "-b", "second", "origin/qa", at=at)
    world.add(at, "9682_offices", "CREATE TABLE offices (id int)")
    said = "you have two migrations under 9682, give one another number: "
    assert world.four("second")["plain"] == [
        said + "sites (first) and offices (second)"
    ]
    assert not world.said(red=True)
    assert said not in migration_view.render(world.map(), "", [], whole=True)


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


def test_whose_the_newer_state_is_and_branches_that_nobody_works_in(
    world: World,
) -> None:
    unit, taker = world.branch("unit"), world.branch("taker")
    world.add(unit, "9433_states", "UPDATE a SET b = 1")
    for name in ("left", "left-too"):
        world.git("branch", name, "unit")
    world.git("merge", "-q", "unit", at=taker)
    world.git("commit", "-q", "--allow-empty", "-m", "more", at=taker)
    world.clock = int(time.time()) - 3600
    world.add(unit, "9433_states", "UPDATE a SET b = 2")
    joined = world.branch("joined", "unit")
    world.git("commit", "-q", "--allow-empty", "-m", "more", at=joined)
    text_ = migration_view.render(world.map(), "", [], whole=True)
    assert "RED, old copies (2)" in text_ and "taker: 9433 (newer: unit)" in text_
    assert "and 2 branches nobody works in" in text_
    world.git("worktree", "remove", "--force", str(unit))
    world.git("branch", "-D", "unit")
    text_ = migration_view.render(world.map(), "", [], whole=True)
    assert "taker: 9433 (newer: joined)" in text_


def test_a_log_is_read_again_only_when_its_branch_has_moved(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, two = world.branch("one"), world.branch("two")
    for at, name in ((one, "1158_a"), (two, "1159_b")):
        world.add(at, name, f"UPDATE {name} SET b = 1")
    real, read = parity.ref_moves, list[str]()

    def noted(repo: Path, ref: str) -> list[tuple[str, str, int]]:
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
    assert "9001 n9001 on your branch is older than one" in own and "9009" not in own
    assert own.endswith("4 red, 4 open, 0 not read. `--all` shows them.")
    whole = migration_view.render(found, "two", [], whole=True)
    # One line for each branch, and first what goes wrong at the next join.
    assert "three: 9001 (newer: one) · 9002 (newer: one)" in whole
    wrong, old = (
        whole.index("9004 follows 9009, which is nowhere"),
        whole.index("newer: "),
    )
    assert wrong < old


def test_only_a_comment_is_changed_and_not_committed(world: World) -> None:
    one = world.branch("one")
    world.add(one, "1158_a", "UPDATE a SET b = 1")
    before = open_rows(world.map())["1158"]
    world.write("1158_a", text("1158", "1157", "UPDATE a SET b = 1", note="new"), one)
    after = open_rows(world.map())["1158"]
    assert (after["loose"], after["states"], after["written"]) == (
        [],
        1,
        before["written"],
    )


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
        "1159_computed.py: its parent is computed, on one",
    ]
    assert open_rows(world.map())["1158"]["places"] == ["one"]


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
    assert mine["next"] == "not numbered here" and mine["mine"] == ["44aa7ce0d111"]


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
    assert world.map()["next"] == "1158"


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


def test_full_at_the_first_turn_and_when_something_changed(
    world: World, begun: list[Path]
) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_mine", "CREATE FUNCTION f() RETURNS int")
    world.map()
    assert turn(world, one) == [
        "Migrations: before yours 1157 (QA) · yours 1158 · next free 1159 · read just now"
    ]
    short = "Migrations: before yours 1157 (QA) · yours 1158 · next free 1159"
    assert turn(world, one) == turn(world, one) == [short]
    world.add(two, "1159_other", "CREATE FUNCTION f() RETURNS text")
    world.map()
    assert turn(world, one) == [
        "Migrations, since your last turn: 1159 went to two, next free is now 1160",
        "Migrations: before yours 1157 (QA) · yours 1158 · next free 1160 · read just now",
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
    with migration_view.writing(state, file):
        for _ in range(2):
            assert "read just now" in turn(world, one)[0]
    assert len(turn(world, one)) == len(turn(world, one)) == 1
    # Whoever made the file was ended before anything was in it.
    file.write_bytes(b"")
    for end in ("-wal", "-shm"):
        Path(f"{file}{end}").unlink(missing_ok=True)
    assert turn(world, one) == [] and world.map()["next"] == "1159"
    file.write_bytes(b"this is no database" * 100)
    broken = world.map()["unread"]
    assert "what was kept (DatabaseError)" in broken[0]
    assert "could not be kept" in broken[-1]
    assert not world.map(fresh=True)["unread"] and not world.map()["unread"]


def test_what_was_written_here_since_then_is_named(
    world: World, begun: list[Path]
) -> None:
    one = world.branch("one")
    world.map()
    time.sleep(0.02)
    world.write("1158_new", text("1158", "1157"), one)
    assert turn(world, one)[-1].endswith(
        "changed here since then, being read: 1158_new.py"
    )
    assert begun == [one]


def run_reader(world: World, at: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            *(sys.executable, "-c"),
            "from harness_core.migration_map import reader; reader()",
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
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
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
    monkeypatch.undo()
    file = migration_view.store(state, world.repo / ".git")
    file.write_bytes(b"this is no database" * 100)
    assert migration_view.at_event(ask, payload, state) == ""
    err = capsys.readouterr().err
    assert "TimeoutError" in err and "DatabaseError" in err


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
    for number, name, content in shape["line"]:
        new = file(number, parent, name, content)
        tip = at[number] = commit("refs/heads/line", new, *([tip] if tip else []))
        parent = number
    live = at[shape["line"][shape["live"] - 1][0]]
    published = {(name, content) for _, name, content in shape["line"]}
    states = [s for s in shape["open"] if (s[2], s[3]) not in published]
    # The state on the most branches is the newest one.
    for number, parent, name, content, _ in sorted(
        states, key=lambda s: (s[0], len(s[4]))
    ):
        base = marks.get((number, 0, None), at.get(parent, live))
        new = commit("refs/heads/line", file(number, parent, name, content), base)
        marks[number, content, parent] = marks[number, 0, None] = new
    for branch in range(shape["branches"]):
        mine = [s for s in states if branch in s[4]]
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
    assert kinds["out"] == set(
        "1133 9001 9232 9256 9263 9286 9310 9374 9380 9424".split()
    )
    given = {w["number"]: w["to"] for w in found["warnings"] if w["kind"] == "out"}
    assert (given["1133"], given["9256"]) == ("1136", "1154")
    assert (
        len({p for w in found["warnings"] if w["kind"] == "out" for p in w["places"]})
        == 17
    )
    assert kinds["changed"] == {"1131"} and "clash" not in kinds and "own" not in kinds
    older = "1106 9302 9311 9336 9405 9419 9426 9437 9439 9497 9502 9674 9682 9776"
    assert kinds["older"] == set(older.split())
    # A placeholder beside the number it was given is no mistake.
    numbers = [w for w in found["warnings"] if w["kind"] == "numbers"]
    assert len(numbers) == 6 and not any(w["red"] for w in numbers)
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
    assert file and world.four("release/qa", ["me"])["mine"] == ["1158"]
    part = migration_view.part(world.map(), "release/qa")
    for row in part["migrations"]:
        row["threads"] = ["another"]
    mine = migration_view.four(part, ["me"])
    assert (mine["mine"], mine["others"]) == ([], ["1158"])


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
    assert harness_cli.main(["migration", "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["migrations"] == [] and data["maps"][0]["next"] == "1159"
    assert radar.workspace_id(one) == radar.workspace_id(world.repo)
