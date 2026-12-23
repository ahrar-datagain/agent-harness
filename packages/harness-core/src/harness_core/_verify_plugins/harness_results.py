"""Standalone pytest hooks: what was found, and one line per test as it ends. Runs in the project's interpreter.

The same command also serves to find the tests and not run them, and to run only those of a list. The list comes in a
file, so it may be long.
"""

import json
import os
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


def _write(said: str, *names: str) -> None:
    _stream.writelines(json.dumps([said, name]) + "\n" for name in names)
    _stream.flush()


def pytest_configure(config: Any) -> None:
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
    if report.when == "teardown":
        del _worst[report.nodeid]
        _write(_ranks[rank], report.nodeid)


def pytest_sessionfinish() -> None:
    _write("over", "")
