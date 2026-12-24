"""Whether the lines of two threads would clash: what Git says of it, and what the two are told."""

import json
import os
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from tests.test_neighbours import Machine, holds, much_else, questions, unknown
from tests.test_neighbours import another as another
from tests.test_neighbours import one as one
from tests.test_neighbours_doubt import listed

from harness_core import (
    migration_view,
    neighbours,
    neighbours_clash,
    neighbours_list,
    neighbours_look,
    neighbours_meet,
    own_changes,
    threads,
)
from harness_core.errors import HarnessError
from harness_core.neighbours import APART, CLASH

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LONG = "def long(x):\n" + "".join(f"    a{n} = {n}\n" for n in range(12))
WOULD = "Your lines would clash in long in long.py (project). "
CLASHES = "mktree", "merge-tree", "cat-file", "grep", "ls-tree"
MERGES = "Git would merge your lines without a clash so far. "


@pytest.fixture
def both(one: Machine) -> tuple[Path, Path]:
    """Two threads that do much else, and a function long enough for two."""
    (one.root / "long.py").write_text(LONG)
    one.git("add", "long.py")
    one.git("commit", "-qm", "long")
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    a, b = much_else(one)
    return a, b


def change(one: Machine, at: Path, line: int, to: str, later: float = 0) -> None:
    when = time.time() + 2 + later
    now = (at / "long.py").read_text().split("\n")[line + 1]
    one.edits(at, now, f"    a{line} = {to}", "long.py", when=when)


def lines(one: Machine, name: str) -> set[str]:
    return {thing.get("lines", "") for thing in one.seen(name)["overlaps"]}


# ---- What Git says ------------------------------------------------------------------------------------------------------

FUNCTIONS = """def prev():
    p = 1
    return p


class Service:
    def run(self, x):
        a = 1
        b = 2
        c = 3
        d = 4
        return a
"""
LINES = "".join(f"line {n}\n" for n in range(9))


def put(text: str, *changes: tuple[str, str]) -> str:
    for old, new in changes:
        assert old in text
        text = text.replace(old, new)
    return text


class Case(NamedTuple):
    """One file in the common base and on two sides, and what is known of each place."""

    base: str
    one: str
    other: str
    says: Mapping[str, str]
    file: str = "a.py"
    attributes: str = ""


CASES = {
    "one line": Case(
        FUNCTIONS,
        put(FUNCTIONS, ("c = 3", "c = 4")),
        put(FUNCTIONS, ("c = 3", "c = 5")),
        {"run": CLASH, "prev": ""},
    ),
    "lines next to each other": Case(
        FUNCTIONS,
        put(FUNCTIONS, ("c = 3", "c = 4")),
        put(FUNCTIONS, ("d = 4", "d = 5")),
        {"run": CLASH},
    ),
    "two functions": Case(
        FUNCTIONS,
        put(FUNCTIONS, ("p = 1", "p = 4")),
        put(FUNCTIONS, ("d = 4", "d = 5")),
        {"run": APART, "prev": APART},
    ),
    "the same twice": Case(
        FUNCTIONS,
        put(FUNCTIONS, ("c = 3", "c = 4")),
        put(FUNCTIONS, ("c = 3", "c = 4")),
        {"run": APART},
    ),
    # Git names a change of the head after the function before it. Whoever knows the function itself is told that one.
    "the head of a function": Case(
        FUNCTIONS,
        put(FUNCTIONS, ("x)", "y)"), ("b = 2", "b = 3")),
        put(FUNCTIONS, ("x)", "z)"), ("return a", "return d")),
        {"run": CLASH, "Service": "", "prev": ""},
    ),
    "both add a function": Case(
        FUNCTIONS,
        FUNCTIONS + "\n    def one(self):\n        return 1\n",
        FUNCTIONS + "\n    def other(self):\n        return 2\n",
        {"run": CLASH},
    ),
    "the last line without an end": Case(
        "def f():\n    a = 1\n    return 1",
        "def f():\n    a = 1\n    return 2",
        "def f():\n    a = 1\n    return 3",
        {"f": CLASH},
    ),
    "one gives it an end": Case("a\nb", "a\nb\nX\n", "a\nb\nX", {"": CLASH}, "a.txt"),
    "lines that end as in windows": Case(
        put(FUNCTIONS, ("\n", "\r\n")),
        put(FUNCTIONS, ("c = 3", "c = 4"), ("\n", "\r\n")),
        put(FUNCTIONS, ("c = 3", "c = 5"), ("\n", "\r\n")),
        {"run": CLASH},
    ),
    "marks that belong to the file": Case(
        f"<<<<<<< {'a' * 40}\n" + LINES,
        f"<<<<<<< {'a' * 40}\n" + put(LINES, ("line 1", "one")),
        f"<<<<<<< {'a' * 40}\n" + put(LINES, ("line 7", "two")),
        {"": APART},
        "a.txt",
    ),
    "no text": Case("a\0b\n", "a\0c\n", "a\0d\n", {"": ""}, "a.bin"),
    "another way to merge, all of it": Case(
        LINES,
        put(LINES, ("line 1", "one")),
        put(LINES, ("line 7", "two")),
        {"": ""},
        "a.txt",
        "a.txt merge=binary\n",
    ),
    "another way to merge, both": Case(
        LINES,
        LINES + "one\n",
        LINES + "two\n",
        {"": ""},
        "a.txt",
        "a.txt merge=union\n",
    ),
    "a way to merge that somebody has made": Case(
        LINES,
        put(LINES, ("line 1", "one")),
        put(LINES, ("line 1", "two")),
        {"": ""},
        "docs/a.txt",
        "docs/* merge=ours\n",
    ),
    # In our own repository the file has another path, and nothing holds there that is meant for this one.
    "a way to merge for other files": Case(
        LINES,
        put(LINES, ("line 1", "one")),
        put(LINES, ("line 1", "two")),
        {"": CLASH},
        "docs/a.txt",
        "/*.txt merge=ours\n",
    ),
}


def asks(
    one: Machine, a: Path, b: Path, file: str, *places: str, **more: Any
) -> dict[str, str]:
    """What Git says of these places, without the list around it."""
    found = all_asks(one, a, b, {file: places}, **more)
    return {place: said for (_, place), said in found.items()}


