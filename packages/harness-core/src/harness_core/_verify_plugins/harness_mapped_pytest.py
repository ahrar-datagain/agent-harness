"""Standalone pytest hooks. This module runs in the project's interpreter, and what the tests start doesn't get it."""

import json
import os
from typing import Any

_fd = int(os.environ.pop("HARNESS_PROGRESS_FD"))
os.set_inheritable(_fd, False)
_, _, previous = os.environ["PYTHONPATH"].partition(os.pathsep)
if previous:
    os.environ["PYTHONPATH"] = previous
else:
    del os.environ["PYTHONPATH"]

_invocation = os.getcwd()
_root = _invocation


def _send(phase: str, path: str = "") -> None:
    data = json.dumps([phase, path]) + "\n"
    os.write(_fd, data.encode("ascii"))


def pytest_sessionstart(session: Any) -> None:
    global _root, _invocation
    _invocation = str(session.config.invocation_params.dir)
    _root = str(session.config.rootpath)
    _send("collection")


def pytest_collectstart(collector: Any) -> None:
    """Pytest can come to a folder once for each file that was named, before it collects the first module. Each time is a
    step."""
    path = getattr(collector, "path", None)
    if path:
        _send(
            "collect" if path.suffix == ".py" else "scan",
            os.path.relpath(str(path), _invocation),
        )


def _file(nodeid: str) -> str:
    return os.path.relpath(os.path.join(_root, nodeid.partition("::")[0]), _invocation)


def pytest_runtest_logstart(nodeid: str) -> None:
    _send("setup", _file(nodeid))


def pytest_runtest_logreport(report: Any) -> None:
    if report.when == "call" and not report.skipped:
        _send("executed", _file(report.nodeid))
    elif report.when == "setup" and report.passed:
        _send("call", _file(report.nodeid))


def pytest_runtest_logfinish(nodeid: str) -> None:
    _send("teardown", _file(nodeid))


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:
    _send("finished")
