"""Standalone pytest hooks: what was found, and one line per test as it ends. Runs in the project's interpreter."""

import json
import os
from typing import Any

_stream = open(os.environ.pop("HARNESS_RESULTS"), "x", encoding="utf-8")
# A test that starts pytest again must not report here.
for _name in ("PYTEST_ADDOPTS", "PYTHONPATH"):
    os.environ.pop(_name, None)
_ranks = ("passed", "skipped", "failed")
_worst: dict[str, int] = {}


def _write(said: str, *names: str) -> None:
    _stream.writelines(json.dumps([said, name]) + "\n" for name in names)
    _stream.flush()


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
