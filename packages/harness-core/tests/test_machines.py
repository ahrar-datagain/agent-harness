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
        (GOOD.replace("big", "all"), "name"),
        (GOOD + 'any = "yes"\n', "any"),
        (GOOD + "shell = true\n", "shell"),
        (GOOD + 'shell = ""\n', "shell"),
        (GOOD + 'shell = "bash\\n-s"\n', "shell"),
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


def test_a_word_that_nobody_here_knows_costs_only_itself(
    config: paths.HarnessPaths,
) -> None:
    """A newer harness has it. All machines have the same table, and this one still knows all the others."""
    helper = GOOD.replace("machines.big", "helpers.extra")
    config.host_toml.write_text(GOOD + "port = 3\nany = true\n" + helper + "x = 1\n")
    (row,) = machines.load(config).values()
    assert row["any"] and "port" not in row
    first, second = machines.unknown(config)
    assert first.startswith("'port' in [machines.big] of host.toml does nothing here")
    assert second.startswith("'x' in [helpers.extra]")
    config.host_toml.write_text(GOOD)
    assert not machines.unknown(config)


def test_a_project_that_is_kept_away_from_a_machine(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    code, other = tmp_path / "group/code", tmp_path / "other"
    for folder in (code, other):
        git(tmp_path, "init", "-q", str(folder))
    git(code, "commit", "-qm", "x", "--allow-empty")
    git(code, "worktree", "add", "-q", "--detach", str(tmp_path / "tree"))

    def may(text: str, *folders: Path) -> list[bool]:
        config.host_toml.write_text(GOOD + text)
        return [machines.may_have(config, "big", folder) for folder in folders]

    # `checkouts` says which runs may go there. It says nothing of commits.
    assert may("", code, other) == may("not_here = []\n", code, other) == [True, True]
    for folder in ("~/group/code", "~/group", str(code)):
        said = may(f'not_here = ["{folder}"]\n', code, tmp_path / "tree", other)
        assert said == [False, False, True] and not machines.unknown(config)
    assert may('not_here = ["~/grop"]\n', code) == [True]
    (line,) = machines.unknown(config)
    assert line.startswith("'~/grop' in not_here of [machines.big] of host.toml is no")
    for wrong in ('"~/group"', '["group"]', "[3]"):
        with pytest.raises(HarnessError, match="machine_settings_invalid"):
            may(f"not_here = {wrong}\n", code)
    # Nobody else has any of it, except a helper that of the harness itself.
    helper = GOOD.replace("machines.big", "helpers.extra")
    config.host_toml.write_text(GOOD + helper)
    assert not machines.may_have(config, "small", code)
    assert not machines.may_have(config, "extra", code)
    config.state.mkdir(parents=True)
    (config.state / "checkout.json").write_text(f'{{"path": "{tmp_path / "tree"}"}}')
    assert machines.may_have(config, "extra", code)
    assert not machines.may_have(config, "extra", other)


@pytest.mark.parametrize("word", [machines.NUMBERS, machines.COMMITS])
def test_only_one_machine_is_the_one_for_all_others(
    config: paths.HarnessPaths, word: str
) -> None:
    more = f"{word} = true\n"
    config.host_toml.write_text(GOOD + more + GOOD.replace("big", "small") + more)
    with pytest.raises(HarnessError, match="machine_settings_invalid"):
        machines.load(config)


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
    config.host_toml.write_text(GOOD + 'shell = "linux -- bash -ls"\n')
    assert machines.for_checkout(config, "big", code).argv()[-2:] == ["alias", "linux -- bash -ls"]  # fmt: skip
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

    def look(machine: trip.Machine, of: Size, _needs: object) -> dict[str, str]:
        name = "here" if machine.reach[0] == "sh" else machine.reach[-1]
        names.append(name)
        assert (of, machine.silence) == (size, machines.ANSWER_S)
        if (why := said.get(name, "in_line")) is None:
            raise trip.Gone("silent")
        return {"obstacle": why}

    monkeypatch.setattr(trip, "look", look)
    found, machine, why = machines.first_free(config, code, size)
    assert (found, {*names}, len(names)) == (goes, asked, len(asked))
    # The very machine that was asked, and with the usual patience.
    assert machine == machines.for_checkout(config, goes, code)
    assert (found in why) == (said[goes] == "cores_taken")
    if len(asked) > 1:
        assert why["other"] == "machine_not_for_this_checkout"
        assert why.get("big", "").startswith("connection") == (said["big"] is None)


def test_a_helper_exists_only_for_the_checkouts_that_its_entry_names(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    """Whoever reads `[machines]` may use what is in it, for any project. So it stands in a table of its own."""
    code, other = tmp_path / "code", tmp_path / "other"
    for folder in (code, other):
        git(tmp_path, "init", "-q", str(folder))
    helper = GOOD.replace("machines.big", "helpers.extra") + "any = true\n"
    nobody = helper.replace("extra", "idle").replace('["~/code"]', "[]")
    config.host_toml.write_text(GOOD + "any = true\n" + helper + nobody)
    assert {*machines.load(config)} == {"big"}
    assert machines.for_checkout(config, "extra", code).reach[-1] == "alias"
    assert [*machines.unasked(config, code)] == ["here", "big", "extra"]
    assert [*machines.unasked(config, other)] == ["here"]
    for name, folder in (("extra", other), ("idle", code)):
        with pytest.raises(HarnessError, match="machine_unknown"):
            machines.for_checkout(config, name, folder)
    # One without `any` is there by name only, and one name means one machine.
    config.host_toml.write_text(GOOD + helper.replace("any = true\n", ""))
    assert [*machines.unasked(config, code)] == ["here"]
    assert machines.for_checkout(config, "extra", code)
    # And what only a machine in the other table can do is refused here, not passed over.
    more = ("numbers = true\n", "move_without_click = true\n")
    for wrong in (helper.replace("extra", "big"), *(helper + one for one in more)):
        config.host_toml.write_text(GOOD + wrong)
        with pytest.raises(HarnessError, match="machine_settings_invalid"):
            machines.for_checkout(config, "big", code)


@pytest.mark.parametrize(
    ("change", "holds"),
    [("elsewhere in the file", True), ("another place", False), ("only by name", False), ("another checkout", False), ("gone", False), ("half a file", False)],
)  # fmt: skip
def test_what_was_agreed_to_holds_as_long_as_the_entry_says_so(
    config: paths.HarnessPaths, tmp_path: Path, change: str, holds: bool
) -> None:
    code, mine = tmp_path / "code", GOOD + "any = true\n"
    git(tmp_path, "init", "-q", str(code))
    config.host_toml.write_text(mine)

    def now(unasked: bool = True) -> trip.Machine | str:
        try:
            return machines.for_checkout(config, "big", code, unasked=unasked)
        except HarnessError as error:
            return error.code

    before = now()
    assert isinstance(before, trip.Machine)
    config.host_toml.write_text(
        {
            "elsewhere in the file": mine + GOOD.replace("big", "small"),
            "another place": mine.replace("alias", "elsewhere"),
            "only by name": GOOD,
            "another checkout": mine.replace("~/code", "~/elsewhere"),
            "gone": "[machines]\n",
            "half a file": "[machines.big",
        }[change]
    )
    assert (now() == before) == holds
    # Whoever has named the machine does not need its `any`.
    assert (now(unasked=False) == before) == (holds or change == "only by name")


def test_a_folder_may_have_a_tilde_in_its_name(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    code = tmp_path / "v1~rc/code"
    git(tmp_path, "init", "-q", str(code))
    config.host_toml.write_text(GOOD.replace("~/code", str(code)))
    assert machines.for_checkout(config, "big", code).reach[-1] == "alias"


def test_without_a_table_of_machines_nothing_goes_anywhere(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not on this machine either, because `here` is a trip like any other. An empty table is enough for that one."""

    def look(*_args: object) -> dict[str, str]:
        return {"obstacle": ""}

    monkeypatch.setattr(trip, "look", look)
    code, size = tmp_path / "code", Size(1, 1, 0)
    git(tmp_path, "init", "-q", str(code))
    for text in ("", "[room]\n"):
        config.host_toml.write_text(text)
        for name in ("here", "big"):
            with pytest.raises(HarnessError, match="machines_not_set"):
                machines.for_checkout(config, name, code)
        with pytest.raises(HarnessError, match="machines_not_set"):
            machines.first_free(config, code, size)
    # What is no table, or has a wrong entry, is no switch that is on.
    for text in ('machines = "off"', "machines = false", "[machines.bad]\nssh = 1"):
        config.host_toml.write_text(text)
        with pytest.raises(HarnessError, match="machine_settings_invalid"):
            machines.for_checkout(config, "here", code)
        with pytest.raises(HarnessError, match="machine_settings_invalid"):
            machines.first_free(config, code, size)
    config.host_toml.write_text("[machines]\n")
    assert machines.first_free(config, code, size)[0] == "here"
    with pytest.raises(HarnessError, match="machine_unknown"):
        machines.for_checkout(config, "big", code)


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
