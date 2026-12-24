"""Exercise the same partition commands used by CI, including real pytest hooks."""

import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

REVISION = "a" * 40


def command(root: Path, *args: str, ok: bool = True) -> str:
    with subprocess.Popen(
        [sys.executable, "-IB", "-m", "harness_core.pytest_parts", *args],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            output, _ = proc.communicate(timeout=45)
        except BaseException:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    assert (proc.returncode == 0) == ok, output
    return output


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts=--strict-markers\n")
    (tmp_path / "test_batch.py").write_text(
        "import pytest\n"
        "pytestmark = pytest.mark.harness_serial_file\n"
        "def test_first(): pass\n"
        "def test_second(): pass\n"
    )
    (tmp_path / "test_data.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', [1, 2, 3])\n"
        "def test_case(value): assert value > 0\n"
        "def test_absent(): pytest.skip('legitimate skip')\n"
    )
    return tmp_path


def plan(root: Path, *options: str) -> list[str]:
    stamp = ["--revision", REVISION, "--run", "123.1"]
    command(root, "plan", *stamp, "--parts", "2", "--output", "plan.json", *options)
    digest = hashlib.sha256((root / "plan.json").read_bytes()).hexdigest()
    return [*stamp, "--manifest", "plan.json", "--digest", digest]


def run(root: Path, args: list[str], part: int, *, ok: bool = True) -> None:
    report = root / "reports" / f"worker-{part}" / "report.json"
    report.parent.mkdir(parents=True)
    command(
        root, "run-part", *args, "--part", str(part), "--output", str(report), ok=ok
    )


def test_full_run_counts_new_files_and_keeps_marked_file_whole(project: Path) -> None:
    (project / "test_new.py").write_text("def test_new(): pass\n")
    args = plan(project)
    for i in (1, 2):
        run(project, args, i)
    out = command(project, "reconcile", *args, "--reports", "reports")
    assert "7 collected" in out and "7 reported" in out and "1 skipped" in out
    parts = json.loads((project / "plan.json").read_text())["parts"]
    assert sorted(map(len, parts)) == [3, 4]
    group = {
        hashlib.sha256(f"test_batch.py::test_{name}".encode()).hexdigest()
        for name in ("first", "second")
    }
    assert sum(group.issubset(p) for p in parts) == 1


def test_selected_files_and_required_skips(project: Path) -> None:
    (project / "selection.json").write_text(
        json.dumps({"test_data.py": ["imported by service"]})
    )
    args = plan(
        project,
        "--selection",
        "selection.json",
        "--require-pass",
        "test_data.py::test_absent",
    )
    data = json.loads((project / "plan.json").read_text())
    assert sum(map(len, data["parts"])) == 4
    for i, part in enumerate(data["parts"], 1):
        wanted = hashlib.sha256(b"test_data.py::test_absent").hexdigest()
        run(project, args, i, ok=wanted not in part)
    out = command(project, "reconcile", *args, "--reports", "reports", ok=False)
    assert "4 collected" in out and "1 failed" in out


def test_reconcile_requires_exact_assignments_and_complete_reports(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import pytest_parts as parts

    args = plan(project)
    for i in (1, 2):
        run(project, args, i)
    plan_data = json.loads((project / "plan.json").read_text())
    reports = project / "reports"
    command(project, "reconcile", *args, "--reports", str(reports))
    stamp = args.copy()
    stamp[3] = "123.2"
    assert "attempt" in command(
        project, "reconcile", *stamp, "--reports", str(reports), ok=False
    )
    (project / "plan.json").write_bytes((project / "plan.json").read_bytes() + b" ")
    assert "digest" in command(
        project, "reconcile", *args, "--reports", str(reports), ok=False
    )
    first, second = [reports / f"worker-{i}" / "report.json" for i in (1, 2)]
    a, b = (json.loads(f.read_text()) for f in (first, second))
    a_case, b_case = next(iter(a["cases"])), next(iter(b["cases"]))
    for patch in (
        {"ok": False},
        {"digest": "old"},
        {"part": 2},
        {"part": True},
        {"cases": {**a["cases"], a_case: ["setup:passed", "call:passed"]}},
        {
            "cases": {
                **a["cases"],
                "extra": ["setup:passed", "call:passed", "teardown:passed"],
            }
        },
        {
            "cases": {
                **a["cases"],
                a_case: [
                    "setup:passed",
                    "call:passed",
                    "call:passed",
                    "teardown:passed",
                ],
            }
        },
    ):
        first.write_text(json.dumps(a | patch))
        with pytest.raises(ValueError):
            parts.reconcile(reports, args[-1], plan_data)
    first.write_text('{"part":1,"part":1}')
    with pytest.raises(ValueError):
        parts.reconcile(reports, args[-1], plan_data)
    first.write_text('{"part":')
    with pytest.raises(ValueError):
        parts.reconcile(reports, args[-1], plan_data)
    first.unlink()
    with pytest.raises(ValueError):
        parts.reconcile(reports, args[-1], plan_data)
    assert "Missing part 1" in capsys.readouterr().out
    # Equal totals, but a duplicate hides a missing ID.
    left = a["cases"].pop(a_case)
    a["cases"][b_case] = left
    first.write_text(json.dumps(a))
    with pytest.raises(ValueError):
        parts.reconcile(reports, args[-1], plan_data)
    summary = capsys.readouterr().out
    assert (
        "6 collected" in summary
        and "6 reported" in summary
        and "1 missing" in summary
        and "1 duplicates" in summary
    )
    # Even the correct global multiset cannot excuse swapped assignments.
    b["cases"][a_case] = b["cases"].pop(b_case)
    second.write_text(json.dumps(b))
    with pytest.raises(ValueError):
        parts.reconcile(reports, args[-1], plan_data)


@pytest.mark.parametrize(
    "bad",
    [
        "empty",
        "collection-error",
        "deselection",
        "duplicate",
        "no-required",
        "empty-selection",
    ],
)
def test_invalid_collection_never_yields_a_plan(project: Path, bad: str) -> None:
    extra: list[str] = []
    if bad == "empty":
        for path in project.glob("test_*.py"):
            path.unlink()
    if bad == "collection-error":
        (project / "test_broken.py").write_text("raise RuntimeError('broken')\n")
    if bad in ("deselection", "duplicate"):
        change = "items.pop()" if bad == "deselection" else "items.append(items[0])"
        (project / "conftest.py").write_text(
            f"def pytest_collection_modifyitems(items): {change}\n"
        )
    if bad == "no-required":
        extra = ["--require-pass", "test_missing.py::test_missing"]
    if bad == "empty-selection":
        (project / "files.json").write_text("{}")
        extra = ["--selection", "files.json"]
    command(
        project,
        "plan",
        "--revision",
        REVISION,
        "--run",
        "attempt",
        "--parts",
        "4",
        "--output",
        "bad.json",
        *extra,
        ok=False,
    )
    assert not (project / "bad.json").exists()


@pytest.mark.parametrize(
    "change", ["new-test", "setup", "teardown", "browser", "test", "late"]
)
def test_run_part_rejects_drift_and_failed_protocol(project: Path, change: str) -> None:
    if change in ("setup", "teardown", "browser"):
        start = (
            "raise RuntimeError()"
            if change == "setup"
            else "pytest.skip('Playwright unavailable')"
            if change == "browser"
            else "pass"
        )
        (project / "conftest.py").write_text(
            "import pytest\n"
            "@pytest.fixture(autouse=True)\n"
            f"def failure():\n    {start}\n    yield\n    raise RuntimeError()\n"
        )
    if change == "late":
        (project / "conftest.py").write_text(
            "def pytest_sessionfinish(session):\n    if not session.config.option.collectonly: session.exitstatus=1\n"
        )
    if change == "test":
        (project / "test_batch.py").write_text("def test_broken(): assert False\n")
    args = plan(project, "--separate-file", "test_batch.py")
    if change == "new-test":
        (project / "test_added.py").write_text("def test_new(): pass\n")
    run(project, args, 1, ok=False)
    result = json.loads((project / "reports/worker-1/report.json").read_text())
    assert result["ok"] is False


def test_partition_covers_many_ids_and_separates_browser_groups() -> None:
    from harness_core.pytest_parts import assign, split

    for size in (1, 1000, 10592):
        nodes = [f"test_data.py::test_case[{i}]" for i in range(size)]
        files = ["test_one.py", "test_two.py"]
        nodes += [f"{file}::test_{i}" for i in range(3) for file in files]
        assigned = assign(nodes, set(), files, 4)
        assert assign(list(reversed(nodes)), set(), files, 4) == assigned
        named = split(nodes, set(), files, 4)
        assert assigned == [
            [hashlib.sha256(n.encode()).hexdigest() for n in group] for group in named
        ]
        assert sorted(k for group in assigned for k in group) == sorted(
            hashlib.sha256(n.encode()).hexdigest() for n in nodes
        )
        for i, file in enumerate(files):
            assert all(
                hashlib.sha256(n.encode()).hexdigest() in assigned[i]
                for n in nodes
                if n.startswith(file)
            )
    with pytest.raises(ValueError):
        assign(["test.py::one"] * 2, set(), [], 2)


def test_passing_subtests_and_non_browser_skips_count_once(project: Path) -> None:
    (project / "test_playwright_helpers.py").write_text(
        "import pytest\n"
        "def test_simple(subtests):\n"
        "    for x in range(2):\n"
        "        with subtests.test(x=x): assert x >= 0\n"
        "def test_optional(): pytest.skip('offline')\n"
        "def test_later(): pytest.xfail('not implemented')\n"
    )
    args = plan(project, "--separate-file", "test_playwright_helpers.py")
    run(project, args, 1)
    run(project, args, 2)
    result = command(project, "reconcile", *args, "--reports", "reports")
    assert "9 reported" in result and "3 skipped" in result


def test_bad_phase_names_its_case_in_the_worker_log_only(project: Path) -> None:
    (project / "test_batch.py").write_text(
        "import pytest\n"
        "def test_no_runtime(): pytest.skip('Playwright unavailable')\n"
        "def test_nested(subtests):\n"
        "    with subtests.test(): assert False\n"
    )
    args = plan(project, "--separate-file", "test_batch.py")
    output = command(
        project, "run-part", *args, "--part", "1", "--output", "worker.json", ok=False
    )
    assert (
        "test_batch.py::test_no_runtime" in output
        and "call:browser-unavailable" in output
    )
    assert "test_batch.py::test_nested" in output and "subtest:failed" in output
    assert "test_no_runtime" not in (project / "worker.json").read_text()


def test_a_module_skip_names_the_missing_inventory(project: Path) -> None:
    (project / "test_lost.py").write_text(
        "import pytest\npytest.skip('requires a missing fixture', allow_module_level=True)\n"
    )
    output = command(
        project,
        "plan",
        "--revision",
        REVISION,
        "--run",
        "1",
        "--parts",
        "2",
        "--output",
        "bad.json",
        ok=False,
    )
    assert "test_lost.py" in output and "collection skipped" in output.lower()
    assert not (project / "bad.json").exists()
