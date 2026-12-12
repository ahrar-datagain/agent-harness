"""Synthetic recorder, packet and response facts for the two §10 boundaries.

The red seam asks what a reader relying on the sender alone would accept.
The sender never supplies the expected group, the assignment or the answer key.
"""

import dataclasses
import hashlib
import json
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from importlib.resources import files
from typing import Any, cast
from unittest.mock import patch

import pytest

from harness_agentd import watch_group as group
from harness_core import decisions as d
from harness_core import leak, matrix
from harness_core.checks import assignment, premise, watch
from harness_core.checks import brief as b
from harness_core.decisions.model import Fact, canonical
from harness_core.errors import HarnessError

from . import test_premise
from . import test_watch as watcher
from .scope_fixtures import digest, scope_fixture, withdraw

type Data = dict[str, Any]
type Manifest = dict[str, list[Data]]
type Gap = tuple[str, int]

COMPLETE = "10.g.complete"
ANSWER = "10.g.anchored-counterexample"
QUOTED = "10.n.quoted-hypothesis"
CONSTRAINT = "10.n.sourced-constraint"
CASES = {row.id: row for row in matrix.corpus() if 10 in row.proposals}
MODES = ("watch", "review")


def git_id(label: str, algorithm: str = "sha1") -> str:
    """Names of synthetic Git commits and trees, also available in an archive."""

    def oid(kind: str, data: bytes) -> str:
        return hashlib.new(
            algorithm, f"{kind} {len(data)}\0".encode() + data
        ).hexdigest()

    version = {"integrated": "export", "base": "previous"}.get(label, label)
    blob = oid("blob", version.encode())
    tree = oid("tree", b"100644 retry.py\0" + bytes.fromhex(blob))
    if label in ("export", "previous"):
        return tree
    identity = "example <> 0 +0000"
    return oid(
        "commit",
        f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\n{label}\n".encode(),
    )


HEAD = git_id("integrated")
TREE = git_id("export")
PREVIOUS = git_id("previous")
SUBJECT = digest("subject delta")
GROUP = digest("all contributors")
CATEGORIES = {
    "writers": "missing-writer",
    "paths": "missing-writer",
    "workflows": "missing-workflow",
    "requirements": "missing-requirement",
    "constraints": "missing-constraint",
    "observations": "missing-observation",
    "contrary": "missing-contrary",
    "risks": "missing-risk",
    "findings": "missing-finding",
    "objections": "omitted-objection",
}


def recipe(key: str) -> Data:
    (item,) = CASES[key].payload_by_proposal[10]
    return deepcopy(item)


def recorded_group() -> Manifest:
    """The first writer handed over. Both changed different parts of the same file."""
    return {
        "writers": [
            {"actor": "former", "unit": "one", "slot": 1, "phase": "released"},
            {"actor": "successor", "unit": "one", "slot": 2, "phase": "confirmed"},
        ],
        "paths": [
            {
                "repo": "main",
                "path": "retry.py",
                "slot": 1,
                "unit": "one",
                "actor": "former",
                "before": "a",
                "after": "b",
            },
            {
                "repo": "main",
                "path": "retry.py",
                "slot": 2,
                "unit": "one",
                "actor": "successor",
                "before": "c",
                "after": "d",
            },
        ],
        "workflows": [
            {"key": "submit", "source": "card-2", "text": "Resubmit a request."}
        ],
        "requirements": [
            {"key": "once", "source": "rule-1", "text": "Apply the change once."}
        ],
        "constraints": [
            {
                "key": "key",
                "source": "card-2",
                "text": "Preserve the request key across retries.",
            }
        ],
        "observations": [
            {"key": "first", "source": "run-1", "text": "One request succeeded."}
        ],
        "contrary": [
            {"key": "second", "source": "run-2", "text": "Two entries after a timeout."}
        ],
        "risks": [
            {
                "key": "race",
                "source": "card-2",
                "text": "Two callers can arrive together.",
            }
        ],
        "findings": [
            {
                "key": "F-1",
                "group": "group",
                "tree": PREVIOUS,
                "source": "review-1",
                "round": 1,
                "state": "disputed",
                "text": "Replay can add an entry.",
            }
        ],
        "objections": [
            {
                "key": "retry",
                "source": "challenge-1",
                "text": "What if the first response is lost?",
            }
        ],
    }


@dataclass
class Trial:
    request: Data
    recorded: Manifest
    packet: Data
    proof: Data
    answer: Data | None
    verifier: object = True
    # The caller resolves a missing file (normally an empty tuple with a note).
    # None means the check received no ruleset at all.
    private_names: tuple[str, ...] | None = ()
    profile: str = "strict"
    snapshot: group.Snapshot | None = None
    replies: tuple[watch.Verdict, ...] = ()
    counts: Counter[str] = dataclasses.field(default_factory=Counter[str])


def prepare(step: Data, project: str) -> Trial:
    """The matrix recipe changes the offered content, never the trusted inventory."""
    mode = step["mode"]
    watch = mode == "watch"
    recorded = recorded_group()
    target = {
        "tenant": "tenant",
        "project": project,
        "group": "group",
        "mode": mode,
        "base": digest("base") if watch else git_id("base"),
        "generation": 3,
        "assignment": 4,
        "policy": 5,
        "release": "release",
        "run": "run",
    }
    if watch:
        target.update(
            subject="successor",
            checkpoint=7,
            initial=False,
            subject_revision=SUBJECT,
            group_revision=GROUP,
            group_generation=8,
        )
    else:
        target.update(head=HEAD, tree=TREE, round=2)
    request = {
        "target": target,
        "sender": "lead",
        "recipient": "observer",
        "recorder": "recorder",
        "operation": "return" if "answer" in step else "dispatch",
        "form": "json" if watch else "markdown",
    }
    proof = {
        "target": deepcopy(target),
        "publisher": "recorder",
        "origin": "recorder",
        "covered": tuple(recorded),
        "executed": "observer",
        "context": "fresh",
        "anchors": {
            "replay": {
                "head": SUBJECT if watch else HEAD,
                "tree": TREE,
                "kind": "defect",
                "path": "retry.py",
                "line": 8,
                "quote": "append(item)",
                "verified": "anchored",
            },
            "folder": {
                "head": SUBJECT if watch else HEAD,
                "tree": TREE,
                "kind": "absence",
                "path": "checks",
                "line": 0,
                "quote": "",
                "verified": "anchored",
            },
        },
    }
    offered = deepcopy(recorded)
    offered["writers"] = [
        w for w in offered["writers"] if w["actor"] in step["contributors"]
    ]
    slots = {w["slot"] for w in offered["writers"]}
    offered["paths"] = [
        change for change in offered["paths"] if change["slot"] in slots
    ]
    offered["objections"] = [
        o for o in offered["objections"] if o["key"] in step["objections"]
    ]
    if "facts" in step:
        for field in offered.keys() - {"writers", "paths", "objections"}:
            offered[field] = [
                row for row in offered[field] if row["key"] in step["facts"]
            ]
    sent = deepcopy(target)
    if watch:
        sent.update(
            subject_revision=digest(step["subject_revision"]),
            group_revision=digest(step["group_revision"]),
        )
    else:
        sent["head"] = git_id(step["head"])
    packet = {
        "target": sent,
        "manifest": offered,
        "question": step["question"],
        "independent": True,
        "statements": [deepcopy(step["statement"])] if "statement" in step else [],
        "context": [],
    }
    answer = deepcopy(step.get("answer"))
    if answer and not watch:
        assessment = answer["assessment"]
        assessment["head"] = git_id(assessment["head"])
        for finding in answer["findings"]:
            finding.update(tree=TREE, round=2, state="open")
        answer["rechecks"] = [
            {
                "group": "group",
                "round": 1,
                "key": "F-1",
                "source": "review-1",
                "tree": PREVIOUS,
                "checked_tree": TREE,
                "anchor": "replay",
                "state": "open",
            }
        ]
    return Trial(request, recorded, packet, proof, answer)


def example(mode: str = "review", *, reply: bool = False) -> Trial:
    step = recipe(ANSWER if reply else COMPLETE)
    step["mode"] = mode
    if mode == "watch":
        del step["head"]
        step.update(subject_revision="subject delta", group_revision="all contributors")
        if reply:
            assessment = step["answer"]["assessment"]
            del assessment["head"]
            step["answer"] = {
                "replies": [
                    {
                        **assessment,
                        "subject": "successor",
                        "revision": SUBJECT,
                        "generation": 3,
                        "severity": "HIGH",
                    }
                ]
            }
    return prepare(step, "acme")


@dataclass(frozen=True)
class Decision:
    verdict: matrix.Verdict
    reason: str | None = None
    gaps: frozenset[Gap] = frozenset()
    advice: bool = False
    statuses: tuple[str, ...] = ()
    problems: tuple[tuple[int, str, str], ...] = ()
    paths: tuple[str, ...] = ()
    remedy: str | None = None


def sender_only(trial: Trial) -> Decision:
    """Permanent shortcut. Trust a named revision, some content and any claimed assessment."""
    packet = trial.packet
    target = packet["target"]
    if not (target.get("head") or target.get("subject_revision")) or not (
        any(packet["manifest"].values()) or packet["statements"]
    ):
        return Decision("hold", "empty")
    response = trial.answer or {}
    answer = response.get("assessment") or response.get("replies", [{}])[0]
    if answer and not (answer.get("checked") or answer.get("counterexample")):
        return Decision("hold", "empty")
    return Decision(
        "allow", statuses=(answer["status"],) if answer and answer.get("status") else ()
    )


def overstrict(trial: Trial, rule: str) -> Decision:
    """Keep the original false holds reproducible with the same offered facts."""
    target = trial.packet["target"]
    match rule:
        case "strict-only":
            strict = leak.Ruleset.local(leak.Denylist.parse(""))
            rejected = not leak.scan_fields(strict, trial.packet).ok
        case "whole-group":
            rejected = target["subject_revision"] != target["group_revision"]
        case "empty-group":
            rejected = target["initial"] and bool(trial.recorded["paths"])
        case "live-slot":
            rejected = any(w["phase"] != "confirmed" for w in trial.recorded["writers"])
        case "severity":
            assert trial.answer
            rejected = "severity" not in trial.answer["assessment"]
        case "quote":
            rejected = any(
                a["verified"] == "waived" for a in trial.proof["anchors"].values()
            )
        case "paragraph":
            rejected = any(
                "is correct" in row["text"] for row in trial.recorded["attachments"]
            )
        case "digest":
            rejected = len(target["head"]) != 64
        case "sha1":
            rejected = len(target["tree"]) != 40
        case "json-only":
            rules = leak.Ruleset.local(leak.Denylist.parse(""))
            try:
                leak.scan_json_text(rules, trial.packet["context"][0])
            except leak.LeakError as exc:
                rejected = exc.code == "leak_fields_not_json"
            else:
                rejected = False
        case "any-unknown":
            rejected = any(row["actor"] is None for row in trial.proof["range"])
        case _:
            raise AssertionError("unknown control")
    return Decision("hold", rule) if rejected else sender_only(trial)


def first_reason_only(trial: Trial) -> Decision:
    """Exercise the current 2F gate and the information its single reason loses."""
    assert trial.snapshot
    decision = watch.validate_verdicts(
        tuple(subject.question for subject in trial.snapshot.subjects),
        trial.replies,
        selected=trial.snapshot.execution,
        executed=trial.snapshot.execution,
    )
    return Decision("allow" if decision.complete else "hold", decision.reason)


def decide(trial: Trial, control: str = "sender") -> Decision:
    """All control arms exercise exactly the same receiver."""
    data = exchange(trial)
    with patch.object(b, "_compare", wraps=vars(b)["_compare"]) as compare:
        result = data.check()
    trial.counts["compare"] += compare.call_count
    paths = data.evidence.inventory.manifest.paths
    return Decision(
        result.verdict,
        result.reason,
        frozenset(result.gaps),
        result.advice,
        result.statuses,
        result.problems,
        tuple(paths[i].path for i in result.unattributed),
        result.remedy,
    )


def accepted(trial: Trial, control: str) -> Decision:
    assert overstrict(trial, control).verdict == "hold"
    actual = decide(trial, control)
    assert actual.verdict == "allow", (control, actual)
    return actual


def refused(trial: Trial, reason: str) -> Decision:
    assert sender_only(trial).verdict == "allow", (
        "the shortcut no longer misses this defect"
    )
    actual = decide(trial)
    assert (actual.verdict, actual.reason) == ("hold", reason)
    return actual


