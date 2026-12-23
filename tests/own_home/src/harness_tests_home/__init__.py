"""Pytest does not begin in this environment with the real folders of the person who runs it.

The root conftest.py gives a run a home of its own before the first test file is imported. A copy of the
project may lack that file, and `--noconftest` leaves it out. The environment is what every such run still
needs, so the check is a part of it. `required_plugins` in pyproject.toml refuses an environment without it.
"""

import os
import pwd

import pytest

# Where the harness and T3 keep what is real, each with the variable that names another place.
_FOLDERS = {
    "XDG_CONFIG_HOME": ".config",
    "XDG_STATE_HOME": ".local/state",
    "XDG_DATA_HOME": ".local/share",
    "T3CODE_HOME": ".t3",
}


@pytest.hookimpl(tryfirst=True)
def pytest_collection() -> None:
    """The first moment after every conftest.py was set up, and the last before a test file is imported."""
    real = pwd.getpwuid(os.geteuid()).pw_dir
    home = os.environ.get("HOME") or real
    used = {home: real} | {
        os.environ.get(name) or f"{home}/{folder}": f"{real}/{folder}"
        for name, folder in _FOLDERS.items()
    }
    for named, folder in used.items():
        if os.path.realpath(named) == os.path.realpath(folder):
            raise pytest.UsageError(
                f"these tests would use {named}, which is real. Nothing was run. The conftest.py at the top "
                "of the project gives them folders of their own: run them there, without --noconftest."
            )
