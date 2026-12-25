"""A deployment address and the branch it certifies are one policy choice."""

from pathlib import Path

import pytest

from harness_core import ui_proof, workspace_policy
from harness_core.errors import HarnessError
from harness_core.leak.repository import git

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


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
web = ["origin/main"]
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
        workspace_policy.validate(tmp_path, purpose="land")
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
    base = '[ui]\nfrontend_repo="web"\n[land.environments.stage]\nbase_url="https://test.example.org"\n'
    document = tmp_path / ".harness.toml"
    document.write_text(base + 'require_deployed_on=["origin/main"]')
    with workspace_policy.command_scope():
        workspace_policy.validate(tmp_path)
        document.write_text(base + 'require_deployed_on=["origin/next"]')
        assert ui_proof.deployment_environment(member, "web", "origin/main") == "stage"
    with pytest.raises(HarnessError) as problem:
        workspace_policy.validate(member, purpose="land")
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
            for reader in (
                workspace_policy.landing_profiles,
                ui_proof.resolve_environment,
            ):
                with pytest.raises(HarnessError) as error:
                    reader(tmp_path)
                assert error.value.detail["reason"] == "unresolved_remote_line"
            assert refs.call_count == 3


@pytest.mark.parametrize("explicit", [False, True])
def test_unrelated_member_is_not_read_for_an_environment(
    tmp_path: Path, explicit: bool
) -> None:
    from unittest.mock import patch

    from harness_core import parity

    for key in ("api", "web", "docs"):
        member = repo(tmp_path / key)
        if key == "docs":
            git(member, "update-ref", "-d", "refs/remotes/origin/main")
    policy = """[ui]
frontend_repo="web"
backend_repo="api"
[land.environments.stage]
base_url="https://test.example.org"
require_deployed_on=["origin/main"]
"""
    if explicit:
        policy += '[land.environments.stage.repos]\napi=["origin/main"]\n'
    (tmp_path / ".harness.toml").write_text(policy)
    with (
        workspace_policy.command_scope(),
        patch.object(parity, "ref_inventory", wraps=parity.ref_inventory) as refs,
    ):
        assert workspace_policy.validate(tmp_path) == ""
        assert ui_proof.deployment_environment(tmp_path, "docs", "origin/main") == ""
        assert ui_proof.deployment_environment(tmp_path, "web", "origin/main") == (
            "" if explicit else "stage"
        )
        assert (
            ui_proof.deployment_environment(tmp_path, "api", "origin/main") == "stage"
        )
        assert {call.args[0].name for call in refs.call_args_list} == (
            {"api"} if explicit else {"web", "api"}
        )


def test_advisory_reader_warns_once_and_session_start_never_checks_refs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import patch

    from harness_core import parity, paths, radar, watchdog

    member = repo(tmp_path / "web")
    (member / ".harness.toml").write_text(
        '[land.environments.stage]\nbase_url="https://web.example.org"\nrequire_deployed_on=["origin/missing"]'
    )
    cfg = paths.resolve()
    with (
        patch.object(radar, "build_brief", return_value=("brief", {"disk": ""})),
        patch.object(watchdog, "record_observation", return_value=""),
        patch.object(parity, "ref_inventory", wraps=parity.ref_inventory) as refs,
    ):
        message = radar.context(
            "SessionStart",
            {
                "hook_event_name": "SessionStart",
                "cwd": str(member),
                "session_id": "fixture",
            },
            cfg.state,
            config=cfg,
        )
        assert not refs.called
        assert message == "brief"
    with workspace_policy.command_scope():
        for _ in range(2):
            assert "unresolved_remote_line" in workspace_policy.validate(member)
        assert capsys.readouterr().err.count("unresolved_remote_line") == 1
        with pytest.raises(HarnessError):
            ui_proof.resolve_environment(member)


def test_missing_scope_is_a_warning_except_for_landing(tmp_path: Path) -> None:
    from harness_core import land, paths, radar

    repo(tmp_path / "web")
    repo(tmp_path / "docs")
    (tmp_path / ".harness.toml").write_text(
        '[land.environments.stage]\nbase_url="https://web.example.org"\nrequire_deployed_on=["origin/main"]'
    )
    assert "missing_repository_scope" in workspace_policy.validate(tmp_path)
    assert ui_proof.resolve_environment(tmp_path)[0] == "stage"
    result = land.land_branch(
        paths.resolve(), tmp_path, radar.current_actor(), "main", repo_rel="web"
    )
    assert result["verdict"] == "BLOCKED" and not result["applied"]
    assert "land.environments.stage.require_deployed_on" in result["apply_error"]
    assert "missing_repository_scope" in result["apply_error"]


