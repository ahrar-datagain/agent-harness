"""Run the repository suite in a private environment, including nested conftests."""

import os
import shlex
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from harness_core.actor import AGENT_ENVIRONMENT
from harness_evidence import suite


def pytest_addoption(pluginmanager: pytest.PytestPluginManager) -> None:
    if suite.entered():
        return
    # harness check already started this interpreter with its own temporary
    # home, cache and observer. Re-exec would discard its single-use event pipe.
    nonce = os.environ.get("HARNESS_EVENTS_NONCE")
    if nonce and pluginmanager.hasplugin("_local_check_" + nonce):
        return

    # An unwrapped pytest has already started its own interpreter and plugins.
    # Restart at the first root hook, before loading descendants or collecting.
    config = pluginmanager.get_plugin("pytestconfig")
    assert isinstance(config, pytest.Config)
    args = list(config.invocation_params.args)
    command = [sys.executable, "-I", "-m", "harness_evidence.suite"]
    original = sys.orig_argv[1:]
    prefix = original[: len(original) - len(args)]
    if (
        not prefix
        or (
            prefix[-2:] != ["-m", "pytest"]
            and Path(prefix[-1]).name not in ("pytest", "py.test")
        )
        or original != prefix + args
        or sys.gettrace() is not None
    ):
        retry = shlex.join([*command, "--", sys.executable, "-m", "pytest", *args])
        raise pytest.UsageError(f"Cannot restart this pytest host safely. Run {retry}")

    # The progress plugin has already consumed and closed inheritance on its FD.
    plugin = pluginmanager.get_plugin("harness_mapped_pytest")
    if plugin is not None:
        fd = getattr(plugin, "_fd")
        os.set_inheritable(fd, True)
        command.extend(["--progress-fd", str(fd)])
    capture = pluginmanager.get_plugin("capturemanager")
    if capture is not None:
        capture.suspend_global_capture(in_=True)
    os.execv(sys.executable, [*command, "--", sys.executable, *original])


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Pytest recursively deletes this directory before first use.
    base = config.getoption("basetemp")
    if base and Path(base) != Path.home().parent / "cases":
        raise pytest.UsageError(
            "Remove --basetemp. The launcher owns the test directory."
        )


@pytest.fixture(autouse=True)
def isolated_agent_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Keep the home separate from tmp_path. Many tests make that directory a
    # Git repository or deliberately replace HOME while exercising the CLI.
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as raw:
        for key in tuple(os.environ):
            if key in AGENT_ENVIRONMENT or key.startswith(
                (
                    "XDG_",
                    "T3CODE_",
                    "CODEX_",
                    "CLAUDE_",
                    "ANTIGRAVITY_",
                    "HARNESS_",
                    "GIT_",
                )
            ):
                monkeypatch.delenv(key)
        local = suite.directories(Path(raw))
        for key, value in local.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(tempfile, "tempdir", local["TMPDIR"])
        yield
