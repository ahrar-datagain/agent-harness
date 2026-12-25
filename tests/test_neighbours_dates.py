"""Who has made what is decided by the parents of the commits. A clock that was wrong once changes nothing in it."""

import random
import subprocess
import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

import pytest

from harness_core import neighbours_clash, own_changes
from harness_core.neighbours import CLASH

from .test_neighbours import Machine, holds
from .test_neighbours import one as one
from .test_neighbours_clash import both as both
from .test_neighbours_clash import change, lines

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

DAY = 86_400


@pytest.mark.parametrize("joins", [False, True], ids=["", "joins the line"])
@pytest.mark.parametrize("age", [3_600, 100 * DAY], ids=["of today", "of long ago"])
@pytest.mark.parametrize(
    "behind",
    [0, 9_999, 120 * DAY],
    ids=["right clock", "hours behind", "months behind"],
)
def test_what_is_published_is_nobodys_open_change_whatever_the_clock_said(
    one: Machine, behind: int, age: int, joins: bool
) -> None:
    """After a clock that was behind Git names the published commit too. So everybody was told of it as an open change."""
    now = time.time()
    a = one.thread("alpha")
    one.edits(a, "found = 0", "found = 7")
    old = one.commits(a, "of alpha", when=now - age)
    one.git("merge", "-q", "--ff-only", "alpha")
    empty = ("commit", "-q", "--allow-empty", "-m")
    for n in range(9):
        one.git(*empty, f"after {n}", when=now - age + 100 + n - behind)
    one.git("update-ref", "refs/remotes/origin/main", "main")
    one.edits(a, "found = 1", "found = 8")
    tip = one.commits(a, "goes on", when=now)
    if joins:
        one.git("merge", "-q", "--no-edit", "main", at=a, when=now)
        tip = one.git("rev-parse", "alpha")
    line = one.git("rev-parse", "main")
    assert old not in own_changes.commits(one.root, [tip], [line])
    assert holds(one)["alpha"] == ["other"]


@pytest.mark.parametrize("behind", [0, 120 * DAY], ids=["right clock", "clock behind"])
def test_one_old_date_hides_no_copy_below_it(one: Machine, behind: int) -> None:
    now = int(time.time())
    (one.root / "app.py").write_text("x = 1\n")
    one.commits(one.root, "a copy", when=now - 200)
    one.git("commit", "-q", "--allow-empty", "-m", "after", when=now - 100 - behind)
    said = one.git("log", "-1", "--format=%an%x00%at%x00%s", "main~1").split("\0")
    line = one.git("rev-parse", "main")
    assert own_changes.key_of(*said) in own_changes.copies(one.root, [line], now)
    # What is really old is still left out.
    first = one.git("log", "-1", "--format=%an%x00%at%x00%s", "main~2").split("\0")
    later = now + 5_000 * DAY
    assert own_changes.key_of(*first) not in own_changes.copies(one.root, [line], later)


@pytest.mark.parametrize("behind", [0, 120 * DAY], ids=["right clock", "clock behind"])
def test_one_old_date_hides_no_clash(
    one: Machine, both: tuple[Path, Path], behind: int
) -> None:
    """The one goes on after its change with a commit whose date is old. All below it was then nobody's own work."""
    a, b = both
    change(one, a, 5, "7")
    one.commits(a, "of alpha")
    one.git(
        "commit", "-q", "--allow-empty", "-m", "on", at=a, when=time.time() - behind
    )
    one.ask(a)
    one.look()
    change(one, b, 5, "9")
    one.look()
    one.look(time.time() + 61)
    assert lines(one, "alpha") == lines(one, "beta") == {CLASH}


def grow(pick: random.Random, repo: Path, count: int) -> dict[str, list[str]]:
    """A history of so many commits with any parents. For a while the clock is behind. Returns each with its parents, the
    oldest first."""
    when, said = 1_790_000_000, ["feature done\n"]
    of: list[list[int]] = []
    wrong = pick.randrange(count)
    for n in range(count):
        some = pick.sample(
            range(max(0, n - 6), n), min(n, pick.choice((1, 1, 1, 2, 3)))
        )
        of.append(some)
        date = when + 60 * n - (200 * DAY if wrong <= n < wrong + 14 else 0)
        said.append(
            f"commit refs/heads/x{n}\nmark :{n + 1}\n"
            f"author Writer <w@example.org> {when + n} +0000\n"
            f"committer Writer <w@example.org> {date} +0000\ndata {len(str(n))}\n{n}\n"
        )
        said += [
            f"{'from' if not k else 'merge'} :{p + 1}\n" for k, p in enumerate(some)
        ]
        said.append("\n")
    said.append("done\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=20)
    subprocess.run(
        ["git", "-C", str(repo), "fast-import", "--quiet", "--export-marks=marks"],
        input="".join(said).encode(),
        check=True,
        cwd=repo,
        timeout=20,
    )
    rows = (row.split() for row in (repo / "marks").read_text().splitlines())
    oid = {int(mark[1:]) - 1: name for mark, name in rows}
    return {oid[n]: [oid[p] for p in some] for n, some in enumerate(of)}


def below(of: Mapping[str, Sequence[str]], tips: Collection[str]) -> set[str]:
    found, todo = set[str](), [*tips]
    while todo:
        if (one := todo.pop()) not in found:
            found.add(one)
            todo += of[one]
    return found


def test_in_any_history_only_the_parents_decide(tmp_path: Path) -> None:
    """Also if somebody goes on from what was known, and with several published lines."""
    wrong = 0
    # In the last three Git names again what was known, or a published one that is right below it.
    for seed in (*range(30), 120, 397, 415):
        pick = random.Random(seed)
        repo = tmp_path / str(seed)
        of = grow(pick, repo, 24)
        names = [*of]
        line = sorted(pick.sample(names[-8:], 2))
        first, tips = (sorted(pick.sample(names, k)) for k in (2, 4))
        done = below(of, line)
        known = own_changes.commits(repo, first, line)
        fresh = own_changes.commits(repo, tips, line)
        after = own_changes.commits(repo, tips, line, first, known)
        assert {*known} == below(of, first) - done, seed
        assert {*fresh} == {*after} == below(of, tips) - done, seed
        for found in (known, fresh, after):
            order = {oid: n for n, oid in enumerate(found)}
            for oid, commit in found.items():
                assert commit.parents == of[oid]
                assert all(order[p] > order[oid] for p in of[oid] if p in order), seed
        history = neighbours_clash.History(repo, tips)
        assert history.parents == {oid: of[oid] for oid in below(of, tips)}, seed
        for oid in history.bit:
            has = {p for p in history.bit if history.bit[p] & history.has[oid]}
            assert has == below(of, [oid]), seed
        ask = ("rev-list", "--topo-order", *tips, *("^" + one for one in line))
        wrong += {*own_changes.ask(repo, *ask).split()} != {*fresh}
    # In some of them Git is wrong by itself, or they would prove nothing.
    assert wrong
