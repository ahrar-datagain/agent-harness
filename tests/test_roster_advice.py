"""Advice is a read-only, scoped filter over model lines, not a launch."""

import json
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import catalog, files, roster_contract, selection
from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Capture = pytest.CaptureFixture[str]
NOW = datetime(2026, 12, 22, 5, 19, tzinfo=UTC)


@pytest.fixture
def local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, review_catalog: Path
) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for file in (review_catalog / "caches").glob("*.json"):
        file.write_text(
            json.dumps(json.loads(file.read_text()) | {"checkedAt": NOW.isoformat()})
        )
    folder = tmp_path / "config/agent-harness"
    folder.mkdir(parents=True)
    return folder / "roster-facts.toml"


def window(used: float, key: str = "primary", **extra: Any) -> Row:
    return {
        "id": key,
        "kind": "weekly",
        "usedPercent": used,
        "windowDurationMins": 10080,
        "resetsAt": "2026-12-27T21:59:00Z",
        **extra,
    }


def provider(
    root: Path,
    instance: str,
    slugs: list[str],
    windows: list[Row],
    *,
    now: datetime = NOW,
    **extra: Any,
) -> None:
    path = root / "caches" / (instance + ".json")
    doc = json.loads(path.read_text())
    models: list[Row] = []
    for slug in slugs:
        options = {
            "type": "select",
            "id": "effort",
            "options": [{"id": "high"}, {"id": "xhigh"}],
        }
        models.append({"slug": slug, "capabilities": {"optionDescriptors": [options]}})
    doc.update(
        checkedAt=now.isoformat(),
        models=models,
        usageLimits={"checkedAt": now.isoformat(), "windows": windows, **extra},
    )
    path.write_text(json.dumps(doc))


def run(cap: Capture, *args: str, now: datetime = NOW, rc: int = 0) -> Row:
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=now)):
        result = harness_cli.main(["roster", *args, "--json"])
    out, err = cap.readouterr()
    assert result == rc, (out, err)
    assert not err
    return json.loads(out)


@pytest.mark.parametrize("percent", [21, 26])
def test_writer_1049_synthetic_replay(
    review_catalog: Path, local: Path, capsys: Capture, percent: int
) -> None:
    provider(review_catalog, "codex", ["gpt-2-astra", "gpt-1-sol"], [window(percent)])
    local.write_text("""
[billing]
codex = "subscription_weekly"
[[facts]]
id="fixture"
provider="codex"
line="gpt-astra"
kind="plan_rule"
summary="Synthetic plan example"
source_url="https://example.org/plan"
observed_at=2026-12-01
review_by=2027-01-01
""")
    result = run(capsys, "advise", "--kind", "writer")
    assert result["recommended"] == "codex/gpt-astra"
    assert result["target"] == {
        "providerInstanceId": "codex",
        "model": "gpt-2-astra",
        "options": {"effort": "xhigh"},
    }
    top = result["candidates"][0]
    assert (
        top["capacity"] == "abundant" and top["billing_model"] == "subscription_weekly"
    )
    assert top["facts"][0]["summary"] == "Synthetic plan example"
    assert (
        result["local_evidence"] == "not available"
        and not result["independence_verified"]
    )
    assert not result["preference"]["owner_ruling"]
    assert "Synthetic plan example" in json.dumps(run(capsys))
    assert not selection.db_path().exists()