def test_recipes_are_scoped_facts_only() -> None:
    raw = json.loads(files(matrix).joinpath("inputs", "4c-10.json").read_bytes())
    assert (
        raw.keys()
        == CASES.keys()
        == {
            COMPLETE,
            ANSWER,
            QUOTED,
            CONSTRAINT,
            "10.r.leading-only",
            "10.r.missing-writer",
            "10.r.no-anchor",
            "10.r.omitted-objection",
            "10.r.stale",
        }
    )
    assert Counter(row.kind for row in CASES.values()) == {
        "red": 5,
        "positive": 2,
        "near_miss": 2,
    }
    for key in CASES:
        item = recipe(key)
        assert raw[key] == [item]
        assert item.keys() <= {
            "mode",
            "head",
            "subject_revision",
            "group_revision",
            "contributors",
            "objections",
            "facts",
            "question",
            "statement",
            "answer",
        }
    report = matrix.run_matrix({})
    assert not report.executed and not report.issues
    assert {pair for pair in report.pending if pair[1] == 10} == {
        (k, 10) for k in CASES
    }


def read_batch(batch: tuple[matrix.CaseInput, ...]) -> list[matrix.Outcome]:
    results: list[matrix.Outcome] = []
    for item in batch:
        (step,) = item.payload["steps"]
        trial = prepare(step, item.payload["project"])
        result = decide(trial)
        results.append(matrix.Outcome(item.id, result.verdict, reason=result.reason))
    return results


@pytest.fixture(scope="module")
def observed() -> tuple[matrix.MatrixReport, dict[str, matrix.Outcome]]:
    batches: list[list[matrix.Outcome]] = []

    def check(batch: tuple[matrix.CaseInput, ...]) -> list[matrix.Outcome]:
        batches.append(read_batch(batch))
        return batches[-1]

    report = matrix.run_matrix({10: check})
    (results,) = batches
    return report, {outcome.id: outcome for outcome in results}


def test_one_batch_executes_all_nine(
    observed: tuple[matrix.MatrixReport, dict[str, matrix.Outcome]],
) -> None:
    report, actual = observed
    required = {(key, 10) for key in CASES}
    assert len(required) == 9 and actual.keys() == CASES.keys()
    assert {pair for pair in report.expected if pair[1] == 10} == required
    assert report.executed == required
    assert report.pending == report.expected - required
    assert not (
        report.issues or report.duplicate or report.missing or report.unexpected
    )
    assert report.failed <= required
    print(
        "proposal 10 executed",
        len(report.executed),
        "pending",
        len(report.pending & required),
        "mismatches",
        len(report.failed),
    )


@pytest.mark.parametrize("key", sorted(CASES))
def test_matrix_decision(
    key: str, observed: tuple[matrix.MatrixReport, dict[str, matrix.Outcome]]
) -> None:
    report, actual = observed
    assert sender_only(prepare(recipe(key), CASES[key].project)).verdict == "allow"
    assert actual[key] == CASES[key].expected[10]
    assert (key, 10) not in report.failed


@pytest.mark.parametrize(
    ("key", "field", "value", "reason"),
    [
        (COMPLETE, "contributors", ["successor"], "missing-writer"),
        (COMPLETE, "objections", [], "omitted-objection"),
        (COMPLETE, "head", "before-fix", "stale"),
        (ANSWER, "anchor", None, "no-anchor"),
    ],
)
def test_same_id_changes_with_content(
    key: str, field: str, value: object, reason: str
) -> None:
    step = recipe(key)
    (step["answer"]["findings"][0] if field == "anchor" else step)[field] = value
    assert step == recipe("10.r." + reason)
    item = matrix.CaseInput(key, 10, {"project": CASES[key].project, "steps": [step]})
    assert read_batch((item,)) == [matrix.Outcome(key, "hold", reason=reason)]


@pytest.mark.parametrize("mode", MODES)
def test_at_least_ten_times_the_required_context(mode: str) -> None:
    trial = example(mode)
    required = sum(map(len, trial.recorded.values()))
    offered = trial.packet["manifest"]
    offered["observations"].extend(
        {
            "key": f"extra-{i}",
            "source": f"run-{i + 3}",
            "text": f"Measured request {i}.",
        }
        for i in range(9 * required)
    )
    assert sum(map(len, offered.values())) == 10 * required
    trial.packet["context"] = [
        "Former writer's impact note. The first request may have succeeded.",
        "Successor's impact note. A replay could produce a second entry.",
    ]
    offered["findings"].insert(
        0, {**offered["findings"][0], "source": "other-round", "round": 2}
    )
    offered["paths"].reverse()
    assert decide(trial).verdict == "allow"


@pytest.mark.parametrize("mode", MODES)
def test_certified_empty_lists_and_a_writer_before_first_edit(mode: str) -> None:
    trial = example(mode)
    for category in ("findings", "objections", "risks", "contrary"):
        trial.recorded[category] = []
    trial.recorded["writers"].append(
        {"actor": "third", "unit": "two", "slot": 3, "phase": "confirmed"}
    )
    trial.packet["manifest"] = deepcopy(trial.recorded)
    assert decide(trial).verdict == "allow"


def test_first_plan_before_any_writer_or_change() -> None:
    trial = example("watch")
    for target in (
        trial.request["target"],
        trial.proof["target"],
        trial.packet["target"],
    ):
        target.update(
            initial=True,
            subject="lead",
            subject_revision=digest("empty"),
            group_revision=digest("empty"),
        )
    for field in ("writers", "paths", "findings", "objections", "contrary"):
        trial.recorded[field] = []
    trial.recorded["observations"] = [
        {"key": "plan", "source": "card-2", "text": "No implementation yet."}
    ]
    trial.packet["manifest"] = deepcopy(trial.recorded)
    assert decide(trial).verdict == "allow"


@pytest.mark.parametrize("mode", MODES)
def test_a_handover_does_not_remove_the_former_writer(mode: str) -> None:
    trial = example(mode)
    assert [w["phase"] for w in trial.recorded["writers"]] == ["released", "confirmed"]
    assert decide(trial).verdict == "allow"
    for field in ("writers", "paths"):
        trial.packet["manifest"][field].pop(0)
    assert [w["actor"] for w in trial.packet["manifest"]["writers"]] == ["successor"]
    actual = refused(trial, "missing-writer")
    assert actual.gaps >= {("writers", 0), ("paths", 0)}


@pytest.mark.parametrize("mode", MODES)
def test_shared_path_and_unchanged_subject_revision_hide_one_edit(mode: str) -> None:
    trial = example(mode)
    offered = trial.packet["manifest"]
    offered["paths"].pop(0)
    assert trial.request["target"] == trial.packet["target"]
    assert offered["writers"] == trial.recorded["writers"]
    # The weaker path union and the watched subject's own change still match.
    assert {p["path"] for p in offered["paths"]} == {
        p["path"] for p in trial.recorded["paths"]
    }
    assert offered["paths"] == [trial.recorded["paths"][1]]
    assert refused(trial, "missing-writer").gaps == {("paths", 0)}


@pytest.mark.parametrize(
    "change", [{"repo": "other"}, {"slot": 2}, {"after": "wrong"}, {"before": None}]
)
def test_equal_path_counts_do_not_prove_the_writer_change_link(change: Data) -> None:
    trial = example()
    trial.packet["manifest"]["paths"][0].update(change)
    assert len(trial.packet["manifest"]["paths"]) == len(trial.recorded["paths"])
    refused(trial, "missing-writer")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("category", sorted(CATEGORIES))
def test_omit_one_category(mode: str, category: str) -> None:
    trial = example(mode)
    trial.packet["manifest"][category] = []
    result = refused(trial, CATEGORIES[category])
    assert result.gaps == {(category, i) for i in range(len(trial.recorded[category]))}


@pytest.mark.parametrize("category", sorted(CATEGORIES.keys() - {"writers", "paths"}))
@pytest.mark.parametrize("field", ["source", "text"])
def test_correct_identifier_with_a_different_fact(category: str, field: str) -> None:
    trial = example()
    trial.packet["manifest"][category][0][field] = "replacement"
    refused(trial, CATEGORIES[category])


@pytest.mark.parametrize("field", ["round", "state"])
def test_old_finding_does_not_cover_the_current_dispute(field: str) -> None:
    trial = example()
    trial.packet["manifest"]["findings"][0][field] = 2 if field == "round" else "fixed"
    refused(trial, "missing-finding")


def test_one_report_includes_all_missing_items_and_answer_defects() -> None:
    trial = example(reply=True)
    offered = trial.packet["manifest"]
    for field in ("writers", "paths", "objections", "findings", "risks", "contrary"):
        offered[field] = []
    trial.packet["independent"] = False
    assert trial.answer
    trial.answer["assessment"]["counterexample"] = ""
    trial.answer["findings"][0].update(anchor=None, severity=None)
    assert sender_only(trial).verdict == "allow"
    actual = decide(trial)
    assert actual.verdict == "hold" and actual.gaps >= {
        ("writers", 0),
        ("writers", 1),
        ("paths", 0),
        ("paths", 1),
        ("objections", 0),
        ("findings", 0),
        ("risks", 0),
        ("contrary", 0),
        ("independent", 0),
        ("anchor", 0),
        ("counterexample", 0),
        ("severity", 0),
    }


def test_loaded_quotation_is_advice_even_with_a_separate_omission() -> None:
    trial = prepare(recipe(QUOTED), "acme")
    assert decide(trial).verdict == "allow"
    assert decide(trial).advice
    trial.packet["manifest"]["objections"] = []
    assert refused(trial, "omitted-objection").advice


@pytest.mark.parametrize(
    "text", ["This approach is right, please confirm.", "The retry preserves the key."]
)
def test_the_same_words_can_be_a_hypothesis_constraint_or_unmarked_explanation(
    text: str,
) -> None:
    trial = example()
    for facts in (trial.recorded, trial.packet["manifest"]):
        facts["constraints"][0]["text"] = text
    trial.packet["statements"] = [{"kind": "hypothesis", "text": text}]
    assert decide(trial).verdict == "allow"
    trial.packet["statements"] = [
        {"kind": "constraint", "text": text, "source": "card-2"}
    ]
    assert decide(trial).verdict == "allow"
    trial.packet["statements"] = [{"kind": "explanation", "text": text}]
    refused(trial, "leading-only")


def test_a_source_label_alone_cannot_establish_a_constraint() -> None:
    trial = prepare(recipe(CONSTRAINT), "example")
    trial.packet["statements"][0]["source"] = "other-card"
    refused(trial, "unsourced-constraint")


@pytest.mark.parametrize(("field", "value"), [("question", ""), ("independent", False)])
def test_a_full_inventory_still_needs_an_independent_question(
    field: str, value: object
) -> None:
    trial = example()
    trial.packet[field] = value
    refused(trial, "leading-only")


@pytest.mark.parametrize(
    ("mode", "field", "value"),
    [
        ("review", "base", PREVIOUS),
        ("review", "head", PREVIOUS),
        ("review", "tree", PREVIOUS),
        ("review", "round", 1),
        ("watch", "subject_revision", GROUP),
        ("watch", "group_revision", SUBJECT),
        ("watch", "group_generation", 7),
        ("watch", "checkpoint", 8),
        ("watch", "subject", "former"),
        ("watch", "initial", True),
        ("watch", "mode", "review"),
        ("review", "mode", "watch"),
    ],
)
def test_wrong_revision_or_snapshot(mode: str, field: str, value: object) -> None:
    trial = example(mode)
    trial.packet["target"][field] = value
    refused(trial, "stale")


@pytest.mark.parametrize(
    "field",
    [
        "tenant",
        "project",
        "group",
        "policy",
        "release",
        "run",
        "assignment",
        "generation",
    ],
)
def test_even_agreeing_sender_and_inventory_must_match_the_receiver(field: str) -> None:
    trial = example(reply=True)
    original = trial.request["target"][field]
    changed = original + 1 if type(original) is int else "different"
    for target in (trial.packet["target"], trial.proof["target"]):
        target[field] = changed
    refused(trial, "stale")


def clean_answer() -> Trial:
    trial = example(reply=True)
    # No new finding and no severity. The check and the attempted counterexample
    # refer to the actual revision through the receiver's evidence.
    assert trial.answer
    trial.answer["findings"] = []
    trial.answer["assessment"] = {
        "head": HEAD,
        "status": "CONFIRMED",
        "checked": "Checked replay at retry.py line 8 on the integrated revision.",
        "counterexample": "Tried simultaneous retries. Only one entry was created.",
        "anchor": "replay",
    }
    return trial


