"""What a session waits for at its start: as little work as possible, and never without an answer."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import migration_map, migration_view, parity, paths, radar, sensors
from harness_core.errors import HarnessError
from harness_core.leak import repository

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")
SOURCE = Path(radar.__file__).parents[1]


def git(repo: Path, *args: str) -> str:
    own = ("-c", "user.name=t", "-c", "user.email=t@localhost")
    asked = ["git", *own, "-C", str(repo), *args]
    return subprocess.run(asked, check=True, capture_output=True, text=True).stdout


def migration(number: int, parent: str = "", after: str = "") -> str:
    down = repr(parent) if parent else "None"
    return f"revision = '{number:04}'\ndown_revision = {down}\n\n\ndef upgrade():\n    pass\n{after}"


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    """A repository with twenty migrations in one line."""
    repo = tmp_path / "home/Documents/shop"
    folder = repo / "alembic/versions"
    folder.mkdir(parents=True)
    git(repo, "init", "-qb", "main")
    for number in range(1, 21):
        parent = f"{number - 1:04}" if number > 1 else ""
        (folder / f"{number:04}_a.py").write_text(migration(number, parent))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    return repo


def kept(repo: Path) -> sensors.KnownHeaders:
    state = paths.resolve().state
    return lambda folder, oids: migration_view.headers(state, folder, oids)


def parsed(folder: Path, known: sensors.KnownHeaders | None) -> tuple[Any, list[str]]:
    seen: list[str] = []
    real = sensors.parse_alembic_source

    def counted(text: str, filename: str = "") -> Any:
        seen.append(filename)
        return real(text, filename)

    with patch.object(sensors, "parse_alembic_source", counted):
        return sensors.parse_alembic_dir(folder, known), seen


def new_one(folder: Path) -> None:
    (folder / "0021_new.py").write_text(migration(21, "0020"))


def changed(folder: Path) -> None:
    (folder / "0007_a.py").write_text(migration(7, "0005"))


def changed_and_staged(folder: Path) -> None:
    changed(folder)
    git(folder, "add", ".")


def changed_unseen(folder: Path) -> None:
    git(folder, "update-index", "--assume-unchanged", "0007_a.py")
    changed(folder)


def removed(folder: Path) -> None:
    (folder / "0020_a.py").unlink()


def computed(folder: Path) -> None:
    (folder / "0021_new.py").write_text("revision = f'{21}'\ndown_revision = '0020'\n")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "computed")


def torn(folder: Path) -> None:
    """In the middle of a merge it still says a number, but nobody can read what it follows."""
    (folder / "0021_new.py").write_text("<<<<<<< ours\n" + migration(21, "0020"))
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "torn")


def no_migration(folder: Path) -> None:
    (folder / "helpers.py").write_text("A = 1\n")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "helpers")


def nested(folder: Path) -> None:
    (folder / "old").mkdir()
    (folder / "old/0003_a.py").write_text(migration(3, "0099"))
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "old")


def nothing(_: Path) -> None:
    return


@pytest.mark.parametrize(
    ("state", "reads"),
    [
        (nothing, []),
        (new_one, ["0021_new.py"]),
        (changed, ["0007_a.py"]),
        (changed_and_staged, ["0007_a.py"]),
        (changed_unseen, ["0007_a.py"]),
        (removed, []),
        (computed, ["0021_new.py"]),
        (torn, ["0021_new.py"]),
        (no_migration, ["helpers.py"]),
        (nested, []),
    ],
)
def test_only_what_nobody_has_read_is_parsed(
    shop: Path, state: Callable[[Path], None], reads: list[str]
) -> None:
    folder = shop / "alembic/versions"
    config = paths.resolve()
    migration_map.of_workspace(config, shop)
    state(folder)
    if state in (computed, torn, no_migration, nested):
        migration_map.of_workspace(config, shop)
    whole, every = parsed(folder, None)
    quick, seen = parsed(folder, kept(shop))
    assert quick == whole
    assert seen == reads
    assert len(every) >= 19


def test_without_a_map_or_with_one_of_other_rules_everything_is_parsed(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = shop / "alembic/versions"
    assert len(parsed(folder, kept(shop))[1]) == 20
    migration_map.of_workspace(paths.resolve(), shop)
    assert parsed(folder, kept(shop))[1] == []
    with monkeypatch.context() as other:
        other.setattr(migration_view, "READER", "0-0.0")
        assert len(parsed(folder, kept(shop))[1]) == 20
    at = migration_view.store(paths.resolve().state, shop / ".git")
    at.write_bytes(b"no database at all, but long enough to look like one" * 40)
    assert len(parsed(folder, kept(shop))[1]) == 20


def test_whoever_writes_the_map_holds_up_no_session(shop: Path) -> None:
    folder = shop / "alembic/versions"
    config = paths.resolve()
    migration_map.of_workspace(config, shop)
    at = migration_view.store(config.state, shop / ".git")
    with migration_view.writing(config.state, at) as db:
        db.execute("DELETE FROM facts")
        began = time.monotonic()
        whole, _ = parsed(folder, kept(shop))
        assert time.monotonic() - began < 2
    assert len(whole.revisions) == 20


@pytest.mark.parametrize("trees", [1, 60])
def test_the_way_to_a_checkout_is_looked_at_once(tmp_path: Path, trees: int) -> None:
    repo = tmp_path / "shop"
    slots = repo / ".git/worktrees"
    slots.mkdir(parents=True)
    for number in range(trees):
        (slots / f"t{number}").mkdir()
    looked: list[str] = []
    real = os.lstat

    def counted(path: Any, **more: Any) -> os.stat_result:
        looked.append(str(path))
        return real(path, **more)

    with patch.object(os, "lstat", counted):
        parity.checked_checkout(repo, main=repo)
    # The slot itself and the three files in it. What leads there is the same for all.
    assert len([p for p in looked if p.startswith(f"{slots}/")]) == 4 * trees
    assert looked.count(str(tmp_path)) < 20


def test_a_checked_path_stays_a_checked_path(tmp_path: Path) -> None:
    real = tmp_path / "real/a/b"
    real.mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    assert parity.checked_path(real) == real
    assert parity.checked_path(real / "../b") == real
    assert parity.checked_path(real / "c", below=real, allow_missing=True) == real / "c"
    for path, below in (
        (tmp_path / "link/a", None),
        # It is looked at as it is written, before `..` is folded.
        (tmp_path / "link/../real", None),
        (tmp_path / "link/a", tmp_path),
        (tmp_path / "real/../link/a", tmp_path / "real"),
        (tmp_path / "real/none", tmp_path / "real"),
        # What is not in it at all gets the whole look.
        (tmp_path / "link/a", tmp_path / "real/a"),
    ):
        with pytest.raises(parity.UnsafeCheckout):
            parity.checked_path(path, below=below)


def start(cwd: Path, *before: str) -> tuple[str, list[str], str]:
    """A session start as a provider runs it, in a process of its own: what it says, and which of our modules it loaded."""
    code = (
        "import sys; sys.path.append(sys.argv[1]); from harness_core.radar import hook\n"
        + "\n".join(before)
        + "\nhook()\nprint('\\n' + ' '.join(sorted(m for m in sys.modules if m.startswith('harness'))))"
    )
    data = {"hook_event_name": "SessionStart", "session_id": "one", "cwd": str(cwd)}
    state = paths.resolve().state / "radar"
    argv = [sys.executable, "-I", "-S", "-B", "-c", code, str(SOURCE), "SessionStart"]
    done = subprocess.run(
        [*argv, str(state)],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    said, _, modules = done.stdout.strip().rpartition("\n")
    text = json.loads(said)["hookSpecificOutput"]["additionalContext"] if said else ""
    return text, modules.split(), done.stderr


def test_a_session_start_loads_what_it_uses(shop: Path) -> None:
    (shop / "alembic/versions/0021_new.py").write_text(migration(21, "0099"))
    (shop / ".harness.toml").write_text("[review]\n[ui]\n[verify]\n")
    text, modules, wrong = start(shop)
    assert not wrong
    assert "arch.alembic_multi_head" in text
    assert "harness_core.radar" in modules
    # Reviews, tickets, screens and releases have settings that are checked, and nothing else is needed of them.
    for unused in ("receipts", "work_scope", "candidate", "land", "routes"):
        assert f"harness_core.{unused}" not in modules


@pytest.mark.parametrize("somebody", [True, False])
def test_a_git_that_does_not_answer_costs_one_line_and_not_the_whole_brief(
    shop: Path, tmp_path: Path, somebody: bool
) -> None:
    if somebody:
        other = radar.Actor("two", "claude", True)
        radar.claim_paths(paths.resolve(), shop, other, ["a.py"])
    slow = tmp_path / "slow"
    slow.mkdir()
    (slow / "git").write_text("#!/bin/sh\nexec sleep 20\n")
    (slow / "git").chmod(0o755)
    began = time.monotonic()
    text, _, wrong = start(
        shop,
        "import os, harness_core.radar as r; r.START_S = 2",
        f"os.environ['PATH'] = {str(slow)!r} + ':' + os.environ['PATH']",
    )
    assert time.monotonic() - began < 15
    assert not wrong
    assert "Harness brief (shop): shop (not read)." in text
    assert "Git did not answer in time or failed for shop, so" in text
    assert "(0 dirty" not in text
    assert ("two (a.py)" in text) == somebody


def test_git_has_its_time_only_in_there(shop: Path) -> None:
    with repository.within(0):
        with pytest.raises(HarnessError) as refused:
            repository.git(shop, "status")
        assert refused.value.detail["reason"] == "timeout"
        with repository.within(60):
            assert repository.git(shop, "rev-parse", "HEAD")
        with pytest.raises(HarnessError):
            repository.git(shop, "status")
    assert repository.git(shop, "rev-parse", "HEAD")
