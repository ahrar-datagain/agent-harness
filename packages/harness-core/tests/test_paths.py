"""Paths on Linux and macOS, with and without the XDG variables. Every home is a tmp_path folder.

There is no Mac in CI: the macOS layout is tested with the platform given as ``darwin``, which is what `resolve` and
`root_tier` branch on.
"""

import os
import pwd
import sys
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.errors import HarnessError, relativise

XDG_VARS = (
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
)


def env_for(home: Path, **extra: str) -> dict[str, str]:
    return {"HOME": str(home), **extra}


def code_of(action: object) -> str:
    assert callable(action)
    with pytest.raises(HarnessError) as caught:
        action()
    return caught.value.code


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_defaults_without_xdg(tmp_path: Path, platform: str) -> None:
    home = tmp_path / "home"
    harness = paths.resolve(env_for(home), platform=platform)
    assert harness.platform == platform
    assert harness.config == home / ".config" / "agent-harness"
    assert harness.state == home / ".local" / "state" / "agent-harness"
    assert harness.data == home / ".local" / "share" / "agent-harness"
    assert harness.cache == home / ".cache" / "agent-harness"
    assert harness.runtime is None
    assert code_of(harness.require_runtime) == "paths_runtime_dir_unset"


def test_xdg_variables_are_honoured(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = env_for(home, **{var: str(tmp_path / var.lower()) for var in XDG_VARS})
    for platform in ("linux", "darwin"):
        harness = paths.resolve(env, platform=platform)
        assert harness.config == tmp_path / "xdg_config_home" / "agent-harness"
        assert harness.state == tmp_path / "xdg_state_home" / "agent-harness"
        assert harness.data == tmp_path / "xdg_data_home" / "agent-harness"
        assert harness.cache == tmp_path / "xdg_cache_home" / "agent-harness"
        assert harness.runtime == tmp_path / "xdg_runtime_dir" / "agent-harness"


def test_empty_means_default_relative_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    harness = paths.resolve(env_for(home, XDG_STATE_HOME=""), platform="linux")
    assert harness.state == home / ".local" / "state" / "agent-harness"
    for var in XDG_VARS:
        with pytest.raises(HarnessError) as caught:
            paths.resolve(env_for(home, **{var: "relative/dir"}), platform="linux")
        assert caught.value.code == "paths_env_relative"
        assert caught.value.detail == {"var": var}


def test_macos_runtime_falls_to_tmpdir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    harness = paths.resolve(
        env_for(home, TMPDIR=str(tmp_path / "T")), platform="darwin"
    )
    assert harness.runtime == tmp_path / "T" / "agent-harness"
    linux = paths.resolve(env_for(home, TMPDIR=str(tmp_path / "T")), platform="linux")
    assert linux.runtime is None
    assert (
        code_of(lambda: paths.resolve(env_for(home, TMPDIR="T"), platform="darwin"))
        == "paths_env_relative"
    )


def test_home_and_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    assert (
        paths.resolve(env_for(home), state_dir="~/state-here").state
        == home / "state-here"
    )
    assert paths.resolve(env_for(home), state_dir="~").state == home
    assert (
        paths.resolve(env_for(home), state_dir=str(tmp_path / "s")).state
        == tmp_path / "s"
    )
    assert (
        code_of(lambda: paths.resolve(env_for(home), state_dir="state"))
        == "paths_state_dir_relative"
    )
    assert (
        code_of(lambda: paths.resolve(env_for(home), state_dir="~other/x"))
        == "paths_state_dir_relative"
    )
    assert code_of(lambda: paths.resolve({"HOME": "relative"})) == "paths_home_unset"

    class Entry:
        pw_dir = str(tmp_path / "from-passwd")

    def found(uid: int) -> Entry:
        return Entry()

    monkeypatch.setattr(pwd, "getpwuid", found)
    assert paths.resolve({}).home == tmp_path / "from-passwd"

    def missing(uid: int) -> Entry:
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", missing)
    assert code_of(lambda: paths.resolve({})) == "paths_home_unset"
    assert (
        code_of(lambda: paths.resolve(env_for(home), platform="win32"))
        == "paths_platform_unsupported"
    )


def test_named_paths(tmp_path: Path) -> None:
    home = tmp_path / "home"
    harness = paths.resolve(env_for(home), platform="linux")
    state, config, data = harness.state, harness.config, harness.data
    assert harness.user_toml == config / "user.toml"
    assert harness.host_toml == config / "host.toml"
    assert harness.leak_denylist == config / "leak-denylist.txt"
    assert harness.leak_denylist_sealed == config / "leak-denylist.sealed"
    assert harness.tickets_key == config / "keys" / "tickets-agent"
    assert harness.anchor_dir == config / "anchor"
    assert harness.project_config_dir("acme") == config / "projects" / "acme"
    assert harness.journal_session_dir("s-1") == state / "journal" / "s-1"
    assert harness.checkpoint_dir("s-1") == state / "checkpoints" / "s-1"
    assert harness.triggers_dir == state / "triggers"
    assert harness.leak_seen_db == state / "leak" / "seen.sqlite"
    assert harness.policy_proposals_dir == state / "policy" / "proposals"
    assert harness.outbox_db == state / "outbox.sqlite3"
    assert harness.install_manifest == state / "install" / "manifest.json"
    assert harness.onboard_state == state / "onboard" / "state.json"
    assert harness.salt_file == state / "salt"
    assert harness.agentd_socket == state / "agentd.sock"
    assert harness.guard_socket_user == state / "guard.sock"
    assert harness.release_dir("1.2.3") == data / "1.2.3"
    assert harness.user_guard_client == data / "bin" / "harness-guard"
    assert harness.skill_releases_dir == data / "skill-releases"
    assert harness.skill_release_records_dir == state / "skills-release"
    assert harness.skill_revisions_dir == data / "skill-revisions"


def test_safe_names() -> None:
    for good in ("s-1", "0b0a7f6e-1111-2222-3333-444455556666", "a.b_c-d", "x" * 128):
        assert paths.safe_name(good, what="session") == good
    for bad in (
        "",
        ".",
        "..",
        "../x",
        "a/b",
        "-dash",
        ".hidden",
        "x" * 129,
        "a b",
        "a\nb",
        5,
    ):
        with pytest.raises(HarnessError) as caught:
            paths.safe_name(bad, what="session")  # pyright: ignore[reportArgumentType]
        assert caught.value.code == "paths_name_invalid"
        assert caught.value.detail == {"what": "session"}


def test_root_tier_per_platform() -> None:
    linux = paths.root_tier("example", platform="linux")
    assert linux.opt == Path("/opt/agent-harness")
    assert linux.opt_bin == Path("/opt/agent-harness/bin")
    assert linux.guard_conf == Path("/etc/agent-harness/guard.conf")
    assert linux.anchor == Path("/etc/agent-harness/example")
    assert linux.guardd_state == Path("/var/lib/agent-harness/example")
    assert linux.guard_socket == Path("/run/agent-harness/guard.sock")
    mac = paths.root_tier("example", platform="darwin")
    assert mac.guardd_state == Path(
        "/Library/Application Support/AgentHarness/state/example"
    )
    assert mac.guard_socket == Path("/var/run/agent-harness/guard.sock")
    assert mac.anchor == linux.anchor
    with pytest.raises(HarnessError):
        paths.root_tier("../etc", platform="linux")


def test_socket_path_limits() -> None:
    paths.check_socket_path(
        "/" + "a" * 106, platform="linux"
    )  # 107 bytes + NUL fits 108
    with pytest.raises(HarnessError) as caught:
        paths.check_socket_path("/" + "a" * 107, platform="linux")
    assert caught.value.code == "paths_socket_too_long"
    assert caught.value.detail == {"len": 108, "max": 107}
    paths.check_socket_path("/" + "a" * 102, platform="darwin")
    with pytest.raises(HarnessError):
        paths.check_socket_path("/" + "a" * 103, platform="darwin")


def test_roots_relativise_harness_dirs_and_projects(tmp_path: Path) -> None:
    home = tmp_path / "home"
    project = home / "work" / "acme"
    harness = paths.resolve(
        env_for(home, XDG_RUNTIME_DIR=str(tmp_path / "run")), platform="linux"
    )
    roots = harness.roots({"acme": project})
    assert relativise(
        harness.journal_session_dir("s-1") / "2025-01-01.jsonl", roots
    ) == ("$STATE/journal/s-1/2025-01-01.jsonl")
    assert relativise(harness.user_toml, roots) == "$CONFIG/user.toml"
    assert relativise(harness.require_runtime() / "x", roots) == "$RUNTIME/x"
    assert relativise(project / "docs" / "brief.md", roots) == "acme:docs/brief.md"
    assert relativise(home / "notes.txt", roots) == "$HOME/notes.txt"
    with pytest.raises(HarnessError):
        harness.roots({"bad name": project})


def test_ensure_dirs_create_0700(tmp_path: Path) -> None:
    home = tmp_path / "home"
    harness = paths.resolve(env_for(home), platform="linux")
    made = harness.ensure_state_dir(harness.journal_session_dir("s-1"))
    assert made.is_dir()
    for directory in (harness.state, harness.journal_dir, made):
        assert directory.stat().st_mode & 0o777 == 0o700
    harness.ensure_config_dir(harness.keys_dir)
    assert harness.keys_dir.stat().st_mode & 0o777 == 0o700
    assert os.listdir(home) == [".local", ".config"] or sorted(os.listdir(home)) == [
        ".config",
        ".local",
    ]


def test_macos_layout_with_a_monkeypatched_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No Mac in CI: sys.platform is patched to darwin, and the default (no platform argument) path is taken."""
    monkeypatch.setattr(sys, "platform", "darwin")
    for var in XDG_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "T"))
    harness = paths.resolve()
    assert harness.platform == "darwin"
    assert harness.config == tmp_path / "home" / ".config" / "agent-harness"
    assert harness.runtime == tmp_path / "T" / "agent-harness"
    assert paths.root_tier("example").guard_socket == Path(
        "/var/run/agent-harness/guard.sock"
    )
    with pytest.raises(HarnessError):
        paths.check_socket_path("/" + "a" * 103)
