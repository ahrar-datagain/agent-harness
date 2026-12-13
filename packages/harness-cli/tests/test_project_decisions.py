"""Read-only verification remains available after stopping local checks."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_cli import main
from harness_core import paths, terminal

from .test_decision_read import Invocation, digest
from .test_decision_read import call as call
from .test_leak_cli import Repo
from .test_project_resolution import CONFIG, PROJECT, TENANT, accept, configure, enroll


@pytest.fixture
def bound(
    call: Invocation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    folder = tmp_path / "fixture"
    folder.mkdir()
    repo = Repo(folder)
    monkeypatch.chdir(repo.root)
    monkeypatch.setattr(terminal, "refusal", lambda: None)
    monkeypatch.setattr("builtins.input", accept)
    tenant, project = digest("tenant"), digest("acme")
    configure(repo, CONFIG.replace(TENANT, tenant).replace(PROJECT, project))
    locations = paths.resolve()
    locations.config.mkdir(parents=True, exist_ok=True)
    locations.state.parent.mkdir(parents=True, exist_ok=True)
    call.state.rename(locations.state)
    call.denylist.rename(locations.leak_denylist)
    call.args[1] = str(locations.state)
    call.args[-1] = str(locations.leak_denylist)
    return [
        "--tenant",
        tenant,
        "--project",
        project,
        "--denylist",
        str(locations.leak_denylist),
    ]


@pytest.mark.parametrize("enabled", [True, False])
def test_verify_discovers_kept_history(
    bound: list[str], enabled: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    enroll()
    if not enabled:
        main(["project", "off"])
    capsys.readouterr()
    for selection in ([], bound):
        assert main(["decision", "verify", *selection]) == 0
        assert json.loads(capsys.readouterr().out)["examined"] == 1


def test_before_enrollment_explicit_verify_only(
    bound: list[str], call: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch("builtins.input", side_effect=AssertionError):
        assert main(["decision", "verify", *bound]) == 0
        assert json.loads(capsys.readouterr().out)["examined"] == 1
        assert main(["decision", "verify"]) != 0
        assert not capsys.readouterr().out
        assert call.execute("progress") == 1
        assert not capsys.readouterr().out


@pytest.mark.parametrize("index", [1, 3])
def test_verify_rejects_mismatched_selector(
    bound: list[str], index: int, capsys: pytest.CaptureFixture[str]
) -> None:
    bound[index] = "f" * 64
    assert main(["decision", "verify", *bound]) != 0
    assert not capsys.readouterr().out


def test_scope_and_overrides_must_match(
    bound: list[str], call: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    enroll()
    capsys.readouterr()
    assert call.execute("progress") == 0
    capsys.readouterr()
    other = call.root.parent.parent / "other"
    other.write_text("")
    assert (
        main(
            ["decision", "verify", *bound, "--state-dir", str(other.parent / "foreign")]
        )
        != 0
    )
    assert main(["decision", "verify", *bound[:-1], str(other)]) != 0
    index = call.args.index("--scope") + 1
    call.args[index] = call.args[index].replace(bound[3], "0" * 64)
    assert call.execute("progress") == 1
    assert not capsys.readouterr().out


def test_off_stops_intake_but_permits_inspection(
    bound: list[str], call: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    enroll()
    del call.args[-2:]
    assert call.execute("progress") == 0
    assert main(["project", "off", "checks"]) == 0
    capsys.readouterr()
    assert call.execute("progress") == 1
    assert not capsys.readouterr().out
    assert main(["decision", "verify", *bound]) == 0
    assert json.loads(capsys.readouterr().out)["examined"] == 1


def test_a_draft_cannot_select_an_unrelated_history(
    bound: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    marker = Path(".agent-harness/project.toml")
    marker.write_text(marker.read_text() + "# changed\n")
    assert main(["decision", "verify", *bound]) != 0
    assert not capsys.readouterr().out


def test_matching_explicit_administration_without_a_marker(
    call: Invocation,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert (
        main(
            [
                "decision",
                "verify",
                "--tenant",
                digest("tenant"),
                "--project",
                digest("acme"),
                "--state-dir",
                str(call.state),
                "--denylist",
                str(call.denylist),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["examined"] == 1
    assert call.execute("progress") == 0


def test_explicit_missing_list_cannot_become_builtin_only(
    bound: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    paths.resolve().leak_denylist.unlink()
    assert enroll().builtin_only
    capsys.readouterr()
    assert main(["decision", "verify"]) == 0
    assert json.loads(capsys.readouterr().out)["examined"] == 1
    assert main(["decision", "verify", *bound]) == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize("committed", [True, False])
def test_stopped_verification_follows_the_kept_history(
    bound: list[str],
    call: Invocation,
    committed: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from harness_core.leak.repository import Repository

    local = enroll()
    assert main(["project", "off"]) == 0
    repo = Repository.current()
    marker = repo.root / ".agent-harness/project.toml"
    marker.write_text(marker.read_text().replace(local.project, "b" * 64))
    if committed:
        repo.run("add", "--", ".agent-harness/project.toml")
        repo.run("commit", "-qm", "different project")
    capsys.readouterr()
    for selection in ([], bound):
        assert main(["decision", "verify", *selection]) == 0
        assert json.loads(capsys.readouterr().out)["examined"] == 1
    bound[3] = "b" * 64
    assert main(["decision", "verify", *bound]) == 1
    assert call.execute("progress") == 1
    assert not capsys.readouterr().out
