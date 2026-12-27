"""What a scan of a range finds, whatever a clock said.

It decides what leaves the house: a landing, a push and a release all ask it. After a clock that was
behind Git also names published commits as part of a range, so it can find too much. But whatever was
never published on the very side that the range leaves out is always found.

And what runs of what went out: who can say it, and who can't.
"""

from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from unittest.mock import patch

import pytest
from tests.check_who_has import Day
from tests.faults_world import MENDED, SUM, Garden, fault
from tests.faults_world import garden as garden
from tests.items import config as config
from tests.test_neighbours import another as another
from tests.test_neighbours import one as one
from tests.test_only_the_parents_decide import BEHIND, go_on
from tests.test_only_the_parents_decide import day as day

from harness_core import desk, live, older, running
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


@pytest.mark.parametrize("own", [*CLOCKS][:1])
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


def test_a_repair_is_live_only_while_it_runs(garden: Garden) -> None:
    (garden.on.root / ".harness.toml").write_text('[live]\nseen = "cat version"\n')
    base = garden.commit("Begin", SUM)
    [id_] = garden.says(fault("a cancelled order still counts in the total", base))
    garden.looks(1)
    fix = garden.commit(f"Leave out what is cancelled\n\nMends: {id_}", MENDED)
    [root] = older.repositories(garden.state).values()

    def stands(minutes: int) -> tuple[bool, bool, bool]:
        [(_, done)] = garden.looks(minutes)
        [ticket] = garden.found.all.values()
        ready = any("isn't live yet" in (item["note"] or "") for item in ticket["items"].values())  # fmt: skip
        return done, ready, bool((running.since(running.of(garden.state, root), fix) or (0,))[0])  # fmt: skip

    # It is on the main line, and nobody has seen anything run yet.
    assert stands(70) == (False, True, False)
    at = garden.now
    garden.ran((base, base, live.LIVE, at))
    assert stands(140) == (False, True, False)
    # The one that was looked at ahead keeps its place in the list, before the one that went live earlier.
    garden.ran((base, fix, live.LIVE, at + 60), (base, base, live.LIVE, at))
    assert stands(210) == (True, False, True)
    assert running.since(running.of(garden.state, root), fix) == (at + 60, fix)
    garden.ran((base, base, live.LIVE, at), (base, fix, live.BACK, at + 60))
    assert stands(280) == (False, True, False)
    garden.ran((base, base, live.LIVE, at), (base, fix, live.LIVE, at + 90))
    assert stands(350) == (True, False, True)
    # Taken back by hand, with a short number, and what was said of it before doesn't hold. The second time it comes and goes with a merge.
    out = garden.commit(f"Take it out\n\nThis reverts commit {fix[:9]}.", SUM)
    garden.ran((base, fix, live.LIVE, at + 90), (fix, out, live.LIVE, at + 120))
    assert running.since(running.of(garden.state, root), fix, (at + 90, fix[:9])) == (0.0, "")  # fmt: skip
    assert stands(360) == (False, False, False)
    fix = garden.commit(f"Leave it out again\n\nMends: {id_}", MENDED, main=False)
    tree = garden.on.git("rev-parse", "HEAD^{tree}")
    merge = garden.on.git("commit-tree", tree, "-p", out, "-p", fix, "-m", "Bring it")
    garden.on.git("reset", "-q", "--hard", merge)
    garden.on.git("update-ref", "refs/remotes/origin/main", merge)
    garden.ran((base, out, live.LIVE, at + 120), (out, merge, live.LIVE, at + 150))
    assert stands(370) == (True, False, True)
    last = garden.commit(f"Take that out\n\nThis reverts commit {merge}, a merge, to go on.", SUM)  # fmt: skip
    garden.ran((base, merge, live.LIVE, at + 150), (merge, last, live.LIVE, at + 180))
    assert stands(380) == (False, False, False)
    # Gone in a version that isn't here yet: nobody can say that it runs.
    [other] = garden.says(fault("an order without rows ends the program", base), "a", 400)  # fmt: skip
    garden.looks(400)
    garden.tells("b", older.Word(older.GONE, at, other, base="f" * 40, repo=[*older.repositories(garden.state)][0], by="B"))  # fmt: skip
    assert sorted(done for _, done in garden.looks(410)) == [False, False]


