"""Public session controls and the optional team notification path."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_cli import main, onboarding
from harness_cli.probes import Check
from harness_core import paths, radar, t3_runs
from harness_core.coordination import commands, engine, updates
from harness_core.coordination.store import Doc, Store, actor_for_thread
from harness_core.errors import HarnessError
from harness_guardd import team_gate

LEAD = actor_for_thread("synthetic")


@pytest.fixture
def enrolled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "synthetic")
    store = Store(paths.resolve(), root)
    commands.initialize(store, LEAD, name="sample")
    engine.execute(
        store,
        LEAD,
        dict(
            op="work",
            id="only",
            generation=1,
            request="item",
            objective="private objective",
            done_when="checked",
            owner=LEAD,
        ),
    )
    return store


def test_session_budget_settings_round_trip(
    enrolled: Store, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    s = enrolled
    args = ["radar", "config", "--workspace", str(s.root), "--json"]
    assert main(args + ["--session-step-budget", "12000"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["settings"]["session_step_budget"] == 12000
    )
    with radar.open_db(s.config, s.root) as db:
        assert radar.effective_settings(db)["session_step_budget"] == 12000
    other = tmp_path / "other"
    other.mkdir()
    assert main(["radar", "config", "--workspace", str(other), "--json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["settings"]["session_step_budget"]
        == 1_200_000
    )
    for value in (0, -1, True):
        with pytest.raises(HarnessError, match="radar_setting_invalid"):
            radar.configure(s.config, s.root, session_step_budget=value)
    assert radar.configure(s.config, s.root)["session_step_budget"] == 12000


def test_doctor_only_counts_current_work_on_request(
    enrolled: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    s = enrolled

    def doctor(*args: str) -> list[Doc]:
        with (
            patch.object(onboarding, "inspect", return_value=onboarding.Inspection()),
            patch.object(
                onboarding.guard,
                "note",
                return_value=Check("agents", "none", "ok", "none"),
            ),
            patch.object(onboarding.hooks, "inspect", return_value=([], [])),
            patch.object(onboarding.ticket_hooks, "inspect_all", return_value=([], [])),
            patch.object(
                onboarding.review_hooks, "inspect_runtime_hooks", return_value=([], [])
            ),
            patch.object(onboarding, "workspace_checks", return_value=[]),
            patch.object(
                onboarding,
                "reviewer_check",
                return_value=Check("review", "none", "ok", "none"),
            ),
            patch.object(t3_runs, "status", return_value="ok"),
        ):
            assert main(["doctor", "--json", *args]) == 0
        data = json.loads(capsys.readouterr().out)
        return [r for r in data["checks"] if r["code"] == "workspace.session_budget"]

    assert not doctor()
    (report,) = doctor("--workspace", str(s.root))
    assert report["state"] == "ok"
    assert all(unit in report["message"] for unit in ["steps", "bytes", "%"])
    radar.configure(s.config, s.root, session_step_budget=100)
    (warning,) = doctor("--workspace", str(s.root))
    assert warning["state"] == "you" and warning["note"]
    assert "steps" in warning["message"] and "bytes" in warning["message"]
    assert "harness radar config" in warning["next"]


def test_notice_stop_preserves_selection_and_unread_events(enrolled: Store) -> None:
    s = enrolled
    engine.refresh(s, LEAD, "only")
    with s.open() as db:
        instance = db.execute("SELECT instance FROM project").fetchone()[0]
    policy: Doc = {
        "roots": [str(s.root)],
        "mode": "notify",
        "context": "summary",
        "instance": instance,
    }
    payload: Doc = {"hook_event_name": "SessionStart", "cwd": str(s.root)}
    before = updates.inbox_page(s, LEAD)
    radar.configure(s.config, s.root, session_step_budget=10)
    response = team_gate.handle(s, payload, policy, "claude", "SessionStart")
    output = response["hookSpecificOutput"]
    assert "permissionDecision" not in output
    text = output["additionalContext"]
    assert (
        "not computed" in text
        and "harness team catch-up" in text
        and "private objective" not in text
    )
    assert before == updates.inbox_page(s, LEAD)
    with s.open() as db:
        assert tuple(
            db.execute(
                "SELECT task,announced,hinted FROM sessions WHERE actor=?", (LEAD,)
            ).fetchone()
        ) == ("only", 0, 0)
    radar.configure(s.config, s.root, session_step_budget=1_200_000)
    assert "private objective" in str(
        team_gate.handle(s, payload, policy, "claude", "SessionStart")
    )


@pytest.mark.parametrize("stage", ["busy", "format_delta", "assignments"])
@pytest.mark.parametrize("kind", ["SessionStart", "UserPromptSubmit"])
def test_late_notice_stop_cannot_bind_or_acknowledge(
    enrolled: Store, stage: str, kind: str
) -> None:
    from harness_core import read_budget
    from harness_core.coordination import attention, threads
    from harness_core.coordination.view import View

    s = enrolled
    engine.refresh(s, LEAD, "only")
    with s.open(write=True) as db:
        db.execute("UPDATE project SET host_project='project'")
        if stage == "busy":
            # Force live pass validation. A bare existence probe can finish
            # inside a single unsampled interval at the end of the notice.
            db.execute(
                """INSERT INTO proofs(task,version,submitted,author,evidence,result,verdict,judge,reviewed)
                SELECT id,seq,seq,owner,'record','passed','pass',?,seq FROM tasks""",
                (actor_for_thread("reviewer"),),
            )
        instance = db.execute("SELECT instance FROM project").fetchone()[0]
        before = tuple(
            db.execute("SELECT * FROM sessions WHERE actor=?", (LEAD,)).fetchone()
        )
    policy: Doc = {
        "roots": [str(s.root)],
        "mode": "conflict",
        "context": "summary",
        "instance": instance,
    }
    payload: Doc = {"hook_event_name": kind, "cwd": str(s.root)}
    module = {"busy": threads, "format_delta": updates, "assignments": attention}[stage]
    original = getattr(module, stage)

    def near_limit(v: View, *args: object, **kw: object) -> object:
        meter = read_budget.current()
        assert meter is not None
        meter.steps = meter.limit - meter.fetched_bytes
        return original(v, *args, **kw)

    with (
        patch.object(threads, "enabled", return_value=True),
        patch.object(module, stage, side_effect=near_limit) as probe,
    ):
        response = team_gate.handle(s, payload, policy, "claude", kind)
    probe.assert_called_once()
    assert "not computed" in str(response) and "team split" in str(response)
    assert "harness radar config --session-step-budget" in str(response)
    if stage == "busy":
        assert "private objective" in str(response)
        assert "already own" not in str(response)
    with s.open() as db:
        assert before == tuple(
            db.execute("SELECT * FROM sessions WHERE actor=?", (LEAD,)).fetchone()
        )
        assert not db.execute("SELECT 1 FROM routes").fetchone()
    assert not (
        s.config.state / team_gate.FEATURE / "sessions" / (LEAD + ".json")
    ).exists()


def test_doctor_warns_at_eighty_percent_and_distinguishes_unavailable(
    enrolled: Store,
) -> None:
    from harness_core import read_budget

    meter = read_budget.Budget(1000, counting=True, steps=700, fetched_bytes=99)
    with patch.object(
        radar, "measure_session", return_value=(read_budget.Budget(1000), meter)
    ):
        assert (
            onboarding.session_budget_check(enrolled.root, enrolled.config).state
            == "ok"
        )
        meter.charge(1)
        assert (
            onboarding.session_budget_check(enrolled.root, enrolled.config).state
            == "you"
        )
    with patch.object(
        radar, "measure_session", side_effect=HarnessError("team_graph_cycle")
    ):
        result = onboarding.session_budget_check(enrolled.root, enrolled.config)
        assert result.state == "unknown" and "%" not in result.message and result.note


def test_overlapping_policies_share_one_allowance_and_never_partially_advance(
    enrolled: Store, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import sys
    from types import SimpleNamespace

    from harness_core import read_budget

    outer = enrolled
    nested = outer.root / "nested"
    nested.mkdir()
    inner = Store(outer.config, nested)
    commands.initialize(inner, LEAD, name="other")
    engine.refresh(outer, LEAD, "only")

    def policy(s: Store) -> tuple[Path, Doc]:
        with s.open() as db:
            instance = db.execute("SELECT instance FROM project").fetchone()[0]
        return s.root, dict(
            roots=[str(s.root)], mode="notify", context="summary", instance=instance
        )

    entries = [policy(outer), policy(inner)]
    data = json.dumps(dict(hook_event_name="SessionStart", cwd=str(nested))).encode()
    original = team_gate.handle
    meters: list[read_budget.Budget] = []
    stop_in_second = False

    def collect(*args: Any, **kwargs: Any) -> Doc:
        meter = read_budget.current()
        assert meter is not None
        meters.append(meter)
        if stop_in_second and len(meters) == 2:
            meter.steps = meter.limit - meter.fetched_bytes
        return original(*args, **kwargs)

    def run() -> str:
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
        with (
            patch.object(team_gate, "_dispatch_policies", return_value=entries),
            patch.object(team_gate, "handle", side_effect=collect),
            patch("signal.signal"),
            patch("signal.alarm"),
        ):
            team_gate.main()
        return json.loads(capsys.readouterr().out)["hookSpecificOutput"][
            "additionalContext"
        ]

    monkeypatch.setattr(
        sys, "argv", ["team_gate", "--dispatch", "claude", "SessionStart"]
    )
    with outer.open() as db:
        initial = tuple(
            db.execute(
                "SELECT hinted,announced FROM sessions WHERE actor=?", (LEAD,)
            ).fetchone()
        )
    radar.configure(inner.config, inner.root, session_step_budget=10)
    assert run() == radar.NOTICE_DEFERRED
    assert meters[0].limit == 10
    radar.configure(inner.config, inner.root, session_step_budget=1_200_000)
    meters.clear()
    stop_in_second = True
    partial = run()
    assert "private objective" in partial and radar.NOTICE_DEFERRED in partial
    assert len(meters) == 2
    with outer.open() as db:
        assert (
            tuple(
                db.execute(
                    "SELECT hinted,announced FROM sessions WHERE actor=?", (LEAD,)
                ).fetchone()
            )
            == initial
        )
    stop_in_second = False
    meters.clear()
    assert "private objective" in run()
    assert len(meters) == 2 and meters[0] is meters[1]
