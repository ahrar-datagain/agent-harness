"""What a history has is decided by the parents of the commits, and by no date.

What Git leaves out of a history (`^x`, `a..b`, `--not`) goes by the dates. After a clock that was
behind it stops too early, and names commits that are there. So most tests here tell the same story
twice, once with a clock that is right, and both have to end the same.
"""

import os
import random
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from tests.check_who_has import ACTOR, Day
from tests.test_close_parity import config as config

from harness_core import (
    candidate,
    land,
    move_code,
    parity,
    paths,
    radar,
    unit_board,
    work,
    work_scope,
)
from harness_core.errors import HarnessError
from harness_core.leak.repository import git, lines

BEHIND = pytest.mark.parametrize(
    "behind", [0, 9_999], ids=["right clock", "clock behind"]
)


@pytest.fixture
def day(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Day:
    monkeypatch.setenv("T3CODE_THREAD_ID", ACTOR.thread_id)
    return Day(config, tmp_path)


def go_on(day: Day, behind: int) -> str:
    """Nine more commits on the line, by a clock that is so many seconds behind. Returns the last one."""
    right = day.clock
    day.clock = (when - behind for when in right)
    for _ in range(9):
        day.commit(day.root, f"after-{len(list(day.root.iterdir()))}")
    day.clock = right
    day.publish(line := day.head(day.root))
    return line


def merged(day: Day, behind: int) -> tuple[str, str, str]:
    """A commit is published. A branch that has it makes one of its own, and takes the line in.

    Returns the published commit, the line and the tip of the branch, which has two commits more.
    """
    old = day.commit(day.root, "old")
    there = day.folder("b1")
    line = go_on(day, behind)
    day.commit(there, "mine")
    day.git(there, "merge", "-q", "--no-ff", "--no-edit", "main")
    return old, line, day.head(there)


def named(day: Day, tip: str, line: str) -> list[str]:
    """What Git says by itself."""
    return day.git(day.root, "rev-list", tip, "^" + line).split()


@BEHIND
def test_what_a_branch_has_and_the_line_lacks(day: Day, behind: int) -> None:
    old, line, tip = merged(day, behind)
    # If Git ever gets this right by itself, the stories in here prove nothing any more.
    assert (old in named(day, tip, line)) is bool(behind)
    mine = day.git(day.root, "rev-parse", f"{tip}^1")
    assert parity.outside(day.root, [tip], [line]) == {tip: [mine, line], mine: [old]}
    assert parity.outside(day.root, [old, line], [line, tip]) == {}
    assert parity.outside(day.root, [line], [tip]) == {}
    assert parity.reached(day.root, line, {old, mine, tip}) == {old}


@BEHIND
def test_a_checkout_lacks_and_has_more_only_what_it_really_does(
    day: Day, behind: int
) -> None:
    _, line, tip = merged(day, behind)
    there = day.folder("b2")

    def told() -> tuple[int, int, int]:
        """How far the root is ahead of the line and behind it, and how far this folder is behind."""
        row = parity.leftovers_snapshot(day.config, there)["repos"][0]
        return row["ahead"], row["behind"], row["here"]["behind"]

    day.git(day.root, "merge", "-q", "--ff-only", "b1")
    assert told() == (2, 0, 0)
    day.publish(tip)
    assert told() == (0, 0, 2)
    day.git(day.root, "checkout", "-qB", "main", line)
    assert told() == (0, 2, 2)
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs:
        assert parity.ahead_behind(day.root, line, line) == (0, 0)
    assert runs.call_count == 1


@BEHIND
def test_a_fix_that_was_taken_back_and_made_again_is_not_on_the_line(
    day: Day, behind: int
) -> None:
    """It was on the line before the branch began. A merge has brought that commit along once more."""
    fix = day.commit(day.root, "item", "with the fix")
    side = day.folder("side")
    day.git(day.root, "revert", "--no-edit", fix)
    go_on(day, behind)
    again = day.folder("again")
    day.commit(again, "item", "with the fix")
    day.commit(side, "other")
    day.git(day.root, "merge", "-q", "--no-ff", "--no-edit", "side")
    line, tip = day.head(day.root), day.head(again)
    assert parity.patch_matches(day.root, line, {tip}) == set()
    # Once somebody has picked it onto the line, it is there.
    day.git(day.root, "cherry-pick", tip)
    line = day.head(day.root)
    assert line != tip
    assert parity.patch_matches(day.root, line, {tip}) == {tip}


@BEHIND
def test_the_board_counts_only_what_the_line_lacks(day: Day, behind: int) -> None:
    old, line, tip = merged(day, behind)
    day.git(day.root, "branch", "published", old)

    def told() -> list[int]:
        """How far the root is ahead of the line and behind it, and how far each branch is ahead."""
        board = unit_board.observe(day.config, day.root)
        (header,) = board["repos"]
        assert not header["warnings"]
        units = {row["branch"]: row["ahead"] for row in board["units"]}
        return [header["ahead"], header["behind"], units["published"], units["b1"]]

    assert told() == [0, 0, 0, 2]
    day.publish(tip)
    assert told() == [0, 2, 0, 0]
    day.publish(line)
    day.git(day.root, "merge", "-q", "--ff-only", "b1")
    assert told() == [2, 0, 0, 0]


@BEHIND
def test_a_branch_lands_whatever_a_clock_said(day: Day, behind: int) -> None:
    day.commit(day.root, "old")
    there = day.folder("b1")
    line = go_on(day, behind)
    mine = day.commit(there, "mine")
    comes = land.plan(day.root, line, mine)
    assert comes.linear and [commit for commit, _ in comes.commits] == [mine]
    assert comes.behind == 9
    day.land("b1")


@BEHIND
def test_a_landing_counts_only_what_the_root_really_has_more(
    day: Day, behind: int
) -> None:
    _, line, tip = merged(day, behind)
    late = day.commit(day.folder("late", line), "late")
    assert land.plan(day.root, tip, late).behind == 2


@BEHIND
@pytest.mark.parametrize("record", ["of now", "of an older version"])
def test_a_landing_did_not_bring_what_was_there_before_it(
    day: Day, behind: int, record: str
) -> None:
    """The branch lands twice, and in between it takes in one that began before all that."""
    old = day.commit(day.root, "old")
    day.commit(day.folder("side"), "aside")
    go_on(day, behind)
    there = day.folder("b1")
    day.commit(there, "mine")
    day.land("b1")
    if record == "of an older version":
        # That one has only its short list, and it does not say where the root stood before.
        with radar.open_db(day.config, day.root, write=True) as db:
            db.execute("DELETE FROM landed")
    day.git(there, "merge", "-q", "--no-edit", "side")
    day.land("b1")
    day.git(day.root, "revert", "--no-edit", old)
    report = land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)
    assert report["ok"] and not [x for x in report["warnings"] if "took back" in x]


