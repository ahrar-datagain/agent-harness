"""Repeat real plugin and coverage checks from an offline source export."""

import argparse
import json
import shutil
import tempfile
from pathlib import Path

from observer_matrix import child

from harness_evidence.run import run_suite


def install(base: Path, version: str, *packages: str) -> Path:
    env = base / version
    program = env / "bin/python"
    child(base, "uv", "--offline", "venv", "--python", version, str(env))
    child(
        base,
        "uv",
        "--offline",
        "pip",
        "install",
        "--python",
        str(program),
        "pytest==9.2.0",
        "pytest-asyncio",
        *packages,
    )
    return program


def check(base: Path, version: str, program: Path, *, workers: bool) -> None:
    root = base / ("project-" + version)
    root.mkdir()
    (root / "target.py").write_text("def add(x):\n    if x: return x+1\n    return 0\n")
    (root / "test_demo.py").write_text("""import asyncio
import pytest
import target

@pytest.mark.asyncio
async def test_async():
    await asyncio.sleep(0)
    assert target.add(3)==4
""")
    (root / "conftest.py").write_text("""class Reporter:
    def pytest_runtest_logreport(self, report): pass
def pytest_configure(config):
    config.pluginmanager.register(Reporter(), 'example-reporter')
""")
    argv = (
        str(program),
        "-m",
        "pytest",
        "-q",
        "-p",
        "pytest_asyncio.plugin",
        "-p",
        "pytest_cov.plugin",
        "--cov=target",
        "--cov-report=json:summary.json",
    )
    summary = root / "summary.json"

    def lines() -> tuple[list[int], list[int]]:
        data = json.loads(summary.read_bytes())["files"]["target.py"]
        summary.unlink()
        return data["executed_lines"], data["missing_lines"]

    child(root, *argv)
    ordinary = lines()
    assert ordinary == ([1, 2], [3])
    print("plain", version, "async and coverage", ordinary, flush=True)
    selected = ""
    for collect in (True, False):
        seen = run_suite(argv, root, timeout=25, collect=collect)
        assert not seen.gap and seen.report and seen.code == 0
        if collect:
            assert len(seen.report.selected) == 1
            selected = seen.report.controls
            assert {"pytest-cov", "pytest-asyncio"} <= set(seen.report.plugins)
        else:
            assert lines() == ordinary and len(seen.report.attempts) == 1
            assert selected == seen.report.controls
            assert seen.report.attempts[0].outcome == "passed"
            attempt = seen.report.attempts[0]
            if version == "3.11":
                assert seen.report.kinds == ("legacy-python",) and not attempt.active
            else:
                assert (
                    seen.report.kinds == ("python",)
                    and attempt.active
                    and attempt.starts == attempt.returns == 1
                )
            print("recorded", version, "same coverage and async pass", flush=True)
    if version == "3.12":
        (
            root / "test_property.py"
        ).write_text("""from hypothesis import given,settings,strategies
seen=[]
@given(strategies.integers())
@settings(max_examples=6,database=None)
def test_property(i):
    seen.append(i)
    assert isinstance(i,int)
def test_multiple():
    assert len(seen)==6
""")
        properties = run_suite(
            (str(program), "-m", "pytest", "-q", "test_property.py"), root, timeout=25
        )
        assert not properties.gap and properties.code == 0 and properties.report
        assert properties.report.kinds == ("property", "python")
        print(
            "property test 6 examples reported separately from observed function",
            flush=True,
        )
    if workers:
        for flags in (("-n", "0"), ("-n0",)):
            single = run_suite(
                (*argv, "-p", "xdist.plugin", *flags), root, timeout=25, collect=True
            )
            assert single.code == 0 and single.report and not single.gap
        split = run_suite(
            (*argv, "-p", "xdist.plugin", "-n", "2"), root, timeout=25, collect=True
        )
        assert split.gap == "check_workers"


def exercise(base: Path, workers: bool) -> None:
    extra = ("pytest-xdist",) if workers else ()
    donor = install(base, "3.12", "pytest-cov", "hypothesis", *extra)
    older = install(base, "3.11", *extra)
    source = donor.parents[1] / "lib/python3.12/site-packages"
    target = older.parents[1] / "lib/python3.11/site-packages"
    # The offline cache has only the cp312 accelerator. Exercise coverage's
    # supported Python implementation on 3.11, with the same plugin version.
    for pattern in (
        "coverage",
        "coverage-*.dist-info",
        "pytest_cov",
        "pytest_cov-*.dist-info",
    ):
        (folder,) = source.glob(pattern)
        shutil.copytree(
            folder,
            target / folder.name,
            ignore=shutil.ignore_patterns("*.so", "__pycache__"),
        )
    for version, program in (("3.11", older), ("3.12", donor)):
        check(base, version, program, workers=workers)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", action="store_true")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as work:
        exercise(Path(work), options.workers)