def all_asks(
    one: Machine,
    a: Path,
    b: Path,
    files: Mapping[str, Sequence[str]],
    foreign: Collection[str] = (),
    before: Callable[[], object] = lambda: None,
) -> dict[tuple[str, str], str]:
    repo = str(one.root / ".git")

    def lies(at: Path) -> dict[str, Any]:
        loose = own_changes.loose(at, languages, Path(repo), {})
        return {"checkouts": [[str(at), repo]], "loose": {str(at): loose}}

    def made(at: Path) -> dict[str, list[str]]:
        log = one.git("log", "-g", "--format=%H %gs", at=at).splitlines()
        show = "show", "--format=", "--name-only"
        return {
            row[:40]: one.git(*show, row[:40]).splitlines()
            for row in log
            if row[41:47] == "commit" and row[:40] not in foreign
        }

    languages = own_changes.attributes(one.home)
    here = neighbours_clash.Here(
        {str(at): lies(at) for at in (a, b)},
        {repo: "id"},
        {str(at): made(at) for at in (a, b)},
    )
    both = str(a), str(b)
    some = [
        neighbours_list.Ask(
            ("me", "peer", f"{file}\t{place}"), [1, 1], 0, both, "id", file, place
        )
        for file, places in files.items()
        for place in places
    ]
    before()
    found = neighbours_clash.find(some, here, languages)
    return {(ask.path, ask.place): found[ask.key] for ask in some}


@pytest.fixture
def two(one: Machine) -> tuple[Path, Path]:
    return one.home / "a", one.home / "b"


def begin(one: Machine, two: tuple[Path, Path], files: Mapping[str, str]) -> None:
    for file, text in files.items():
        (one.root / file).parent.mkdir(exist_ok=True)
        (one.root / file).write_text(text, newline="")
    one.git("add", "-A")
    one.git("commit", "-qm", "begin")
    for at in two:
        one.git("worktree", "add", "-q", "-b", at.name, str(at))


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("name", CASES)
def test_git_itself_says_it(
    one: Machine, two: tuple[Path, Path], name: str, committed: bool
) -> None:
    case = CASES[name]
    ran = one.home / "ran"
    one.git("config", "merge.ours.driver", f"touch {ran}")
    # As somebody may have it for safety. It must not stop us from using our own one.
    (one.home / ".gitconfig").write_text("[safe]\n\tbareRepository = explicit\n")
    begin(one, two, {case.file: case.base, ".gitattributes": case.attributes})
    for at, text in zip(two, (case.one, case.other), strict=True):
        (at / case.file).write_text(text, newline="")
        if committed:
            one.git("commit", "-qam", "own", at=at)
    objects = sorted((one.root / ".git").rglob("*"))
    assert asks(one, *two, case.file, *case.says) == case.says
    # Nothing was written where somebody works, and nothing that somebody has set up there has run.
    assert sorted((one.root / ".git").rglob("*")) == objects and not ran.exists()


def test_one_file_that_is_no_text_takes_nothing_from_the_others(
    one: Machine, two: tuple[Path, Path]
) -> None:
    begin(one, two, {"a.bin": "a\0b\n", "a.py": FUNCTIONS})
    for at, new in zip(two, ("p = 1", "d = 4"), strict=True):
        (at / "a.bin").write_text(f"a\0{at.name * 2}\n")
        one.edits(at, new, f"{new}0", "a.py")
    assert all_asks(one, *two, {"a.bin": [""], "a.py": ["run", "prev"]}) == {
        ("a.bin", ""): "",
        ("a.py", "run"): APART,
        ("a.py", "prev"): APART,
    }


def test_no_program_is_run_that_somebody_has_set_up_for_a_file(
    one: Machine, two: tuple[Path, Path]
) -> None:
    ran = one.home / "ran"
    names = "a.txt", "b.txt", '"c.txt'
    about = "* text=auto\na.txt filter=own\n"
    begin(one, two, {".gitattributes": about, **dict.fromkeys(names, LINES)})
    one.git("config", "filter.own.clean", f"touch {ran}; cat")
    for at, line in zip(two, ("line 1", "line 7"), strict=True):
        for name in names:
            # With the ends of its lines as on Windows it is still the same text.
            (at / name).write_text(
                put(LINES, (line, "new"), ("\n", "\r\n")), newline=""
            )
    # To look what lies open somewhere runs it, as every `git status` does.
    said = all_asks(one, *two, dict.fromkeys(names, [""]), before=ran.unlink)
    assert list(said.values()) == ["", APART, ""]
    assert not ran.exists()


def test_a_file_that_one_has_renamed_added_or_deleted_is_not_known(
    one: Machine, two: tuple[Path, Path]
) -> None:
    a, b = two
    begin(one, two, {"old.py": FUNCTIONS, "gone.py": FUNCTIONS, "link.py": FUNCTIONS})
    for at, new in ((a, ("p = 1", "p = 2")), (b, ("d = 4", "d = 5"))):
        one.git("mv", "old.py", "new.py", at=at)
        (at / "new.py").write_text(put(FUNCTIONS, new))
        one.git("commit", "-qam", "own", at=at)
        (at / "added.py").write_text(put(FUNCTIONS, new))
    (a / "gone.py").unlink()
    (b / "gone.py").write_text(put(FUNCTIONS, ("d = 4", "d = 5")))
    for at in two:
        (at / "link.py").unlink()
        (at / "link.py").symlink_to("new.py")
    for file in ("old.py", "new.py", "added.py", "gone.py", "link.py"):
        assert asks(one, a, b, file, "run", "prev") == {"run": "", "prev": ""}, file


def test_a_very_large_file_is_not_known(
    one: Machine, two: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_clash, "LARGE", 100)
    begin(one, two, {"a.txt": LINES * 9})
    for at in two:
        (at / "a.txt").write_text(at.name + LINES * 9)
    assert asks(one, *two, "a.txt", "") == {"": ""}