@BEHIND
def test_a_refused_close_names_nothing_that_is_published(day: Day, behind: int) -> None:
    """The item goes on from a branch that has taken the line in, and nobody has published it."""
    merged(day, behind)
    there = day.at / "b1"
    day.start(there, "EX-1")
    day.commit(there, "item", "the work")
    day.submit(there, "EX-1")
    day.publish(day.head(day.root))
    closed = work.done_work(day.config, day.root, ACTOR, work_id="EX-1")
    said = str(closed["reasons"])
    assert not closed["ok"] and "add mine" in said
    assert "add old" not in said and "at first" not in said


def around(day: Day) -> Path:
    """Another repository that has this one as its submodule, as it is published now."""
    at = day.at / "around"
    git(day.at, "init", "-q", str(at))
    git(at, "config", "user.name", "Writer")
    git(at, "config", "user.email", "writer@example.org")
    file = ("-c", "protocol.file.allow=always")
    day.git(at, *file, "submodule", "--quiet", "add", str(day.root), "sub")
    day.git(at, "commit", "-qm", "with it")
    return at


@BEHIND
def test_an_older_commit_of_a_submodule_is_neither_new_nor_unknown(
    day: Day, behind: int
) -> None:
    first = day.head(day.root)
    old = day.commit(day.root, "old")
    now = go_on(day, behind)
    at = around(day)
    line, inside = day.head(at), at / "sub"
    # It is only behind, so nobody has changed it here.
    day.git(inside, "checkout", "-q", old)
    part = work_scope.Part("sub", inside, now, ["item"], [])
    said = work_scope._submodule(inside, now, part)  # pyright: ignore[reportPrivateUsage]
    assert said == ("behind", [])
    # And whoever closes an item by it hears nothing: the line names a later one.
    day.git(inside, "checkout", "-q", first)
    day.git(at, "commit", "-qam", "another one")
    asked = (at, at.name, ["sub/item"], day.head(at), line, {"sub": old}, [at])
    assert [*work_scope._unshared(*asked)] == []  # pyright: ignore[reportPrivateUsage]


