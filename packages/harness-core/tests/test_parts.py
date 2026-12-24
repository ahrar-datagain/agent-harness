"""A set of tests in parts is believed as one run would be. The place in the room is a stand-in here."""

import json
import math
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any, get_args

import pytest

from harness_core import parts, results
from harness_core.errors import HarnessError
from harness_core.run_service import ENDINGS, Ending, Outcome, Stop, nothing

PLUGINS = Path(parts.__file__).parent / "_verify_plugins"
ODD = ["a::b", "two words", "[", "é", "x/y.py::z", "-k", "@file"]
SMALL = """
import os, pathlib, pytest
@pytest.fixture(scope="module")
def shared():
    with open(os.environ["COUNT"], "a") as stream: stream.write(__name__ + "\\n")
def test_b(shared, tmp_path):
    home = pathlib.Path.home()
    assert not list(home.iterdir()) and str(tmp_path).startswith(os.environ["TMPDIR"])
    (home / "kept").mkdir(mode=0o500)
def test_a(shared): pass
"""


class Stage:
    """A checkout with tests, and a machine that has room as each test says."""

    def __init__(self, base: Path) -> None:
        self.repo, self.own, self.temp = base / "repo", base / "own", base / "temp"
        for folder in (self.repo, self.own, self.temp):
            folder.mkdir()
        self.count = base / "count"
        self.asked: list[str] = []
        self.typed: list[str] = []
        self.instead: dict[str, Outcome] = {}
        self.left: dict[str, list[list[str]]] = {}
        self.guard = threading.Lock()
        self.waiting = self.most = 0
        self.slow = 0.0
        self.shown = parts.Gathered()
        self.seconds: dict[str, float] = {}

    def write(self, **files: str) -> None:
        for name, text in files.items():
            (self.repo / f"test_{name}.py").write_text(text)

    def place(
        self,
        name: str,
        argv: list[str],
        *,
        env: dict[str, str],
        label: str,
        begun: Callable[[], None],
        names: Path | None = None,
        mine: Stop | None = None,
    ) -> Outcome:
        # Only a set that several machines share has them.
        assert names is None and mine is None
        with self.guard:
            self.asked.append(label)
            self.typed += argv
            self.waiting += 1
            self.most = max(self.most, self.waiting)
        time.sleep(self.slow)
        with self.guard:
            self.waiting -= 1
        if label in self.instead:
            return self.instead[label]
        begun()
        look = self.own / "parts" / name / "look"
        if name != parts.FIND:
            look.write_text(json.dumps(self.left.get(name, [])))
        clean = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(PLUGINS),
            "PYTEST_ADDOPTS": "-p harness_results",
            "COUNT": str(self.count),
        }
        done = subprocess.run(argv, cwd=self.repo, env={**clean, **env}, check=False)
        return Outcome(
            "finished",
            done.returncode,
            waited_s=self.slow,
            run=name,
            ended=True,
            looked=look.exists(),
        )

    def go(self, count: int, *more: str) -> tuple[Outcome, dict[str, Any]]:
        def say(row: Mapping[str, Any]) -> None:
            with self.guard:
                self.shown.take(json.loads(json.dumps(row)))

        python = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        back = parts.run(
            [*python, *more],
            count,
            own=self.own,
            temp=self.temp,
            place=self.place,
            say=say,
            seconds={results.timed(name): s for name, s in self.seconds.items()},
        )
        done = back if self.shown.found is None else self.shown.end()
        return replace(done, ran_s=back.ran_s), self.shown.judge()


@pytest.fixture
def stage(tmp_path: Path) -> Stage:
    return Stage(tmp_path)


