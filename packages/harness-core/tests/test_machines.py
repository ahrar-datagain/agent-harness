"""Which machine may be used for which checkout, and how the trips there have ended."""

import os
import subprocess
import time
from pathlib import Path

import pytest

from harness_core import machines, paths, trip
from harness_core.errors import HarnessError
from harness_core.run_service import Outcome, Size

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
        (GOOD.replace("big", "any"), "name"),
        (GOOD + 'any = "yes"\n', "any"),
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


@pytest.mark.parametrize(
    ("said", "goes", "asked"),
    [
        # Nobody else is asked while there is room here.
        ({"here": "", "big": ""}, "here", {"here"}),
        ({"here": "in_line", "big": "", "small": ""}, "big", {"here", "big", "small"}),
        # One that does not answer is passed over, and so is one that this checkout may not use.
        ({"here": "cores_taken", "big": None, "small": ""}, "small", {"here", "big", "small"}),
        ({"here": "cores_taken", "big": None, "small": "paused"}, "here", {"here", "big", "small"}),
        # What is not known yet is no reason to stay away from a machine that nobody uses.
        ({"here": "room_not_set", "big": "minute_unknown"}, "big", {"here", "big", "small"}),
    ],
)  # fmt: skip
def test_the_first_with_room_that_takes_work_unasked(
    config: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: dict[str, str | None],
    goes: str,
    asked: set[str],
) -> None:
    code, size, names = tmp_path / "code", Size(2, 1 << 30, 0), list[str]()
    git(tmp_path, "init", "-q", str(code))
    entries = [("big", "any = true"), ("small", "any = true"), ("never", "any = false"), ("silent", "")]  # fmt: skip
    text = "".join(
        f"{GOOD.replace('big', name).replace('alias', name)}{more}\n"
        for name, more in entries
    )
    text += GOOD.replace("big", "other").replace("~/code", "~/elsewhere") + "any = true"
    config.host_toml.write_text(text)

    def look(machine: trip.Machine, of: Size) -> dict[str, str]:
        name = "here" if machine.reach[0] == "sh" else machine.reach[-1]
        names.append(name)
        assert (of, machine.silence) == (size, machines.ANSWER_S)
        if (why := said.get(name, "in_line")) is None:
            raise trip.Gone("silent")
        return {"obstacle": why}

    monkeypatch.setattr(trip, "look", look)
    found, why = machines.first_free(config, code, size)
    assert (found, {*names}, len(names)) == (goes, asked, len(asked))
    assert (found in why) == (said[goes] == "cores_taken")
    if len(asked) > 1:
        assert why["other"] == "machine_not_for_this_checkout"
        assert why.get("big", "").startswith("connection") == (said["big"] is None)


def test_whoever_says_nothing_is_given_up_soon(monkeypatch: pytest.MonkeyPatch) -> None:
    def code() -> bytes:
        return b"x" * (1 << 20)  # More than a line takes that nobody reads.

    monkeypatch.setattr(trip, "_code", code)
    start = time.monotonic()
    silent = trip.Machine(("sh", "-c", "sleep 60"), "python3", "uv", "ours", silence=1)
    with pytest.raises(trip.Gone, match="silent"):
        trip.look(silent)
    assert time.monotonic() - start < 15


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