@BEHIND
def test_a_published_source_is_nobodys_open_work(day: Day, behind: int) -> None:
    old, line, tip = merged(day, behind)
    mine = day.git(day.root, "rev-parse", f"{tip}^1")
    graph, published = candidate._ancestry(  # pyright: ignore[reportPrivateUsage]
        day.root, line, {old, tip}, [], set()
    )
    assert (graph.keys(), published) == ({tip, mine}, {old})


@BEHIND
def test_a_move_leaves_nothing_behind_that_was_pushed(day: Day, behind: int) -> None:
    old = day.commit(day.root, "old")
    there = day.folder("b1")
    line = go_on(day, behind)
    # The folder has been at both of these commits, and the line has them.
    day.git(there, "merge", "-q", "--ff-only", "main")
    row = {"path": there, "name": "repo", "named": list[str]()}
    row |= dict.fromkeys(("commit", "open", "staged"), line)
    assert move_code.stays(row, []) == []
    at = around(day)
    day.git(at / "sub", "branch", "earlier", old)
    found = move_code._open_work(at, day.head(at))  # pyright: ignore[reportPrivateUsage]
    assert found.keys() == {"open", "staged"}


def branches(day: Day, number: int, base: str) -> list[str]:
    """So many branches with a commit of their own, all of them made on this one. Returns their tips."""
    said = "".join(
        f"commit refs/heads/x{n}\ncommitter Writer <w@example.org> 1900000000 +0000\n"
        f"data 4\ntest\nfrom {base}\nM 100644 inline x{n}\ndata 1\nx\n\n"
        for n in range(number)
    )
    git(day.root, "fast-import", "--quiet", data=said.encode())
    form = "--format=%(objectname)"
    return day.git(day.root, "for-each-ref", form, "refs/heads/x*").split()


@BEHIND
@pytest.mark.parametrize("number", [1, 1_000])
def test_a_thousand_branches_take_as_many_questions_as_one(
    day: Day, behind: int, number: int
) -> None:
    old = day.commit(day.root, "old")
    line = go_on(day, behind)
    tips = branches(day, number, old)
    assert len(tips) == number
    assert (old in named(day, tips[0], line)) is bool(behind)
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs:
        found = parity.outside(day.root, tips, [line])
    assert found == {tip: [old] for tip in tips}
    # Git's own answer, and either the lowest ones compared or the whole history. Both, if one was wrong.
    assert runs.call_count == (3 if behind else 2)
    published = day.git(day.root, "rev-list", "-9", line).split()
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs:
        assert parity.outside(day.root, published, [line]) == {}
    assert runs.call_count == 1
    with patch.object(parity, "read", wraps=parity.read) as asked:
        assert len(parity.outside(day.root, [line], tips)) == 9
    # To compare each with all others takes Git much longer than to read a history, if there are a thousand.
    last = "merge-base" if number == 1 else "rev-list"
    assert [call.args[1] for call in asked.call_args_list] == ["rev-list", last]


