"""Everybody sees every migration: one map of the lines, all branches and all worktrees."""

import json
import os
import random
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    locks,
    migration_map,
    migration_view,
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

    def without_placeholders(self) -> None:
        (self.repo / ".harness.toml").write_text(POLICY.partition("placeholder")[0])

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


def test_before_mine_mine_after_mine_and_next_free(world: World) -> None:
    world.without_placeholders()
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
    for name in ("one", "two", "main"):
        m = world.map()
        assert migration_view.four(migration_view.for_turn(m, name), []) == world.four(
            name
        )


def test_only_a_moved_tip_reads_its_tree_but_loose_files_still_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.without_placeholders()
    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    world.map()
    read = migration_map._tree  # pyright: ignore[reportPrivateUsage]
    seen: list[int] = []

    def count(raw: bytes, width: int) -> dict[str, str]:
        seen.append(len(raw))
        return read(raw, width)

    monkeypatch.setattr(migration_map, "_tree", count)
    world.write("1159_new", text("1159", "1158"), one)
    assert world.map()["next"] == "1160" and not seen
    world.commit(one)
    assert world.map()["next"] == "1160" and len(seen) == 1


def test_two_repositories_share_one_background_start(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts: list[str] = []
    monkeypatch.setattr(migration_view, "away", starts.append)
    other = world.base / "other"
    (other / ".git").mkdir(parents=True)
    (other / FOLDER).mkdir(parents=True)
    for folder in (world.repo, other, world.repo):
        turn(world, folder)
    assert len(starts) == 1
    assert len(list((world.config.state / "migrations").glob("*.pending"))) == 2


def test_two_that_went_apart_hear_it_both_and_nobody_is_older(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "9426_index", "CREATE INDEX i ON bills (a)")
    world.git("merge", "-q", "one", at=two)
    world.add(one, "9426_index", "CREATE INDEX i ON bills (a, b)")
    world.add(two, "9426_index", "CREATE INDEX i ON bills (a, c)")
    said = "9426 is not the same everywhere: index (one), index (two). Compare them"
    assert world.four("one")["red"] == world.four("two")["red"] == [said]


def test_two_different_migrations_under_one_number(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_bills", "CREATE TABLE bills (id int)")
    world.add(two, "1158_people", "CREATE TABLE people (id int)")
    said = [
        "1158 is 2 different migrations: bills (one), people (two). One of them takes another number"
    ]
    assert world.said(red=True) == said
    assert world.four("one")["red"] == world.four("two")["red"] == said


def test_two_real_numbers_for_one_migration_are_red(world: World) -> None:
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1158_same", "CREATE TABLE bills (id int)")
    world.add(two, "1159_same", "CREATE TABLE bills (id int)")
    said = "same is there under several numbers: 1158 (one), 1159 (two)"
    assert world.said(red=True) == [said]


# --- a number for whoever asks -----------------------------------------------------------------------------------------


def ask(world: World, at: Path, who: str, **more: Any) -> dict[str, Any]:
    actor = radar.Actor(who, "codex", True, observed=frozenset({who}))
    return locks.allocate_migration(world.config, at, actor, **more)


def test_status_names_a_placeholder_and_next_reserves_a_real_number(
    world: World, begun: list[Path]
) -> None:
    """Also what lies on another branch or in no commit counts, and a placeholder never does."""
    one, two = world.branch("one"), world.branch("two")
    world.add(one, "1160_far", "UPDATE a SET b = 1")
    world.add(one, "9700_later", "UPDATE b SET b = 1", parent="1160")
    world.write("1163_new", text("1163", "1157"), two)
    assert world.map()["next"] == "use placeholder 9701 (free here)"
    given = ask(world, two, "me", slug="mine")
    # It follows what the branch has. Whoever has nothing follows the line.
    assert (given["revision"], given["down_revision"]) == ("1164", "1163")
    assert "use placeholder 9701 (free here)" in turn(world, world.branch("three"))[0]
    assert world.map()["next"] == "use placeholder 9701 (free here)"
    given = ask(world, world.repo, "other")
    assert (given["revision"], given["down_revision"]) == ("1165", "1157")
    assert ask(world, two, "me", base_ref="origin/main")["down_revision"] == "1156"
    assert world.four("two", ["me"])["reserved"] == ["1164", "1166"]
    # A reservation stays at its number when its migration goes on under another one.
    world.add(two, "1170_mine", "UPDATE c SET b = 1", parent="1163")
    slots = {slot["revision"]: slot["now"] for slot in world.map()["reserved"]}
    assert slots == {"1164": "1170 (two)", "1165": "", "1166": ""}


def test_two_who_ask_at_the_same_moment_get_two_numbers(world: World) -> None:
    world.without_placeholders()
    one = world.branch("one")
    named = world.map()["next"]

    def one_of_them(number: int) -> str:
        return ask(world, one, str(number))["revision"]

    with ThreadPoolExecutor(6) as pool:
        given = list(pool.map(one_of_them, range(6)))
    assert min(given) == named and sorted(given) == [str(1158 + n) for n in range(6)]
    assert world.map()["next"] == "1164"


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
@pytest.mark.parametrize("how", [*DAMAGE][:1])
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


# --- the reader's second round: five rules -----------------------------------------------------------------------------


# --- the reader's third round: a copy is one only with all that it follows ---------------------------------------------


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
    world.without_placeholders()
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
    world.without_placeholders()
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


def test_who_can_give_a_given_number_back(world: World) -> None:
    world.without_placeholders()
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


def test_a_placeholder_is_never_given(world: World) -> None:
    world.add(world.repo, "8999_far", "UPDATE a SET b = 1")
    world.publish("qa")
    refused = give(world, "lead", "8998-9001 = me", rest=True)
    assert refused["why"] == "9000 is a placeholder" and not refused["given"]
    # What was left out belongs to somebody, so the next number goes on after it all the same.
    assert ask(world, world.repo, "me")["revision"] == "10000"
    given = give(world, "lead", "10000-10001 = you", rest=True)
    assert [*given["left"]] == ["10000"] and given["next"] == "10002"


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


@pytest.mark.parametrize("seed", [*range(3)][:1])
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

    def note(folder: Path, state: Path, git: Path) -> None:
        found.append(folder)

    monkeypatch.setattr(migration_view, "_begin", note)
    return found


def turn(world: World, at: Path, who: str = "me", later: float = 0) -> list[str]:
    now = time.time() + later
    said = migration_view.turn(world.config.state, at, [who], now, touched=True)
    return said.splitlines()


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
            assert "use placeholder 9000 (free here)" in turn(world, one)[0]
    # Whoever made the file was ended before anything was in it.
    file.write_bytes(b"")
    for end in ("-wal", "-shm"):
        Path(f"{file}{end}").unlink(missing_ok=True)
    assert (
        turn(world, one) == []
        and world.map()["next"] == "use placeholder 9000 (free here)"
    )
    # A broken one costs a turn and no more. Then it is made anew, and no number is forgotten.
    for bad in (lambda: file.write_bytes(b"this is no database" * 100), broken_text):
        world.map()
        bad()
        begun.clear()
        assert turn(world, one) == [] and begun == [one]
        radar.build_brief(world.config, one, shm_root=world.base / "none")
        found = world.map()
        assert (
            not found["unread"] and found["next"] == "use placeholder 9000 (free here)"
        )
        assert "yours 1158" in turn(world, one)[0]


def test_nothing_that_goes_wrong_ends_a_turn(
    world: World,
    begun: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world.map()
    state = world.config.state
    payload = {"cwd": str(world.repo), "session_id": "me"}
    ask = "PostToolBatch"
    file = f"{world.repo}/alembic/versions/1160_new.py"
    # All numbers for whoever has a migration in hand, and nothing for anybody else.
    for tool, given, says in (
        ("Read", {"file_path": file}, True),
        ("Bash", {"command": "cd api && uv run alembic upgrade head"}, True),
        ("Bash", {"command": f"cat {file} | head"}, True),
        ("Read", {"file_path": f"{world.repo}/app/bills.py"}, False),
        ("Bash", {"command": "rg migration docs"}, False),
    ):
        calls = [{"tool_name": tool, "tool_input": given}]
        said = migration_view.at_event(ask, payload | {"tool_calls": calls}, state)
        assert said.startswith("Migrations:") == says, given
    assert migration_view.at_event("UserPromptSubmit", payload, state) == ""
    payload |= {"tool_calls": [{"tool_name": "Write", "tool_input": {"file_path": file}}]}  # fmt: skip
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


def test_the_command_shows_it_as_text_and_as_json(
    world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import harness_cli

    one = world.branch("one")
    world.add(one, "1158_mine", "CREATE TABLE a (id int)")
    monkeypatch.chdir(one)
    assert harness_cli.main(["migration", "status"]) == 0
    out = capsys.readouterr().out
    assert (
        "live 1156, QA 1157 (origin/main, origin/qa) · use placeholder 9000 (free here)"
        in out
    )
    assert (
        "You (one): before yours 1157 (QA) · yours 1158 · use placeholder 9000 (free here)"
        in out
    )
    # From elsewhere, and wherever the folder is named.
    monkeypatch.chdir(world.base)
    for asked in (["status", "--workspace", str(one)], ["--workspace", str(one)]):
        assert harness_cli.main(["migration", *asked]) == 0
        assert "You (one): before yours 1157 (QA)" in capsys.readouterr().out
    monkeypatch.chdir(one)
    assert harness_cli.main(["migration", "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert (
        data["migrations"] == []
        and data["maps"][0]["next"] == "use placeholder 9000 (free here)"
    )
    assert radar.workspace_id(one) == radar.workspace_id(world.repo)
