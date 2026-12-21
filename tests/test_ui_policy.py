"""Workspace-configured source repositories for deployment evidence."""

from pathlib import Path

import pytest

from harness_core import ui_proof
from harness_core.errors import HarnessError


def test_ui_repo_binding_is_optional_and_scoped(tmp_path: Path) -> None:
    config = tmp_path / ".harness.toml"
    empty = ui_proof.load_ui_policy(tmp_path)
    assert empty.frontend_repo == empty.backend_repo == ""
    config.write_text('[ui]\nfrontend_repo = " web "\nbackend_repo = "api"\n')
    bound = ui_proof.load_ui_policy(tmp_path)
    assert (bound.frontend_repo, bound.backend_repo) == ("web", "api")
    config.write_text('[ui]\nbackend_repo = "other"\n')
    partial = ui_proof.load_ui_policy(tmp_path)
    assert (partial.frontend_repo, partial.backend_repo) == ("", "other")
    assert bound.backend_repo == "api"


@pytest.mark.parametrize("key", ["frontend_repo", "backend_repo"])
@pytest.mark.parametrize("value", ['""', '"  "', "false", "1", '["api"]'])
def test_invalid_ui_repo_binding(tmp_path: Path, key: str, value: str) -> None:
    (tmp_path / ".harness.toml").write_text(f"[ui]\n{key} = {value}\n")
    with pytest.raises(HarnessError) as error:
        ui_proof.load_ui_policy(tmp_path)
    assert error.value.code == "workspace_policy_invalid"
    assert error.value.detail["file"] == ".harness.toml"
    assert error.value.detail["key"] == f"ui.{key}"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("version", "https://qa.example.test/app/version"),
        ("/version", "https://qa.example.test/version"),
        ("https://api.example.test/status", "https://api.example.test/status"),
    ],
)
def test_version_endpoint(tmp_path: Path, version: str, expected: str) -> None:
    (tmp_path / ".harness.toml").write_text(
        f'[ui]\nbase_url="https://qa.example.test/app"\nversion_url="{version}"'
    )
    assert ui_proof.load_ui_policy(tmp_path).version_url == expected


@pytest.mark.parametrize(
    "body",
    [
        'version_url="versions"',
        'base_url="https://qa.example.test"\nversion_url="//another.example.test/version"',
        'base_url="https://qa.example.test"\nversion_url="https:other"',
        'base_url="https://qa.example.test"\nversion_url="http://169.254.169.254"',
        'require_walkthrough="false"',
        'viewports=["390x844", "1x1"]',
        'allowed_origins=["https://qa.example.test/app"]',
        "wait_ms=15001",
        "max_console_errors=true",
        "ignore_routes=[false]",
        "unknown_flag=true",
    ],
)
def test_invalid_ui_options(tmp_path: Path, body: str) -> None:
    (tmp_path / ".harness.toml").write_text("[ui]\n" + body)
    with pytest.raises(HarnessError) as error:
        ui_proof.load_ui_policy(tmp_path)
    assert error.value.code == "workspace_policy_invalid"
    assert error.value.detail["file"] == ".harness.toml"


@pytest.mark.parametrize(
    "assertion",
    [
        'kind="unknown"',
        'kind="equals", field="amount"',
        'kind="equals", expected=1',
        'kind="range", field="count"',
        'kind="range", field="count", min=5, max=4',
        'kind="sum", fields=["count"]',
        'kind="sum", fields=[], expected=0',
        'kind="sum", fields=["count"], expected=0, op="="',
        'kind="partition", total="total"',
        'kind="dom_present"',
        'kind="dom_absent", text="x", selector="p"',
        'kind="persisted_after_reload"',
        'kind="permission_denied", field=42',
        'kind="independent_calc", field="amount", expected_digest="bad"',
        'kind="independent_calc", field="amount", expected_value=nan',
        'kind="dom_present", selector="p", unexpected=true',
    ],
)
def test_bad_assertion_fails_at_load(tmp_path: Path, assertion: str) -> None:
    (tmp_path / ".harness.toml").write_text("[ui]\nassertions=[{" + assertion + "}]")
    with pytest.raises(HarnessError) as error:
        ui_proof.load_ui_policy(tmp_path)
    assert error.value.code == "workspace_policy_invalid"
    assert str(error.value.detail["key"]).startswith("ui.assertions.0")


def test_all_supported_assertion_kinds(tmp_path: Path) -> None:
    (tmp_path / ".harness.toml").write_text("""
[ui]
assertions = [
    {kind="equals",field="available",expected=false},
    {kind="range",field="count",min=0},
    {kind="sum",fields=["count"],target_field="total"},
    {kind="partition",total="total",parts=["a","b"]},
    {kind="dom_present",selector="#visible"},
    {kind="dom_absent",text="expired"},
    {kind="persisted_after_reload",field="count",expected=0},
    {kind="permission_denied",route="/private"},
    {kind="independent_calc",field="amount",expected_value="0.0",unit="usd"},
]
""")
    policy = ui_proof.load_ui_policy(tmp_path)
    assert len(policy.assertions) == 9
    assert policy.assertions[0]["expected"] is False


@pytest.mark.parametrize("n", [1, 1000])
def test_every_assertion_checked_once_per_load(tmp_path: Path, n: int) -> None:
    config = tmp_path / ".harness.toml"
    valid = '{kind="dom_present",selector="p"}'
    config.write_text("[ui]\nassertions=[" + ",".join([valid] * n) + "]")
    assert len(ui_proof.load_ui_policy(tmp_path).assertions) == n
    config.write_text("[ui]\nassertions=[" + ",".join([valid] * (n - 1) + ["{}"]) + "]")
    with pytest.raises(HarnessError) as error:
        ui_proof.load_ui_policy(tmp_path)
    assert str(error.value.detail["key"]).startswith(f"ui.assertions.{n - 1}")


def test_doctor_reports_effective_policy_without_values(tmp_path: Path) -> None:
    from harness_cli import onboarding

    path = tmp_path / ".harness.toml"
    path.write_text("""
[ui]
require_visual_review = true
require_evaluator = true
base_url = "https://qa.example.test"
version_url = "/status"
storage_state = "state.json"
[[ui.assertions]]
kind = "dom_present"
text = "private label"
""")
    check = onboarding.ui_policy_check(tmp_path)
    assert check.state == "ok"
    assert (
        check.message
        == "UI source=.harness.toml visual=true review=true walkthrough=true evaluator=true version=joined assertions=1"
    )
    assert ui_proof.load_ui_policy(tmp_path).storage_state == str(
        tmp_path / "state.json"
    )
    path.write_text('[[ui.assertions]]\nkind="independent_calc"\nfield="amount"\n')
    error = onboarding.ui_policy_check(tmp_path)
    assert error.state == "you"
    assert "ui.assertions.0.expected_value" in error.message
