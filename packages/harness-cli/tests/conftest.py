"""Isolate installer tests from the user's stable runtime."""

import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_core import compact

# They place skills, and that is proven only where a volume gives the number of a removed file again. One in memory
# never does. Three of them exchange files and are stopped in the middle, which is worth more on the disk that they use.
ON_DISK = (
    "test_closed_bundle.py",
    "test_compact.py",
    "test_guard.py",
    "test_onboarding.py",
    "test_one_writer.py",
    "test_release_placements.py",
    "test_rules.py",
    "test_scale.py",
    "test_skill_authoring.py",
    "test_skills_",
)


def pytest_itemcollected(item: pytest.Item) -> None:
    if item.path.name.startswith(ON_DISK):
        item.add_marker("on_disk")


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
