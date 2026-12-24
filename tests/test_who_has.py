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
    who_has,
    work,
)
from harness_core.leak.repository import git

# Somebody deleted the branch, and nobody had handed the commit in or landed it. Or that
# hand-in is damaged.
NO_TRACE = {
    *("nobody | gone | not handed in", "item | gone | not handed in"),
    "item | gone | handed in, which nobody can read",
}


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
    alone = "No other item handed it in and no other landing brought it" in str(said)
    assert alone is (
        "handed in" not in kind.replace("not handed in", "") and " | for " not in kind
    )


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
        "    No other item handed it in and no other landing brought it, as far as this machine knows.",
    ]
    assert run(day, *words, "--json") == 0
    said = json.loads(capsys.readouterr().out)["repos"][0]["blocks"][0]
    assert said["commits"][0]["commit"] == commit
    times = [one["at"] for one in said["said"]]
    assert times == sorted(times) and len(set(times)) == 3


@pytest.mark.parametrize(
    ("then", "where"),
    {
        "": "On 'main', not on 'origin/main'.",
        "pushed": "On 'origin/main'.",
        "lost": "On no branch any more.",
        "lost, and Git cleaned up": "Git doesn't have this commit any more.",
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
    # What is written down of it once more is no other landing.
    day.store(
        "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
        " SELECT work_id,kind,meta_json,1 FROM work_events WHERE kind='applied'"
    )
    if "cleaned" in then:
        thrown_away(day)
    said = day.list(commit)
    of = " for EX-1" if item else ""
    line = f"Landing {landed[:7]} of 'b1'{of}, made from {commit[:7]}. {where}"
    [one] = [x for x in said if "Landing" in x]
    assert one.endswith(line)
    # Only a landing that brought its item a new commit has a time. The others come last.
    assert one.strip().startswith("time not stored") is not bool(item)
    assert "1970" not in one
    assert item or one == said[-1]
    if not then:
        # Asked about the copy, the list still leads to the branch of the first one.
        copy = day.list(landed)
        alike = "It has the author, time and title of one made on 'b1'."
        assert f"    {alike} On 'main'." in copy
        assert any(line in x for x in copy)


def where(day: Day, commit: str) -> str:
    """What the list says of the branches of a commit."""
    return day.list(commit)[1].strip()


ALIKE = "It has the author, time and title of one made on"


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("way", ["cherry-pick", "amend"])
def test_a_copy_is_a_commit_of_its_own_and_says_what_it_looks_like(
    day: Day, way: str, gone: bool
) -> None:
    """Somebody has copied the commit of `b1` onto `b2`. EX-3 went on from the first one, and the lead lands `b1`."""
    there = day.folder("b1")
    commit = day.commit(there, "item", "wanted")
    other = day.folder("b2", commit if way == "amend" else "main")
    (other / "more").write_text("more")
    day.git(other, "add", "--", "more")
    if way == "amend":
        day.git(other, "commit", "-q", "--amend", "--no-edit")
    else:
        day.git(other, "commit", "-qm", "more")
        day.git(other, "cherry-pick", commit)
    day.folder("b3", commit)
    day.commit(day.root, "ahead")
    landed, copy = day.land("b1"), day.head(other)
    if gone:
        day.git(day.root, "worktree", "remove", "--force", str(there))
        day.git(day.root, "branch", "-qD", "b1")
        assert where(day, commit) == f"{ALIKE} 'b2'. On 'b3'."
        assert where(day, copy) == "Made on 'b2'. On 'b2'."
        assert where(day, landed) == f"{ALIKE} 'b2'. On 'main'."
    else:
        assert where(day, commit) == f"Made on 'b1'. {ALIKE} 'b2'. On 'b1', 'b3'."
        assert where(day, copy) == f"Made on 'b2'. {ALIKE} 'b1'. On 'b2'."
        assert where(day, landed) == f"{ALIKE} 'b1', 'b2'. On 'main'."


def test_what_its_maker_put_on_a_newer_base_leads_to_that_branch(day: Day) -> None:
    there = day.folder("b1")
    commit = day.commit(there, "item", "wanted")
    other = day.folder("b2", commit)
    day.commit(day.root, "ahead")
    for folder in (there, other):
        day.git(folder, "rebase", "-q", "main")
    # That one like it was made there says nothing new of a commit that is there.
    assert where(day, day.head(there)) == "On 'b1'."
    day.commit(other, "own")
    assert (
        where(day, day.git(other, "rev-parse", "HEAD~1")) == f"{ALIKE} 'b1'. On 'b2'."
    )
    day.folder("b3", commit)
    assert where(day, commit) == "Made on 'b1', which does not have it. On 'b3'."
    commit = day.commit(there, "other")
    day.git(there, "commit", "-q", "--amend", "-m", "again")
    lost = "Made on 'b1', which does not have it. On no branch here."
    assert where(day, commit) == lost


def test_the_same_words_in_the_same_second_are_still_two_commits(
    day: Day, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All agents of a person commit under one name. `b2` is put on a newer base after that."""
    now = next(day.clock)
    day.clock = itertools.repeat(now)
    one, two = (day.commit(day.folder(name), name, "wip") for name in ("b1", "b2"))
    of_other_words = day.commit(day.folder("b5"), "b5", "tidy")
    with monkeypatch.context() as other:
        other.setenv("GIT_AUTHOR_NAME", "Somebody else")
        of_another = day.commit(day.folder("b3"), "b3", "wip")
    day.clock = itertools.repeat(now + 1)
    a_second_later = day.commit(day.folder("b4"), "b4", "wip")
    assert where(day, of_another) == "Made on 'b3'. On 'b3'."
    assert where(day, a_second_later) == "Made on 'b4'. On 'b4'."
    assert where(day, of_other_words) == "Made on 'b5'. On 'b5'."
    assert where(day, one) == f"Made on 'b1'. {ALIKE} 'b2'. On 'b1'."
    assert where(day, two) == f"Made on 'b2'. {ALIKE} 'b1'. On 'b2'."
    day.commit(day.root, "ahead")
    day.git(day.at / "b2", "rebase", "-q", "main")
    # Which of the two it was made from is written down nowhere.
    copy = day.head(day.at / "b2")
    assert where(day, copy) == f"{ALIKE} 'b1', 'b2'. On 'b2'."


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
    lost = "Made on 'main', which does not have it."
    assert where(day, commit) == f"{lost} On 'refs/heads/origin/main'."


@pytest.mark.parametrize("apart", ["\u2028", "\x85", "\r"])
def test_no_letter_in_a_name_hides_a_commit(
    day: Day, monkeypatch: pytest.MonkeyPatch, apart: str
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", f"Some{apart}body")
    commit = day.commit(day.folder("b1"), "item", f"one{apart}two")
    [first, branches, _] = day.list(commit)
    assert first.endswith("  Some?body  one?two")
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
    alike = "Each has the author, time and title of one made on 'b1'. On 'main'."
    assert f"    {alike}" in day.list(f"{landed}~2..{landed}")
    three = day.folder("b3", commit)
    day.commit(three, "before the start")
    day.start(three, "EX-3")
    day.commit(three, "after it")
    day.submit(three, "EX-3")
    day.git(day.root, "worktree", "remove", "--force", str(there))
    day.git(day.root, "branch", "-qD", "b1")
    line = f"Landing {landed[:7]} of 'b1', made from {tip[:7]}. On 'main', not on"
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


def test_landings_without_a_time_stand_in_the_order_they_were_made(day: Day) -> None:
    _, commit = first(day)
    before = day.commit(day.root, "ahead")
    lost = day.land("b1")
    day.git(day.root, "reset", "-q", "--hard", before)
    day.commit(day.root, "instead")
    again = day.land("b1")
    said = [line.split()[4] for line in day.list(commit) if "Landing" in line]
    assert said == [lost[:7], again[:7]]


def test_of_two_landings_of_a_commit_nobody_knows_which_one_has_the_time(
    day: Day,
) -> None:
    """The root had the first commit already. It went back to the line, and EX-1 is landed again."""
    there, commit = first(day)
    tip = day.commit(there, "more")
    day.git(day.root, "merge", "-q", "--ff-only", commit)
    assert day.land("b1", "EX-1") == tip
    [one] = [x for x in timeless(day.list(tip)) if "Landing" in x]
    assert one.startswith("    TIME     Landing")
    day.git(day.root, "reset", "-q", "--hard", "origin/main")
    assert day.land("b1", "EX-1") == tip
    # The first landing did not bring this one, and the item has a time of that alone.
    [one] = [x for x in day.list(commit) if "Landing" in x]
    assert one.startswith("    time not stored  Landing")
    said = [x for x in day.list(tip) if "Landing" in x]
    assert len(said) == 2 and all("time not stored" in one for one in said)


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
    # EX-2 had this very commit already, so the landing wrote no entry with a time.
    line = f"Landing {landed[:7]} of 'b2' for EX-2, which asks. On 'main', not on"
    assert f"    time not stored  {line}" in said


@pytest.mark.parametrize("version", ["this one", "one before it"])
@pytest.mark.parametrize("way", ["as a copy", "as it was"])
def test_what_was_landed_for_an_item_is_no_hand_in_of_it(
    day: Day, way: str, version: str
) -> None:
    """The landing writes its result onto the item. EX-1 never handed the second commit in."""
    there, commit = first(day)
    if version != "this one":
        older(day)
        assert "EX-1 handed it in, open." in "\n".join(day.list(commit))
    second = day.commit(there, "second")
    if way == "as a copy":
        day.commit(day.root, "ahead")
    landed = day.land("b1", "EX-1")
    assert (landed != second) is (way == "as a copy")
    for one in {second, landed}:
        said = "\n".join(day.list(one))
        assert "handed it in, open" not in said
        assert f"Landing {landed[:7]} of 'b1' for EX-1" in said


# An older version did not write down what was checked out at the start.
@pytest.mark.parametrize("wrote", ["", "{}", "{"])
def test_an_item_that_is_opened_again_did_not_start_from_its_own_commit(
    day: Day, wrote: str
) -> None:
    there, commit = first(day)
    day.give_up("EX-1")
    day.start(there, "EX-1")
    day.commit(there, "later")
    day.submit(there, "EX-1")
    if wrote:
        begun = "(SELECT min(id) FROM work_events WHERE kind='start')"
        day.store(f"UPDATE work_events SET meta_json=? WHERE id={begun}", wrote)
    said = str(day.list(commit))
    assert "EX-1 handed it in, open." in said and "already there" not in said
    unknown = "Nobody knows if it was there when EX-1 started."
    assert (unknown in said) is bool(wrote)


def test_of_a_start_that_git_threw_away_nobody_can_say_what_it_had(day: Day) -> None:
    """EX-3 started on the root while that was further on. The root went back since."""
    commit = day.commit(day.root, "item", "wanted")
    day.commit(day.root, "more")
    day.start(day.root, "EX-3")
    three = day.folder("b3", commit)
    day.submit(three, "EX-3")
    begun = "EX-3 handed it in, open. It was already there when EX-3 started."
    assert begun in str(day.list(commit))
    day.git(day.root, "reset", "-q", "--hard", commit)
    thrown_away(day)
    unknown = "EX-3 handed it in, open. Nobody knows if it was there when EX-3 started."
    assert unknown in str(day.list(commit))
    found = who_has.listing(day.config, day.root, [commit])
    [row] = found["repos"][0]["blocks"][0]["said"]
    assert row["there_at_its_start"] is None


def older(day: Day, wrote: str = "$.commits") -> None:
    """The hand-ins as the version before this one wrote them down, or one before that."""
    names = "'$.commits', '$.trees'" if wrote == "nothing" else f"'{wrote}'"
    day.store(
        f"UPDATE work_events SET meta_json=json_remove(meta_json, {names}) WHERE kind='submit'"
    )


@pytest.mark.parametrize("item", ["EX-1", ""])
@pytest.mark.parametrize("read", [True, False])
def test_a_landing_does_not_take_the_hand_in_of_an_older_version_away(
    day: Day, item: str, read: bool
) -> None:
    """The branch of EX-1 is landed as it was, so that is the very commit that EX-1 had handed in."""
    _, commit = first(day)
    older(day)
    assert day.land("b1", item) == commit
    if not read:
        unreadable(day, "landings")
    assert "EX-1 handed it in, open." in str(day.list(commit))


@pytest.mark.parametrize("read", [True, False])
def test_another_branch_that_was_landed_for_an_item_is_no_hand_in_of_it(
    day: Day, read: bool
) -> None:
    first(day)
    older(day)
    commit = day.commit(day.folder("b2"), "other")
    assert day.land("b2", "EX-1") == commit
    if not read:
        unreadable(day, "landings")
    assert "handed it in, open" not in str(day.list(commit))


def test_what_a_hand_in_had_that_nobody_wrote_down_is_not_said_to_be_lost(
    day: Day,
) -> None:
    """An older version wrote the last one down, and a landing put its own commit in that place."""
    there, commit = first(day)
    day.commit(there, "more")
    day.submit(there, "EX-1")
    last = "(SELECT max(id) FROM work_events WHERE kind='submit')"
    day.store(
        "UPDATE work_events SET meta_json=json_remove(meta_json,'$.commits')"
        f" WHERE id={last}"
    )
    day.commit(day.root, "ahead")
    day.land("b1", "EX-1")
    [said] = [one for one in timeless(day.list(commit)) if "handed it in" in one]
    assert said == "    TIME     EX-1 handed it in, open."


@pytest.mark.parametrize("wrote", ["all", "$.commits", "nothing"])
def test_a_hand_in_by_an_older_build_takes_no_time_from_the_one_before(
    day: Day, wrote: str
) -> None:
    """Two builds side by side. The older one writes down that there was a hand-in, and no more."""
    _, commit = first(day)
    if wrote != "all":
        older(day, wrote)
    with work.open_db(day.config, day.root) as db:
        [(at,)] = db.execute("SELECT created_at FROM work_events WHERE kind='submit'")
    day.store(
        "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
        " VALUES('EX-1','submit','{}',?)",
        next(day.clock),
    )
    [row] = who_has.listing(day.config, day.root, [commit])["repos"][0]["blocks"][0][
        "said"
    ]
    assert row["at"] == (None if wrote == "nothing" else at)
    assert row["gone_since"] is row["unknown_since"] is None


def test_what_a_hand_in_says_itself_counts_more_than_what_is_on_record(
    day: Day,
) -> None:
    _, commit = first(day)
    other = day.commit(day.folder("b5"), "other")
    places = [{"checkout": "/gone/b5", "branch": "b5", "commit": other}]
    day.store("UPDATE work_items SET scope_json=?", json.dumps({"repo": places}))
    assert "EX-1" in str(day.list(commit)) and "EX-1" not in str(day.list(other))
    older(day)
    assert "EX-1" not in str(day.list(commit)) and "EX-1" in str(day.list(other))


def test_of_a_hand_in_that_git_threw_away_nobody_can_say_what_it_lacks(
    day: Day,
) -> None:
    """EX-1 hands in one more commit on top, and makes that one anew without handing in again."""
    there, commit = first(day)
    day.commit(there, "more")
    day.submit(there, "EX-1")
    day.git(there, "commit", "-q", "--amend", "-m", "again")
    thrown_away(day)
    [said] = [one for one in timeless(day.list(commit)) if "EX-1" in one]
    lost = "Git doesn't have the commit of its hand-in of TIME any more."
    assert said.endswith(f"EX-1 handed it in, open. {lost}")


def test_an_item_that_hands_in_after_a_landing_has_that_on_record(day: Day) -> None:
    """EX-1 goes on from what was landed for it, and an older version writes down its next hand-in."""
    there, _ = first(day)
    day.commit(day.root, "ahead")
    landed = day.land("b1", "EX-1")
    day.git(there, "reset", "-q", "--hard", landed)
    commit = day.commit(there, "more")
    day.submit(there, "EX-1")
    older(day)
    said = str(day.list(commit))
    assert "EX-1 handed it in, open." in said and "time not stored" not in said


def test_a_wait_for_the_deployment_is_no_time_of_a_landing(day: Day) -> None:
    """It names no repository, and says nothing of what EX-1 has on record there."""
    first(day)
    older(day)
    landed = day.land("b1", "EX-1")
    entry = json.dumps({"landed_sha": landed, "environment": "qa"})
    day.store(
        "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
        " VALUES('EX-1','applied',?,1)",
        entry,
    )
    [_, _, given, landing] = timeless(day.list(landed))
    assert given == "    TIME     EX-1 handed it in, open."
    assert landing.startswith(f"    time not stored  Landing {landed[:7]} of 'b1'")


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


def test_a_hand_in_that_came_after_says_that_it_lacks_the_commit(day: Day) -> None:
    there, commit = first(day)
    day.git(there, "reset", "-q", "--hard", f"{commit}~1")
    day.commit(there, "other")
    day.submit(there, "EX-1")
    [said] = [one for one in timeless(day.list(commit)) if "EX-1" in one]
    assert said.endswith("in, open. Its hand-in of TIME does not have it any more.")
    for status, state in {
        **{"done": "closed", "landed": "closed", "awaiting_deployment": "open"},
        "closed_unverified": "closed unverified",
    }.items():
        day.store("UPDATE work_items SET status=?", status)
        assert f"EX-1 handed it in, {state}. Its" in str(day.list(commit))
    # Nobody can read what that hand-in had.
    last = "(SELECT max(id) FROM work_events WHERE kind='submit')"
    day.store(f"UPDATE work_events SET meta_json='{{' WHERE id={last}")
    day.store("UPDATE work_items SET scope_json='{}'")
    said = str(day.list(commit))
    assert "EX-1 handed it in" in said and "any more" not in said


BROKEN = {
    "work_events SET meta_json='{' WHERE kind='submit'": "a hand-in",
    "work_events SET meta_json='{\"trees\": \"x\"}' WHERE kind='submit'": "a hand-in",
    "work_events SET meta_json='{\"trees\": 1}' WHERE kind='submit'": "a hand-in",
    'work_events SET meta_json=\'{"commits": ["x"], "trees": {}}\' WHERE kind=\'submit\'': "a hand-in",
    'work_events SET meta_json=\'{"commits": {"repo": "x"}, "trees": {}}\' WHERE kind=\'submit\'': "a hand-in",
    "work_events SET meta_json='[]' WHERE kind='start'": "the start",
    'work_events SET meta_json=\'{"heads": {"repo": ["x"]}}\' WHERE kind=\'start\'': "the start",
    "work_events SET meta_json='{\"heads\": {\"repo\": 7}}' WHERE kind='start'": "the start",
    'work_events SET meta_json=\'{"heads": {"repo": ""}}\' WHERE kind=\'start\'': "the start",
    "work_items SET scope_json='{' WHERE 1": "where the work",
}


@pytest.mark.parametrize("broken", BROKEN)
def test_an_entry_that_nobody_can_read_is_named_and_hides_nothing_else(
    day: Day, capsys: pytest.CaptureFixture[str], broken: str
) -> None:
    _, commit = first(day)
    day.item("EX-3", "b3", commit)
    alone = day.commit(day.folder("b4"), "alone")
    day.store(f"UPDATE {broken} AND {'id' if 'items' in broken else 'work_id'}='EX-1'")
    capsys.readouterr()
    assert run(day, "--commit", commit, alone) == 1
    said = capsys.readouterr().out
    assert f"{alone[:7]}  " in said and "No item handed it in" not in said
    assert f"something can be missing above: {BROKEN[broken]} of EX-1" in said
    assert "EX-3 handed it in, open. It was already there when EX-3 started." in said
    # What is on record can be of a hand-in that nobody can read.
    assert ("EX-1 handed it in" in said) is (BROKEN[broken] != "a hand-in")


@pytest.mark.parametrize(
    "entry", ['{"landed_sha": 123, "repo": "repo"}', '{"landed_sha": 123}', "{"]
)
def test_a_landing_that_nobody_can_read_in_an_item_is_named(
    day: Day, entry: str
) -> None:
    """What is on record can be of that landing. So it says nothing of the hand-in before it."""
    _, commit = first(day)
    older(day)
    day.store(
        "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
        " VALUES('EX-1','applied',?,1)",
        entry,
    )
    said = str(day.list(commit))
    assert "something can be missing above: a landing of EX-1 from 01 Jan 1970" in said
    assert "handed it in" not in said


def test_a_hand_in_that_nobody_can_read_is_not_said_to_lack_anything(day: Day) -> None:
    """EX-1 hands in without the commit, and then once more. That last entry is damaged."""
    there, commit = first(day)
    day.git(there, "reset", "-q", "--hard", f"{commit}~1")
    day.commit(there, "other")
    day.submit(there, "EX-1")
    day.store(
        "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
        " VALUES('EX-1','submit','{',?)",
        next(day.clock) + 86_400 * 800,
    )
    [said] = [one for one in timeless(day.list(commit)) if "handed it in" in one]
    # The one before it is what the list speaks of.
    assert said.endswith("Its hand-in of TIME does not have it any more.")


def test_an_older_landing_does_not_claim_what_was_there_before_it(day: Day) -> None:
    """The last landing by an older version, which did not write down where it began."""
    before = day.commit(day.root, "before")
    landed = day.commit(day.root, "landed")
    with radar.open_db(day.config, day.root, write=True) as db:
        landings.remember(db, "repo", landings.Landing("b9", landed, landed, ["b9"]))
    # Every branch has the first commit of all, and the two others are one block.
    asked = {f"{before}~1": "It", before: "It", f"{before}~1..{landed}": "They"}
    for one, may in asked.items():
        said = str(day.list(one))
        assert f"Landing {landed[:7]}. On 'main', not on 'origin/main'." in said
        assert f"'origin/main'. {may} can have been there before." in said


def test_a_landing_that_was_lost_does_not_claim_what_was_there_before_it(
    day: Day,
) -> None:
    """The root went back behind the place where that landing began, and Git cleaned up."""
    commit = day.commit(day.root, "item", "wanted")
    there = day.folder("b1")
    day.commit(there, "more")
    day.commit(day.root, "ahead")
    landed = day.land("b1")
    assert "Landing" not in str(day.list(commit))
    day.git(day.root, "reset", "-q", "--hard", commit)
    # The tip of `b1` still has the commit. Whether that landing began above it, nobody can say.
    thrown_away(day)
    lost = f"Landing {landed[:7]} of 'b1', made from {day.head(there)[:7]}."
    maybe = "Git doesn't have this commit any more. It can have been there before."
    assert f"{lost} {maybe}" in str(day.list(commit))


def test_a_log_that_nobody_can_read_is_named(day: Day) -> None:
    _, commit = first(day)
    (day.root / ".git/logs/refs/heads/b1").write_text("cut off")
    said = day.list(commit)
    assert "    On 'b1'." in said and "EX-1 handed it in, open." in str(said)
    assert said[-1].endswith("missing above: Git's log of 'b1' in repo.")


def test_a_log_can_name_a_commit_that_git_no_longer_has(day: Day) -> None:
    there, commit = first(day)
    lost = day.commit(there, "lost")
    day.git(there, "reset", "-q", "--hard", commit)
    (day.root / f".git/objects/{lost[:2]}/{lost[2:]}").unlink()
    assert where(day, commit) == "Made on 'b1'. On 'b1'."


def test_a_branch_whose_commit_is_gone_is_named(day: Day) -> None:
    """After a power cut Git can lack what it wrote last."""
    _, commit = first(day)
    lost = day.commit(day.folder("b2", commit), "lost")
    (day.root / f".git/objects/{lost[:2]}/{lost[2:]}").unlink()
    said = day.list(commit, day.head(day.root))
    assert "EX-1 handed it in, open." in str(said) and "No item" not in str(said)
    assert said[-1].endswith("missing above: the commit of 'b2' in repo.")


def test_a_landing_that_nobody_can_read_is_named(day: Day) -> None:
    _, commit = first(day)
    with radar.open_db(day.config, day.root, write=True) as db:
        db.execute(
            "CREATE TABLE landed(id INTEGER PRIMARY KEY, repo TEXT, row TEXT, UNIQUE(repo,row))"
        )
        db.execute("INSERT INTO landed(repo,row) VALUES('repo','[')")
    said = day.list(commit, day.head(day.root))
    assert said[-1].endswith("something can be missing above: a landing in repo.")
    assert "EX-1 handed it in, open." in str(said) and "No item" not in str(said)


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
    commit = day.commit(day.folder("b1"), "item", "wanted")
    day.start(day.root, "EX-1")
    at = unreadable(day, what)
    capsys.readouterr()
    assert run(day, "--commit", commit) == 1
    said = capsys.readouterr().out
    assert f"The {what} of this workspace can't be read (SQLITE_NOTADB)" in said
    assert "Made on 'b1'. On 'b1'." in said and "No item" not in said
    assert f"look at {at}" in said


def test_of_a_line_that_was_never_fetched_nobody_says_what_it_lacks(day: Day) -> None:
    _, commit = first(day)
    day.commit(day.root, "ahead")
    landed = day.land("b1")
    settings = '[parity]\nline = "origin/release"\n'
    (day.root / ".harness.toml").write_text(settings)
    line = f"Landing {landed[:7]} of 'b1', made from {commit[:7]}. On 'main'."
    [said] = [one for one in day.list(commit) if "Landing" in one]
    assert said.endswith(line)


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
        landings.remember(db, "clone", landings.Landing("b1", commit, commit, ["b1"]))
    capsys.readouterr()
    words = ["radar", "who", "--commit", commit, "--workspace", str(clone)]
    assert harness_cli.main(words) == 1
    said = capsys.readouterr().out
    assert "    On 'origin/b1'." in said and "No item" not in said
    # Nobody can say here that `origin/main` lacks it.
    assert f"Landing {commit[:7]}. On 'origin/b1'. It can have been" in said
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
    assert run(day, "--commit", commit) == 0
    assert timeless(capsys.readouterr().out.splitlines()) == [
        f"{commit[:7]}  TIME  Writer  ends?[2J here",
        "    Made on 'b1'. On 'b1'.",
        "    No item handed it in and no landing brought it, as far as this machine knows.",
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


def handed_in(day: Day, commits: dict[str, str]) -> None:
    """An item for each of these commits, as a hand-in leaves it."""
    with work.open_db(day.config, day.root, write=True) as db:
        for key, commit in commits.items():
            source = {"checkout": f"/gone/{key}", "branch": key, "commit": commit}
            db.execute(
                "INSERT INTO work_items(id,title,scope_json,created_at,updated_at)"
                " VALUES(?,'Other',?,1,1)",
                (key, json.dumps({"repo": [source]})),
            )
            db.execute(
                "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
                " VALUES(?,'submit',?,1)",
                (key, json.dumps({"trees": {}, "commits": {"repo": commit}})),
            )


@pytest.mark.parametrize("asked", ["a range", "each one"])
def test_a_thousand_commits_beside_many_items_take_as_many_reads_as_one(
    day: Day, asked: str
) -> None:
    counts: list[tuple[int, int]] = []
    _, base = first(day)
    opened = files.open_sqlite
    for number, others in ((1, 1), (1000, 200)):
        tip = many(day, base, number, f"many-{number}")
        handed_in(day, {f"O-{number}-{n}": tip for n in range(others)})
        with radar.open_db(day.config, day.root, write=True) as db:
            for n in range(others):
                row = landings.Landing(f"b-{n}", tip, tip, [f"b-{n}"], onto=base)
                landings.remember(db, "repo", replace(row, applied=True))
        words = [f"{base}..{tip}"]
        if asked == "each one":
            words = day.git(day.root, "rev-list", words[0]).split()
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
    print("Git processes and SQL statements for 1 and for 1,000 commits", counts)


def test_a_long_range_begins_with_what_is_known_and_counts_the_rest(day: Day) -> None:
    """Nobody handed in the older ones. They came with a merge."""
    old = base = day.head(day.root)
    day.start(day.root, "EX-1")
    for n in range(9):
        old = many(day, old, 7, f"old-{n}")
    tip = many(day, base, 23, "items")
    chain = day.git(day.root, "rev-list", "--reverse", f"{base}..{tip}").split()
    handed_in(day, {f"O-{n}": commit for n, commit in enumerate(chain)})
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
    """The usual unpublished root. EX-1 hands in after ten that went on from its commit, as far as anybody knows."""
    there = day.folder("b1")
    day.start(there, "EX-1")
    commit = day.commit(there, "item", "wanted")
    handed_in(day, {f"O-{n}": commit for n in range(10)})
    begun = json.dumps({"heads": {"repo": [commit]}})
    day.store(
        "INSERT INTO work_events(work_id,kind,meta_json,created_at)"
        " SELECT id,'start',?,1 FROM work_items WHERE id!='EX-1'",
        begun,
    )
    # An older version did not write down where this one began.
    day.store(
        "UPDATE work_events SET meta_json='' WHERE kind='start' AND work_id='O-9'"
    )
    day.submit(there, "EX-1")
    said = day.list(commit)
    assert len(said) == 2 + 8 + 1
    shown = [one.split()[3] for one in said[2:-1]]
    assert shown == [*(f"O-{n}" for n in range(6)), "O-9", "EX-1"]
    assert said[-1] == "    and 3 more from the store. `--json` has them all."
