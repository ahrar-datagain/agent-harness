"""A saved result, a process exit, and a complete pass are distinct observations."""

from pathlib import Path
from unittest.mock import patch

import pytest

from harness_cli import main
from harness_cli.project import open_project
from harness_cli.status import recorder
from harness_core import decisions
from harness_core.errors import HarnessError

from .test_check import TWO, approval, command
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout
from .test_project_resolution import configure


@pytest.mark.parametrize(
    ("body", "message", "code"),
    [
        (
            """def test_one(): pass
@pytest.mark.xfail
def test_two(): assert False
""",
            "1 failed as expected, not expected at approval. Review the mark.",
            3,
        ),
        (
            "def test_one(): pytest.skip()\ndef test_two(): pytest.skip()\n",
            "All tests were skipped.",
            3,
        ),
        (
            """def test_one(): assert False
@pytest.mark.xfail(strict=False)
def test_two(): pass
""",
            "1 of 2 failed.",
            1,
        ),
    ],
    ids=("unapproved-mark", "all-skipped", "failure-and-xpass"),
)
def test_distinct_holds_and_failure_counts(
    checkout: Repo,
    capsys: pytest.CaptureFixture[str],
    body: str,
    message: str,
    code: int,
) -> None:
    approval(checkout)
    checkout.add("test_demo.py", "import pytest\n" + body)
    checkout.commit()
    capsys.readouterr()
    actual = main(["check"])
    assert main(["status"]) == 0
    text = capsys.readouterr().out
    assert text.count(message) == 2
    if code == 1:
        assert text.count("1 unexpected pass") == 2 and text.count("Exit 1.") == 2
    else:
        assert "Coverage incomplete." in text
    assert actual == code


