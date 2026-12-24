"""CLI integration tests for Track B: radar, brief, land-check, doctor anywhere, and t3-sync."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path

import pytest

import harness_cli
from harness_cli import t3_sync
from harness_core import files, paths, skills


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)


@pytest.fixture
def isolated_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hook_install: Callable[[Path, str], Path],
) -> Path:
    base = tmp_path / "home"
    base.mkdir()
    for key in list(os.environ):
        if key.startswith(
            ("XDG_", "CODEX_", "CLAUDE_", "T3CODE_", "ANTIGRAVITY_", "HARNESS_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setenv("T3CODE_THREAD_ID", "cli-thread-1")
    hook_install(base, "runtime")
    return base


def test_help_groups_core_and_compat_commands(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = harness_cli.main(["--help"])
    out, err = capsys.readouterr()
    assert rc == 0 and not err
    assert "Core autonomous workflow:" in out
    for cmd in ("radar", "brief", "land-check", "t3-sync", "team", "leak", "creds"):
        assert cmd in out
    assert "Compatibility / opt-in:" in out


def test_cli_radar_brief_land_check_and_hooks(
    isolated_home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    _init_git(ws)
    (ws / "service.py").write_text("def ok():\n    return 1\n")

    # Claim + status + brief + land-check via CLI
    assert (
        harness_cli.main(
            [
                "radar",
                "--workspace",
                str(ws),
                "--json",
                "claim",
                "service.py",
                "--goal",
                "Fix API",
            ]
        )
        == 0
    )
    claim_out = json.loads(capsys.readouterr().out)
    assert claim_out["claimed"] == ["service.py"] and claim_out["collisions"] == []

    assert harness_cli.main(["radar", "--workspace", str(ws), "--json", "status"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["claimed_count"] == 1

    assert harness_cli.main(["brief", "--workspace", str(ws)]) == 0
    brief_out = capsys.readouterr().out
    assert "Harness brief (ws):" in brief_out

    assert harness_cli.main(["land-check", "--workspace", str(ws), "--json"]) == 0
    land_out = json.loads(capsys.readouterr().out)
    assert (
        land_out["ok"] is True and land_out["safe_git_add"] == "git add -- service.py"
    )

    # Second thread collides on claim & land-check
    monkeypatch.setenv("T3CODE_THREAD_ID", "cli-thread-2")
    assert (
        harness_cli.main(["radar", "--workspace", str(ws), "claim", "service.py"]) == 3
    )
    assert "cli-thread-1" in capsys.readouterr().out

    assert harness_cli.main(["land-check", "--workspace", str(ws), "service.py"]) == 3
    assert "[collision]" in capsys.readouterr().out

    # Advisory radar hooks register ONLY non-blocking events (zero PreToolUse!) on Antigravity
    agy_hooks = (
        isolated_home / ".t3/userdata/providers/antigravity/demo/config/hooks.json"
    )
    agy_hooks.parent.mkdir(parents=True)
    assert harness_cli.main(["radar", "hooks", "add", "--agent", "antigravity"]) == 0
    capsys.readouterr()
    registered = json.loads(agy_hooks.read_bytes())
    assert "PreToolUse" not in json.dumps(registered)
    assert "agent-harness-radar-v1-SessionStart" in registered
    assert "agent-harness-radar-v1-PostToolUse" in registered
    assert "agent-harness-radar-v1-PreInvocation" in registered
    assert harness_cli.main(["radar", "hooks", "status", "--agent", "antigravity"]) == 0
    capsys.readouterr()
    assert harness_cli.main(["radar", "hooks", "remove", "--agent", "antigravity"]) == 0
    capsys.readouterr()

    # Codex radar hooks include SessionEnd + clean statusMessage labels and zero PreToolUse.
    codex_dir = isolated_home / ".codex"
    codex_dir.mkdir()
    assert (
        harness_cli.main(["radar", "hooks", "add", "--agent", "codex", "--dry-run"])
        == 0
    )
    codex_dry = capsys.readouterr().out
    assert "SessionEnd would register" in codex_dry
    assert "Agent Harness radar (PostToolUse)" in codex_dry
    assert "Agent Harness radar (SessionStart)" in codex_dry
    assert "Agent Harness radar (SessionEnd)" in codex_dry
    assert "PreToolUse" not in codex_dry


def test_doctor_pin_checkout_no_guard_nag_and_t3_bridge_check(
    isolated_home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = isolated_home / "bin"
    bin_dir.mkdir()
    t3_bin = bin_dir / "t3"
    t3_bin.write_text("#!/bin/sh\necho 't3 v0.1.17'\n")
    t3_bin.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    (isolated_home / ".t3").mkdir()

    # Create a minimal valid checkout
    checkout = tmp_path / "agent-harness"
    (checkout / "packages/harness-cli").mkdir(parents=True)
    (checkout / "packages/harness-core").mkdir()
    (checkout / "pyproject.toml").touch()
    (checkout / "skills/demo").mkdir(parents=True)
    (checkout / "skills/demo/SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill.\n---\n# Demo\n"
    )
    (checkout / "skills/manifest.json").write_bytes(
        skills.build_manifest(checkout, harness_version=version("harness-core"))
    )

    # Pin the checkout via onboard --pin-checkout, then chdir away to an unrelated directory!
    monkeypatch.chdir(checkout)
    harness_cli.main(["onboard", "--pin-checkout", "--json"])
    capsys.readouterr()

    unrelated = tmp_path / "somewhere-else"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)

    # Create a stale delivery binding (0.1.16 vs installed 0.1.17 -> major.minor match? Use 0.2.0 to trigger drift!)
    cfg = paths.resolve()
    bundle_bytes = b"export default {};\n"
    digest = hashlib.sha256(bundle_bytes).hexdigest()
    bundle_dir = files.ensure_private_dir(
        cfg.data / "t3-client" / digest, base=cfg.data
    )
    files.atomic_write(bundle_dir / "deliver.mjs", bundle_bytes)
    binding_dir = cfg.ensure_config_dir(cfg.config / "delivery/teams")
    files.atomic_write(
        binding_dir / "sample.json",
        (
            json.dumps(
                {
                    "workspace": str(unrelated),
                    "projectId": "p1",
                    "protocol": "team-v1",
                    "digest": digest,
                    "version": "0.2.0",
                }
            )
            + "\n"
        ).encode(),
    )

    # doctor works from unrelated cwd, does NOT nag for `harness guard show`, and catches T3 bridge drift!
    rc = harness_cli.main(["doctor", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert rc == 3
    codes = {c["code"]: c for c in data["checks"]}
    assert "checkout.found" in codes
    assert all("guard show" not in (c["next"] or "") for c in data["checks"])
    assert codes["t3.delivery_bridge"]["state"] == "fix"

    # t3-sync --check reports drift (exit 3), then passes (exit 0) when binding matches 0.1.17 and T3 answers.
    assert harness_cli.main(["t3-sync", "--check", "--json"]) == 3
    sync_bad = json.loads(capsys.readouterr().out)
    assert (
        sync_bad["ok"] is False and sync_bad["bindings"][0]["status"] == "stale_version"
    )

    files.atomic_write(
        binding_dir / "sample.json",
        (
            json.dumps(
                {
                    "workspace": str(unrelated),
                    "projectId": "p1",
                    "protocol": "team-v1",
                    "digest": digest,
                    "version": "0.1.17",
                }
            )
            + "\n"
        ).encode(),
    )
    assert harness_cli.main(["t3-sync", "--check", "--json"]) == 3
    silent = json.loads(capsys.readouterr().out)
    assert silent["bindings"][0]["status"] == "no_answer"

    def answers(*_: object) -> bool:
        return True

    monkeypatch.setattr(t3_sync, "_answers", answers)
    assert harness_cli.main(["t3-sync", "--check", "--json"]) == 0
    sync_ok = json.loads(capsys.readouterr().out)
    assert sync_ok["ok"] is True
