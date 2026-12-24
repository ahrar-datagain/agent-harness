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
        "    No other item handed it in and no other landing brought it, as far as this workspace knows.",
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
    lost = "Made on 'b1', which does not have it."
    assert where(day, commit) == f"{lost} On 'b3'."
    assert where(day, day.head(there)) == "On 'b1'."
    other = day.folder("b2", "main~1")
    day.commit(other, "more")
    day.git(other, "cherry-pick", commit)
    assert where(day, day.head(other)) == "Made on 'b2'. On 'b2'."
    day.commit(day.root, "further")
    assert where(day, day.land("b1")) == "On 'main'."
    before = day.commit(there, "own")
    day.git(there, "commit", "-q", "--amend", "-m", "again")
    assert where(day, before) == f"{lost} On no branch here."
    assert where(day, day.head(there)) == "Made on 'b1'. On 'b1'."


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
    [repo] = who_has.listing(day.config, day.root, [commit])["repos"]
    [row] = repo["blocks"][0]["said"]
    assert row["at"] < row["gone_since"] == next(day.clock) - 5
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
        "    Made on 'b1', which does not have them. On 'b3'.",
        "    TIME     EX-1 handed them in, open."
        " Its hand-in of TIME does not have them any more.",
        "    TIME     EX-3 handed them in, open."
        " They were already there when EX-3 started.",
    ]


# Everything that the list ever says of something that is not there.
DENIALS = (
    "Made on 'b1', which does not have it.",
    "Its hand-in of TIME does not have it any more.",
    "On 'main', not on 'origin/main'.",
    "On no branch any more.",
    "On no branch here.",
    "No item handed it in and no landing brought it",
)
NOWHERE = "1" * 40


def denied(day: Day) -> list[str]:
    """A day on which it says all of that, and the two commits to ask about."""
    there, commit = first(day)
    day.item("EX-3", "b3", commit)
    day.item("EX-4", "b4", "main")
    before = day.commit(day.root, "ahead")
    day.land("b1")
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


