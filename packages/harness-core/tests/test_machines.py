"""Which machine may be used for which checkout, and how the trips there have ended."""

import os
import subprocess
from pathlib import Path

import pytest

from harness_core import machines, paths
from harness_core.errors import HarnessError
from harness_core.run_service import Outcome

GOOD = """
[machines.big]
ssh = "alias"
folder = "trips"
python = "python3"
uv = "uv"
checkouts = ["~/code"]
"""


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for key in tuple(os.environ):
        if key.startswith("XDG_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    found = paths.resolve()
    found.host_toml.parent.mkdir(parents=True)
    found.host_toml.write_text(GOOD)
    return found


def git(folder: Path, *argv: str) -> None:
    who = ("-c", "user.name=x", "-c", "user.email=x@example.org")
    subprocess.run(["git", "-C", folder, *who, *argv], check=True)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("machines = 3\n", "machines"),
        ("[machines]\nbig = 3\n", "name"),
        (GOOD.replace("big", "'Big One'"), "name"),
        (GOOD.replace("big", "here"), "name"),
        (GOOD + "port = 3\n", "unknown_setting"),
        (GOOD.replace('uv = "uv"\n', ""), "uv"),
        (GOOD.replace('"python3"', "3"), "python"),
        (GOOD.replace('"alias"', '""'), "ssh"),
        (GOOD.replace('["~/code"]', '"~/code"'), "checkouts"),
        (GOOD.replace('["~/code"]', '["code"]'), "checkouts"),
        (GOOD.replace('["~/code"]', '["~/co\\u0000de"]'), "checkouts"),
        (GOOD.replace('"alias"', '"ali\\u0000as"'), "ssh"),
    ],
)
def test_a_wrong_setting_is_refused_by_name(
    config: paths.HarnessPaths, text: str, key: str
) -> None:
    config.host_toml.write_text(text)
    with pytest.raises(HarnessError) as error:
        machines.load(config)
    assert error.value.code == "machine_settings_invalid"
    assert error.value.detail["key"] == key


def test_only_a_listed_checkout_and_its_worktrees_may_go(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    code = tmp_path / "code"
    git(tmp_path, "init", "-q", str(code))
    git(code, "remote", "add", "origin", "https://example.org/code")
    git(code, "commit", "-qm", "x", "--allow-empty")
    git(code, "worktree", "add", "-q", "--detach", str(tmp_path / "tree"))
    git(tmp_path, "clone", "-q", str(code), str(tmp_path / "copy"))
    git(tmp_path / "copy", "remote", "set-url", "origin", "https://example.org/code")
    for folder in ("code", "tree"):
        assert machines.for_checkout(config, "big", tmp_path / folder).reach[-1] == "alias"  # fmt: skip
    with pytest.raises(HarnessError, match="machine_not_for_this_checkout"):
        machines.for_checkout(config, "big", tmp_path / "copy")
    with pytest.raises(HarnessError, match="machine_unknown"):
        machines.for_checkout(config, "small", code)
    config.host_toml.unlink()
    assert machines.load(config) == {}


def test_trips_are_counted_by_how_they_ended(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    assert machines.ends(config) == {}
    for done in (
        Outcome("finished", 0),
        Outcome("lost", reason="connection_closed"),
        Outcome("finished", 1),
    ):
        machines.note(config, tmp_path, done)
    assert machines.ends(config) == {"finished": 2, "lost:connection_closed": 1}