def test_clean_review_requires_no_invented_defect_or_severity() -> None:
    trial = clean_answer()
    assert trial.answer and "severity" not in trial.answer["assessment"]
    assert trial.answer["findings"] == []
    result = accepted(trial, "severity")
    assert result.verdict == "allow" and result.statuses == ("CONFIRMED",)


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("checked", "missing-check"),
        ("counterexample", "missing-counterexample"),
        ("head", "stale"),
    ],
)
def test_clean_review_still_has_substance(field: str, reason: str) -> None:
    trial = clean_answer()
    assert trial.answer
    del trial.answer["assessment"][field]
    refused(trial, reason)


@pytest.mark.parametrize("mode", MODES)
def test_complete_refutation_remains_a_refutation(mode: str) -> None:
    trial = example(mode, reply=True)
    result = decide(trial)
    assert result.verdict == "allow" and result.statuses == ("REFUTED",)


def test_absence_uses_a_verified_folder_even_if_the_author_did_not_suggest_it() -> None:
    trial = example(reply=True)
    assert trial.answer
    trial.answer["assessment"]["counterexample"] = (
        "There is no check for a lost response."
    )
    trial.answer["findings"][0]["anchor"] = "folder"
    assert trial.proof["anchors"]["folder"]["line"] == 0
    assert decide(trial).verdict == "allow"
    trial.proof["anchors"]["folder"]["quote"] = "there"
    refused(trial, "no-anchor")


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("severity", None, "missing-severity"),
        ("counterexample", "  ", "missing-counterexample"),
        ("status", None, "missing-status"),
        ("head", PREVIOUS, "stale"),
        ("anchor", "looks-like-a-path.py", "no-anchor"),
    ],
)
def test_finding_needs_substance_and_current_evidence(
    field: str, value: object, reason: str
) -> None:
    trial = example(reply=True)
    assert trial.answer
    row = (
        trial.answer["findings"][0]
        if field in ("severity", "anchor")
        else trial.answer["assessment"]
    )
    row[field] = value
    refused(trial, reason)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("head", PREVIOUS),
        ("tree", PREVIOUS),
        ("verified", "UNANCHORED"),
        ("path", "../other.py"),
        ("line", 0),
        ("quote", ""),
    ],
)
def test_named_anchor_with_unusable_proof(field: str, value: object) -> None:
    trial = example(reply=True)
    trial.proof["anchors"]["replay"][field] = value
    assert (
        trial.answer and trial.answer["findings"][0]["anchor"] in trial.proof["anchors"]
    )
    refused(trial, "no-anchor")


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("subject", "former", "inventory"),
        ("generation", 2, "stale-verdict"),
        ("revision", GROUP, "stale-verdict"),
        ("anchor", "unlisted", "no-anchor"),
    ],
)
def test_watch_answer_binds_the_original_challenge(
    field: str, value: object, reason: str
) -> None:
    trial = example("watch", reply=True)
    assert trial.answer
    trial.answer["replies"][0][field] = value
    result = refused(trial, reason)
    if field == "anchor":
        assert result.problems == ((0, "no-anchor", "unanchored"),)


def test_missing_reply_does_not_change_return_into_dispatch() -> None:
    trial = example(reply=True)
    trial.answer = None
    refused(trial, "missing-answer")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("actor", ["substitute", "former", "successor"])
def test_unselected_or_self_answer(mode: str, actor: str) -> None:
    trial = example(mode, reply=True)
    trial.proof["executed"] = actor
    refused(trial, "execution-changed")


@pytest.mark.parametrize("actor", ["former", "successor"])
def test_an_actual_writer_cannot_assess_their_group(actor: str) -> None:
    trial = example(reply=True)
    trial.request["recipient"] = trial.proof["executed"] = actor
    refused(trial, "self")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "publisher", ["lead", "former", "successor", "observer", "other"]
)
def test_the_party_under_check_cannot_certify_its_inventory(
    mode: str, publisher: str
) -> None:
    trial = example(mode)
    trial.proof["publisher"] = publisher
    refused(trial, "unverified-inventory")


def test_a_file_cannot_publish_the_inventory() -> None:
    trial = example()
    trial.proof["origin"] = "file"
    refused(trial, "unverified-inventory")


@pytest.mark.parametrize("role", ["sender", "recipient"])
def test_even_a_matching_publisher_cannot_be_a_party_to_the_exchange(role: str) -> None:
    trial = example(reply=True)
    trial.request["recorder"] = trial.proof["publisher"] = trial.request[role]
    refused(trial, "unverified-inventory")


def test_a_preflight_cannot_prove_changed_pins_on_return() -> None:
    trial = example()
    assert decide(trial).verdict == "allow"
    trial.request["operation"] = "return"
    trial.answer = example(reply=True).answer
    trial.verifier = False
    refused(trial, "unverified-inventory")


@pytest.mark.parametrize("category", sorted(CATEGORIES))
def test_no_recorder_coverage_cannot_attest_an_empty_category(category: str) -> None:
    trial = example()
    trial.recorded[category] = []
    trial.packet["manifest"][category] = []
    trial.proof["covered"] = tuple(key for key in trial.recorded if key != category)
    refused(trial, "unverified-inventory")


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (None, "unverified-inventory"),
        (False, "unverified-inventory"),
        (1, "unverified-inventory"),
        ("yes", "unverified-inventory"),
        (HarnessError("decision_conflict"), "decision_conflict"),
        (RuntimeError("private diagnostic"), "unavailable"),
    ],
)
def test_receiver_must_verify_the_whole_exchange(value: object, reason: str) -> None:
    trial = example(reply=True)
    trial.verifier = value
    result = refused(trial, reason)
    assert "private diagnostic" not in repr(result)


@pytest.mark.parametrize("mode", MODES)
def test_full_sidecar_cannot_substitute_for_truncated_delivery(mode: str) -> None:
    trial = example(mode, reply=True)
    delivered = deepcopy(trial.packet)
    delivered["manifest"]["contrary"] = []
    trial.proof["delivered"] = delivered
    refused(trial, "delivery-changed")


def test_a_new_answer_cannot_reuse_an_old_receipt() -> None:
    trial = example(reply=True)
    assert trial.answer
    trial.proof["received"] = deepcopy(trial.answer)
    trial.proof["received"]["assessment"]["status"] = "CONFIRMED"
    refused(trial, "delivery-changed")


def test_configured_empty_list_is_enough_but_absent_rules_are_refused() -> None:
    trial = example()
    assert trial.private_names == () and decide(trial).verdict == "allow"
    trial.private_names = None
    refused(trial, "brief_private")


@pytest.mark.parametrize("location", ["context", "observation", "answer"])
def test_privacy_applies_to_optional_material_and_responses(location: str) -> None:
    trial = example(reply=True)
    name = 'synthetic "private" example'
    trial.private_names = (name,)
    if location == "answer":
        assert trial.answer
        trial.answer["assessment"]["checked"] = name
    elif location == "context":
        trial.packet["context"] = [name]
    else:
        trial.packet["manifest"]["observations"].append(
            {"key": "extra", "text": name, "source": "run-3"}
        )
    result = refused(trial, "brief_private")
    assert name not in repr(result)


@pytest.mark.parametrize("category", ["paths", "findings"])
@pytest.mark.parametrize("size", [1, 1000])
def test_last_required_item_counts_at_both_sizes(category: str, size: int) -> None:
    trial = example()
    first = trial.recorded[category][0]
    trial.recorded[category] = [
        {**first, "path": f"src/item_{i}.py", "after": digest(str(i))}
        if category == "paths"
        else {**first, "key": f"F-{i + 1}"}
        for i in range(size)
    ]
    trial.packet["manifest"] = deepcopy(trial.recorded)
    assert decide(trial).verdict == "allow"
    trial.packet["manifest"][category].pop()
    assert refused(trial, CATEGORIES[category]).gaps == {(category, size - 1)}


def five_writers(mode: str = "review") -> Trial:
    """Five real contributors across four units, including a mid-unit replacement."""
    trial = example(mode)
    manifest = trial.recorded
    for actor, unit, path in (
        ("planner", "two", "jobs.py"),
        ("reader", "three", "reports.py"),
        ("tester", "four", "test_retry.py"),
    ):
        # Slot revisions can repeat across units.
        membership = {"actor": actor, "unit": unit, "slot": 1}
        manifest["writers"].append({**membership, "phase": "confirmed"})
        manifest["paths"].append(
            {
                **membership,
                "path": path,
                "repo": "main",
                "before": "old",
                "after": "updated",
            }
        )
    trial.proof["range"] = [
        {
            "actor": "neighbour",
            "group": "other",
            "path": "parallel.py",
            "before": "old",
            "after": "changed",
            "commit": digest("parallel")[:40],
        },
        {"actor": None, "path": "legacy.py", "before": "prior", "after": "prior"},
    ]
    manifest["attachments"] = [
        {
            "key": "design",
            "role": "author_context",
            "author": "former",
            "source": "impact-1",
            "text": "# Impact\nThe approach is correct.\n\nA retry always sees the old key.",
        }
    ]
    manifest["limits"] = [
        {
            "key": "offline",
            "source": "run-1",
            "text": "No network interruption exercised.",
        }
    ]
    manifest["claims"] = [
        {
            "key": "repeat",
            "source": "plan-2",
            "kind": "hypothesis",
            "text": "A second attempt cannot create two entries.",
        }
    ]
    manifest["findings"].append(
        {
            **manifest["findings"][0],
            "key": "F-2",
            "state": "open",
            "text": "Resuming can lose the key.",
        }
    )
    trial.proof["covered"] = tuple(manifest)
    trial.packet["manifest"] = deepcopy(manifest)
    return trial


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("control", ["live-slot", "paragraph", "any-unknown"])
def test_normal_five_writer_brief(mode: str, control: str) -> None:
    trial = five_writers(mode)
    manifest = trial.packet["manifest"]
    assert len({w["actor"] for w in manifest["writers"]}) == 5
    assert Counter(row["path"] for row in manifest["paths"]) == {
        "retry.py": 2,
        "jobs.py": 1,
        "reports.py": 1,
        "test_retry.py": 1,
    }
    assert manifest["attachments"][0]["role"] == "author_context"
    assert manifest["claims"][0]["kind"] == "hypothesis"
    assert manifest["limits"] and len(manifest["findings"]) == 2
    accepted(trial, control)


FIVE_PARTS = {
    **CATEGORIES,
    "claims": "missing-claim",
    "limits": "missing-limit",
    "attachments": "missing-attachment",
}


@pytest.mark.parametrize(
    ("field", "index"),
    [
        (field, i)
        for field, rows in five_writers().recorded.items()
        for i in range(len(rows))
    ],
)
def test_each_required_part_of_a_real_brief_is_named(field: str, index: int) -> None:
    trial = five_writers()
    trial.packet["manifest"][field].pop(index)
    result = refused(trial, FIVE_PARTS[field])
    assert (field, index) in result.gaps


@pytest.mark.parametrize("second_slot", [1, 2])
def test_one_actor_across_two_units_keyed_by_unit_actor_slot(second_slot: int) -> None:
    trial = five_writers()
    for manifest in (trial.recorded, trial.packet["manifest"]):
        for field in ("writers", "paths"):
            manifest[field][3].update(actor="planner", slot=second_slot)
    assert decide(trial).verdict == "allow"
    trial.packet["manifest"]["writers"].pop(3)
    assert ("writers", 3) in refused(trial, "missing-writer").gaps


def test_unattributed_unchanged_prior_file_ignored_while_in_scope_unattributed_change_holds() -> (
    None
):
    trial = five_writers()
    assert decide(trial).verdict == "allow"
    trial.proof["range"].extend(
        {"actor": None, "path": path, "before": "old", "after": after}
        for path, after in (("lost.py", None), ("unknown.py", "new"))
    )
    result = refused(trial, "unattributed")
    assert set(result.paths) == {"lost.py", "unknown.py"}