def test_model_scoped_window_1118_synthetic_replay(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    later = NOW + timedelta(minutes=29)
    provider(
        review_catalog,
        "claudeAgent",
        ["claude-fable-3", "claude-opus-2"],
        [window(52, "seven_day"), window(99, "seven_day_fable")],
        now=later,
    )
    result = run(capsys, "advise", "--kind", "hard_change", now=later)
    opus, fable, _ = result["candidates"]
    assert opus["capacity"] == "tight" and opus["eligible"]
    assert fable["capacity"] == "exhausted" and not fable["eligible"]
    assert result["recommended"] == "claudeAgent/claude-opus"
    assert result["target"]["model"] == "claude-opus-2"

    provider(
        review_catalog,
        "claudeAgent",
        ["claude-fable-3", "claude-opus-2"],
        [window(52, "seven_day"), window(99, "seven_day_opus")],
        now=later,
    )
    fallback = run(capsys, "advise", "--kind", "hard_change", now=later)
    opus_fb, fable_fb, _ = fallback["candidates"]
    assert opus_fb["capacity"] == "exhausted" and not opus_fb["eligible"]
    assert fable_fb["capacity"] == "tight" and fable_fb["eligible"]
    assert fallback["recommended"] == "claudeAgent/claude-fable"
    assert fallback["target"]["model"] == "claude-fable-3"


@pytest.mark.parametrize(
    ("windows", "age", "expected"),
    [
        ([window(94)], 0, "tight"),
        ([window(95)], 0, "exhausted"),
        ([window(30)], 0, "tight"),
        ([window(1)], 30, "abundant"),
        ([window(99)], 31, "unknown"),
        ([window(1, resetsAt=None)], 0, "unknown"),
        ([window(80, resetsAt=None)], 0, "tight"),
        ([window(95, resetsAt=None)], 0, "exhausted"),
        ([window(100, resetsAt=NOW.isoformat())], 0, "unknown"),
        ([], 0, "unknown"),
        ([window(2, windowDurationMins=None)], 0, "unknown"),
        ([window(10), window(99, "individual")], 0, "abundant"),
        ([window(10), window(99, "secondary", modelIds=["gpt-1-sol"])], 0, "abundant"),
        (
            [window(10), window(99, "secondary", modelIds=["gpt-2-astra"])],
            0,
            "exhausted",
        ),
    ],
)
def test_boundaries_and_scope(
    review_catalog: Path,
    local: Path,
    capsys: Capture,
    windows: list[Row],
    age: int,
    expected: str,
) -> None:
    provider(
        review_catalog,
        "codex",
        ["gpt-2-astra"],
        windows,
        checkedAt=(NOW - timedelta(minutes=age)).isoformat(),
    )
    result = run(
        capsys, "advise", "--kind", "probe", rc=1 if expected == "exhausted" else 0
    )
    assert result["candidates"][1]["selector"] == "codex/gpt-astra"
    assert result["candidates"][1]["capacity"] == expected
    assert (result["target"] is None) == (expected == "exhausted")
    assert "modelIds" not in json.dumps(run(capsys))


def test_override_reload_reversal_and_no_reordering(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    provider(review_catalog, "codex", ["gpt-2-astra"], [window(95)])
    provider(review_catalog, "claudeAgent", ["claude-fable-1"], [window(1)])
    args = ("advise", "--kind", "writer")
    assert run(capsys, *args)["recommended"] == "claudeAgent/claude-fable"
    local.write_text("[thresholds]\nexhausted_percent=98\n")
    result = run(capsys, *args)
    assert (
        result["recommended"] == "codex/gpt-astra"
        and result["candidates"][0]["capacity"] == "tight"
    )
    local.unlink()
    assert run(capsys, *args)["recommended"] == "claudeAgent/claude-fable"


def test_prior_freshness_and_local_order(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    local.write_text("""
[[preferences]]
kinds=["review"]
lines=["codex/gpt-test"]
effort="high"
observed_at=2026-12-01
review_by=2026-12-20

[[priors]]
id="example"
provider="codex"
line="gpt-test"
kind="review"
tested_version="gpt-test-1"
tested_effort="high"
tested_harness="fixture"
metric="synthetic"
score=0.5
source_url="https://example.org/measurement"
observed_at=2026-12-01
review_by=2026-12-22
""")
    provider(review_catalog, "codex", ["gpt-test-1"], [])
    args = ("advise", "--kind", "review")
    result = run(capsys, *args)
    assert result["preference"]["review_due"] and not result["independence_verified"]
    assert not result["candidates"][0]["priors"][0]["stale"]
    later = NOW + timedelta(days=1)
    provider(review_catalog, "codex", ["gpt-test-2"], [], now=later)
    updated = run(capsys, *args, now=later)
    assert updated["target"]["model"] == "gpt-test-2"
    assert set(updated["candidates"][0]["priors"][0]["stale"]) == {
        "review_due",
        "untested_version",
    }
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=later)):
        assert harness_cli.main(["roster", *args]) == 0
    text = capsys.readouterr().out
    assert (
        "cannot judge independence" in text.lower()
        and "untested_version" in text
        and "example.org" in text
    )


@pytest.mark.parametrize(
    "bad",
    [
        "[thresholds]\ntight_percent=100",
        "[thresholds]\npace_factor=nan",
        "[billing]\ncodex='OMITTED_METADATA'",
        "[[facts]]\nid='incomplete'",
        "[wrong]\nfoo=true",
        "[[preferences]]\nkinds=['unknown']",
    ],
)
def test_invalid_local_data_is_loud_but_does_not_break_resolve(
    review_catalog: Path, local: Path, capsys: Capture, bad: str
) -> None:
    local.write_text(bad)
    result = run(capsys, "advise", "--kind", "writer", rc=1)
    assert (
        "OMITTED_METADATA" not in json.dumps(result)
        and result["code"] == "roster_config_invalid"
    )
    assert harness_cli.main(["roster", "resolve", "codex/default"]) == 0


def test_all_kinds_and_unknown_data(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    provider(review_catalog, "codex", ["gpt-1-astra"], [window(100)], unavailable=True)
    provider(
        review_catalog,
        "claudeAgent",
        ["claude-fable-1", "claude-opus-1"],
        [],
        needsUsageAccess=True,
    )
    provider(review_catalog, "antigravity", ["gemini-2-neon"], [])
    for kind in roster_contract.KINDS:
        result = run(capsys, "advise", "--kind", kind)
        assert result["candidates"][0]["capacity"] == "unknown"
        assert result["target"]["options"]["effort"] == (
            "high" if kind in {"docs", "probe"} else "xhigh"
        )
        assert result["preference"]["review_by"] == "2027-01-20"
    assert harness_cli.main(["roster", "advise"]) == 2
    assert harness_cli.main(["roster", "--kind", "review"]) == 2


@pytest.mark.parametrize("size", [1, 1000])
def test_no_candidate_io(
    review_catalog: Path, local: Path, capsys: Capture, size: int
) -> None:
    provider(
        review_catalog, "codex", [f"gpt-x{i}-1" for i in range(size)], [window(10)]
    )
    lines = json.dumps([f"codex/gpt-x{i}" for i in range(size)])
    local.write_text(f"""[[preferences]]
kinds=["writer"]
lines={lines}
effort="high"
observed_at=2026-12-21
review_by=2027-01-20
""")
    with (
        patch.object(files, "read_bytes", wraps=files.read_bytes) as read,
        patch.object(selection, "read_evidence", return_value={}) as evidence,
    ):
        result = run(capsys, "advise", "--kind", "writer")
    # T3's settings, one list, and the two files with the versions in use here.
    assert len(result["candidates"]) == size and read.call_count == 4
    evidence.assert_called_once_with("writer", now=NOW)
    assert result["local_evidence"] == "available"
    assert all(c["local_evidence"] is None for c in result["candidates"])


@pytest.mark.parametrize("size", [1, 1000])
def test_missing_preferences_list_alternatives_once_per_scope(
    review_catalog: Path, local: Path, capsys: Capture, size: int
) -> None:
    provider(review_catalog, "codex", [f"gpt-x{i}-1" for i in range(size)], [])
    selectors = [f"codex/old-x{i}" for i in range(size)] + [
        "absent/default",
        "other/default",
    ]
    local.write_text(f"""[[preferences]]
kinds=["writer"]
lines={json.dumps(selectors)}
effort="high"
observed_at=2026-12-01
review_by=2027-01-20
""")
    args = ("advise", "--kind", "writer")
    result = run(capsys, *args, rc=1)
    assert [c["selector"] for c in result["candidates"]] == selectors
    expected = sorted(f"gpt-x{i}" for i in range(size))
    assert result["alternative_lines"] == {"codex": expected}
    assert result["enabled_instances"] == ["antigravity", "claudeAgent", "codex"]
    assert all(c["hint"] and "candidates" not in c for c in result["candidates"])
    direct = run(capsys, "resolve", selectors[0], rc=1)
    assert direct["candidates"] == expected
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
        assert harness_cli.main(["roster", *args]) == 1
    text = capsys.readouterr().out
    assert text.count("gpt-x0") == text.count("antigravity") == 1


def test_observations_follow_the_resolved_line_without_ranking(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    provider(review_catalog, "antigravity", ["gpt-test-2"], [])
    local.write_text("""[[preferences]]
kinds=["writer"]
lines=["codex/default", "antigravity/gpt-test", "claudeAgent/default"]
effort="high"
observed_at=2026-12-01
review_by=2027-01-20
""")
    counts = {
        "runs": 40,
        "rate_limit": 8,
        "content_filter": 2,
        "transport": 0,
        "switched": 2,
        "switch_total": 3,
        "kind_runs": 12,
        "verify_clean": 0,
        "verify_total": 0,
        "model_total": 4,
        "helpful": 0,
        "partial": 1,
        "letdown": 1,
        "rejected": 2,
    }
    data = {
        ("codex", "gpt-test"): counts,
        ("antigravity", "gpt-test"): counts
        | {
            "verify_clean": 6,
            "verify_total": 7,
            "model_total": 0,
            "partial": 0,
            "letdown": 0,
            "rejected": 0,
        },
    }
    args = ("advise", "--kind", "writer")
    with (
        patch.object(selection, "read_evidence", return_value=data) as read,
        patch.object(selection, "sync", side_effect=AssertionError),
    ):
        run(capsys)
        run(capsys, "resolve", "codex/default")
        read.assert_not_called()
        result = run(capsys, *args)
        read.assert_called_once_with("writer", now=NOW)
        assert result["recommended"] == "codex/default"
        assert result["evidence_windows_days"] == {"operations": 14, "quality": 90}
        first, second, absent = [c["local_evidence"] for c in result["candidates"]]
        assert first["operations"]["rate_limit"] == {"count": 8, "sample_size": 40}
        assert first["operations"]["switched"] == {"count": 2, "sample_size": 3}
        assert first["quality"]["rejected"] == {"count": 2, "sample_size": 4}
        assert first["quality"]["verify_clean"] is None
        assert second["quality"]["verify_clean"] == {"count": 6, "sample_size": 7}
        assert second["quality"]["rejected"] is None and absent is None
        with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
            assert harness_cli.main(["roster", *args]) == 0
        assert read.call_count == 2
    text = capsys.readouterr().out
    assert "14d" in text and "90d" in text
    assert "transport 0/40" in text and "switched 2/3" in text
    assert "verify_clean unavailable" in text and "rejected 2/4" in text
    assert "0/0" not in text and "verify_clean 6/7" in text


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (None, "no store"),
        ("selection_sync_pending", "sync pending"),
        ("selection_locked", "selection_locked"),
    ],
)
def test_advice_evidence_outage_is_actionable(
    local: Path, capsys: Capture, error: str | None, reason: str
) -> None:
    args = ("advise", "--kind", "review")
    with (
        patch.object(
            selection,
            "read_evidence",
            return_value=None,
            side_effect=HarnessError(error) if error else None,
        ),
        patch.object(selection, "sync", side_effect=AssertionError),
    ):
        result = run(capsys, *args, rc=1)
        assert result["local_evidence"] == "not available"
        assert reason in " ".join(result["warnings"])
        assert harness_cli.main(["roster", *args]) == 1
    text = capsys.readouterr().out
    assert reason in text
    if error != "selection_locked":
        assert "harness roster sync" in text
    assert not selection.db_path().exists()


@pytest.mark.parametrize("bad", ["[facts]", "[preferences]", "[priors]"])
def test_malformed_advice_tables_are_not_silently_discarded(
    review_catalog: Path, local: Path, capsys: Capture, bad: str
) -> None:
    local.write_text(bad)
    assert (
        run(capsys, "advise", "--kind", "writer", rc=1)["code"]
        == "roster_config_invalid"
    )


def test_broken_advice_file_cannot_hide_inventory(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    local.write_text("[OMITTED_METADATA")
    bare = catalog.Catalog(now=NOW).roster()
    with patch.object(files, "read_bytes", wraps=files.read_bytes) as read:
        result = run(capsys)
    assert read.call_count == len(bare["providers"]) + 3
    assert result["providers"] == bare["providers"]
    assert len(result["warnings"]) == 1
    assert "roster-facts.toml" in result["warnings"][0]
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
        assert harness_cli.main(["roster"]) == 0
    text = capsys.readouterr().out
    assert text.count("roster-facts.toml") == 1 and "gpt-test-1" in text
    assert "OMITTED_METADATA" not in text and "OMITTED_METADATA" not in json.dumps(
        result
    )
    with patch("harness_core.roster_advice.Advice", side_effect=AssertionError):
        assert (
            run(capsys, "resolve", "codex/default")["target"]["model"] == "gpt-test-1"
        )
    failed = run(capsys, "advise", "--kind", "writer", rc=1)
    assert (
        failed["code"] == "roster_config_invalid"
        and "roster-facts.toml" in failed["hint"]
    )
    (review_catalog / "caches/codex.json").unlink()
    partial_result = run(capsys, rc=1)
    assert any(p.get("code") == "catalog_missing" for p in partial_result["providers"])
    assert len(partial_result["warnings"]) == 1


def test_scope_and_expiry_do_not_cross_provider_boundaries(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    provider(
        review_catalog,
        "antigravity",
        ["gemini-2-neon", "claude-test-2"],
        [window(1, "gemini-weekly"), window(99, "3p-weekly")],
    )
    provider(
        review_catalog,
        "claudeAgent",
        ["claude-fable-3", "claude-opus-2"],
        [
            window(10, "seven_day"),
            window(100, "monthly_spend"),
            window(99, "seven_day_fable"),
        ],
    )
    provider(
        review_catalog,
        "codex",
        ["gpt-2-astra"],
        [window(10), window(99, "secondary", providerIds=["other"])],
    )
    rows = run(capsys)["providers"]
    limits = {
        p["providerInstanceId"]: {x["line"]: x["capacity"] for x in p["lines"]}
        for p in rows
    }
    assert limits["antigravity"] == {
        "gemini-neon": "abundant",
        "claude-test": "exhausted",
    }
    assert limits["claudeAgent"] == {
        "claude-fable": "exhausted",
        "claude-opus": "abundant",
    }
    assert limits["codex"] == {"gpt-astra": "abundant"}
    assert all(
        field not in json.dumps(rows)
        for field in ("providerIds", "windowDurationMins", "modelIds")
    )


def test_retired_line_facts_remain_visible_with_a_warning(
    local: Path, capsys: Capture
) -> None:
    local.write_text("""
[[facts]]
id="fixture"
provider="codex"
line="gpt-gone"
kind="retirement"
summary="Synthetic warning"
source_url="https://example.org/retirement"
observed_at=2026-11-01
review_by=2026-12-01
""")
    rows = run(capsys)["providers"]
    provider = next(p for p in rows if p["providerInstanceId"] == "codex")
    assert provider["facts"][0]["review_due"]
    assert provider["facts"][0]["line"] == "gpt-gone"
    local.unlink()
    local.symlink_to(local.parent / "missing")
    assert "roster-facts.toml" in run(capsys)["warnings"][0]
    assert (
        run(capsys, "advise", "--kind", "writer", rc=1)["code"]
        == "roster_config_invalid"
    )


def test_incomplete_coverage_still_shows_why_a_choice_was_excluded(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    provider(review_catalog, "codex", ["gpt-4-astra"], [window(100)])
    first = run(capsys, "advise", "--kind", "writer", rc=1)
    assert first["target"] is None and not first["recommended"]
    assert all(
        not c["eligible"] and c["local_evidence"] is None for c in first["candidates"]
    )
    assert [c["reason"] for c in first["candidates"]] == [
        "exhausted",
        "line_not_found",
        "line_not_found",
        "line_not_found",
    ]


def test_packaged_working_order(
    review_catalog: Path, local: Path, capsys: Capture
) -> None:
    provider(review_catalog, "codex", ["gpt-1-astra"], [])
    provider(
        review_catalog,
        "claudeAgent",
        ["claude-fable-1", "claude-opus-1"],
        [],
    )
    provider(review_catalog, "antigravity", ["gemini-2-neon"], [])
    expected: dict[str, tuple[list[str], str, str]] = {
        "writer": (
            [
                "codex/gpt-astra",
                "claudeAgent/claude-opus",
                "claudeAgent/claude-fable",
                "antigravity/gemini-neon",
            ],
            "xhigh",
            "2026-12-22",
        ),
        "hard_change": (
            [
                "claudeAgent/claude-opus",
                "claudeAgent/claude-fable",
                "codex/gpt-astra",
            ],
            "xhigh",
            "2026-12-22",
        ),
        "design": (
            ["claudeAgent/claude-opus", "claudeAgent/claude-fable"],
            "xhigh",
            "2026-12-22",
        ),
    }
    for kind in ("review", "evaluate", "plan_challenge", "audit", "research"):
        expected[kind] = (
            [
                "antigravity/gemini-neon",
                "claudeAgent/claude-opus",
                "claudeAgent/claude-fable",
                "codex/gpt-astra",
            ],
            "xhigh",
            "2026-12-22",
        )
    for kind in ("docs", "probe"):
        expected[kind] = (
            ["antigravity/gemini-neon", "codex/gpt-astra"],
            "high",
            "2026-12-22",
        )
    assert set(expected) == set(roster_contract.KINDS)
    for kind, (lines, effort, observed_at) in expected.items():
        for selector in lines:
            instance, _, line = selector.partition("/")
            assert catalog.valid_selector(instance, line, effort)
            assert catalog.model_line(line) == line
        result = run(capsys, "advise", "--kind", kind)
        pref = result["preference"]
        assert pref["lines"] == lines
        assert pref["effort"] == effort
        assert pref["observed_at"] == observed_at
        assert pref["review_by"] == "2027-01-20"
        assert [c["selector"] for c in result["candidates"]] == lines
        assert result["recommended"] == lines[0]


def test_advise_prints_synced_cyber_policy_stops_and_waits_for_recheck(
    review_catalog: Path,
    local: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Capture,
) -> None:
    import sqlite3
    from contextlib import closing

    provider(review_catalog, "codex", ["gpt-1-astra"], [])
    provider(review_catalog, "claudeAgent", ["claude-fable-1"], [])
    provider(review_catalog, "antigravity", ["gemini-2-neon"], [])

    host = review_catalog / "userdata" / "statev2.sqlite"
    old_req = (NOW - timedelta(days=3)).isoformat()
    old_done = (NOW - timedelta(days=3) + timedelta(minutes=1)).isoformat()
    mid_req = (NOW - timedelta(days=2)).isoformat()
    mid_done = (NOW - timedelta(days=2) + timedelta(minutes=1)).isoformat()
    payload = json.dumps(
        {
            "startedAt": old_req,
            "activeAttemptId": "a",
            "modelSelection": {"instanceId": "codex", "model": "gpt-1-astra"},
        }
    )
    with closing(sqlite3.connect(host)) as db:
        db.executescript("""
        CREATE TABLE effect_sql_migrations(migration_id INTEGER PRIMARY KEY);
        INSERT INTO effect_sql_migrations VALUES(169);
        CREATE TABLE orchestration_v2_projection_runs(
         run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
         requested_at TEXT, completed_at TEXT, payload_json TEXT);
        CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
         ON orchestration_v2_projection_runs(thread_id,ordinal);
        CREATE TABLE orchestration_v2_projection_provider_turns(
         thread_id TEXT, run_attempt_id TEXT, ordinal INTEGER, payload_json TEXT);
        CREATE INDEX orchestration_v2_projection_provider_turns_attempt_idx
         ON orchestration_v2_projection_provider_turns(run_attempt_id);
        CREATE TABLE orchestration_v2_projection_threads(
         thread_id TEXT PRIMARY KEY, project_id TEXT, payload_json TEXT);
        INSERT INTO orchestration_v2_projection_threads VALUES('t','opaque','{}');
        CREATE TABLE orchestration_v2_projection_turn_items(
         thread_id TEXT, run_id TEXT, node_id TEXT, type TEXT, status TEXT,
         updated_at TEXT, ordinal INTEGER, turn_item_id TEXT, payload_json TEXT);
        CREATE INDEX orchestration_v2_projection_turn_items_failed_error_idx
         ON orchestration_v2_projection_turn_items
         (thread_id,run_id,node_id,updated_at DESC,ordinal DESC,turn_item_id DESC)
         WHERE type='error' AND status='failed';
        INSERT INTO orchestration_v2_projection_provider_turns
         VALUES('t','a',1,'{"model":"gpt-1-astra"}');
        """)
        for idx in range(1, 4):
            db.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,'failed',?,?,?)",
                (f"c{idx}", idx, old_req, old_done, payload),
            )
            db.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES ('t',?,NULL,'error','failed','1',1,?,?)",
                (
                    f"c{idx}",
                    f"e{idx}",
                    json.dumps(
                        {"failure": {"class": "provider_error", "code": "cyberPolicy"}}
                    ),
                ),
            )
        for idx in range(4, 6):
            db.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,'completed',?,?,?)",
                (f"ok{idx}", idx, mid_req, mid_done, payload),
            )
        db.commit()

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp())
    assert not selection.sync(size=20)["more"]
    # Simulate an older store holding the three cyberPolicy stops as 'other'.
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("UPDATE runs SET stop_class='other' WHERE status='failed'")
        cols = {r[1] for r in db.execute("PRAGMA table_info(state)")}
        if "stop_rules" in cols:
            db.execute("ALTER TABLE state DROP COLUMN stop_rules")
        db.commit()

    # First page leaves recheck pending: advise refuses half-rechecked counts.
    assert selection.sync(size=2)["more"] is True
    pending_json = run(capsys, "advise", "--kind", "review")
    assert pending_json["local_evidence"] == "not available"
    assert any(
        "sync pending" in w and "harness roster sync" in w
        for w in pending_json["warnings"]
    )
    assert all(c["local_evidence"] is None for c in pending_json["candidates"])
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
        assert harness_cli.main(["roster", "advise", "--kind", "review"]) == 0
    pending_text = capsys.readouterr().out
    assert "sync pending" in pending_text and "content_filter" not in pending_text

    # Drain remaining pages: advise prints the complete cyberPolicy count.
    for _ in range(5):
        if not selection.sync(size=2)["more"]:
            break
    else:
        pytest.fail("recheck did not drain")
    done_json = run(capsys, "advise", "--kind", "review")
    assert done_json["local_evidence"] == "available"
    codex = next(
        c for c in done_json["candidates"] if c["selector"] == "codex/gpt-astra"
    )
    assert codex["local_evidence"]["operations"]["content_filter"] == {
        "count": 3,
        "sample_size": 5,
    }
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
        assert harness_cli.main(["roster", "advise", "--kind", "review"]) == 0
    done_text = capsys.readouterr().out
    assert "content_filter 3/5" in done_text


