"""A test run is believed only if every test that was found has exactly one result, whatever pytest itself returned."""

import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from harness_core import results
from harness_core.errors import HarnessError
from harness_core.run_service import ENDINGS, Outcome

PLUGINS = Path(results.__file__).parent / "_verify_plugins"
SUITE = """
import pytest
def test_good(): pass
def test_bad(): assert 0
@pytest.mark.skip
def test_skipped(): pass
@pytest.mark.xfail
def test_known(): assert 0
@pytest.fixture
def broken(): raise OSError
def test_no_setup(broken): pass
@pytest.fixture
def untidy(): yield; raise OSError
def test_no_teardown(untidy): pass
@pytest.mark.parametrize("n", ["a", "b c"])
def test_many(n): pass
"""


def run(
    folder: Path, *argv: str, path: str = os.environ["PATH"], **files: str
) -> tuple[int, dict[str, Any]]:
    for name, text in files.items():
        (folder / f"{name}.py").write_text(text)
    (folder / "pytest.ini").write_text("[pytest]\n")
    out = folder / "results"
    out.unlink(missing_ok=True)
    env = {
        "PATH": path,
        "PYTHONPATH": str(PLUGINS),
        "PYTEST_ADDOPTS": "-p harness_results",
        "HARNESS_RESULTS": str(out),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": str(folder),
    }
    argv = (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *argv)
    done = subprocess.run(argv, cwd=folder, env=env, capture_output=True, check=False)
    return done.returncode, results.judge(results.read(out.read_text()))


def test_every_kind_of_end_is_counted_once(tmp_path: Path) -> None:
    code, seen = run(tmp_path, test_a=SUITE)
    assert code == 1 and seen["wrong"] == []
    assert [seen[key] for key in ("tests", *results.ENDS)] == [8, 3, 2, 3]
    assert len(seen["collected_names"]) == 8
    assert seen["collected_names"] == sorted(seen["collected_names"])
    assert seen["not_passed"] == [
        "test_a.py::test_bad",
        "test_a.py::test_no_setup",
        "test_a.py::test_no_teardown",
    ]
    assert seen["skipped_names"] == ["test_a.py::test_known", "test_a.py::test_skipped"]
    _, again = run(tmp_path, "test_a.py::test_many", "test_a.py")
    assert again["names"] == seen["names"] and again["results"] == seen["results"]
    _, fewer = run(tmp_path, "-k", "many")
    assert fewer["tests"] == 2 and fewer["names"] != seen["names"]


def test_the_time_of_a_test_has_its_set_up_and_what_it_cleans_away(
    tmp_path: Path,
) -> None:
    slow = """
import pytest, time
@pytest.fixture
def around(): time.sleep(0.2); yield; time.sleep(0.2)
def test_1(around): time.sleep(0.2)
def test_2(): pass
def test_3(): time.sleep(0.2); assert 0
def test_4(): pytest.skip("no")
"""
    _, seen = run(tmp_path, test_a=slow)
    # One that failed or was skipped says nothing about the next time.
    assert {*seen["seconds"]} == {"test_a.py::test_1", "test_a.py::test_2"}
    assert 0.6 <= seen["seconds"]["test_a.py::test_1"] < 6 > seen["seconds"]["test_a.py::test_2"]  # fmt: skip


def test_no_time_changes_a_verdict() -> None:
    rows = [[*WITH], ["found", "a b"], ["found", "c"], ["passed", "a b"], ["failed", "c"]]  # fmt: skip
    plain = results.judge([*rows, ["over", ""]])
    assert (plain["wrong"], plain.pop("seconds")) == ([], {})
    for said, kept in (
        ("1.5 a b", {"a b": 1.5}),
        *((f"{one} a b", {}) for one in ("nan", "inf", "-1", "soon", "")),
        *((one, {}) for one in ("1.5 c", "1.5 unknown", "1.5", "")),
    ):
        seen = results.judge([*rows, ["took", said], ["over", ""]])
        assert seen.pop("seconds") == kept and seen == plain, said