def test_only_whoever_can_see_it_says_what_runs(garden: Garden) -> None:
    piece, both, base = garden.together()
    lives, now = partial(garden.lives, piece), garden.now
    known = {"live": [now, both[:9]]}
    assert lives("", known) and lives(desk.LIVE, {}) and lives("", {})
    assert [done for _, done in garden.looks(70)] == [True]
    out = garden.commit(f"Not yet\n\nThis reverts commit {both}.", SUM)
    assert not any((lives("", known), lives(desk.LIVE, known), lives(desk.LIVE, {})))
    assert [done for _, done in garden.looks(140)] == [False]
    # Where the project says how to see what runs, a machine that brings nothing out leaves it to the others.
    (garden.on.root / ".harness.toml").write_text('[live]\nseen = "cat version"\n')
    assert lives(desk.LIVE, {}) and not lives(desk.LANDED, known) and not lives("", {})
    # So does one that has brought something out before, since another machine does it: whoever has looked later is right.
    for versions, at, before, says in (("", 0, desk.LIVE, []), ("", 0, "", []), ([both], 9, "", [desk.LIVE]), ([both, out], 9, desk.LIVE, [desk.BACK]), ([base], -99, desk.LIVE, [])):  # fmt: skip
        garden.lives(both, before, {})
        garden.ran(*((base, one, live.LIVE, now + at + n) for n, one in enumerate(versions)))  # fmt: skip
        with patch.object(desk, "_set") as noted:
            desk.went_live(garden.state, garden.about, {}, now)
        assert [row[3] for row in noted.call_args[0][1]] == says
    assert lives(desk.LIVE, known) and not lives(desk.LANDED, known)


def test_a_repository_that_never_had_the_work_says_nothing_of_it(garden: Garden) -> None:  # fmt: skip
    piece, both, _ = garden.together()
    root, now, [repo] = garden.on.root, garden.now, older.repositories(garden.state)
    other = garden.beside()
    last = garden.on.git("-C", str(other), "rev-parse", "HEAD")
    known = {"live": [now, both[:9]], "repos": ["other", repo]}
    lives, first = partial(garden.lives, piece), {**known, "live": None}
    # A ticket often has work in several repositories, and the first one has never had this commit.
    assert lives("", first) and lives("", known)
    for at in (root, other):
        (at / ".harness.toml").write_text('[live]\nseen = "cat version"\n')
    garden.ran((last, last, live.LIVE, now), repo=other)
    garden.ran((both, both, live.LIVE, now))
    assert lives("", first) and lives("", known)
    assert running.since(running.of(garden.state, other), piece, (now, both[:9])) is None  # fmt: skip
    # Whoever has it only from the desk since when it runs finds out here as which version.
    assert running.since(running.of(garden.state, root), piece, (now, "")) == (now, both)  # fmt: skip
    out = garden.commit(f"Not yet\n\nThis reverts commit {both}.", SUM)
    garden.ran((both, both, live.LIVE, now), (both, out, live.LIVE, now + 9))
    assert not lives("", known)
    for at in (root, other):
        (at / ".harness.toml").unlink()
    assert not lives("", known)


def test_who_has_looked_is_no_matter_of_who_has_read(garden: Garden) -> None:
    _, both, base = garden.together()
    (garden.on.root / ".harness.toml").write_text('[live]\nseen = "cat version"\n')
    # Whoever has only seen a version that went back can't say what runs.
    garden.ran((base, both, live.BACK, garden.now))
    assert not running.looked(running.of(garden.state, garden.on.root))
    # A lead reads a hand-in here before and after this machine has seen it on the line. That is no look at what runs.
    line = desk.Line(("here", "w"), "SUM", ("here", "l"), True, "", "", "", both, "", garden.now, garden.now)  # fmt: skip
    for row in ((line.at, 0.0, ""), (5.0, line.at, desk.LANDED), (line.at, 0.0, "")):
        desk._set(garden.state, [(line.key, *row, garden.now)])  # pyright: ignore[reportPrivateUsage]
    with desk.writing(garden.state) as db:
        assert db.execute("SELECT seen, over, said FROM desk_marks").fetchall() == [(5, line.at, desk.LANDED)]  # fmt: skip
