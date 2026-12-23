"""A test run is believed only if every test that was found has exactly one result, whatever pytest itself returned."""

import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from harness_core import results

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
    }
    argv = (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *argv)
    done = subprocess.run(argv, cwd=folder, env=env, capture_output=True, check=False)
    return done.returncode, results.judge(results.read(out.read_text()))


def test_every_kind_of_end_is_counted_once(tmp_path: Path) -> None:
    code, seen = run(tmp_path, test_a=SUITE)
    assert code == 1 and seen["wrong"] == []
    assert [seen[key] for key in ("tests", *results.ENDS)] == [8, 3, 2, 3]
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


def test_two_tests_of_one_name_are_never_taken_for_one() -> None:
    """One of them has passed and the other has said nothing. Only the number found shows it."""
    text = lines(("found", "a"), ("found", "a"), ("passed", "a"), ("over", ""))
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
    text, end = lines(("found", "a"), ("passed", "a")), lines(("over", ""))
    assert results.judge(results.read(text + end))["wrong"] == []
    text += f"{other}\n{end}" if where == "before the end" else f"{end}{other}\n"
    assert results.judge(results.read(text))["wrong"] == [("broke off", "")]


def test_double_and_unknown_results_and_half_a_line() -> None:
    text = lines(("found", "a"), ("passed", "a"), ("failed", "a"), ("passed", "x"))
    assert results.judge(results.read(text + '["over", "'))["wrong"] == [
        ("broke off", ""),
        ("more than one result", "a"),
        ("result of an unknown test", "x"),
    ]