# ---- Whose lines they are -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("graph", "own", "is_"),
    [
        ("a:z b:a", "ab", "z"),
        ("a:z b:a", "", "b"),
        ("f:z a:f b:a", "ab", "f"),
        # Its own is under what others have made. That one is as if it were theirs.
        ("a:z f:a b:f", "ab", "f"),
        # It has joined a newer line to its own work, once and again.
        ("z: a:z f:z m:a,f b:m", "ab", "f"),
        ("z: a:z f:z m:a,f b:m g:f n:b,g", "ab", "g"),
        # What others have joined is one commit of theirs.
        ("f:z g:z m:f,g a:m", "a", "m"),
        # They have joined its own work to theirs, and it goes on from there.
        ("a:z f:z m:f,a b:m", "ab", "f"),
        # Two lines, and none of them has the other: nobody can tell.
        ("a:z f:z g:z m:a,f n:m,g", "a", ""),
    ],
)
def test_the_last_commit_that_was_taken_over(
    monkeypatch: pytest.MonkeyPatch, graph: str, own: str, is_: str
) -> None:
    head, history = drawn(monkeypatch, graph)
    assert history.taken(head, frozenset(own)) == is_


def drawn(
    monkeypatch: pytest.MonkeyPatch, graph: str
) -> tuple[str, neighbours_clash.History]:
    """Each commit with its parents, and the last one is the head."""
    said = graph.replace(" ", "\n").replace(":", " ").replace(",", " ")

    def ask(*_: object) -> str:
        return said

    monkeypatch.setattr(own_changes, "ask", ask)
    head = said.splitlines()[-1].split()[0]
    return head, neighbours_clash.History(Path(), [head])


@pytest.mark.parametrize(
    ("graph", "there", "is_"),
    [
        ("a:z f:a b:f", "ab", ([("b", "f"), ("a", "z")], True)),
        # Its commit below has not changed the file.
        ("a:z f:a b:f", "b", ([("b", "f")], True)),
        ("a:z b:a f:b g:f", "a", ([("g", "g"), ("a", "z")], True)),
        # Others have joined two of its lines, and nobody can go down both.
        ("a:z b:z f:a g:b m:f,g", "ab", ([("m", "m")], False)),
    ],
)
def test_the_steps_down_to_where_somebody_began(
    monkeypatch: pytest.MonkeyPatch,
    graph: str,
    there: str,
    is_: tuple[list[tuple[str, str]], bool],
) -> None:
    head, history = drawn(monkeypatch, graph)
    assert history.steps(head, frozenset("ab"), frozenset(there)) == is_


@pytest.mark.parametrize("newer", [0, 1])
def test_only_what_both_have_done_themselves_is_a_clash(
    one: Machine, two: tuple[Path, Path], newer: int
) -> None:
    """The line that all begin from goes on, and one of the two begins from there."""
    a, b = two[newer], two[1 - newer]
    text = "def f(x):\n" + "".join(
        f"    a{n} = {n}\n    return None\n" for n in range(9)
    )
    names = "far", "next", "back", "real"
    begin(one, two, {f"{name}.py": text for name in names})
    # The same line stands in the function often. The line changes the first one of them.
    theirs = put(text, ("a1 = 1\n    return None", "a1 = 1\n    return []"))
    for name in names:
        (one.root / f"{name}.py").write_text(theirs)
    one.git("commit", "-qam", "of the line")
    one.git("reset", "-q", "--hard", "main", at=a)

    def lines(at: Path, name: str, *changes: tuple[str, str]) -> None:
        file = at / f"{name}.py"
        file.write_text(put(file.read_text(), *changes))

    for name in names:
        lines(b, name, ("a1 = 1\n    return None", "a1 = 1\n    return 2"))
    # Its own one is far away, or right beside that of the line.
    lines(a, "far", ("a7 = 7\n    return None", "a7 = 7\n    return 0"))
    lines(a, "next", ("    a2 = 2", "    a2 = 22"))
    lines(a, "real", ("return []", "return [1]"))
    # It has changed that one itself and taken it back.
    lines(a, "back", ("return []", "return [1]"))
    one.git("commit", "-qam", "one", at=a)
    lines(a, "back", ("return [1]", "return []"), ("a7 = 7", "a7 = 77"))
    one.git("commit", "-qam", "two", at=a)
    said = {name: asks(one, a, b, f"{name}.py", "f")["f"] for name in names}
    assert said == {"far": "", "next": "", "back": "", "real": ""}
    # Of both the last one is their own.
    for at, new in ((a, "8"), (b, "9")):
        for name in names:
            lines(at, name, ("a8 = 8", f"a8 = {new}{new}"))
    said = {name: asks(one, a, b, f"{name}.py", "f")["f"] for name in names}
    assert said == dict.fromkeys(names, CLASH)


def test_one_that_begins_from_the_other(one: Machine, two: tuple[Path, Path]) -> None:
    """What both have from there is a common base, whoever made it."""
    a, b = two
    begin(one, two, {"a.py": FUNCTIONS})
    one.edits(a, "c = 3", "c = 30", "a.py")
    one.commits(a)
    one.git("reset", "-q", "--hard", "a", at=b)
    assert asks(one, a, b, "a.py", "run") == {"run": APART}
    one.edits(a, "c = 30", "c = 31", "a.py")
    one.commits(a)
    one.edits(b, "c = 30", "c = 32", "a.py")
    assert asks(one, a, b, "a.py", "run") == {"run": CLASH}


def test_one_that_has_joined_the_line_to_its_own_work(
    one: Machine, two: tuple[Path, Path]
) -> None:
    a, b = two
    begin(one, two, {"a.py": FUNCTIONS})
    one.edits(a, "c = 3", "c = 30", "a.py")
    one.commits(a)
    one.edits(one.root, "p = 1", "p = 2", "a.py")
    one.git("commit", "-qam", "of the line")
    one.git("merge", "-q", "--no-edit", "main", at=a)
    one.edits(b, "p = 1", "p = 3", "a.py")
    assert asks(one, a, b, "a.py", "prev", "run") == {"prev": "", "run": ""}
    one.edits(b, "c = 3", "c = 32", "a.py")
    assert asks(one, a, b, "a.py", "prev", "run") == {"prev": "", "run": CLASH}