@pytest.mark.parametrize(
    "kind", ["required", "deleted", "changed-copy", "unsaved", "truncated"]
)
def test_silent_command_success_cannot_advance_a_chain(
    checkout: Repo, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    from contextlib import ExitStack

    approval(checkout)
    capsys.readouterr()
    with ExitStack() as stack:
        if kind == "unsaved":
            stack.enter_context(
                patch(
                    "harness_evidence.receipts.Recorder.finish",
                    side_effect=HarnessError("file_io_error"),
                )
            )
        elif kind == "truncated":
            stack.enter_context(
                patch("harness_evidence.pytest_events.read", side_effect=ValueError())
            )
        else:
            body = {
                "required": "import pytest\ndef test_one(): pass\ndef test_two(): pytest.skip()\n",
                "deleted": "def test_one(): pass\n",
                "changed-copy": "def test_one(): pass\ndef test_two(): open(__file__,'a').write('# change')\n",
            }[kind]
            checkout.add("test_demo.py", body)
            checkout.commit()
        code = main(["check"])
    output = capsys.readouterr().out
    assert "2 of 2 passed" not in output
    assert code == 3


def test_exit_status_contract_in_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check", "--help"]) == 0
    assert "3 if the command succeeded" in capsys.readouterr().out


def test_new_failure_is_not_an_invitation(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    checkout.add("test_new.py", "def test_new(): assert False\n")
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) == 1
    assert main(["status"]) == 0
    text = capsys.readouterr().out
    assert "to add them" not in text and text.count("1 new test failed") == 2
    assert text.count("approved tests") == 2


def test_exception_preview_is_checked_first(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add("test_demo.py", TWO + "def test_three(): pass\n")
    configure(checkout)
    for pairs in (("2=3", "3=1"), ("2=1",) * 4):
        args = [tok for pair in pairs for tok in ("--optional", pair)]
        assert main(["check", "approve", *args]) == 2
        text = capsys.readouterr().out
        assert "Review the selected case" in text and "required." not in text
    assert main(["check", "approve", "--optional", "2=1"]) == 0
    text = capsys.readouterr().out
    assert (
        "1 excluded when its substitute passes." in text
        and "No exclusions." not in text
    )


def test_short_settings_leave_the_collection_readable(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EXAMPLE_MODE", "test")
    monkeypatch.setenv("EXAMPLE_SIZE", "1")
    monkeypatch.setenv("EXAMPLE_VALUE", "sensitive-value")
    checkout.add(
        "test_demo.py",
        """import os, pytest
@pytest.mark.parametrize('param', ['ordinary', os.getenv('EXAMPLE_MODE'), os.getenv('EXAMPLE_SIZE'), 'prefix' + os.getenv('EXAMPLE_VALUE')])
def test_one(param): pass
""",
    )
    configure(checkout)
    assert (
        main(
            [
                "check",
                "approve",
                "--env",
                "EXAMPLE_MODE",
                "--env",
                "EXAMPLE_SIZE",
                "--env",
                "EXAMPLE_VALUE",
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert "test_demo.py::test_one[ordinary]" in text
    assert "sensitive-value" not in text and "[test]" not in text and "[1]" not in text


def test_private_untracked_presence_does_not_break_recording(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_evidence import workspace

    approval(checkout)
    private = checkout.root / (".en" + "v")
    private.write_text("synthetic-value")
    capsys.readouterr()
    repo = open_project().repo
    original = getattr(workspace, "_blob")

    def safe(path: Path, algorithm: str, *, exported: bool):
        assert path != private
        return original(path, algorithm, exported=exported)

    with patch.object(workspace, "_blob", side_effect=safe):
        before = workspace.snapshot(repo)
        assert main(["check"]) == 0
        (checkout.root / "test_demo.py").write_text("raise RuntimeError")
        after = workspace.snapshot(repo)
        assert main(["status", "--files"]) == 0
    assert before.dirty and before.working and len(before.working) == 64
    assert after.working != before.working
    out = capsys.readouterr().out
    assert "2 of 2 passed" in out and "Files have changed" in out
    assert private.name not in out and "synthetic-value" not in out


@pytest.mark.parametrize("real", ["bad-mode", "sqlite-readonly", "refused-append"])
def test_readable_permission_survives_write_refusal(
    checkout: Repo, capsys: pytest.CaptureFixture[str], real: str
) -> None:
    import sqlite3
    from contextlib import ExitStack
    from typing import Any

    sent = checkout.home / "called"
    checkout.add("run.py", f"open({str(sent)!r},'a').write('x')\n")
    assert command(checkout, "python run.py") == 0
    p = open_project()
    history = p.store.root / "history"
    capsys.readouterr()
    with ExitStack() as stack:
        if real == "bad-mode":
            history.chmod(0o400)
            stack.callback(history.chmod, 0o600)
            with pytest.raises(HarnessError, match="check_store"):
                recorder(p).permission()
            assert main(["check"]) == 2 and not sent.exists()
            return
        if real == "sqlite-readonly":
            connect = sqlite3.connect

            def readonly(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                db = connect(*args, **kwargs)
                db.execute("PRAGMA query_only=ON")
                return db

            stack.enter_context(patch.object(sqlite3, "connect", side_effect=readonly))
            assert recorder(p).permission()
        else:
            stack.enter_context(
                patch.object(
                    decisions.DecisionStore,
                    "append",
                    side_effect=HarnessError("decision_gap"),
                )
            )
        actual = main(["check"])
    assert sent.is_file() and sent.read_text() == "x"
    assert actual == 3 and "Result not saved." in capsys.readouterr().out


@pytest.mark.parametrize("damage", ["key", "plan"])
def test_reapproval_recovers_from_missing_previous_list(
    checkout: Repo, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    approval(checkout)
    book = recorder(open_project())
    key = book.archives.key_path
    if damage == "key":
        key.unlink()
    else:
        scope = book.store.read_family(book.unit, "test", "scope", book.scope.record_id)
        assert scope.provenance
        book.archives.path(scope.provenance.source_digest).write_bytes(b"damaged")
    capsys.readouterr()
    assert main(["check", "approve"]) == 0
    assert "The earlier test list could not be read." in capsys.readouterr().out
    assert main(["check"]) == 0
    assert "2 of 2 passed" in capsys.readouterr().out


def test_bad_recovery_marker_cannot_remove_a_result_or_block_the_next(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    assert main(["check"]) == 0
    book = recorder(open_project())
    previous = book.latest()
    assert previous and previous.result
    proof = book.archives.path(previous.digest)
    marker = proof.parent / "pending"
    marker.write_bytes(b"bad")
    marker.chmod(0o600)
    capsys.readouterr()
    assert main(["check"]) == 0
    assert "A damaged recovery marker was set aside." in capsys.readouterr().out
    assert proof.is_file() and not marker.exists()
    assert main(["check"]) == 0
    assert "recovery marker" not in capsys.readouterr().out


def test_generated_links_and_a_later_unsupported_head(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(".gitignore", "build/\n")
    approval(
        checkout,
        """from pathlib import Path
def test_one():
    Path('build').mkdir()
    Path('build/link').symlink_to('target')
    Path('extra').symlink_to('other')
""",
    )
    capsys.readouterr()
    assert main(["check"]) == 0
    output = capsys.readouterr().out
    assert "1 of 1 passed." in output and "1 new file" in output
    (checkout.root / "new_link").symlink_to("elsewhere")
    checkout.git("add", "--", "new_link")
    checkout.commit()
    assert main(["check"]) == 2
    assert main(["status"]) == 0
    status = capsys.readouterr().out
    assert "tracks a symbolic link" in status and "Last recorded on" in status
    assert "1 of 1 passed." in status


def test_crlf_checkout_and_archive(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        ".gitattributes", "* text=auto eol=crlf\n.agent-harness/project.toml -text\n"
    )
    checkout.add("test_demo.py", TWO)
    configure(checkout)
    for path in (".gitattributes", "test_demo.py"):
        target = checkout.root / path
        target.unlink()
        checkout.git("checkout-index", "--index", "--", path)
    assert b"\r\n" in (checkout.root / "test_demo.py").read_bytes()
    assert not checkout.git("diff", "--name-only")
    assert main(["check", "approve"]) == 0
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert "2 of 2 passed" in out and "Uncommitted files" not in out
    with (checkout.root / "test_demo.py").open("ab") as stream:
        stream.write(b"# real change\r\n")
    assert main(["check"]) == 0
    assert "Uncommitted files are excluded" in capsys.readouterr().out