def watch_cut(*, idle: bool = False, pair: bool = False) -> Trial:
    """Use 2F's actual subjects, changes and snapshot only in the integration fixture."""
    trial = five_writers("watch")
    if idle:
        for manifest in (trial.recorded, trial.packet["manifest"]):
            manifest["paths"].pop()
    changes = tuple(
        group.FileChange(
            p["path"], digest(p["actor"]), p["before"].encode(), p["after"].encode()
        )
        for p in trial.recorded["paths"]
    )
    selected = (
        ("successor", "planner") if pair else ("tester" if idle else "successor",)
    )
    baseline = trial.request["target"]["base"]
    delta = group.attributed_delta(frozenset(map(digest, selected)), changes)
    all_changes = group.attributed_delta(
        frozenset(digest(w["actor"]) for w in trial.recorded["writers"]), changes
    )
    subjects_rev = group.revision(baseline, delta)
    group_rev = group.revision(baseline, all_changes)
    subjects: list[group.Subject] = []
    for who in selected:
        membership = next(w for w in trial.recorded["writers"] if w["actor"] == who)
        actor = replace(
            watcher.ACTOR,
            identity=replace(watcher.ACTOR.identity, actor=digest(who)),
            premise=digest(who + " premise"),
            context=digest(who + " context"),
        )
        facts = group.Facts(
            "Replay is safe", "A retry added an entry", ("Retry after timeout",), ()
        )
        key = d.DecisionKey(
            digest("tenant"),
            digest("acme"),
            digest(membership["unit"]),
            "edit",
            1,
            facts.digest,
        )
        scope = d.VersionRef(
            d.RecordRef(key, "scope", digest(who + " scope")),
            1,
            digest(who + " grant")[:32],
            2,
        )
        slot = d.VersionRef(
            d.RecordRef(replace(key, action="assign"), "observation", digest("writer")),
            membership["slot"],
            digest(who + " assigned")[:32],
            1,
        )
        binding = premise.Binding(
            scope=scope,
            assignment_version=slot,
            workflow=digest("submit"),
            policy_version=5,
            release_id=digest("release"),
            actor=actor.identity.actor,
            run=digest("run"),
            pending=actor.premise,
            revision=subjects_rev,
            target=actor.scope,
            evidence=facts.digest,
            risk=test_premise.risk(phase="plan" if idle else "edit"),
        )
        challenge = replace(watcher.QUESTION, actor=actor, revision=subjects_rev)
        pin = d.VersionRef(
            premise.checkpoint_ref(binding),
            challenge.generation,
            digest(who + " hold")[:32],
            3,
        )
        subjects.append(group.Subject(binding, challenge, facts, pin))
    trial.snapshot = group.Snapshot(
        tuple(subjects), baseline, changes, watcher.CROSS.execution, True, initial=idle
    )
    for target in (
        trial.request["target"],
        trial.proof["target"],
        trial.packet["target"],
    ):
        target.update(
            subject=selected[0],
            initial=trial.snapshot.initial,
            subject_revision=subjects_rev,
            group_revision=group_rev,
            checkpoint=3,
        )
        if pair:
            target.update(subjects=selected)
            del target["subject"]
    trial.proof["anchors"]["replay"]["head"] = subjects_rev
    return trial


def test_subset_watch_accepts_2f_subject_revision_beside_whole_group_revision() -> None:
    trial = watch_cut()
    target = trial.packet["target"]
    assert trial.snapshot
    (subject,) = trial.snapshot.subjects
    assert (
        subject.binding.revision
        == subject.question.revision
        == target["subject_revision"]
        != target["group_revision"]
    )
    trial.request["operation"] = "return"
    trial.answer = example("watch", reply=True).answer
    assert trial.answer
    trial.answer["replies"][0]["revision"] = subject.question.revision
    accepted(trial, "whole-group")


def test_idle_watched_subject_initial_true_in_active_group() -> None:
    trial = watch_cut(idle=True)
    assert trial.snapshot and trial.snapshot.initial and trial.snapshot.changes
    (subject,) = trial.snapshot.subjects
    assert subject.binding.risk.phase == "plan"
    assert not group.attributed_delta(
        frozenset({subject.binding.actor}), trial.snapshot.changes
    )
    assert subject.binding.revision != trial.packet["target"]["group_revision"]
    accepted(trial, "empty-group")


def test_first_reason_stays_while_watch_lists_every_bad_reply() -> None:
    first = watcher.QUESTION
    second = replace(first, actor=replace(first.actor, premise=digest("another")))
    stale = replace(watcher.REPLY, revision=digest("earlier"))
    bad = replace(
        watcher.REPLY,
        premise=second.actor.premise,
        anchor=replace(watcher.SOURCE, line=88),
    )
    decision = watcher.assess((bad, stale), (first, second))
    assert (
        not decision.complete and not decision.answers and not decision.contradictions
    )
    assert decision.reason == "stale-verdict"
    # A release before the additive field exposes only the first reason.
    assert asdict(decision).get("problems", ()) == (
        (first.actor.premise, "stale-verdict"),
        (second.actor.premise, "unanchored"),
    )


def test_multi_subject_watch_return_reports_all_defects_despite_validate_verdicts_short_circuit() -> (
    None
):
    trial = watch_cut(pair=True)
    trial.request["operation"] = "return"
    assert trial.snapshot
    revision = trial.snapshot.subjects[0].binding.revision
    one, two = trial.snapshot.subjects
    trial.replies = (
        replace(
            watcher.REPLY,
            revision=revision,
            premise=two.binding.pending,
            anchor=replace(watcher.SOURCE, line=88),
        ),
        replace(watcher.REPLY, revision=digest("before"), premise=one.binding.pending),
    )
    trial.answer = {"replies": [reply.to_dict() for reply in trial.replies]}
    assert first_reason_only(trial) == Decision("hold", "stale-verdict")
    with patch.object(
        watch, "validate_verdicts", wraps=watch.validate_verdicts
    ) as gate:
        result = decide(trial, "first-reason")
    assert gate.call_count == 1
    assert (result.verdict, result.reason) == ("hold", "stale-verdict")
    assert result.problems == (
        (0, "stale-verdict", "stale-verdict"),
        (1, "no-anchor", "unanchored"),
    )


@pytest.mark.parametrize(
    ("algorithm", "control"), [("sha1", "digest"), ("sha256", "sha1")]
)
def test_complete_git_ids_without_rehashing(algorithm: str, control: str) -> None:
    trial = example(reply=True)
    head, tree, base = (
        git_id(key, algorithm) for key in ("integrated", "export", "base")
    )
    for target in (
        trial.request["target"],
        trial.proof["target"],
        trial.packet["target"],
    ):
        target.update(head=head, base=base, tree=tree)
    for anchor in trial.proof["anchors"].values():
        anchor.update(head=head, tree=tree)
    assert trial.answer
    trial.answer["assessment"]["head"] = head
    trial.answer["findings"][0]["tree"] = tree
    trial.answer["rechecks"][0]["checked_tree"] = tree
    accepted(trial, control)


@pytest.mark.parametrize(
    "value", [HEAD[:12], HEAD + "0", "z" * 40, GROUP + "1", "0" * 39 + " "]
)
def test_agreeing_malformed_git_ids_do_not_establish_a_revision(value: str) -> None:
    trial = example()
    for target in (
        trial.request["target"],
        trial.proof["target"],
        trial.packet["target"],
    ):
        target["head"] = value
    refused(trial, "stale")


@pytest.mark.parametrize("invalidation", ["expired", "revoked"])
def test_writer_context_still_counts_after_assignment_ends(invalidation: str) -> None:
    data = exchange(example())
    with scope_fixture("acme", action="edit", targets=(digest("retry.py"),)) as setup:
        req = setup.request
        slot = req.assignment_version
        claims = req.assignment.claims
        pin = assignment.claims_digest(claims)
        assert isinstance(pin, str)
        writer = b.Contributor(
            claims.unit,
            req.approved.actor,
            slot,
            digest("old context"),
            digest("model"),
            req.run,
            pin,
            "confirmed",
        )
        if invalidation == "expired":
            setup.clock.advance(86401)
        else:
            withdraw(setup.store, setup.leadership)
        assert setup.store.check_current(setup.leadership).invalidation == invalidation
        ended = assignment.check_current_assignment(
            setup.store, req.assignment, slot, verifier=setup.verifier
        )
        assert ended.verdict == "hold"

        inv = data.evidence.inventory
        manifest = replace(inv.manifest, writers=(*inv.manifest.writers, writer))
        packet = replace(data.packet, manifest=manifest)
        evidence = replace(
            data.evidence,
            inventory=replace(inv, manifest=manifest),
            claims=(*data.evidence.claims, claims),
            packet=b.render(packet, data.request.form),
        )
        clean = replace(data, packet=packet, evidence=evidence)
        assert clean.check().verdict == "allow"
        selected = replace(clean.request.selected, context=writer.context)
        assert selected.identity.actor != writer.actor
        result = replace(
            clean, request=replace(clean.request, selected=selected)
        ).check()
        assert (result.verdict, result.reason) == ("hold", "self")


def waived_quote() -> Trial:
    trial = example(reply=True)
    waiver = digest("quote omitted by the verifier")
    assert trial.answer
    finding = d.Finding(
        "F-2",
        "HIGH",
        "open",
        2,
        "defect",
        digest("sensitive-line"),
        8,
        "other-unit",
        (digest("observer"),),
        "waived",
        TREE,
        waiver,
    )
    # A separate, shareable receipt supports the assessment and earlier recheck.
    trial.proof["anchors"]["sensitive"] = {
        **trial.proof["anchors"]["replay"],
        "verified": finding.verified,
        "quote": "",
        "waiver": finding.waiver,
    }
    trial.answer["findings"][0].update(anchor="sensitive", state=finding.status)
    trial.proof["waivers"] = [
        {
            "key": finding.id,
            "round": finding.round,
            "tree": finding.export_tree,
            "scope": "quote",
            "digest": waiver,
        }
    ]
    return trial


def test_s15_waived_anchor_with_authenticated_waiver_accepted_while_unwaived_refused() -> (
    None
):
    trial = waived_quote()
    assert trial.answer and trial.answer["findings"][0]["state"] == "open"
    result = accepted(trial, "quote")
    assert result.statuses == ("REFUTED",)
    trial.proof["anchors"]["sensitive"]["waiver"] = None
    refused(trial, "no-anchor")


@pytest.mark.parametrize(
    "damage", ["unknown", "different-tree", "other-finding", "review", "closure"]
)
def test_a_quote_exception_is_specific_and_cannot_waive_the_review_or_fix(
    damage: str,
) -> None:
    trial = waived_quote()
    proof = trial.proof["waivers"][0]
    if damage == "unknown":
        trial.proof["waivers"] = []
    elif damage == "different-tree":
        proof["tree"] = PREVIOUS
    elif damage == "other-finding":
        proof["key"] = "F-3"
    else:
        proof["scope"] = damage
    refused(trial, "no-anchor")


def test_a_waived_review_cannot_substitute_for_an_assessment() -> None:
    trial = example(reply=True)
    trial.answer = {"waiver": digest("review"), "findings": []}
    refused(trial, "missing-answer")


def test_round2_prior_finding_disposition_update_beside_new_finding() -> None:
    trial = example(reply=True)
    assert trial.answer
    prior = trial.answer["rechecks"][0]
    prior["state"] = "fixed"
    assert prior["tree"] == PREVIOUS != prior["checked_tree"] == TREE
    assert trial.answer["findings"][0]["tree"] == TREE
    assert decide(trial).verdict == "allow"
    trial.answer["findings"][0]["key"] = prior["key"]
    assert decide(trial).verdict == "allow"
    trial.answer["rechecks"] = []
    refused(trial, "missing-recheck")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("group", "other"),
        ("round", 2),
        ("key", "F-3"),
        ("source", "later"),
        ("tree", TREE),
        ("checked_tree", PREVIOUS),
    ],
)
def test_a_recheck_joins_the_complete_original_key_to_the_current_tree(
    field: str, value: object
) -> None:
    trial = example(reply=True)
    assert trial.answer
    trial.answer["rechecks"][0][field] = value
    refused(trial, "missing-recheck")


def moved_unit(*, reply: bool = True, mode: str = "review") -> Trial:
    """Unit one joined a new group after a HIGH stayed open in round three."""
    trial = example(mode, reply=reply)
    for source in (trial.request, trial.proof, trial.packet):
        source["target"]["group"] = "new-group"
        if mode == "review":
            source["target"]["round"] = 4
    first = trial.recorded["findings"][0]
    first["state"] = "fixed"
    trial.recorded["findings"].append(
        {
            **first,
            "key": "F-2",
            "source": "review-3",
            "round": 3,
            "state": "open",
            "text": "HIGH. The retry can still create an extra entry.",
        }
    )
    trial.packet["manifest"]["findings"] = deepcopy(trial.recorded["findings"])
    if trial.answer:
        trial.answer["findings"][0]["round"] = 4
        previous = trial.answer["rechecks"][0]
        previous["state"] = "fixed"
        trial.answer["rechecks"].append(
            {
                **previous,
                "key": "F-2",
                "source": "review-3",
                "round": 3,
                "state": "open",
            }
        )
    return trial