def test_every_test_has_one_result_and_a_file_its_set_up_once(
    stage: Stage, capfd: pytest.CaptureFixture[str]
) -> None:
    many = f"""
import pytest
@pytest.mark.parametrize("x", {ODD + [*range(11)]!r})
def test_z(x): pass
def test_y(): pytest.skip("no")
"""
    stage.write(a=SMALL, b=SMALL, c=many)
    done, seen = stage.go(3, "test_c.py", "test_b.py", "test_a.py")
    assert (done.outcome, done.exit_code, done.ended) == ("finished", 0, True)
    assert (seen["tests"], seen["passed"], seen["skipped"]) == (23, 22, 1)
    assert (seen["wrong"], seen["rest"], seen["of"]) == ([], [], 3)
    assert [row["part"] for row in seen["parts"]] == [1, 2, 3]
    # A small file is in one part, in its own order. The large one is cut.
    where = {name: n for n, part in enumerate(stage.shown.parts) for name in part}
    for file in ("test_a", "test_b"):
        assert where[f"{file}.py::test_a"] == where[f"{file}.py::test_b"]
        part = stage.shown.parts[where[f"{file}.py::test_a"]]
        assert part.index(f"{file}.py::test_b") < part.index(f"{file}.py::test_a")
    assert len({n for name, n in where.items() if "test_c" in name}) == 3
    assert Counter(stage.count.read_text().split()) == {"test_a": 1, "test_b": 1}
    # No name is typed, and what a passed part prints is nobody's news.
    assert not [word for word in stage.typed if "::" in word]
    assert capfd.readouterr() == ("", "")
    assert not [*stage.temp.iterdir()] and not [*stage.own.glob("parts/*/home")]


def test_a_failure_shows_its_part_and_no_other(
    stage: Stage, capfd: pytest.CaptureFixture[str]
) -> None:
    good = "def test_1(): print('quiet')\ndef test_2(): pass\n"
    stage.write(a=good, b="def test_1(): assert 'loud' == ''\ndef test_2(): pass\n", c=good)  # fmt: skip
    done, seen = stage.go(3)
    assert (done.outcome, done.exit_code) == ("finished", 1)
    assert seen["not_passed"] == ["test_b.py::test_1"] and seen["passed"] == 5
    assert (seen["wrong"], seen["rest"]) == ([], [])
    out = capfd.readouterr().out
    number = 1 + next(n for n, p in enumerate(stage.shown.parts) if "test_b.py::test_1" in p)  # fmt: skip
    assert f"--- part {number} of 3\n" in out and out.count("--- part") == 1
    assert "assert 'loud' == ''" in out and "quiet" not in out
    assert [row["failed"] for row in seen["parts"]].count(1) == 1


def test_a_part_that_breaks_off_says_which_tests_are_open(stage: Stage) -> None:
    """It ends with 0. Only the missing results tell."""
    broken = (
        "import os\ndef test_1(): pass\ndef test_2(): os._exit(0)\ndef test_3(): pass\n"
    )
    stage.write(a="def test_1(): pass\ndef test_2(): pass\ndef test_3(): pass\n", b=broken)  # fmt: skip
    done, seen = stage.go(2)
    assert (done.outcome, done.exit_code) == ("finished", 0)
    assert seen["rest"] == ["test_b.py::test_2", "test_b.py::test_3"]
    assert ("broke off", "part 2") in seen["wrong"] and seen["passed"] == 4
    # All that is needed to run that part again.
    b = [f"test_b.py::test_{n}" for n in (1, 2, 3)]
    assert [row.get("given") for row in seen["parts"]] == [None, b]


@pytest.mark.parametrize(
    ("ends", "said", "started"),
    [
        ({1: "no_room"}, ("no_room", "why"), 1),
        ({3: "no_room"}, ("incomplete", "part_no_room"), 3),
        ({2: "not_started"}, ("incomplete", "part_not_started"), 2),
        ({2: "timed_out"}, ("timed_out", "why"), 4),
        ({2: "timed_out", 4: "lost"}, ("lost", "why"), 4),
        ({1: "out_of_memory", 2: "no_room"}, ("out_of_memory", "why"), 2),
    ],
)
def test_the_whole_is_as_good_as_its_worst_part(
    stage: Stage, ends: dict[int, str], said: tuple[str, str], started: int
) -> None:
    """What cannot start now ends the set. After anything else the others still run, so all failures are seen.

    That nothing has run is only said when it is so of every part.
    """
    stage.write(**{name: "def test_1(): pass\n" for name in "abcd"})
    for n, how in ends.items():
        ran = "" if how in ("no_room", "not_started") else "x"
        stage.instead[f"part {n} of 4"] = Outcome(how, reason="why", run=ran)  # type: ignore[arg-type]
    done, seen = stage.go(4)
    assert (done.outcome, done.reason) == said and done.exit_code is None
    assert done.run == parts.FIND and not done.looked and not done.ended
    assert len(stage.asked) == 1 + started
    assert seen["passed"] == started - len(ends)
    open_ = {stage.shown.parts[n - 1][0] for n in (*ends, *range(started + 1, 5))}
    assert {*seen["rest"]} == open_ and seen["wrong"]


