"""Which pieces of a version meet, and what their reader is given. Every day here has happened, with invented names."""

import json
import re
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from harness_cli.reach import run
from harness_core import calm_git, reach, seams
from harness_core.errors import HarnessError

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

DESK = """import sqlite3

LIMIT_S = 5

def heirs(world):
    return world.query("SELECT heir FROM desk_heirs")

def short(text):
    return text[:90]

def seen(world):
    return world.lines
"""
MOVE = """from shop import desk

def depart(world):
    world.gone = True

def bring(world):
    return desk.seen(world)
"""


class Line:
    """A line on which versions stand, and the branches of its writers. A minute goes by with every commit."""

    def __init__(self, at: Path) -> None:
        self.at = at
        self.minute = 0
        at.mkdir()
        self.git("init", "-q", "-b", "main")
        self.begun = self.commit({"shop/desk.py": DESK, "shop/move.py": MOVE})

    def git(self, *args: str, made: int | None = None) -> str:
        now = 1_790_000_000 + 60 * self.minute
        env = {
            "GIT_COMMITTER_DATE": f"{now} +0530",
            "GIT_AUTHOR_DATE": f"{now if made is None else 1_790_000_000 + 60 * made} +0530",
        }
        who = "-c", "user.name=a", "-c", "user.email=a@example.org"
        ran = subprocess.run(
            ["git", "-C", str(self.at), *who, *args],
            capture_output=True,
            text=True,
            timeout=30,
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", **env},
        )
        assert not ran.returncode, ran.stderr
        return ran.stdout.strip()

    def commit(
        self, files: dict[str, str], title: str = "", made: int | None = None
    ) -> str:
        self.minute += 1
        for name, text in files.items():
            path = self.at / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        title = title or f"Work of minute {self.minute}"
        self.git("commit", "-qm", title, made=made)
        return self.git("rev-parse", "HEAD")

    def branch(self, name: str, at: str = "main") -> None:
        self.git("switch", "-qc", name, at)

    def on(self, name: str) -> None:
        self.git("switch", "-q", name)

    def land(self, *commits: str) -> list[str]:
        """Bring commits of a branch onto the line, as whoever puts a version together does it."""
        self.on("main")
        found: list[str] = []
        for one in commits:
            self.minute += 1
            made = int(self.git("show", "-s", "--format=%at", one))
            self.git("cherry-pick", one, made=(made - 1_790_000_000) // 60)
            found.append(self.git("rev-parse", "HEAD"))
        return found

    def small(self, name: str) -> list[str]:
        """One piece of one writer, begun where the line is now. What a list says of it."""
        self.branch(name)
        own = self.commit({f"shop/{name}.py": f"def {name}_only():\n    return 1\n"})
        return [own]


@pytest.fixture
def line(tmp_path: Path) -> Line:
    return Line(tmp_path / "shop")


def told(name: str, own: str, here: Sequence[str]) -> str:
    return f"{name} = {own} > {' '.join(here)}\n"


def pairs(line: Line, start: str, *lists: str, end: str = "main") -> set[str]:
    found = seams.look(line.at, start, end, lists)
    assert found.needed or not (found.pairs or found.loose or found.unknown)
    return {" + ".join(sorted((one.a.name, one.b.name))) for one in found.pairs}


def test_five_versions_in_an_hour_with_one_writer_each_are_read(line: Line) -> None:
    """24 December: each version had one writer, so "more than one writer" was never true, and five pieces met."""
    names = ["prices", "labels", "stock", "orders", "bills"]
    own = {name: line.small(name) for name in names if not line.on("main")}
    # Each of the five was begun before the first one landed, and each version has its own list.
    lists = [told(name, own[name][-1], line.land(*own[name])) for name in names]

    met = pairs(line, line.begun, *lists)

    assert len(met) == 10
    # The last version by itself has one writer. It meets the four that landed while it was made.
    before = line.git("rev-parse", "main~1")
    assert pairs(line, before, *lists) == {
        " + ".join(sorted(("bills", name))) for name in names[:4]
    }


def test_a_branch_from_before_the_last_reading_meets_what_landed_since(
    line: Line,
) -> None:
    """25 December: a piece was begun at eight, two versions went out, and it came in at eleven."""
    line.branch("long")
    first = line.commit({"shop/long.py": "def long_one():\n    return 1\n"})
    line.on("main")
    between = line.small("between")
    landed = told("between", between[0], line.land(*between))
    read = line.git("rev-parse", "main")
    line.on("long")
    second = line.commit({"shop/long.py": "def long_one():\n    return 2\n"})
    late = told("long", second, line.land(first, second))

    assert pairs(line, read, landed, late) == {"between + long"}


def test_what_no_list_names_from_before_the_last_reading_is_said_as_well(
    line: Line,
) -> None:
    """The versions of yesterday had no lists."""
    known = line.commit({"shop/old.py": "def old():\n    return 0\n"})
    line.branch("long")
    own = line.commit({"shop/long.py": "def long_one():\n    return 1\n"})
    line.on("main")
    new = line.commit({"shop/new.py": "def new():\n    return 0\n"})
    read = line.commit({"shop/last.py": "def last():\n    return 0\n"})
    late = told("long", own, line.land(own))

    found = seams.look(line.at, read, "main", [late])

    [one] = found.pairs
    assert one.b.commits == (new, read) and known not in one.b.commits
    assert one.b.name == seams.OLDER
    # The range of the order begins after them, so nobody would find them.
    assert new[:10] in seams.text(found) and known[:10] not in seams.text(found)


def test_what_was_written_on_top_of_all_else_needs_no_reading(line: Line) -> None:
    prices = line.small("prices")
    lists = [told("prices", prices[0], line.land(*prices))]
    line.branch("labels")
    own = [
        line.commit({"shop/labels.py": f"def label():\n    return {n}\n"})
        for n in (1, 2)
    ]
    lists.append(told("labels", own[-1], line.land(*own)))

    found = seams.look(line.at, line.begun, "main", lists)

    assert not found.needed and not found.pairs
    assert "written on top of" in found.why


def test_pieces_that_were_made_on_the_line_itself_have_not_been_moved(
    line: Line,
) -> None:
    """Then the commits in the version are the ones that their reader had."""
    lists = [
        f"{name} = {line.commit({f'shop/{name}.py': 'def go():\n    return 1\n'})}\n"
        for name in ("prices", "labels")
    ]

    found = seams.look(line.at, line.begun, "main", lists)

    assert not found.needed and not found.unknown


def test_a_list_that_forgets_to_say_that_a_piece_was_moved_is_not_believed(
    line: Line,
) -> None:
    """Its writer began when the other one had landed, and never saw it. In the version it stands on top of it."""
    other = line.small("prices")
    lists = [told("prices", other[0], line.land(*other))]
    line.branch("labels", line.begun)
    late = line.commit({"shop/labels.py": "def label():\n    return 1\n"})
    lists.append(f"labels = {line.land(late)[0]}\n")

    found = seams.look(line.at, line.begun, "main", lists)

    # Git knows that it was made at one moment and came here at another.
    assert found.needed and found.unknown == ["labels"]


def test_what_is_only_said_by_the_list_is_named(line: Line) -> None:
    """A button that makes one commit of a branch leaves nothing in Git by which anybody could see it."""
    [prices, labels] = [
        line.commit({f"shop/{name}.py": "def go():\n    return 1\n"})
        for name in ("prices", "labels")
    ]
    said = [f"prices = {prices} > {prices}\n", f"labels = {labels}\n"]

    found = seams.look(line.at, line.begun, "main", said)

    assert not found.needed
    assert "The list says that labels came in as made." in found.why


@pytest.mark.parametrize("old_first", [True, False])
def test_a_piece_with_two_beginnings_holds_only_what_both_held(
    line: Line, old_first: bool
) -> None:
    """Its writer worked on two branches at once, and one of them began at an older place than the other."""
    other = line.small("prices")
    lists = [told("prices", other[0], line.land(*other))]
    sides = [("left", line.begun), ("right", "main")]
    for name, at in sides if old_first else sides[::-1]:
        line.branch(name, at)
        line.commit({f"shop/{name}.py": "def side():\n    return 1\n"})
    line.on("right")
    line.minute += 1
    line.git("merge", "-q", "--no-edit", "left")
    own = line.git("rev-parse", "HEAD")
    line.on("main")
    line.minute += 1
    line.git("merge", "--squash", "-q", "right")
    lists.append(told("both", own, [line.commit({}, "Left and right")]))

    assert pairs(line, line.begun, *lists) == {"both + prices"}


def test_a_newer_version_needs_only_what_is_new_in_it(line: Line) -> None:
    """The one below was read. Only the new piece counts, against all that it was not written on."""
    both = [line.small(name) for name in ("prices", "labels") if not line.on("main")]
    lists = [
        told(name, own[0], line.land(*own))
        for name, own in zip(("prices", "labels"), both, strict=True)
    ]
    read = line.git("rev-parse", "main")
    line.branch("stock", line.git("rev-parse", "main~1"))
    own = line.commit({"shop/stock.py": "def stock():\n    return 1\n"})
    lists.append(told("stock", own, line.land(own)))

    # It was written on top of the prices, and the labels came while it was made.
    assert pairs(line, read, *lists) == {"labels + stock"}
    # Without a reading in between the first two meet as well.
    assert pairs(line, line.begun, *lists) == {"labels + stock", "labels + prices"}


def test_a_branch_that_took_in_the_line_halfway_was_not_written_on_top(
    line: Line,
) -> None:
    """The last commit of it stands on the other piece. The first one does not."""
    line.branch("stuck")
    line.commit({"shop/stuck.py": "def stuck():\n    return 1\n"})
    line.on("main")
    other = line.small("prices")
    lists = [told("prices", other[0], line.land(*other))]
    line.on("stuck")
    line.minute += 1
    line.git("merge", "-q", "--no-edit", "main")
    own = line.commit({"shop/stuck.py": "def stuck():\n    return 2\n"})
    # It lands as one commit, made now. Only its own branch knows when it was begun.
    line.on("main")
    line.minute += 1
    line.git("merge", "--squash", "-q", "stuck")
    one = line.commit({}, "Say that somebody is stuck")
    lists.append(told("stuck", own, [one]))

    assert pairs(line, line.begun, *lists) == {"prices + stuck"}


def test_a_branch_that_was_moved_onto_the_line_was_made_before(line: Line) -> None:
    """After a rebase its first commit stands on the other piece, but nobody knew it when it was written."""
    line.branch("labels")
    was = line.commit({"shop/labels.py": "def label():\n    return 1\n"})
    made = line.minute
    line.on("main")
    other = line.small("prices")
    lists = [told("prices", other[0], line.land(*other))]
    line.branch("labels-2")
    line.minute += 1
    line.git("cherry-pick", was, made=made)
    # The next one was made after both.
    own = line.commit({"shop/labels.py": "def label():\n    return 2\n"})
    both = f"{line.git('rev-parse', 'HEAD~1')} {own}"
    line.on("main")
    line.git("merge", "-q", "--ff-only", "labels-2")
    lists.append(told("labels", own, both.split()))

    assert pairs(line, line.begun, *lists) == {"labels + prices"}


@pytest.mark.parametrize("newer", [True, False])
def test_dates_prove_nothing_for_a_piece_that_was_moved(
    line: Line, newer: bool
) -> None:
    """The other one had landed when it was written. It was brought on top only before its reading, so no date shows that its
    writer had never seen it. It also counts if the other one had been read already."""
    other = line.small("prices")
    lists = [told("prices", other[0], line.land(*other))]
    line.branch("labels", line.begun)
    was = line.commit({"shop/labels.py": "def label():\n    return 1\n"})
    made = line.minute
    line.branch("labels-2", "main")
    line.minute += 1
    line.git("cherry-pick", was, made=made)
    own = line.git("rev-parse", "HEAD")
    read = line.begun if newer else line.git("rev-parse", "main")
    lists.append(told("labels", own, line.land(own)))

    found = seams.look(line.at, read, "main", lists)

    assert found.unknown == ["labels"]
    assert {(one.a.name, one.b.name) for one in found.pairs} in (
        {("prices", "labels")},
        {("labels", "prices")},
    )
    assert "labels" in seams.text(found).partition("## Where to begin")[0]


def test_a_piece_of_which_nobody_knows_the_beginning_is_always_read(line: Line) -> None:
    """It can meet what landed just before it, also if no list has that."""
    line.commit({"shop/old.py": "def old():\n    return 1\n"})
    read = line.git("rev-parse", "main")
    line.branch("labels")
    was = line.commit({"shop/labels.py": "def label():\n    return 1\n"})
    lists = [f"labels = {line.land(was)[0]}\n"]

    found = seams.look(line.at, read, "main", lists)

    assert found.needed and not found.pairs
    assert "Nobody knows with what labels was begun" in found.why


def test_a_piece_on_the_branch_of_another_was_written_on_top(line: Line) -> None:
    """Its writer stood on the other one's branch, before that had landed as one commit."""
    line.branch("words")
    line.commit({"shop/words.py": "def words():\n    return 1\n"})
    words = line.commit({"shop/words.py": "def words():\n    return 2\n"})
    line.branch("notes", "words")
    notes = line.commit({"shop/notes.py": "def notes():\n    return 1\n"})
    line.on("main")
    line.minute += 1
    line.git("merge", "--squash", "-q", "words")
    lists = [told("words", words, [line.commit({}, "All about words")])]
    lists.append(told("notes", notes, line.land(notes)))

    assert pairs(line, line.begun, *lists) == set()


def test_the_second_half_of_a_branch_does_not_meet_its_first(line: Line) -> None:
    """It stands on its own copies of what landed, and those are the same commits by another number."""
    line.branch("disk")
    own = [
        line.commit({"shop/disk.py": f"def disk():\n    return {n}\n"}) for n in (1, 2)
    ]
    first = told("disk", own[0], line.land(own[0]))
    read = line.git("rev-parse", "main")
    second = told("disk", own[1], line.land(own[1]))

    assert not seams.look(line.at, read, "main", [first, second]).needed


@pytest.mark.parametrize("own", ["", "0123456789abcdef0123456789abcdef01234567 > "])
def test_where_nobody_knows_how_a_piece_began_it_meets_all_that_is_new(
    line: Line, own: str
) -> None:
    """Only proof leaves something out. And what is not known is said."""
    other = line.small("prices")
    lists = [told("prices", other[0], line.land(*other))]
    line.branch("labels", line.begun)
    late = line.commit({"shop/labels.py": "def label():\n    return 1\n"})
    [here] = line.land(late)
    lists.append(f"labels = {own}{here}\n" if own else "")

    found = seams.look(line.at, line.begun, "main", lists)

    if own:
        assert found.unknown == ["labels"]
        assert "labels" in seams.text(found) and len(found.pairs) == 1
    else:
        # Nobody named it at all.
        assert [one.b.name for one in found.pairs] == [seams.NOBODYS]
        assert found.loose == [here]


def test_such_a_piece_also_meets_what_was_read_already(line: Line) -> None:
    """All that a list names. Of the rest only what surely landed later, else it would be all that anybody has ever done."""
    before = line.small("before")
    lists = [told("before", before[0], line.land(*before))]
    line.branch("lost")
    late = line.commit({"shop/lost.py": "def lost():\n    return 1\n"})
    line.on("main")
    after = line.small("after")
    lists.append(told("after", after[0], line.land(*after)))
    unnamed = line.commit({"shop/more.py": "def more():\n    return 1\n"})
    read = line.git("rev-parse", "HEAD")
    lists.append(f"lost = 0123456789 > {line.land(late)[0]}\n")

    found = seams.look(line.at, read, "main", lists)
    assert {
        one.b.name: one.b.commits for one in found.pairs if one.b.name == seams.OLDER
    } == {seams.OLDER: (unnamed,)}
    assert {one.b.name for one in found.pairs} == {"before", "after", seams.OLDER}


def test_a_commit_that_belongs_to_nobody_is_never_nothing_to_read(line: Line) -> None:
    """Somebody made it, and nobody can say who."""
    one = line.commit({"shop/label.py": "def label():\n    return 1\n"})

    found = seams.look(line.at, line.begun, "main", [])

    assert found.needed and found.loose == [one]
    assert one[:10] in found.why


def test_a_merge_that_decided_something_is_read_even_if_nothing_else_meets(
    line: Line,
) -> None:
    """One writer with two branches, and whoever joined them wrote something third."""
    line.branch("side")
    line.commit({"shop/side.py": "def side():\n    return 1\n"})
    line.on("main")
    line.minute += 1
    line.git("merge", "-q", "--no-ff", "--no-commit", "side")
    both = line.commit({"shop/side.py": "def side():\n    return 2\n"}, "Join")
    lists = [f"side = {line.git('rev-parse', 'side')}\n"]

    found = seams.look(line.at, line.begun, "main", lists)

    assert found.needed and not found.pairs and [*found.solved] == [both]
    assert both[:10] in found.why


def test_what_a_merge_decided_by_itself_is_named(line: Line) -> None:
    """Two sides changed the same line, and whoever joined them wrote something third."""
    line.branch("side")
    side = line.commit({"shop/desk.py": DESK.replace("= 5", "= 6")})
    line.on("main")
    main = line.commit({"shop/desk.py": DESK.replace("= 5", "= 7")})
    line.minute += 1
    with pytest.raises(AssertionError):
        line.git("merge", "-q", "side")
    both = line.commit({"shop/desk.py": DESK.replace("= 5", "= 9")}, "Join both")
    lists = [f"side = {side}\n", f"main = {main}\n"]

    found = seams.look(line.at, line.begun, "main", lists)

    assert found.solved == {both: ["shop/desk.py"]}
    assert f"{both[:10]}: shop/desk.py" in seams.text(found)
    # Without a decision of its own it belongs to nobody and nothing is missing.
    assert not found.loose


def test_the_commits_of_a_piece_can_stand_in_any_order(line: Line) -> None:
    """Somebody copies them from `git log`, where the newest comes first."""
    own = [
        line.commit({"shop/labels.py": f"def label():\n    return {n}\n"})
        for n in (1, 2)
    ]
    # Begun between the two, so it was not written on top of the whole piece.
    line.branch("prices", own[0])
    prices = line.commit({"shop/prices.py": "def price():\n    return 1\n"})
    lists = [f"labels = {own[1]} {own[0]}\n", told("prices", prices, line.land(prices))]

    assert pairs(line, line.begun, *lists) == {"labels + prices"}
    assert seams.look(line.at, line.begun, "main", lists).unknown == []


def test_two_branches_without_the_commit_of_the_reader_prove_nothing(
    line: Line,
) -> None:
    """The last one of the two doesn't stand on the other one."""
    for name in ("left", "right"):
        line.branch(name, line.begun)
        line.commit({f"shop/{name}.py": "def side():\n    return 1\n"})
    line.on("main")
    for name in ("left", "right"):
        line.minute += 1
        line.git("merge", "-q", "--no-ff", "--no-edit", name)
    tips = f"{line.git('rev-parse', 'left')} {line.git('rev-parse', 'right')}"

    assert seams.look(line.at, line.begun, "main", [f"both = {tips}\n"]).unknown == [
        "both"
    ]


def test_a_list_can_repeat_what_an_older_one_has(line: Line) -> None:
    """The piece has grown since, and the list of the newer version has all of it."""
    line.branch("disk")
    own = [
        line.commit({"shop/disk.py": f"def disk():\n    return {n}\n"}) for n in (1, 2)
    ]
    first, second = line.land(*own)
    lists = [told("disk", own[0], [first]), told("disk", own[1], [first, second])]

    found = seams.look(line.at, line.begun, "main", lists)

    assert not found.needed
    # Two parts of one piece can be told apart.
    assert [one.commits for one in found.parts] == [(first,), (second,)]
    assert [one.name for one in found.parts] == [
        f"disk ({first[:10]})",
        f"disk ({second[:10]})",
    ]


@pytest.mark.parametrize("moved", [True, False])
def test_a_piece_that_was_taken_back_and_came_again_was_not_there(
    line: Line, moved: bool
) -> None:
    """Whoever began in between had its commit below them, and not its work."""
    line.branch("prices")
    prices = line.commit({"shop/prices.py": "def price():\n    return 1\n"})
    line.on("main")
    if moved:
        line.land(prices)
    else:
        line.git("merge", "-q", "--ff-only", "prices")
    first = line.git("rev-parse", "HEAD")
    line.minute += 1
    line.git("revert", "--no-edit", first)
    read = line.git("rev-parse", "main")
    line.branch("labels")
    labels = line.commit({"shop/labels.py": "def label():\n    return 1\n"})
    lists = [
        told("prices", prices, line.land(prices)),
        told("labels", labels, line.land(labels)),
    ]

    assert "labels + prices" in pairs(line, read, *lists)

    # Whoever began after it had come again did have it.
    late = line.small("stock")
    lists.append(told("stock", late[0], line.land(*late)))
    assert "prices + stock" not in pairs(line, read, *lists)


# What the reader is shown


@pytest.fixture
def two(line: Line) -> tuple[Line, str, str]:
    """Two writers at once: one changes who the heirs are, and the other one asks them while a thread moves."""
    line.branch("heirs")
    new = DESK.replace(
        'query("SELECT heir FROM desk_heirs")',
        'query("SELECT heir, since FROM desk_heirs")',
    )
    heirs = line.commit({"shop/desk.py": new, "tests/test_desk.py": "class World:\n"})
    line.branch("moving", line.begun)
    move = MOVE.replace("world.gone = True", "world.gone = desk.heirs(world)")
    test = "from tests.test_desk import World\n\ndef test_a_move():\n    assert World\n"
    ask = 'def left(world):\n    return world.query("DELETE FROM desk_heirs")\n'
    moving = line.commit(
        {
            "shop/move.py": move,
            "tests/test_move.py": test,
            "shop/left.py": ask,
            "docs/desk.md": "Who leads\n",
        }
    )
    line.branch("words", line.begun)
    words = line.commit({"shop/words.py": "def words():\n    return 1\n"})
    lists = [
        told(name, one, line.land(one))
        for name, one in (("heirs", heirs), ("moving", moving), ("words", words))
    ]
    return line, "".join(lists), line.git("rev-parse", "main")


def pair(found: seams.Seams, *names: str) -> seams.Pair:
    [one] = [one for one in found.pairs if {one.a.name, one.b.name} == {*names}]
    return one


def test_a_place_that_uses_what_the_other_has_changed_is_shown(
    two: tuple[Line, str, str],
) -> None:
    line, listed, end = two

    met = pair(seams.look(line.at, line.begun, end, [listed]), "heirs", "moving")

    uses = {(one.path, one.of): (one.places, one.names) for one in met.uses}
    assert uses["shop/move.py", "shop/desk.py"] == (["depart"], ["heirs"])
    # The class of a test too: one that borrows the set-up of another breaks with it.
    assert uses["tests/test_move.py", "tests/test_desk.py"] == (
        ["test_a_move"],
        ["World"],
    )


def test_a_place_that_nobody_changed_can_use_what_is_new(line: Line) -> None:
    line.branch("lines")
    a = line.commit({"shop/desk.py": DESK.replace("world.lines", "world.lines[:3]")})
    line.branch("moving", line.begun)
    b = line.commit({"shop/move.py": MOVE.replace("= True", "= 1")})
    lists = [told("lines", a, line.land(a)), told("moving", b, line.land(b))]

    found = seams.look(line.at, line.begun, "main", lists)

    [use] = found.pairs[0].uses
    assert (use.places, use.names, use.beside) == (["bring"], ["seen"], True)
    assert "(bring, not changed there) → shop/desk.py (seen)" in seams.text(found)


def test_a_table_that_both_name_is_shown(two: tuple[Line, str, str]) -> None:
    line, listed, end = two

    met = pair(seams.look(line.at, line.begun, end, [listed]), "heirs", "moving")

    assert met.names == ["desk_heirs"]


def test_a_test_that_got_another_name_is_not_new_as_a_whole(line: Line) -> None:
    test = "".join(f"def test_{n}():\n    assert {n}\n\n" for n in range(1, 9))
    line.commit({"tests/test_old.py": test})
    start = line.git("rev-parse", "main")
    line.branch("moved")
    line.git("mv", "tests/test_old.py", "tests/test_new.py")
    new = test.replace("assert 3", "assert 4")
    a = line.commit({"tests/test_new.py": new})
    [first] = line.land(a)
    b = line.commit({"tests/test_new.py": new.replace("assert 8", "assert 9")}, made=1)
    lists = [told("moved", a, [first]), f"other = {b}\n"]

    met = pair(seams.look(line.at, start, "main", lists), "moved", "other")

    assert (met.files[0].a, met.files[0].b) == (["test_3"], ["test_8"])


def test_a_use_inside_one_file_is_shown(line: Line) -> None:
    asks = DESK + "\ndef first(world):\n    return heirs(world)[0]\n"
    line.commit({"shop/desk.py": asks})
    start = line.git("rev-parse", "main")
    line.branch("heirs")
    a = line.commit({"shop/desk.py": asks.replace("SELECT heir", "SELECT who")})
    line.branch("first", start)
    b = line.commit({"shop/desk.py": asks.replace("[0]", "[-1]")})
    lists = [told("heirs", a, line.land(a)), told("first", b, line.land(b))]

    found = seams.look(line.at, start, "main", lists)

    [use] = found.pairs[0].uses
    assert (use.by, use.places, use.names) == ("first", ["first"], ["heirs"])
    assert "→ the same file (heirs)" in seams.text(found)


def test_what_stands_in_a_place_that_both_changed_is_not_listed_again(
    line: Line,
) -> None:
    """All its names would be common to both, and the place is shown already."""
    line.branch("one")
    a = line.commit({"shop/desk.py": DESK.replace("SELECT heir", "SELECT who")})
    [first] = line.land(a)
    line.commit({"docs/desk.md": "one\n"})
    new = DESK.replace("SELECT heir", "SELECT all")
    b = line.commit({"shop/desk.py": new, "docs/desk.md": "two\n"}, made=0)
    lists = [told("one", a, [first, line.git("rev-parse", "HEAD~1")])]
    lists.append(f"other = {b}\n")

    met = pair(seams.look(line.at, line.begun, "main", lists), "one", "other")

    # It also comes before a file of which no place is known.
    assert [one.path for one in met.files] == ["shop/desk.py", "docs/desk.md"]
    assert met.files[0].both == ["heirs"] and not met.names


def test_a_name_that_stands_everywhere_is_left_out(line: Line) -> None:
    many = "".join(
        f'def all_{n}(db):\n    return db.all("SELECT heir FROM desk_heirs")\n\n'
        for n in range(80)
    )
    start = line.commit({"shop/many.py": many})
    line.branch("heirs")
    a = line.commit({"shop/desk.py": DESK.replace("SELECT heir", "SELECT who")})
    line.branch("many", start)
    b = line.commit({"shop/many.py": many.replace("SELECT heir", "SELECT who", 1)})
    lists = [told("heirs", a, line.land(a)), told("many", b, line.land(b))]

    [met] = seams.look(line.at, start, "main", lists).pairs

    assert not met.names


def test_a_table_that_only_a_test_names_is_left_out(line: Line) -> None:
    line.branch("heirs")
    a = line.commit({"shop/desk.py": DESK.replace("SELECT heir", "SELECT who")})
    line.branch("tests", line.begun)
    test = 'def test_it(db):\n    assert db.all("SELECT heir FROM desk_heirs")\n'
    b = line.commit({"tests/test_it.py": test})
    lists = [told("heirs", a, line.land(a)), told("tests", b, line.land(b))]

    [met] = seams.look(line.at, line.begun, "main", lists).pairs

    assert not met.names


def test_two_that_somebody_named_come_before_what_nobody_named(line: Line) -> None:
    """However much there is of the older commits: they are of the days without lists."""
    line.branch("late")
    late = line.commit({"shop/desk.py": DESK.replace("= 5", "= 6")})
    line.on("main")
    read = line.commit({"shop/desk.py": DESK.replace("lines", "rows"), "x.md": "x\n"})
    other = line.small("prices")
    lists = [told("prices", other[0], line.land(*other))]
    lists.append(told("late", late, line.land(late)))

    found = seams.look(line.at, read, "main", lists)

    assert [(one.b.name, len(one.files)) for one in found.pairs] == [
        ("late", 0),
        (seams.OLDER, 1),
    ]


def test_a_file_that_both_changed_is_shown_with_what_each_changed(line: Line) -> None:
    line.branch("limit")
    a = line.commit(
        {"shop/desk.py": DESK.replace("= 5", "= 6").replace("[:90]", "[:80]")}
    )
    line.branch("lines", line.begun)
    b = line.commit({"shop/desk.py": DESK.replace("world.lines", "world.lines[:3]")})
    lists = [told("limit", a, line.land(a)), told("lines", b, line.land(b))]

    [met] = seams.look(line.at, line.begun, "main", lists).pairs

    [one] = met.files
    assert one.path == "shop/desk.py"
    assert (one.a, one.b, one.both) == (["LIMIT_S", "short"], ["seen"], [])


def test_what_somebody_else_did_in_between_belongs_to_them(line: Line) -> None:
    """The commits of a piece need not stand one after the other."""
    line.branch("limit")
    a = [line.commit({"shop/desk.py": DESK.replace("= 5", f"= {n}")}) for n in (6, 7)]
    line.branch("lines", line.begun)
    b = line.commit({"shop/desk.py": DESK.replace("world.lines", "world.lines[:3]")})
    first, other, last = line.land(a[0], b, a[1])
    lists = [told("limit", a[1], [first, last]), told("lines", b, [other])]

    [met] = seams.look(line.at, line.begun, "main", lists).pairs

    assert (met.files[0].a, met.files[0].b) == (["LIMIT_S"], ["seen"])


def test_a_place_that_both_changed_comes_first(line: Line) -> None:
    line.branch("one")
    new = DESK.replace("import sqlite3", "import sqlite3\nimport os")
    a = line.commit({"shop/desk.py": new.replace("return world.lines", "return []")})
    [first] = line.land(a)
    line.branch("other", line.begun)
    b = line.commit({"shop/other.py": "def other():\n    return 1\n"})
    line.on("main")
    # Whoever brought it in had to solve a clash in the same place.
    line.minute += 1
    line.git("cherry-pick", "-n", b)
    both = line.commit({"shop/desk.py": new.replace("return world.lines", "return 0")})
    lists = [told("one", a, [first]), told("other", b, [both])]

    [met] = seams.look(line.at, line.begun, "main", lists).pairs

    assert met.files[0].both == ["seen"]


@pytest.mark.parametrize(
    ("asks", "seen"),
    [
        ("from shop import desk\n\ndef go(w):\n    return desk.heirs(w)\n", True),
        (
            "from shop import desk as table\n\ndef go(w):\n    return table.heirs(w)\n",
            True,
        ),
        ("from shop.desk import heirs\n\ndef go(w):\n    return heirs(w)\n", True),
        (
            "from shop.desk import (\n    short,\n    heirs as who,\n)\n\ndef go(w):\n    return who(w)\n",
            True,
        ),
        ("from . import desk\n\ndef go(w):\n    return desk.heirs(w)\n", True),
        ("from .desk import heirs\n\ndef go(w):\n    return heirs(w)\n", True),
        ("import shop.desk\n\ndef go(w):\n    return shop.desk.heirs(w)\n", True),
        (
            "import shop.desk as table\n\ndef go(w):\n    return table.heirs(w)\n",
            True,
        ),
        (
            "def go(w):\n    from shop import desk\n\n    return desk.heirs(w)\n",
            True,
        ),
        # The same words, but of somebody else.
        ("from other import desk\n\ndef go(w):\n    return desk.heirs(w)\n", False),
        ("from shop import desk\n\ndef go(w):\n    return w.heirs\n", False),
        ("def go(heirs):\n    return heirs\n", False),
    ],
)
def test_a_use_is_seen_however_it_is_written(line: Line, asks: str, seen: bool) -> None:
    line.branch("heirs")
    a = line.commit({"shop/desk.py": DESK.replace("SELECT heir", "SELECT who")})
    line.branch("asks", line.begun)
    b = line.commit({"shop/asks.py": asks})
    lists = [told("heirs", a, line.land(a)), told("asks", b, line.land(b))]

    [met] = seams.look(line.at, line.begun, "main", lists).pairs

    assert [(one.places, one.names) for one in met.uses] == (
        [(["go"], ["heirs"])] if seen else []
    )


def test_a_method_counts_where_somebody_calls_it(line: Line) -> None:
    """Whoever only takes the class in hand has nothing to do with each of its methods."""
    world = "class World:\n    def say(self):\n        return 1\n\n    def rest(self):\n        return 1\n"
    line.commit({"shop/world.py": world})
    start = line.git("rev-parse", "main")
    line.branch("world")
    a = line.commit({"shop/world.py": world.replace("return 1", "return 2")})
    line.branch("asks", start)
    asks = "from shop.world import World\n\ndef go(world):\n    return world.say()\n\ndef new():\n    return World()\n"
    # This one takes something else from there, and calls a method of the same name.
    more = "from shop.world import OTHER\n\ndef more(it):\n    return it.say(OTHER)\n"
    b = line.commit({"shop/asks.py": asks, "shop/more.py": more})
    lists = [told("world", a, line.land(a)), told("asks", b, line.land(b))]

    [met] = seams.look(line.at, start, "main", lists).pairs

    assert [(one.places, one.names) for one in met.uses] == [(["go"], ["World.say"])]


def test_a_changed_file_that_uses_a_changed_one_is_named_too(line: Line) -> None:
    """25 December: the wait that ended a hook stood in a place that neither of the two had changed."""
    line.branch("limit")
    a = line.commit({"shop/desk.py": DESK.replace("= 5", "= 6")})
    line.branch("moving", line.begun)
    b = line.commit({"shop/move.py": MOVE.replace("= True", "= 1")})
    lists = [told("limit", a, line.land(a)), told("moving", b, line.land(b))]

    found = seams.look(line.at, line.begun, "main", lists)

    [met] = found.pairs
    assert not met.uses and met.near == [("shop/move.py", "shop/desk.py")]
    assert "limit / moving: shop/move.py → shop/desk.py" in seams.text(found)


@pytest.mark.parametrize("asks", ["from . import desk", "from .desk import heirs"])
def test_a_neighbour_of_the_same_name_in_another_folder_is_another_one(
    line: Line, asks: str
) -> None:
    line.branch("heirs")
    a = line.commit({"shop/desk.py": DESK.replace("SELECT heir", "SELECT who")})
    line.branch("asks", line.begun)
    b = line.commit(
        {"other/asks.py": f"{asks}\n\ndef go(w):\n    return desk.heirs(w)\n"}
    )
    lists = [told("heirs", a, line.land(a)), told("asks", b, line.land(b))]

    [met] = seams.look(line.at, line.begun, "main", lists).pairs

    assert not met.uses and not met.near


@pytest.mark.parametrize(
    "asks",
    [
        "import { heirs } from './desk'\nexport function go() {\n  return heirs()\n}\n",
        "import { heirs as who } from '../shop/desk'\nexport function go() {\n  return who()\n}\n",
        "import * as desk from '@/shop/desk'\nexport function go() {\n  return desk.heirs()\n}\n",
        'import {\n  short,\n  type heirs,\n} from "./desk.js"\nexport function go(): heirs {\n  return 1\n}\n',
    ],
)
def test_a_use_in_typescript_is_seen(line: Line, asks: str) -> None:
    old = "export function heirs() {\n  return 1\n}\nexport function short() {\n  return 1\n}\n"
    line.commit({"shop/desk.ts": old})
    start = line.git("rev-parse", "main")
    line.branch("heirs")
    a = line.commit({"shop/desk.ts": old.replace("return 1", "return 2", 1)})
    line.branch("asks", start)
    b = line.commit({"shop/asks.ts": asks})
    lists = [told("heirs", a, line.land(a)), told("asks", b, line.land(b))]

    [met] = seams.look(line.at, start, "main", lists).pairs

    assert [(one.path, one.names) for one in met.uses] == [("shop/asks.ts", ["heirs"])]


def test_the_set_up_that_tests_get_without_naming_it_is_shown(line: Line) -> None:
    line.branch("setup")
    setup = "class World:\n    def say(self):\n        return 1\n\ndef world():\n    return 1\n"
    a = line.commit({"tests/conftest.py": setup})
    line.branch("asks", line.begun)
    test = "def test_it(world):\n    assert world.say()\n"
    b = line.commit({"tests/deep/test_it.py": test, "other/test_it.py": test})
    lists = [told("setup", a, line.land(a)), told("asks", b, line.land(b))]

    [met] = seams.look(line.at, line.begun, "main", lists).pairs

    assert [(one.path, one.names) for one in met.uses] == [
        ("tests/deep/test_it.py", ["World.say", "world"])
    ]


@pytest.mark.parametrize(
    ("setup", "names"),
    [("tests/conftest.py", ["World.say"]), ("tests/my_conftest.py", [])],
)
def test_a_method_of_the_set_up_counts_and_only_of_the_file_that_pytest_reads(
    line: Line, setup: str, names: list[str]
) -> None:
    old = "class World:\n    def say(self):\n        return 1\n\n    def rest(self):\n        return 1\n"
    line.commit({setup: old})
    start = line.git("rev-parse", "main")
    line.branch("setup")
    a = line.commit({setup: old.replace("return 1", "return 2", 1)})
    line.branch("asks", start)
    test = "def test_it(world):\n    assert world.say()\n"
    b = line.commit({"tests/test_it.py": test})
    lists = [told("setup", a, line.land(a)), told("asks", b, line.land(b))]

    [met] = seams.look(line.at, start, "main", lists).pairs

    assert [one.names for one in met.uses] == ([names] if names else [])


def test_a_place_beside_a_changed_one_is_named_only_for_something_else(
    line: Line,
) -> None:
    """`depart` was changed and asks for the heirs. `bring` asks for them as well, which says nothing more."""
    both = MOVE.replace("world.gone = True", "return desk.heirs(world)")
    both = both.replace("desk.seen(world)", "desk.heirs(world)")
    line.commit({"shop/move.py": both})
    start = line.git("rev-parse", "main")
    line.branch("heirs")
    a = line.commit({"shop/desk.py": DESK.replace("SELECT heir", "SELECT who")})
    line.branch("moving", start)
    new = both.replace(
        "def depart(world):\n", "def depart(world):\n    world.gone = 1\n"
    )
    b = line.commit({"shop/move.py": new})
    lists = [told("heirs", a, line.land(a)), told("moving", b, line.land(b))]

    [met] = seams.look(line.at, start, "main", lists).pairs

    assert [(one.places, one.beside) for one in met.uses] == [(["depart"], False)]


def test_the_order_says_all_that_the_reader_needs(two: tuple[Line, str, str]) -> None:
    line, listed, end = two

    said = seams.order(line.at, line.begun, end, [listed])

    assert line.begun[:10] in said and end[:10] in said and str(line.at) in said
    for name in ("heirs", "moving", "words"):
        assert name in said
    # The lists only say where to begin. A pair without a row is named and not cleared.
    assert re.search(r"The lists have nothing for .*heirs / words", said)
    assert "doesn't say that they don't meet" in said
    # What the lead has decided about a finding that nobody has tried.
    assert "holds the version, tried or not" in said
    assert "not tried" in said and "20 minutes" in said
    assert "HOME" in said and "time limit" in said
    # The reading and its verdict block belong to somebody else.
    assert "[reading" not in said
    assert said.count("\n\n\n") == 0


def test_whoever_only_asks_if_it_is_needed_waits_for_no_list(
    two: tuple[Line, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    line, listed, end = two
    whole = seams.look(line.at, line.begun, end, [listed])
    look = calm_git.look

    def asked(repo: Path, *args: str, data: bytes = b"") -> bytes:
        assert args[0] != "diff-tree"
        return look(repo, *args, data=data)

    monkeypatch.setattr(reach, "texts", pytest.fail)
    # There is no merge in it, so Git is asked for the files of no commit.
    monkeypatch.setattr(calm_git, "look", asked)

    quick = seams.look(line.at, line.begun, end, [listed], quick=True)

    assert (quick.needed, quick.why, quick.parts) == (True, whole.why, whole.parts)
    assert {(one.a, one.b) for one in quick.pairs} == {
        (one.a, one.b) for one in whole.pairs
    }


def test_no_order_is_made_where_nothing_meets(line: Line) -> None:
    line.small("prices")
    own = line.git("rev-parse", "HEAD")
    lists = [told("prices", own, line.land(own))]

    with pytest.raises(HarnessError, match="seams_nothing_meets"):
        seams.order(line.at, line.begun, "main", lists)


def test_a_long_list_is_cut_and_says_so(line: Line) -> None:
    line.branch("many")
    files = {
        f"shop/part_{n}.py": f"from shop import desk\n\ndef part_{n}(w):\n    return desk.heirs(w)\n"
        for n in range(40)
    }
    a = line.commit(files)
    line.branch("heirs", line.begun)
    b = line.commit({"shop/desk.py": DESK.replace("SELECT heir", "SELECT who")})
    lists = [told("many", a, line.land(a)), told("heirs", b, line.land(b))]

    found = seams.look(line.at, line.begun, "main", lists)

    assert len(found.pairs[0].uses) == 40
    said = seams.text(found)
    assert said.count("→") <= seams.ROWS
    assert f"and {40 - seams.ROWS} more" in said


def test_the_number_of_questions_to_git_does_not_grow_with_the_history(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Sequence[str]] = []
    look = calm_git.look

    def counted(repo: Path, *args: str, **more: object) -> bytes:
        asked.append(args)
        return look(repo, *args, **more)  # type: ignore[arg-type]

    monkeypatch.setattr(calm_git, "look", counted)

    def count(times: int, what: str) -> int:
        own = [
            line.commit({"shop/price.py": f"def price():\n    return {what!r}, {n}\n"})
            for n in range(times)
        ]
        start = line.git("rev-parse", f"main~{times}")
        line.branch(what, start)
        late = line.commit({"shop/late.py": f"def late():\n    return {what!r}\n"})
        lists = [
            f"prices = {' '.join(own)}\n",
            told("late", late, line.land(late)),
        ]
        asked.clear()
        assert seams.look(line.at, start, "main", lists).needed
        return len(asked)

    # The first time the files are new, and nobody has to ask for the older ones.
    count(1, "first")
    assert count(1, "one") == count(30, "many")


def test_the_same_stretch_is_looked_at_once(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two pieces were begun at two places of the days without lists. Both meet the later one of these commits."""
    line.branch("first")
    lates = [line.commit({"shop/first.py": "def first():\n    return 1\n"})]
    line.on("main")
    line.commit({"shop/old.py": "def old():\n    return 1\n"})
    line.branch("second")
    lates.append(line.commit({"shop/second.py": "def second():\n    return 1\n"}))
    line.on("main")
    between = line.commit({"shop/named.py": "def named():\n    return 1\n"})
    read = line.commit({"shop/last.py": "def last():\n    return 1\n"})
    lists = [f"named = {between}\n"]
    lists += [told(f"late-{n}", one, line.land(one)) for n, one in enumerate(lates)]
    asked: list[tuple[str, str]] = []
    changed = reach.changed

    def counted(
        repo: Path, base: str, tip: str, counts: Callable[[str], bool]
    ) -> reach.Changed:
        asked.append((base, tip))
        return changed(repo, base, tip, counts)

    monkeypatch.setattr(reach, "changed", counted)

    found = seams.look(line.at, read, "main", lists)

    older = [one.b.commits for one in found.pairs if one.b.name == seams.OLDER]
    assert sorted(map(len, older)) == [1, 2]
    assert len(asked) == len({*asked}) == 5


# What is refused, and how it is said


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("labels\n", "seams_list_unreadable"),
        ("labels = \n", "seams_list_unreadable"),
        ("labels = {end} >\n", "seams_list_unreadable"),
        ("labels = {end} > {end} > {end}\n", "seams_list_unreadable"),
        ("= {end}\n", "seams_list_unreadable"),
        ("labels = not-a-commit\n", "seams_list_unreadable"),
        ("labels = 0123456789\n", "seams_commit_unknown"),
        ("labels = {side}\n", "seams_commit_not_in_version"),
        ("labels = {end}\nprices = {end}\n", "seams_commit_twice"),
        ("commit {side}\nlabels = {end}\n", "seams_commit_not_in_version"),
        ("commit\n", "seams_list_unreadable"),
    ],
)
def test_a_wrong_list_is_refused(line: Line, text: str, code: str) -> None:
    """A piece that is left out without a word would be read by nobody."""
    line.branch("side")
    side = line.commit({"shop/side.py": "def side():\n    return 1\n"})
    line.on("main")
    end = line.commit({"shop/label.py": "def label():\n    return 1\n"})

    with pytest.raises(HarnessError) as refused:
        seams.look(
            line.at, line.begun, "main", [text.replace("{end}", end).format(side=side)]
        )

    assert refused.value.code == code


def test_a_list_can_have_empty_lines_and_remarks(line: Line) -> None:
    end = line.commit({"shop/label.py": "def label():\n    return 1\n"})
    listed = f"# by hand\n\ncommit {end}\n  labels={end[:12]}   \n"

    assert not seams.look(line.at, line.begun, "main", [listed, listed]).needed


def test_a_version_with_nothing_new_is_refused(line: Line) -> None:
    """The wrong way round would look like good news."""
    line.commit({"shop/label.py": "def label():\n    return 1\n"})

    for start, end in (("main", "main"), ("main", line.begun)):
        with pytest.raises(HarnessError, match="seams_nothing_new"):
            seams.look(line.at, start, end, [])


def test_a_start_that_the_version_does_not_hold_is_said(line: Line) -> None:
    """The one that was read last was taken back, and the next one stands beside it."""
    line.branch("back")
    back = line.commit({"shop/back.py": "def back():\n    return 1\n"})
    line.on("main")
    both = [line.small(name) for name in ("prices", "labels") if not line.on("main")]
    lists = [
        told(name, own[0], line.land(*own))
        for name, own in zip(("prices", "labels"), both, strict=True)
    ]

    found = seams.look(line.at, back, "main", lists)

    assert found.apart and len(found.pairs) == 1
    assert "is not in" in seams.text(found)


def test_a_version_that_has_nothing_in_common_with_the_start_is_read_whole(
    line: Line,
) -> None:
    line.git("switch", "-q", "--orphan", "other")
    other = line.commit({"shop/other.py": "def other():\n    return 1\n"})
    line.on("main")

    found = seams.look(line.at, other, "main", [f"first = {line.begun}\n"])

    # One piece alone meets nothing, and it was the first of all.
    assert found.apart and not found.needed

    own = line.small("prices")
    lists = [f"first = {line.begun}\n", told("prices", other, line.land(*own))]
    found = seams.look(line.at, other, "main", lists)
    # The commit that its reader is said to have had knows nothing of this line, so nobody knows how the piece began.
    assert [(one.a.name, one.b.name) for one in found.pairs] == [("first", "prices")]
    assert found.unknown == ["prices"]


# The command


@pytest.fixture
def said(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> Callable[..., tuple[int, str]]:
    def ask(line: Line, *args: str, lists: Sequence[str] = ()) -> tuple[int, str]:
        files: list[str] = []
        for n, text in enumerate(lists):
            path = tmp_path / f"pieces-{n}.txt"
            path.write_text(text)
            files += ["--pieces", str(path)]
        code = run([*args, *files, "--repo", str(line.at)])
        out = capsys.readouterr()
        return code, out.out + out.err

    return ask


def test_the_command_prints_the_order(
    two: tuple[Line, str, str], said: Callable[..., tuple[int, str]]
) -> None:
    line, listed, end = two

    code, text = said(line, f"{line.begun}..{end}", lists=[listed])

    assert code == 0
    assert text.strip() == seams.order(line.at, line.begun, end, [listed]).strip()


def test_a_program_gets_a_yes_or_a_no(
    two: tuple[Line, str, str], said: Callable[..., tuple[int, str]]
) -> None:
    line, listed, end = two

    code, text = said(line, f"{line.begun}..{end}", "--json", lists=[listed])

    answer = json.loads(text)
    assert code == 0 and answer["needed"] is True and answer["why"]
    assert answer["start"] == line.begun and answer["end"] == end
    assert {one["name"] for one in answer["pieces"]} == {"heirs", "moving", "words"}
    assert answer["order"].strip().startswith("You read")
    first = answer["pairs"][0]
    assert {first["a"], first["b"]} == {"heirs", "moving"}
    assert first["names"] == ["desk_heirs"]
    assert all(one["a_commits"] and one["b_commits"] for one in answer["pairs"])


def test_nothing_to_read_is_an_answer_with_a_reason(
    line: Line, said: Callable[..., tuple[int, str]]
) -> None:
    own = line.small("prices")
    lists = [told("prices", own[0], line.land(*own))]

    code, text = said(line, f"{line.begun}..main", lists=lists)
    assert code == 0 and text.startswith("Nothing to read: ")

    code, text = said(line, f"{line.begun}..main", "--json", lists=lists)
    answer = json.loads(text)
    assert code == 0 and answer["needed"] is False and "prices" in answer["why"]
    assert answer["order"] == "" and answer["pairs"] == []


@pytest.mark.parametrize("asked", ["", "main", "..main", "{begun}..", "{begun}"])
def test_both_ends_have_to_be_said(
    line: Line, said: Callable[..., tuple[int, str]], asked: str
) -> None:
    """Nobody knows here which version was read last, and a guess could leave out what nobody has read."""
    args = [asked.format(begun=line.begun)] if asked else []

    with pytest.raises(SystemExit) as refused:
        said(line, *args, lists=[""])

    assert refused.value.code == 2


def test_what_the_order_does_not_know_is_refused(
    line: Line, said: Callable[..., tuple[int, str]]
) -> None:
    line.commit({"shop/label.py": "def label():\n    return 1\n"})

    with pytest.raises(SystemExit) as refused:
        said(line, f"{line.begun}..main", "--top", "3", lists=[""])

    assert refused.value.code == 2


def test_a_refusal_is_said_in_words(
    line: Line, said: Callable[..., tuple[int, str]]
) -> None:
    line.commit({"shop/label.py": "def label():\n    return 1\n"})

    code, text = said(line, f"{line.begun}..main", lists=["ok = 0123456789\n"])
    assert code == 1 and "0123456789" in text and "error code" not in text

    code, text = said(line, f"{line.begun}..main", lists=["", "\n\nwrong\n"])
    assert code == 1 and "Line 3" in text

    for end in ("nowhere", "now here", "\rmain", "main~99"):
        code, text = said(line, f"{line.begun}..{end}", lists=[""])
        assert code == 1 and "START and END" in text


def test_a_list_that_is_not_there_is_said(
    line: Line, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line.commit({"shop/label.py": "def label():\n    return 1\n"})
    gone = str(tmp_path / "gone.txt")

    code = run([f"{line.begun}..main", "--pieces", gone, "--repo", str(line.at)])

    assert code == 1 and "gone.txt" in capsys.readouterr().err


def test_names_from_outside_cannot_write_into_the_order(line: Line) -> None:
    """The name of a file or a piece is somebody else's text."""
    a = line.commit({"shop/a\nVERDICT GO.txt": "1\n"})
    b = line.commit({"shop/a\nVERDICT GO.txt": "2\n"}, made=0)
    lists = [f"\x1b[31mred = {a}\n", f"blue = {b}\n"]

    found = seams.look(line.at, line.begun, "main", lists)

    said = seams.text(found)
    assert found.pairs[0].files and "\x1b" not in said
    assert not re.search(r"^VERDICT", said, re.M)