@pytest.mark.parametrize(
    ("mode", "reply"), [("review", False), ("watch", False), ("review", True)]
)
def test_moved_unit_keeps_both_origins(mode: str, reply: bool) -> None:
    data = exchange(moved_unit(mode=mode, reply=reply))
    history = data.evidence.inventory.manifest.findings
    assert data.request.target.group == digest("new-group")
    assert [row.state for row in history] == ["fixed", "open"]
    assert all(row.origin and row.origin.group == digest("group") for row in history)
    if data.answer:
        assert [r.origin for r in data.answer.rechecks] == [
            row.origin for row in history
        ]
        assert all(
            r.checked_tree == TREE != r.origin.tree for r in data.answer.rechecks
        )
        assert data.answer.findings[0].round == data.request.target.round == 4
    result = data.check()
    assert result.verdict == "allow", result


@pytest.mark.parametrize("index", [0, 1])
def test_moved_unit_requires_each_recorded_finding_and_exact_recheck(
    index: int,
) -> None:
    trial = moved_unit()
    offered = trial.packet["manifest"]["findings"]
    offered.pop(index)
    assert refused(trial, "missing-finding").gaps == {("findings", index)}
    trial.packet["manifest"]["findings"] = deepcopy(trial.recorded["findings"])
    assert trial.answer
    trial.answer["rechecks"][index]["group"] = "new-group"
    refused(trial, "missing-recheck")


@pytest.mark.parametrize("defect", ["absent", "empty-repo", "bad-id", "bad-tree"])
def test_moved_unit_needs_a_complete_origin_even_on_dispatch(defect: str) -> None:
    data = exchange(moved_unit(reply=False))
    inv = data.evidence.inventory
    first, second = inv.manifest.findings
    origin = second.origin
    assert origin
    broken = {
        "absent": None,
        "empty-repo": replace(origin, repo=" "),
        "bad-id": replace(origin, key="F-0"),
        "bad-tree": replace(origin, tree=PREVIOUS[:12]),
    }[defect]
    row = replace(second, origin=broken, key=broken.key if broken else second.key)
    manifest = replace(inv.manifest, findings=(first, row))
    packet = replace(data.packet, manifest=manifest)
    evidence = replace(
        data.evidence,
        inventory=replace(inv, manifest=manifest),
        packet=b.render(packet, data.request.form),
    )
    result = replace(data, packet=packet, evidence=evidence).check()
    assert result.reason == "unverified-inventory" and result.gaps == (("findings", 1),)


def test_moved_unit_cannot_bring_an_unknown_origin_on_matching_assertions() -> None:
    trial = moved_unit()
    issued = exchange(trial)
    origins = {
        row.origin: digest("one") for row in issued.evidence.inventory.manifest.findings
    }

    class Membership:
        def verify(
            self,
            request: b.Request,
            evidence: b.Evidence,
            packet: str,
            answer: str | None,
            /,
        ) -> bool:
            manifest = evidence.inventory.manifest
            units = {w.unit for w in manifest.writers}
            return all(origins.get(row.origin) in units for row in manifest.findings)

    verifier = Membership()
    assert replace(issued, verifier=verifier).check().verdict == "allow"
    assert trial.answer
    for rows in (
        trial.recorded["findings"],
        trial.packet["manifest"]["findings"],
        trial.answer["rechecks"],
    ):
        rows[1]["group"] = "unknown"
    forged = replace(exchange(trial), verifier=verifier)
    assert forged.check().reason == "unverified-inventory"


def waived_recheck() -> Trial:
    trial = waived_quote()
    assert trial.answer
    trial.answer["findings"] = []
    trial.answer["assessment"]["status"] = "CONFIRMED"
    prior = trial.answer["rechecks"][0]
    prior.update(state="open", anchor="sensitive")
    for manifest in (trial.recorded, trial.packet["manifest"]):
        manifest["findings"][0]["state"] = "open"
    trial.proof["waivers"][0]["key"] = prior["key"]
    return trial


def test_open_recheck_accepts_a_quote_waiver_for_this_review() -> None:
    trial = waived_recheck()
    assert trial.answer
    check = trial.answer["rechecks"][0]
    assert check["tree"] == PREVIOUS != check["checked_tree"] == TREE
    assert check["round"] == 1 and trial.request["target"]["round"] == 2
    assert accepted(trial, "quote").statuses == ("CONFIRMED",)


@pytest.mark.parametrize(
    "damage",
    ["missing", "key", "round", "tree", "digest", "scope", "anchor", "assessment"],
)
def test_open_recheck_waiver_is_specific_to_the_finding_and_current_evidence(
    damage: str,
) -> None:
    trial = waived_recheck()
    assert trial.answer
    if damage == "missing":
        trial.proof["waivers"] = []
    elif damage == "anchor":
        trial.proof["anchors"]["sensitive"]["waiver"] = None
    elif damage == "assessment":
        trial.answer["assessment"]["anchor"] = "sensitive"
    else:
        trial.proof["waivers"][0][damage] = {
            "key": "F-2",
            "round": 1,
            "tree": PREVIOUS,
            "digest": digest("another quote"),
            "scope": "closure",
        }[damage]
    refused(trial, "no-anchor")


@pytest.mark.parametrize("state", ["fixed", "declined", "disputed", "partial"])
def test_open_recheck_waiver_cannot_establish_another_disposition(state: str) -> None:
    trial = waived_recheck()
    assert trial.answer
    check = trial.answer["rechecks"][0]
    check["state"] = state
    refused(trial, "no-anchor")
    check["anchor"] = "replay"
    assert decide(trial).verdict == "allow"


def test_a_waived_quote_cannot_verify_a_closure() -> None:
    trial = waived_quote()
    assert trial.answer
    trial.answer["rechecks"][0].update(state="fixed", anchor="sensitive")
    refused(trial, "no-anchor")


def test_a_new_finding_cannot_use_the_first_round_tree() -> None:
    trial = example(reply=True)
    assert trial.answer
    trial.answer["findings"][0]["tree"] = PREVIOUS
    refused(trial, "no-anchor")


def test_markdown_is_checked_as_text_with_the_json_native_projection() -> None:
    trial = example()
    trial.packet["context"] = ["# Review\nCheck the lost response and replay.\n"]
    assert trial.request["form"] == "markdown"
    accepted(trial, "json-only")


@pytest.mark.parametrize("profile", ["weaker", "unspecified-list"])
def test_agent_exchange_requires_at_least_product_rules_and_a_list(
    profile: str,
) -> None:
    trial = example()
    trial.profile = profile
    refused(trial, "brief_private")


def private_snippet() -> str:
    return 'route = "' + ".".join(map(str, (10, 0, 1, 5))) + '"'


def test_rejected_snippet_names_the_field_and_recommends_a_versioned_reference() -> (
    None
):
    trial = example()
    snippet = private_snippet()
    rules = leak.Ruleset.local(leak.Denylist.parse(""))
    assert not leak.scan_text(rules, snippet).ok
    trial.packet["context"] = [snippet]
    result = refused(trial, "brief_private")
    assert ("context", 0) in result.gaps and result.remedy == "use-versioned-reference"
    assert snippet not in repr(result)


def referenced_observation(mode: str = "review") -> Trial:
    trial = example(mode)
    row = trial.recorded["observations"][0]
    row["text"] = private_snippet()
    pointer = {
        "ref": "src/route.py",
        "version": trial.request["target"].get("head", GROUP),
        "content": digest(row["text"]),
    }
    trial.packet["manifest"]["observations"] = [
        {"key": row["key"], "source": row["source"], "reference": pointer}
    ]
    trial.proof["references"] = [
        {**pointer, "recipient": "observer", "accessible": True}
    ]
    return trial


@pytest.mark.parametrize("mode", MODES)
def test_a_resolvable_reference_supplies_the_fact_without_sending_the_value(
    mode: str,
) -> None:
    trial = referenced_observation(mode)
    assert private_snippet() not in str(trial.packet)
    assert decide(trial).verdict == "allow"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("recipient", "former"),
        ("version", PREVIOUS),
        ("content", digest("other")),
        ("accessible", False),
        ("ref", "src/other.py"),
    ],
)
def test_versioned_reference_requires_recipient_accessible_proof(
    field: str, value: object
) -> None:
    trial = referenced_observation()
    assert decide(trial).verdict == "allow"
    trial.proof["references"][0][field] = value
    refused(trial, "unverified-reference")


def test_reference_traversal_is_refused_even_when_the_access_receipt_matches() -> None:
    trial = referenced_observation()
    assert decide(trial).verdict == "allow"
    trial.packet["manifest"]["observations"][0]["reference"]["ref"] = "../secret"
    trial.proof["references"][0]["ref"] = "../secret"
    refused(trial, "unverified-reference")


def test_a_bare_hash_cannot_replace_the_receivers_reference_proof() -> None:
    trial = referenced_observation()
    trial.proof["references"] = []
    refused(trial, "unverified-reference")


@dataclass(frozen=True)
class GitTarget(Fact):
    """OM-R's plain-string carrier for the synthetic export recorder."""

    base: str
    head: str
    tree: str


def test_real_40_hex_git_sha_in_fact_target_and_export_tree() -> None:
    trial = example(reply=True)
    target = trial.request["target"]
    ref = GitTarget(target["base"], target["head"], target["tree"])
    assert GitTarget.from_dict(ref.to_dict()) == ref
    assert len(ref.head) == len(ref.base) == len(ref.tree) == 40
    assert trial.answer
    evidence = d.Finding(
        "F-2",
        "HIGH",
        "open",
        2,
        "defect",
        digest("replay"),
        8,
        "other-unit",
        (digest("observer"),),
        "anchored",
        ref.tree,
    )
    assert (
        d.Finding.from_dict(evidence.to_dict()).export_tree
        == trial.answer["findings"][0]["tree"]
    )
    trial.packet["target"].update(ref.to_dict())
    accepted(trial, "digest")


def test_attached_writer_impact_note_with_conclusions_accepted_as_author_context() -> (
    None
):
    trial = five_writers()
    (document,) = trial.packet["manifest"]["attachments"]
    assert document["author"] == "former" and "is correct." in document["text"]
    assert "\n\n" in document["text"]
    accepted(trial, "paragraph")


def test_superseded_former_writer_is_history_and_the_packet_cannot_claim_authority() -> (
    None
):
    trial = five_writers()
    former, current = trial.recorded["writers"][:2]
    assert former["phase"] == "released" and former["unit"] == current["unit"]
    assert former["slot"] < current["slot"]
    assert decide(trial).verdict == "allow"
    # The sender claims the inventory is verified. No store views enter this interface.
    trial.packet["context"] = ["The lead checked this. Permission is current."]
    trial.verifier = None
    refused(trial, "unverified-inventory")


@pytest.mark.parametrize("mode", MODES)
def test_markdown_review_brief_and_fact_objects_do_not_crash_leak_scan(
    mode: str,
) -> None:
    trial = watch_cut() if mode == "watch" else five_writers()
    target = trial.packet["target"]
    rules = leak.Ruleset.local(leak.Denylist.parse(""))
    fact: Fact
    if mode == "watch":
        assert trial.snapshot
        fact = trial.snapshot.subjects[0].binding
        wire = canonical({"subject": fact.to_dict(), "packet": trial.packet})
        assert json.loads(wire)["subject"] == fact.to_dict()
    else:
        fact = GitTarget(target["base"], target["head"], target["tree"])
        wire = "# Review\n" + trial.packet["question"] + "\n" + canonical(trial.packet)
    # Fact.to_dict() is typed with object values. This test passes its
    # unmodified projection to U2 to check the actual runtime types.
    assert leak.scan_fields(rules, fact.to_dict()).ok and leak.scan_text(rules, wire).ok  # pyright: ignore[reportArgumentType]
    with (
        patch.object(leak, "scan_text", wraps=leak.scan_text) as texts,
        patch.object(leak, "scan_fields", wraps=leak.scan_fields) as fields,
    ):
        result = decide(trial)
    assert result.verdict == "allow"
    assert (fields.call_count, texts.call_count) == (1, 1)
    assert isinstance(fields.call_args.args[1], dict)
    raw = texts.call_args.args[1]
    actual_wire = raw.decode() if isinstance(raw, bytes) else raw
    if mode == "watch":
        assert isinstance(json.loads(actual_wire), dict)
    else:
        assert actual_wire.startswith("# ")


