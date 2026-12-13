"""Exercise the private report as a standalone skill, without provider calls."""

import ast
import json
import runpy
from pathlib import Path
from typing import Any

import pytest

SKILL = Path(__file__).resolve().parents[1] / "skills" / "session-retro"
SCRIPT = SKILL / "scripts" / "report.py"
REPORT = runpy.run_path(str(SCRIPT))


def test_standalone_syntax_survives_workspace_formatting() -> None:
    ast.parse(SCRIPT.read_text(encoding="utf-8"), feature_version=(3, 10))


def example() -> dict[str, Any]:
    guide = (SKILL / "references" / "report.md").read_text(encoding="utf-8")
    blocks = [json.loads(part.split("```")[0]) for part in guide.split("```json\n")[1:]]
    return {**blocks[0], "aggregate": blocks[1]}


def render(sessions: object, **other: object) -> str:
    doc = {
        "scope": "A selection",
        "summary": "Check retries.",
        "sessions": sessions,
        **other,
    }
    return REPORT["render"](json.dumps(doc))


def test_guide_inputs_share_the_same_counter() -> None:
    data = example()
    aggregate = data.pop("aggregate")
    page = REPORT["render"](json.dumps(data))
    assert "2 of 2 rated" in page and data["actions"][0]["prompt"] in page
    assert "5 of 12" in (partial := render(aggregate))
    assert "4 of 5 rated" in partial and "4 of 12" not in partial
    assert partial == render(
        [
            *({"id": f"S{i}", "outcome": "fully"} for i in range(1, 4)),
            {"id": "S4", "outcome": "mostly"},
            {"id": "S5", "outcome": "unclear"},
            *({"id": f"S{i}"} for i in range(6, 13)),
        ]
    )


def test_unknown_is_distinct_from_zero_and_assessed_but_unclear() -> None:
    assert "0 of" not in render({"total": 12})
    assert "0 of 0" not in render({"total": 0})
    counts = dict.fromkeys(["fully", "mostly", "partial", "missed", "unclear"], 0)
    assert "0 of 0" not in render({"outcomes": counts})
    counts["unclear"] = 1
    assert "0 of 1 rated" in render({"outcomes": counts})
    assert "0 of 1 rated" not in render([{"id": "S1"}])


def test_session_tags_count_once_and_scale() -> None:
    rows = [{"id": f"S{i}", "friction": ["Retries", "Retries"]} for i in range(1, 1001)]
    page = render(rows)
    assert "1,000" in page and "2,000" not in page
    assert page == render(
        {"total": 1000}, charts={"Friction by session": {"Retries": 1000}}
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"total": True},
        {"total": -1},
        {"total": 2.5},
        {"total": 1, "typo": 12},
        {"outcomes": {"fully": 1}},
        {"total": 1, "outcomes": example()["aggregate"]["outcomes"]},
        [{"id": "S1"}, {"id": "S1"}],
        [{"id": "S2", "outcome": "passed"}],
        [{"id": "S1", "friction": "word"}],
        [{"id": "S1", "goal": " "}],
        "a raw conversation",
    ],
)
def test_bad_inputs_do_not_turn_into_plausible_counts(bad: object) -> None:
    with pytest.raises(ValueError):
        render(bad)


def test_ambiguous_or_malformed_input_stays_private() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        REPORT["render"]('{"scope":"secret note","scope":"two"}')
    with pytest.raises(ValueError):
        render([], stats={"calls": -1})
    with pytest.raises(ValueError):
        render([], actions=[{"change": "Missing evidence"}])
    with pytest.raises(ValueError):
        render([{"id": "S1", "goal": "Fix"}], charts={"Goals by session": {"Fix": 13}})
    with pytest.raises(ValueError):
        render([{"id": "S1"}], stats={"Rated sessions": 5})
    with pytest.raises(ValueError):
        render([], stats={"Calls": 4, " Calls": 12})
    with pytest.raises(ValueError):
        render(
            [{"id": "S1", "outcome": "mostly"}],
            charts={"Outcomes by session": {"Fully met": 4}},
        )