def test_a_failed_test_lends_its_code_to_no_other_end(stage: Stage) -> None:
    """Of a set in which one part was at its limit nobody can say that it ended with 1."""
    stage.write(a="def test_1(): assert 0\n", b="def test_1(): pass\n")
    stage.instead["part 2 of 2"] = Outcome("timed_out", run="x")
    done, seen = stage.go(2)
    assert (done.outcome, done.exit_code, seen["failed"]) == ("timed_out", None, 1)


def test_every_ending_has_its_place_among_the_others() -> None:
    known = {*get_args(Ending.__value__), "not_tried"}
    assert {*parts._FIRST} == known  # pyright: ignore[reportPrivateUsage]


def test_what_any_part_changes_is_known_of_the_whole(stage: Stage) -> None:
    stage.write(**{name: "def test_1(): pass\n" for name in "ab"})
    stage.left = {"1": [["differs", "x"]], "2": [["only in the folder", "y"]]}
    done, seen = stage.go(2)
    assert done.looked and stage.shown.changed == {("differs", "x"), ("only in the folder", "y")}  # fmt: skip
    # New files are allowed. The other part is one to run again.
    assert ["given" in row for row in seen["parts"]] == [True, False]


def test_only_one_part_at_a_time_waits_in_line(stage: Stage) -> None:
    stage.write(**{name: "def test_1(): pass\n" for name in "abcdef"})
    stage.slow, start = 0.1, time.monotonic()
    done, seen = stage.go(6)
    assert (done.exit_code, seen["passed"], stage.most) == (0, 6, 1)
    # The wait before the first one is no part of the time that the set has run.
    assert done.waited_s + done.ran_s < time.monotonic() - start + 0.01


@pytest.mark.parametrize(
    ("text", "more", "code"),
    [
        ("def broken(:\n", (), 1),
        ("def test_1(): pass\n", ("-k", "nothing"), 5),
        ("def test_1(): pass\n", ("test_gone.py",), 4),
    ],
)
def test_nothing_runs_when_not_all_tests_are_found(
    stage: Stage,
    capfd: pytest.CaptureFixture[str],
    text: str,
    more: tuple[str, ...],
    code: int,
) -> None:
    stage.write(a="def test_1(): open('ran', 'w')\n", b=text)
    done, seen = stage.go(2, *more)
    assert (done.outcome, done.reason) == ("incomplete", "not_all_found")
    assert done.exit_code == code
    assert stage.asked == ["finding the tests"] and seen["of"] == 0 and seen["wrong"]
    assert "--- finding the tests\n" in capfd.readouterr().out
    assert not (stage.repo / "ran").exists()
    assert (("not collected", "test_b.py") in seen["wrong"]) == (code == 1)


def test_a_test_whose_name_changes_has_no_result(stage: Stage) -> None:
    changing = """
import os, pytest
@pytest.mark.parametrize("x", [os.getpid()])
def test_1(x): pass
"""
    stage.write(a="def test_1(): pass\n", b=changing)
    done, seen = stage.go(2)
    assert (done.outcome, done.exit_code) == ("finished", 4)
    assert len(seen["rest"]) == 1 and seen["rest"][0].startswith("test_b.py::test_1[")