def test_unrechecked_store_refuses_advise_while_report_and_handback_work(
    review_catalog: Path,
    local: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Capture,
) -> None:
    import sqlite3
    from contextlib import closing

    provider(review_catalog, "codex", ["gpt-1-astra"], [])
    provider(review_catalog, "claudeAgent", ["claude-opus-5-6", "claude-fable-5-2"], [])
    provider(review_catalog, "antigravity", ["gemini-4-neon"], [])

    host = review_catalog / "userdata" / "statev2.sqlite"
    old_req = (NOW - timedelta(days=3)).isoformat()
    old_done = (NOW - timedelta(days=3) + timedelta(minutes=1)).isoformat()
    mid_req = (NOW - timedelta(days=2)).isoformat()
    mid_done = (NOW - timedelta(days=2) + timedelta(minutes=1)).isoformat()
    payload = json.dumps(
        {
            "startedAt": old_req,
            "activeAttemptId": "a",
            "modelSelection": {"instanceId": "codex", "model": "gpt-1-astra"},
        }
    )
    with closing(sqlite3.connect(host)) as db:
        db.executescript("""
        CREATE TABLE effect_sql_migrations(migration_id INTEGER PRIMARY KEY);
        INSERT INTO effect_sql_migrations VALUES(169);
        CREATE TABLE orchestration_v2_projection_runs(
         run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
         requested_at TEXT, completed_at TEXT, payload_json TEXT);
        CREATE UNIQUE INDEX orchestration_v2_projection_runs_thread_ordinal_idx
         ON orchestration_v2_projection_runs(thread_id,ordinal);
        CREATE TABLE orchestration_v2_projection_provider_turns(
         thread_id TEXT, run_attempt_id TEXT, ordinal INTEGER, payload_json TEXT);
        CREATE INDEX orchestration_v2_projection_provider_turns_attempt_idx
         ON orchestration_v2_projection_provider_turns(run_attempt_id);
        CREATE TABLE orchestration_v2_projection_threads(
         thread_id TEXT PRIMARY KEY, project_id TEXT, payload_json TEXT);
        INSERT INTO orchestration_v2_projection_threads VALUES('t','opaque','{}');
        CREATE TABLE orchestration_v2_projection_turn_items(
         thread_id TEXT, run_id TEXT, node_id TEXT, type TEXT, status TEXT,
         updated_at TEXT, ordinal INTEGER, turn_item_id TEXT, payload_json TEXT);
        CREATE INDEX orchestration_v2_projection_turn_items_failed_error_idx
         ON orchestration_v2_projection_turn_items
         (thread_id,run_id,node_id,updated_at DESC,ordinal DESC,turn_item_id DESC)
         WHERE type='error' AND status='failed';
        INSERT INTO orchestration_v2_projection_provider_turns
         VALUES('t','a',1,'{"model":"gpt-1-astra"}');
        """)
        for idx in range(1, 4):
            db.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,'failed',?,?,?)",
                (f"c{idx}", idx, old_req, old_done, payload),
            )
            db.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES ('t',?,NULL,'error','failed','1',1,?,?)",
                (
                    f"c{idx}",
                    f"e{idx}",
                    json.dumps(
                        {"failure": {"class": "provider_error", "code": "cyberPolicy"}}
                    ),
                ),
            )
        for idx in range(4, 6):
            db.execute(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,'t',?,'completed',?,?,?)",
                (f"ok{idx}", idx, mid_req, mid_done, payload),
            )
        db.commit()

    monkeypatch.setattr(selection, "now_seconds", lambda: NOW.timestamp())
    assert not selection.sync(size=20)["more"]
    # Simulate a store filled by the build before stop_rules existed and never
    # refreshed with the new build: pending=0, cyberPolicy runs stored as 'other'.
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("UPDATE runs SET stop_class='other' WHERE status='failed'")
        cols = {r[1] for r in db.execute("PRAGMA table_info(state)")}
        if "stop_rules" in cols:
            db.execute("ALTER TABLE state DROP COLUMN stop_rules")
        db.commit()

    # Before sync: advise refuses to show stop counts; handback and report work.
    before_advise = run(capsys, "advise", "--kind", "review")
    assert before_advise["local_evidence"] == "not available"
    assert any(
        "sync pending" in w and "Run harness roster sync." in w
        for w in before_advise["warnings"]
    )
    assert all(c["local_evidence"] is None for c in before_advise["candidates"])
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
        assert harness_cli.main(["roster", "advise", "--kind", "review"]) == 0
    advise_before_text = capsys.readouterr().out
    assert (
        "sync pending" in advise_before_text
        and "Run harness roster sync." in advise_before_text
        and "content_filter" not in advise_before_text
    )

    assert (
        harness_cli.main(
            ["roster", "handback", "t", "--clean", "yes", "--kind", "review"]
        )
        == 0
    )
    assert "Recorded for run ok5" in capsys.readouterr().out

    assert harness_cli.main(["roster", "report"]) == 0
    report_before_text = capsys.readouterr().out
    assert (
        "codex/gpt-astra" in report_before_text
        and "first clean 1/1" in report_before_text
    )

    # Run the printed command through the real CLI: advise now prints content_filter 3/5.
    assert harness_cli.main(["roster", "sync"]) == 0
    capsys.readouterr()

    after_advise = run(capsys, "advise", "--kind", "review")
    assert after_advise["local_evidence"] == "available"
    codex = next(
        c for c in after_advise["candidates"] if c["selector"] == "codex/gpt-astra"
    )
    assert codex["local_evidence"]["operations"]["content_filter"] == {
        "count": 3,
        "sample_size": 5,
    }
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
        assert harness_cli.main(["roster", "advise", "--kind", "review"]) == 0
    assert "content_filter 3/5" in capsys.readouterr().out

    # Replace the T3 store (new inode) on an un-rechecked store: sync fails,
    # report and stored-run handback still work, and advise still shows no count.
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("ALTER TABLE state DROP COLUMN stop_rules")
        db.commit()
    replacement = host.with_name("statev2.new")
    replacement.write_bytes(host.read_bytes())
    replacement.replace(host)

    assert harness_cli.main(["roster", "sync"]) == 1
    assert "t3_run_source_changed" in capsys.readouterr().out

    assert (
        harness_cli.main(
            ["roster", "handback", "ok4", "--clean", "no", "--kind", "review"]
        )
        == 0
    )
    assert "Recorded for run ok4" in capsys.readouterr().out

    assert harness_cli.main(["roster", "report"]) == 0
    report_replaced_text = capsys.readouterr().out
    assert (
        "codex/gpt-astra" in report_replaced_text
        and "first clean 1/2" in report_replaced_text
    )

    replaced_advise = run(capsys, "advise", "--kind", "review")
    assert replaced_advise["local_evidence"] == "not available"
    assert all(c["local_evidence"] is None for c in replaced_advise["candidates"])
    with patch.object(catalog, "Catalog", partial(catalog.Catalog, now=NOW)):
        assert harness_cli.main(["roster", "advise", "--kind", "review"]) == 0
    replaced_text = capsys.readouterr().out
    assert "sync pending" in replaced_text and "content_filter" not in replaced_text
