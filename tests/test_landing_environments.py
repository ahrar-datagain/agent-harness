"""A deployment address and the branch it certifies are one policy choice."""

from pathlib import Path

import pytest

from harness_core import ui_proof, workspace_policy
from harness_core.errors import HarnessError
from harness_core.leak.repository import git


def repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Writer")
    git(path, "config", "user.email", "writer@example.org")
    git(path, "commit", "--allow-empty", "-qm", "root")
    git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return path


def test_flat_policy_and_explicit_label(tmp_path: Path) -> None:
    (tmp_path / ".harness.toml").write_text(
        '[ui]\nbase_url = "https://legacy.example.org"\nversion_url = "status"\n'
    )
    for label in ("", "qa"):
        resolved, policy = ui_proof.resolve_environment(tmp_path, label)
        assert resolved == label
        assert policy == ui_proof.load_ui_policy(tmp_path)
    assert ui_proof.deployment_environment(tmp_path, "api", "origin/main") == ""


def test_profiles_are_isolated_and_target_lines_are_per_member(tmp_path: Path) -> None:
    api = repo(tmp_path / "api")
    repo(tmp_path / "web")
    repo(tmp_path / "docs")
    git(api, "update-ref", "refs/remotes/origin/release", "HEAD")
    (tmp_path / ".harness.toml").write_text("""
[ui]
base_url = "https://legacy.example.org"
version_url = "status"
allowed_origins = ["https://legacy-data.example.org"]
require_evaluator = true
[land.environments.test]
base_url = "https://test.example.org"
version_url = "https://api.example.org/version"
allowed_origins = ["https://api.example.org"]
require_deployed_on = ["origin/main"]
[land.environments.test.repos]
api = ["refs/remotes/origin/release"]
docs = []
[land.environments.live]
base_url = "https://live.example.org"
""")
    with workspace_policy.command_scope():
        assert workspace_policy.validate(tmp_path) == ""
        live, policy = ui_proof.resolve_environment(api, "live")
        assert live == "live" and policy.require_evaluator
        assert policy.base_url == "https://live.example.org"
        assert not policy.version_url and not policy.allowed_origins
        _, policy = ui_proof.resolve_environment(tmp_path, "test")
        assert policy.version_url == "https://api.example.org/version"
        assert policy.allowed_origins == ("https://api.example.org",)
        choose = ui_proof.deployment_environment
        assert choose(tmp_path, "web", "refs/remotes/origin/main") == "test"
        assert choose(tmp_path, "api", "origin/main") == ""
        assert choose(tmp_path, "api", "origin/release") == "test"
        assert choose(tmp_path, "docs", "origin/main") == ""
        for label in ("", "missing"):
            with pytest.raises(HarnessError) as problem:
                ui_proof.resolve_environment(tmp_path, label)
            assert problem.value.code == "workspace_policy_invalid"
            assert problem.value.detail["key"] == f"land.environments.{label}".rstrip(
                "."
            )


def test_one_profile_is_automatic(tmp_path: Path) -> None:
    (tmp_path / ".harness.toml").write_text(
        '[land.environments.stage]\nbase_url="https://stage.example.org/app"\nversion_url="status"'
    )
    name, cfg = ui_proof.resolve_environment(tmp_path)
    assert name == "stage" and cfg.version_url == "https://stage.example.org/app/status"


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("other = true", "other"),
        ('base_url = "ftp://example.org"', "base_url"),
        ('version_url = "https://another.example.org/version"', "version_url"),
        ('allowed_origins = ["https://example.org/path"]', "allowed_origins.0"),
        ('require_deployed_on = "origin/main"', "require_deployed_on"),
        ('require_deployed_on = ["origin/main~"]', "require_deployed_on.0"),
        ('require_deployed_on = ["origin/missing"]', "require_deployed_on.0"),
        (
            'require_deployed_on = ["origin/main", "refs/remotes/origin/main"]',
            "require_deployed_on.1",
        ),
        ("repos.unknown = []", "repos.unknown"),
        ("repos.api = [3]", "repos.api.0"),
        (
            'require_deployed_on = ["origin/main"]\n[land.environments.second]\nbase_url = "https://two.example.org"\nrequire_deployed_on = ["origin/main"]',
            "require_deployed_on.0",
        ),
    ],
)
def test_invalid_environment_is_keyed(tmp_path: Path, body: str, key: str) -> None:
    repo(tmp_path / "api")
    base = "" if body.startswith("base_url") else 'base_url="https://example.org"\n'
    (tmp_path / ".harness.toml").write_text(f"[land.environments.test]\n{base}{body}")
    with pytest.raises(HarnessError) as problem:
        workspace_policy.validate(tmp_path)
    assert problem.value.code == "workspace_policy_invalid"
    assert str(problem.value.detail["key"]).startswith("land.environments.")
    assert str(problem.value.detail["key"]).endswith(key)