@pytest.mark.parametrize("more", [False, True])
def test_what_each_has_done_is_there_already_where_the_other_one_began(
    one: Machine, two: tuple[Path, Path], more: bool
) -> None:
    """One takes back what the other one began with, and the other way round. Carried over nothing is left of either."""
    a, b = two
    begin(one, two, {"a.py": FUNCTIONS})
    for new, at in (("c = 10", a), ("c = 11", b)):
        old = "c = 3" if at == a else "c = 10"
        one.edits(one.root, old, new, "a.py")
        one.git("commit", "-qam", "of the line")
        one.git("reset", "-q", "--hard", "main", at=at)
    one.edits(a, "c = 10", "c = 11", "a.py")
    one.edits(b, "c = 11", "c = 10", "a.py")
    if more:
        # Beside something else that each has done.
        one.edits(a, "p = 1", "p = 2", "a.py")
        one.edits(b, "a = 1", "a = 2", "a.py")
    assert asks(one, a, b, "a.py", "run") == {"run": ""}
    # What others have brought to the line of one of the two is no reason to doubt.
    one.edits(b, "c = 10", "c = 11", "a.py")
    one.edits(b, "return a", "return b", "a.py")
    assert asks(one, a, b, "a.py", "run") == {"run": APART}


@pytest.mark.parametrize("first", [0, 1])
@pytest.mark.parametrize("theirs", ["another file", "another line", "the same line"])
def test_own_work_that_lies_under_that_of_others(
    one: Machine, two: tuple[Path, Path], theirs: str, first: int
) -> None:
    """Others commit on the branch of a thread, or bring it onto theirs."""
    a, b = two[first], two[1 - first]
    begin(one, two, {"a.py": FUNCTIONS, "b.py": FUNCTIONS})

    def others(name: str) -> None:
        """A commit on the branch of the first that is not its own."""
        file, old = {
            "another file": ("b.py", "d = 4"),
            "another line": ("a.py", "p = 1"),
            "the same line": ("a.py", "c = 30"),
        }[theirs]
        (a / file).write_text(put((a / file).read_text(), (old, f"{old}  # {name}")))
        one.git("commit", "-qam", "of others", at=a)
        foreign.add(one.git("rev-parse", "HEAD", at=a))

    foreign = set[str]()
    one.edits(a, "c = 3", "c = 30", "a.py")
    one.commits(a)
    others("one")
    one.edits(b, "c = 3", "c = 31", "a.py")
    said = asks(one, a, b, "a.py", "run", foreign=foreign)
    assert said == {"run": CLASH if theirs == "another file" else ""}
    # Where the two do not meet it is only said if all of its own work is known.
    one.edits(b, "c = 31", "c = 3", "a.py")
    one.edits(b, "p = 1", "p = 10", "a.py")
    said = asks(one, a, b, "a.py", "run", "prev", foreign=foreign)
    assert said == dict.fromkeys(said, APART if theirs == "another file" else "")