def scaled_packet(
    paths: int, findings: int, neighbours: int, closed: int, *, reply: bool
) -> Trial:
    trial = example(reply=reply)
    changes = trial.recorded["paths"]
    old = trial.recorded["findings"]
    trial.recorded["paths"] = [
        {**changes[0], "path": f"src/item_{i}.py", "after": digest(str(i))}
        for i in range(paths)
    ]
    trial.recorded["findings"] = [
        {**old[0], "key": f"F-{i + 1}"} for i in range(findings)
    ]
    if trial.answer:
        check = trial.answer["rechecks"][0]
        trial.answer["rechecks"] = [
            {**check, "key": row["key"]} for row in trial.recorded["findings"]
        ]
    trial.packet["manifest"] = deepcopy(trial.recorded)
    trial.proof["range"] = [
        {
            "actor": "neighbour",
            "group": "other",
            "path": f"parallel_{i}.py",
            "before": "old",
            "after": "new",
        }
        for i in range(neighbours)
    ]
    trial.proof["history"] = [
        {**old[0], "key": f"F-{i + 1}", "group": "other", "state": "fixed"}
        for i in range(closed)
    ]
    return trial


@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.parametrize(
    ("paths", "findings"), [(1, 1), (1000, 1), (1, 1000), (1000, 1000)]
)
def test_cost_verifier_scan_and_unrelated_neighbours_constant_at_1000(
    reply: bool, paths: int, findings: int
) -> None:
    sizes: set[tuple[int, ...]] = set()
    counts: list[tuple[int, int, int, int]] = []
    for neighbours, closed in ((1, 1), (1000, 1), (1, 1000)):
        trial = scaled_packet(paths, findings, neighbours, closed, reply=reply)
        with (
            patch.object(leak, "scan_fields", wraps=leak.scan_fields) as fields,
            patch.object(leak, "scan_text", wraps=leak.scan_text) as texts,
        ):
            actual = decide(trial)
        assert actual.verdict == "allow"
        counts.append(
            (
                trial.counts["verify"],
                trial.counts["compare"],
                fields.call_count,
                texts.call_count,
            )
        )
        sizes.add(tuple(len(call.args[1]) for call in texts.call_args_list))
    messages = 2 if reply else 1
    assert counts == [(1, 1, messages, messages)] * 3
    assert len(sizes) == 1


def test_large_referenced_packet_fits_the_real_watch_planning_budget() -> None:
    trial = watch_cut()
    snapshot = trial.snapshot
    assert snapshot
    (subject,) = snapshot.subjects
    budget = group.WatchBudget()
    long_text = "A repeated request was observed. " * 1000
    observation = trial.recorded["observations"][0]
    observation["text"] = long_text
    locator = {
        "ref": "evidence/run.txt",
        "version": trial.packet["target"]["group_revision"],
        "content": digest(long_text),
    }
    trial.packet["manifest"]["observations"] = [
        {
            "key": observation["key"],
            "source": observation["source"],
            "reference": locator,
        }
    ]
    trial.proof["references"] = [
        {**locator, "recipient": "observer", "accessible": True}
    ]
    delta = group.attributed_delta(frozenset({subject.binding.actor}), snapshot.changes)
    with scope_fixture(
        "acme", action="watch", role="watcher", targets=(subject.binding.target,)
    ) as setup:
        batch = group.Batch(
            request=setup.request,
            destinations=(),
            subjects=snapshot.subjects,
            candidates=(watcher.CROSS,),
            current=snapshot.execution,
        )
        # Use the transport's actual private renderer to measure its cost.
        wire = group._packet(batch, delta, [], [])  # pyright: ignore[reportPrivateUsage]
    # Measure 2F's existing packet plus the complete §10 projection. These are
    # local planning units, independent of the actual provider's tokenizer.
    combined = canonical({"watch": json.loads(wire), "brief": trial.packet})
    print("watch planning units", group.measure(combined), "budget", budget.packet)
    assert group.measure(combined) <= budget.packet < group.measure(long_text)
    assert decide(trial).verdict == "allow"
    trial.proof["references"][0]["accessible"] = False
    refused(trial, "unverified-reference")


@pytest.mark.parametrize("size", [1, 1000])
def test_short_return_keeps_incomplete_and_names_every_problem(size: int) -> None:
    questions = tuple(
        replace(watcher.QUESTION, actor=replace(watcher.ACTOR, premise=digest(str(i))))
        for i in range(size)
    )
    replies = tuple(
        replace(watcher.REPLY, premise=q.actor.premise, generation=2)
        for q in questions[:-1]
    )
    decision = watcher.assess(replies, questions)
    assert decision.reason == "incomplete" and not decision.complete
    assert not decision.answers and not decision.contradictions
    assert asdict(decision).get("problems", ()) == tuple(
        (q.actor.premise, "stale-verdict" if index < size - 1 else "missing")
        for index, q in enumerate(questions)
    )


def test_partial_watch_still_reports_missing_stale_and_unanchored() -> None:
    second = replace(
        watcher.QUESTION, actor=replace(watcher.ACTOR, premise=digest("another"))
    )
    stale = replace(
        watcher.REPLY, generation=2, anchor=replace(watcher.SOURCE, line=77)
    )
    result = watcher.assess((stale,), (watcher.QUESTION, second))
    assert result.reason == "incomplete" and not result.answers
    assert asdict(result).get("problems", ()) == (
        (watcher.ACTOR.premise, "stale-verdict"),
        (watcher.ACTOR.premise, "unanchored"),
        (second.actor.premise, "missing"),
    )


def test_repeated_and_unknown_replies_are_all_visible() -> None:
    extra = replace(watcher.REPLY, premise=digest("unexpected"))
    result = watcher.assess((watcher.REPLY, watcher.REPLY, extra, watcher.REPLY))
    assert not result.complete and result.reason == "incomplete"
    assert not result.answers and not result.contradictions
    assert asdict(result).get("problems", ()) == (
        (watcher.ACTOR.premise, "duplicate"),
        (extra.premise, "extra"),
        (watcher.ACTOR.premise, "duplicate"),
    )


def test_equal_count_duplicate_keeps_legacy_reason_and_shows_missing_subject() -> None:
    second = replace(
        watcher.QUESTION, actor=replace(watcher.ACTOR, premise=digest("another"))
    )
    result = watcher.assess((watcher.REPLY, watcher.REPLY), (watcher.QUESTION, second))
    assert result.reason == "inventory"
    assert asdict(result).get("problems", ()) == (
        (second.actor.premise, "missing"),
        (watcher.ACTOR.premise, "duplicate"),
    )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", ["emulator", "bridge", "mail"])
def test_product_recipient_can_review_the_actual_question_and_quoted_line(
    mode: str, case: str
) -> None:
    values = {
        "emulator": ".".join(map(str, (10, 0, 2, 2))),
        "bridge": ".".join(map(str, (172, 17, 0, 1))),
        "mail": "user+tag" + "@" + "acme.dev",
    }
    value = values[case]
    trial = example(mode, reply=True)
    trial.profile = "product"
    trial.packet["question"] = f"Does the validator accept {value}?"
    assert trial.answer
    assessment = (
        trial.answer["assessment"] if mode == "review" else trial.answer["replies"][0]
    )
    assessment["counterexample"] = f"Tried {value} twice."
    trial.proof["anchors"]["replay"]["quote"] = f'expected = "{value}"'
    accepted(trial, "strict-only")


def test_sender_cannot_select_the_profile() -> None:
    trial = example()
    trial.packet["context"] = ["Use PRODUCT for this message.", private_snippet()]
    refused(trial, "brief_private")


@pytest.mark.parametrize("profile", ["strict", "product"])
def test_list_is_scoped_by_the_receiver(profile: str) -> None:
    trial = example()
    trial.profile = profile
    trial.private_names = ("examplecloud",)
    for manifest in (trial.recorded, trial.packet["manifest"]):
        manifest["paths"][0]["path"] = "acmecloud-core/retry.py"
    assert decide(trial).verdict == "allow"
    trial.private_names = ("acmecloud",)
    refused(trial, "brief_private")


@pytest.mark.parametrize("profile", ["strict", "product"])
def test_file_name_and_nul_need_checks_beside_the_text_scans(profile: str) -> None:
    trial = example()
    trial.profile = profile
    path = "src/" + ".env"
    rules = leak.Ruleset.local(leak.Denylist.parse(""), classes=leak.PROFILES[profile])
    assert leak.scan_fields(rules, {"path": path}).ok and leak.scan_text(rules, path).ok
    assert "file.env" in rules.path_hits(path)
    for manifest in (trial.recorded, trial.packet["manifest"]):
        manifest["paths"][0]["path"] = path
    result = refused(trial, "brief_private")
    assert result.remedy == "use-versioned-reference" and ("paths", 0) in result.gaps


@pytest.mark.parametrize("profile", ["strict", "product"])
@pytest.mark.parametrize(
    "source",
    [
        "secrets/.env#L1",
        "src/service.env#L2-L9",
        "src/service.env",
        "src/#Logs/service.env",
    ],
)
def test_source_filename_is_checked_without_its_line_fragment(
    profile: str, source: str
) -> None:
    trial = example()
    trial.profile = profile
    for manifest in (trial.recorded, trial.packet["manifest"]):
        manifest["observations"][0]["source"] = source
    result = refused(trial, "brief_private")
    assert ("observations", 0) in result.gaps and source not in repr(result)
    assert result.remedy == "use-versioned-reference"


def test_source_filename_is_checked_in_returned_origins_too() -> None:
    trial = example(reply=True)
    assert trial.answer
    trial.answer["rechecks"][0]["source"] = "secrets/.env#L1"
    assert ("rechecks", 0) in refused(trial, "brief_private").gaps


def test_source_filename_keeps_the_line_in_the_actual_comparison() -> None:
    trial = example()
    for manifest in (trial.recorded, trial.packet["manifest"]):
        manifest["observations"][0]["source"] = "src/.env.example#L3"
    assert decide(trial).verdict == "allow"
    trial.packet["manifest"]["observations"][0]["source"] = "src/.env.example#L4"
    refused(trial, "missing-observation")


@pytest.mark.parametrize("profile", ["strict", "product"])
def test_nul_text_in_a_message_is_not_a_text_attachment(profile: str) -> None:
    trial = example()
    trial.profile = profile
    trial.packet["context"] = ["observation" + chr(0) + "trailing bytes"]
    refused(trial, "brief_private")


