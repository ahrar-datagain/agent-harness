"""What a scan of a range finds, whatever a clock said.

It decides what leaves the house: a landing, a push and a release all ask it. After a clock that was
behind Git also names published commits as part of a range. What is found in one of those holds
nothing up. But whatever was never published on the very side that the range leaves out is found.
"""

from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from tests.check_who_has import ACTOR, Day
from tests.test_close_parity import config as config
from tests.test_only_the_parents_decide import BEHIND, forget, go_on
from tests.test_only_the_parents_decide import day as day

from harness_cli import release_check
from harness_core import land, leak
from harness_core.leak import repository
from harness_core.leak.model import LeakError
from harness_core.leak.registration import State
from harness_core.leak.repository import Repository, git
from harness_core.leak.review import WorkspaceScan, push_selection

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


@BEHIND
def test_a_token_that_was_published_long_ago_holds_nothing_up(
    day: Day, behind: int
) -> None:
    old = tokens(day)
    day.git(day.root, "revert", "--no-edit", old)
    there = day.folder("b1")
    line = go_on(day, behind)
    mine = day.commit(there, "mine")
    assert scanned(day, line, mine) == set()
    # The same for a push, and for the release check, which also asks who is new among the authors.
    repo, pushed = Repository.at(day.root), f"b1 {mine} refs/heads/b1 {line}\n".encode()
    out = push_selection(repo, "origin", pushed, True, State(), shared=True)
    assert WorkspaceScan(day.config).review(repo).inspect(out) == []
    rules = leak.Ruleset.local(leak.Denylist.empty())
    assert release_check.history(repo, line, mine, rules) == ([], ())
    report = land.land_branch(day.config, day.root, ACTOR, "b1", apply=True)
    assert report["applied"] and not report["leak_hits"]


@pytest.mark.parametrize("own", CLOCKS)
@pytest.mark.parametrize("of_the_line", CLOCKS)
@pytest.mark.parametrize("how", ["plain", "in a merge", "brought back"])
def test_what_was_never_published_is_found(
    day: Day, how: str, of_the_line: str, own: str
) -> None:
    taken_out = ""
    if how == "brought back":
        day.git(day.root, "revert", "--no-edit", tokens(day))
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
    assert scanned(day, line, tip) == {bad[:12]}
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


@pytest.mark.parametrize("doubt", ["lost", "cut", "no answer"])
def test_in_doubt_whether_it_is_published_it_is_found(day: Day, doubt: str) -> None:
    old = tokens(day)
    day.git(day.root, "revert", "--no-edit", old)
    there = day.folder("b1")
    line = go_on(day, 9_999)
    mine = day.commit(there, "mine")
    assert scanned(day, line, mine) == set()
    if doubt == "no answer":
        run = Repository.run

        def late(
            self: Repository, *asked: str, data: bytes = b"", missing: bool = False
        ) -> bytes:
            if asked[0] == "merge-base" or asked == ("rev-list", "--stdin"):
                raise LeakError("leak_git_failed", rule="G.2")
            return run(self, *asked, data=data, missing=missing)

        with patch.object(Repository, "run", late):
            assert scanned(day, line, mine) == {old[:12]}
        return
    # Between the line and what was published long ago the history ends, so nobody can tell.
    between = day.git(day.root, "rev-parse", f"{line}~6")
    if doubt == "lost":
        forget(day, between)
    else:
        (day.root / ".git/shallow").write_text(between + "\n")
    assert scanned(day, line, mine) == {old[:12]}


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


@pytest.mark.parametrize("number", [1, 1_000])
def test_only_a_finding_asks_git_one_question_more(day: Day, number: int) -> None:
    line = tip = day.head(day.root)
    said = "".join(
        f"commit refs/heads/b1\ncommitter Writer <w@example.org> {1_900_000_000 + n} +0000\n"
        f"data 4\nstep\n{'' if n else f'from {line}' + chr(10)}M 100644 inline x\n"
        f"data {len(str(n))}\n{n}\n\n"
        for n in range(number)
    )
    git(day.root, "fast-import", "--quiet", data=said.encode())
    tip = day.git(day.root, "rev-parse", "b1")
    with patch.object(repository, "git", wraps=repository.git) as asked:
        assert scanned(day, line, tip) == set()
    before = [call.args[1] for call in asked.call_args_list]
    assert "merge-base" not in before
    there = day.at / "b1"
    day.git(day.root, "worktree", "add", "-q", str(there), "b1")
    (there / "setting").write_text(TOKEN)
    day.git(there, "add", "setting")
    day.git(there, "commit", "-qm", "a setting")
    bad = day.head(there)
    with patch.object(repository, "git", wraps=repository.git) as asked:
        assert scanned(day, line, bad) == {bad[:12]}
    assert [call.args[1] for call in asked.call_args_list] == [*before, "merge-base"]
