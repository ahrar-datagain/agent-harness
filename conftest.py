"""Run the repository suite in a private environment, including nested conftests."""

import os
import shlex
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from harness_core import suite_home
from harness_core.actor import AGENT_ENVIRONMENT

_INPUTS = pytest.StashKey[suite_home.Inputs]()
# Only these cases may request machine inputs. Parametrizations share the same grant.
_RESOURCES = {
    "packages/harness-cli/tests/test_release_check.py::test_isolated_wheels_and_resource_shadow": "wheels",
    "tests/test_harness_v33.py::test_real_sandboxed_chrome_walkthrough_calibrated_red_and_green_e2e": "browser",
    "tests/test_harness_v33.py::test_claude_fable_r6_live_chrome_bare_route_and_query_strip": "browser",
    "tests/test_ui_visual_proof.py::test_real_browser_capture_side_by_side_auth_redirect_console_err_and_tamper_gate": "browser",
    "tests/test_ui_visual_proof.py::test_real_browser_redirects_spec_403_and_distinct_route_slugs": "browser",
    "tests/test_walkthrough_origins.py::test_configured_absolute_version_url": "browser",
    "tests/test_walkthrough_origins.py::test_unlisted_version_cannot_grant_itself_trust": "browser",
    "tests/test_walkthrough_origins.py::test_response_header_origin": "browser",
    "tests/test_walkthrough_origins.py::test_override_cannot_certify_a_policy_deployment": "browser",
}


def pytest_addoption(pluginmanager: pytest.PytestPluginManager) -> None:
    config = pluginmanager.get_plugin("pytestconfig")
    assert isinstance(config, pytest.Config)
    if (inputs := suite_home.entered()) is not None:
        config.stash[_INPUTS] = inputs
        return
    # harness check already started this interpreter with its own temporary
    # home, cache and observer. Re-exec would discard its single-use event pipe.
    nonce = os.environ.get("HARNESS_EVENTS_NONCE")
    if nonce and pluginmanager.hasplugin("_local_check_" + nonce):
        return

    # An unwrapped pytest has already started its own interpreter and plugins.
    # Restart at the first root hook, before loading descendants or collecting.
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
    config.addinivalue_line("markers", "suite_resource(name): reviewed test input")
    if not os.environ.get("TMPDIR"):
        raise pytest.UsageError(
            "The test runner must supply a private TMPDIR before startup."
        )
    # Pytest recursively deletes this directory before first use.
    base = config.getoption("basetemp")
    if base and Path(base) != Path.home().parent / "cases":
        raise pytest.UsageError(
            "Remove --basetemp. The launcher owns the test directory."
        )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        name = _RESOURCES.get(item.nodeid.partition("[")[0])
        if item.get_closest_marker("suite_resource"):
            raise pytest.UsageError(
                f"Unreviewed suite resource marker on {item.nodeid}"
            )
        if name:
            item.add_marker(pytest.mark.suite_resource(name))


def _provide(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = request.node.get_closest_marker("suite_resource")
    if not marker:
        return
    inputs = request.config.stash.get(_INPUTS, suite_home.Inputs())
    if marker.args == ("browser",):
        if inputs.browser_module and inputs.chrome_bin:
            monkeypatch.setenv("HARNESS_PLAYWRIGHT_MODULE", str(inputs.browser_module))
            monkeypatch.setenv("HARNESS_CHROME_BIN", str(inputs.chrome_bin))
            return
        needed = "--browser-module and --chrome-bin"
    else:
        if inputs.wheel_cache:
            private = Path.home() / "uv"
            suite_home.copy_wheel_cache(inputs.wheel_cache, private)
            monkeypatch.setenv("UV_CACHE_DIR", str(private))
            return
        needed = "--wheel-cache"
    reason = f"This test needs {needed} on the suite launcher."
    if os.environ.get("CI", "").lower() in ("1", "true"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


@pytest.fixture(autouse=True)
def isolated_agent_environment(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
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
        local = suite_home.directories(Path(raw))
        for key, value in local.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(tempfile, "tempdir", local["TMPDIR"])
        _provide(request, monkeypatch)
        yield
