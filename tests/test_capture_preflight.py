"""Invalid capture requests never depend on an installed browser."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import paths, radar, receipts, ui_proof
from harness_core.errors import HarnessError


@pytest.mark.parametrize(
    ("walkthrough", "options", "code"),
    [
        (False, {"viewports": ["1x2"]}, "invalid_viewport"),
        (False, {"storage_state": "absent"}, "storage_state_not_found"),
        (False, {"spec_storage_state": "absent"}, "spec_storage_state_not_found"),
        (False, {"repo_filter": "unknown"}, "repo_not_found"),
        (True, {"viewport": "1x2"}, "invalid_viewport"),
        (True, {"storage_state": "absent"}, "storage_state_not_found"),
        (True, {"work_id": "missing"}, "work_item_not_found"),
        (True, {"repo_filter": "unknown"}, "repo_not_found"),
        (True, {"author_provider": "claude"}, "review_author_mismatch"),
        (
            True,
            {"routes_list": ["/?bypass"]},
            "query_param_not_allowed_on_default_route",
        ),
        (True, {"steps_spec": [{"action": "undefined"}]}, "invalid_walkthrough_step"),
        (True, {"steps_spec": [{"action": "click"}]}, "invalid_walkthrough_step"),
        (True, {"routes_list": []}, "no_walkthrough_steps"),
        (True, {"expected_backend_sha": "oops"}, "invalid_deployment_revision"),
        (
            True,
            {"assertions_spec": [{"kind": "typo"}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"assertions_spec": [{"kind": "partition", "total": "t"}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"assertions_spec": [{"kind": "dom_present"}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"assertions_spec": [{"kind": "sum", "fields": ["x"], "op": "?!"}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"assertions_spec": [{"kind": "range", "field": "x", "min": "bad"}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"assertions_spec": [{"kind": "equals", "expected": 1}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"assertions_spec": [{"kind": "independent_calc", "field": "x"}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"assertions_spec": [{"kind": "persisted_after_reload", "text": "ok"}]},
            "invalid_walkthrough_assertion",
        ),
        (
            True,
            {"observations_spec": [{"name": "missing-url"}]},
            "invalid_walkthrough_observation",
        ),
        (
            True,
            {"version_url": "https://unlisted.example.test/version"},
            "deployment_probe_failed",
        ),
        (False, {}, "browser_runtime_unavailable"),
        (True, {}, "browser_runtime_unavailable"),
    ],
)
def test_capture_validates_before_probe(
    tmp_path: Path, walkthrough: bool, options: dict[str, Any], code: str
) -> None:
    cfg = paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )
    actor = radar.Actor("writer", "codex", True)
    capture = (
        ui_proof.capture_walkthrough_proof
        if walkthrough
        else ui_proof.capture_visual_proof
    )
    args: dict[str, Any] = {"routes_list": ["/"], **options}
    with patch.object(
        ui_proof,
        "probe_browser_runtime",
        return_value={"ready": False, "reason": "missing"},
    ) as probe:
        with pytest.raises(HarnessError) as err:
            capture(
                cfg,
                tmp_path,
                actor,
                base_url="http://127.0.0.1:9999",
                **args,
            )
        assert err.value.code == code
        assert probe.call_count == int(code == "browser_runtime_unavailable")
    assert not receipts.db_path(cfg, tmp_path).exists()
    assert not receipts.visual_proof_dir(cfg, tmp_path).exists()
    assert not receipts.walkthrough_proof_dir(cfg, tmp_path).exists()
