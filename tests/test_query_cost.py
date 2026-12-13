"""Calibrated costs without a database connection. All workloads are fictional."""

import ast
import json
import runpy
from pathlib import Path
from typing import Any

import pytest

SKILL = Path(__file__).resolve().parents[1] / "skills/query-cost"
SCRIPT = SKILL / "scripts/compare.py"
TOOL = runpy.run_path(str(SCRIPT))


def example() -> dict[str, Any]:
    return json.loads((SKILL / "references/sample.json").read_text())


def outcome(data: dict[str, Any]) -> dict[str, Any]:
    return TOOL["compare"](json.dumps(data))


def test_sample_catches_plan_error_despite_constant_calls() -> None:
    ast.parse(SCRIPT.read_text(), feature_version=(3, 10))
    doc = example()
    result = outcome(doc)
    assert result["requires_attention"]
    assert result["after"]["findings"] == [
        {"items": 1000, "reasons": ["estimate_factor_over_budget"]}
    ]
    assert result["after"]["samples"][1]["estimate_factor"] == pytest.approx(13032 / 65)
    doc["limits"]["estimate_factor"] = 13032 / 65
    assert not outcome(doc)["requires_attention"]
    doc["after"]["samples"][1]["calls"]["database"] = 7
    assert outcome(doc)["after"]["findings"][0]["reasons"] == ["database_calls_grew"]


def test_inclusive_buffers_and_loops_are_counted_once() -> None:
    plan = [
        {
            "Plan": {
                "Plan Rows": 1,
                "Actual Rows": 1,
                "Actual Loops": 1,
                "Shared Hit Blocks": 30,
                "Shared Read Blocks": 5,
                "Temp Written Blocks": 8,
                "Filter": "hidden detail",
                "Relation Name": "private data",
                "Plans": [
                    {
                        "Plan Rows": 20,
                        "Actual Rows": 2,
                        "Actual Loops": 500,
                        "Shared Hit Blocks": 25,
                        "Shared Read Blocks": 4,
                        "Rows Removed by Filter": 8,
                    },
                    {"Actual Loops": 0, "Plan Rows": 100000},
                ],
            }
        }
    ]
    stats = TOOL["plan_cost"](plan)
    assert stats["pages"] == 35 and stats["temp_writes"] == 8
    assert stats["executed_nodes"] == 2 and stats["skipped_nodes"] == 1
    assert stats["peak_rows"] == 1000 and stats["peak_removed"] == 4000
    assert stats["estimate_factor"] == 10 and stats["estimate_node"] == "0.0"
    assert "private data" not in str(stats) and "hidden detail" not in str(stats)


def test_wrong_results_prevent_speedup_and_unmeasured_budget_blocks() -> None:
    doc = example()
    doc["before"] = example()["after"]
    doc["before"]["revision"] = "earlier"
    doc["before"]["samples"].reverse()
    doc["before"]["samples"][0]["elapsed_ms"] = 170
    doc["before"]["samples"][0]["correct"] = False
    after = doc["after"]["samples"]
    del after[1]["plan"]
    del after[0]["plan"][0]["Plan"]["Shared Read Blocks"]
    result = outcome(doc)
    assert result["change_from_before"][1] == {
        "items": 1000,
        "withheld": "results_not_verified",
    }
    assert "pages_unmeasured" in result["after"]["findings"][0]["reasons"]
    assert "estimate_factor_unavailable" in result["after"]["findings"][1]["reasons"]
    assert "rows_unmeasured" in result["after"]["findings"][1]["reasons"]


def test_alternate_engine_and_operator_measurements() -> None:
    doc = example()
    doc["engine"] = "another engine"
    doc["limits"] = {"pages": 120, "elapsed_ms": 50}
    for size, row in enumerate(doc["after"]["samples"], 1):
        del row["plan"]
        row.update(peak_rows=13, pages=60 * size, calls={"query": 2, "cache": 1})
    doc["before"] = dict(
        revision="first",
        samples=[
            dict(s, pages=800, calls={"query": 4, "cache": 1})
            for s in doc["after"]["samples"]
        ],
    )
    result = outcome(doc)
    assert (
        not result["requires_attention"] and "estimate_factor" in result["unbudgeted"]
    )
    assert result["change_from_before"][1]["pages"] == -680
    assert result["change_from_before"][1]["calls"] == {"query": -2, "cache": 0}
    assert result["before"]["findings"]
    doc["after"]["samples"][1]["pages"] += 1
    assert outcome(doc)["after"]["findings"][0]["reasons"] == ["pages_over_budget"]


def test_missing_budgets_cannot_certify_cost() -> None:
    doc = example()
    doc.pop("limits")
    result = outcome(doc)
    assert result["requires_attention"] and result["verdict"] == "measurement_only"
    assert "estimate_factor" in result["unbudgeted"]
    assert result["after"]["samples"][1]["estimate_factor"] > 200


@pytest.mark.parametrize("value", [-1, False, "1", float("inf"), float("nan"), None])
def test_bad_measures_are_never_zero(value: object) -> None:
    raw = example()
    raw["after"]["samples"][0]["elapsed_ms"] = value
    with pytest.raises(ValueError):
        outcome(raw)


def test_missing_or_unexecuted_nodes_and_zero_rows() -> None:
    doc = example()
    row = doc["after"]["samples"][0]
    row["plan"][0]["Plan"]["Actual Rows"] = 0
    row.pop("correct")
    reasons = outcome(doc)["after"]["findings"][0]["reasons"]
    assert "zero_estimate_or_actual" in reasons and "result_unverified" in reasons
    row["plan"][0]["Plan"]["Actual Loops"] = 0
    assert "rows_unmeasured" in outcome(doc)["after"]["findings"][0]["reasons"]
    del row["plan"][0]["Plan"]["Actual Loops"]
    with pytest.raises(ValueError):
        outcome(doc)


def test_reject_ambiguous_data() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        TOOL["compare"]('{"operation":1,"operation":2}')
    doc = example()
    doc["after"]["samples"][1]["items"] = 1
    with pytest.raises(ValueError, match="duplicate size"):
        outcome(doc)
    doc = example()
    doc["after"]["samples"][0]["calls"] = {"other": 0}
    with pytest.raises(ValueError, match="call types"):
        outcome(doc)
    doc = example()
    doc["before"] = example()["after"]
    doc["before"]["samples"][0]["items"] = 2
    with pytest.raises(ValueError, match="match sizes"):
        outcome(doc)
    doc = example()
    doc["after"]["samples"][0]["pages"] = 1
    with pytest.raises(ValueError, match="either a plan"):
        outcome(doc)