def lines(*rows: list[str]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


def test_a_part_that_finds_other_tests_is_named() -> None:
    """Each test has one result all the same, so only what the part itself has found tells it."""
    shown = parts.Gathered()
    names = [["found", name] for name in "abc"]
    end = Outcome("finished", 0, ended=True, looked=True).to_dict()
    text = lines(*names, ["over", ""])
    shown.take({"parts": [["a", "b"], ["c"]], "found": text, "outcome": end})
    for number, found in ((1, ["a", "b", "c"]), (2, ["c"])):
        rows = [["with", "python 3.15.2"], *(["found", name] for name in found)]
        rows += [["passed", name] for name in shown.parts[number - 1]]
        text = lines(*rows, ["over", ""])
        shown.take({"part": number, "outcome": end, "rows": text, "changed": []})
    seen = shown.judge()
    assert (seen["passed"], seen["rest"]) == (3, [])
    assert seen["wrong"] == [("found other tests than it was given", "part 1")]
    assert [row.get("given") for row in seen["parts"]] == [["a", "b"], None]


@pytest.mark.parametrize("number", [1, 2])
def test_a_part_that_is_refused_ends_the_set(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, number: int
) -> None:
    stage.write(a="def test_1(): pass\n", b="def test_1(): pass\n")
    real = stage.place

    def place(name: str, argv: list[str], **more: Any) -> Outcome:
        if name == str(number):
            raise HarnessError("room_no_manager")
        return real(name, argv, **more)

    monkeypatch.setattr(stage, "place", place)
    done, seen = stage.go(2)
    assert seen["parts"][number - 1]["reason"] == "room_no_manager"
    # Every part is heard, also the one that nobody has tried after that.
    assert [part["reason"] for part in seen["parts"][number:]] == ["not_tried"] * (2 - number)  # fmt: skip
    # No service was made for it, so nobody has to be warned of one.
    assert done.ended
    assert (done.outcome, done.reason) == {
        1: ("not_started", "room_no_manager"),
        2: ("incomplete", "part_not_started"),
    }[number]


def test_an_error_in_one_part_is_not_kept_quiet(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody has thought of it, so nobody knows what it means for the others."""
    stage.write(a="def test_1(): pass\n", b="def test_1(): pass\n")
    real = stage.place

    def place(name: str, argv: list[str], **more: Any) -> Outcome:
        if name == "2":
            more["begun"]()
            time.sleep(0.5)
            raise RuntimeError("not thought of")
        return real(name, argv, **more)

    monkeypatch.setattr(stage, "place", place)
    with pytest.raises(RuntimeError):
        stage.go(2)


def test_a_large_set_is_cut_once_and_loses_nothing() -> None:
    """As many tests as this repository has, in files of very different size."""
    size = [1 + (n * n) % 97 for n in range(200)] + [500, 440, 330]
    names = [f"t/test_{n}.py::test_{i}" for n, most in enumerate(size) for i in range(most)]  # fmt: skip
    start = time.monotonic()
    cut = parts.cut(names, 48)
    assert time.monotonic() - start < 5
    assert len(cut) == 48 and sorted(n for part in cut for n in part) == sorted(names)
    share, at = len(names) / 48, {name: n for n, name in enumerate(names)}
    homes = Counter(file for part in cut for file in {n.partition("::")[0] for n in part})  # fmt: skip
    for n, most in enumerate(size):
        assert (homes[f"t/test_{n}.py"] == 1) == (most <= share)
    assert all(part == sorted(part, key=at.__getitem__) for part in cut)
    assert max(map(len, cut)) <= 2 * share


def _time(part: list[str], seconds: Mapping[str, float]) -> float:
    return sum(seconds.get(name, 1.0) for name in part)


def test_a_set_is_cut_by_the_time_its_tests_took() -> None:
    """A few slow files among many quick ones. Cut by their number, one part would have most of the time."""
    size = {"slow": (60, 5.0), "one": (3, 40.0), **{f"q{n}": (50, 0.01) for n in range(40)}}  # fmt: skip
    seconds = {f"{file}.py::{n}": s for file, (many, s) in size.items() for n in range(many)}  # fmt: skip
    names, share = [*seconds], sum(seconds.values()) / 10
    cut = parts.cut(names, 10, seconds)
    # The quick ones have a part of their own, in front of all others.
    assert {name[0] for name in cut[0]} == {"q"} and len(cut[0]) == 2000
    took = [_time(part, seconds) for part in cut[1:]]
    assert sorted(n for part in cut for n in part) == sorted(names)
    assert took == sorted(took, reverse=True) and took[0] < share * 1.5 * 1.2
    assert max(_time(part, seconds) for part in parts.cut(names, 10)) > share * 5
    # What is cut is cut into pieces, so few parts load it. Whatever fits into a part stays together.
    homes = Counter(file for part in cut for file in {n.partition("::")[0] for n in part})  # fmt: skip
    assert homes["slow.py"] <= 300 / share + 1.5 and homes["one.py"] == 3
    assert {homes[f"q{n}.py"] for n in range(40)} == {1}


@pytest.mark.parametrize("wrong", [0.0, 1e-9, 1e9, math.nan, math.inf, -1.0])
def test_a_wrong_or_missing_time_loses_no_test(wrong: float) -> None:
    names = [f"{file}.py::{n}" for file in "abc" for n in range(7)]
    mixed = {names[0]: 0.1, names[1]: 10.0, names[2]: wrong, names[8]: wrong}
    alone = {names[3]: wrong, "gone": 5.0}
    for seconds in ({}, dict.fromkeys(names, wrong), alone, mixed):
        for count in (1, 2, 20, 200):
            cut = parts.cut(names, count, seconds)
            assert sorted(n for part in cut for n in part) == names and all(cut)
            assert len(cut) <= count
    assert parts.cut([], 3, {"gone": 5.0}) == []
    three = ["a.py::1", "b.py::1", "c.py::1"]
    cut = parts.cut(three, 2, dict(zip(three, (0.1, 10.0, wrong), strict=True)))
    assert sorted(name for part in cut for name in part) == three


def test_a_new_test_counts_like_the_middle_one() -> None:
    names = [f"{file}.py::1" for file in "abcde"]
    seconds = {"a.py::1": 1.0, "b.py::1": 9.0, "c.py::1": 10.0}
    # Two have no time and count 9. If they were free, they would share a part, and the quick one had one of its own.
    (quick,) = [part for part in parts.cut(names, 4, seconds) if names[0] in part]
    assert len(quick) == 2


def test_quick_and_new_tests_come_first_if_that_makes_no_part_much_longer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Most errors are in one of them. With few parts they would have one alone, and the others all the rest."""
    slow = {f"{file}.py::{n}": 4.0 for file in "abcdef" for n in range(20)}
    quick = {f"{file}.py::q{n}": 0.1 for file in "abcdef" for n in range(200)}
    names, seconds, split = sorted([*slow, *quick, "g.py::new"]), slow | quick, 0
    for count in range(1, 60):
        cut = parts.cut(names, count, seconds)
        with monkeypatch.context() as patch:
            patch.setattr(parts, "_QUICK_S", -1.0)
            before = parts.cut(names, count, seconds)
        assert sorted(name for part in cut for name in part) == names
        longest, most = (
            max(_time(part, seconds) for part in one) for one in (cut, before)
        )
        assert longest <= most * 1.21
        if cut == before:
            continue
        split += 1
        kinds = [{name in slow for name in part} for part in cut]
        first = kinds.count({False})
        assert first and kinds == [{False}] * first + [{True}] * (len(cut) - first)
        assert "g.py::new" in {name for part in cut[:first] for name in part}
        assert count > 2
    assert split > 40
    # Without any time nobody knows which ones are quick.
    assert parts.cut(names, 7) == parts.cut(names, 7, {"gone": 1.0})


def test_the_longest_part_begins_first(stage: Stage) -> None:
    stage.write(**{name: "def test_1(): pass\n" for name in "abc"})
    stage.seconds = {"test_a.py::test_1": 1, "test_b.py::test_1": 9, "test_c.py::test_1": 5}  # fmt: skip
    done, seen = stage.go(3)
    assert (done.exit_code, seen["passed"], seen["wrong"]) == (0, 3, [])
    assert [part[0][5] for part in stage.shown.parts] == ["b", "c", "a"]
    assert {*seen["seconds"]} == {*stage.seconds}


def test_a_full_disk_takes_nothing_from_the_parts_before(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first part has run. So the whole is not one that never began, and it says what is open."""
    stage.write(a="def test_1(): pass\n", b="def test_1(): pass\n")
    write = Path.write_text

    def full(path: Path, *args: Any, **more: Any) -> int:
        if path.name == "names-2":
            wait_until(lambda: 1 in stage.shown.ends)
            raise OSError
        return write(path, *args, **more)

    monkeypatch.setattr(Path, "write_text", full)
    done, seen = stage.go(2)
    assert (done.outcome, done.reason) == ("incomplete", "part_not_started")
    assert done.run and (seen["passed"], len(seen["rest"])) == (1, 1)


def wait_until(check: Callable[[], bool]) -> None:
    until = time.monotonic() + 60
    while not check():
        assert time.monotonic() < until
        time.sleep(0.01)


def test_nothing_runs_while_somebody_of_the_search_may_be_there(stage: Stage) -> None:
    """It runs in the same folder. So it could still change what the parts would run on."""
    stage.write(a="def test_1(): open('ran', 'w')\n")
    real = stage.place

    def place(name: str, argv: list[str], **more: Any) -> Outcome:
        return replace(real(name, argv, **more), ended=False)

    stage.place = place
    done, _ = stage.go(2)
    assert (done.outcome, done.ended) == ("incomplete", False)
    assert stage.asked == ["finding the tests"] and not (stage.repo / "ran").exists()


FOUND = Outcome("finished", 0, run="find", ended=True)
END = Outcome("finished", 0, run="x", ended=True, looked=True)
LIMIT, FULL = Outcome("timed_out", run="x", ended=True), Outcome("no_room", ended=True)
EARLY = Outcome("cancelled", reason="before_the_command", run="x", ended=True)
UNTRIED = nothing("not_started", "not_tried")


@pytest.mark.parametrize(
    ("found", "ends", "said"),
    [
        (FOUND, [END, END], ("finished", 0, "", True, True)),
        (FOUND, [END, replace(END, exit_code=7)], ("finished", 7, "", True, True)),
        (FOUND, [replace(END, ended=False), END], ("finished", 0, "", False, True)),
        (FOUND, [END, replace(END, looked=False)], ("finished", 0, "", True, False)),
        (replace(FOUND, ended=False), [END, END], ("finished", 0, "", False, True)),
        # A code stands only beside an end that can have one.
        (FOUND, [replace(END, exit_code=7), LIMIT], ("timed_out", None, "", True, False)),
        (FOUND, [replace(END, exit_code=7), FULL], ("incomplete", 7, "part_no_room", True, False)),
        # Of one that was not heard nobody knows anything.
        (FOUND, [FULL], ("incomplete", None, "part_missing", False, False)),
        (FOUND, [FULL, UNTRIED], ("no_room", None, "", True, False)),
        (FOUND, [END, UNTRIED], ("incomplete", None, "part_not_started", True, False)),
        (FOUND, [END], ("incomplete", None, "part_missing", False, False)),
        (FOUND, [LIMIT], ("timed_out", None, "", False, False)),
        (FOUND, [], ("incomplete", None, "part_missing", False, False)),
        # It has not begun only if no part has.
        (FOUND, [END, EARLY], ("cancelled", None, "part_cancelled", True, False)),
        (FOUND, [EARLY, UNTRIED], ("cancelled", None, "before_the_command", True, False)),
        (FOUND, [EARLY], ("cancelled", None, "part_cancelled", False, False)),
        # Its start was sent off, and nobody has seen it.
        (FOUND, [replace(EARLY, ended=False), UNTRIED], ("cancelled", None, "before_the_command", False, False)),
    ],
)  # fmt: skip
def test_what_the_whole_is(
    found: Outcome, ends: list[Outcome], said: tuple[Any, ...]
) -> None:
    planned = [["a"], ["b"]]
    done = parts.Gathered(found, planned, ends=dict(enumerate(ends, 1))).end()
    assert (done.outcome, done.exit_code, done.reason, done.ended, done.looked) == said
    assert done.run == "find"


def every_end() -> Iterator[Outcome]:
    """Each that the table allows, with each reason that has a meaning, also where our own program never says it."""
    for how, (code, looked) in ENDINGS.items():
        codes = {True: (0, 7), False: (None,), None: (None, 0)}[code]
        looks = (True, False) if looked is None else (looked,)
        reasons = ("", "not_tried", "before_the_command")
        for row in product(codes, reasons, looks, (True, False)):
            yield Outcome(how, row[0], row[1], run="x", looked=row[2], ended=row[3])  # type: ignore[arg-type]


def test_no_set_is_better_than_what_was_heard_of_it() -> None:
    """Every pair of ends, and every end beside a part that nobody has heard of."""
    ends = [*every_end()]
    for heard in (*product(ends, repeat=2), *((end,) for end in ends)):
        shown = parts.Gathered(FOUND, [["a"], ["b"]], ends=dict(enumerate(heard, 1)))
        whole, both = shown.end(), len(heard) == 2

        def all_are(what: Callable[[Outcome], bool], heard: Any = heard) -> bool:
            return both and all(map(what, heard))

        assert whole.outcome != "finished" or all_are(lambda x: x.outcome == "finished")
        assert whole.exit_code != 0 or not any(end.exit_code for end in heard)
        assert not whole.never_began or all_are(lambda x: x.never_began)
        assert not whole.ended or all_are(lambda x: x.ended)
        assert not whole.looked or all_are(lambda x: x.looked)
        full = {("not_started", "not_tried"), *(("no_room", end.reason) for end in heard)}  # fmt: skip
        assert whole.outcome != "no_room" or all_are(lambda x: (x.outcome, x.reason) in full)  # fmt: skip


def test_without_a_plan_the_search_is_the_whole() -> None:
    limit = Outcome("timed_out", run="find")
    assert parts.Gathered(limit).end() == limit
    none = replace(FOUND, outcome="incomplete", reason="not_all_found")
    assert parts.Gathered(FOUND).end() == none