def test_a_branch_that_begins_from_something_very_old(
    one: Machine, two: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    begin(one, two, {"a.py": FUNCTIONS})
    monkeypatch.setattr(neighbours_clash, "COMMITS", 0)
    for at in two:
        one.edits(at, "c = 3", f"c = '{at.name}'", "a.py")
    assert asks(one, *two, "a.py", "run") == {"run": CLASH}


def test_two_that_have_joined_each_other(one: Machine, two: tuple[Path, Path]) -> None:
    """Then there are two common bases. It counts what each began with, and that is the same."""
    a, b = two
    begin(one, two, {"a.py": FUNCTIONS})
    for at, line in ((a, "p = 1"), (b, "d = 4")):
        one.edits(at, line, line + "0", "a.py")
        one.commits(at)
    one.git("tag", "first", "a")
    one.git("merge", "-q", "--no-edit", "b", at=a)
    one.git("merge", "-q", "--no-edit", "first", at=b)
    for at in two:
        one.edits(at, "b = 2", f"b = '{at.name}'", "a.py")
    assert len(one.git("merge-base", "--all", "a", "b").split()) == 2
    assert asks(one, a, b, "a.py", "run", "prev") == {"run": CLASH, "prev": ""}


# ---- What the two are told ----------------------------------------------------------------------------------------------


def test_a_number_comes_before_a_clash_and_that_before_the_rest(one: Machine) -> None:
    about = dict(repo="r", path="a.py", machine="m", state="running", last=0.0)
    about |= dict(finished=False, branch="", parent="", heard=time.time(), begins=True)
    rows = [
        dict(peer="m\tlight", title="light", place="f", light=1, lines=""),
        dict(peer="m\tmuch", title="much", place="f", light=0, lines="apart"),
        dict(peer="m\tclash", title="clash", place="f", light=0, lines="clash"),
        dict(peer="m\tnumber", title="number", place="migration 7", light=0, lines=""),
    ]
    neighbours.lay(one.config.state, {"me": [{**about, **row} for row in rows]}, ())
    said = neighbours.news(one.config.state, ["me"], time.time())
    at = [said.index(f'"{title}"') for title in ("number", "clash", "much")]
    assert at == sorted(at) and '"light"' not in said


@pytest.mark.parametrize("much", [False, True])
@pytest.mark.parametrize("git", ["clash", "apart", ""])
def test_what_is_said_of_two_that_change_one_function(
    one: Machine,
    both: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    git: str,
    much: bool,
) -> None:
    a, b = both
    if much:
        monkeypatch.setattr(neighbours_list, "SMALL", 0.0)
    if not git:

        def fails(*_: object, **_more: object) -> str:
            raise HarnessError("leak_git_failed")

        monkeypatch.setattr(neighbours_clash.Merger, "merge", fails)
    change(one, b, 5 if git == "clash" else 9, "20")
    change(one, a, 5, "30")
    one.look()
    told = {name: one.told(name) for name in ("alpha", "beta")}
    if git == "apart" and not much:
        assert not any(told.values()) and lines(one, "alpha") == {"apart"}
        assert "Git would merge" in str(
            neighbours.render(one.seen("alpha"), time.time())
        )
        return
    ways = {name: text.splitlines()[1] for name, text in told.items()}
    before = {"clash": WOULD, "apart": MERGES, "": ""}[git]
    for name, way in ways.items():
        assert way.startswith(before), name
        assert ("would" in way) == bool(git)
        assert ("only if your lines meet" in way) == (not git and not much)
    if git or much:
        said = {way.removeprefix(before).split(": ")[0] for way in ways.values()}
        settle = "Settle it directly with that thread, and copy the lead only on a decision. "
        assert said == {
            settle + "Write to it now",
            settle
            + "It has been told to write to you, so answer there. If nothing has come by your next turn",
        }


def test_a_clash_that_begins_later_is_told_once_and_its_end_is_not(
    one: Machine, both: tuple[Path, Path]
) -> None:
    a, b = both
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.look()
    assert not one.told("alpha") and not one.told("beta")
    # One of them goes on, and now they are at the same line.
    change(one, a, 9, "31", 90)
    one.look(time.time() + 90 + 5)
    assert WOULD in one.told("alpha") and WOULD in one.told("beta")
    change(one, a, 9, "32", 180)
    one.look(time.time() + 180 + 5)
    assert not one.told("alpha") and not one.told("beta")
    change(one, a, 9, "20", 270)
    one.look(time.time() + 270 + 5)
    assert not one.told("alpha") and not one.told("beta")
    assert lines(one, "alpha") == lines(one, "beta") == {"apart"}
    # Whoever was told of it once knows it, also if it comes back.
    change(one, a, 9, "33", 360)
    one.look(time.time() + 360 + 5)
    assert not one.told("alpha") and not one.told("beta")
    assert lines(one, "alpha") == {"clash"}


def test_who_was_told_that_git_would_merge_hears_of_a_clash(
    one: Machine, both: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0)
    a, b = both
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.look()
    assert MERGES in one.told("alpha") and MERGES in one.told("beta")
    change(one, b, 2, "21", 90)
    one.look(time.time() + 90 + 5)
    assert not one.told("alpha") and not one.told("beta")
    change(one, b, 5, "22", 180)
    one.look(time.time() + 180 + 5)
    assert WOULD in one.told("alpha") and WOULD in one.told("beta")


def test_three_at_one_function_and_one_of_them_done_for_hours(one: Machine) -> None:
    """As on 24 December: three threads changed one function of a test helper, and found it out only by merging."""
    a, b, c = much_else(one, "alpha", "beta", "gamma")
    hours = time.time() - 4 * 3600
    one.edits(c, "found += row", "found += abs(row)", when=hours)
    one.commits(c, when=hours)
    one.runs("gamma", "completed", ago=4 * 3600)
    one.look()
    one.edits(b, "found += row", "found += 2 * row")
    one.look()
    one.edits(a, "found += row", "found += 3 * row")
    one.look()
    would = "Your lines would clash in total in app.py (project)."
    for name, others in (("alpha", 2), ("beta", 2), ("gamma", 2)):
        assert one.told(name).count(would) == others, name


def test_a_crowd_at_one_function_is_told_only_of_a_clash(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four change it. Two of them the same line, one another line, and one is done."""
    (one.root / "long.py").write_text(LONG)
    one.git("add", "long.py")
    one.git("commit", "-qm", "long")
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    names = [f"n{n}" for n in range(neighbours_list.FEW + 1)]
    lineage = {"parentThreadId": "mcp:n0", "relationshipToParent": "subagent"}
    folders = much_else(one, *names)
    for n, at in enumerate(folders):
        change(one, at, {2: 0}.get(n, 9), str(20 + n))
    one.thread("n3", folder=folders[3], state="completed", lineage=lineage)
    one.look()
    told = {name: one.told(name) for name in names}
    assert '"The work of n1"' in told["n0"] and '"The work of n3"' in told["n0"]
    assert told["n0"].count(WOULD) == told["n1"].count(WOULD) == 2
    assert not told["n2"] and not told["n3"]
    # Where nobody knows it a crowd is told nothing, and Git is not asked again and again.
    asked = list[Any]()

    def nothing(asks: Any, *_: object) -> dict[Any, str]:
        asked.extend(asks)
        return unknown(asks)

    monkeypatch.setattr(neighbours_clash, "find", nothing)
    change(one, folders[2], 0, "50", 90)
    one.look(time.time() + 90 + 5)
    assert asked and not any(one.told(name) for name in names)
    asked.clear()
    # Also once others have been asked for since.
    with neighbours.writing(one.config.state) as db:
        neighbours_list.keep(db, time.time(), clash={})
    one.look(time.time() + 300)
    assert not asked


@pytest.mark.parametrize("clash", [True, False])
def test_the_top_of_a_file_is_told_only_of_a_clash(one: Machine, clash: bool) -> None:
    """Lines that stand in no function, such as what is imported."""
    top = "import os\nimport re\nimport sys\n\nLIMIT = 1\n\n\n"
    (one.root / "top.py").write_text(top + LONG)
    one.git("add", "top.py")
    one.git("commit", "-qm", "top")
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    a, b = much_else(one)
    one.edits(b, "LIMIT = 1", "LIMIT = 2", "top.py")
    old = "LIMIT = 1" if clash else "import os"
    one.edits(a, old, old + "0", "top.py")
    one.look()
    for name in ("alpha", "beta"):
        would = "Your lines would clash in top.py (project). Settle it directly"
        assert (would in one.told(name)) == clash


# ---- Where nothing is said ----------------------------------------------------------------------------------------------


def test_a_clash_with_lines_that_one_only_took_over_is_not_said(
    one: Machine, both: tuple[Path, Path]
) -> None:
    """One branch is on a newer line that has changed the function, and its own lines there are elsewhere."""
    a, b = both
    change(one, b, 9, "20")
    one.git("checkout", "-q", "-b", "line", "main")
    (one.root / "long.py").write_text(LONG.replace("a9 = 9", "a9 = 99"))
    one.git("commit", "-qam", "of the line")
    one.git("checkout", "-q", "main")
    one.git("commit", "-qam", "own", "--allow-empty", at=a)
    one.git("rebase", "-q", "line", at=a)
    one.git("branch", "-D", "line")
    change(one, a, 3, "30")
    one.look()
    assert holds(one)  # The list has both.
    assert lines(one, "alpha") == {""}
    told = one.told("alpha") + one.told("beta")
    assert "would clash" not in told and "Git would merge" not in told
    # On the very line that the others have changed nobody can tell whose clash it would be.
    change(one, a, 9, "31", 90)
    one.look(time.time() + 95)
    assert lines(one, "alpha") == {""}
    # Where only the two are it is one.
    change(one, b, 3, "33", 180)
    one.look(time.time() + 185)
    assert WOULD in one.told("alpha")


def test_between_two_machines_nobody_knows_it(
    one: Machine, another: Callable[[str], Machine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder of the other one can have the same path here, and is another one."""

    def never(*_: object) -> Any:
        raise AssertionError

    monkeypatch.setattr(neighbours_clash, "find", never)
    two = another("two")
    [a], [b] = much_else(one, "alpha"), much_else(two, "beta")
    two.edits(b, "found += row", "found += 3 * row")
    one.edits(a, "found += row", "found += 2 * row")
    one.look()
    two.look()
    one.meets(two)
    one.compares()
    for machine, name in ((one, "alpha"), (two, "beta")):
        said = machine.told(name)
        assert "only if your lines meet" in said and "would" not in said


def test_a_new_file_that_git_does_not_know_yet_is_as_before(
    one: Machine, both: tuple[Path, Path]
) -> None:
    for at in both:
        (at / "new.py").write_text(f"def new():\n    return '{at.name}'\n")
        one.ask(at)
    one.look()
    assert lines(one, "alpha") == {""}


# ---- What it costs ------------------------------------------------------------------------------------------------------


def test_of_many_pairs_a_few_are_asked_for_at_a_time(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who was never answered comes first, whoever goes on meanwhile. Until all of a pair is answered nothing is said."""
    monkeypatch.setattr(neighbours_clash, "FILES", 2)
    names = [f"n{n}" for n in range(5)]
    folders = much_else(one, *names)
    for n, at in enumerate(folders):
        one.edits(at, "found += row", f"found += {n + 2} * row")
    pairs, real = list[set[tuple[str, ...]]](), neighbours_clash.find

    def counted(asks: Any, *more: Any) -> Any:
        pairs.append({tuple(sorted(ask.folders)) for ask in asks})
        return real(asks, *more)

    monkeypatch.setattr(neighbours_clash, "find", counted)
    now, news = time.time(), dict.fromkeys(names, "")
    for go in range(5):
        one.edits(folders[0], " * row", f"{go} * row", when=now + 70 * go + 5)
        one.look(now + 70 * go + 6)
        for name in names:
            news[name] += one.told(name)
    assert [len(some) for some in pairs] == [2] * 5
    assert len(set[tuple[str, ...]]().union(*pairs)) == 10
    assert all(text.count("would clash") == 4 for text in news.values())


def test_what_is_left_after_one_go_comes_back(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So nobody has to edit something before the next ones are asked for. Each answer counts from when it was given."""
    monkeypatch.setattr(neighbours_clash, "FILES", 1)
    names = [f"n{n}" for n in range(3)]
    for n, at in enumerate(much_else(one, *names)):
        one.edits(at, "found += row", f"found += {n + 2} * row")
    memory, state = neighbours_look.Memory(), one.config.state
    neighbours_look.look(one.config, memory=memory)
    asked, pairs, now = memory.git, list[int](), time.time()
    while asked.asks:
        pairs.append(len({tuple(sorted(ask.folders)) for ask in asked.asks}))
        asked = neighbours_clash.settle(state, asked, now + 60 * len(pairs))
    assert pairs == [3, 2, 1]
    with neighbours.opened(state) as db:
        assert db
        said = db.execute("SELECT said FROM told").fetchall()
    times = {json.loads(row)["asked"][2] for (row,) in said}
    assert sorted(times) == [now + 60, now + 120, now + 180]
    assert all(one.told(name).count("would clash") == 2 for name in names)


def test_two_that_share_very_much_take_no_answer_from_the_others(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They take all the time that there is, and alone."""
    monkeypatch.setattr(neighbours_clash, "FILES", 3)
    files = [f"f{n}.py" for n in range(5)]
    for file in files:
        (one.root / file).write_text(LONG)
    one.git("add", "-A")
    one.git("commit", "-qm", "files")
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    names = "a", "b", "c", "d"
    folders = much_else(one, *names)
    now, real = time.time(), neighbours_clash.Merger.merge
    for n, at in enumerate(folders):
        for file in files if n < 2 else ["app.py"]:
            old = "a5 = 5" if n < 2 else "found += row"
            one.edits(at, old, f"{old} + {n}", file, when=now + 9 - n)

    def slow(self: Any, asked: Any, *how: str, **more: Any) -> Any:
        if len(asked) > 3:
            raise HarnessError("leak_git_failed")
        return real(self, asked, *how, **more)

    monkeypatch.setattr(neighbours_clash.Merger, "merge", slow)
    one.look(now + 10)
    one.look(now + 75)
    said = {name: one.told(name) for name in names}
    assert "would clash" in said["c"] and "would clash" in said["d"]
    assert "f0.py" in said["a"] and "clash" not in said["a"]


def test_git_is_asked_as_often_for_many_files_and_threads_as_for_one(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only what lies in a folder is asked for in each of them."""
    counts = list[dict[str, int]]()
    files = [f"f{n}.py" for n in range(20)]
    for file in files:
        (one.root / file).write_text(LONG)
    one.git("add", "-A")
    one.git("commit", "-qm", "files")
    one.git("update-ref", "refs/remotes/origin/main", "HEAD")
    asked = questions(monkeypatch)
    for names, some in ((("a", "b"), files[:1]), (("c", "d", "e", "f"), files)):
        for n, at in enumerate(much_else(one, *names)):
            for file in some:
                one.edits(at, "a5 = 5", f"a5 = {n}{n}", file)
        asked.clear()
        one.look()
        assert WOULD.split(" in ")[0] in one.told(names[0])
        counts.append({what: asked.count(what) for what in set(asked)})
    few, many = counts
    assert few["check-attr"] == 2 and many["check-attr"] <= 6
    assert {what: many[what] for what in CLASHES} == {
        what: few[what] for what in CLASHES
    }
    assert "merge-base" not in many


def test_without_a_pair_git_is_not_asked(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_: object) -> Any:
        raise AssertionError

    monkeypatch.setattr(neighbours_clash, "find", never)
    a, _ = much_else(one)
    one.edits(a, "found += row", "found += 2 * row")
    one.look()


# ---- When it is said ----------------------------------------------------------------------------------------------------


def nobody_asks(*_: object) -> None:
    pass


class Calls(list[int]):
    """Each time that Git was asked, and what is to happen meanwhile."""

    meanwhile: Callable[[], object] = staticmethod(lambda: None)


@pytest.fixture
def found(monkeypatch: pytest.MonkeyPatch) -> Calls:
    real, calls = neighbours_clash.find, Calls()

    def counted(asks: Any, *more: Any) -> Any:
        some = [*asks]
        calls.meanwhile()
        calls.append(len(some))
        return real(some, *more)

    monkeypatch.setattr(neighbours_clash, "find", counted)
    return calls


def ready(one: Machine) -> dict[str, Any]:
    folder = neighbours.store(one.config.state).parent / "news"
    return {
        name: (folder / name).read_text() for name in neighbours.lying(one.config.state)
    }


@pytest.mark.parametrize("much", [False, True])
def test_while_git_is_asked_all_stays_as_it_lies(
    one: Machine,
    both: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    found: Calls,
    much: bool,
) -> None:
    a, b = both
    now = time.time()
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0 if much else 1.0)
    change(one, b, 9, "20")
    change(one, a, 5 if much else 9, "30")
    one.look(now + 3)
    lies = ready(one)
    assert len(lies) == 2
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0)
    meanwhile = list[dict[str, Any]]()
    found.meanwhile = lambda: meanwhile.append(ready(one))
    for at in both:
        one.edits(at, "found += row", f"found += {len(at.name)} * row", when=now + 90)
    one.look(now + 95)
    assert meanwhile == [lies]
    told = one.told("alpha")
    assert "would clash in" in told and MERGES not in told
    assert told.count("Same place") == 1


def test_what_was_read_while_git_is_asked_is_not_told_again(
    one: Machine,
    both: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    found: Calls,
) -> None:
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0)
    a, b = both
    now = time.time()
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.look(now + 3)
    read = list[str]()
    found.meanwhile = lambda: read.append(one.told("alpha"))
    for at in both:
        one.edits(at, "found += row", f"found += {len(at.name)} * row", when=now + 90)
    one.look(now + 95)
    assert MERGES in read[0] and "long.py" in read[0]
    told = one.told("alpha")
    assert "would clash in total in app.py (project)." in told and "long" not in told


def test_what_was_read_stays_read_while_something_else_lies_ready(
    one: Machine, both: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0)
    a, b = both
    [c] = much_else(one, "gamma")
    now = time.time()
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.look(now + 3)
    assert '"The work of beta"' in one.told("alpha")
    # Git has not answered yet for these two, and meanwhile alpha has something to settle with a third one.
    for at in both:
        one.edits(at, "found += row", f"found += {len(at.name)} * row", when=now + 90)
    for at in (a, c):
        file = at / f"alembic/versions/0007_{at.name}.py"
        file.parent.mkdir(parents=True)
        file.write_text(f"revision = '{at.name}'\n")
        one.ask(at)
    with monkeypatch.context() as patch:
        patch.setattr(neighbours_clash, "settle", nobody_asks)
        one.look(now + 95)
    assert len(ready(one)) >= 2
    one.look(now + 160)
    told = one.told("alpha")
    assert "migration 0007" in told and "would clash in total in app.py" in told
    assert "long" not in told


def test_each_place_is_asked_for_once_a_minute_and_nothing_is_missed(
    one: Machine, both: tuple[Path, Path], found: Calls
) -> None:
    a, b = both
    now = time.time()
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.look(now + 3)
    assert len(found) == 1
    for n in range(5):
        change(one, a, 5, f"3{n}", 5 + 2 * n)
        one.look(now + 8 + 2 * n)
    # The last edit of all is the one that makes them clash.
    change(one, a, 9, "31", 20)
    one.look(now + 23)
    assert len(found) == 1 and not one.told("alpha")
    one.look(now + 85)
    assert len(found) == 2 and WOULD in one.told("alpha")
    one.look(now + 200)
    assert len(found) == 2


def test_what_is_only_listed_is_never_settled_by_an_old_talk(
    one: Machine, both: tuple[Path, Path]
) -> None:
    """They talked about something else. Half an hour later Git still says that it would merge the function."""
    a, b = both
    now = time.time()
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.wrote("alpha", one, "beta", when=now + 1)
    one.wrote("beta", one, "alpha", when=now + 1)
    for later in (3, 100, 1900, 2000):
        one.look(now + later)
        assert not one.told("alpha") and not one.told("beta"), later
        assert lines(one, "alpha") == {"apart"}, later
    change(one, a, 9, "31", 2100)
    one.look(now + 2105)
    assert WOULD in one.told("alpha") and WOULD in one.told("beta")


def test_once_they_have_talked_nothing_is_said_of_their_lines(
    one: Machine,
    both: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    found: Calls,
) -> None:
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0)
    a, b = both
    now = time.time()
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.look(now + 3)
    assert MERGES in one.told("alpha")
    one.wrote("alpha", one, "beta", when=now + 4)
    one.wrote("beta", one, "alpha", when=now + 4)
    one.look(now + 70)
    change(one, a, 9, "31", 200)
    one.look(now + 205)
    shown = "\n".join(neighbours.render(one.seen("alpha"), now + 206))
    assert "settled" in shown and "merge" not in shown and "clash" not in shown
    assert len(found) == 1


