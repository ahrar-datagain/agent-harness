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
