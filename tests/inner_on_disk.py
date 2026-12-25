"""Tests for test_on_disk.py, which runs them with their temporary files in memory. Not collected otherwise."""

import os
from pathlib import Path

import pytest

from harness_core import colophon_tickets
from harness_core.skills import ownership


def _say(folder: Path) -> None:
    memory = folder.stat().st_dev == os.stat(os.environ["VOLUME"]).st_dev
    with open(os.environ["SAID"], "a", encoding="utf-8") as said:
        said.write(f"{'memory' if memory else 'disk'} {folder.parent}\n")


@pytest.mark.on_disk
def test_marked(tmp_path: Path) -> None:
    (tmp_path / "shut/below").mkdir(parents=True)
    (tmp_path / "shut").chmod(0o500)
    # Its own stand-in counts as one of this run there too.
    program = tmp_path / "colophon"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o700)
    assert colophon_tickets.resolve_binary(str(program))
    ownership.stable_identity(tmp_path)
    _say(tmp_path)


def test_other(tmp_path: Path) -> None:
    with pytest.raises(pytest.fail.Exception, match="needs the marker on_disk"):
        ownership.stable_identity(tmp_path)
    _say(tmp_path)
