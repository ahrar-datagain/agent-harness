"""How long something usually takes, from invented ends."""

import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest

from harness_core import paths, radar, telemetry, usual

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
ME = radar.current_actor({"T3CODE_THREAD_ID": "mcp:me"})


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve({"HOME": str(tmp_path / "home")})


def ends(config: paths.HarnessPaths, shop: Path, kind: str, name: str, *seconds: float) -> None:  # fmt: skip
    shop.mkdir(exist_ok=True)
    for each in seconds:
        usual.took(config, shop, ME, kind, name, each)


def test_too_few_ends_say_nothing(config: paths.HarnessPaths, tmp_path: Path) -> None:
    assert usual.usual("check", "whole", config=config) is None
    ends(config, tmp_path / "shop", "check", "whole", 60, 60, 60, 60)
    assert usual.usual("check", "whole", config=config) is None
    assert usual.words(None) == "no record of how long this takes"
    ends(config, tmp_path / "shop", "check", "whole", 60)
    assert usual.usual("check", "whole", config=config) == usual.Usual(60, 60, 5)


def test_half_and_nine_of_ten(config: paths.HarnessPaths, tmp_path: Path) -> None:
    ends(config, tmp_path / "shop", "check", "whole", *(60 * n for n in range(10, 0, -1)))  # fmt: skip
    found = usual.usual("check", "whole", config=config)
    # Five of ten were there after 5 min, and nine after 9.
    assert found == usual.Usual(300, 540, 10)
    assert usual.words(found) == "half within 5 min, nine of ten within 9 min (the last 10)"  # fmt: skip


def test_a_quick_check_says_nothing_of_the_whole_one(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ends(config, tmp_path / "shop", "check", "types", *[3] * 5)
    ends(config, tmp_path / "shop", "check", "whole", 900, 900)
    assert usual.usual("check", "whole", config=config) is None
    assert usual.usual("check", config=config) is None
    found = usual.usual("check", "types", config=config)
    assert found == usual.Usual(3, 3, 5)
    assert usual.words(found) == "half within 3 s, nine of ten within 3 s (the last 5)"
    assert usual.words(usual.Usual(59.4, 59.6, 5)) == "half within 59 s, nine of ten within 1 min (the last 5)"  # fmt: skip
    assert usual.words(usual.Usual(80 * 60, 125 * 60, 9)) == "half within 1 h 20 min, nine of ten within 2 h 5 min (the last 9)"  # fmt: skip


def test_what_did_not_finish_and_what_was_long_ago_do_not_count(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ends(config, tmp_path / "shop", "check", "whole", *[900] * 60)
    ends(config, tmp_path / "shop", "check", "whole", *[480] * usual.LAST)
    for _ in range(9):
        usual.took(config, tmp_path / "shop", ME, "check", "whole", 3, finished=False)
    for odd in (-5, float("inf"), float("nan"), 1e306):
        usual.took(config, tmp_path / "shop", ME, "check", "whole", odd)
    assert usual.usual("check", "whole", config=config) == usual.Usual(
        480, 480, usual.LAST
    )


def test_one_project_says_nothing_of_another(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    one, other = tmp_path / "one", tmp_path / "other"
    ends(config, one, "check", "whole", *[60] * 5)
    ends(config, other, "check", "whole", *[3600] * 5)
    assert usual.usual("check", "whole", workspace=one, config=config) == usual.Usual(
        60, 60, 5
    )
    assert usual.usual("check", "whole", workspace=other, config=config) == usual.Usual(3600, 3600, 5)  # fmt: skip


def test_a_store_that_cannot_be_read_is_no_answer(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    ends(config, tmp_path / "shop", "check", "whole", *[60] * 5)
    telemetry.db_path(config).write_bytes(b"no database at all" * 100)
    assert usual.usual("check", "whole", config=config) is None
    # And whoever is busy with something else is not held up by it.
    usual.took(config, tmp_path / "shop", ME, "check", "whole", 60)


def test_it_reads_only_its_own_rows(config: paths.HarnessPaths, tmp_path: Path) -> None:
    """The store has tens of thousands of other events, and a hook may ask."""
    ends(config, tmp_path / "shop", "check", "whole", *[60] * 5)
    with closing(sqlite3.connect(telemetry.db_path(config))) as db:
        plan = db.execute(f"EXPLAIN QUERY PLAN {usual.ASK}", (telemetry.TOOK, "check", "whole", "", "", 50)).fetchall()  # fmt: skip
    assert "USING INDEX events_kind_ts (kind=?)" in str(plan)


def test_all_repositories_of_a_project_are_one(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    for name in ("api", "web"):
        subprocess.run(
            ["git", "init", "-q", str(tmp_path / "group" / name)], check=True
        )
    ends(config, tmp_path / "group/api", "check", "whole", *[60] * 5)
    for asked in ("group", "group/api", "group/web"):
        found = usual.usual("check", "whole", workspace=tmp_path / asked, config=config)
        assert found == usual.Usual(60, 60, 5), asked
    # A checkout of one of them that lies somewhere else, as T3 makes it for a writer.
    git = "git", "-C", str(tmp_path / "group/api"), "-c", "user.name=a", "-c", "user.email=a@example.org"  # fmt: skip
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
    far = tmp_path / "far/api"
    subprocess.run([*git, "worktree", "add", "-q", "--detach", str(far)], check=True)
    assert usual.usual("check", "whole", workspace=far, config=config) == usual.Usual(60, 60, 5)  # fmt: skip


def test_neither_times_nor_what_hooks_count_take_room_from_each_other(
    config: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "MAX_ROWS", 100)
    monkeypatch.setattr(telemetry, "MAX_TOOK", 7)
    ends(config, tmp_path / "shop", "check", "whole", *[60] * 5)
    row = {"kind": "hook_text"}
    for _ in range(4):
        telemetry.record_many(config, tmp_path / "shop", ME, [row] * 250)

    def counted() -> dict[str, int]:
        telemetry.prune(config)
        with closing(sqlite3.connect(telemetry.db_path(config))) as db:
            return dict(db.execute("SELECT kind, count(*) FROM events GROUP BY kind"))

    assert counted() == {"took": 5, "hook_text": 100}
    ends(config, tmp_path / "shop", "check", "whole", *[30] * 6)
    assert counted() == {"took": 7, "hook_text": 100}
    # The oldest have gone.
    assert usual.usual("check", "whole", config=config) == usual.Usual(30, 60, 7)
    # Their age still ends them.
    telemetry.prune(config, now=int(time.time()) + 31 * 86_400)
    assert usual.usual("check", "whole", config=config) is None
