"""Everybody sees every migration: one map of the lines, all branches and all worktrees."""

import json
import os
import subprocess
from collections.abc import Collection
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    migration_map,
    migration_view,
    paths,
    radar,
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
        return migration_view.four(self.map(), place, me)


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
    assert theirs["mine"] == ["1160"] and theirs["carried"] == ["1158", "1159"]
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
        "1157 busy is on the line as 1158 (QA), and still on your branch. Take yours out"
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
    assert found["next"]["number"] == "1159"
    assert open_rows(found)["9405"]["placeholder"] and not world.said(red=True)
    assert world.said() == ["linked got its number: 1158 (joined), 9405 (one)"]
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
        "one migration under 2 numbers: 1158 (one), 1159 (two)"
    ]


def test_a_parent_that_is_nowhere_and_one_that_has_its_number(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "9301_lost", "CREATE TABLE a (id int)", parent="9300")
    world.add(two, "9400_base", "CREATE TABLE b (id int)")
    world.add(two, "9401_next", "CREATE TABLE c (id int)", parent="9400")
    assert world.said(red=True) == [
        "9301 lost follows 9300, which is on no line and no branch"
    ]
    world.add(world.repo, "1158_base", "CREATE TABLE b (id int)")
    world.publish("qa")
    assert "9401 next follows 9400, which is 1158 by now" in world.said(red=True)


def test_one_function_is_red_and_one_table_is_only_said(world: World) -> None:
    make = (
        "CREATE OR REPLACE FUNCTION {}() RETURNS int AS $$ UPDATE hidden SET a = 1 $$"
    )
    one, two, late = (world.branch(n) for n in ("one", "two", "late"))
    world.add(one, "9001_a", make.format("total"), "UPDATE bills SET a = 1")
    world.add(one, "9002_b", make.format("total"), parent="9001")
    assert not world.said()
    world.add(two, "9003_c", make.format("public.total"), "DELETE FROM bills")
    who = "9001 (one), 9002 (one), 9003 (two)"
    assert world.said() == [
        f"function total is written by {who}, and they do not follow each other",
        "table bills is changed by 9001 (one), 9003 (two), and they do not follow each other",
    ]
    assert [w["red"] for w in world.map()["warnings"]] == [True, False]
    # The line goes on with a function that a branch replaces too, from before.
    world.add(late, "9004_d", make.format("other"), "UPDATE late SET a = 1")
    world.add(world.repo, "1158_e", make.format("other"))
    world.publish("qa")
    assert any("9004 (late), 1158 (QA)" in said for said in world.said(red=True))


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
    assert found["next"]["number"] == "1159"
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
    assert found["next"]["number"] == "1159"
    assert world.map(fresh=True)["next"]["number"] == "1158"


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
    assert row["loose"] == ["folder one"] and row["places"] == ["folder one", "one"]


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
    assert "1158_a.py on one: Git does not have it" in world.map()["unread"]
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
        "the worktree of main is not there",
        f"no folder {FOLDER} on empty",
        "1158_half.py on one: it cannot be parsed",
        "1159_computed.py on one: its parent is computed",
        "1160_named.py on two: the name of a table or function is computed",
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
        "folders = []",
        "folders = ['../x']",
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
    """Without the table 9405 is a number like any other. It must not be the highest one for ever."""
    world.add(world.branch("one"), "9405_linked", "UPDATE a SET b = 1")
    policy = world.repo / ".harness.toml"
    policy.unlink()
    assert world.map()["next"]["number"] == "9406"
    policy.write_text(POLICY)
    assert world.map()["next"]["number"] == "1158"
    # In doubt about the settings the map is shown and not kept.
    world.add(world.branch("two"), "1158_new", "UPDATE b SET b = 1")

    def doubt(workspace: Path) -> Path | None:
        return workspace

    monkeypatch.setattr(workspace_policy, "doubt", doubt)
    found = world.map()
    assert found["next"]["number"] == "1159" and "not kept" in found["unread"][-1]
    monkeypatch.undo()
    world.git("worktree", "remove", "--force", str(world.base / "trees/two"))
    world.git("branch", "-D", "two")
    assert world.map()["next"]["number"] == "1158"


def test_another_project_with_other_lines_and_folders(world: World) -> None:
    (world.repo / ".harness.toml").write_text(
        "[migrations]\nlive = 'origin/release'\nfolders = ['db/steps']\n"
    )
    world.git("update-ref", "refs/remotes/origin/release", "HEAD")
    one = world.branch("one")
    (one / "db/steps").mkdir(parents=True)
    (one / "db/steps/9001_a.py").write_text(text("9001", None, "UPDATE a SET b = 1"))
    maps = migration_map.of_workspace(world.config, world.repo)
    assert [m["folder"] for m in maps] == [FOLDER, "db/steps"]
    # Nothing is a placeholder here unless the project says so.
    assert maps[1]["next"]["number"] == "9002"
    assert maps[0]["lines"][0]["ref"] == "origin/release"


def test_as_many_git_calls_for_200_branches_as_for_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    class Counted(subprocess.Popen[Any]):
        def __init__(self, args: Any, *rest: Any, **more: Any) -> None:
            calls.append(args)
            super().__init__(args, *rest, **more)

    counts: list[int] = []
    for size in (1, 200):
        stream = ""
        for n in range(size):
            body = text(str(2000 + n), "1157", f"UPDATE t{n} SET a = 1")
            stream += (
                f"commit refs/heads/unit-{n}\ncommitter a <a@example.org> 1790100000 +0000\n"
                f"data 4\nwork\nfrom refs/remotes/origin/qa\n"
                f"M 100644 inline {FOLDER}/{2000 + n}_n{n}.py\ndata {len(body)}\n{body}\n"
            )
        subprocess.run(
            ["git", "fast-import", "--quiet", "--force"],
            cwd=world.repo,
            input=stream,
            text=True,
            check=True,
        )
        with monkeypatch.context() as patched:
            patched.setattr(subprocess, "Popen", Counted)
            calls.clear()
            found = world.map(fresh=True)
        assert len(open_rows(found)) == size
        counts.append(len(calls))
    assert counts[0] == counts[1] <= 6, calls


def test_the_command_shows_it_as_text_and_as_json(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness_cli

    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    monkeypatch.chdir(one)
    assert harness_cli.main(["migration", "status"]) == 0
    out = capsys.readouterr().out
    assert "live 1156 (origin/main) · QA 1157 (origin/qa) · next free 1159" in out
    assert "You (one): before yours 1157 (QA) · yours 1158 · next free 1159" in out
    assert harness_cli.main(["migration", "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["migrations"] == [] and data["maps"][0]["next"]["number"] == "1159"
    assert radar.workspace_id(one) == radar.workspace_id(world.repo)