def forget(day: Day, commit: str) -> None:
    """Git loses this commit. That happens when several threads fetch at once."""
    (day.root / ".git/objects" / commit[:2] / commit[2:]).unlink()


@pytest.mark.parametrize("number", [1, 100])
@pytest.mark.parametrize("how", ["commit", "tag", "name"])
def test_a_commit_that_is_left_out_itself_is_there(
    day: Day, number: int, how: str
) -> None:
    """Git never names such a one. But whoever asks can have the commits from somewhere else."""
    line = day.head(day.root)
    first, *more = branches(day, number, line)
    day.git(day.root, "tag", "-am", "a tag", "v1", first)
    names = {"commit": first, "tag": day.git(day.root, "rev-parse", "v1"), "name": "v1"}
    above = {one: [line] for one in (first, *more)}
    assert parity.overlooked(day.root, above, [names[how]]) == {first}
    assert parity.overlooked(day.root, above, [line, names[how]]) == {first}
    below = {first: [line], line: list[str]()}
    assert parity.overlooked(day.root, below, [names[how]]) == {first, line}


def test_two_lines_of_which_one_has_the_other_take_no_read_of_the_history(
    day: Day,
) -> None:
    """Most repositories have two, and the map of migrations gives both."""
    older = day.head(day.root)
    line = go_on(day, 0)
    (tip,) = branches(day, 1, line)
    with patch.object(parity, "read", wraps=parity.read) as asked:
        assert parity.outside(day.root, [tip], [line, older]) == {tip: [line]}
    said = [call.args[1] for call in asked.call_args_list]
    assert said == ["rev-list", "merge-base", "merge-base"]


@pytest.mark.parametrize("number", [1, 100])
@pytest.mark.parametrize("lost", ["far below", "between"])
def test_an_error_never_says_that_nothing_was_overlooked(
    day: Day, number: int, lost: str
) -> None:
    first = day.head(day.root)
    day.commit(day.root, "second")
    old = day.commit(day.root, "old")
    line = go_on(day, 9_999)
    # These begin at the line, so the dates mislead nobody.
    tips = branches(day, number, line)
    if lost == "far below":
        forget(day, first)
        assert parity.outside(day.root, tips, [line]) == {tip: [line] for tip in tips}
        return
    above = {tip: [line] for tip in tips} | {old: []}
    forget(day, day.git(day.root, "rev-parse", f"{line}~3"))
    with pytest.raises(HarnessError):
        parity.overlooked(day.root, above, [line])
    with pytest.raises(HarnessError):
        parity.outside(day.root, tips, ["1" * 40])


def test_a_history_that_was_fetched_in_part_ends_where_git_ends_it(day: Day) -> None:
    old, line, tip = merged(day, 9_999)
    clone = day.at / "clone"
    how = ("--depth=3", "--no-single-branch", f"file://{day.root}", str(clone))
    git(day.at, "clone", "-q", *how, env={**os.environ})
    found = parity.outside(clone, [tip], [line])
    # What of it was published lies further back than what is here, on one of two ways. Git cannot know that.
    assert tip in found and line not in found
    assert parity.outside(clone, [line], [tip]) == {}
    assert old in found


