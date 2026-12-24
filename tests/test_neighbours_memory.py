"""What the process that stays remembers instead of asking Git again. None of it may ever be wrong."""

import os
import random
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.test_neighbours import CODE, Machine, questions
from tests.test_neighbours import one as one

from harness_core import (
    migration_view,
    neighbours,
    neighbours_list,
    own_changes,
)
from harness_core.neighbours_look import Memory

LANGUAGES = "core.attributesFile=/nonexistent/x"


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> None:
    """No file is too young. The clock of the disk goes in steps, so `step` waits for the next one."""
    real = time.time_ns
    monkeypatch.setattr(time, "time_ns", lambda: real() + 10 * own_changes.YOUNG_NS)


def diffs() -> own_changes.Diffs:
    return {}


def step() -> None:
    time.sleep(0.02)


def same(one: Machine, at: Path, known: own_changes.Diffs) -> Any:
    """What is open there, which has to be the same with all that is remembered and with nothing."""
    store = one.root / ".git"
    found = own_changes.loose(at, LANGUAGES, store, known)
    assert found == own_changes.loose(at, LANGUAGES, store, {})
    return found


def writes(path: Path, text: str) -> None:
    """Other content with the same time. Where it is as long as before, only the disk itself knows better."""
    before = path.stat()
    path.write_text(text)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def test_whatever_happens_what_is_remembered_is_what_git_says(
    one: Machine, later: None
) -> None:
    at, known, memory = one.thread("alpha"), diffs(), Memory()
    pick = random.Random(7)
    (at / "two.py").write_text(CODE)
    (at / "a b.py").write_text(CODE)
    one.git("add", "-A", at=at)
    one.git("commit", "-qm", "files", at=at)
    names = ["app.py", "two.py", "a b.py"]

    def edits() -> None:
        path, n = at / pick.choice(names), pick.randrange(10)
        if path.exists():
            old = pick.choice(("found = 0", "found = 1", "found += row"))
            writes(path, path.read_text().replace(old, old[:-1] + str(n)))
        else:
            path.write_text(CODE)

    def goes() -> None:
        (at / pick.choice(names)).unlink(missing_ok=True)

    def takes() -> None:
        path = at / pick.choice(names)
        if path.exists():
            path.chmod(pick.choice((0o644, 0o755)))

    def git(*args: str) -> Callable[[], object]:
        return lambda: one.git(*args, at=at)

    def forth() -> None:
        # To where the branch was before it jumped.
        if (one.root / ".git/worktrees/alpha/ORIG_HEAD").exists():
            how = pick.choice(("--soft", "--mixed"))
            one.git("reset", "-q", how, "ORIG_HEAD", at=at)

    def commits() -> None:
        one.git("commit", "-qa", "--allow-empty", "-m", str(pick.random()), at=at)

    def base() -> None:
        # The line goes on with something else, and the branch is put on top of it.
        one.git("commit", "-q", "--allow-empty", "-m", str(pick.random()))
        one.git("reset", "-q", "--hard", at=at)
        one.git("rebase", "-q", "main", at=at)

    def publishes() -> None:
        where = pick.choice(("main", "alpha~1"))
        one.git("update-ref", "refs/remotes/origin/main", where)

    def tidies() -> None:
        one.git("reflog", "expire", "--expire=now", "--all")
        one.git("gc", "-q", "--prune=now")
        (one.root / ".git/worktrees/alpha/ORIG_HEAD").unlink(missing_ok=True)

    def side() -> None:
        # A branch of its own, joined again.
        one.git("commit", "-q", "--allow-empty", "-m", str(pick.random()))
        one.git("reset", "-q", "--hard", at=at)
        one.git("merge", "-q", "--no-edit", "-m", "joined", "main", at=at)

    commits()
    ways = [edits] * 8 + [commits] * 4 + [goes, takes, base, publishes, tidies, side]
    ways += [
        forth,
        git("add", "-A"),
        git("reset", "-q"),
        git("commit", "-q", "--amend", "-a", "--allow-empty", "-m", "anew"),
        git("reset", "-q", "--soft", "HEAD~1"),
    ]
    open_ = remembered = 0
    for _ in range(90):
        step()
        pick.choice(ways)()
        open_ += len(same(one, at, known))
        tips = [one.git("rev-parse", "refs/remotes/origin/main")]
        heads = [one.git("rev-parse", name) for name in ("main", "alpha")]
        remembered += (
            str(one.root) in memory.open and memory.open[str(one.root)][0] == tips
        )
        found = memory.commits(one.root, heads, tips)
        assert found == own_changes.commits(one.root, {*heads}, tips)
        turn = {oid: n for n, oid in enumerate(found)}
        assert all(
            turn[oid] < turn.get(parent, len(turn))
            for oid, commit in found.items()
            for parent in commit.parents
        ), "a commit after its parent"
    assert open_ > 30 and remembered > 60


