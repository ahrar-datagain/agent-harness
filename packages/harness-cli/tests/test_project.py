"""Preview, publication, selection, privacy and rollback through the CLI."""

import re
import sys
import tomllib
from unittest.mock import patch

import pytest

from harness_cli import main
from harness_core import paths, terminal
from harness_core.errors import HarnessError

from .test_leak_cli import Repo
from .test_project_resolution import (
    CONFIG,
    MARKER,
    PROJECT,
    TENANT,
    configure,
    enroll,
    open_project,
)
from .test_project_resolution import checkout as checkout


def suggest(repo: Repo) -> None:
    repo.add("pyproject.toml", "[tool.pytest.ini_options]\n")
    repo.commit()


def test_preview_preserves_the_index_and_repeated_ids(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    suggest(checkout)
    before = checkout.git("write-tree")
    assert main(["project", "propose"]) == 0
    file = checkout.root / MARKER
    out = capsys.readouterr().out
    assert "Suggested from the pytest settings. No tests have run." in out
    assert "Saved for review. Commit the file when agreed. Checks are still off." in out
    assert "Proposed " + MARKER in out
    assert file.read_text() in out
    data = tomllib.loads(file.read_text())
    assert set(data) == {"schema", "tenant", "id", "gates"}
    assert data["gates"] == {"local": ["python -m pytest -q"]}
    assert data["tenant"] != data["id"]
    for field in ("id", "tenant"):
        assert re.fullmatch("[0-9a-f]{64}", data[field])
    with pytest.raises(HarnessError):
        open_project(approve=True)
    file.write_text(file.read_text() + '\n[other]\nvalue = "kept" # review\n')
    original = file.read_bytes()
    assert main(["project", "propose"]) == 0
    assert file.read_bytes() == original
    assert checkout.git("write-tree") == before
    assert not paths.resolve().decisions_dir.exists()


@pytest.mark.parametrize("response", ["decline", "eof", "agent"])
def test_preview_only(
    checkout: Repo, response: str, capsys: pytest.CaptureFixture[str]
) -> None:
    suggest(checkout)
    with (
        patch.object(
            terminal,
            "refusal",
            return_value="Open a terminal." if response == "agent" else None,
        ),
        patch(
            "builtins.input",
            side_effect=EOFError if response == "eof" else None,
            return_value="n",
        ) as answer,
    ):
        main(["project", "propose"])
        if response == "agent":
            answer.assert_not_called()
    assert "Proposed " + MARKER in capsys.readouterr().out
    assert not (checkout.root / MARKER).parent.exists()
    assert not list(checkout.home.iterdir()) or {
        p.name for p in checkout.home.iterdir()
    } == {"empty"}


def test_piped_input_cannot_save(checkout: Repo) -> None:
    suggest(checkout)
    _, out = checkout.call(
        [sys.executable, "-m", "harness_cli", "project", "propose"],
        data=b"y\n",
        ok=None,
    )
    assert "Proposed " + MARKER in out and "normal terminal" in out
    assert not (checkout.root / MARKER).exists()


def test_another_proposal_wins(checkout: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    suggest(checkout)
    target = checkout.root / MARKER

    def race(prompt: str) -> str:
        target.parent.mkdir()
        target.write_text(CONFIG)
        return "y"

    monkeypatch.setattr("builtins.input", race)
    assert main(["project", "propose"]) != 0
    assert target.is_file() and target.read_text() == CONFIG


def test_private_command(checkout: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    checkout.add("run", "not a shared recipe")
    checkout.commit()
    with patch("builtins.input", side_effect=["private", "y"]):
        assert main(["project", "propose", "--tenant", TENANT]) == 0
    out = capsys.readouterr().out
    assert "No single local test command found. Choose one in the setup preview." in out
    marker = checkout.root / MARKER
    assert "not a shared recipe" not in marker.read_text()
    checkout.git("add", "--", MARKER)
    checkout.commit()
    p = enroll()
    assert p.argv == () and p.tenant == TENANT


def test_external_binding_is_local(checkout: Repo) -> None:
    checkout.add("readme", "example")
    checkout.commit()
    source = checkout.home / "approved.toml"
    source.write_text(CONFIG)
    assert main(["project", "propose", "--external", str(source)]) == 0
    assert not (checkout.root / MARKER).exists()
    source.unlink()
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()
    assert enroll().project == PROJECT
    configure(checkout, CONFIG.replace(PROJECT, "f" * 64))
    with pytest.raises(HarnessError, match="project_conflict"):
        open_project()


def test_separate_proposes_but_does_not_enroll(checkout: Repo) -> None:
    suffix = '\n[extra]\nvalue = "keep" # untouched\n'
    marker = configure(checkout, CONFIG + suffix)
    with patch("builtins.input", side_effect=["separate", "y"]):
        with pytest.raises(HarnessError, match="project_declined"):
            open_project(approve=True)
    changed = marker.read_text()
    assert suffix in changed
    assert TENANT not in changed and PROJECT not in changed
    assert checkout.git("diff", "--cached", "--name-only") == ""
    with pytest.raises(HarnessError):
        open_project()


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("where", ["path", "raw", "parsed"])
def test_screens_before_showing_saving_or_using(
    checkout: Repo, strict: bool, where: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = CONFIG
    term = "privateword"
    if where == "raw":
        text += "# " + term + "\n"
    if where == "parsed":
        text += 'other = "private\\u0077ord"\n'
    if where == "path":
        term = "project.toml"
    checkout.names(term)
    marker = configure(checkout, text)
    with patch("harness_core.leak.repository.Repository.strict", return_value=strict):
        assert main(["project", "propose"]) != 0
        captured = capsys.readouterr()
        assert (
            "Private data detected. Nothing published." in captured.out + captured.err
        )
        assert term not in captured.out + captured.err
        with pytest.raises(HarnessError, match="project_private"):
            open_project(approve=True)
    assert marker.read_text() == text


def test_policy_changed_while_reviewing(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    suggest(checkout)

    def change(prompt: str) -> str:
        checkout.names("pytest")
        return "y"

    monkeypatch.setattr("builtins.input", change)
    assert main(["project", "propose"]) != 0
    assert paths.resolve().leak_denylist.is_file()
    assert not (checkout.root / MARKER).exists()


def test_off_rechecks_after_prompt(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = configure(checkout)
    original = enroll()
    with patch("builtins.input", return_value="n"):
        main(["project", "off"])
    assert open_project().generation == original.generation
    with patch("builtins.input", side_effect=EOFError):
        main(["project", "off"])
    assert open_project().generation == original.generation

    def change(prompt: str) -> str:
        with patch("builtins.input", return_value="y"):
            enroll()
        return "y"

    with patch("builtins.input", side_effect=change):
        assert main(["project", "off"]) != 0
    assert open_project().generation != original.generation
    assert main(["project", "off"]) == 0
    assert (
        "Local checks off. Shared project settings unchanged."
        in capsys.readouterr().out
    )
    assert marker.read_text() == CONFIG
    with pytest.raises(HarnessError, match="project_unapproved"):
        open_project()


def test_unknown_option_and_malformed_file_never_echo(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(checkout, "sensitive-input")
    assert main(["project", "propose"]) != 0
    assert main(["project", "off", "sensitive-input"]) == 2
    captured = capsys.readouterr()
    assert "sensitive-input" not in captured.out + captured.err
    assert str(checkout.root) not in captured.out + captured.err
    assert "project" in captured.out + captured.err


@pytest.mark.parametrize("external", [False, True])
def test_proposal_preserves_the_accepted_pair_on_another_line(
    checkout: Repo, external: bool
) -> None:
    suggest(checkout)
    base = checkout.git("rev-parse", "HEAD")
    file = configure(checkout)
    enroll()
    checkout.git("switch", "-q", "--detach", base)
    assert not file.exists()
    if external:
        other = checkout.home / "other.toml"
        other.write_text(CONFIG.replace(PROJECT, "f" * 64))
        assert main(["project", "propose", "--external", str(other)]) != 0
    else:
        assert main(["project", "propose"]) == 0
        data = tomllib.loads(file.read_text())
        assert (data["id"], data["tenant"]) == (PROJECT, TENANT)


@pytest.mark.parametrize(
    "layout",
    [
        "[gates]\nlocal = [] # review\n",
        "gates.local = [ # keep this too\n] # review\n",
        'gates = { "local" = [  ], second = [] } # review\n',
    ],
)
def test_explicit_suite_edit_preserves_the_document(
    checkout: Repo, layout: str, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = CONFIG.partition("[gates]")[0] + "# local = []\n"
    rest = '\n[other]\nlocal = []\nvalue = "kept" # unrelated\n'
    before = prefix + layout + rest
    file = configure(checkout, before)
    original = checkout.git("write-tree")
    switch = ["project", "propose", "--suite", "pytest"]
    with patch("builtins.input", return_value="n"):
        assert main(switch) == 3
    diff = capsys.readouterr().out
    assert "--- " + MARKER in diff and "+++ " + MARKER in diff
    assert '"python -m pytest -q"' in diff
    assert file.read_text() == before
    assert main(switch) == 0
    after = file.read_text()
    assert after.replace('"python -m pytest -q"', "") == before
    assert checkout.git("write-tree") == original
    assert "Saved for review." in capsys.readouterr().out
    with pytest.raises(HarnessError, match="project_uncommitted"):
        open_project(approve=True)
    checkout.git("add", "--", MARKER)
    checkout.commit()
    assert main(switch) == 0
    assert file.read_text() == after
    assert main(["project", "propose", "--suite", "private"]) == 0
    assert file.read_text() == before


def test_switch_after_private_approval(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    suggest(checkout)
    assert main(["project", "propose", "--suite", "private"]) == 0
    checkout.git("add", "--", MARKER)
    checkout.commit()

    def answer(prompt: str) -> str:
        return "python -m pytest -q" if "Private command" in prompt else "y"

    with patch("builtins.input", side_effect=answer):
        assert main(["check", "approve"]) == 0
    assert "harness project propose --suite pytest" in capsys.readouterr().out
    assert main(["project", "propose", "--suite", "pytest"]) == 0
    assert "+local = " in capsys.readouterr().out
    checkout.git("add", "--", MARKER)
    checkout.commit()
    with pytest.raises(HarnessError, match="project_recipe_changed"):
        open_project()


@pytest.mark.parametrize("agent", [True, False])
def test_approval_explains_terminal_refusal(checkout: Repo, agent: bool) -> None:
    configure(checkout)
    if agent:
        checkout.env["CLAUDECODE"] = "never-echo"
    _, out = checkout.call(
        [sys.executable, "-m", "harness_cli", "check", "approve"], ok=2, data=b"y\n"
    )
    assert (
        "This terminal was started by an agent"
        if agent
        else "without pipes or redirection"
    ) in out
    assert "No approval saved." in out and "never-echo" not in out
    assert not paths.resolve().decisions_dir.exists()


def test_unparseable_toml_in_suite_switch_reports_invalid(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_cli import project as cli_project

    before = CONFIG.replace('"python -m pytest -q"', "")
    marker = configure(checkout, before)
    capsys.readouterr()
    with patch.object(cli_project, "PYTEST", 'python" -m pytest -q'):
        assert main(["project", "propose", "--suite", "pytest"]) == 1
    err = capsys.readouterr().err.strip()
    assert (
        err
        == "Project settings are invalid or unsafe. Review the project file and local setup."
    )
    assert marker.read_text() == before


def test_unparseable_toml_in_separate_reports_invalid(checkout: Repo) -> None:
    import secrets

    marker = configure(checkout)
    with (
        patch("builtins.input", side_effect=["separate", "y"]),
        patch.object(secrets, "token_hex", return_value='bad"identifier'),
    ):
        with pytest.raises(HarnessError, match="project_invalid"):
            open_project(approve=True)
    assert marker.read_text() == CONFIG