@pytest.mark.parametrize("size", [1, 1000])
def test_one_bulk_ref_read_per_command(tmp_path: Path, size: int) -> None:
    import json
    from unittest.mock import patch

    from harness_core import parity

    member = repo(tmp_path / "web")
    head = git(member, "rev-parse", "HEAD").decode().strip()
    lines = [f"origin/target-{index}" for index in range(size)]
    refs = "".join(f"update refs/remotes/{line} {head}\n" for line in lines)
    git(member, "update-ref", "--stdin", data=refs.encode())
    (tmp_path / ".harness.toml").write_text(
        '[land.environments.test]\nbase_url="https://test.example.org"\n'
        f"require_deployed_on={json.dumps(lines)}"
    )
    with (
        workspace_policy.command_scope(),
        patch.object(parity, "read", wraps=parity.read) as calls,
    ):
        assert workspace_policy.validate(tmp_path) == ""
        assert ui_proof.resolve_environment(tmp_path)[0] == "test"
        assert ui_proof.deployment_environment(tmp_path, "web", lines[-1]) == "test"
    assert calls.call_count == 1
    assert calls.call_args.args[1] == "for-each-ref"


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("[land]\n", "land.environments"),
        ("[land]\nunknown=true", "land.unknown"),
        ("[land.environments]", "land.environments"),
        ("[land.environments.stage]", "land.environments.stage.base_url"),
        ('[land.environments."stage/test"]', "land.environments"),
        ('[land.environments]\nstage="unused"', "land.environments.stage"),
    ],
)
def test_empty_or_malformed_policy_is_not_flat(
    tmp_path: Path, body: str, key: str
) -> None:
    (tmp_path / ".harness.toml").write_text(body)
    with pytest.raises(HarnessError) as problem:
        ui_proof.resolve_environment(tmp_path)
    assert problem.value.detail["key"] == key


def test_new_command_rechecks_destinations(tmp_path: Path) -> None:
    member = repo(tmp_path / "web")
    repo(tmp_path / "api")
    base = '[land.environments.stage]\nbase_url="https://test.example.org"\n'
    document = tmp_path / ".harness.toml"
    document.write_text(base + 'require_deployed_on=["origin/main"]')
    with workspace_policy.command_scope():
        workspace_policy.validate(tmp_path)
        document.write_text(base + 'require_deployed_on=["origin/next"]')
        assert ui_proof.deployment_environment(member, "web", "origin/main") == "stage"
    with pytest.raises(HarnessError) as problem:
        workspace_policy.validate(member)
    assert problem.value.detail["reason"] == "unresolved_remote_line"


def test_direct_profile_reads_use_one_preflight(tmp_path: Path) -> None:
    from unittest.mock import patch

    from harness_core import parity

    member = repo(tmp_path / "web")
    (tmp_path / ".harness.toml").write_text(
        '[land.environments.stage]\nbase_url="https://stage.example.org"\n'
        'require_deployed_on=["origin/main"]\n'
    )
    with patch.object(parity, "ref_inventory", wraps=parity.ref_inventory) as refs:
        assert workspace_policy.landing_profiles(tmp_path)["stage"].lines("web") == (
            "origin/main",
        )
        assert refs.call_count == 1
        assert ui_proof.resolve_environment(tmp_path)[0] == "stage"
        assert refs.call_count == 2

        git(member, "update-ref", "-d", "refs/remotes/origin/main")
        with workspace_policy.command_scope():
            for reader in (workspace_policy.landing_profiles, ui_proof.load_ui_policy):
                with pytest.raises(HarnessError) as error:
                    reader(tmp_path)
                assert error.value.detail["reason"] == "unresolved_remote_line"
            assert refs.call_count == 3