@pytest.mark.parametrize("how", ["replaced", "grafted"])
def test_nobody_puts_a_commit_on_the_line_by_hand(day: Day, how: str) -> None:
    line, there = day.head(day.root), day.folder("b1")
    mine = day.commit(there, "mine")
    more = day.commit(day.root, "more")
    day.publish(more)
    patch_ids = getattr(parity, "_patch_ids")
    patch_of_it = patch_ids(day.root, [more])
    # Whoever asks Git by hand is now told that the line was made on top of this commit.
    if how == "replaced":
        day.git(day.root, "replace", "--graft", more, mine)
    else:
        (day.root / ".git/info").mkdir(exist_ok=True)
        (day.root / ".git/info/grafts").write_text(f"{more} {mine}\n")
    by_hand = ("git", "-C", str(day.root), "rev-list", mine, "^" + more)
    ours = ("GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE")
    env = {k: v for k, v in os.environ.items() if k not in ours}
    assert not subprocess.run(by_hand, env=env, capture_output=True, check=True).stdout
    assert parity.outside(day.root, [mine], [more]) == {mine: [line]}
    assert parity.reached(day.root, more, {mine, line}) == {line}
    assert patch_ids(day.root, [more]) == patch_of_it
    # A move takes the commit along, and a landing brings it.
    row = {"path": there, "name": "repo", "named": list[str]()}
    row |= dict.fromkeys(("commit", "open", "staged"), mine)
    file = day.at / "bundle"
    assert move_code.pack(row, {"refs": [more]}, "refs/harness-move/x", file)[0]
    assert mine in day.git(day.root, "bundle", "list-heads", str(file))
    assert land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)["applied"]
    assert (day.root / "mine").exists() and (day.root / "more").exists()


def test_in_any_history_with_any_dates_the_parents_alone_decide(day: Day) -> None:
    """In each of forty histories a few people work side by side, and each has a clock of their own."""
    chance, said = random.Random(7), ""
    parents, ends = dict[int, list[int]](), list[list[int]]()
    for _ in range(40):
        clocks = [0, 90_000, chance.choice([0, 90_000])][: chance.choice([2, 2, 3])]
        last = [len(parents) + 1] * len(clocks)
        for step in range(60):
            number, who = len(parents) + 1, chance.randrange(len(clocks))
            # Now and then somebody takes in what another one has.
            taken = [chance.choice(last)] if chance.random() < 0.05 else []
            parents[number] = [*dict.fromkeys([last[who], *taken])] if step else []
            last[who] = number
            when = 1_700_000_000 + step * 60 - (clocks[who] if step else 0)
            links = zip(("from", "merge"), parents[number], strict=False)
            said += (
                f"commit refs/heads/b{number}\nmark :{number}\n"
                f"committer Writer <w@example.org> {when} +0000\ndata 1\nx\n"
            )
            said += "".join(f"{how} :{one}\n" for how, one in links) + "\n"
        ends.append(last)
    marks = day.at / "marks"
    how = ("fast-import", "--quiet", f"--export-marks={marks}")
    git(day.root, *how, data=said.encode())
    rows = (row.split() for row in marks.read_text().splitlines())
    ids = {int(mark[1:]): commit for mark, commit in rows}

    def has(tips: list[int]) -> set[str]:
        found, todo = set[int](), [*tips]
        while todo:
            if (one := todo.pop()) not in found:
                found.add(one)
                todo += parents[one]
        return {ids[one] for one in found}

    wrong = 0
    for last in ends:
        chance.shuffle(last)
        tips, without = last[:1], last[1:]
        right = has(tips) - has(without)
        asked = [*(ids[one] for one in tips), *("^" + ids[one] for one in without)]
        by_git = git(day.root, "rev-list", "--stdin", data=lines(asked)).decode()
        assert right <= {*by_git.split()}
        wrong += right != {*by_git.split()}
        given = [ids[one] for one in tips], [ids[one] for one in without]
        found = parity.outside(day.root, *given)
        assert found.keys() == right
        two = (len(has(last[:1]) - has(last[1:2])), len(has(last[1:2]) - has(last[:1])))
        assert parity.ahead_behind(day.root, *(ids[one] for one in last[:2])) == two
        place = {commit: n for n, commit in enumerate(found)}
        assert all(place[c] < place.get(p, 99) for c, up in found.items() for p in up)
        # The same with all commits of these, as if Git had left out nothing.
        whole = parity.outside(day.root, given[0], [])
        both = has(tips) & has(without)
        assert parity.overlooked(day.root, whole, given[1]) == both
    print("Histories in which Git was wrong by itself:", wrong)
    assert wrong > 5, "the dates misled Git too rarely to prove anything"