def test_only_what_has_changed_is_asked_for(
    one: Machine, later: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = one.thread("alpha")
    names = [f"f{n}.py" for n in range(own_changes.FEW + 20)]
    for name in names:
        (at / name).write_text(CODE)
    one.git("add", "-A", at=at)
    one.git("commit", "-qm", "files", at=at)
    for name in names:
        (at / name).write_text(CODE.replace("found = 0", "found = 5"))
    known: own_changes.Diffs = {}
    named, real = list[int](), own_changes.ask

    def ask(repo: Path, *args: str, data: bytes = b"") -> str:
        if "diff" in args:
            named.append(len(args) - 1 - args.index("--"))
        return real(repo, *args, data=data)

    monkeypatch.setattr(own_changes, "ask", ask)

    def asks() -> list[int]:
        named.clear()
        own_changes.loose(at, LANGUAGES, one.root / ".git", known)
        return [*named]

    step()
    assert asks() == [0], "all of them at once"
    assert asks() == [], "nothing has happened"
    writes(at / "f7.py", CODE.replace("found = 0", "found = 6"))
    assert asks() == [1]
    # Who throws a change away and makes another one is asked for again, and nobody remembers the first one.
    one.git("checkout", "-q", "f8.py", at=at)
    assert asks() == []
    assert "f8.py" not in known[at][1]


def test_a_file_in_a_conflict_and_one_with_a_name_like_an_option(
    one: Machine, later: None
) -> None:
    at, known = one.thread("alpha"), diffs()
    for name in (":!app.py", "-U5", "*.py"):
        (at / name).write_text(CODE)
    one.git("add", "-A", at=at)
    one.git("commit", "-qm", "names", at=at)
    for folder, new in ((at, "found = 5"), (one.root, "found = 6")):
        one.edits(folder, "found = 0", new)
        one.commits(folder)
    with pytest.raises(AssertionError):
        one.git("merge", "main", at=at)
    step()
    assert [*same(one, at, known)] == ["app.py"]
    for name in (":!app.py", "-U5", "*.py"):
        writes(at / name, CODE.replace("found = 1", "found = 7"))
    found = same(one, at, known)
    assert found.keys() == {"app.py", ":!app.py", "-U5", "*.py"}
    assert [*found["*.py"][1]] == ["other"]


def test_the_second_edit_in_one_step_of_the_clock_is_seen(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some disks only know the second in which a file was written."""
    at, real = one.thread("alpha"), Path.lstat

    def coarse(path: Path) -> Any:
        got, second = real(path), 1_000_000_000
        return SimpleNamespace(
            st_ino=got.st_ino,
            st_size=got.st_size,
            st_mtime=int(got.st_mtime),
            st_mtime_ns=got.st_mtime_ns // second * second,
            # All that is done in this test falls into one second.
            st_ctime_ns=began // second * second,
        )

    began, known = time.time_ns(), diffs()
    monkeypatch.setattr(Path, "lstat", coarse)
    (at / "app.py").write_text(CODE.replace("found = 0", "found = 5"))
    first = own_changes.loose(at, LANGUAGES, one.root / ".git", known)
    writes(at / "app.py", CODE.replace("found = 1", "found = 5"))
    second = own_changes.loose(at, LANGUAGES, one.root / ".git", known)
    assert [*first["app.py"][1]] == ["total"] and [*second["app.py"][1]] == ["other"]


@pytest.mark.parametrize("how", ["--soft", "--mixed"])
def test_a_branch_that_jumps_back_opens_what_was_committed(
    one: Machine, later: None, how: str
) -> None:
    """Nobody touches the file for that, and with `--mixed` it is called the same as before."""
    at, known = one.thread("alpha"), diffs()
    one.edits(at, "found = 0", "found = 5")
    one.commits(at)
    one.edits(at, "found = 1", "found = 6")
    step()
    assert [*same(one, at, known)["app.py"][1]] == ["other"]
    one.git("reset", "-q", how, "HEAD~1", at=at)
    assert [*same(one, at, known)["app.py"][1]] == ["total", "other"]


def test_a_file_that_leaves_the_index_is_deleted_for_git(
    one: Machine, later: None
) -> None:
    """Nobody touches it, and as an ignored one `status` does not name it as a new one either."""
    at, known = one.thread("alpha"), diffs()
    writes(at / "app.py", CODE.replace("found = 0", "found = 5"))
    (one.root / ".git/info/exclude").write_text("app.py\n")
    step()
    assert [*same(one, at, known)["app.py"][1]] == ["total"]
    one.git("rm", "-q", "--cached", "app.py", at=at)
    assert [*same(one, at, known)["app.py"][1]] != ["total"]
    one.git("reset", "-q", at=at)
    assert [*same(one, at, known)["app.py"][1]] == ["total"]


def test_a_folder_that_went_and_came_again_is_another_one(
    one: Machine, later: None
) -> None:
    at, known = one.thread("alpha"), diffs()
    when = 1_790_000_100
    for old, place in (("found = 0", "total"), ("found = 1", "other")):
        one.edits(at, old, "found = 5", when=when)
        step()
        assert [*same(one, at, known)["app.py"][1]] == [place]
        shutil.rmtree(at)
        one.git("worktree", "prune")
        step()
        one.git("worktree", "add", "-q", str(at), "alpha")


def test_what_git_calls_a_place_is_asked_again_with_new_rules(
    one: Machine, later: None
) -> None:
    at, known = one.thread("alpha"), diffs()
    (at / "sub").mkdir()
    (at / "sub/app.py").write_text(CODE)
    one.git("add", "-A", at=at)
    one.git("commit", "-qm", "more", at=at)
    writes(at / "sub/app.py", CODE.replace("found = 0", "found = 5"))
    step()
    same(one, at, known)
    inside = at / ".gitattributes", at / "sub/.gitattributes"
    for rules in (*inside, one.root / ".git/info/attributes"):
        before = own_changes.loose(at, LANGUAGES, one.root / ".git", known)
        rules.parent.mkdir(exist_ok=True)
        rules.write_text("*.py -diff\n")
        step()
        assert same(one, at, known)["sub/app.py"] != before["sub/app.py"], rules
        rules.unlink()
        step()
        assert same(one, at, known)["sub/app.py"] == before["sub/app.py"]


def test_rules_that_somebody_is_just_writing_are_not_trusted(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is old enough by then, and the rules are not."""
    at, known = one.thread("alpha"), diffs()
    monkeypatch.setattr(own_changes, "YOUNG_NS", 500_000_000)
    (at / "app.py").write_text(CODE.replace("found = 0", "found = 5"))
    time.sleep(0.6)
    for rules, place in (("*.py -diff\n", ""), ("*.py  diff\n", "total")):
        (one.root / ".git/info/attributes").write_text(rules)
        found = own_changes.loose(at, LANGUAGES, one.root / ".git", known)
        assert place in found["app.py"][1], rules


def test_a_clock_that_was_set_ends_all_that_goes_by_time(
    one: Machine, later: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    at, now = one.thread("alpha"), time.time()
    one.edits(at, "found = 0", "found = 5")
    one.commits(at)
    one.edits(at, "found = 1", "found = 6")
    step()
    one.look(now)
    asked = questions(monkeypatch)
    one.ask(at)
    one.look(now + 1)
    assert "status" in asked and "diff" not in asked
    assert one.memory.logs and one.memory.diffs
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() - 3600)
    neighbours.wants(one.config.state, str(at), now)
    one.look(now + 2)
    assert "diff" in asked
    # A clock that is only put right a little does not count.
    asked.clear()
    monkeypatch.setattr(time, "time", lambda: real() - 3600.5)
    neighbours.wants(one.config.state, str(at), now)
    one.look(now + 3)
    assert "status" in asked and "diff" not in asked


def test_many_open_commits_are_not_listed_again_for_one_more(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = one.thread("alpha")
    for n in range(20):
        one.git("commit", "-q", "--allow-empty", "-m", str(n), at=at)
    memory, tips = Memory(), [one.git("rev-parse", "main")]
    read, real = list[int](), own_changes._read  # pyright: ignore[reportPrivateUsage]

    def counted(*args: Any, **more: Any) -> Any:
        found = real(*args, **more)
        read.append(len(found))
        return found

    monkeypatch.setattr(own_changes, "_read", counted)

    def all_() -> int:
        head = one.git("rev-parse", "HEAD", at=at)
        return len(memory.commits(one.root, [head, ""], tips))

    assert all_() == 20 and read == [20]
    one.git("commit", "-q", "--allow-empty", "-m", "more", at=at)
    assert all_() == 21 and read == [20, 1]
    one.git("reset", "-q", "--hard", "HEAD~5", at=at)
    assert all_() == 16 and read == [20, 1], "all of them are known"
    # What the branch had is thrown away, and with it what Git would leave out.
    one.git("commit", "-q", "--allow-empty", "--amend", "-m", "anew", at=at)
    one.git("reflog", "expire", "--expire=now", "--all")
    one.git("gc", "-q", "--prune=now")
    assert all_() == 16 and read == [20, 1, 16]
    tips = [one.git("rev-parse", "HEAD~4", at=at)]
    assert all_() == 4 and read == [20, 1, 16, 4], "the line has moved"


def test_of_two_copies_in_a_branch_the_last_one_counts(one: Machine) -> None:
    """Whichever of them Git names first."""
    at = one.thread("alpha")
    one.edits(at, "found = 0", "found = 5")
    first = one.commits(at, when=time.time() - 100)
    one.git("revert", "--no-edit", first, at=at)
    one.git("cherry-pick", first, at=at)
    last = one.git("rev-parse", "HEAD", at=at)
    one.look()
    with neighbours.writing(one.config.state) as db:
        name = f"repo:{one.root / '.git'}"
        its = migration_view.kept(db, name)[name]["own"][str(at)].values()
    oids = {oid for _, oid, _ in its}
    assert last in oids and first not in oids


def test_what_is_over_costs_nothing_until_it_begins_again(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What was told is kept for a week. After a few days that is by far the most."""
    a, b = one.thread("alpha"), one.thread("beta")
    one.look()
    now = time.time()
    for at, new in ((a, "found = 5"), (b, "found = 6")):
        one.edits(at, "found = 0", new, when=now + 5)
    one.look(now + 10)
    assert "beta" in one.told("alpha") and "alpha" in one.told("beta")
    # One of them takes it back, and many others have done so before.
    one.edits(b, "found = 6", "found = 0", when=now + 20)
    one.look(now + 25)
    with neighbours.writing(one.config.state) as db:
        assert {row[0] for row in db.execute("SELECT settled FROM told")} == {2}
        db.execute(
            """INSERT INTO told SELECT 'mcp:alpha', peer, 'other' || value, since, latest, ?, 2, '{}'
               FROM told, json_each(?) WHERE me = 'mcp:alpha'""",
            (now, str([*range(1000)])),
        )
        db.execute("UPDATE told SET at = ? WHERE thing = 'other7'", (now - 8 * 86_400,))
    read, real = list[object](), neighbours_list._Told  # pyright: ignore[reportPrivateUsage]

    def counted(*said: Any) -> Any:
        if len(said) > 1:
            read.append(said)
        return real(*said)

    monkeypatch.setattr(neighbours_list, "_Told", counted)
    one.edits(a, "found = 1", "found = 7", when=now + 30)
    one.look(now + 35)
    assert not read
    monkeypatch.undo()
    with neighbours.writing(one.config.state) as db:
        left = {row[0] for row in db.execute("SELECT thing FROM told")}
    assert "other7" not in left and len(left) == 1000, "a week is over"
    # The same again is nothing new for anybody.
    one.edits(b, "found = 0", "found = 6", when=now + 40)
    one.look(now + 45)
    assert not one.told("alpha") and not one.told("beta")
    assert one.seen("alpha")["overlaps"][0]["told"]


@pytest.mark.parametrize(
    "way", ["over", "at once", "twice", "both", "both back", "both unread", "circle"]
)
def test_whoever_was_told_of_a_thread_is_not_told_again_once_it_has_moved(
    tmp_path: Path, way: str
) -> None:
    state, now = tmp_path / "state", time.time()
    about = dict(title="B", project="p", branch="b", parent="", ticket="")
    about |= dict(state="running", folder="/x")
    thread = {**about, "last": now, "finished": False, "own": True, "repos": ["r"]}
    a, b, c = "here\tmcp:a", "other\tmcp:b", "third\tmcp:c"
    if way == "both back":
        b, c = c, b

    def look(at: float, open_: list[str], changed: list[str], **moved: str) -> None:
        """A look, if these are open and have changed the same place just now."""
        with neighbours.writing(state) as db:
            for machine in ("here", "other", "third"):
                row = machine, machine, now, now + at
                db.execute("INSERT OR REPLACE INTO machines VALUES(?, ?, ?, ?)", row)
                mine = [one[len(machine) + 1 :] for one in open_ if machine in one]
                left = {"other": "mcp:b", "third": "mcp:c"}
                to = {left[machine]: moved[machine]} if machine in moved else {}
                said = dict(threads=dict.fromkeys(mine, thread), moved=to, heard={})
                did = {"keys": {}, "loose": {"app.py": {"f": now + at}}}
                people = {one: did for one in changed if machine in one}
                repo = dict(id="r", name="repo", people=people, published=[])
                rest: dict[str, Any] = dict(lines={}, unread=[], trouble="")
                parts = {"threads": {**said, **rest}, "repo:r": repo}
                neighbours_list.say(db, machine, parts, now + at)
            neighbours_list.keep(db, now + at, here={"id": "here"})
            neighbours_list.compare(db, state, "here", now + at + 1)

    def news(at: float) -> str:
        return neighbours.news(state, ["mcp:a"], now + at)

    look(5, [a, b], [a, b])
    if way != "both unread":
        assert "app.py" in news(7)
    if way in ("over", "twice", "circle"):
        look(10, [a, b], [a])
    if way == "circle":
        # Nobody can say where it is now. That ends, and what comes of it is said.
        look(20, [a, b, c], [a, b, c], other=c, third=b)
        assert "app.py" in news(22)
        return
    now_at, moved = c, {b.partition("\t")[0]: c}
    if way == "twice":
        now_at = "third\tmcp:d"
        moved["third"] = now_at
    if way.startswith("both"):
        # Somebody has heard of its new machine before anybody has said that it has moved.
        with neighbours.writing(state) as db:
            db.execute(
                """INSERT INTO told SELECT me, ?, thing, since, latest, 0, 0, said FROM told WHERE peer = ?""",
                (c, b),
            )
    else:
        look(15, [a, now_at], [a], **moved)
    look(20, [a, now_at], [a, now_at], **moved)
    assert ("app.py" in news(22)) == (way == "both unread"), "it knows that already"
    look(25, [a, now_at], [a, now_at], **moved)
    with neighbours.writing(state) as db:
        ask = "SELECT peer, at > 0 FROM told WHERE settled < 2"
        assert db.execute(ask).fetchall() == [(now_at, 1)]
