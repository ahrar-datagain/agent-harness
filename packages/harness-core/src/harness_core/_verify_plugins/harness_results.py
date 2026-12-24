"""Standalone pytest hooks: with which programs, what was found, and how each test ended and how long it took. Runs in the project's interpreter.

The same command also serves to find the tests and not run them, and to run only those of a list. The list comes in a
file, so it may be long.
"""

import json
import os
import platform
import re
import shutil
import subprocess
from contextlib import suppress
from typing import Any

import pytest

_stream = open(os.environ.pop("HARNESS_RESULTS"), "x", encoding="utf-8")
_only = os.environ.pop("HARNESS_ONLY", "")
_find = os.environ.pop("HARNESS_FIND", "")
# A test that starts pytest again must not report here.
for _name in ("PYTEST_ADDOPTS", "PYTHONPATH"):
    os.environ.pop(_name, None)
_ranks = ("passed", "skipped", "failed")
_worst: dict[str, int] = {}
_took: dict[str, float] = {}


def _write(said: str, *names: str) -> None:
    _stream.writelines(json.dumps([said, name]) + "\n" for name in names)
    _stream.flush()


def _version(name: str) -> str:
    """What a test gets that calls this program by its name. The command may have brought its own."""
    path = shutil.which(name)
    if path is None:
        return "none"
    with suppress(OSError, subprocess.SubprocessError):
        done = subprocess.run(
            [path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=True,
        )
        if said := re.search(rb"\d+(\.\d+)+[\w.+-]*", done.stdout):
            return said[0].decode()
    return "unknown"


def pytest_configure(config: Any) -> None:
    if not _find:
        _write(
            "with",
            f"python {platform.python_version()}",
            *(f"{name} {_version(name)}" for name in ("node", "uv")),
        )
    if _only:
        # In place of the files that the command names. So only the files of these tests are loaded.
        with open(_only, encoding="utf-8") as stream:
            config.args = [f"{config.rootpath}/{name}" for name in json.load(stream)]


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop() -> bool | None:
    return True if _find else None


def pytest_collectreport(report: Any) -> None:
    if report.failed:
        _write("not collected", report.nodeid)


def pytest_collection_finish(session: Any) -> None:
    _write("found", *(item.nodeid for item in session.items))


def pytest_runtest_logreport(report: Any) -> None:
    rank = max(_worst.get(report.nodeid, 0), _ranks.index(report.outcome))
    _worst[report.nodeid] = rank
    _took[report.nodeid] = _took.get(report.nodeid, 0.0) + report.duration
    if report.when == "teardown":
        del _worst[report.nodeid]
        _write(_ranks[rank], report.nodeid)
        # Its set-up and what it cleans away count too. Nobody's verdict depends on it.
        _write("took", f"{_took.pop(report.nodeid):.3f} {report.nodeid}")


def pytest_sessionfinish() -> None:
    _write("over", "")
