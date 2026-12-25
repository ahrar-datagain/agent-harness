"""How full the disk is, who has taken it, and who hears of it. All names and folders are invented."""

import errno
import fcntl
import json
import os
import shlex
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from tests.test_neighbours import Machine
from tests.test_neighbours import another as another
from tests.test_neighbours import one as one

import harness_cli
from harness_cli import onboarding
from harness_core import (
    disk,
    disk_cleaners,
    disk_look,
    disk_night,
    disk_said,
    files,
    neighbours,
    neighbours_list,
    neighbours_meet,
    paths,
    radar,
    room,
    stopped,
    trip,
    waiting,
)
from harness_core.errors import HarnessError

DAY = 86_400
GB = 1 << 30
NOW = 1_800_000_000.0
# The tests of a look put something in the place of these two.
_docker_says, _held = disk_look.docker_says, disk_look.held

# The first and the last free space of each day on a real machine of 581 GB, from the 7th of a November on.
DAYS = """305.0 359.6 349.1 357.8 357.8 338.6 338.5 340.4 340.4 346.4 346.2 266.7 267.2 263.6 263.6 247.8 247.6 247.8
247.8 241.5 241.4 220.1 220.0 211.5 211.5 205.7 205.7 179.4 178.3 122.0 122.1 106.6 106.6 103.3 103.3 110.7 110.7 122.1
122.0 110.0 110.0 104.4 104.4 109.3 109.4 103.3 103.6 83.1 80.1 66.1 65.9 136.0 135.8 109.4 110.2 104.3 107.0 102.1
102.4 99.7 99.9 96.9 97.0 92.7 92.8 86.3 86.3 78.4 77.5 68.8 68.6 52.0 51.7 163.6 163.7 167.6 167.8 177.3 177.4 188.2
188.2 186.5 186.4 185.9 185.9 185.7 185.6 180.3 180.2 158.0 157.7 129.4 129.3 87.8 87.2 56.0 55.6 43.7"""