def test_plain_text_everywhere_no_external_assets() -> None:
    markup = '<b time="now">A & B</b>'
    page = render(
        {"total": 2},
        keep=[markup],
        limits=[markup],
        stats={markup: 4},
        charts={markup: {markup: 0}},
        actions=[dict.fromkeys(["finding", "change", "check", "prompt"], markup)],
    )
    assert page.count("&lt;b time=&quot;now&quot;&gt;A &amp; B&lt;/b&gt;") == 9
    for forbidden in ("<b time", "<script", " src=", " href=", "@import", "url("):
        assert forbidden not in page


def test_private_file_no_replace_or_partial_on_invalid_data(tmp_path: Path) -> None:
    target = tmp_path / "retro.html"
    write = REPORT["write"]
    with pytest.raises(ValueError):
        write(target, "{}")
    assert not target.exists()
    body = json.dumps(
        {"scope": "One chat", "summary": "Try again.", "sessions": [{"id": "S1"}]}
    )
    write(target, body)
    assert target.stat().st_mode & 0o077 == 0
    before = target.read_bytes()
    with pytest.raises(FileExistsError):
        write(target, body.replace("again", "something new"))
    assert target.read_bytes() == before


def comparison_example() -> dict[str, Any]:
    doc = (SKILL / "references" / "compare.md").read_text(encoding="utf-8")
    return json.loads(doc.split("```json\n", 1)[1].split("\n```", 1)[0])


def test_compare_successive_reports_preserves_denominators() -> None:
    doc = comparison_example()
    output = REPORT["render"](json.dumps(doc))
    assert "Earlier · 2 of 4" in output and "Now · 1 of 5" in output
    assert "Lower by 30.0 percentage points" in output
    assert "width:50.000%" in output and "width:20.000%" in output
    assert "width:100.000%" not in output
    assert "1 of 6" not in output
    doc["sessions"] = [{"id": f"S{i}", "friction": []} for i in range(1, 6)] + [
        {"id": "S6"}
    ]
    doc["sessions"][0]["friction"] = ["Owner missing", "Owner missing"]
    assert REPORT["render"](json.dumps(doc)) == output
    doc["sessions"][0]["friction"] = []
    assert "Lower by 50.0" in REPORT["render"](json.dumps(doc))
    doc["sessions"] = [{"id": "S1", "friction": ["Owner missing"]}]
    assert "Higher by 50.0" in REPORT["render"](json.dumps(doc))


def test_missing_evidence_and_unmatched_scopes_withhold_the_change() -> None:
    doc = comparison_example()
    comp = doc["comparison"]
    comp["comparable"] = False
    withheld = REPORT["render"](json.dumps(doc))
    assert "Different conditions. Change withheld" in withheld
    assert 'class="bar"' not in withheld
    comp["comparable"] = True
    comp["track"][0]["use_verified"] = False
    assert "Skill use unverified. Change withheld" in REPORT["render"](json.dumps(doc))
    comp["track"][0]["use_verified"] = True
    unassessed: list[object] = [
        {"total": 5},
        {"total": 5, "friction": {"assessed": 4, "counts": {}}},
        [{"id": "S1"}],
    ]
    for sessions in unassessed:
        doc["sessions"] = sessions
        output = REPORT["render"](json.dumps(doc))
        assert (
            "Missing assessment. Change withheld" in output and "now unknown" in output
        )
        assert "percentage points" not in output


def test_comparison_refuses_invalid_denominators_and_escapes_text() -> None:
    doc = comparison_example()
    sample = doc["comparison"]["earlier"]["sessions"]["friction"]
    sample["assessed"] = 5
    with pytest.raises(ValueError):
        REPORT["render"](json.dumps(doc))
    sample["assessed"] = 1
    with pytest.raises(ValueError):
        REPORT["render"](json.dumps(doc))
    sample["assessed"] = 4
    doc["comparison"]["track"][0]["skill"] = "<test>"
    doc["comparison"]["basis"] = "a & b"
    output = REPORT["render"](json.dumps(doc))
    assert "&lt;test&gt;" in output and "a &amp; b" in output and "<test>" not in output
    doc["comparison"]["track"] *= 2
    with pytest.raises(ValueError):
        REPORT["render"](json.dumps(doc))
