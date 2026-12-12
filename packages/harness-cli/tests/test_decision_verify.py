"""Call the read-only handler directly until the store switch."""

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from harness_core import decisions as d
from harness_core.decisions.sqlite_store import SQLiteStore

from .test_decision_read import Invocation, digest
from .test_decision_read import call as call


@pytest.fixture
def history(request: pytest.FixtureRequest) -> Invocation:
    with patch.object(d, "DecisionStore", SQLiteStore):
        return request.getfixturevalue("call")


def test_verify_handler(
    history: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_cli import decision_verify

    args = [
        "verify",
        "--state-dir",
        str(history.state),
        "--tenant",
        digest("tenant"),
        "--project",
        digest("acme"),
        "--denylist",
        str(history.denylist),
    ]
    assert decision_verify.run(args) == 0
    assert json.loads(capsys.readouterr().out)["examined"] == 1
    (dbpath,) = history.state.glob("decisions/*/history")
    with closing(sqlite3.connect(dbpath, autocommit=True)) as db:
        db.execute("UPDATE ev SET body=?", (b"example-private-payload",))
    assert decision_verify.run(args) == 3
    output = capsys.readouterr()
    assert (
        "example-private" not in output.out + output.err
        and str(history.state) not in output.out
    )
    (problem,) = json.loads(output.out)["problems"]
    assert problem["reason"] == "decision_payload" and problem["next_step"]
    assert problem["position"] == 1 and problem["dependents"] == 0 and problem["build"]
    history.denylist.write_text("decision_payload\n")
    assert decision_verify.run(args) == 1
    assert not capsys.readouterr().out