def test_the_versions_are_those_that_a_test_finds(tmp_path: Path) -> None:
    own = tmp_path / "bin"
    own.mkdir()
    (own / "node").write_text("#!/bin/sh\necho v22.1.0-rc.1\n")
    (own / "node").chmod(0o755)
    suite = "def test_1(): pass\n"
    _, seen = run(tmp_path, path=str(own), test_a=suite)
    here = [platform.python_version()]
    assert seen["runtimes"] == {"python": here, "node": ["22.1.0-rc.1"], "uv": ["none"]}
    for said in ("echo v22.1.0; exit 1", "echo what", "kill $$"):
        (own / "node").write_text(f"#!/bin/sh\n{said}\n")
        code, seen = run(tmp_path, path=str(own))
        assert (code, seen["wrong"], seen["runtimes"]["node"]) == (0, [], ["unknown"])
    rows = [["with", "node 22.1.0"], ["with", "node 24.0.0"], ["with", "node 22.1.0"]]
    assert results.judge(rows)["runtimes"] == {"node": ["22.1.0", "24.0.0"]}


def test_a_run_that_breaks_off_is_noticed_though_pytest_returns_nought(
    tmp_path: Path,
) -> None:
    suite = (
        "import os\ndef test_1(): pass\ndef test_2(): os._exit(0)\ndef test_3(): pass\n"
    )
    code, seen = run(tmp_path, test_a=suite)
    assert code == 0
    assert seen["wrong"] == [
        ("broke off", ""),
        ("no result", "test_a.py::test_2"),
        ("no result", "test_a.py::test_3"),
    ]


def test_a_file_that_cannot_be_collected_is_noticed(tmp_path: Path) -> None:
    files = {"test_a": "def test_1(): pass\n", "test_b": "import no_such_module\n"}
    code, seen = run(tmp_path, "--continue-on-collection-errors", **files)
    assert code == 1 and seen["passed"] == 1
    assert seen["wrong"] == [("not collected", "test_b.py")]


def test_stopping_early_and_finding_nothing_are_no_success(tmp_path: Path) -> None:
    _, early = run(
        tmp_path, "-x", test_a="def test_1(): assert 0\ndef test_2(): pass\n"
    )
    assert early["wrong"] == [("no result", "test_a.py::test_2")]
    _, none = run(tmp_path, "-k", "nothing")
    assert none["wrong"] == [("no test found", "")]


def test_a_pytest_inside_a_test_does_not_report(tmp_path: Path) -> None:
    inner = "import subprocess, sys\ndef test_1():\n    subprocess.run([sys.executable, '-m', 'pytest', '-q', 'inner.py'], check=True)\n"
    code, seen = run(tmp_path, test_a=inner, inner="def test_inner(): pass\n")
    assert (code, seen["tests"], seen["wrong"]) == (0, 1, [])


