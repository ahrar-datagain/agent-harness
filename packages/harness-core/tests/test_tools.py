"""Where this machine has a program that a run asks for, with an invented one. A wrong answer would be a wrong proof."""

import os
from pathlib import Path

import pytest

from harness_core import host, paths, tools
from harness_core.errors import HarnessError


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for key in tuple(os.environ):
        if key.startswith("XDG_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    found = paths.resolve()
    found.host_toml.parent.mkdir(parents=True)
    return found


def program(at: Path, says: str = "v7.10.2", more: str = "") -> Path:
    at.parent.mkdir(parents=True, exist_ok=True)
    at.write_text(f"#!/bin/sh\n{more}\necho '{says}'\n")
    at.chmod(0o755)
    return at


def says(config: paths.HarnessPaths, name: str = "loom-7") -> str:
    with pytest.raises(HarnessError) as error:
        tools.find(config, name)
    assert error.value.detail["tool"] == name
    return error.value.code


def test_the_line_says_where_it_is(config: paths.HarnessPaths, tmp_path: Path) -> None:
    at = program(tmp_path / "opt/loom-7/loom")
    for place in (str(at), "~/opt/loom-7/loom"):
        config.host_toml.write_text(f'[tools]\nloom-7 = "{place}"\n')
        assert tools.find(config, "loom-7") == tools.Tool(at, "7.10.2")


def test_what_is_missing_is_said_and_on_which_machine(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: "mill")
    # Nobody has to have a [tools]. Only who asks for a tool hears of it.
    assert host.settings(config) == {} and says(config) == "tool_unknown"
    # The one on the path is not taken instead.
    monkeypatch.setenv("PATH", str(program(tmp_path / "on-path/loom").parent))
    config.host_toml.write_text('[tools]\nloom-8 = "/opt/loom"\n')
    assert says(config) == "tool_unknown"
    with pytest.raises(HarnessError) as error:
        tools.find(config, "loom-7")
    assert tools.why(error.value) == "on mill: [tools] in host.toml has no line loom-7"
    assert tools.why(HarnessError("room_not_set")) == ""


def test_a_line_that_leads_to_something_else_is_none(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good, closed = program(tmp_path / "a/loom"), program(tmp_path / "b/loom")
    closed.chmod(0o644)
    (tmp_path / "c").mkdir()
    (tmp_path / "c/loom").symlink_to(tmp_path / "gone")
    (tmp_path / "d/loom").mkdir(parents=True)
    other = program(tmp_path / "e/loom-7")
    # A place that depends on the folder or the path of whoever asks is none, though a program is there.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(good.parent))
    for place in (closed, "~/c/loom", "~/d/loom", "~/gone/loom", other, "loom", "a/loom", "", "/"):  # fmt: skip
        config.host_toml.write_text(f'[tools]\nloom-7 = "{place}"\n')
        assert says(config) == "tool_missing", place
    for text, code in (("[tools]\nloom-7 = 7", "tool_unknown"), ("tools = 7", "tool_settings_invalid")):  # fmt: skip
        config.host_toml.write_text(text)
        assert says(config) == code


@pytest.mark.parametrize(
    ("answer", "version"),
    [
        ("v7.10.2", "7.10.2"),
        ("loom 7.1 (a build of 2026)", "7.1"),
        ("7.0.0-rc.1", "7.0.0-rc.1"),
        # Another first number, one that only begins like it, or none at all.
        ("v8.0.0", ""),
        ("v70.1.0", ""),
        ("v0.7.0", ""),
        ("7", ""),
        ("loom", ""),
    ],
)
def test_the_version_has_to_be_the_one_in_the_name(
    config: paths.HarnessPaths, tmp_path: Path, answer: str, version: str
) -> None:
    at = program(tmp_path / "loom", answer)
    config.host_toml.write_text(f'[tools]\nloom-7 = "{at}"\n')
    if version:
        assert tools.find(config, "loom-7").version == version
    else:
        assert says(config) == "tool_wrong_version"


def test_a_program_that_fails_when_asked_has_no_version(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    at = program(tmp_path / "loom", more="echo 7.1.1; exit 3")
    config.host_toml.write_text(f'[tools]\nloom-7 = "{at}"\n')
    with pytest.raises(HarnessError) as error:
        tools.find(config, "loom-7")
    assert "says that it is version none" in tools.why(error.value)


def test_what_lies_beside_a_program_is_found_and_no_tool_hides_another(
    tmp_path: Path,
) -> None:
    loom = tools.Tool(program(tmp_path / "loom-7/bin/loom"), "7.1.0")
    dye = tools.Tool(program(tmp_path / "dye-2/dye"), "2.0.1")
    assert tools.first([], "/usr/bin:/bin") == "/usr/bin:/bin"
    found = tools.first([loom, dye], "/usr/bin")
    assert found == f"{tmp_path}/loom-7/bin:{tmp_path}/dye-2:/usr/bin"
    program(tmp_path / "loom-7/bin/dye")
    assert tools.first([dye, loom], "/usr/bin").startswith(f"{tmp_path}/dye-2:")
    with pytest.raises(HarnessError, match="tool_hidden") as error:
        tools.first([loom, dye], "/usr/bin")
    assert "the folder of another tool has a dye too" in tools.why(error.value)


def test_only_a_whole_version_fits_a_name() -> None:
    """The same as is read from the program itself, whoever says it."""
    for version in ("7.1.0", "7.0", "7.0.0-rc.1", "7.2.0+local"):
        assert tools.fits("loom-7", version), version
    for version in ("", "7", "7.", "7.bad!", "7.1.0\n", "7.1 or so", "8.1.0", "70.1.0", "7.1.0\u00e9"):  # fmt: skip
        assert not tools.fits("loom-7", version), version


def test_a_name_is_a_program_and_the_first_number_of_its_version() -> None:
    for name in ("node-22", "loom-7", "c-lang-19", "g++-14"):
        assert tools.NAME.fullmatch(name), name
    for name in ("node", "node-", "-22", "node-22.1", "Node-22", "node_22", "a/b-1", "node-22\n", ""):  # fmt: skip
        assert not tools.NAME.fullmatch(name), name