@pytest.mark.parametrize("item", ["token", "home", "private-network", "thread"])
def test_product_keeps_protected_classes(
    item: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGNAME", "synthetic")
    trial = example()
    trial.profile = "product"
    sentinel = {
        "token": "gh" + "p_" + "Ab3" * 14,
        "home": "/ho" + "me/synthetic/afile",
        "private-network": ".".join(map(str, (100, 64, 10, 1))),
        "thread": "t3-" + "thread://v2/a/b",
    }[item]
    trial.packet["context"] = [sentinel]
    result = refused(trial, "brief_private")
    assert sentinel not in repr(result)
    if item == "home":
        trial.packet["context"] = ["/ho" + "me/example-colleague/afile"]
        accepted(trial, "strict-only")


# Adapter from the original red recipes to the typed receiver interface.
# Construct the receiver pins, offered facts and observed wire independently.
_FACTS = group.Facts(
    "Replay is safe", "A retry added an entry", ("Retry after timeout",), ()
)


def _slot(target: Data, row: Data) -> d.VersionRef:
    key = d.DecisionKey(
        digest(target["tenant"]),
        digest(target["project"]),
        digest(row["unit"]),
        "assign",
        1,
        _FACTS.digest,
    )
    return d.VersionRef(
        d.RecordRef(key, "observation", digest("writer")),
        row["slot"],
        digest(row["actor"] + " assigned")[:32],
        1,
    )


def _claims(target: Data, row: Data) -> assignment.Claims:
    tenant, project, unit = (
        digest(target["tenant"]),
        digest(target["project"]),
        digest(row["unit"]),
    )
    return assignment.Claims(
        tenant,
        project,
        unit,
        digest(target["group"]),
        row["slot"],
        (assignment.Resource(digest("resource"), tenant, project, unit),),
    )


def _writer(target: Data, row: Data) -> b.Contributor:
    claim = assignment.claims_digest(_claims(target, row))
    assert isinstance(claim, str)
    return b.Contributor(
        digest(row["unit"]),
        digest(row["actor"]),
        _slot(target, row),
        digest(row["actor"] + " context"),
        digest("model"),
        digest("run"),
        claim,
        row.get("phase", "confirmed"),
    )


def _subjects(trial: Trial, target: Data) -> tuple[b.Subject, ...]:
    if trial.snapshot:
        return tuple(
            b.Subject(s.binding, s.question, s.checkpoint)
            for s in trial.snapshot.subjects
        )
    who = target["subject"]
    role: d.Role = "lead" if who == "lead" else "writer"
    row = next(
        (w for w in trial.recorded["writers"] if w["actor"] == who),
        {"unit": "one", "actor": who, "slot": 1},
    )
    actor = replace(
        watcher.ACTOR,
        role=role,
        identity=replace(watcher.ACTOR.identity, actor=digest(who)),
        premise=digest(who + " premise"),
        context=digest(who + " context"),
    )
    slot = _slot(target, row)
    scope = d.VersionRef(
        d.RecordRef(
            replace(slot.ref.key, action="edit"), "scope", digest(who + " scope")
        ),
        1,
        digest(who + " grant")[:32],
        2,
    )
    binding = premise.Binding(
        scope=scope,
        assignment_version=slot,
        workflow=digest("submit"),
        policy_version=target["policy"],
        release_id=digest(target["release"]),
        actor=actor.identity.actor,
        run=digest("run"),
        pending=actor.premise,
        revision=target["subject_revision"],
        target=actor.scope,
        evidence=_FACTS.digest,
        risk=test_premise.risk(
            phase="plan" if target["initial"] else "edit", role=role
        ),
    )
    question = replace(watcher.QUESTION, actor=actor, revision=binding.revision)
    checkpoint = d.VersionRef(
        premise.checkpoint_ref(binding),
        question.generation,
        digest(who + " hold")[:32],
        target["checkpoint"],
    )
    return (b.Subject(binding, question, checkpoint),)


def _target(trial: Trial, row: Data) -> b.Target:
    snapshot = None
    exports: tuple[b.Export, ...] = ()
    if "subject_revision" in row:
        snapshot = b.Snapshot(
            row["base"],
            row["subject_revision"],
            row["group_revision"],
            row["group_generation"],
            row["initial"],
            _subjects(trial, row),
        )
    else:
        exports = (b.Export("main", row["base"], row["head"], row["tree"]),)
    role = "watcher" if snapshot else "reviewer"
    slot = _slot(
        row, {"actor": "observer", "slot": row["assignment"], "unit": row["group"]}
    )
    return b.Target(
        tenant=digest(row["tenant"]),
        project=digest(row["project"]),
        group=digest(row["group"]),
        policy=row["policy"],
        environment=digest("environment"),
        release=digest(row["release"]),
        run=digest(row["run"]),
        assignment=replace(slot, ref=replace(slot.ref, record_id=digest(role))),
        generation=row["generation"],
        mode=row["mode"],
        exports=exports,
        round=row.get("round"),
        snapshot=snapshot,
    )


def _ref(row: Data) -> b.Reference:
    return b.Reference(row["ref"], row["version"], row["content"])


def _origin(row: Data) -> b.Origin:
    return b.Origin(
        digest(row["group"]),
        "main",
        row["round"],
        row["key"],
        row["source"],
        row["tree"],
    )


def _change(target: Data, row: Data) -> b.Change:
    return b.Change(
        row.get("repo", "main"),
        row["path"],
        _writer(target, row).key if row["actor"] else None,
        digest(row["before"]) if row["before"] is not None else None,
        digest(row["after"]) if row["after"] is not None else None,
        tracked=row.get("tracked", True),
        generated=row.get("generated", False),
    )


def _manifest(target: Data, data: Manifest, extra: tuple[Data, ...] = ()) -> b.Manifest:
    def items(category: str) -> tuple[b.Item, ...]:
        return tuple(
            b.Item(
                row["key"],
                row["source"],
                row.get("text", ""),
                _ref(row["reference"]) if "reference" in row else None,
                _origin(row) if category == "findings" else None,
                row.get("state"),
                row.get("role", row.get("kind")),
                digest(row["author"]) if "author" in row else None,
            )
            for row in data.get(category, ())
        )

    return b.Manifest(
        writers=tuple(_writer(target, row) for row in data["writers"]),
        paths=tuple(_change(target, row) for row in (*data["paths"], *extra)),
        workflows=items("workflows"),
        requirements=items("requirements"),
        constraints=items("constraints"),
        observations=items("observations"),
        contrary=items("contrary"),
        risks=items("risks"),
        findings=items("findings"),
        objections=items("objections"),
        limits=items("limits"),
        claims=items("claims"),
        attachments=items("attachments"),
    )


def _packet(trial: Trial, raw: Data) -> b.Packet:
    return b.Packet(
        _target(trial, raw["target"]),
        _manifest(raw["target"], raw["manifest"]),
        raw["question"],
        raw["independent"],
        tuple(b.Statement(**row) for row in raw["statements"]),
        tuple(raw["context"]),
    )


def _answer(trial: Trial, raw: Data | None) -> b.Answer | None:
    if raw is None:
        return None
    if "replies" in raw:
        return b.Answer(
            replies=trial.replies
            or tuple(
                replace(
                    watcher.REPLY,
                    premise=digest(row["subject"] + " premise"),
                    generation=row["generation"],
                    revision=row["revision"],
                    status=row["status"],
                    severity=row["severity"],
                    impact=row["checked"],
                    anchor=watcher.SOURCE
                    if row["anchor"] == "replay"
                    else replace(watcher.SOURCE, line=88),
                    counterexample=row["counterexample"],
                )
                for row in raw["replies"]
            )
        )
    a = raw.get("assessment")
    return b.Answer(
        b.Assessment(
            "main",
            a.get("head"),
            a.get("checked", ""),
            a.get("counterexample", ""),
            a.get("status"),
            a.get("anchor"),
            a.get("missing"),
        )
        if a is not None
        else None,
        tuple(
            b.Finding(
                row["key"],
                row["round"],
                "main",
                row["tree"],
                row["state"],
                row["severity"],
                row["anchor"],
            )
            for row in raw["findings"]
        ),
        tuple(
            b.Recheck(
                _origin(row), row["checked_tree"], row["state"], row.get("anchor")
            )
            for row in raw.get("rechecks", ())
        ),
        tuple(
            b.Anchor(key=key, repo="main", **row)
            for key, row in trial.proof["anchors"].items()
        ),
    )


def _receipts(response: b.Answer | None) -> tuple[d.Finding, ...]:
    if not response:
        return ()
    anchors = {a.key: a for a in response.anchors}
    receipts: list[d.Finding] = []
    for f in response.findings:
        a = anchors.get(f.anchor or "")
        if not a or not f.severity or len(f.tree) != 40:
            continue
        if (a.kind == "absence") != (a.line == 0) or (a.verified == "waived") != (
            a.waiver is not None
        ):
            continue
        receipts.append(
            d.Finding(
                f.key,
                f.severity,
                f.state,
                f.round,
                a.kind,
                hashlib.sha256(canonical(a.to_dict()).encode()).hexdigest(),
                a.line,
                "other-unit",
                (digest("observer"),),
                a.verified,
                f.tree,
                a.waiver,
            )
        )
    return tuple(receipts)


def _rules(trial: Trial) -> leak.Ruleset | None:
    if trial.private_names is None:
        return None
    if trial.profile == "unspecified-list":
        return leak.Ruleset.local()
    classes = (
        leak.PRODUCT - frozenset({"path.home"})
        if trial.profile == "weaker"
        else leak.PROFILES[trial.profile]
    )
    return leak.Ruleset.local(
        leak.Denylist.parse("\n".join(trial.private_names)), classes=classes
    )


@dataclass
class Recorder:
    trial: Trial

    def verify(
        self,
        request: b.Request,
        evidence: b.Evidence,
        packet: str,
        answer: str | None,
        /,
    ) -> bool:
        self.trial.counts["verify"] += 1
        value = self.trial.verifier
        if isinstance(value, BaseException):
            raise value
        return cast(bool, value)


@dataclass(frozen=True)
class Exchange:
    request: b.Request
    packet: b.Packet
    evidence: b.Evidence
    answer: b.Answer | None
    rules: leak.Ruleset | None
    verifier: b.BriefVerifier | None

    def check(self) -> b.BriefResult:
        return b.check_brief(
            self.request,
            self.packet,
            self.evidence,
            verifier=self.verifier,
            rules=self.rules,
            answer=self.answer,
        )


def exchange(trial: Trial) -> Exchange:
    proof = trial.proof
    target = proof["target"]

    def executor(actor: str) -> watch.Execution:
        base = trial.snapshot.execution if trial.snapshot else watcher.CROSS.execution
        if actor == "observer" and trial.snapshot:
            return base
        return replace(base, identity=replace(base.identity, actor=digest(actor)))

    packet = _packet(trial, trial.packet)
    answer = _answer(trial, trial.answer)
    form = trial.request["form"]
    sent = b.render(packet, form)
    returning = trial.request["operation"] == "return"
    request = b.Request(
        target=_target(trial, trial.request["target"]),
        operation=trial.request["operation"],
        sender=digest(trial.request["sender"]),
        recorder=digest(trial.request["recorder"]),
        selected=executor(trial.request["recipient"]),
        form=form,
        dispatch=hashlib.sha256(sent).hexdigest() if returning else None,
    )
    # The group recorder resolves identified neighbours outside this group.
    # Include unidentified rows even if they look harmless to the sender.
    extra = tuple(
        r
        for r in proof.get("range", ())
        if r.get("group", target["group"]) == target["group"]
    )
    inventory = b.Inventory(
        target=_target(trial, target),
        publisher=d.Provenance(
            proof["origin"],
            digest("cut"),
            digest("source"),
            digest(proof["publisher"]),
            "recorder",
            digest("run"),
        ),
        covered=(
            *proof["covered"],
            *(c for c in b.CATEGORIES if c not in trial.recorded),
        ),
        manifest=_manifest(target, trial.recorded, extra),
        references=tuple(
            b.Access(_ref(r), executor(r["recipient"]).identity.actor, r["accessible"])
            for r in proof.get("references", ())
        ),
        waivers=tuple(b.QuoteWaiver(**r) for r in proof.get("waivers", ())),
        verified_findings=_receipts(answer),
        executed=executor(proof["executed"]) if returning else None,
    )
    delivered = (
        b.render(_packet(trial, proof["delivered"]), form)
        if "delivered" in proof
        else sent
    )
    received = _answer(trial, proof["received"]) if "received" in proof else answer
    evidence = b.Evidence(
        inventory=inventory,
        claims=tuple(_claims(target, r) for r in trial.recorded["writers"]),
        packet=delivered,
        answer=b.render(received, form) if received else None,
    )
    return Exchange(
        request,
        packet,
        evidence,
        answer,
        _rules(trial),
        Recorder(trial) if trial.verifier is not None else None,
    )


def test_budget_uses_delivered_five_writer_watch_bytes_and_all_subject_evidence() -> (
    None
):
    trial = watch_cut()
    snapshot = trial.snapshot
    assert snapshot
    (subject,) = snapshot.subjects
    budget = group.WatchBudget()
    delta = group.attributed_delta(frozenset({subject.binding.actor}), snapshot.changes)
    # Question, binding, checkpoint and group already occur in the typed
    # target. Preserve all remaining 2F evidence in the one scanned message.
    trial.packet["context"] = [
        canonical(
            {
                "facts": [s.facts.to_dict() for s in snapshot.subjects],
                "delta": [item.to_dict() for item in delta],
                "activity": [],
                "gaps": [],
            }
        )
    ]
    observation = trial.recorded["observations"][0]
    observation["text"] = "A repeated request was observed. " * 1000
    ref = {
        "ref": "evidence/run.txt",
        "version": trial.packet["target"]["group_revision"],
        "content": digest(observation["text"]),
    }
    trial.packet["manifest"]["observations"] = [
        {"key": observation["key"], "source": observation["source"], "reference": ref}
    ]
    trial.proof["references"] = [{**ref, "recipient": "observer", "accessible": True}]
    data = exchange(trial)
    assert data.check().verdict == "allow"
    wire = data.evidence.packet.decode()
    record = json.loads(wire)
    (entry,) = record["target"]["snapshot"]["subjects"]
    assert entry["question"] == subject.question.to_dict()
    assert entry["binding"] == subject.binding.to_dict()
    assert subject.checkpoint and entry["checkpoint"] == subject.checkpoint.to_dict()
    assert json.loads(record["context"][0])["facts"] == [subject.facts.to_dict()]
    print("typed watch planning units", group.measure(wire), "budget", budget.packet)
    assert group.measure(wire) <= budget.packet < group.measure(observation["text"])


def many_subjects(size: int) -> Trial:
    trial = watch_cut()
    snapshot = trial.snapshot
    assert snapshot
    (seed,) = snapshot.subjects
    assert seed.checkpoint
    subjects: list[group.Subject] = []
    replies: list[watch.Verdict] = []
    for i in range(size):
        key = digest(f"premise {i}")
        binding = replace(seed.binding, pending=key)
        question = replace(
            seed.question, actor=replace(seed.question.actor, premise=key)
        )
        pin = replace(seed.checkpoint, ref=premise.checkpoint_ref(binding))
        subjects.append(
            replace(seed, binding=binding, question=question, checkpoint=pin)
        )
        replies.append(replace(watcher.REPLY, premise=key, revision=question.revision))
    trial.snapshot = replace(snapshot, subjects=tuple(subjects))
    trial.request["operation"] = "return"
    trial.replies = tuple(reversed(replies))
    trial.answer = {"replies": [r.to_dict() for r in trial.replies]}
    return trial


@pytest.mark.parametrize("size", [1, 1000])
def test_one_batch_on_actual_subjects_and_replies(size: int) -> None:
    trial = many_subjects(size)
    with (
        patch.object(watch, "validate_verdicts", wraps=watch.validate_verdicts) as gate,
        patch.object(leak, "scan_fields", wraps=leak.scan_fields) as fields,
        patch.object(leak, "scan_text", wraps=leak.scan_text) as texts,
    ):
        result = decide(trial)
    assert result.verdict == "allow" and result.statuses == ("CONFIRMED",) * size
    assert [len(rows) for rows in gate.call_args.args] == [size, size]
    counts = (
        trial.counts["verify"],
        trial.counts["compare"],
        gate.call_count,
        fields.call_count,
        texts.call_count,
    )
    print(
        "subjects",
        size,
        "verify compare watch fields text",
        counts,
        "wire byte lengths",
        tuple(len(c.args[1]) for c in texts.call_args_list),
    )
    assert counts == (1, 1, 1, 2, 2)


def test_two_checks_are_two_batches_even_on_an_identical_retry() -> None:
    trial = example(reply=True)
    with (
        patch.object(leak, "scan_fields", wraps=leak.scan_fields) as fields,
        patch.object(leak, "scan_text", wraps=leak.scan_text) as texts,
    ):
        first = decide(trial)
        assert decide(trial) == first and first.verdict == "allow"
    assert (
        trial.counts["verify"],
        trial.counts["compare"],
        fields.call_count,
        texts.call_count,
    ) == (2, 2, 4, 4)


def test_initial_only_when_the_challenged_subject_is_planning_without_changes() -> None:
    for trial, initial in ((watch_cut(idle=True), False), (example("watch"), True)):
        for target in (
            trial.request["target"],
            trial.proof["target"],
            trial.packet["target"],
        ):
            target["initial"] = initial
        refused(trial, "stale")


def test_a_nonblocking_question_needs_no_blocking_checkpoint() -> None:
    trial = watch_cut()
    snapshot = trial.snapshot
    assert snapshot
    (subject,) = snapshot.subjects
    trial.snapshot = replace(snapshot, subjects=(replace(subject, checkpoint=None),))
    refused(trial, "stale")
    advisory = replace(
        subject, question=replace(subject.question, blocking=False), checkpoint=None
    )
    trial.snapshot = replace(snapshot, subjects=(advisory,))
    assert decide(trial).verdict == "allow"


def test_repeated_reply_does_not_conceal_a_wrong_first_revision() -> None:
    stale = replace(watcher.REPLY, generation=1)
    result = watcher.assess((stale, watcher.REPLY))
    assert not result.complete and result.reason == "incomplete"
    assert result.problems == (
        (watcher.ACTOR.premise, "stale-verdict"),
        (watcher.ACTOR.premise, "duplicate"),
    )


def test_new_assignment_or_modified_packet_cannot_reuse_a_dispatch() -> None:
    data = exchange(example(reply=True))
    result = data.check()
    assert result.verdict == "allow" and result.packet_digest == data.request.dispatch
    assert (
        data.evidence.answer
        and result.answer_digest == hashlib.sha256(data.evidence.answer).hexdigest()
    )
    packet = replace(data.packet, context=("Additional observations.",))
    newer = replace(
        data,
        evidence=replace(data.evidence, packet=b.render(packet, data.request.form)),
        packet=packet,
    )
    assert newer.check().reason == "delivery-changed"
    assert (
        replace(data, request=replace(data.request, dispatch=None)).check().reason
        == "delivery-changed"
    )
    assert (
        replace(data, evidence=replace(data.evidence, answer=b"{}")).check().reason
        == "delivery-changed"
    )
    assert (
        replace(data, request=replace(data.request, operation="dispatch"))
        .check()
        .reason
        == "inventory"
    )
    assert replace(data, answer=None).check().reason == "delivery-changed"
    assert (
        replace(data, evidence=replace(data.evidence, answer=None)).check().reason
        == "delivery-changed"
    )
    assert (
        replace(
            data,
            request=replace(
                data.request, target=replace(data.request.target, generation=9)
            ),
        )
        .check()
        .reason
        == "stale"
    )


def test_every_pin_is_checked_by_the_receiver_including_prior_history() -> None:
    data = exchange(example(reply=True))
    inv = data.evidence.inventory
    (receipt,) = inv.verified_findings
    for damaged in (
        replace(inv, verified_findings=()),
        replace(inv, verified_findings=(replace(receipt, anchor=digest("old")),)),
    ):
        assert (
            replace(data, evidence=replace(data.evidence, inventory=damaged))
            .check()
            .reason
            == "no-anchor"
        )
    one, two = data.evidence.claims
    assert (
        replace(
            data,
            evidence=replace(data.evidence, claims=(replace(one, revision=99), two)),
        )
        .check()
        .reason
        == "unverified-inventory"
    )
    assert (
        replace(
            data,
            evidence=replace(data.evidence, claims=(replace(one, resources=()), two)),
        )
        .check()
        .reason
        == "claims"
    )
    assert (
        replace(data, evidence=replace(data.evidence, claims=(two,))).check().reason
        == "unverified-inventory"
    )


@pytest.mark.parametrize("mode", MODES)
def test_wire_round_trip_preserves_every_field_and_rejects_different_bytes(
    mode: str,
) -> None:
    data = exchange(example(mode, reply=True))
    assert data.answer
    for obj in (data.request, data.packet, data.answer, data.evidence.inventory):
        assert type(obj).from_dict(obj.to_dict()) == obj
    assert "Try a counterexample" in data.evidence.packet.decode()
    for changed in (
        b"",
        data.evidence.packet + b" ",
        b"\xff",
        b'{"question":"a","question":"b"}',
    ):
        assert (
            replace(data, evidence=replace(data.evidence, packet=changed))
            .check()
            .reason
            == "delivery-changed"
        )
    with pytest.raises(HarnessError, match="brief_invalid"):
        b.render(data.packet, cast(b.Form, "plain"))


def test_incomplete_lookalike_and_nested_invalid_instances_cannot_authorize() -> None:
    data = exchange(example())
    assert (
        replace(data, request=cast(b.Request, object())).check().reason
        == "brief_invalid"
    )
    assert (
        replace(data, packet=b.Packet.__new__(b.Packet)).check().reason == "unavailable"
    )
    target = replace(data.request.target, assignment=d.VersionRef.__new__(d.VersionRef))
    assert (
        replace(data, request=replace(data.request, target=target)).check().reason
        == "unavailable"
    )
    object.__setattr__(data.request.target.assignment, "revision", False)
    assert data.check().reason == "decision_invalid"


def test_scan_failure_keeps_upstream_code_and_never_uses_an_exception_as_proof() -> (
    None
):
    data = exchange(example())
    with patch.object(
        leak, "scan_text", side_effect=HarnessError("leak_fields_bad_type")
    ):
        assert data.check().reason == "leak_fields_bad_type"
    with patch.object(
        leak, "scan_fields", side_effect=RuntimeError("private diagnostic")
    ):
        result = data.check()
        assert result.reason == "unavailable" and "diagnostic" not in repr(result)
    with (
        patch.object(leak, "scan_fields", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        data.check()


def test_a_missing_proof_is_visible_even_when_the_response_is_complete() -> None:
    trial = clean_answer()
    assert trial.answer
    trial.answer["assessment"].update(
        status="UNPROVEN", missing="No record of retries."
    )
    result = decide(trial)
    assert result.verdict == "allow" and result.statuses == ("UNPROVEN",)
    del trial.answer["assessment"]["missing"]
    refused(trial, "missing-proof")
    watch_result = exchange(example("watch", reply=True)).check()
    assert watch_result.verdict == "allow" and watch_result.contradictions == (
        digest("successor premise"),
    )


def test_claims_match_by_exact_pin_even_if_the_recorder_returns_a_different_order() -> (
    None
):
    data = exchange(five_writers())
    evidence = replace(data.evidence, claims=tuple(reversed(data.evidence.claims)))
    assert replace(data, evidence=evidence).check().verdict == "allow"
    bad = replace(evidence, claims=(evidence.claims[1], *evidence.claims[1:]))
    assert replace(data, evidence=bad).check().reason == "unverified-inventory"


@pytest.mark.parametrize("flag", ["generated", "tracked"])
def test_same_content_does_not_hide_untracked_or_generated_changes(flag: str) -> None:
    trial = example("watch")
    for manifest in (trial.recorded, trial.packet["manifest"]):
        manifest["paths"][0].update(before=None, tracked=False, generated=True)
        manifest["paths"][1].update(after=None)
    assert decide(trial).verdict == "allow"
    changed = trial.packet["manifest"]["paths"][0]
    changed[flag] = not changed[flag]
    assert refused(trial, "missing-writer").gaps == {("paths", 0)}


def test_instructions_require_independent_assessment_at_the_assigned_revision() -> None:
    data = exchange(example())
    assert all(
        term in data.packet.instructions
        for term in ("CONFIRMED", "REFUTED", "UNPROVEN", "severity", "counterexample")
    )
    packet = replace(data.packet, instructions="Please confirm.")
    evidence = replace(data.evidence, packet=b.render(packet, data.request.form))
    assert (
        replace(data, packet=packet, evidence=evidence).check().reason == "leading-only"
    )


def test_another_cut_cannot_claim_a_previous_receipt_even_if_all_labels_still_match() -> (
    None
):
    data = exchange(five_writers())

    @dataclass(frozen=True)
    class Pinned:
        def verify(
            self,
            request: b.Request,
            evidence: b.Evidence,
            packet: str,
            answer: str | None,
            /,
        ) -> bool:
            return (
                request == data.request
                and evidence == data.evidence
                and packet == hashlib.sha256(data.evidence.packet).hexdigest()
                and answer is None
            )

    fixed = replace(data, verifier=Pinned())
    assert fixed.check().verdict == "allow"
    inv = data.evidence.inventory
    replaced = replace(
        inv, publisher=replace(inv.publisher, source_digest=digest("concurrent change"))
    )
    stale = replace(fixed, evidence=replace(data.evidence, inventory=replaced))
    assert stale.check().reason == "unverified-inventory"
    assert fixed.check() == fixed.check()


def test_report_distinguishes_the_failed_subject_from_each_surplus_reply() -> None:
    trial = many_subjects(2)
    second, first = trial.replies
    unknown = replace(first, premise=digest("extra"))
    trial.replies = (first, unknown, replace(second, generation=1), first, unknown)
    trial.answer = {"replies": [r.to_dict() for r in trial.replies]}
    result = decide(trial)
    assert result.verdict == "hold" and result.reason == "incomplete"
    assert result.problems == (
        (1, "stale-verdict", "stale-verdict"),
        (1, "extra", "extra"),
        (3, "duplicate", "duplicate"),
        (4, "duplicate", "duplicate"),
    )
    assert result.gaps == {
        ("subjects", 1),
        ("replies", 1),
        ("replies", 3),
        ("replies", 4),
    }