@pytest.fixture(autouse=True)
def nobody_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Else every invented machine would leave a process behind that sleeps for minutes."""
    monkeypatch.setenv(stopped.OFF, "off")


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    for name in ("config", "state", "data", "cache"):
        monkeypatch.setenv(f"XDG_{name.upper()}_HOME", str(tmp_path / name))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    return paths.resolve()


def _free(monkeypatch: pytest.MonkeyPatch, free: float, size: float = 581) -> None:
    said = round(size * GB), round((size - free) * GB), round(free * GB)

    def space(_: object) -> tuple[int, int, int]:
        return said

    monkeypatch.setattr(disk, "space", space)


def _line(config: paths.HarnessPaths, now: float) -> str:
    return disk_said.told(config, now)


def _level(rows: list[tuple[float, float]], size: float = 581, floor: int = 29) -> str:
    *before, (at, free) = rows
    seen = [(t * DAY, round(f * GB)) for t, f in before]
    return disk.judge(
        seen, round(size * GB), round(free * GB), floor * GB, at * DAY
    ).level


# --- the date --------------------------------------------------------------------------------------------------------


def test_it_warns_days_before_each_time_that_the_disk_got_tight_and_hardly_else() -> (
    None
):
    values = [float(one) for one in DAYS.split()]
    rows = [(n // 2 + 0.99 * (n % 2), free) for n, free in enumerate(values)]
    said = {
        n // 2 + 7: level
        for n in range(1, len(rows), 2)
        # T3 needed 57 GB there.
        if (level := _level(rows[: n + 1], floor=57))
    }
    # Days of November, counted on: the 31st is the 1st of December. Somebody made room on the 32nd, 43rd and 55th.
    # Around the 22nd it went down by 100 GB within four days and stopped there.
    assert [*said] == [21, 22, 23, 30, 31, 40, 41, 42, 52, 53, 54, 55]
    now = [day for day, level in said.items() if level == "now"]
    assert now == [31, 42, 53, 54, 55]


def _days(*free: float) -> list[tuple[float, float]]:
    return [(float(day), one) for day, one in enumerate(free)]


def test_a_slow_bleed_is_said_before_the_floor_and_not_before_zero() -> None:
    assert _level(_days(90, 85, 80, 75), floor=57) == "soon"
    assert _level(_days(90, 85, 80, 75), floor=10) == ""
    assert _level(_days(70, 65, 60, 56), floor=57) == "now"


def test_a_clean_up_by_hand_hides_nothing_and_warns_of_nothing() -> None:
    assert _level(_days(120, 100, 80, 60)) == "soon"
    assert _level(_days(100, 80, 60, 130)) == ""
    # One busy day after it is no rate yet. Two are.
    assert _level(_days(100, 60, 130, 110)) == ""
    assert _level(_days(60, 130, 110, 90)) == "soon"


def test_a_night_in_which_very_much_comes_is_said_next_morning() -> None:
    # As much again, and it is too full. With 267 GB left there is time to look at it.
    assert _level(_days(200, 200, 200, 110)) == "now"
    assert _level(_days(346, 346, 346, 267)) == ""


def test_a_build_that_comes_and_goes_within_an_hour_is_no_news() -> None:
    assert _level([(0, 300), (1, 300), (1.04, 250), (1.08, 300)]) == ""
    assert _level([(0, 300), (1, 300), (1.04, 250)]) == ""


def test_hours_without_a_reading_do_not_make_it_faster() -> None:
    # The machine was off for eight days, and 40 GB went in nine: that is no 40 GB a day.
    assert _level([(0, 200), (1, 195), (9, 155), (10, 150)], floor=57) == ""


@pytest.mark.parametrize("rows", [[], [(0.0, 300.0)]])
def test_without_a_past_there_is_no_date(rows: list[tuple[float, float]]) -> None:
    assert _level([*rows, (0.1, 290)]) == ""
    # But a disk that is nearly full is said at once.
    assert _level([*rows, (0.1, 20)]) == "now"


def test_the_floor_is_what_the_machine_needs_next(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert disk.floor(config, 1000 * GB) == 50 * GB
    config.host_toml.parent.mkdir(parents=True)
    config.host_toml.write_text("[room]\nkeep_free_disk_gb = 55\n")
    assert disk.floor(config, 1000 * GB) == 55 * GB
    config.host_toml.write_text('[room]\nkeep_free_disk_gb = "off"\n')
    store = tmp_path / "t3" / "userdata" / "statev2.sqlite"
    store.parent.mkdir(parents=True)
    with store.open("wb") as file:
        file.truncate(54 * GB)
    assert disk.floor(config, 1000 * GB) == round(54 * GB * 1.05) + (256 << 20)
    _free(monkeypatch, 56)
    said = _line(config, NOW)
    assert "56 of 581 GB are free, and T3 needs 57 GB for its next update." in said
    _free(monkeypatch, 300)
    assert _line(config, NOW + DAY) == ""


def test_a_full_disk_is_said_though_nobody_can_read_the_settings(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.host_toml.mkdir(parents=True)
    _free(monkeypatch, 300)
    assert _line(config, NOW) == ""
    _free(monkeypatch, 20)
    assert "20 of 581 GB are free, and 29 GB should stay free." in _line(config, NOW)


def test_another_disk_that_is_full_is_said_too(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Free blocks and free files, of 1,000 each of 1 GB, and whether it is only for reading.
    disks = {
        "boot": (10, 900, 0),
        "many small files": (900, 10, 0),
        "well": (900, 900, 0),
        "a disc": (0, 0, os.ST_RDONLY),
        "no count of files": (900, 0, 0),
    }
    stat, statvfs = os.stat, os.statvfs

    class Said:
        def __init__(self, at: Path, number: int) -> None:
            blocks, more, self.f_flag = disks[at.name]
            self.f_blocks, self.f_frsize, self.f_bavail = 1000, GB, blocks
            self.f_files = 0 if at.name == "no count of files" else 1000
            self.f_favail, self.st_dev = more, -number

    known = {
        str(tmp_path / name): Said(tmp_path / name, number)
        for number, name in enumerate(disks, 1)
    }

    def asked(at: Any, *more: Any, **named: Any) -> Any:
        return known.get(str(at)) or stat(at, *more, **named)

    def asked_too(at: Any) -> Any:
        return known.get(str(at)) or statvfs(at)

    monkeypatch.setattr(os, "stat", asked)
    monkeypatch.setattr(os, "statvfs", asked_too)
    home = disk.others(config, tmp_path / "missing")
    mounts = tmp_path / "mounts"
    rows = [f"/dev/x {at.replace(' ', '\\040')} ext4 rw 0 0\n" for at in known]
    rows.append(f"/dev/loop1 {tmp_path / 'boot'} squashfs rw 0 0\n")
    mounts.write_text("".join(rows))
    boot, small = str(tmp_path / "boot"), str(tmp_path / "many small files")
    assert disk.others(config, mounts) == {
        **home,
        boot: f"{boot} has 10 of 1000 GB free.",
        f"files of {small}": f"{small} can take hardly any more files, however small.",
    }


def test_a_full_disk_beside_the_first_is_reason_enough(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 580)

    def boot(_: object) -> dict[str, str]:
        return {"/boot": "/boot has 0.1 of 1.0 GB free."}

    monkeypatch.setattr(disk, "others", boot)
    assert _line(config, NOW) == "Disk: /boot has 0.1 of 1.0 GB free. Tell your user."


# --- the readings ----------------------------------------------------------------------------------------------------


def test_one_reading_an_hour_is_kept_and_old_ones_go(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 300)
    for minutes in (0, 10, 40, 60, 70, 120):
        disk.note(config, NOW + 60 * minutes)
    assert [t for t, _ in disk.read(config)["free"]] == [NOW, NOW + 3600, NOW + 7200]
    disk.note(config, NOW + 40 * DAY)
    assert len(disk.read(config)["free"]) == 1


def test_readings_of_a_clock_that_was_ahead_do_not_count(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 300)
    disk.note(config, NOW + 100 * DAY)
    disk.note(config, NOW)
    assert [t for t, _ in disk.read(config)["free"]] == [NOW]


def test_the_line_says_how_much_since_when_and_who_grew(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    for day, free in enumerate((160, 130, 88, 56)):
        _free(monkeypatch, free)
        looks: dict[str, Any] = {"at": NOW + day * DAY, "used": 0, "cut": False}
        owners = {"T3": (40 + 5 * day) * GB, "Codex": 40 * GB, "Claude": day * GB}
        disk.note(config, NOW + day * DAY, looks | {"owners": owners})
    said = _line(config, NOW + 3 * DAY)
    assert said.startswith(
        "Disk: 56 of 581 GB are free. 32 GB go in a day, so in less than a day it is too full: "
        "29 GB should stay free."
    )
    assert "Grown most in 3 days: T3 15 GB, Claude 3.0 GB." in said
    assert said.endswith("Who has taken it: `harness disk`. Tell your user.")


def test_a_session_that_may_only_read_says_the_same(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root may write everywhere")
    _free(monkeypatch, 200)
    disk.note(config, NOW)
    _free(monkeypatch, 20)
    full = _line(config, NOW + 60)
    folder = disk.folder(config)
    for path in (*folder.iterdir(), folder):
        path.chmod(0o500 if path.is_dir() else 0o400)
    try:
        assert _line(config, NOW + 60) == full
        assert disk_said.told(config, NOW + 2 * DAY).startswith("Disk: 20 of 581 GB")
    finally:
        folder.chmod(0o700)
    assert len(disk.read(config)["free"]) == 1


def test_a_full_disk_is_said_though_nothing_can_be_kept(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object, **__: object) -> None:
        raise OSError(errno.ENOSPC, "no space")

    _free(monkeypatch, 0)
    monkeypatch.setattr(files, "atomic_write", full)
    assert disk_said.told(config, NOW).startswith("Disk: 0 of 581 GB are free, and 29")


# --- the look --------------------------------------------------------------------------------------------------------


def _of(said: dict[str, Any], owner: str) -> dict[str, Any]:
    return next(row for row in said["owners"] if row["owner"] == owner)


def _nothing(*_: object) -> int:
    return 0


class Whole:
    """A small disk of its own: `root` is what the look takes for the root folder."""

    def __init__(self, root: Path, config: paths.HarnessPaths) -> None:
        self.root = root
        self.config = replace(config, home=Path("/people/ann"))
        (root / "people/ann").mkdir(parents=True)
        self.device = root.stat().st_dev

    def file(self, path: str, kb: int = 200, age_days: float = 1) -> Path:
        at = self.root / path.lstrip("/")
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_bytes(b"x" * kb * 1024)
        when = time.time() - age_days * DAY
        os.utime(at, (when, when))
        return at

    def look(self, **over: Any) -> dict[str, Any]:
        prefix = str(self.root)
        roots = [(f"{prefix}/people/ann", "/people/ann"), (prefix, "")]
        return disk_look.look(self.config, roots=roots, **over)

    def sizes(self) -> dict[str, int]:
        """In KB, without the few that the folders themselves take."""
        return {
            row["owner"]: row["size"] // 1024 // 100 * 100
            for row in self.look()["owners"]
            if row["size"] >= 100 << 10
        }


@pytest.fixture
def whole(
    tmp_path: Path, config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> Whole:
    _free(monkeypatch, 300)
    monkeypatch.setattr(disk_look, "_LEAST", 0)
    monkeypatch.setattr(disk_look, "docker_says", _nothing)
    monkeypatch.setattr(disk_look, "held", _nothing)
    return Whole(tmp_path / "whole", config)


def test_each_folder_counts_once_for_the_nearest_owner(whole: Whole) -> None:
    whole.file("/people/ann/.t3/userdata/store", 300)
    whole.file("/people/ann/.t3/worktrees/garden/one/deep/er/and/deeper/file", 400)
    whole.file("/people/ann/.t3/userdata/providers/antigravity/talk", 500)
    whole.file("/tmp/left/behind", 600)
    whole.file("/usr/bin/program", 700)
    whole.file("/people/ann/pictures/beans", 800)
    whole.file("/people/ann/.local/bin/program", 200)
    whole.file("/people/ann/.local/share/of-somebody/beans", 100)
    assert whole.sizes() == {
        disk_look.NOBODY: 900,
        disk_look.SYSTEM: 900,
        "Left in temporary folders": 600,
        "Antigravity": 500,
        "Checkouts that T3 made": 400,
        "T3": 300,
    }


def test_a_file_with_two_names_counts_once(whole: Whole) -> None:
    first = whole.file("/people/ann/.cache/store/file", 500)
    second = whole.root / "people/ann/.cache/other"
    os.link(first, second)
    assert whole.sizes() == {"Caches of tools": 500}


def test_a_link_leads_nowhere(whole: Whole) -> None:
    whole.file("/usr/large", 500)
    (whole.root / "people/ann/link").symlink_to(whole.root / "usr")
    assert whole.sizes() == {disk_look.SYSTEM: 500}


def test_a_repository_is_a_project_with_all_that_lies_in_it(whole: Whole) -> None:
    whole.file("/people/ann/Documents/garden/.git/HEAD", 1)
    whole.file("/people/ann/Documents/garden/beans/.git/HEAD", 1)
    whole.file("/people/ann/Documents/garden/beans/file", 400)
    whole.file("/people/ann/Documents/loose", 200)
    assert whole.sizes() == {
        "Project ~/Documents/garden": 400,
        disk_look.NOBODY: 200,
    }


def test_two_projects_with_the_same_name_stay_two(
    whole: Whole, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole.file("/people/ann/one/garden/.git/objects/x", 200)
    whole.file("/people/ann/two/garden/file", 300)
    from harness_core import threads

    at = str(whole.config.home / "two/garden")

    def known() -> tuple[list[tuple[str, str]], list[Any]]:
        return [("garden", at)], []

    monkeypatch.setattr(threads, "for_work", known)
    sizes = whole.sizes()
    assert sizes["Project ~/one/garden"] == 200
    assert sizes["Project ~/two/garden"] == 300


def test_a_person_says_whose_a_folder_is(whole: Whole) -> None:
    whole.file("/people/ann/old/papers", 400)
    whole.file("/srv/checks/data", 500)
    whole.file("/people/ann/.codex/session", 600)
    whole.file("/people/ann/.t3-old/session", 700)
    toml = whole.config.disk_toml
    toml.parent.mkdir(parents=True)
    # A person's word counts more than a rule, exact or not.
    toml.write_text(
        '[owners]\n"~/old/" = "Old papers"\n"/srv/*/" = "Checks"\n"~/.cod*" = "Of mine"\n"~/.t3-*" = "Of mine"\n'
    )
    assert whole.sizes() == {"Of mine": 1300, "Checks": 500, "Old papers": 400}


@pytest.mark.parametrize(
    "text", ['owner = 1\n', 'clean = 1\n', 'owners = 5\n', '[owners]\n"old" = "x"\n', '[owners]\n"~/old" = 5\n', '[owners\n']
)  # fmt: skip
def test_a_wrong_setting_is_said_at_once(
    whole: Whole, text: str, capsys: pytest.CaptureFixture[str]
) -> None:
    toml = whole.config.disk_toml
    toml.parent.mkdir(parents=True)
    toml.write_text(text)
    with pytest.raises(HarnessError, match="disk_settings_invalid"):
        whole.look()
    assert harness_cli.main(["disk"]) == 1
    assert "[owners] says whose a folder is" in capsys.readouterr().err


def test_what_cannot_be_read_has_a_size_and_a_name(
    whole: Whole, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    shut = whole.file("/srv/vault/data").parent
    shut.chmod(0)
    try:
        said = whole.look()
    finally:
        shut.chmod(0o700)
    assert said["closed_folders"] == ["/srv/vault"]
    # The disk says that 281 GB are taken, and the look has found next to nothing.
    assert 280 * GB < said["closed"] < 281 * GB
    assert disk.read(whole.config)["looks"][-1]["owners"][disk_look.CLOSED] > 280 * GB


def test_a_look_that_runs_out_of_time_is_compared_with_none(whole: Whole) -> None:
    whole.file("/people/ann/.codex/file", 300)
    whole.file("/usr/file", 300)
    clock = iter(range(1000))
    said = whole.look(limit_s=3, now=lambda: float(next(clock)))
    assert said["cut"] and disk.read(whole.config)["looks"][-1]["cut"]
    assert not whole.look()["cut"]

    def row(day: int, codex: int, **more: Any) -> dict[str, Any]:
        base = {"at": day * DAY, "owners": {"Codex": codex}, "cut": False, "rules": "a"}
        return base | more

    whole_, cut = [row(0, 5), row(7, 9)], row(6, 1, cut=True)
    assert disk.grown([*whole_, row(8, 12)]) == (8.0, {"Codex": 7})
    assert disk.grown([whole_[0], cut, whole_[1]]) == (7.0, {"Codex": 4})
    assert disk.grown([*whole_, cut]) == (0.0, {})
    # By other rules the same folder can have had another owner.
    assert disk.grown([row(0, 5, rules="b"), row(7, 9)]) == (0.0, {})


def test_only_one_looks_at_a_time(
    whole: Whole, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole.look()
    with (disk.folder(whole.config) / ".look").open() as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        with pytest.raises(HarnessError, match="disk_look_at_work"):
            whole.look()
        # The timer comes back in an hour.
        assert disk_night.hourly(whole.config, lambda: time.time() + 9 * DAY) is None


def test_a_folder_mounted_a_second_time_counts_where_it_lies(
    whole: Whole, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep = "/people/ann/.codex/1/2/3/4/5/6/7/8"
    whole.file(f"{deep}/file", 300)
    # For the kernel it is a folder on the same disk. That it is the same one only stands in the list of mounts.
    again = whole.file("/srv/1/2/3/4/5/6/7/8/file", 300).parent

    def mounts(_: Path) -> list[tuple[str, str, str]]:
        return [("8:1", "/", "/"), ("8:1", str(whole.root) + deep, str(again))]

    assert whole.sizes() == {"Codex": 300, disk_look.NOBODY: 300}
    monkeypatch.setattr(disk_look, "mounts", mounts)
    assert whole.sizes() == {"Codex": 300}


def test_a_folder_mounted_onto_itself_counts() -> None:
    rows = [
        *(("8:1", "/", "/"), ("8:1", "/var/lib/docker", "/var/lib/docker")),
        *(("8:1", "/people/ann/x", "/srv/x"), ("0:9", "/", "/tmp")),
        # A disk of its own, and a part of it in a second place and onto itself.
        *(("8:2", "/", "/data"), ("8:2", "/x", "/x"), ("8:2", "/y", "/data/y")),
        # What is only there in two places, as in a container, counts in the first.
        *(("8:3", "/z", "/one"), ("8:3", "/z", "/two"), ("8:3", "/zoo", "/three")),
    ]
    assert disk_look._twice(rows) == {"/srv/x", "/x", "/two"}  # pyright: ignore[reportPrivateUsage]


def test_only_the_disk_with_the_home_folder_is_read(whole: Whole) -> None:
    if not os.path.isdir("/dev/shm") or os.stat("/dev/shm").st_dev == whole.device:
        pytest.skip("there is no other disk")
    whole.file("/usr/file", 300)
    with tempfile.TemporaryDirectory(dir="/dev/shm") as home:
        Path(home, "file").write_bytes(b"x" * (400 << 10))
        said = disk_look.look(
            whole.config, roots=[(home, "/people/ann"), (str(whole.root), "")]
        )
    assert [row["owner"] for row in said["owners"]] == [disk_look.NOBODY]


def test_a_home_folder_that_is_a_link_counts_once(whole: Whole) -> None:
    whole.file("/people/ann/.codex/file", 300)
    (whole.root / "people/ann").rename(whole.root / "elsewhere")
    (whole.root / "people/ann").symlink_to(whole.root / "elsewhere")
    prefix = str(whole.root)
    roots = [(f"{prefix}/elsewhere", "/people/ann"), (prefix, "")]
    said = disk_look.look(whole.config, roots=roots)
    sizes = {row["owner"]: row["size"] >> 10 for row in said["owners"]}
    assert 300 <= sizes["Codex"] < 320 and sizes[disk_look.SYSTEM] < 100


def test_docker_is_asked_because_its_folders_are_closed(
    whole: Whole,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    program = tmp_path / "bin" / "docker"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\nprintf '49.1GB\\n512MB\\n9.7GB\\n0B\\n'\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(program.parent), prepend=os.pathsep)
    monkeypatch.setattr(disk_look, "docker_says", _docker_says)
    if os.geteuid() == 0:
        pytest.skip("root may read everything")
    shut = whole.file("/var/lib/docker/file").parent
    # Whoever can read its folders has the better number, and it isn't asked.
    assert "told" not in _of(whole.look(), "Docker")
    shut.chmod(0)
    request.addfinalizer(lambda: shut.chmod(0o700))
    said = whole.look()
    docker = _of(said, "Docker")
    assert docker["size"] == round(59.312e9) and docker["told"]
    assert said["closed"] < 281 * GB - round(59e9)
    program.write_text("#!/bin/sh\nexit 1\n")
    assert "told" not in _of(whole.look(), "Docker")
    # One closed folder of it is enough, but not to believe a smaller number than the one that was read.
    shut.chmod(0o700)
    inner = whole.file("/var/lib/docker/overlay2/file").parent
    inner.chmod(0)
    request.addfinalizer(lambda: inner.chmod(0o700))
    program.write_text("#!/bin/sh\necho 100kB\n")
    assert "told" not in _of(whole.look(), "Docker")
    program.write_text("#!/bin/sh\necho 1GB\n")
    assert _of(whole.look(), "Docker")["size"] == 10**9


def test_a_deleted_file_that_is_still_open_counts_once(tmp_path: Path) -> None:
    fds = tmp_path / "proc"
    for pid in ("11", "12"):
        (fds / pid / "fd").mkdir(parents=True)
    with (tmp_path / "gone").open("wb") as file:
        file.write(b"x" * (300 << 10))
        file.flush()
        for pid in ("11", "12"):
            (fds / pid / "fd" / "3").symlink_to(f"/proc/self/fd/{file.fileno()}")
        device = tmp_path.stat().st_dev
        assert _held(device, fds) == 0
        (tmp_path / "gone").unlink()
        assert _held(device, fds) == 300 << 10
        assert _held(device + 1, fds) == 0


def test_a_file_from_the_future_makes_nothing_look_new(whole: Whole) -> None:
    whole.file("/tmp/old", age_days=30)
    whole.file("/tmp/ahead", age_days=-20)
    (row,) = (r for r in whole.look()["owners"] if r["owner"].startswith("Left"))
    assert 29 * DAY < time.time() - row["newest"] < 31 * DAY


# --- the hourly run --------------------------------------------------------------------------------------------------


def _at(hour: int) -> float:
    return datetime(2026, 3, 11, hour, 30).timestamp()


@pytest.mark.parametrize(
    ("hours_ago", "hour", "due"),
    [
        *((24, 3, True), (24, 14, False), (2, 3, False), (31, 14, False)),
        # Missed for three days. And a clock that was ahead is no reason to look by day.
        *((73, 14, True), (-0.001, 14, False), (-2400, 14, False), (-2400, 3, True)),
    ],
)
def test_the_look_belongs_in_the_night(hours_ago: float, hour: int, due: bool) -> None:
    assert disk_night.due(_at(hour) - hours_ago * 3600, _at(hour)) is due


@pytest.fixture
def looks(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """When a look was begun, without one."""
    seen: list[float] = []

    def looked(*_: object, now: Callable[[], float]) -> dict[str, Any]:
        seen.append(now())
        return {}

    monkeypatch.setattr(disk_look, "look", looked)
    return seen


def _set_up(when: float) -> None:
    units = Path(os.environ["XDG_CONFIG_HOME"]) / "systemd" / "user"
    units.mkdir(parents=True)
    for name, text in disk_night.units().items():
        (units / name).write_text(text)
        os.utime(units / name, (when, when))


@pytest.mark.parametrize("timer", [True, False])
def test_the_first_look_waits_for_the_night_too(
    config: paths.HarnessPaths,
    looks: list[float],
    monkeypatch: pytest.MonkeyPatch,
    timer: bool,
) -> None:
    _free(monkeypatch, 300)
    noon = _at(12)
    if timer:
        # Without one another scheduler calls it, as on a Mac.
        _set_up(noon)
    disk_night.hourly(config, lambda: noon + 600)
    assert not looks
    disk_night.hourly(config, lambda: noon + 15 * 3600)
    assert len(looks) == 1
    # A machine that is off every night gets one by day after three days.
    disk_night.hourly(config, lambda: noon + 73 * 3600)
    assert len(looks) == 2


def test_no_look_while_somebody_holds_the_pause_file(
    config: paths.HarnessPaths,
    tmp_path: Path,
    looks: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _free(monkeypatch, 300)
    pause = tmp_path / "pause"
    config.host_toml.parent.mkdir(parents=True)
    config.host_toml.write_text(f'[room]\npause_file = "{pause}"\n')
    with pause.open("w") as file:
        fcntl.flock(file, fcntl.LOCK_SH)
        # `docs/room.md` has people take a shared one, so that several can pause at once.
        assert disk.paused(config)
        assert disk_night.hourly(config, lambda: _at(3)) is None and not looks
    # The free space was read all the same.
    assert len(disk.read(config)["free"]) == 1
    # The file is always there. Only its lock says something.
    assert pause.exists() and not disk.paused(config)
    disk_night.hourly(config, lambda: _at(3))
    assert looks
    config.host_toml.write_text('[room]\npause_file = "off"\n')
    assert not disk.paused(config)


@pytest.mark.parametrize("first", [True, False])
def test_a_timer_that_has_stopped_is_said(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    _free(monkeypatch, 300)
    if not first:
        disk.note(config, NOW, {"at": NOW, "used": 0, "owners": {}, "cut": False})
    assert disk_said.told(config, NOW + 5 * DAY) == ""
    _set_up(NOW)
    assert disk_said.told(config, NOW + 2 * DAY) == ""
    said = disk_said.told(config, NOW + 5 * DAY)
    assert "has not come since" in said
    # Another machine hears the same.
    assert disk_said.told(config, NOW + 5 * DAY, keep=False) == said


@pytest.mark.parametrize(
    "state", ["none", "ok", "off", "old", "elsewhere", "disk_unit_foreign"]
)
def test_the_doctor_says_that_the_timer_stands_still(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(disk_night, "timer", lambda: state)
    checks = onboarding._disk_checks()  # pyright: ignore[reportPrivateUsage]
    # A machine without one has not asked for it.
    assert len(checks) == (state not in ("none", "ok"))
    assert all(one.code == "workspace.disk_timer" for one in checks)
    # A file that somebody else has written is not to be written over.
    assert all(("--apply" in one.next) is ("_" not in state) for one in checks)


def test_the_timer_calls_the_installed_harness(config: paths.HarnessPaths) -> None:
    units = disk_night.units()
    assert sorted(units) == ["harness-disk.service", "harness-disk.timer"]
    service = units["harness-disk.service"]
    assert '/.local/bin/harness" disk hourly --now\n' in service
    assert "IOSchedulingClass=idle" in service and "TimeoutStartSec=40min" in service
    with pytest.raises(HarnessError, match="disk_not_installed"):
        disk_night.apply()


# --- who hears of it -------------------------------------------------------------------------------------------------


def test_a_session_and_other_machines_hear_of_a_full_disk(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "garden"
    (work / ".git").mkdir(parents=True)
    _free(monkeypatch, 300)
    assert "Disk" not in radar.build_brief(config, work)[0]
    assert room.look(config)["disk"] == ""
    _free(monkeypatch, 20)
    said = "Disk: 20 of 581 GB are free, and 29 GB should stay free."
    assert said in radar.build_brief(config, work)[0]
    assert room.look(config)["disk"].startswith(said)


def test_a_machine_that_gives_nothing_to_runs_says_it_too(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 20)

    def refused(*_: object) -> None:
        raise HarnessError("room_no_manager")

    class Asked:
        silence = 0.0

        def receive(self) -> tuple[bytes, bytes]:
            job = {"look": [1, 1, 1], "silence": 1.0, "tools": []}
            return b"j", json.dumps(job).encode()

    monkeypatch.setattr(trip, "look_here", refused)
    line: Any = Asked()
    said = trip._answer(line, Path("/"), threading.Event())  # pyright: ignore[reportPrivateUsage]
    assert said["unreachable"] == "room_no_manager"
    assert said["disk"].startswith("Disk: 20 of 581 GB")


def test_one_session_start_reads_little_and_writes_once_an_hour(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 300)
    disk_said.told(config, NOW)
    reads: list[object] = []
    read = files.read_state

    def counted(path: Any, **more: Any) -> Any:
        reads.append(path)
        return read(path, **more)

    def never(*_: object, **__: object) -> None:
        raise AssertionError("written")

    monkeypatch.setattr(files, "read_state", counted)
    monkeypatch.setattr(files, "update_state", never)
    assert disk_said.told(config, NOW + 1200) == ""
    assert len(reads) == 2


def test_asking_another_machine_leaves_nothing_there(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 20)
    assert room.look(config)["disk"]
    assert not disk.folder(config).exists()


def _too_full(machine: Machine, gb: int = 1_000_000) -> None:
    toml = machine.config.host_toml
    toml.parent.mkdir(parents=True, exist_ok=True)
    toml.write_text(f"[room]\nkeep_free_disk_gb = {gb}\n")


def _begins(machine: Machine, **more: str) -> str:
    """What the hook shows at the start of a session there."""
    machine.here()
    said = {"hook_event_name": "SessionStart", "session_id": "new", **more}
    state = machine.config.state / "radar"
    where = {"cwd": str(machine.root)}
    return radar.context("SessionStart", where | said, state, config=machine.config)


def test_another_machine_says_it_where_nobody_was_told(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    two = another("two")
    one.thread("alpha")
    # It works there now. But a thread that goes on, or that a message wakes, hears nothing of the disk.
    beta = two.thread("beta")
    _too_full(two)
    one.look()
    two.look()
    one.meets(two)
    (said,) = neighbours.full(one.seen(), time.time())
    assert said.startswith("Disk of two, where nobody has heard it: ")
    assert " GB are free, and 1000000 GB should stay free. Tell your user." in said
    assert said in neighbours.render(one.seen(), time.time())
    # A machine that nobody can reach any more has said it too long ago.
    assert not neighbours.full(one.seen(), time.time() + 2 * DAY)
    # It says nothing of itself in this way, and the other one is not full.
    assert not neighbours.full(two.seen(), time.time())

    # Only whoever works in the main folder of a project is told, for all who do. A brief is cut after ten lines, and
    # nobody hears it there, so it stands before everything that can wait.
    one.here()
    for at, told in ((one.root, True), (one.thread("gamma"), False)):
        brief, _ = radar.build_brief(one.config, at, quiet_if_clean=True)
        assert (said in brief.splitlines()[:4]) is told

    # `harness machines` asks there too, and tells nobody of that machine. A helper hears it, and so does whoever works in a
    # worktree. They only answer whoever has sent them. And a session that was cut off before it was shown anything has
    # heard nothing.
    assert disk_said.told(two.config, keep=False)
    assert "GB should stay free." in _begins(two, agent_id="helper")
    assert "GB should stay free." in _begins(two, cwd=str(beta))
    two.here()
    assert "GB should stay free." in radar.build_brief(two.config, two.root)[0]
    two.look()
    one.meets(two)
    assert neighbours.full(one.seen(), time.time())
    # A session begins there and is asked to tell its user. That is enough for a day.
    assert "GB should stay free." in _begins(two)
    two.look()
    one.meets(two)
    assert not neighbours.full(one.seen(), time.time())
    assert disk_said.alarm(two.config, time.time() + 0.9 * DAY) == ""
    assert disk_said.alarm(two.config, time.time() + 1.1 * DAY)


def test_whoever_asks_for_a_brief_has_heard_it(
    one: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _too_full(one)
    monkeypatch.chdir(one.root)
    # A program that reads it tells nobody.
    assert harness_cli.main(["brief", "--json"]) == 0
    assert disk_said.alarm(one.config, time.time())
    assert harness_cli.main(["brief"]) == 0
    assert "GB should stay free." in capsys.readouterr().out
    assert "1000000 GB" not in disk_said.alarm(one.config, time.time())


def test_where_t3_no_longer_runs_the_others_hear_it_at_once(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    """The disk fills up while agents work, and T3 goes down with it. That is the day for which there is an alarm."""
    two = another("two")
    one.thread("alpha")
    two.thread("beta", ago=300)
    _too_full(two)
    one.look()
    two.look()
    _begins(two)
    two.look()
    one.meets(two)
    assert not neighbours.full(one.seen(), time.time())
    # Whoever was told five minutes ago can no longer do anything there.
    two.db.write_bytes(b"x" * 5000)
    two.look()
    one.meets(two)
    (said,) = neighbours.full(one.seen(), time.time())
    assert "GB should stay free." in said


def test_what_can_not_be_written_down_was_told_to_nobody(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 300)
    # A line that asks nobody to act tells nobody that the disk is full.
    disk_cleaners.report(config, "broom", NOW - 3 * DAY, every=900, refused="busy")
    assert "broom" in disk_said.told(config, NOW)
    _free(monkeypatch, 1)
    assert "1.0 of 581 GB" in disk_said.alarm(config, NOW)

    def full(*_: object, **__: object) -> None:
        raise HarnessError("file_no_space")

    with monkeypatch.context() as patch:
        patch.setattr(files, "atomic_write", full)
        text = disk_said.told(config, NOW)
        assert "Tell your user." in text
        disk_said.heard(config, text, NOW)
    assert disk_said.alarm(config, NOW)
    file = disk.folder(config) / "told.json"
    # The last one is what the version before has written.
    for wrong in ("{", "{}", '{"home": "now"}', "[]", f'{{"at": {NOW}}}'):
        file.write_text(wrong)
        assert disk_said.alarm(config, NOW + 60)
        # Whatever stands there, the next session puts it right.
        disk_said.heard(config, text, NOW)
        assert disk_said.alarm(config, NOW + 60) == ""
    # A clock that was ahead has told nobody.
    assert disk_said.alarm(config, NOW - DAY)


def test_a_second_full_disk_is_news_on_the_same_day(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    beside: dict[str, str] = {}

    def others(*_: object) -> dict[str, str]:
        return beside

    monkeypatch.setattr(disk, "others", others)
    _free(monkeypatch, 1)
    disk_said.heard(config, disk_said.told(config, NOW), NOW)
    assert disk_said.alarm(config, NOW + 60) == ""
    # Another disk of the machine fills up. The others hear of that one, and not again of the first.
    beside["/data"] = "/data has 0.1 of 90 GB free."
    assert disk_said.alarm(config, NOW + 120) == beside["/data"]
    # Both hold it up where T3 no longer runs. Then it asks nobody who has heard it, and writes nothing.
    with monkeypatch.context() as patch:
        patch.delattr(disk_said, "_known")
        alone = disk_said.alarm(config, NOW + 120, alone=True)
    assert "1.0 of 581 GB" in alone and beside["/data"] in alone
    disk_said.heard(config, disk_said.told(config, NOW + 180), NOW + 180)
    assert disk_said.alarm(config, NOW + 240) == ""
    # The first one is cleaned up and full again some hours later, before a new session has begun.
    _free(monkeypatch, 300)
    assert disk_said.alarm(config, NOW + 300) == ""
    _free(monkeypatch, 1)
    assert disk_said.alarm(config, NOW + 6 * 3600).startswith("1.0 of 581 GB")


def test_a_full_disk_asks_for_the_user_while_the_first_is_only_soon_full(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    for day in range(4):
        _free(monkeypatch, 160 - 20 * day)
        disk.note(config, NOW + day * DAY)
    now = NOW + 3 * DAY
    soon = disk_said.told(config, now)
    assert "it is too full" in soon and disk.ASKS not in soon

    def others(*_: object) -> dict[str, str]:
        return {"/data": "/data has 0.1 of 90 GB free."}

    monkeypatch.setattr(disk, "others", others)
    said = disk_said.told(config, now)
    assert "it is too full" in said and "/data" in said and said.endswith(disk.ASKS)
    assert disk_said.alarm(config, now) == "/data has 0.1 of 90 GB free."
    disk_said.heard(config, said, now)
    assert disk_said.alarm(config, now + 60) == ""


def test_what_nobody_has_to_do_writes_nothing_down(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every session start and every look comes by here."""
    _free(monkeypatch, 300)
    disk_said.heard(config, disk_said.told(config, NOW), NOW)

    def never(*_: object, **__: object) -> None:
        raise AssertionError("written")

    monkeypatch.setattr(files, "atomic_write", never)
    assert disk_said.alarm(config, NOW) == ""
    assert not (disk.folder(config) / "told.json").exists()


