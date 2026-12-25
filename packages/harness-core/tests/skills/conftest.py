"""Synthetic release and installation. No provider settings are consulted."""

from pathlib import Path

import pytest


def pytest_itemcollected(item: pytest.Item) -> None:
    """Placing a skill is proven only where a volume gives the number of a removed file again. One in memory never does."""
    item.add_marker("on_disk")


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