def lines(*rows: tuple[str, str]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


WITH = ("with", "python 3.15.3")


def test_two_tests_of_one_name_are_never_taken_for_one() -> None:
    """One of them has passed and the other has said nothing. Only the number found shows it."""
    text = lines(WITH, ("found", "a"), ("found", "a"), ("passed", "a"), ("over", ""))
    assert results.judge(results.read(text))["wrong"] == [("found more than once", "a")]


@pytest.mark.parametrize(
    "other",
    [
        *("7", "[]", '["passed"]', '["a", "b", "c"]', "null", "[", ""),
        *('{"passed": 1, "a": 2}', '["passed", true]', '["gone", "a"]', '["over", ""]'),
        *('"ab"', '[["passed"], "a"]', '[{}, "a"]'),
    ],
)
@pytest.mark.parametrize("where", ["before the end", "after it"])
def test_what_somebody_else_has_written_is_no_proof(other: str, where: str) -> None:
    text, end = lines(WITH, ("found", "a"), ("passed", "a")), lines(("over", ""))
    assert results.judge(results.read(text + end))["wrong"] == []
    text += f"{other}\n{end}" if where == "before the end" else f"{end}{other}\n"
    assert results.judge(results.read(text))["wrong"] == [("broke off", "")]


def test_double_and_unknown_results_and_half_a_line() -> None:
    text = lines(
        WITH, ("found", "a"), ("passed", "a"), ("failed", "a"), ("passed", "x")
    )
    assert results.judge(results.read(text + '["over", "'))["wrong"] == [
        ("broke off", ""),
        ("more than one result", "a"),
        ("result of an unknown test", "x"),
    ]


def test_results_without_a_word_of_their_python_are_not_whole() -> None:
    """It is written before the first test. So a run that has none was not written by this one alone."""
    rest = [["found", "a"], ["passed", "a"], ["over", ""]]
    for before in ([], [["with", "node 24.1.0"]], [["with", "python "]], [["with", "python none"]]):  # fmt: skip
        assert results.judge([*before, *rest])["wrong"] == [("no versions told", "")]
    assert results.judge([[*WITH], *rest])["wrong"] == []


REPORT: dict[str, Any] = {
    "schema": 1,
    "started_at": "2026-12-23T10:00:00+00:00",
    "finished_at": "2026-12-23T10:00:05+00:00",
    **Outcome("finished", 0, ended=True, removed=True, looked=True).to_dict(),
    "proof": "tests",
    "machine": "big",
    "commit": "a" * 40,
    "changed": [],
    "tests": results.judge(
        [["with", "python 3.15.3"], ["with", "node none"]]
        + [["found", "a"], ["found", "b"]]
        + [["passed", "a"], ["skipped", "b"], ["over", ""]]
    ),
}
TESTS = REPORT["tests"]
THREE = results.judge([["found", name] for name in "abc"])


def reads(folder: Path, row: Any) -> str:
    """The reason why this is no report, or nothing."""
    path = folder / "report.json"
    path.write_text(row if type(row) is str else json.dumps(row))
    try:
        assert results.read_report(path) == row
    except HarnessError as error:
        assert error.code == "report_unreadable" and error.detail
        return str(error.detail["reason"])
    return ""


def test_a_whole_report_is_read_however_the_run_ended(tmp_path: Path) -> None:
    times = {key: REPORT[key] for key in ("schema", "started_at", "finished_at")}
    assert reads(tmp_path, REPORT) == ""
    # A bad end is a good report. A later field is let through, and a run here has no commit.
    bad = results.judge([["with", "python 3.15.3"], ["found", "a"], ["failed", "a"], ["over", ""]])  # fmt: skip
    assert reads(tmp_path, REPORT | {"exit_code": 1, "tests": bad}) == ""
    assert reads(tmp_path, REPORT | {"later": [None]}) == ""
    # What a build has made is named and allowed. And without `--tests` a changed file is only named.
    made = ["only in the folder", "built/"]
    assert reads(tmp_path, REPORT | {"changed": [made]}) == ""
    row = REPORT | {"proof": "exit_code", "changed": [made, ["differs", "a.py"]]}
    assert reads(tmp_path, row) == ""
    here = {key: REPORT[key] for key in REPORT if key not in ("machine", "commit")}
    assert reads(tmp_path, here | {"proof": "exit_code", "tests": None}) == ""
    assert reads(tmp_path, times | {"outcome": "refused", "reason": "x"}) == ""
    for ending in set(ENDINGS) - {"finished", "incomplete"}:
        row = REPORT | Outcome("lost").to_dict() | {"outcome": ending, "tests": None}
        assert reads(tmp_path, row) == "", ending


def listed(*names: str) -> dict[str, Any]:
    digest = hashlib.sha256(json.dumps(names).encode()).hexdigest()
    return {"tests": len(names), "names": digest, "collected_names": [*names]}


CONTRADICTIONS: list[dict[str, Any]] = [
    {"started_at": "yesterday"},
    {"started_at": 5},
    {"finished_at": "2026-12-23T10:00:05"},
    {"finished_at": "2026-12-23T10:00:05+05:30"},
    {"outcome": "passed"},
    {"outcome": "refused", "reason": None},
    {"outcome": "lost"},
    {"exit_code": None},
    {"exit_code": False},
    {"exit_code": 256},
    {"ran_s": float("nan")},
    {"ended": 1},
    {"proof": "hope"},
    {"looked": False},
    {"commit": "a" * 12},
    {"commit": None},
    {"machine": ""},
    {"machine": 1},
    {"tests": None},
    {"tests": TESTS | {"wrong": [["broke off", ""]]}},
    {"tests": TESTS | {"tests": 3}},
    {"tests": TESTS | {"tests": 2.0}},
    {"tests": TESTS | {"passed": 0, "skipped": 2, "skipped_names": ["b", "b"]}},
    {"tests": TESTS | {"passed": 2}},
    {"tests": TESTS | {key: THREE[key] for key in ("names", "collected_names")}},
    {"tests": TESTS | {"passed": 0, "failed": 1}},
    {"tests": TESTS | {"skipped": 0, "passed": 2}},
    {"tests": TESTS | {"not_passed": ["a"]}},
    {"tests": TESTS | {"skipped_names": [1]}},
    {"tests": TESTS | {"names": None}},
    {"tests": TESTS | {"names": "a" * 64}},
    {"tests": TESTS | {"collected_names": ["a"]}},
    {"tests": TESTS | {"collected_names": ["a", "c"]}},
    {"tests": TESTS | {"collected_names": ["a", "a", "b"]}},
    # The digest and the number fit these lists. Still, no run writes a name twice, or in another order.
    {"tests": TESTS | listed("a", "a", "b") | {"passed": 2}},
    {"tests": TESTS | listed("b", "a")},
    {"tests": TESTS | {"skipped_names": ["c"]}},
    {"tests": TESTS | {"runtimes": {"python": "3.15.3"}}},
    {"tests": TESTS | {"runtimes": []}},
    {"tests": TESTS | {"runtimes": {}}},
    {"tests": TESTS | {"runtimes": {"node": ["none"]}}},
    {"tests": TESTS | {"runtimes": {"python": []}}},
    {"tests": TESTS | {"runtimes": {"python": [""]}}},
    {"tests": TESTS | {"runtimes": {"python": ["none"]}}},
    {"tests": TESTS | {"runtimes": {"python": ["3.15.3"], "node": [""]}}},
    {"tests": TESTS | {"runtimes": {"python": ["3.15.3"], "node": ["often"]}}},
    {"tests": TESTS | {"runtimes": {"python": ["3.15.3", "3.15.2"]}}},
    {"tests": TESTS | {"runtimes": {"python": ["3.15.3"] * 2}}},
    # The digest of the results follows from the lists. So one that does not is of another run.
    {"tests": TESTS | {"results": "a" * 64}},
    {"tests": TESTS | {"skipped_names": ["a"]}},
    {"tests": TESTS | {"passed": 0, "failed": 1, "not_passed": ["a"]}, "exit_code": 1},
    # It passes for tests, so no file of the commit was changed.
    {"changed": [["differs", "a.py"]]},
    {"changed": [["only in the folder", "b"], ["only in the commit", "a.py"]]},
    {"changed": [["unreadable", "a.py"]]},
    {"changed": [["differs"]]},
    {"changed": {}},
    {"changed": None},
    {"tests": results.judge([["over", ""]]) | {"wrong": []}},
    {"tests": TESTS | {"passed": 0, "failed": 1, "not_passed": ["a"]}},
    # The command has ended. So every tool was there, and every preparation had gone well.
    {"tools": ["loom-7"]},
    {"tools": {"loom-7": None}},
    {"tools": {"loom-7": "17.1.0"}},
    {"tools": {"loom-7": ""}},
    {"tools": {"loom-7": "7"}},
    {"tools": {"loom-7": "7.bad!"}},
    {"tools": {"loom": "7.1.0"}},
    {"prepare": {"argv": ["a"]}},
    {"prepare": [["a"]]},
    {"prepare": [{"argv": ["a"], "exit_code": 0}]},
    {"prepare": [{"argv": "a", "exit_code": 0, "ran_s": 1.0}]},
    {"prepare": [{"argv": ["a"], "exit_code": 1, "ran_s": 1.0}]},
    {"prepare": [{"argv": ["a"], "exit_code": None, "ran_s": 1.0}]},
    {"prepare": [{"argv": ["a"], "exit_code": 0, "ran_s": -1.0}]},
    {"prepare": [{"argv": ["a"], "exit_code": 0, "ran_s": float("nan")}]},
]


@pytest.mark.parametrize("change", CONTRADICTIONS)
def test_a_report_that_contradicts_itself_is_none(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    assert reads(tmp_path, REPORT | change) == "malformed"


def test_a_report_says_what_was_there_and_how_the_preparations_ended(
    tmp_path: Path,
) -> None:
    good, bad = ({"argv": ["a", "b"], "exit_code": code, "ran_s": 1.5} for code in (0, 3))  # fmt: skip
    more = {"tools": {"loom-7": "7.1.0"}, "prepare": [good, good]}
    assert reads(tmp_path, REPORT | more) == ""
    never = Outcome("not_started", reason="prepare_failed", ended=True).to_dict()
    row = REPORT | never | {"proof": "exit_code", "tests": None}
    for ready, says in (([bad], ""), ([good, bad], ""), ([good, bad | {"exit_code": None}], ""), ([bad, good], "malformed")):  # fmt: skip
        assert reads(tmp_path, row | {"prepare": ready}) == says


@pytest.mark.parametrize("schema", [2, True, "1", None])
def test_a_report_of_another_schema_is_none(tmp_path: Path, schema: Any) -> None:
    assert reads(tmp_path, REPORT | {"schema": schema}) == "unknown_schema"


def test_lists_in_another_order_are_no_report(tmp_path: Path) -> None:
    """No run writes them so. Two that did would have two digests for the same results."""
    for end, key in (("skipped", "skipped_names"), ("failed", "not_passed")):
        rows = [["with", "python 3.15.3"], ["found", "a"], ["found", "b"]]
        seen = results.judge([*rows, [end, "a"], [end, "b"], ["over", ""]])
        row = REPORT | {"exit_code": int(end == "failed"), "tests": seen}
        assert reads(tmp_path, row) == ""
        row["tests"] = seen | {key: ["b", "a"]}
        assert reads(tmp_path, row) == "malformed"


def test_neither_commit_nor_machine_is_no_proof_of_tests(tmp_path: Path) -> None:
    for less in ({"commit"}, {"machine"}, {"commit", "machine"}):
        row = {key: value for key, value in REPORT.items() if key not in less}
        assert reads(tmp_path, row) == "malformed", less


def test_a_report_without_one_of_its_fields_is_none(tmp_path: Path) -> None:
    for key in REPORT:
        row = {name: value for name, value in REPORT.items() if name != key}
        want = "unknown_schema" if key == "schema" else "malformed"
        assert reads(tmp_path, row) == want, key
    for key in TESTS.keys() - {"seconds"}:  # Nothing depends on those.
        less = {name: value for name, value in TESTS.items() if name != key}
        assert reads(tmp_path, REPORT | {"tests": less}) == "malformed", key


def test_what_is_no_whole_file_is_no_report(tmp_path: Path) -> None:
    text = json.dumps(REPORT)
    assert {reads(tmp_path, text[:n]) for n in range(1, len(text), 40)} == {"not_json"}
    assert reads(tmp_path, "") == "empty"
    assert reads(tmp_path, "[" * 200_000) == "not_json"
    assert reads(tmp_path, "[1]") == "unknown_schema"
    (tmp_path / "report.json").write_bytes(b"\xff{}")
    (tmp_path / "link").symlink_to("report.json")
    os.mkfifo(tmp_path / "pipe")
    for name, want in (
        ("report.json", "not_json"),
        ("link", "missing"),
        ("pipe", "missing"),
        ("nobody", "missing"),
        (".", "missing"),
    ):
        with pytest.raises(HarnessError) as caught:
            results.read_report(tmp_path / name)
        assert caught.value.detail == {"reason": want}, name
