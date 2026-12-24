"""Isolate installer tests from the user's stable runtime."""

import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_core import compact


def activate(home: Path, name: str) -> Path:
    prefix = home / name
    binary = prefix / "bin"
    binary.mkdir(parents=True)
    (binary / "python").symlink_to(sys.executable)
    launcher = binary / "harness"
    launcher.write_text(f"#!{binary}/python\n")
    launcher.chmod(0o700)
    library = (
        prefix
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
        / "harness_core"
    )
    shutil.copytree(
        Path(compact.__file__).parent,
        library,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    link = home / ".local/bin/harness"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(launcher)
    return prefix


@pytest.fixture
def hook_install() -> Callable[[Path, str], Path]:
    return activate