def test_missing_line_blocks_environment_consumers_and_waiver_is_visible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import harness_cli
    from harness_core import land, paths, radar

    member = repo(tmp_path / "web")
    base = '[land.environments.stage]\nbase_url="https://web.example.org"\nrequire_deployed_on=["origin/missing"]\n'
    document = member / ".harness.toml"
    document.write_text(base)
    for args in (["ui", "status"], ["work", "done", "missing"]):
        assert harness_cli.main([*args, "--workspace", str(member)]) == 1
        assert "unresolved_remote_line" in capsys.readouterr().err
    old = git(member, "rev-parse", "HEAD")
    results: list[tuple[int, bool, bool]] = []
    for mode in ([], ["--json"]):
        code = harness_cli.main(
            ["land", "main", "--apply", "--workspace", str(member), *mode]
        )
        output = capsys.readouterr()
        results.append(
            (code, "BLOCKED" in output.out, "unresolved_remote_line" in output.out)
        )
        assert git(member, "rev-parse", "HEAD") == old
    assert results == [(3, True, True)] * 2
    document.write_text(base + "[land.environments.stage.repos]\nweb=[]\n")
    result = land.land_branch(paths.resolve(), member, radar.current_actor(), "main")
    assert any("stage.repos.web" in note for note in result["warnings"]), result


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("[broken", "workspace_policy_parse"),
        ("[ui]\ntypo=false", "workspace_policy_invalid"),
        (
            '[land.environments.test]\nbase_url="https://test.example.org"\nrequire_deployed_on=["origin/missing"]',
            "unresolved_remote_line",
        ),
    ],
)
def test_land_json_refuses_invalid_policy_without_moving_head(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], body: str, reason: str
) -> None:
    import json

    import harness_cli
    from harness_core import land, paths, radar

    member = repo(tmp_path / "web")
    git(member, "switch", "-qc", "feature")
    git(member, "commit", "-qm", "candidate", "--allow-empty")
    git(member, "switch", "-q", "main")
    old = git(member, "rev-parse", "HEAD")
    (member / ".harness.toml").write_text(body)
    args = ["land", "feature", "--apply", "--workspace", str(member)]
    plain_code = harness_cli.main(args)
    plain = capsys.readouterr()
    assert git(member, "rev-parse", "HEAD") == old
    json_code = harness_cli.main([*args, "--json"])
    output = capsys.readouterr()
    assert git(member, "rev-parse", "HEAD") == old
    if reason == "unresolved_remote_line":
        assert (plain_code, json_code) == (3, 3)
        assert "BLOCKED" in plain.out and reason in plain.out
        report = json.loads(output.out)
        assert report["verdict"] == "BLOCKED" and not report["applied"]
        assert reason in report["apply_error"]
    else:
        assert (plain_code, json_code) == (1, 1)
        assert reason in plain.err and ".harness.toml" in plain.err
        error = json.loads(output.out)
        assert error["code"] == reason and error["file"] == ".harness.toml"
        if reason == "workspace_policy_parse":
            assert error["line"] == 1
        else:
            assert error["key"] == "ui.typo"
    for result in (
        land.land_branch(
            paths.resolve(), member, radar.current_actor(), "feature", apply=True
        ),
        land.fast_forward(paths.resolve(), member),
    ):
        assert result["verdict"] == "BLOCKED" and not result["applied"]
        assert reason in result["apply_error"]
        assert git(member, "rev-parse", "HEAD") == old


def test_a_linked_checkout_is_asked_for_what_its_root_is(tmp_path: Path) -> None:
    root = repo(tmp_path / "web")
    (root / ".harness.toml").write_text(
        '[land.environments.stage]\nbase_url="https://web.example.org"\nrequire_deployed_on=["origin/main"]'
    )
    linked = tmp_path / "tasks/one"
    git(root, "worktree", "add", "-q", "-b", "topic", str(linked))
    for checkout in (root, linked):
        asked = ui_proof.deployments_asked(checkout, {"web"}, purpose="land")
        assert asked.environments == {"web": "stage"}
    # The line is the one a landing uses, and not the branch that is checked out here.
    (root / ".harness.toml").write_text(
        '[parity]\nline="origin/next"\n[land.environments.stage]\n'
        'base_url="https://web.example.org"\nrequire_deployed_on=["origin/main"]'
    )
    asked = ui_proof.deployments_asked(linked, {"web"}, purpose="land")
    assert asked == ({}, {}, {})
