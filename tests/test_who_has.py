"""`harness radar who --commit`: what Git and the store say of a commit.

The days are made by `check_who_has`, which also counts on how many of them the list leads to
whoever made the commit.
"""

import itertools
import json
import os
import re
import shlex
import sqlite3
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from tests.check_who_has import ACTOR, KINDS, Day, leads
from tests.test_close_parity import config as config

import harness_cli
from harness_core import (
    files,
    landings,
    parity,
    paths,
    radar,
    receipts,
    who_has,
    work,
)
from harness_core.leak.repository import git

# Somebody deleted the branch, and nobody had handed the commit in or landed it. Or nobody
# can say which commit that hand-in was.
NO_TRACE = {
    *("nobody | gone | not handed in", "item | gone | not handed in"),
    "item | gone | handed in, which nobody can read",
    "item | gone | handed in, by an older version",
}


NOTHING_MORE = (
    "This list knows no more of it. Look at {}, and run this on the other machines."
)


@pytest.fixture
def day(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Day:
    monkeypatch.setenv("T3CODE_THREAD_ID", ACTOR.thread_id)
    return Day(config, tmp_path)


def timeless(lines: list[str]) -> list[str]:
    return [re.sub(r"\d\d \w{3} \d\d:\d\d", "TIME", line) for line in lines]


def first(day: Day) -> tuple[Path, str]:
    """EX-1 makes a commit on `b1` and hands it in."""
    there = day.folder("b1")
    day.start(there, "EX-1")
    commit = day.commit(there, "item", "wanted")
    day.submit(there, "EX-1")
    return there, commit


def thrown_away(day: Day) -> None:
    """Git cleans up, and has nothing any more that no branch has."""
    day.git(day.root, "reflog", "expire", "--expire=now", "--all")
    day.git(day.root, "gc", "-q", "--prune=now")


def run(day: Day, *words: str) -> int:
    return harness_cli.main(["radar", "who", *words, "--workspace", str(day.root)])


@pytest.mark.parametrize("kind", KINDS)
def test_the_list_leads_to_the_maker_where_any_trace_is_left(
    day: Day, kind: str
) -> None:
    found, said = leads(day, kind)
    assert found is (kind not in NO_TRACE), said
    alone = "This list knows no more of it." in str(said)
    known = "handed in" in kind.replace("not handed in", "") or " | for " in kind
    assert alone is (kind in NO_TRACE or not known)


def test_the_list_says_each_fact_once_and_in_the_order_of_time(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    """EX-3 and EX-2 go on from the commit of EX-1, and EX-3 hands in before EX-1 does it again."""
    there, commit = first(day)
    day.item("EX-3", "b3", commit)
    day.store("UPDATE work_items SET remote_status='In Review' WHERE id='EX-3'")
    day.commit(there, "later")
    day.submit(there, "EX-1")
    here = day.item("EX-2", "b2", commit)
    own, words = day.head(here), ["--commit", f"origin/main..{day.head(here)[:12]}"]
    capsys.readouterr()
    assert run(day, *words, "--work=EX-2") == 0
    assert timeless(capsys.readouterr().out.splitlines()) == [
        f"{commit[:7]}  TIME  Writer  wanted",
        "    Made on 'b1'. On 'b3', 'b1', 'b2'.",
        "    TIME     EX-1 handed it in, open.",
        "    TIME     EX-3 handed it in, open, ticket last seen as 'In Review'."
        " It was already there when EX-3 started.",
        "    TIME     EX-2, which asks, handed it in, open."
        " It was already there when EX-2 started.",
        f"{own[:7]}  TIME  Writer  add of-EX-2",
        "    Made on 'b2'. On 'b2'.",
        "    TIME     EX-2, which asks, handed it in, open.",
        f"    {NOTHING_MORE.format('the branches and the author')}",
    ]
    assert run(day, *words, "--json") == 0
    said = json.loads(capsys.readouterr().out)["repos"][0]["blocks"][0]
    assert said["commits"][0]["commit"] == commit
    times = [one["at"] for one in said["said"]]
    assert times == sorted(times) and len(set(times)) == 3


@pytest.mark.parametrize(
    ("then", "where"),
    {
        **{"": " On 'main'.", "pushed": " On 'origin/main'."},
        **{"lost": "", "lost, and Git cleaned up": ""},
    }.items(),
)
@pytest.mark.parametrize("item", ["EX-1", ""])
def test_a_landing_says_where_its_commit_is_now(
    day: Day, item: str, then: str, where: str
) -> None:
    _, commit = first(day)
    before = day.commit(day.root, "ahead")
    landed = day.land("b1", item)
    if then == "pushed":
        day.publish(landed)
    elif then:
        day.git(day.root, "reset", "-q", "--hard", before)
    if "cleaned" in then:
        thrown_away(day)
    said = day.list(commit)
    of = " for EX-1" if item else ""
    line = f"Landing {landed[:7]} of 'b1'{of}, made from {commit[:7]}.{where}"
    [one] = [x for x in timeless(said) if "Landing" in x]
    # EX-1 had handed in before.
    assert one == f"    TIME     {line}" == timeless(said)[-1]
    if not then:
        # Asked about the copy, the list leads to the branch of the first one as well.
        assert any(line in one for one in day.list(landed))


def where(day: Day, commit: str) -> str:
    """What the list says of the branches of a commit."""
    return day.list(commit)[1].strip()


def test_made_on_is_said_of_this_very_commit_alone(day: Day) -> None:
    """A rebase, a pick, an amend and a landing each make another one, however much it looks the same."""
    there = day.folder("b1")
    commit = day.commit(there, "item", "wanted")
    day.folder("b3", commit)
    day.commit(day.root, "ahead")
    day.git(there, "rebase", "-q", "main")
    assert where(day, commit) == "Made on 'b1'. On 'b3'."
    assert where(day, day.head(there)) == "On 'b1'."
    other = day.folder("b2", "main~1")
    day.commit(other, "more")
    day.git(other, "cherry-pick", commit)
    assert where(day, day.head(other)) == "Made on 'b2'. On 'b2'."
    day.commit(day.root, "further")
    assert where(day, day.land("b1")) == "On 'main'."
    before = day.commit(there, "own")
    day.git(there, "commit", "-q", "--amend", "-m", "again")
    assert where(day, before) == "Made on 'b1'."
    assert where(day, day.head(there)) == "Made on 'b1'. On 'b1'."


def kept(day: Day, name: str, commit: str) -> str:
    """Git has the commit by this name, and by no branch. Returns what the list calls it."""
    if name == "a folder":
        at = day.at / "without a branch"
        day.git(day.root, "worktree", "add", "-q", "--detach", str(at), commit)
        return f"HEAD in {at}"
    if name == "a tag of its own":
        day.git(day.root, "tag", "-a", "-m", "one", "v2", commit)
        return "refs/tags/v2"
    day.git(day.root, "update-ref", name, commit)
    return name


def without_its_branch(day: Day) -> list[str]:
    """Three commits, each on the one before. The branch is gone, so no branch has them."""
    there = day.folder("b1")
    made = [day.commit(there, f"file-{n}") for n in range(3)]
    day.git(day.root, "worktree", "remove", "--force", str(there))
    day.git(day.root, "branch", "-qD", "b1")
    return made


@pytest.mark.parametrize(
    "name",
    [
        *("a folder", "a tag of its own", "refs/tags/v1", "refs/stash"),
        *("refs/lead/x", "refs/keep/x", "refs/t3/checkpoints/x/turn/1"),
    ],
)
def test_the_list_says_by_which_other_name_git_has_a_commit(
    day: Day, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    commit, _, tip = without_its_branch(day)
    assert day.list(commit)[1:] == [f"    {NOTHING_MORE.format('the author')}"]
    says = kept(day, name, tip)
    capsys.readouterr()
    assert run(day, "--commit", commit) == 0
    assert capsys.readouterr().out.splitlines()[1:] == [
        f"    Git has it under {says!r}.",
        f"    {NOTHING_MORE.format('that name and the author')}",
    ]
    # What a branch has gets no other name, also right below such a commit.
    day.git(day.root, "branch", "b2", commit)
    said = [line.strip() for line in day.list(commit, tip)]
    assert [said[1], said[4]] == ["On 'b2'.", f"Git has it under {says!r}."]


def test_of_many_other_names_the_most_telling_one_is_said(day: Day) -> None:
    """T3 keeps something after every turn. A lead kept the first commit, and somebody works on the second."""
    made = without_its_branch(day)
    for n, commit in enumerate(made):
        kept(day, f"refs/t3/checkpoints/x/turn/{n}", commit)
    said = day.list(f"main..{made[2]}")
    assert [line for line in said if "Git has" in line] == [
        "    Git has them under 'refs/t3/checkpoints/x/turn/2'."
    ]
    kept(day, "refs/lead/x", made[0])
    folder = kept(day, "a folder", made[1])
    kept(day, "refs/keep/y", made[1])
    names = [folder, folder, "refs/t3/checkpoints/x/turn/2"]
    assert [where(day, one) for one in made] == [
        f"Git has it under {x!r}." for x in names
    ]
    day.git(day.root, "worktree", "remove", "--force", str(day.at / "without a branch"))
    names = ["refs/keep/y", "refs/keep/y", "refs/t3/checkpoints/x/turn/2"]
    assert [where(day, one) for one in made] == [
        f"Git has it under {x!r}." for x in names
    ]


@pytest.mark.parametrize(
    "names", [("refs/lead/x", "refs/t3/x"), ("refs/t3/x", "refs/lead/x")]
)
def test_of_two_ways_down_to_a_commit_the_better_one_is_said(
    day: Day, names: tuple[str, str]
) -> None:
    commit, one, _ = without_its_branch(day)
    again = ("commit-tree", f"{commit}^{{tree}}", "-p", commit, "-m", "another")
    for name, tip in zip(names, (one, day.git(day.root, *again)), strict=True):
        kept(day, name, tip)
        assert where(day, tip) == f"Git has it under {name!r}."
    assert where(day, commit) == "Git has it under 'refs/lead/x'."
    # And whoever keeps a merge keeps both of its sides.
    sides = ("-p", names[0], "-p", names[1])
    both = day.git(day.root, "commit-tree", f"{commit}^{{tree}}", "-m", "both", *sides)
    kept(day, "refs/keep/both", both)
    for name in names:
        side = day.git(day.root, "rev-parse", name)
        assert where(day, side) == "Git has it under 'refs/keep/both'."


@pytest.mark.parametrize("what", ["the tip", "one below"])
@pytest.mark.parametrize("how", ["gone", "damaged"])
def test_a_name_with_a_broken_history_costs_nothing_else(
    day: Day, capsys: pytest.CaptureFixture[str], what: str, how: str
) -> None:
    """Git can lose commits when several fetch at once. That is the day on which somebody asks."""
    commit, below, tip = without_its_branch(day)
    kept(day, "refs/t3/x", tip)
    chain = [commit]
    for title in ("one", "two"):
        words = ("commit-tree", f"{commit}^{{tree}}", "-p", chain[-1], "-m", title)
        chain.append(day.git(day.root, *words))
    whole = "refs/lead/x" if what == "the tip" else "a tag of its own"
    says = kept(day, whole, chain[-1])
    broken = tip if what == "the tip" else below
    (at := day.root / ".git/objects" / broken[:2] / broken[2:]).unlink()
    if how == "damaged":
        at.touch()
        (day.root / ".git/refs/t3/lost").write_text(NOWHERE)
    base = day.head(day.root)
    capsys.readouterr()
    assert run(day, "--commit", base) == 0
    on = capsys.readouterr().out.splitlines()
    assert run(day, "--commit", base, *chain[1:]) == 1
    said = capsys.readouterr().out.splitlines()
    assert said[: len(on)] == on and said[-1] == (
        "Nobody can look into this, so something can be missing above: a part of the history"
        " of tags and other names in repo (Git can't read it, and `git fsck"
        " --connectivity-only` names what is lost or damaged)."
    )
    # Git goes on past a commit that is gone. At a damaged one it stops, and the tips alone are known.
    assert str(said).count(f"under {says!r}") == (2 if how == "gone" else 1)


def test_a_branch_that_was_copied_with_its_log_made_nothing_of_it(day: Day) -> None:
    """One that was renamed is still the same branch."""
    there = day.folder("b1")
    commit = day.commit(there, "item", "wanted")
    day.git(day.root, "branch", "-c", "b1", "a1")
    assert where(day, commit) == "Made on 'b1'. On 'a1', 'b1'."
    day.git(there, "switch", "-q", "a1")
    assert where(day, day.commit(there, "own")) == "Made on 'a1'. On 'a1'."
    day.git(day.root, "branch", "-m", "b1", "c1")
    assert where(day, commit) == "Made on 'c1'. On 'c1', 'a1'."


@pytest.mark.parametrize(
    ("branch", "way", "made"),
    [
        ("feat(edit)", ["merge", "-q", "--ff-only"], False),
        ("b1", ["cherry-pick", "--ff"], False),
        ("b1", ["merge", "-q", "--no-ff", "--no-edit"], True),
        ("b1", ["cherry-pick"], True),
        ("b1", ["revert", "--no-edit"], True),
    ],
)
def test_only_a_step_that_makes_a_commit_says_where_it_was_made(
    day: Day, branch: str, way: list[str], made: bool
) -> None:
    there = day.folder(branch)
    day.commit(there, "item", "Fix the (merge) path")
    assert where(day, day.head(there)) == f"Made on {branch!r}. On {branch!r}."
    if way == ["cherry-pick"]:
        day.commit(day.root, "ahead")
    if way[0] == "revert":
        day.git(day.root, "merge", "-q", "--ff-only", branch)
    day.git(day.root, *way, branch)
    day.git(day.root, "worktree", "remove", "--force", str(there))
    day.git(day.root, "branch", "-qD", branch)
    said = where(day, day.head(day.root))
    assert said == ("Made on 'main'. On 'main'." if made else "On 'main'.")


def test_a_branch_that_is_called_like_the_line_keeps_its_whole_name(day: Day) -> None:
    commit = day.commit(day.root, "item", "wanted")
    day.git(day.root, "update-ref", "refs/heads/origin/main", commit)
    day.git(day.root, "reset", "-q", "--hard", f"{commit}~1")
    assert where(day, commit) == "Made on 'main'. On 'refs/heads/origin/main'."


@pytest.mark.parametrize("apart", ["\u2028", "\x85", "\r"])
def test_no_letter_in_a_name_hides_a_commit(
    day: Day, monkeypatch: pytest.MonkeyPatch, apart: str
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", f"Some{apart}body")
    commit = day.commit(day.folder("b1"), "item", f"one{apart}two")
    [first, branches, _] = day.list(commit)
    assert first.endswith("  Some body  one two")
    assert branches.strip() == "Made on 'b1'. On 'b1'."


@pytest.mark.parametrize("above", [1, 2, 5])
def test_a_landing_below_all_that_is_asked_about_is_still_on_its_branches(
    day: Day, above: int
) -> None:
    """The landing of EX-1 is pushed, and others after it. EX-2 went on from the first commit and takes the line in."""
    _, commit = first(day)
    day.commit(day.root, "ahead")
    landed = day.land("b1", "EX-1")
    for n in range(above):
        day.commit(day.root, f"after-{n}")
    day.publish(day.head(day.root))
    here = day.folder("b2", commit)
    day.start(here, "EX-2")
    day.git(here, "merge", "-q", "--no-edit", "main")
    day.commit(here, "mine")
    day.submit(here, "EX-2")
    asked = f"origin/main..{day.head(here)}"
    line = f"Landing {landed[:7]} of 'b1' for EX-1, made from {commit[:7]}."
    assert f"{line} On 'origin/main'." in str(day.list(asked, asks="EX-2"))
    found = who_has.listing(day.config, day.root, [asked])
    [row] = [
        one
        for block in found["repos"][0]["blocks"]
        for one in block["said"]
        if one["kind"] == "landing"
    ]
    assert row["on"] == ["origin/main", "main", "b2"]


def test_a_clock_that_was_behind_makes_no_line_wrong(day: Day) -> None:
    """Nine commits on the root have an earlier date than the one they were made on. `b1` takes them in."""
    now = next(day.clock)
    commit = day.commit(day.root, "item", "wanted")
    there = day.folder("b1")
    day.clock = itertools.count(now - 9_999)
    for n in range(9):
        day.commit(day.root, f"after-{n}")
    day.clock = itertools.count(now + 99)
    day.git(there, "merge", "-q", "--no-ff", "--no-edit", "main")
    assert where(day, commit) == "Made on 'main'. On 'main', 'b1'."
    # Git itself takes the first ones for commits that `main` does not have.
    assert commit in day.git(day.root, "rev-list", "main..b1")
    [repo] = who_has.listing(day.config, day.root, ["main..b1"])["repos"]
    [[one]] = [block["commits"] for block in repo["blocks"]]
    assert one["commit"] == day.head(there)


def test_a_landing_is_named_for_all_that_it_brought_and_for_nothing_older(
    day: Day,
) -> None:
    """The branch had two commits and is gone. EX-3 went on from the first one, and began after another of its own."""
    older = day.commit(day.root, "older")
    there = day.folder("b1")
    commit = day.commit(there, "item", "wanted")
    tip = day.commit(there, "more")
    day.commit(day.root, "ahead")
    landed = day.land("b1")
    three = day.folder("b3", commit)
    day.commit(three, "before the start")
    day.start(three, "EX-3")
    day.commit(three, "after it")
    day.submit(three, "EX-3")
    day.git(day.root, "worktree", "remove", "--force", str(there))
    day.git(day.root, "branch", "-qD", "b1")
    line = f"Landing {landed[:7]} of 'b1', made from {tip[:7]}. On 'main'."
    for one in (commit, f"{landed}~1", landed):
        assert line in str(day.list(one))
    assert "Landing" not in str(day.list(older))
    assert "It was already there when EX-3 started." in str(day.list(commit))
    # Git has thrown away what it was made from. The result is still there.
    thrown_away(day)
    assert day.list(tip) == [
        f"Git knows no commit '{tip}' here, or more than one that begins so."
    ]
    assert line in str(day.list(landed))
    # So nobody can say that it brought the first commit.
    lost = f"the landing {landed[:7]} of 'b1' from TIME (may have brought it:"
    assert lost in timeless(day.list(commit))[-1]


def of_an_older_version(day: Day, *commits: str) -> None:
    """It wrote down no time. Of all landings, or of those with these results."""
    with radar.open_db(day.config, day.root, write=True) as db:
        for one in commits or ("",):
            db.execute("UPDATE landed SET at=NULL WHERE instr(row, ?)", (one,))


def test_landings_without_a_time_stand_last_in_the_order_they_were_made(
    day: Day,
) -> None:
    _, commit = first(day)
    before = day.commit(day.root, "ahead")
    lost = day.land("b1")
    day.git(day.root, "reset", "-q", "--hard", before)
    day.commit(day.root, "instead")
    again = day.land("b1")
    of_an_older_version(day)
    day.git(day.root, "reset", "-q", "--hard", before)
    day.commit(day.root, "once more")
    last = day.land("b1")
    said = day.list(commit)
    assert [line.split()[4] for line in said if "time not stored  Landing" in line] == [
        *(lost[:7], again[:7]),
    ]
    # EX-1 handed in, and then this version landed it.
    assert "EX-1 handed it in" in said[2] and f"  Landing {last[:7]} of" in said[3]


def test_each_landing_of_a_commit_has_a_time_of_its_own(day: Day) -> None:
    """The root had the first commit already. It went back to the line, and EX-1 is landed again."""
    there, commit = first(day)
    tip = day.commit(there, "more")
    day.git(day.root, "merge", "-q", "--ff-only", commit)
    assert day.land("b1", "EX-1") == tip
    day.git(day.root, "reset", "-q", "--hard", "origin/main")
    assert day.land("b1", "EX-1") == tip

    def times(commit: str) -> list[int]:
        [repo] = who_has.listing(day.config, day.root, [commit])["repos"]
        said = repo["blocks"][0]["said"]
        return [one["at"] for one in said if one["kind"] == "landing"]

    old, new = times(tip)
    # The first landing did not bring this one.
    assert old < new and times(commit) == [new]


def test_in_the_same_second_a_landing_comes_after_what_was_handed_in(day: Day) -> None:
    day.clock = itertools.repeat(next(day.clock))
    _, commit = first(day)
    day.item("EX-3", "b3", commit)
    day.land("b1", "EX-1")
    [repo] = who_has.listing(day.config, day.root, [commit])["repos"]
    said = repo["blocks"][0]["said"]
    assert [one["kind"] for one in said] == ["hand-in", "hand-in", "landing"]
    assert len({one["at"] for one in said}) == 1


def test_a_landing_that_was_cut_off_counts_once_the_root_has_it(day: Day) -> None:
    """The attempt is written down before the root moves, and after it that it got there."""
    _, commit = first(day)
    before = day.commit(day.root, "ahead")
    landed = day.land("b1")
    with radar.open_db(day.config, day.root, write=True) as db:
        db.execute("DELETE FROM landed WHERE json_extract(row, '$.applied')")
        db.execute("DELETE FROM meta WHERE key LIKE 'last_apply:%'")
    assert f"Landing {landed[:7]} of 'b1', made from" in str(day.list(commit))
    day.git(day.root, "reset", "-q", "--hard", before)
    assert "Landing" not in str(day.list(commit))


def test_an_item_is_not_sent_to_its_own_landing(day: Day) -> None:
    """EX-2 went on from the commit of EX-1 and was landed as it was. EX-1 is still open."""
    _, commit = first(day)
    day.item("EX-2", "b2", commit)
    landed = day.land("b2", "EX-2")
    said = "\n".join(timeless(day.list(commit, asks="EX-2")))
    assert "TIME     EX-1 handed it in, open." in said
    line = f"Landing {landed[:7]} of 'b2' for EX-2, which asks. On 'main'."
    assert f"    TIME     {line}" in said


def test_an_item_is_called_by_its_ticket_and_found_by_both_names(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    """It was started without a connection, and got its ticket later."""
    _, commit = first(day)
    day.store("UPDATE work_items SET colophon_key='PROJ-42'")
    capsys.readouterr()
    for name in ("PROJ-42", "proj-42", "EX-1"):
        assert run(day, "--commit", commit, "--work", name) == 0
        assert "PROJ-42, which asks, handed it in, open." in capsys.readouterr().out


def test_an_item_that_handed_in_again_without_the_commit_says_so(day: Day) -> None:
    there, commit = first(day)
    day.git(there, "reset", "-q", "--hard", f"{commit}~1")
    day.commit(there, "other")
    day.submit(there, "EX-1")
    [said] = [one for one in timeless(day.list(commit)) if "EX-1" in one]
    again = "Its last hand-in, from TIME, is not known to have it."
    assert said.endswith(f"in, open. {again}")
    [repo] = who_has.listing(day.config, day.root, [commit])["repos"]
    [row] = repo["blocks"][0]["said"]
    assert row["at"] < row["again"] == next(day.clock) - 5
    for status, state in {
        **{"done": "closed", "landed": "closed", "awaiting_deployment": "open"},
        "closed_unverified": "closed unverified",
    }.items():
        day.store("UPDATE work_items SET status=?", status)
        assert f"EX-1 handed it in, {state}. Its" in str(day.list(commit))


def test_two_commits_of_a_range_of_which_the_same_is_known_stand_together(
    day: Day,
) -> None:
    there = day.folder("b1")
    day.start(there, "EX-1")
    old, new = day.commit(there, "item", "one"), day.commit(there, "more", "two")
    day.submit(there, "EX-1")
    day.item("EX-3", "b3", new)
    day.git(there, "reset", "-q", "--hard", f"{old}~1")
    day.commit(there, "other")
    day.submit(there, "EX-1")
    assert timeless(day.list(f"main..{new}")) == [
        f"{old[:7]}  TIME  Writer  one",
        f"{new[:7]}  TIME  Writer  two",
        "    Made on 'b1'. On 'b3'.",
        "    TIME     EX-1 handed them in, open."
        " Its last hand-in, from TIME, is not known to have them.",
        "    TIME     EX-3 handed them in, open."
        " They were already there when EX-3 started.",
    ]


NOWHERE = "1" * 40


def full(day: Day) -> list[str]:
    """A day with all kinds of facts, and the two commits to ask about."""
    there, commit = first(day)
    day.item("EX-3", "b3", commit)
    day.item("EX-4", "b4", "main")
    before = day.commit(day.root, "ahead")
    day.land("b1")
    of_an_older_version(day)
    day.git(day.root, "reset", "-q", "--hard", before)
    day.commit(day.root, "instead")
    day.land("b1", "EX-1")
    five = day.folder("b5")
    for folder, name in ((there, "other"), (five, "alone")):
        last = day.commit(folder, name)
        day.git(folder, "reset", "-q", "--hard", "HEAD~1")
    day.git(there, "reset", "-q", "--hard", "HEAD~1")
    day.commit(there, "again")
    day.submit(there, "EX-1")
    return [commit, last]


def test_no_line_says_that_something_did_not_happen(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = full(day)
    capsys.readouterr()
    assert run(day, "--commit", *asked) == 0
    said = capsys.readouterr().out
    assert NOTHING_MORE.format("the author") in said
    for known in ("time not stored", "is not known to have it", "knows no more of"):
        assert known in said
        said = said.replace(known, "")
    assert not re.search(r"\b(no|not|never|nobody|none|without)\b", said, re.I)
    # Whoever reads the data is told no more than that.
    [repo] = who_has.listing(day.config, day.root, asked)["repos"]
    rows = [row for block in repo["blocks"] for row in block["said"]]
    assert len(rows) > 3
    assert not [row for row in rows if any(one is False for one in row.values())]


def rewrite(day: Day, item: str, kind: str, entry: str) -> None:
    day.store(
        f"UPDATE work_events SET meta_json={entry} WHERE work_id=? AND kind=?",
        *(item, kind),
    )


GONE = f"json_set(meta_json, '$.commits.repo', '{NOWHERE}')"
# An older version wrote down the trees alone, and one before that neither.
HANDED_IN = (
    *("json_remove(meta_json, '$.commits')", GONE),
    "json_remove(meta_json, '$.commits', '$.trees')",
    *("json_set(meta_json, '$.commits.repo', 1)", "json_set(meta_json, '$.trees', 1)"),
    "json_set(meta_json, '$.commits.repo', 'schön')",
    *("'{'", "'[]'", "''"),
)
STARTED = (
    *("json_remove(meta_json, '$.heads')", "json_set(meta_json, '$.heads.repo', 7)"),
    f"json_set(meta_json, '$.heads.repo', json_array('{NOWHERE}'))",
    *("json_set(meta_json, '$.heads.repo', json_array(1, 'schön'))", "'{'", "'[]'"),
)


def take_away(day: Day, what: str) -> str:
    """One thing that the list rests on. Returns how it has to name that."""
    at, root = day.root / ".git", day.head(day.root)
    three = day.head(day.at / "b3")
    if what in HANDED_IN:
        rewrite(day, "EX-4", "submit", what)
        why = "its commit is not in Git here" if what == GONE else "names no commit"
        return f"a hand-in of EX-4 from TIME ({why})"
    if what == "the commit of a hand-in, never made":
        (day.at / "b4" / "item").write_text("not committed")
        day.submit(day.at / "b4", "EX-4")
        return "a hand-in of EX-4 from TIME (names no commit)"
    if what in ("refs/remotes/origin/main", "refs/heads/b4"):
        (at / what).write_text(NOWHERE)
        return f"the commit of {what.split('/', 2)[2]!r} in repo"
    if what == "a log":
        (at / "logs/refs/heads/main").write_text("cut off")
        return "Git's log of 'main' in repo"
    if what == "the older history":
        (at / "shallow").write_text(day.head(day.at / "b4"))
        return "the older history of repo (a shallow clone)"
    row, says = {
        "a landing": ((NOWHERE, NOWHERE), NOWHERE),
        "what a landing was made from": ((root, NOWHERE), root),
        "what a landing made": ((NOWHERE, root), NOWHERE),
        "where a landing began": ((three, three), three),
        "a landing that is damaged": ((root, root), ""),
    }[what]
    landed = landings.Landing(
        "b8", *row, ["b8"], branch="b8", onto=NOWHERE, applied=True
    )
    with radar.open_db(day.config, day.root, write=True) as db:
        landings.remember(db, "repo", landed)
        if not says:
            db.execute(
                "UPDATE landed SET row='[' WHERE id=(SELECT max(id) FROM landed)"
            )
            return "a landing in repo"
    if says == three:
        return f"where the landing {three[:7]} of 'b8' began"
    why = "may have brought it: some of it is not in Git here"
    return f"the landing {says[:7]} of 'b8' from TIME ({why})"


@pytest.mark.parametrize(
    "what",
    [
        *(*HANDED_IN, "the commit of a hand-in, never made"),
        *("refs/remotes/origin/main", "refs/heads/b4", "a log", "the older history"),
        *("a landing", "what a landing was made from", "what a landing made"),
        *("where a landing began", "a landing that is damaged"),
    ],
)
def test_what_nobody_can_look_into_is_named_once_beside_all_that_is_there(
    day: Day, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    asked = full(day)
    says = take_away(day, what)
    capsys.readouterr()
    assert run(day, "--commit", *asked) == 1
    out = timeless(capsys.readouterr().out.splitlines())
    said = "\n".join(out)
    for fact in (
        *("    Made on 'b1'. On 'b3'", "    Made on 'b5'.", "EX-1 handed it in, open."),
        *("It was already there when EX-3 started.", "made from", "On 'main'."),
    ):
        assert fact in said
    ending = "Nobody can look into this, so something can be missing above:"
    assert out[-1] == f"{ending} {says}."
    maybe = ", may have brought it: nobody knows if it was there before. On 'main'."
    assert (maybe in said) is (what == "the older history")
    maybe = (
        "of 'b8', may have brought it: nobody knows if it was there before. On 'b3'."
    )
    assert (maybe in said) is (what == "where a landing began")


@pytest.mark.parametrize("made", ["on it", "elsewhere"])
def test_a_branch_that_git_leaves_out_is_named_and_its_log_still_counts(
    day: Day, capsys: pytest.CaptureFixture[str], made: str
) -> None:
    """Whoever made the commit there is still found, and nobody is told that no branch has it."""
    _, commit = first(day)
    if made == "elsewhere":
        day.git(day.root, "branch", "b2", commit)
    damaged = "b1" if made == "on it" else "b2"
    file = day.root / ".git/refs/heads" / damaged
    file.write_text("")
    capsys.readouterr()
    assert run(day, "--commit", commit) == 1
    out = capsys.readouterr().out.splitlines()
    assert any(line.startswith("    Made on 'b1'.") for line in out)
    assert out[-1].startswith(
        "Nobody can look into this, so something can be missing above: a name in repo"
        f" (Git cannot read the branch {damaged}: `git -C {day.root} rev-parse "
    )
    assert f" mv {file} " in out[-1]
    assert out[-1].count("Git cannot read") == 1
    # By the command that it names the list is whole again.
    subprocess.run(out[-1].split("`")[1], shell=True, check=True, capture_output=True)
    assert run(day, "--commit", commit) == 0
    assert f"'{damaged}'" in capsys.readouterr().out.split("On ", 1)[1]


def test_whoever_asks_by_a_name_that_git_cannot_read_is_told_that(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    first(day)
    day.git(day.root, "tag", "main")
    capsys.readouterr()
    assert run(day, "--commit", "main") == 0
    (day.root / ".git/refs/heads/b1").write_text("")
    capsys.readouterr()
    for word in ("b1", "main..b1"):
        assert run(day, "--commit", word) == 1
        said = capsys.readouterr().out
        assert said.startswith("Nobody can look into this")
        assert "branch b1: `git -C " in said
        assert f"Git knows no commit {word!r} here" in said


def test_what_git_leaves_out_without_a_word_is_said_too(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    """The list looked complete, and whoever went by it took the commit for one that is on no branch."""
    there = day.folder("sub/b1")
    commit = day.commit(there, "item", "wanted")
    day.git(day.root, "worktree", "remove", "--force", str(there))
    names = day.root / ".git/refs/heads/sub"
    capsys.readouterr()
    assert run(day, "--commit", commit) == 0
    assert "On 'sub/b1'" in capsys.readouterr().out
    names.chmod(0)
    # Also whoever asks by that very name is told.
    for word in (commit, "sub/b1", "main..sub/b1"):
        assert run(day, "--commit", word) == 1
        said = capsys.readouterr().out
        assert "Nobody can look into this" in said
        assert said.count("Git cannot read every branch here") == 1
        assert f"`git -C {day.root} refs verify` can say more" in said
        assert (f"Git knows no commit {word!r}" in said) is (word != commit)
    names.chmod(0o700)


def test_a_tag_that_git_cannot_read_is_named_where_no_branch_has_the_commit(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    base = day.head(day.root)
    commit, *_ = without_its_branch(day)
    day.git(day.root, "tag", "kept", commit)
    (day.root / ".git/refs/tags/kept").write_text("")
    capsys.readouterr()
    assert run(day, "--commit", base) == 0
    assert run(day, "--commit", commit) == 1
    assert "Git cannot read refs/tags/kept" in capsys.readouterr().out


@pytest.mark.parametrize("head", ["", "0" * 40 + "\n"])
def test_a_folder_whose_own_head_is_damaged_hides_no_other_name(
    day: Day, capsys: pytest.CaptureFixture[str], head: str
) -> None:
    commit, *_ = without_its_branch(day)
    says = kept(day, "refs/lead/x", commit)
    there = day.folder("b7")
    slot = Path((there / ".git").read_text().removeprefix("gitdir: ").strip())
    (slot / "HEAD").write_text(head)
    capsys.readouterr()
    assert run(day, "--commit", commit) == 1
    said = capsys.readouterr().out
    assert f"under {says!r}" in said and "a part of the history" not in said
    assert f"Git cannot read what {there} stands on" in said


def test_no_secret_in_a_damaged_name_is_shown(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "ghp_" + "a1B2" * 9
    there = day.folder(secret)
    commit = day.commit(there, "item", "wanted")
    (day.root / ".git/refs/heads" / secret).write_text("")
    capsys.readouterr()
    assert run(day, "--commit", commit) == 1
    said = capsys.readouterr().out
    assert secret not in said and "can hold a secret" in said


@pytest.mark.parametrize("entry", STARTED)
def test_of_a_start_that_nobody_can_read_the_list_says_nothing(
    day: Day, entry: str
) -> None:
    _, commit = first(day)
    day.item("EX-3", "b3", commit)
    rewrite(day, "EX-3", "start", entry)
    assert day.list(commit)[-1].endswith("  EX-3 handed it in, open.")


@pytest.mark.parametrize("days", [0, 3])
def test_only_what_is_known_to_be_older_than_a_commit_is_left_out(
    day: Day, days: int
) -> None:
    """Nobody can look into any of these. So many days later EX-1 makes the commit."""
    four = day.item("EX-4", "b4", "main")
    rewrite(day, "EX-4", "submit", "'{}'")
    day.commit(day.root, "ahead")
    copy = day.land("b4")
    day.git(day.root, "worktree", "remove", "--force", str(four))
    day.git(day.root, "branch", "-qD", "b4")
    thrown_away(day)
    with radar.open_db(day.config, day.root, write=True) as db:
        for one in ("2" * 40, NOWHERE):
            row = landings.Landing("b8", one, one, ["b8"], onto=one, applied=True)
            landings.remember(db, "repo", row)
    of_an_older_version(day, copy, NOWHERE)
    day.clock = itertools.count(int(time.time()) + days * 86_400)
    _, commit = first(day)
    said = timeless(day.list(commit))[-1]
    why = "(may have brought it: some of it is not in Git here)"
    assert f"the landing {NOWHERE[:7]} {why}" in said
    for other in (
        "a hand-in of EX-4 from TIME (names no commit)",
        f"the landing 2222222 from TIME {why}",
        # It has no time either, but its result is still there, and that has one.
        f"the landing {copy[:7]} of 'b4' {why}",
    ):
        assert (other in said) is (days == 0), said


@pytest.mark.parametrize(
    "how", ["by an older build", "onto another branch", "before one that is finished"]
)
def test_a_landing_that_is_gone_is_named_whatever_was_landed_beside_it(
    day: Day, how: str
) -> None:
    """Nine days ago `main` got the commit of `b4`. Today one of `b1` is taken back and thrown away."""
    now, base = int(time.time()), day.head(day.root)
    day.clock = itertools.count(now - 9 * 86_400)
    tip = day.commit(day.folder("b4"), "old")
    day.git(day.root, "merge", "-q", "--ff-only", "b4")
    old = landings.Landing("b4", tip, tip, ["b4"], onto=base, root_branch="main")

    def remember(row: landings.Landing) -> None:
        with radar.open_db(day.config, day.root, write=True) as db:
            landings.remember(db, "repo", row)

    remember(replace(old, applied="finished" not in how))
    day.clock = itertools.count(now)
    if "another" in how:
        day.git(day.root, "switch", "-qc", "release", base)
    before, there = day.head(day.root), day.folder("b1", base)
    commit, gone = day.commit(there, "wanted"), day.commit(there, "more")
    day.folder("b2", commit)
    if "older" in how:
        # It writes down its last landing alone, beside the rows of this version.
        last = json.dumps(["b1", gone, gone, ["b1"]])
        with radar.open_db(day.config, day.root, write=True) as db:
            db.execute(
                "INSERT INTO meta(key,value) VALUES('last_apply:repo',?)", (last,)
            )
    else:
        gone = day.land("b1")
        day.git(day.root, "reset", "-q", "--hard", before)
    if "another" in how:
        day.git(day.root, "merge", "-q", "--ff-only", "b4")
        remember(replace(old, root_branch="release", applied=True))
        day.git(day.root, "switch", "-q", "main")
    if "finished" in how:
        # Its first run was cut off right after the root had moved.
        remember(replace(old, applied=True))
    day.git(day.root, "worktree", "remove", "--force", str(there))
    day.git(day.root, "branch", "-qD", "b1")
    day.git(day.root, "reflog", "expire", "--expire-unreachable=now", "--all")
    day.git(day.root, "gc", "-q", "--prune=now")
    assert f"the landing {gone[:7]} " in day.list(commit)[-1]


def test_a_commit_that_is_made_again_is_no_older_than_that(day: Day) -> None:
    """EX-4 handed in between. The date that is shown is the one of the author, as Git shows it."""
    there = day.folder("b1")
    old = day.commit(there, "item", "wanted")
    began = day.list(old)[0].removeprefix(old[:7])
    day.item("EX-4", "b4", "main")
    rewrite(day, "EX-4", "submit", "'{}'")
    day.clock = itertools.count(int(time.time()) + 3 * 86_400)
    day.commit(day.root, "ahead")
    day.git(there, "rebase", "-q", "main")
    new = day.head(there)
    assert day.list(new)[0] == new[:7] + began
    assert "a hand-in of EX-4" in day.list(old)[-1]
    assert "This list knows no more of it." in day.list(new)[-1]


def test_commits_that_stand_together_are_as_old_as_the_first(day: Day) -> None:
    """Nobody knows what EX-1 handed in. It made the second commit three days later."""
    there, _ = first(day)
    rewrite(day, "EX-1", "submit", "'{}'")
    day.clock = itertools.count(int(time.time()) + 3 * 86_400)
    new = day.commit(there, "more")
    assert "a hand-in of EX-1" in day.list(f"main..{new}")[-1]
    assert "This list knows no more of it." in day.list(new)[-1]


@pytest.mark.parametrize("way", ["as a copy", "as it was"])
def test_what_was_landed_for_an_item_is_no_hand_in_of_it(day: Day, way: str) -> None:
    """EX-1 never handed the second commit in."""
    there, _ = first(day)
    second = day.commit(there, "second")
    if way == "as a copy":
        day.commit(day.root, "ahead")
    landed = day.land("b1", "EX-1")
    assert (landed != second) is (way == "as a copy")
    for one in {second, landed}:
        said = "\n".join(day.list(one))
        assert "handed it in, open" not in said
        assert f"Landing {landed[:7]} of 'b1' for EX-1" in said


@pytest.mark.parametrize(
    "older",
    [
        *("UPDATE landed SET at=NULL", "UPDATE landed SET at='soon'"),
        "ALTER TABLE landed DROP COLUMN at",
    ],
)
def test_a_landing_whose_time_nobody_wrote_down_has_none(day: Day, older: str) -> None:
    """The table is as an older version made it until this one lands something."""
    first(day)
    day.commit(day.root, "ahead")
    landed = day.land("b1", "EX-1")
    with radar.open_db(day.config, day.root, write=True) as db:
        db.execute(older)
    [said] = [one for one in day.list(landed) if "Landing" in one]
    assert said.startswith("    time not stored  Landing")
    day.commit(day.folder("b2"), "more")
    later = day.land("b2")
    [said] = [one for one in timeless(day.list(later)) if "Landing" in one]
    assert said.startswith(f"    TIME     Landing {later[:7]}")
    assert day.list(landed)[-1].startswith("    time not stored  Landing")


def test_an_item_that_is_opened_again_did_not_start_from_its_own_commit(
    day: Day,
) -> None:
    there, commit = first(day)
    day.give_up("EX-1")
    day.start(there, "EX-1")
    day.commit(there, "later")
    day.submit(there, "EX-1")
    assert timeless(day.list(commit))[-1] == "    TIME     EX-1 handed it in, open."


def unreadable(day: Day, what: str) -> Path:
    at = day.config.state / ("work" if what == "work items" else "radar")
    [store] = at.glob("*.sqlite3")
    for one in at.glob("*.sqlite3*"):
        one.unlink()
    store.write_text("no database at all, and long enough to be read as one" * 99)
    return at


@pytest.mark.parametrize("what", ["work items", "landings"])
def test_a_store_that_nobody_can_read_never_stands_for_nobody(
    day: Day, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    _, commit = first(day)
    day.land("b1")
    at = unreadable(day, what)
    capsys.readouterr()
    assert run(day, "--commit", commit) == 1
    said = capsys.readouterr().out
    assert f"The {what} of this workspace can't be read (SQLITE_NOTADB)" in said
    assert f"look at {at}" in said and "Made on 'b1'. On 'main', 'b1'." in said
    assert ("EX-1 handed it in" in said) is (what == "landings")
    assert ("Landing" in said) is (what == "work items")


def test_a_history_that_was_fetched_in_part_never_stands_for_nobody(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    """The commit is on `main` too, further back than what the clone has of it."""
    commit = day.commit(day.folder("b1"), "item", "wanted")
    day.git(day.root, "merge", "-q", "--no-ff", "--no-edit", "b1")
    for n in range(4):
        day.commit(day.root, f"after-{n}")
    clone = day.at / "clone"
    how = ("--depth=2", "--no-single-branch", f"file://{day.root}")
    git(day.at, "clone", "-q", *how, str(clone), env={**os.environ})
    with radar.open_db(day.config, clone, write=True) as db:
        onto = git(clone, "rev-parse", "HEAD").decode().strip()
        row = landings.Landing("b1", commit, commit, ["b1"], onto=onto, applied=True)
        landings.remember(db, "clone", row)
    capsys.readouterr()
    words = ["radar", "who", "--commit", commit, "--workspace", str(clone)]
    assert harness_cli.main(words) == 1
    said = capsys.readouterr().out
    assert "    On 'origin/b1'." in said
    assert f"Landing {commit[:7]}, may have brought it: nobody knows if" in said
    assert "missing above: the older history of clone (a shallow clone)." in said


@pytest.mark.parametrize("lost", ["HEAD", "an object"])
def test_a_history_that_git_cannot_read_never_stands_for_nobody(
    day: Day, capsys: pytest.CaptureFixture[str], lost: str
) -> None:
    before = day.head(day.root)
    commit = day.commit(day.folder("b1"), "item", "wanted")
    at = f"objects/{before[:2]}/{before[2:]}" if lost == "an object" else lost
    (day.root / ".git" / at).unlink()
    capsys.readouterr()
    assert run(day, "--commit", commit) == 1
    [said] = capsys.readouterr().out.splitlines()
    assert said.startswith("repo (") and said.endswith(parity.unreadable(day.root))


def test_a_workspace_without_items_says_what_git_knows(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    commit = day.commit(day.folder("b1"), "item", "ends\x1b[2J here")
    # The root can be on no branch at all.
    day.git(day.root, "checkout", "-q", "--detach")
    assert run(day, "--commit", commit) == 0
    assert timeless(capsys.readouterr().out.splitlines()) == [
        f"{commit[:7]}  TIME  Writer  ends here",
        "    Made on 'b1'. On 'b1'.",
        f"    {NOTHING_MORE.format('the branches and the author')}",
    ]


def test_the_branches_begin_with_the_line_and_the_root_and_are_counted(
    day: Day,
) -> None:
    commit = day.commit(day.folder("maker"), "item", "wanted")
    day.git(day.root, "merge", "-q", "--ff-only", "maker")
    for n in range(4):
        day.commit(day.folder(f"after-{n}"), f"more-{n}")
    day.git(day.root, "worktree", "add", "-q", "--detach", str(day.at / "x"), commit)
    where = "Made on 'maker'. On 'main', 'maker', 'after-0', 'after-1', 'after-2' and 1 more."
    assert f"    {where}" in day.list(commit)
    day.publish(commit)
    assert "On 'origin/main', 'main', 'maker'" in str(day.list(commit))


@pytest.mark.parametrize("folder", ["b1", "repo"])
@pytest.mark.parametrize(
    "word",
    [
        *("HEAD", "@", "HEAD~1", "b1", "origin/main..", "..b1", "origin/main..HEAD"),
        *("main..b1", "b1..main", "HEAD..HEAD", "b1..b1~1"),
    ],
)
def test_a_word_means_what_git_means_by_it_in_that_folder(
    day: Day,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    folder: str,
    word: str,
) -> None:
    first(day)
    day.commit(day.root, "ahead")
    monkeypatch.chdir(day.at / folder)
    alone = [] if ".." in word else ["--no-walk"]
    wanted = day.git(Path(), "rev-list", *alone, word).split()
    capsys.readouterr()
    assert harness_cli.main(["radar", "who", "--json", "--commit", word]) == 0
    [found] = json.loads(capsys.readouterr().out)["repos"]
    said = [one["commit"] for block in found["blocks"] for one in block["commits"]]
    assert sorted(said) == sorted(wanted)
    assert found["empty"] == ([] if wanted else [word])


def test_a_quoted_list_is_taken_apart_and_a_pasted_line_is_no_commit(day: Day) -> None:
    _, commit = first(day)
    words = [f"{day.head(day.root)}\n\n{commit}\n", f"commit {commit}", "", "\n"]
    found = who_has.listing(day.config, day.root, words)
    assert [len(one["commits"]) for one in found["repos"][0]["blocks"]] == [1, 1]
    assert found["unknown"] == words[1:]


def test_who_asks_wrongly_is_told_so(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    _, commit = first(day)
    capsys.readouterr()
    assert run(day, "--commit", "1234567", commit, f"none..{commit}") == 1
    said = capsys.readouterr().out
    assert f"Git knows no commit '1234567', 'none..{commit}' here" in said
    assert "EX-1 handed it in" in said
    assert run(day, "--commit", f"{commit}..{commit}~1", "b1..b1") == 0
    said = capsys.readouterr().out
    assert said == f"There is no commit in '{commit}..{commit}~1', 'b1..b1'.\n"
    # Also while the root is on a branch that has no commit yet.
    day.git(day.root, "checkout", "-q", "--orphan", "new")
    assert run(day, "--commit", "b1..b1") == 0
    assert capsys.readouterr().out == "There is no commit in 'b1..b1'.\n"
    for words, why in {
        ("item", "--commit", commit): "--commit takes commits alone",
        ("--work", "EX-1"): "--work goes with it",
        ("--commit", commit, "--work", "EX-9"): "there is no item 'EX-9'",
    }.items():
        assert run(day, *words) == 2 and why in capsys.readouterr().err


def two(config: paths.HarnessPaths, ws: Path) -> dict[str, Day]:
    """A workspace of two repositories that lie beside each other."""
    days = {name: Day(config, ws / name) for name in ("alpha", "beta")}
    for name, one in days.items():
        one.root.rename(ws / f"repo-{name}")
        (ws / name).rmdir()
        one.root = ws / f"repo-{name}"
        one.commit(one.root, name)
    return days


def test_an_item_is_named_where_it_handed_in_and_not_beside_that(
    config: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A thread has a checkout of both, each on a branch of the same name. Its item works in one."""
    monkeypatch.setenv("T3CODE_THREAD_ID", ACTOR.thread_id)
    ws, task = tmp_path / "shared", tmp_path / "task"
    days = two(config, ws)
    (ws / ".harness.toml").write_text("")
    for one in days.values():
        there = task / one.root.name
        one.git(one.root, "worktree", "add", "-qb", "topic", str(there))
    asked: Any = {"raw_files": ["repo-beta/item"], "offline": True}
    work.start_work(config, task, ACTOR, ticket_key="EX-1", **asked)
    for one in days.values():
        one.commit(task / one.root.name, "item", "of the thread")
    how: Any = {"raw_paths": ["repo-beta/item"], "publish_comment": False}
    given = work.submit_work(config, task, ACTOR, work_id="EX-1", **how)
    assert given["ok"], given["reasons"]
    days["beta"].commit(days["beta"].root, "ahead")
    words = ["--workspace", str(ws), "--repo", "repo-beta", "--work", "EX-1"]
    harness_cli.main(["land", "topic", "--apply", "--keep", *words])
    for folder in (ws, task, task / "repo-beta"):
        monkeypatch.chdir(folder)
        capsys.readouterr()
        assert harness_cli.main(["radar", "who", "--json", "--commit", "topic"]) == 0
        found = json.loads(capsys.readouterr().out)["repos"]
        assert {
            one["repo"]: [row["kind"] for row in one["blocks"][0]["said"]]
            for one in found
        } == {"repo-alpha": [], "repo-beta": ["hand-in", "landing"]}, folder


def test_who_asks_about_one_repository_hears_nothing_of_the_one_beside_it(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "shared"
    days = two(config, ws)
    commit = days["beta"].head(days["beta"].root)
    (days["alpha"].root / ".git/HEAD").unlink()
    assert "repo-alpha" in str(who_has.listing(config, ws, [commit])["shut"])
    found = who_has.listing(config, ws, [commit], only={"repo-beta": ()})
    assert found["repos"][0]["ends"] and "alpha" not in str(found)


def test_a_list_for_somebody_else_is_made_of_the_names_that_are_meant_for_them(
    config: paths.HarnessPaths, day: Day
) -> None:
    """Whatever else has the commit is not in it: no branch, no tag, no folder, no log, and nothing that Git can't read."""
    # Git's log of a branch stays when the branch can't be read any more, and says what was made there.
    day.git(day.root, "checkout", "-q", "-b", "secret-2")
    commit = day.commit(day.root, "for all")
    day.git(day.root, "checkout", "-q", "main")
    for name in "heads/secret", "tags/secret", "remotes/other/secret", "t3/secret":
        day.git(day.root, "update-ref", f"refs/{name}", commit)
    day.git(day.root, "branch", "seen", commit)
    folder = str(day.root.parent / "secret")
    day.git(day.root, "worktree", "add", "-q", "--detach", folder, commit)
    for name in "heads/secret-2", "tags/secret-2":
        (day.root / ".git/refs" / name).write_text("no commit\n")
    key = receipts.canonical_repo_key(day.root, day.root)
    both = [commit, "0" * 12]
    found = who_has.listing(config, day.root, both)
    assert found["repos"][0]["blocks"][0]["made_on"] == "secret-2"
    for meant, on in (["refs/heads/seen"], ["seen"]), ([], []):
        found = who_has.listing(config, day.root, both, only={key: meant})
        assert "secret" not in str(found), found
        [block] = found["repos"][0]["blocks"]
        assert (block["on"], block["under"], block["made_on"]) == (on, "", "")


def test_a_commit_is_looked_for_in_every_repository(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = tmp_path / "shared"
    days = two(config, ws)
    found = who_has.listing(config, ws, [days["beta"].head(days["beta"].root)])
    assert [one["repo"] for one in found["repos"]] == ["repo-beta"]
    both = who_has.lines_of(who_has.listing(config, ws, ["origin/main..main"]))
    assert "repo-alpha:" in both and "repo-beta:" in both
    # The folder of a thread has a checkout of its own of each.
    task, heads = tmp_path / "task", dict[str, str]()
    for one in days.values():
        there = task / one.root.name
        one.git(one.root, "worktree", "add", "-qb", "topic", str(there))
        heads[one.root.name] = one.commit(there, "of the thread")
    found = who_has.listing(config, task, ["HEAD"])
    assert heads == {
        one["repo"]: one["blocks"][0]["commits"][0]["commit"] for one in found["repos"]
    }


def test_a_folder_of_several_repositories_knows_only_what_was_handed_in_there(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread that has one of them alone hands in to the store of that one."""
    monkeypatch.setenv("T3CODE_THREAD_ID", ACTOR.thread_id)
    ws = tmp_path / "shared"
    day = two(config, ws)["beta"]
    _, commit = first(day)
    assert day.list(commit)[-1].endswith("  EX-1 handed it in, open.")
    said = who_has.lines_of(who_has.listing(config, ws, [commit]))[-1]
    assert "This list knows no more of it." in said


def test_the_command_of_a_refusal_lists_them_from_any_folder(
    day: Day, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, commit = first(day)
    tip = day.head(day.item("EX-2", "b2", commit))
    (elsewhere := day.at / "elsewhere").mkdir()
    monkeypatch.chdir(elsewhere)
    capsys.readouterr()
    here = ["--workspace", str(day.root)]
    assert harness_cli.main(["work", "done", "EX-2", *here]) == 3
    said = capsys.readouterr().out
    [way] = [shlex.split(one) for one in said.split("`")[1::2] if " who " in one]
    assert way[:3] == ["harness", "radar", f"--workspace={day.root}"]
    assert way[3:] == ["who", "--commit", f"origin/main..{tip[:12]}", "--work=EX-2"]
    assert harness_cli.main(way[1:]) == 0
    said = capsys.readouterr().out
    assert f"{commit[:7]}  " in said and "EX-1 handed it in, open." in said


def many(day: Day, base: str, number: int, name: str) -> str:
    """So many commits on top of this one, on a branch of this name."""
    said = ""
    for n in range(number):
        said += (
            f"commit refs/heads/{name}\ncommitter Writer <w@example.org> {n} +0000\n"
        )
        said += "data 4\ntest\n" + (f"from {base}\n" if not n else "")
        said += f"M 100644 inline {name}\ndata <<END\n{n}\nEND\n"
    git(day.root, "fast-import", "--quiet", data=said.encode())
    return day.git(day.root, "rev-parse", name)


def handed_in(day: Day, commits: dict[str, str], began: str) -> None:
    """An item for each of these commits, as its start and its hand-in leave it."""
    with work.open_db(day.config, day.root, write=True) as db:
        for key, commit in commits.items():
            db.execute(
                "INSERT INTO work_items(id,title,created_at,updated_at)"
                " VALUES(?,'Other',1,1)",
                (key,),
            )
            for kind, entry in {
                "start": {"heads": {"repo": [began]}},
                "submit": {"trees": {"repo": ""}, "commits": {"repo": commit}},
            }.items():
                db.execute(
                    "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
                    " VALUES(?,?,?,1)",
                    (key, kind, json.dumps(entry)),
                )


@pytest.mark.parametrize("asked", ["a range", "each one", "each one, on no branch"])
def test_a_thousand_commits_beside_many_items_take_as_many_reads_as_one(
    day: Day, asked: str
) -> None:
    counts: list[tuple[int, int]] = []
    _, base = first(day)
    opened = files.open_sqlite
    for number, others in ((1, 1), (1000, 200)):
        tip = many(day, base, number, f"many-{number}")
        handed_in(day, {f"O-{number}-{n}": tip for n in range(others)}, base)
        with radar.open_db(day.config, day.root, write=True) as db:
            for n in range(others):
                row = landings.Landing(f"b-{n}", tip, tip, [f"b-{n}"], onto=base)
                landings.remember(db, "repo", replace(row, applied=True))
        words = [f"{base}..{tip}"]
        if "each one" in asked:
            words = day.git(day.root, "rev-list", words[0]).split()
        if "no branch" in asked:
            kept(day, f"refs/lead/many-{number}", tip)
            day.git(day.root, "update-ref", "-d", f"refs/heads/many-{number}")
        statements = list[str]()

        def traced(*args: Any, **how: Any) -> sqlite3.Connection:
            db = opened(*args, **how)
            db.set_trace_callback(statements.append)
            return db

        with (
            patch.object(files, "open_sqlite", traced),
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as runs,
        ):
            found = who_has.listing(day.config, day.root, words)
        [repo] = found["repos"]
        assert sum(len(one["commits"]) for one in repo["blocks"]) == number
        assert len(repo["blocks"][0]["said"]) == 2 * others
        counts.append((runs.call_count, len(statements)))
    assert counts[0] == counts[1]
    # There can be tens of thousands of other names. Only who needs them waits for them.
    assert counts[0][0] == (10 if "no branch" in asked else 7)
    print("Git processes and SQL statements for 1 and for 1,000 commits", counts)


def test_a_long_range_begins_with_what_is_known_and_counts_the_rest(day: Day) -> None:
    """Nobody handed in the older ones. They came with a merge."""
    old = base = day.head(day.root)
    day.start(day.root, "EX-1")
    for n in range(9):
        old = many(day, old, 7, f"old-{n}")
    tip = many(day, base, 23, "items")
    chain = day.git(day.root, "rev-list", "--reverse", f"{base}..{tip}").split()
    handed_in(day, {f"O-{n}": commit for n, commit in enumerate(chain)}, base)
    merge = ("commit-tree", f"{tip}^{{tree}}", "-p", old, "-p", tip, "-m", "both")
    asked = f"{base}..{day.git(day.root, *merge)}"
    found = who_has.listing(day.config, day.root, [asked])
    said, blocks = who_has.lines_of(found), found["repos"][0]["blocks"]
    assert sum(len(one["commits"]) for one in blocks) == 9 * 7 + 23 + 1
    # Of another year the list says which.
    assert re.fullmatch(r"[0-9a-f]{7}  \d\d \w{3} 19\d\d  Writer  test", said[0])
    shown = [one[:7] for one in said if re.match(r"[0-9a-f]{7}  ", one)]
    # Twenty of those that somebody handed in, and five blocks of seven of the others.
    assert shown[:20] == [commit[:7] for commit in chain[:20]]
    assert len(shown) == 20 + 5 * 5 and said.count("and 2 more, up to") == 0
    assert sum(one.startswith("and 2 more, up to ") for one in said) == 5
    left = "Commits left out here: 3 of which the store says more, and 29 others."
    assert said[-1] == f"{left} `--json` has them all."


def test_items_that_were_started_on_top_are_left_out_first(day: Day) -> None:
    """The usual unpublished root. EX-1 hands in after ten that went on from its commit."""
    there = day.folder("b1")
    day.start(there, "EX-1")
    commit = day.commit(there, "item", "wanted")
    handed_in(day, {f"O-{n}": commit for n in range(10)}, commit)
    day.submit(there, "EX-1")
    said = day.list(commit)
    assert len(said) == 2 + 8 + 1
    shown = [one.split()[3] for one in said[2:-1]]
    assert shown == [*(f"O-{n}" for n in range(7)), "EX-1"]
    assert said[-1] == "    and 3 more from the store. `--json` has them all."
