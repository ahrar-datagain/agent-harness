"""Two tests for test_on_disk.py, which runs them with their temporary files in memory. Not collected otherwise."""

import os
from pathlib import Path

import pytest


def _say(folder: Path) -> None:
    where = folder.stat().st_dev == os.stat(os.environ["VOLUME"]).st_dev
    with open(os.environ["SAID"], "a", encoding="utf-8") as said:
        said.write("memory\n" if where else "disk\n")


@pytest.mark.on_disk
def test_marked(tmp_path: Path) -> None:
    (tmp_path / "shut/below").mkdir(parents=True)
    (tmp_path / "shut").chmod(0o500)
    _say(tmp_path)


def test_other(tmp_path: Path) -> None:
    _say(tmp_path)