def test_a_full_disk_takes_the_place_of_nothing_in_a_brief(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    news = [f"News {n}." for n in range(20)]

    def many(*_: object, **__: object) -> list[str]:
        return news

    monkeypatch.setattr(waiting, "brief", many)
    calm = radar.build_brief(one.config, one.root)[0].splitlines()
    assert len(calm) == 10 and calm[-1].startswith("News")

    def full(*_: object) -> list[str]:
        return ["Disk of two: full."]

    monkeypatch.setattr(neighbours, "full", full)
    _too_full(one)
    brief = radar.build_brief(one.config, one.root)[0].splitlines()
    assert brief[1].startswith("Disk: ") and brief[2] == "Disk of two: full."
    assert [brief[0], *brief[3:]] == calm


def test_a_machine_that_can_write_nothing_still_says_why(
    one: Machine, another: Callable[[str], Machine]
) -> None:
    """Not one byte is left there. What it has to say goes over the line that the other one has opened."""
    two = another("two")
    one.thread("alpha")
    two.thread("beta")
    one.look()
    two.look()
    one.meets(two)
    assert not one.problems
    launcher = two.home / ".local/bin/harness"
    whole = launcher.read_text()
    # So every write of this one process fails, whatever file it is for.
    launcher.write_text(whole.replace("\nexec ", "\nulimit -f 0\nexec "))
    one.meets(two)
    # A store that breaks for another reason is no full disk, unless this very machine has one.
    if not disk.others(two.config):
        assert one.problems == {"two": "its harness broke off (1)"}
    _too_full(two)
    one.meets(two)
    assert one.problems["two"].startswith(neighbours.FULL)
    (said,) = neighbours.full(one.seen(), time.time())
    assert said.startswith("Disk of two, where nobody has heard it: ")
    assert " GB are free, and 1000000 GB should stay free. Tell your user." in said
    assert not neighbours.full(one.seen(), time.time() + 2 * DAY)

    def fails(what: str, why: str) -> None:
        launcher.write_text(
            f"""#!/bin/sh
exec {shlex.quote(sys.executable)} -c '
import sqlite3
from harness_core import neighbours_meet
def fails(*_): raise sqlite3.OperationalError("{why}")
neighbours_meet.{what} = fails
neighbours_meet.serve()'
"""
        )
        one.meets(two)

    # A store that is only busy says nothing of the disk.
    fails("_have", "database is locked")
    assert one.problems == {"two": "its harness broke off (1)"}
    # The last byte goes in the middle of a meeting: it has said what it knows, and can't keep what it is given.
    fails("_take", "database or disk is full")
    assert one.problems["two"].startswith(neighbours.FULL)
    # Nobody waits at that line any more.
    with neighbours.writing(one.config.state) as db:
        db.execute("DELETE FROM lines")
    teller = neighbours_meet.Teller(one.config)
    teller.go()
    teller.ends()
    assert not teller.open
    # As soon as there is room again, nothing of it is left.
    launcher.write_text(whole)
    two.config.host_toml.unlink()
    one.meets(two)
    assert not one.problems
    assert "1000000 GB" not in " ".join(neighbours.full(one.seen(), time.time()))


def test_many_full_disks_take_one_line(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_: object) -> list[str]:
        return ["Disk of a: full.", "Disk of b: full.", "Disk of c: full."]

    monkeypatch.setattr(neighbours, "full", full)
    brief, _ = radar.build_brief(one.config, one.root, quiet_if_clean=True)
    assert "\nDisk of a: full. So are 2 more: harness radar." in brief
    assert "Disk of b" not in brief


def test_how_much_is_left_is_no_reason_to_tell_the_others(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.thread("alpha")
    said = iter(("", "", "3 of 90 GB", "2 of 90 GB", ""))

    def alarm(*_: object, **__: object) -> str:
        return next(said)

    monkeypatch.setattr(disk_said, "alarm", alarm)
    assert [one.look() for _ in range(5)] == [True, False, True, False, True]


def test_a_full_disk_is_said_though_t3_cannot_be_read(
    one: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.thread("alpha")
    one.look()
    _too_full(one)
    one.db.write_bytes(b"x" * 5000)
    one.look()
    with neighbours.opened(one.config.state) as db:
        assert db
        (said,) = [x.said for x in neighbours_list.parts(db) if x.name == "threads"]
    assert said["trouble"] and "should stay free" in said["full"]
    # And though nobody can read what was kept of the days before.
    files.ensure_private_dir(disk.folder(one.config))
    (disk.folder(one.config) / "record.json").write_text("{")
    assert "should stay free" in disk_said.alarm(one.config, NOW)
    # An older harness says nothing of it.
    del said["full"]
    assert neighbours_list.plain("threads", said)["full"] == ""


def test_a_broken_record_is_said_and_stops_nothing(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 300)
    disk.note(config, NOW)
    (disk.folder(config) / "record.json").write_text("{")
    assert "state_file_invalid" in disk_said.told(config, NOW)


@pytest.mark.parametrize("broken", ["record.json", "cleaners.json"])
def test_each_thing_is_said_whatever_is_wrong_with_the_others(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    _free(monkeypatch, 300)
    _set_up(NOW)
    disk_cleaners.report(config, "broom", NOW, every=900, refused="busy")
    disk_cleaners.report(config, "broom", NOW + 4 * DAY, every=900, refused="busy")
    disk.note(config, NOW, {"at": NOW, "used": 0, "owners": {}, "cut": False})
    _free(monkeypatch, 1)
    said = disk_said.told(config, NOW + 4 * DAY)
    for part in ("Disk: 1.0 of 581 GB", "for 4 days: busy", "has not come since"):
        assert said.count(part) == 1
    (disk.folder(config) / broken).write_text("{")
    said = disk_said.told(config, NOW + 4 * DAY)
    assert said.startswith("Disk: 1.0 of 581 GB") and "state_file_invalid" in said
    assert "Tell your user." in said and "has not come since" in said
    assert ("busy" in said) is (broken == "record.json")


# --- those who clean up ------------------------------------------------------------------------------------------------


def _says(config: paths.HarnessPaths, days: float, **said: Any) -> list[str]:
    now = NOW + days * DAY
    every: float = said.pop("every", 900.0)
    disk_cleaners.report(config, "broom", now, every=every, **said)
    return disk_cleaners.trouble(config, now)


def test_a_cleaner_that_only_reports_for_weeks_is_said(
    config: paths.HarnessPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    _free(monkeypatch, 300)
    assert _says(config, 0, could=70 * GB) == []
    assert _says(config, 0.5, could=70 * GB) == []
    said = "broom has left 70 GB for 49 days, though its rules would let that go"
    assert _says(config, 49, could=70 * GB) == [said]
    told = disk_said.told(config, NOW + 49 * DAY)
    assert told == f"Disk: A clean-up needs somebody: {said}."
    # Once it has removed much it is well, whatever it had to leave.
    assert _says(config, 50, removed=GB, could=69 * GB) == []


def test_a_little_each_day_is_no_progress(config: paths.HarnessPaths) -> None:
    for day in range(5):
        said = _says(config, day, removed=4096, could=70 * GB)
        assert bool(said) is (day >= 1)
    # Half of what it had is much, also of a small amount.
    assert _says(config, 6, removed=GB // 2, could=GB) == []


def test_it_counts_from_when_it_was_much(config: paths.HarnessPaths) -> None:
    for day in range(30):
        assert _says(config, day, could=10 << 20) == []
    assert _says(config, 30, could=6 * GB // 5) == []
    assert _says(config, 32, could=6 * GB // 5)


def test_a_clock_that_was_ahead_hides_no_cleaner(config: paths.HarnessPaths) -> None:
    _says(config, 100, could=70 * GB, refused="busy")
    assert _says(config, 1, could=70 * GB, refused="busy") == []
    assert _says(config, 3, could=70 * GB, refused="busy")


def test_a_cleaner_that_must_not_work_says_why_and_how_long(
    config: paths.HarnessPaths,
) -> None:
    why = "its list has\na line nobody can read"
    assert _says(config, 0, refused=why) == _says(config, 0.9, refused=why) == []
    assert _says(config, 2, refused=why) == [
        "broom has refused to work for 2 days: its list has a line nobody can read"
    ]
    assert _says(config, 4) == []
    # It counts from anew, not from the last time.
    assert _says(config, 5, refused="busy") == []


def test_a_cleaner_with_nothing_to_do_is_well_for_ever(
    config: paths.HarnessPaths,
) -> None:
    assert not any(_says(config, day) for day in range(0, 200, 10))
    assert _says(config, 201, could=5 << 20) == _says(config, 300, could=5 << 20) == []


def test_a_cleaner_that_is_silent_is_missed_until_it_is_gone_for_good(
    config: paths.HarnessPaths,
) -> None:
    _says(config, 0, every=6 * 3600.0)
    assert disk_cleaners.trouble(config, NOW + 0.9 * DAY) == []
    (said,) = disk_cleaners.trouble(config, NOW + 5 * DAY)
    assert said == "broom has not reported for 5 days, and it should every 6 hours"
    _says(config, 0)
    (said,) = disk_cleaners.trouble(config, NOW + 1.1 * DAY)
    assert said == "broom has not reported for 26 hours, and it should every 15 minutes"
    _says(config, 0, every=60.0)
    (said,) = disk_cleaners.trouble(config, NOW + 1.1 * DAY)
    assert said.endswith("it should every 1 minute")
    assert disk_cleaners.retire(config, "broom")
    assert not disk_cleaners.retire(config, "broom")
    assert disk_cleaners.trouble(config, NOW + 5 * DAY) == []


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("0", 0),
        ("1536", 1536),
        ("300MB", 300 << 20),
        ("1.5 gb", 3 << 29),
        ("2TB", 2 << 40),
    ],
)
def test_sizes_are_written_as_people_write_them(text: str, size: int) -> None:
    assert disk_cleaners.amount(text) == size


def test_the_command_for_cleaners(
    config: paths.HarnessPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _free(monkeypatch, 300)
    call = ["disk", "cleaned", "broom", "--every", "15m"]
    assert harness_cli.main([*call, "--removed", "2GB", "--could", "1GB"]) == 0
    assert capsys.readouterr().out == ""
    row = disk_cleaners.read(config)["broom"]
    assert row["removed"] == 2 * GB and row["every"] == 900
    assert harness_cli.main([*call, "--could", "much"]) == 1
    assert "1.5GB" in capsys.readouterr().err
    assert harness_cli.main(["disk", "cleaned", "broom"]) == 1
    assert harness_cli.main(["disk", "cleaned", "Broom!", "--every", "1d"]) == 1
    assert harness_cli.main(["disk", "cleaned", "broom", "--gone"]) == 0
    assert disk_cleaners.read(config) == {}


# --- the command -----------------------------------------------------------------------------------------------------


def test_the_command_shows_the_last_look(
    config: paths.HarnessPaths,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _free(monkeypatch, 300)
    disk_cleaners.report(config, "mop", time.time(), every=900)
    assert harness_cli.main(["disk"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("300 of 581 GB are free.\nNobody has looked at this disk yet")
    assert "  mop: ran " in out
    home = str(config.home)

    def row(owner: str, size: float, *folders: str, **more: Any) -> dict[str, Any]:
        of = [
            {"path": path, "size": round(size * GB), "newest": NOW} for path in folders
        ]
        base = {"owner": owner, "again": "no", "size": round(size * GB)}
        return base | {"newest": NOW, "folders": of} | more

    said = {
        "at": time.time(),
        "took": 44.0,
        "files": 2_900_000,
        "closed": 255 * GB,
        "closed_folders": ["/root", "/srv/checks"],
        "owners": [
            row(disk_look.NOBODY, 20, home, f"{home}/a", f"{home}/a/b", "/srv/x"),
            row("Codex", 12, f"{home}/.codex"),
        ],
        "cut": True,
    }
    files.ensure_private_dir(disk.folder(config))
    (disk.folder(config) / "look.json").write_text(json.dumps(said))
    disk_cleaners.report(config, "broom", time.time(), every=900, refused="busy")
    assert harness_cli.main(["disk"]) == 0
    out = capsys.readouterr().out
    assert "has never removed anything. It refuses: busy" in out
    assert "~/a\n" in out and "~/a/b" not in out and "/srv/x" in out
    assert "   >12" in out and "> means at least: the time ran out" in out
    # Nobody knows whether this user could have read the rest.
    assert "Not read, because the time ran out" in out
    assert disk_look.CLOSED not in out and "/root, /srv/checks" in out
    (disk.folder(config) / "look.json").write_text(json.dumps(said | {"cut": False}))
    assert harness_cli.main(["disk"]) == 0
    out = capsys.readouterr().out
    assert "   255" in out and disk_look.CLOSED in out and ">" not in out
    assert harness_cli.main(["disk", "--owner", "cod"]) == 0
    assert "~/.codex, newest file" in capsys.readouterr().out
    assert harness_cli.main(["disk", "--json"]) == 0
    told = json.loads(capsys.readouterr().out)
    assert told["look"]["closed"] == 255 * GB and [*told["cleaners"]] == [
        "broom",
        "mop",
    ]


def test_the_command_really_looks(
    config: paths.HarnessPaths,
    whole: Whole,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    whole.file("/srv/pictures/beans", 200_000)
    prefix = str(whole.root)

    def roots(_: Path) -> list[tuple[str, str]]:
        return [(prefix, "")]

    monkeypatch.setattr(disk_look, "_roots", roots)
    assert harness_cli.main(["disk", "look", "--minutes", "1"]) == 0
    out = capsys.readouterr().out
    assert "Looked at " in out and "0.2" in out and "/srv/pictures" in out


def test_help_names_every_way(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["disk", "--help"], ["disk", "look", "--help"]):
        assert harness_cli.main(argv) == 0
    assert "--minutes" in capsys.readouterr().out