def test_many_files_that_have_just_changed_are_not_asked_for(
    one: Machine,
    both: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    found: Calls,
) -> None:
    """A check has put other files there for a moment. What lies there then is nobody's work."""
    monkeypatch.setattr(neighbours_look, "AT_ONCE", 2)
    a, b = both
    now = time.time()
    change(one, b, 9, "20")
    one.look(now + 3)
    for n in range(4):
        (b / f"new{n}.py").write_text(LONG)
    change(one, b, 9, "40", 90)
    change(one, a, 9, "30", 90)
    one.look(now + 95)
    assert not found and not one.told("alpha") and not one.told("beta")
    one.look(now + 130)
    assert found and WOULD in one.told("alpha")


def test_also_while_t3_cannot_be_read_git_is_asked(
    one: Machine, both: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Or two would wait for an answer that never comes."""
    a, b = both
    now = time.time()
    change(one, b, 9, "20")
    change(one, a, 9, "30")
    with monkeypatch.context() as patch:
        patch.setattr(neighbours_clash, "settle", nobody_asks)
        one.look(now + 3)
    assert not one.told("alpha")
    seen = threads.look(0)

    def broken(_since: float) -> threads.Look:
        assert seen
        return seen._replace(trouble="no")

    monkeypatch.setattr(threads, "look", broken)
    one.look(now + 90)
    assert WOULD in one.told("alpha")


@pytest.mark.parametrize("much", [False, True])
@pytest.mark.parametrize("clash", [False, True])
def test_a_talk_before_it_began_has_not_settled_it(
    one: Machine,
    both: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    clash: bool,
    much: bool,
) -> None:
    """Then Git is asked on, and once one of them goes on it is said as if they had never talked."""
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0 if much else 1.0)
    a, b = both
    now = time.time()
    one.wrote("alpha", one, "beta", when=now - 30)
    one.wrote("beta", one, "alpha", when=now - 30)
    change(one, b, 9, "20")
    change(one, a, 9, "30")
    one.look(now + 3)
    assert not one.told("alpha")
    if clash:
        change(one, a, 9, "31", 2100)
    else:
        one.edits(a, "a9 = 30", "a9 = 9", "long.py", when=now + 2090)
        change(one, a, 5, "31", 2100)
    one.look(now + 2105)
    told = one.told("alpha")
    if clash:
        assert WOULD in told
    elif much:
        assert MERGES in told
    else:
        assert not told
    one.look(now + 2200)
    assert not one.told("alpha")


def test_a_clash_in_the_moment_in_which_they_talk_is_settled_with_it(
    one: Machine, both: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, found: Calls
) -> None:
    monkeypatch.setattr(neighbours_list, "SMALL", 0.0)
    a, b = both
    now = time.time()
    change(one, b, 9, "20")
    change(one, a, 5, "30")
    one.look(now + 3)
    assert MERGES in one.told("alpha") and MERGES in one.told("beta")
    one.wrote("alpha", one, "beta", when=now + 50)
    one.wrote("beta", one, "alpha", when=now + 50)
    change(one, a, 9, "31", 70)
    one.look(now + 80)
    # What Git says of it is not shown any more either.
    assert lines(one, "alpha") == lines(one, "beta") == {""}
    change(one, a, 9, "32", 3600)
    one.look(now + 3605)
    assert not one.told("alpha") and not one.told("beta")


def test_nobody_from_another_machine_waits_for_git(
    one: Machine,
    another: Callable[[str], Machine],
    both: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is asked by the one process that looks here, so that no answer comes after a later one."""
    two = another("two")
    [c] = much_else(two, "gamma")
    two.edits(c, "found += row", "found += 5 * row")
    two.look()
    a, b = both
    change(one, b, 9, "20")
    change(one, a, 9, "30")
    with monkeypatch.context() as patch:
        patch.setattr(neighbours_clash, "settle", nobody_asks)
        one.look()

    def answered() -> bool:
        with neighbours.writing(one.config.state) as db:
            return "clash" in migration_view.kept(db, "clash")

    # Nobody looks here just now, so the one that answers compares by itself.
    neighbours.handed_over(one.config.state)
    neighbours.leaves(one.config.state)
    with monkeypatch.context() as patch:
        patch.setattr(Machine, "compares", nobody_asks)
        # The other end is a process of its own.
        two.meets(one)
    assert "gamma" in listed(one) and not answered()
    assert not one.told("alpha")
    # Whoever looks here next sees that something is left.
    one.compares()
    assert answered() and WOULD in one.told("alpha")


def test_a_look_for_another_machine_leaves_git_to_the_next(
    one: Machine, both: tuple[Path, Path], found: Calls
) -> None:
    a, b = both
    change(one, b, 9, "20")
    change(one, a, 9, "30")
    neighbours_look.look(one.config)
    # Nobody has looked here for a while, and now another machine asks.
    neighbours.handed_over(one.config.state)
    with neighbours.writing(one.config.state) as db:
        db.execute("UPDATE kept SET at = 0 WHERE name IN ('here', 'counts')")
    neighbours_meet._look_again(one.config)  # pyright: ignore[reportPrivateUsage]
    assert not found and not one.told("alpha")
    one.compares()
    assert found and WOULD in one.told("alpha")


@pytest.mark.parametrize("stays", [True, False])
def test_while_git_is_asked_nobody_else_begins_to_look(
    one: Machine, both: tuple[Path, Path], found: Calls, stays: bool
) -> None:
    """Only the process that stays has said that it is here, and no other one says it for it."""
    a, b = both
    change(one, b, 9, "20")
    change(one, a, 9, "30")
    mark = neighbours.store(one.config.state).parent / "alive"
    mark.unlink(missing_ok=True)
    neighbours.alive(one.config.state)
    if not stays:
        mark.write_text("1")
    late = time.time() - neighbours.ALIVE_S - 1
    os.utime(mark, (late, late))
    begins = list[bool]()
    found.meanwhile = lambda: begins.append(
        neighbours.starts(one.config.state, time.time())
    )
    one.look()
    assert begins == [not stays]


def test_many_files_in_one_repository_hold_up_only_that_one(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two folders, each with two repositories, and one number for two migrations."""
    monkeypatch.setattr(neighbours_look, "AT_ONCE", 2)
    tops = [one.home / f"Documents/{name}" for name in ("left", "right")]
    for repo in ("api", "web"):
        main = one.home / f"main/{repo}"
        main.mkdir(parents=True)
        (main / "long.py").write_text(LONG)
        one.git("init", "-q", "-b", "main", at=main)
        one.git("add", "-A", at=main)
        one.git("commit", "-qm", repo, at=main)
        for top in tops:
            at = str(top / repo)
            one.git("worktree", "add", "-q", "-b", f"{top.name}", at, at=main)
    for name, top in zip(("alpha", "beta"), tops, strict=True):
        one.thread(name, folder=top)
    now = time.time()
    one.look(now)
    left, right = tops
    change(one, left / "api", 9, "20")
    for n in range(4):
        (left / f"web/new{n}.py").write_text(LONG)
    one.ask(left / "web")
    change(one, right / "api", 9, "30")
    one.look(now + 3)
    assert WOULD.replace("project", "api") in one.told("beta")
    # Where the lines are not known yet, this one is told all the same.
    change(one, left / "web", 9, "20", 10)
    change(one, right / "web", 9, "30", 10)
    for top in tops:
        file = top / f"web/alembic/versions/0007_{top.name}.py"
        file.parent.mkdir(parents=True)
        file.write_text(f"revision = '{top.name}'\n")
        os.utime(file, (now + 10, now + 10))
    with monkeypatch.context() as patch:
        patch.setattr(neighbours_clash, "settle", nobody_asks)
        one.look(now + 40)
    told = one.told("beta")
    assert "migration 0007" in told and "long" not in told
