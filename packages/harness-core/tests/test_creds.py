"""Scoped credential vault tests: sealed storage, reference pointers, 90-day expiry, zero leaks."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from harness_core import clock, creds, paths
from harness_core.errors import HarnessError


@pytest.fixture
def vault_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    config = tmp_path / "config"
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    return paths.resolve()


def test_sealed_put_exec_permissions_tamper_and_zero_leak(
    vault_paths: paths.HarnessPaths, tmp_path: Path
) -> None:
    timer = clock.ManualClock(1_800_000_000 * 10**9)
    secret = b"s3cr3t-example-token-987654"
    meta = creds.put(
        vault_paths,
        "acme-api",
        scope="acme",
        label="Example API token",
        secret_bytes=secret,
        backend="openssl-sealed",
        timer=timer,
    )
    assert meta["name"] == "acme-api"
    assert meta["backend"] == "openssl-sealed"
    assert meta["ttl_days"] == creds.DEFAULT_TTL_DAYS
    assert secret.decode() not in json.dumps(meta)

    key_file = vault_paths.keys_dir / "creds-vault.key"
    assert stat.S_IMODE(key_file.lstat().st_mode) == 0o600
    blobs = list((vault_paths.state / "creds" / "blobs").glob("*.enc"))
    assert len(blobs) == 1
    assert stat.S_IMODE(blobs[0].lstat().st_mode) == 0o600
    assert secret not in blobs[0].read_bytes()

    index_file = vault_paths.state / "creds" / "index.json"
    assert stat.S_IMODE(index_file.lstat().st_mode) == 0o600
    assert secret not in index_file.read_bytes()

    check = creds.has(vault_paths, "acme-api", timer=timer)
    assert check["exists"] is True
    assert secret.decode() not in json.dumps(check)

    listed = creds.list_all(vault_paths, scope="acme", timer=timer)
    assert [e["name"] for e in listed["credentials"]] == ["acme-api"]
    assert secret.decode() not in json.dumps(listed)

    # Inject via ephemeral 0600 file and verify cleanup + last_used_at update.
    timer.set((1_800_000_000 + 3600) * 10**9)
    marker_file = tmp_path / "observed.txt"
    code = (
        "import os, pathlib, stat; "
        "p = pathlib.Path(os.environ['CREDS_PATH']); "
        "mode = oct(stat.S_IMODE(p.lstat().st_mode)); "
        "val = p.read_text(); "
        f"pathlib.Path({str(marker_file)!r}).write_text(str(p) + '|' + mode + '|' + val)"
    )
    rc = creds.exec_with_credential(
        vault_paths,
        "acme-api",
        [sys.executable, "-c", code],
        file_env="CREDS_PATH",
        timer=timer,
    )
    assert rc == 0
    observed_path, observed_mode, observed_val = marker_file.read_text().split("|", 2)
    assert observed_mode == "0o600"
    assert observed_val == secret.decode()
    assert not os.path.lexists(observed_path)

    # Also cleans up ephemeral file when child fails with non-zero exit code.
    fail_marker = tmp_path / "fail_path.txt"
    rc_fail = creds.exec_with_credential(
        vault_paths,
        "acme-api",
        [
            sys.executable,
            "-c",
            f"import os, pathlib, sys; pathlib.Path({str(fail_marker)!r}).write_text(os.environ['CREDS_PATH']); sys.exit(7)",
        ],
        file_env="CREDS_PATH",
        timer=timer,
    )
    assert rc_fail == 7
    assert not os.path.lexists(fail_marker.read_text())

    # Env injection path works without printing secret.
    env_marker = tmp_path / "env_ok.txt"
    rc_env = creds.exec_with_credential(
        vault_paths,
        "acme-api",
        [
            sys.executable,
            "-c",
            f"import os, pathlib; pathlib.Path({str(env_marker)!r}).write_text(str(os.environ['API_TOK'] == {secret.decode()!r}))",
        ],
        env_var="API_TOK",
        timer=timer,
    )
    assert rc_env == 0
    assert env_marker.read_text() == "True"

    # Tampering with MAC is rejected loudly.
    raw = json.loads(blobs[0].read_text())
    raw["mac"] = "0" * 64
    blobs[0].write_text(json.dumps(raw))
    with pytest.raises(HarnessError, match="creds_corrupt"):
        creds.exec_with_credential(
            vault_paths,
            "acme-api",
            [sys.executable, "-c", "pass"],
            env_var="API_TOK",
            timer=timer,
        )


def test_inactivity_90_day_auto_deletion_preserves_active_and_unrelated(
    vault_paths: paths.HarnessPaths, tmp_path: Path
) -> None:
    t0 = 1_800_000_000
    day = 86_400
    timer = clock.ManualClock(t0 * 10**9)

    unrelated = vault_paths.state / "unrelated-personal.txt"
    vault_paths.ensure_state_dir(vault_paths.state)
    unrelated.write_text("keep-me")

    creds.put(
        vault_paths,
        "stale-token",
        scope="acme",
        label="Unused token",
        secret_bytes=b"old-secret",
        backend="openssl-sealed",
        timer=timer,
    )
    creds.put(
        vault_paths,
        "active-token",
        scope="acme",
        label="Active token",
        secret_bytes=b"active-secret",
        backend="openssl-sealed",
        timer=timer,
    )
    creds.put(
        vault_paths,
        "ref-token",
        scope="acme",
        label="Vault URI",
        ref="op://vault/example/token",
        timer=timer,
    )

    # Touch active-token on day 60; leave stale-token and ref-token untouched.
    timer.set((t0 + 60 * day) * 10**9)
    assert (
        creds.exec_with_credential(
            vault_paths,
            "active-token",
            [sys.executable, "-c", "pass"],
            env_var="TOK",
            timer=timer,
        )
        == 0
    )

    # On day 91, stale-token and ref-token auto-delete; active-token and unrelated file survive.
    timer.set((t0 + 91 * day) * 10**9)
    assert creds.has(vault_paths, "stale-token", timer=timer)["exists"] is False
    assert creds.has(vault_paths, "ref-token", timer=timer)["exists"] is False
    assert creds.has(vault_paths, "active-token", timer=timer)["exists"] is True
    assert len(list((vault_paths.state / "creds" / "blobs").glob("*.enc"))) == 1
    assert unrelated.read_text() == "keep-me"

    # On day 151 (91 days since active-token was last used), active-token expires too.
    timer.set((t0 + 151 * day) * 10**9)
    pruned = creds.prune_expired(vault_paths, timer=timer)
    assert pruned == ["active-token"]
    assert list((vault_paths.state / "creds" / "blobs").glob("*.enc")) == []
    assert unrelated.read_text() == "keep-me"


def test_creds_cli_roundtrip_and_reference_rejection(
    vault_paths: paths.HarnessPaths,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from harness_cli import main

    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("cli-secret-value-42")
    secret_file.chmod(0o600)

    assert (
        main(
            [
                "creds",
                "put",
                "deploy-key",
                "--scope",
                "acme",
                "--label",
                "Example deploy key",
                "--from-file",
                str(secret_file),
                "--backend",
                "openssl-sealed",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "cli-secret-value-42" not in out
    assert json.loads(out)["name"] == "deploy-key"

    assert main(["creds", "status"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["active_count"] == 1
    assert status_out["default_ttl_days"] == 90

    assert (
        main(
            [
                "creds",
                "put",
                "ext-ref",
                "--scope",
                "acme",
                "--label",
                "Ref",
                "--ref",
                "keychain://service/item",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["creds", "delete", "deploy-key"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] is True
    assert main(["creds", "has", "deploy-key"]) == 3
    assert json.loads(capsys.readouterr().out)["exists"] is False


def test_creds_never_exposes_key_or_secret_in_process_argv(
    vault_paths: paths.HarnessPaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import subprocess

    seen_argvs: list[list[str]] = []
    real_popen = subprocess.Popen

    def spy_popen(
        args: list[str], *pos: object, **kw: object
    ) -> subprocess.Popen[bytes]:
        seen_argvs.append(list(args))
        return real_popen(args, *pos, **kw)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    secret = b"ultra-sensitive-token-xyz-999"
    encoded = base64.b64encode(secret).decode("ascii")

    creds.put(
        vault_paths,
        "sealed-argv-check",
        scope="acme",
        label="Argv check",
        secret_bytes=secret,
        backend="openssl-sealed",
    )
    out_file = tmp_path / "check.txt"
    rc = creds.exec_with_credential(
        vault_paths,
        "sealed-argv-check",
        [
            sys.executable,
            "-c",
            f"import os, pathlib; pathlib.Path({str(out_file)!r}).write_text(os.environ['TOK'])",
        ],
        env_var="TOK",
    )
    assert rc == 0 and out_file.read_text() == secret.decode()

    openssl_calls = [a for a in seen_argvs if a and a[0] == "openssl"]
    assert len(openssl_calls) == 2
    for argv in openssl_calls:
        joined = " ".join(argv)
        assert "-K" not in argv
        assert "-w" not in argv
        assert secret.decode() not in joined
        assert encoded not in joined
        assert "-pass" in argv
        pass_arg = argv[argv.index("-pass") + 1]
        assert pass_arg.startswith("fd:")

    # Verify macOS Keychain backend invokes `security -i` via stdin, never `-w <secret>` in argv.
    import shutil

    security_calls: list[tuple[list[str], bytes]] = []

    class FakeProc:
        returncode = 0

        def __enter__(self) -> FakeProc:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def communicate(
            self, input_bytes: bytes = b"", timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            security_calls[-1] = (security_calls[-1][0], input_bytes)
            return b"", b""

    def spy_mac_popen(args: list[str], *_pos: object, **_kw: object) -> object:
        security_calls.append((list(args), b""))
        return FakeProc()

    def fake_platform() -> str:
        return "darwin"

    def fake_which(_cmd: str) -> str:
        return "/usr/bin/security"

    def noop_finish(_p: object) -> None:
        return None

    monkeypatch.setattr(paths, "current_platform", fake_platform)
    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "Popen", spy_mac_popen)
    monkeypatch.setattr(creds, "finish_group", noop_finish)
    creds.put(
        vault_paths,
        "mac-argv-check",
        scope="acme",
        label="Mac argv check",
        secret_bytes=secret,
        backend="macos-keychain",
    )
    assert len(security_calls) == 1
    mac_argv, mac_stdin = security_calls[0]
    assert mac_argv == ["security", "-i"]
    assert "-w" not in mac_argv
    assert encoded not in " ".join(mac_argv)
    assert secret.decode() not in " ".join(mac_argv)
    assert b"add-generic-password" in mac_stdin
    assert encoded.encode("ascii") in mac_stdin
