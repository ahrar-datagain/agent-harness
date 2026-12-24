"""host.toml belongs to several modules. A part that nobody knows is a misspelled one."""

import os
import sys
from pathlib import Path

import pytest

from harness_core import host, machines, paths, room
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


def test_every_known_part_may_stand_beside_the_others(
    config: paths.HarnessPaths,
) -> None:
    assert host.settings(config) == {}
    config.host_toml.write_text('[report]\nto = "~/project"\n')
    assert host.settings(config) == {"report": {"to": "~/project"}}
    assert machines.load(config) == {}
    with pytest.raises(HarnessError, match="room_not_set"):
        room.ceiling(config)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("[rooom]\ncores = 1\nmemory_gb = 1\ndisk_gb = 1\n", "unknown_part"),
        ("[machine.big]\nssh = 'x'\n", "unknown_part"),
        ("cores = 1\n", "unknown_part"),
        ("[room\n", "not_readable_as_toml"),
        ("[room]\nname = '\xff'\n", "not_readable_as_toml"),
    ],
)
def test_an_unknown_part_is_refused_by_every_reader(
    config: paths.HarnessPaths, text: str, reason: str
) -> None:
    """A part with a slip in its name would not hold, without a word."""
    config.host_toml.write_bytes(text.encode("latin-1"))
    # Without Linux a room says so before it reads anything.
    rooms = (room.Room,) if sys.platform == "linux" else ()
    for read in (room.ceiling, machines.load, *rooms):
        with pytest.raises(HarnessError) as error:
            read(config)
        assert error.value.code == "host_settings_invalid"
        assert error.value.detail["reason"] == reason


def test_a_folder_in_its_place_is_refused_too(config: paths.HarnessPaths) -> None:
    """A folder can be opened. Only reading it fails, with an error of another kind."""
    config.host_toml.mkdir()
    before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(HarnessError, match="host_settings_invalid"):
        host.settings(config)
    assert len(os.listdir("/proc/self/fd")) == before
