"""Exercise the public store through the dispatcher and the read-only handler."""

import json
import sqlite3
from contextlib import closing

import pytest

from harness_cli import main

from .test_decision_read import Invocation, digest
from .test_decision_read import call as call


def test_verify_handler(call: Invocation, capsys: pytest.CaptureFixture[str]) -> None:
    from harness_cli import decision_verify

    args = [
        "verify",
        "--state-dir",
        str(call.state),
        "--tenant",
        digest("tenant"),
        "--project",
        digest("acme"),
        "--denylist",
        str(call.denylist),
    ]
    assert main(["decision", *args]) == 0
    assert json.loads(capsys.readouterr().out)["examined"] == 1
    (dbpath,) = call.state.glob("decisions/*/history")
    with closing(sqlite3.connect(dbpath, autocommit=True)) as db:
        db.execute("UPDATE ev SET body=?", (b"example-private-payload",))
    assert main(["decision", *args]) == 3
    output = capsys.readouterr()
    assert (
        "example-private" not in output.out + output.err
        and str(call.state) not in output.out
    )
    (problem,) = json.loads(output.out)["problems"]
    assert problem["reason"] == "decision_payload" and problem["next_step"]
    assert problem["position"] == 1 and problem["dependents"] == 0 and problem["build"]
    call.denylist.write_text("decision_payload\n")
    assert decision_verify.run(args) == 1
    assert not capsys.readouterr().out


def test_verify_requires_identity_and_policy(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["decision", "verify"]) == 2
    assert "decision_usage" in capsys.readouterr().err


def test_verify_explains_the_read_boundary_and_missing_index(
    call: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["decision", "verify", "--help"]) == 0
    assert "missing intermediate" in " ".join(capsys.readouterr().out.split())
    (path,) = call.state.glob("decisions/*/history")
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        db.execute("DROP INDEX pin_changes")
    assert (
        main(
            [
                "decision",
                "verify",
                "--state-dir",
                str(call.state),
                "--tenant",
                digest("tenant"),
                "--project",
                digest("acme"),
                "--denylist",
                str(call.denylist),
            ]
        )
        == 3
    )
    (problem,) = json.loads(capsys.readouterr().out)["problems"]
    assert problem["reason"] == "missing_history_index"
    assert "index is missing" in problem["next_step"]


def test_other_meaning_needs_revalidation(
    call: Invocation,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.decisions import model

    assert main(["decision", "verify", "--help"]) == 0
    assert "revalidation" in capsys.readouterr().out
    monkeypatch.setattr(model, "MEANING", model.MEANING + 1)
    assert (
        main(
            [
                "decision",
                "verify",
                "--state-dir",
                str(call.state),
                "--tenant",
                digest("tenant"),
                "--project",
                digest("acme"),
                "--denylist",
                str(call.denylist),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert not result["problems"]
    assert "revalidation" in result["notice"] and "matching reader" in result["notice"]
