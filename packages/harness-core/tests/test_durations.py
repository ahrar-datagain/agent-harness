"""What is remembered of how long tests took."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from harness_core import durations, paths
from harness_core.errors import HarnessError
from harness_core.results import timed

DAY = date(2026, 12, 24)


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve({"HOME": str(tmp_path / "home")})


def repository(at: Path) -> Path:
    who = ("-c", "user.name=x", "-c", "user.email=x@example.org")
    subprocess.run(["git", "init", "-q", at], check=True)
    commit = ["git", "-C", at, *who, "commit", "-q", "--allow-empty", "-m", "x"]
    subprocess.run(commit, check=True)
    return at


def under(**seconds: float) -> dict[str, float]:
    return {timed(name): s for name, s in seconds.items()}


def test_a_time_goes_half_the_way_and_all_worktrees_share_it(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo, other = repository(tmp_path / "a"), repository(tmp_path / "b")
    beside = tmp_path / "beside"
    subprocess.run(["git", "-C", repo, "worktree", "add", "-q", beside], check=True)
    assert durations.known(config, repo) == {}
    durations.learn(config, repo, {})
    assert not (config.state / "durations").exists()
    durations.learn(config, repo, {"a": 4.0, "b": 1.0})
    durations.learn(config, beside, {"a": 8.0, "c": 2.0})
    assert durations.known(config, repo) == under(a=6.0, b=1.0, c=2.0)
    assert durations.known(config, other) == {}


def test_a_test_that_nobody_runs_any_more_is_forgotten(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo = repository(tmp_path / "a")
    durations.learn(config, repo, {"old": 1.0, "still": 1.0}, DAY)
    durations.learn(config, repo, {"still": 1.0}, DAY + timedelta(days=20))
    durations.learn(config, repo, {"new": 1.0}, DAY + timedelta(days=29))
    assert durations.known(config, repo) == under(old=1.0, still=1.0, new=1.0)
    durations.learn(config, repo, {"new": 1.0}, DAY + timedelta(days=30))
    assert durations.known(config, repo) == under(still=1.0, new=1.0)
    (file,) = (config.state / "durations").glob("*.json")
    tests = [test for day in json.loads(file.read_text()).values() for test in day]
    assert sorted(tests) == sorted(under(still=1.0, new=1.0))


def test_runs_that_end_at_the_same_moment_all_count_and_no_name_is_kept(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    repo, start = repository(tmp_path / "a"), Barrier(8)

    def end(run: int) -> None:
        start.wait()
        durations.learn(config, repo, {f"test_a.py::test[value-{run}]": 1.0 + run})

    with ThreadPoolExecutor(8) as pool:
        assert [*pool.map(end, range(8))] == [None] * 8
    assert sorted(durations.known(config, repo).values()) == [1.0 + n for n in range(8)]
    for file in (config.state / "durations").iterdir():
        assert "value" not in file.read_text() and file.stat().st_mode & 0o77 == 0


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{",
        "[]",
        '{"day": {}}',
        '{"2026-12-24": 1}',
        '{"2026-12-24": {"a": -1}}',
        f'{{"2026-12-24": {{"a": 1{"0" * 400}}}}}',
    ],  # fmt: skip
)
def test_what_cannot_be_read_is_said_and_never_replaced(
    config: paths.HarnessPaths, tmp_path: Path, text: str
) -> None:
    repo = repository(tmp_path / "a")
    durations.learn(config, repo, {"a": 1.0})
    (file,) = (config.state / "durations").glob("*.json")
    file.write_text(text)
    for use in (lambda: durations.known(config, repo), lambda: durations.learn(config, repo, {"a": 1.0})):  # fmt: skip
        with pytest.raises(HarnessError) as caught:
            use()
        assert caught.value.code == "state_file_invalid"
    assert file.read_text() == text
