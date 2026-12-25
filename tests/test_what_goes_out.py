"""What a scan of a range finds, whatever a clock said.

It decides what leaves the house: a landing, a push and a release all ask it. After a clock that was
behind Git also names published commits as part of a range, so it can find too much. But whatever was
never published on the very side that the range leaves out is always found.
"""

from collections.abc import Generator
from contextlib import contextmanager

import pytest
from tests.check_who_has import ACTOR, Day
from tests.test_close_parity import config as config
from tests.test_only_the_parents_decide import BEHIND, go_on
from tests.test_only_the_parents_decide import day as day

from harness_core import land
from harness_core.leak import repository
from harness_core.leak.repository import Repository
from harness_core.leak.review import WorkspaceScan

TOKEN = "gh" + "p_" + "abcXYZ121" * 4
CLOCKS = {"right": 0, "behind": 9_999, "ahead": -9_999}


@contextmanager
def off(day: Day, seconds: int) -> Generator[None]:
    """Whoever works in here has a clock that is so many seconds behind."""
    right = day.clock
    day.clock = (when - seconds for when in right)
    yield
    day.clock = right


def tokens(day: Day) -> str:
    """The root gets a file with a token and publishes it. Returns that commit."""
    (day.root / "setting").write_text(TOKEN)
    day.git(day.root, "add", "setting")
    day.git(day.root, "commit", "-qm", "a setting")
    day.publish(made := day.head(day.root))
    return made


def scanned(day: Day, base: str, tip: str) -> set[str]:
    """The commits in which the scan of this range finds something, shortened as it does it."""
    repo = Repository.at(day.root)
    check = WorkspaceScan(day.config).review(repo)
    return {one.commit for one in check.inspect(repo.commit_range(f"{base}..{tip}"))}


@pytest.mark.parametrize("own", CLOCKS)
@pytest.mark.parametrize("of_the_line", CLOCKS)
@pytest.mark.parametrize("how", ["plain", "in a merge", "brought back"])
def test_what_was_never_published_is_found(
    day: Day, how: str, of_the_line: str, own: str
) -> None:
    old = taken_out = "none"
    if how == "brought back":
        day.git(day.root, "revert", "--no-edit", old := tokens(day))
        taken_out = day.head(day.root)
    there = day.folder("b1")
    line = go_on(day, CLOCKS[of_the_line])
    with off(day, CLOCKS[own]):
        day.commit(there, "mine")
        if how == "brought back":
            day.git(there, "revert", "--no-edit", taken_out)
        else:
            if how == "in a merge":
                day.git(there, "merge", "-q", "--no-commit", "--no-ff", "main")
            (there / "setting").write_text(TOKEN)
            day.git(there, "add", "setting")
            day.git(there, "commit", "-qm", "a setting")
        bad = day.head(there)
        tip = day.commit(there, "more")
    # Of the same text in two commits the first one is named. After a clock that was behind that is the published one.
    assert scanned(day, line, tip) in ({bad[:12]}, {old[:12]})
    report = land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)
    assert report["verdict"] == "BLOCKED" and day.head(day.root) == line


@BEHIND
def test_what_is_published_elsewhere_is_found(day: Day, behind: int) -> None:
    """Only the side that the range leaves out counts, and no other branch and no other remote."""
    there = day.folder("b1")
    line = go_on(day, behind)
    (there / "setting").write_text(TOKEN)
    day.git(there, "add", "setting")
    day.git(there, "commit", "-qm", "a setting")
    bad = day.head(there)
    for name in ("origin/b1", "fork/main"):
        day.git(day.root, "update-ref", f"refs/remotes/{name}", bad)
    day.git(day.root, "tag", "v1", bad)
    assert scanned(day, line, bad) == {bad[:12]}


@pytest.mark.parametrize("how", ["replaced", "grafted"])
def test_nobody_can_put_a_commit_below_what_is_published(day: Day, how: str) -> None:
    """Git by hand then says that the line was made on top of it. The scan goes by what is really there."""
    there, line = day.folder("b1"), day.head(day.root)
    (there / "setting").write_text(TOKEN)
    day.git(there, "add", "setting")
    day.git(there, "commit", "-qm", "a setting")
    bad = day.head(there)
    tip = day.commit(there, "more")
    if how == "replaced":
        day.git(day.root, "replace", "--graft", line, bad)
    else:
        (day.root / ".git/info").mkdir(exist_ok=True)
        (day.root / ".git/info/grafts").write_text(f"{line} {bad}\n")
    assert scanned(day, line, tip) == {bad[:12]}


@pytest.mark.parametrize(
    "ask",
    ["rev-list HEAD", "merge-base HEAD HEAD", "for-each-ref --contains HEAD", "status"],
)
def test_git_says_nothing_beside_its_answer_where_all_is_well(
    day: Day, ask: str
) -> None:
    """Whoever reads that takes a line there for something that is wrong."""
    said: list[str] = []
    repository.git(day.root, *ask.split(), warned=said)
    assert said == []