def test_what_is_not_there_is_denied_after_a_look_at_everything(
    day: Day, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = denied(day)
    capsys.readouterr()
    assert run(day, "--commit", *asked) == 0
    said = "\n".join(timeless(capsys.readouterr().out.splitlines()))
    assert [one for one in DENIALS if one not in said] == []
    assert "Nobody can look" not in said


def rewrite(day: Day, item: str, kind: str, entry: str) -> None:
    day.store(
        f"UPDATE work_events SET meta_json={entry} WHERE work_id=? AND kind=?",
        *(item, kind),
    )


# An older version wrote down the trees alone, and one before that neither.
HANDED_IN = (
    "json_remove(meta_json, '$.commits')",
    "json_remove(meta_json, '$.commits', '$.trees')",
    f"json_set(meta_json, '$.commits.repo', '{NOWHERE}')",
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
        return "a hand-in of EX-4 from TIME"
    if what in STARTED:
        rewrite(day, "EX-1", "start", what)
        return "what EX-1 started from"
    if what == "the commit of a hand-in, never made":
        (day.at / "b4" / "item").write_text("not committed")
        day.submit(day.at / "b4", "EX-4")
        return "a hand-in of EX-4 from TIME"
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
        "a landing": ((NOWHERE, NOWHERE), f"the landing {NOWHERE[:7]}"),
        "what a landing was made from": ((root, NOWHERE), f"the landing {root[:7]}"),
        "what a landing made": ((NOWHERE, root), f"the landing {NOWHERE[:7]}"),
        "where a landing began": (
            (three, three),
            f"where the landing {three[:7]} began",
        ),
        "a landing that is damaged": ((root, root), "a landing in repo"),
        "all landings but the last": (
            (root, root),
            f"what was landed before {root[:7]}",
        ),
    }[what]
    landed = landings.Landing("b8", *row, ["b8"], onto=NOWHERE, applied=True)
    if "all landings" in what:
        # An older version did not keep them, and wrote down no more than that.
        landed = landings.Landing("b8", *row, ["b8"])
    with radar.open_db(day.config, day.root, write=True) as db:
        landings.remember(db, "repo", landed)
        if "damaged" in what:
            db.execute(
                "UPDATE landed SET row='[' WHERE id=(SELECT max(id) FROM landed)"
            )
    return says


@pytest.mark.parametrize(
    "what",
    [
        *(*HANDED_IN, *STARTED, "the commit of a hand-in, never made"),
        *("refs/remotes/origin/main", "refs/heads/b4", "a log", "the older history"),
        *("a landing", "what a landing was made from", "what a landing made"),
        *("where a landing began", "a landing that is damaged"),
        "all landings but the last",
    ],
)
def test_nothing_is_denied_once_a_single_thing_is_missing(
    day: Day, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """That is named once, and all that is there is still said."""
    asked = denied(day)
    says = take_away(day, what)
    capsys.readouterr()
    assert run(day, "--commit", *asked) == 1
    out = timeless(capsys.readouterr().out.splitlines())
    said = "\n".join(out)
    assert [one for one in DENIALS if one in said] == []
    for fact in (
        *("    Made on 'b1'. On 'b3'", "    Made on 'b5'.", "EX-1 handed it in, open."),
        *("It was already there when EX-3 started.", "On 'main'."),
    ):
        assert fact in said
    ending = "Nobody can look into this, so something can be missing above:"
    assert out[-1] == f"{ending} {says}."
    # Whoever reads the data is told no more than that.
    [repo] = who_has.listing(day.config, day.root, asked)["repos"]
    rows = [row for block in repo["blocks"] for row in block["said"]]
    assert repo["line"] == "" and not any(row.get("gone_since") for row in rows)
    assert not any(row.get("there_at_its_start") is False for row in rows)


@pytest.mark.parametrize(
    ("days", "way", "asks_landing"),
    [
        *((0, "before", True), (3, "before", False), (3, "after", True)),
        (3, "before, and Git has no log of it", True),
        (0, "before, and the root had that one before both", True),
    ],
)
def test_what_is_older_than_a_commit_cannot_have_it(
    day: Day, days: int, way: str, asks_landing: bool
) -> None:
    """Nobody knows what EX-4 handed in, nor what a landing before or after its own one brought.

    So many days later EX-1 makes the commit.
    """
    day.item("EX-4", "b4", "main")
    rewrite(day, "EX-4", "submit", "'{}'")
    lost = landings.Landing("b8", NOWHERE, NOWHERE, ["b8"], onto=NOWHERE, applied=True)
    if "had that one" in way:
        day.clock = itertools.count(int(time.time()) - 9 * 86_400)
        day.git(day.root, "merge", "-q", "--ff-only", "b4")
        day.git(day.root, "reset", "-q", "--hard", "origin/main")
    for one in ("b4", "lost") if way == "after" else ("lost", "b4"):
        if one == "b4":
            day.land("b4")
        else:
            with radar.open_db(day.config, day.root, write=True) as db:
                landings.remember(db, "repo", lost)
    if "no log" in way:
        day.git(day.root, "reflog", "expire", "--expire=now", "--all")
    day.clock = itertools.count(int(time.time()) + days * 86_400)
    _, commit = first(day)
    said = day.list(commit)[-1]
    assert (f"the landing {NOWHERE[:7]}" in said) is asks_landing
    assert ("a hand-in of EX-4" in said) is (days == 0)
    assert ("EX-1 handed it in" in said) is not (asks_landing or not days)


@pytest.mark.parametrize("days", [0, 3])
def test_an_older_build_beside_this_one_keeps_its_last_landing_alone(
    day: Day, days: int
) -> None:
    """This version landed `b4` nine days ago. The older one lands now, and so many days later EX-1 makes the commit."""
    now = int(time.time())
    tip = day.commit(day.folder("b4"), "of this version")
    day.clock = itertools.count(now - 9 * 86_400)
    day.git(day.root, "merge", "-q", "--ff-only", "b4")
    day.clock = itertools.count(now)
    last = day.commit(day.root, "of the older one")
    landed = landings.Landing("b4", tip, tip, ["b4"], onto=f"{tip}~1", applied=True)
    with radar.open_db(day.config, day.root, write=True) as db:
        landings.remember(db, "repo", landed)
        db.execute(
            "INSERT INTO meta(key,value) VALUES('last_apply:repo',?)",
            (json.dumps(["b8", last, last, ["b8"]]),),
        )
    day.clock = itertools.count(now + days * 86_400)
    _, commit = first(day)
    asked = f"what was landed before {last[:7]}" in day.list(commit)[-1]
    assert asked is (days == 0)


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
    assert "No item handed it in" in day.list(new)[-1]


def test_commits_that_stand_together_are_as_old_as_the_first(day: Day) -> None:
    """Nobody knows what EX-1 handed in. It made the second commit three days later."""
    there, _ = first(day)
    rewrite(day, "EX-1", "submit", "'{}'")
    day.clock = itertools.count(int(time.time()) + 3 * 86_400)
    new = day.commit(there, "more")
    assert "a hand-in of EX-1" in day.list(f"main..{new}")[-1]
    assert "No item handed it in" in day.list(new)[-1]


def test_of_a_hand_in_that_nobody_can_look_into_the_list_says_nothing(day: Day) -> None:
    """Whoever made the commit has a clock that is two days ahead. So the list takes the second hand-in for an older one."""
    there = day.folder("b1")
    day.start(there, "EX-1")
    before, day.clock = day.clock, itertools.count(int(time.time()) + 2 * 86_400)
    commit = day.commit(there, "item", "wanted")
    day.clock = before
    day.submit(there, "EX-1")
    day.submit(there, "EX-1")
    day.store(
        "UPDATE work_events SET meta_json='{}'"
        " WHERE id=(SELECT max(id) FROM work_events WHERE kind='submit')"
    )
    assert day.list(commit)[-1].endswith("  EX-1 handed it in, open.")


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
    "entry",
    [
        # It waits for its deployment. That is no landing.
        '{"landed_sha": "COMMIT", "environment": "qa"}',
        *('{"landed_sha": "COMMIT", "repo": 1}', '{"landed_sha": [], "repo": "repo"}'),
        *("{", "[]", ""),
    ],
)
def test_a_landing_whose_time_nobody_can_read_has_none(day: Day, entry: str) -> None:
    first(day)
    day.commit(day.root, "ahead")
    landed = day.land("b1", "EX-1")
    entry = entry.replace("COMMIT", landed)
    day.store("UPDATE work_events SET meta_json=? WHERE kind='applied'", entry)
    [said] = [one for one in day.list(landed) if "Landing" in one]
    assert said.startswith("    time not stored  Landing")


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
    asked = denied(day)
    at = unreadable(day, what)
    capsys.readouterr()
    assert run(day, "--commit", *asked) == 1
    said = "\n".join(timeless(capsys.readouterr().out.splitlines()))
    assert f"The {what} of this workspace can't be read (SQLITE_NOTADB)" in said
    assert f"look at {at}" in said and "Made on 'b1'. On 'b3'" in said
    assert [one for one in DENIALS if one in said] == []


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
    assert f"Landing {commit[:7]}. On 'origin/b1'.\n" in said
    assert "missing above: the older history of clone (a shallow clone), " in said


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
        f"{commit[:7]}  TIME  Writer  ends?[2J here",
        "    Made on 'b1'. On 'b1'.",
        "    No item handed it in and no landing brought it, as far as this workspace knows.",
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
    assert "No item handed it in" in said and "as far as this workspace knows" in said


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


@pytest.mark.parametrize("asked", ["a range", "each one"])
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
