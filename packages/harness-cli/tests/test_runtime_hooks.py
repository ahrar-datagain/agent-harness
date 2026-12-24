"""The active wheel runtime owns registrations, independently of the caller."""

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import paths
from harness_core.guard import codex


@pytest.fixture
def home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook_install: Callable[[Path, str], Path],
) -> Path:
    for key in list(os.environ):
        if key.startswith(("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    hook_install(tmp_path, "first")
    return tmp_path


def test_doctor_repairs_only_opted_in_hooks(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    hook_install: Callable[[Path, str], Path],
) -> None:
    assert harness_cli.main(["compact", "add", "--soft", "30000"]) == 0
    assert harness_cli.main(["scale", "add", "--agent", "claude"]) == 0
    active = hook_install(home, "current")
    (home / ".codex").mkdir()
    with patch.object(codex, "listing", return_value={"hooks": []}):
        assert harness_cli.main(["radar", "hooks", "add", "--agent", "codex"]) == 3
    codex_file = home / ".codex/hooks.json"
    before = codex_file.read_bytes(), codex_file.stat().st_ino
    capsys.readouterr()
    with patch.object(onboarding, "inspect", return_value=onboarding.Inspection()):
        rc = harness_cli.main(["doctor", "--json"])
        data = json.loads(capsys.readouterr().out)
        assert any(
            c["code"] == "hooks.compact.claude.runtime"
            and c["state"] == "fix"
            and "compact add" in c["next"]
            for c in data["checks"]
        ), data
        assert rc == 3
        assert harness_cli.main(["compact", "status"]) == 3
        capsys.readouterr()
        with patch.object(onboarding, "inspect", return_value=onboarding.Inspection()):
            rc = harness_cli.main(["doctor", "--fix", "--json"])
            report = json.loads(capsys.readouterr().out)
            assert rc == 0 and report["changes"], report
    settings = home / ".claude/settings.json"
    assert (codex_file.read_bytes(), codex_file.stat().st_ino) == before
    assert "agent-harness-radar" not in settings.read_text()
    assert str(active / "bin/python") in settings.read_text()
    assert (
        harness_cli.main(["compact", "status"]) == 0
        and "30,000" in capsys.readouterr().out
    )
    assert paths.resolve().home == home
    command = json.loads(settings.read_text())["hooks"]["PreCompact"][0]["hooks"][0][
        "command"
    ]
    result = subprocess.run(
        ["/bin/sh", "-c", command], input=b"{}", capture_output=True, timeout=6
    )
    assert result.returncode == 0 and not result.stderr


@pytest.mark.parametrize(
    "damage", ["interpreter", "module", "edited", "missing_launcher"]
)
def test_unrepairable_settings_are_preserved(home: Path, damage: str) -> None:
    from harness_cli import review_hooks

    assert harness_cli.main(["compact", "add"]) == 0
    file = home / ".claude/settings.json"
    if damage == "interpreter":
        (home / "first/bin/python").unlink()
    elif damage == "module":
        next(
            (home / "first/lib").glob("*/site-packages/harness_core/compact.py")
        ).unlink()
    elif damage == "edited":
        raw = json.loads(file.read_bytes())
        raw["hooks"]["PreCompact"][0]["hooks"][0]["command"] = (
            "echo foreign # agent-harness-compact-v1"
        )
        file.write_text(json.dumps(raw))
    else:
        (home / ".local/bin/harness").unlink()
    before = file.read_bytes()
    checks, changes = review_hooks.inspect_runtime_hooks(paths.resolve(), repair=True)
    assert not changes and file.read_bytes() == before
    assert len(checks) == 1 and checks[0].state in ("you", "unknown") and checks[0].next


def test_repair_does_not_enrol_other_profiles(
    home: Path, hook_install: Callable[[Path, str], Path]
) -> None:
    from harness_cli import review_hooks

    base = home / ".t3/userdata/providers/antigravity"
    first = base / "one/config"
    first.mkdir(parents=True)
    assert harness_cli.main(["radar", "hooks", "add", "--agent", "antigravity"]) == 0
    second = base / "two/config"
    second.mkdir(parents=True)
    hook_install(home, "second")
    config = paths.resolve()
    checks, changes = review_hooks.inspect_runtime_hooks(config)
    # The radar, and the waiting messages that come and go with it.
    assert not changes and [check.state for check in checks] == ["fix", "fix"]
    assert all(check.next.endswith("doctor --fix") for check in checks)
    checks, changes = review_hooks.inspect_runtime_hooks(config, repair=True)
    assert len(changes) == 2 and [check.state for check in checks] == ["ok", "ok"]
    assert not (second / "hooks.json").exists()
    contents = (first / "hooks.json").read_bytes()
    assert b"PreToolUse" not in contents and b"/second/bin/python" in contents
    assert review_hooks.inspect_runtime_hooks(config, repair=True)[1] == []
    assert contents == (first / "hooks.json").read_bytes()


def test_binding_preserves_installed_templates(home: Path) -> None:
    """Compare every bound definition to the original builder run inside the same venv."""
    from harness_cli import compact as cli_compact
    from harness_cli import review_hooks
    from harness_core import compact, scale

    cfg = paths.resolve()
    for family in ("radar", "scale"):
        runtime = review_hooks.installed_runtime(home, family)
        root = cfg.state / family
        for codex_home, acp in ((True, False), (False, False), (False, True)):
            for event in review_hooks.events_for(family, acp):
                spec = review_hooks.entry(family, event, root, codex_home, acp)
                with (
                    patch("sys.executable", runtime[0]),
                    patch.object(
                        scale,
                        "__file__",
                        str(Path(runtime[1]) / "harness_core/scale.py"),
                    ),
                ):
                    installed = review_hooks.entry(family, event, root, codex_home, acp)
                assert review_hooks.bind(spec, runtime) == installed
    runtime = review_hooks.installed_runtime(home, "compact")
    for event in compact.EVENTS:
        root = cfg.state / "compact"
        spec = cli_compact.entry(
            event, root, cli_compact.DEFAULTS, home / ".claude/projects"
        )
        with (
            patch("sys.executable", runtime[0]),
            patch.object(
                compact, "__file__", str(Path(runtime[1]) / "harness_core/compact.py")
            ),
        ):
            installed = cli_compact.entry(
                event, root, cli_compact.DEFAULTS, home / ".claude/projects"
            )
        assert review_hooks.bind(spec, runtime) == installed


def test_remove_refuses_replaced_checkpoint_directory(home: Path) -> None:
    assert harness_cli.main(["compact", "add"]) == 0
    state = paths.resolve().state / "compact"
    settings = home / ".claude/settings.json"
    before = settings.read_bytes()
    target = home / "foreign"
    target.mkdir()
    (target / "keep").write_text("protected")
    (state / "sessions").symlink_to(target)
    assert harness_cli.main(["compact", "remove"]) == 3
    assert settings.read_bytes() == before
    assert (target / "keep").read_text() == "protected"
