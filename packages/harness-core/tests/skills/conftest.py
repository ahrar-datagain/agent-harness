"""Synthetic release and installation. No provider settings are consulted."""

from collections.abc import Callable
from itertools import count
from pathlib import Path

import pytest

from harness_core.clock import ManualClock
from harness_core.skills import Snapshot, snapshot


def pytest_itemcollected(item: pytest.Item) -> None:
    """Placing a skill is proven only where a volume gives the number of a removed file again. One in memory never does."""
    # This one moves things into a second folder of pytest's, so both have to lie on the same volume.
    if item.path.name != "test_tree_below.py":
        item.add_marker("on_disk")


@pytest.fixture
def calibrate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Snapshot], None]:
    """Keep the real ctime probe, charging its budget per write across preemption."""

    def measure(cache: Snapshot) -> None:
        with monkeypatch.context() as patch:
            clock = ManualClock(0)
            patch.setattr(clock, "monotonic_ns", count(0, 100).__next__)
            patch.setattr(snapshot, "SYSTEM", clock)
            assert cache.calibrate(tmp_path) is not None

    return measure


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "release"
    skill = root / "skills/example"
    (skill / "references").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: example\ndescription: Read the note\n---\n[Note](references/note.md)\n"
    )
    (skill / "references/note.md").write_text("Write an example.\n")
    return root
