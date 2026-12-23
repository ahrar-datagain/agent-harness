"""Session persistence, timing, isolated routing and proof of delivery."""

import ast
import json
import os
import runpy
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from harness_core import walk_folder

HERE = Path(__file__).resolve().parents[1] / "skills" / "walkthrough" / "scripts"
BROWSER = runpy.run_path(str(HERE / "browser_choice.py"))
DELIVERY = runpy.run_path(str(HERE / "delivery.py"))
METRICS = runpy.run_path(str(HERE / "frame_scan.py"))
RECORD = runpy.run_path(str(HERE / "record.py"))
NOW = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for marker in BROWSER["MARKERS"]:
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "first-chat")
    return tmp_path / "agent-harness" / "video-walkthrough"


def choose(
    action: str, seconds: float = 0, card: str | None = None, at: float | None = None
) -> dict[str, Any]:
    stamp = (NOW + timedelta(seconds=at)).isoformat() if at is not None else None
    return BROWSER["choose"](action, card, stamp, now=NOW + timedelta(seconds=seconds))


def shown() -> str:
    card = choose("begin")["card"]
    assert choose("shown", 2, card, 2)["remaining_ms"] == 60000
    return card


def test_host_only_needs_no_card_even_on_resume(state: Path) -> None:
    for action in ("host", "begin", "resume", "status"):
        assert choose(action) == {"route": "host", "action": "use_host"}


@pytest.mark.parametrize(
    "problem", ["none", "scenario", "context", "browser", "still_connected"]
)
def test_browser_teardown_before_capture_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    from types import SimpleNamespace

    calls: list[str] = []

    def close(name: str) -> None:
        calls.append(name)
        if problem == name:
            raise RuntimeError(name)

    class PrivateBrowser:
        contexts: list[Any] = []

        def close(self) -> None:
            close("browser")

        def is_connected(self) -> bool:
            return "browser" not in calls or problem == "still_connected"

    def walk(b: PrivateBrowser, rec: Any) -> None:
        b.contexts.extend(
            [
                SimpleNamespace(close=lambda: close("first")),
                SimpleNamespace(close=lambda: close("context")),
            ]
        )
        rec.started = NOW
        close("scenario")

    def finish(_: Any, success: bool) -> None:
        calls.append("published" if success else "partial")

    run = RECORD["run_walk"]
    monkeypatch.setitem(run.__globals__, "calibrate", walk)
    monkeypatch.setattr(RECORD["Recorder"], "finish", finish)
    args = SimpleNamespace(out=tmp_path, calibrate=True)
    if problem == "none":
        run(args, PrivateBrowser())
    else:
        with pytest.raises(RuntimeError):
            run(args, PrivateBrowser())
    assert calls == [
        "scenario",
        "context",
        "first",
        "browser",
        "published" if problem == "none" else "partial",
    ]


def test_terminated_launcher_closes_worker_pipe(tmp_path: Path) -> None:
    # A worker in a new session cannot rely on signals sent to its parent.
    stub = tmp_path / "xvfb-run"
    stub.write_text("#!/bin/sh\n: > ready\nif ! read -r line; then : > closed; fi\n")
    stub.chmod(0o700)
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    with subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            HERE / "record.py",
            "--calibrate",
            "--out",
            "take",
            "--seconds",
            "12",
        ],
        cwd=tmp_path,
        env=env,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as p:
        try:
            end = time.monotonic() + 7
            while (
                not (tmp_path / "ready").exists()
                and p.poll() is None
                and time.monotonic() < end
            ):
                time.sleep(0.02)
            assert (tmp_path / "ready").exists() and not (tmp_path / "closed").exists()
            p.send_signal(signal.SIGTERM)
            out, err = p.communicate(timeout=10)
            assert p.returncode == 3 and not out and b"incomplete" in err
            assert (tmp_path / "closed").exists()
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait(timeout=3)


def test_one_card_even_across_compaction_and_provider_change(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert choose("status")["action"] == "not_asked"
    token = shown()
    assert choose("shown", 7, token, 7)["remaining_ms"] == 55000
    assert choose("resume", 10)["remaining_ms"] == 52000
    assert choose("begin", 15)["action"] == "wait"
    assert choose("yes", 31, token)["action"] == "use_extension"
    monkeypatch.setenv("CODEX_THREAD_ID", "new-provider-conversation")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "changed-account")
    fresh = runpy.run_path(str(HERE / "browser_choice.py"))["choose"]
    for action in ("resume", "begin", "status"):
        assert fresh(action, now=NOW + timedelta(days=1))["action"] == "use_extension"
    assert choose("host", 90)["route"] == "host"
    assert choose("yes", 99, token, 50)["action"] == "use_host"
    assert choose("resume", 3600)["action"] == "use_host"
    monkeypatch.setenv("T3CODE_THREAD_ID", "second-chat")
    assert choose("begin")["action"] == "ask_once"
    assert choose("yes", 1, token)["route"] != "extension"


def test_repeated_invocations_reserve_exactly_one_question(state: Path) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(pool.map(choose, ["begin"] * 24))
    assert len({r["card"] for r in result}) == 1
    assert sum(r["action"] == "ask_once" for r in result) == 1
    assert len(list(state.iterdir())) == 1
    p = next(state.iterdir())
    assert p.stat().st_mode & 0o077 == 0 and state.stat().st_mode & 0o077 == 0
    assert "first-chat" not in p.name + p.read_text()


@pytest.mark.parametrize(
    ("when", "route"),
    [
        (1, "host"),
        (2, "extension"),
        (61.999999, "extension"),
        (62, "extension"),
        (62.000001, "host"),
        (92, "host"),
        (102, "host"),
    ],
)
def test_reply_timestamp_at_the_boundary(state: Path, when: float, route: str) -> None:
    token = shown()
    assert choose("yes", 100, token, when)["route"] == route


def test_timeout_silence_unlinked_and_unsent_answers(state: Path) -> None:
    first = choose("begin")
    token = first["card"]
    assert choose("yes", 1, token)["action"] == "wait"
    choose("shown", 2, token, 2)
    assert choose("yes", 3, "unrelated")["route"] == "pending"
    assert choose("resume", 61)["remaining_ms"] == 1000
    assert choose("status", 62)["action"] == "use_host"
    assert choose("yes", 63, token)["action"] == "use_host"
    assert choose("begin", 100)["action"] == "use_host"


def test_unrecoverable_state_never_enables_extension(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert choose("resume")["action"] == "use_host"
    assert choose("begin")["action"] == "use_host"
    p = next(state.iterdir())
    for bad in [
        "",
        "null",
        "[]",
        '{"route":"extension"}',
        '{"route":"pending","card":12}',
    ]:
        p.write_text(bad)
        assert choose("resume")["action"] == "use_host"
    p.unlink()
    p.symlink_to(state.parent / "untouched")
    assert choose("begin")["action"] == "use_host" and not p.exists()
    monkeypatch.delenv("T3CODE_THREAD_ID")
    assert choose("begin")["action"] == "use_host"
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    monkeypatch.setenv("CODEX_THREAD_ID", "example")
    assert choose("begin")["action"] == "use_host"


def test_damaged_permission_never_means_yes(state: Path) -> None:
    token = shown()
    assert choose("yes", 12, token)["action"] == "use_extension"
    p = next(state.iterdir())
    valid = p.read_text()
    for bad in (True, 123, "x", "A" * 24, "f" * 23, ["yes"]):
        p.write_text(json.dumps({**json.loads(valid), "card": bad}))
        assert choose("resume", 15)["action"] == "use_host"
    p.write_text('{"route": "host", ' + valid[1:])
    assert choose("resume", 20)["action"] == "use_host"


def test_wrong_state_cannot_start_local_scenario(
    state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "scenario.py"
    script.write_text("raise AssertionError()")
    out = tmp_path / "capture"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "record.py",
            "--scenario",
            str(script),
            "--seconds",
            "30",
            "--out",
            str(out),
            "--environment",
            "QA",
            "--workflow",
            "Core",
        ],
    )
    run = RECORD["main"]
    # Simulate the pending card and an explicit extension choice without opening a browser.
    for route in ("not_asked", "wait", "use_extension"):

        def route_for(action: str, selected: str = route) -> dict[str, str]:
            assert action == "status"
            return {"action": selected}

        monkeypatch.setitem(run.__globals__, "choice", route_for)
        assert run() == 3 and not out.exists()


def test_title_uses_actual_roles_and_local_capture_time() -> None:
    title, file_name = DELIVERY["title"], DELIVERY["file_name"]
    stamp = datetime(2026, 1, 1, 23, 59, tzinfo=UTC)
    text = title(
        "Export", "QA", ["Operator", "Reviewer", "Operator"], stamp, "Asia/Kolkata"
    )
    assert text == "Export walk 02 Jan 2026 05-29-00 IST — Operator + Reviewer [QA]"
    name = "export-walk-02-jan-2026-05-29-00-ist-operator-reviewer-qa"
    assert file_name(text) == f"{name}.mp4"
    assert file_name(text, end="-step-000001.png") == f"{name}-step-000001.png"
    for role in ["", "a/b", "a\nb", "a:b", "../path"]:
        with pytest.raises(ValueError):
            title("Export", "QA", [role], stamp, "UTC")
    with pytest.raises(ValueError):
        title("Export", "QA", [], stamp, "UTC")
    with pytest.raises(ValueError):
        title("Export", "QA", ["Operator"], stamp.replace(tzinfo=None), "UTC")


def test_the_helper_names_a_recording_so_that_a_page_can_show_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    role = "Überprüfer Käthe & Söhne #1 (100%)"
    given = ["title", "--workflow", "Export", "--environment", "QA", "--role", role]
    given += ["--started", "2026-12-14T09:30:12+00:00", "--zone", "America/Sao_Paulo"]
    monkeypatch.setattr(sys, "argv", ["delivery.py", *given])
    assert DELIVERY["main"]() == 0
    title, name = capsys.readouterr().out.splitlines()
    text = f"Export walk 14 Dec 2026 06-30-12 -03 — {role} [QA]"
    assert title == f"Title on the page: {text}"
    name = name.removeprefix("Name of the file: ")
    # The command that publishes a walk has the last word on names.
    (tmp_path / name).write_bytes(b"\0\0\0\x20ftypisom" + bytes(60))
    page = f'<head></head><h1>{text}</h1><video src="{name}"></video>'
    (tmp_path / "index.html").write_text(page)
    walk = walk_folder.take(tmp_path, tmp_path.parent / "copy" / "site", everyone=True)
    assert walk.files.keys() == {"index.html", name}


def fixture(tmp_path: Path) -> tuple[list[Path], dict[str, Any]]:
    files = [tmp_path / "journey.mp4", tmp_path / "decision.png"]
    rows: list[dict[str, Any]] = []
    for i, path in enumerate(files):
        path.write_bytes(b"fixture" + bytes([i]))
        rows.append(
            dict(
                DELIVERY["file_record"](path),
                id=f"item-{i}",
                parent="walks",
                trashed=False,
            )
        )
    return files, {
        "account": "owner",
        "folder": "walks",
        "listing_complete": True,
        "files": rows,
    }


def test_verification_reports_metadata_coverage_without_removing_files(
    tmp_path: Path,
) -> None:
    files, listing = fixture(tmp_path)
    listing["files"][0].pop("sha256")
    listing["files"].reverse()
    result = DELIVERY["verify"](files, listing, "owner", "walks")
    assert result == {"matched_files": 2, "sha256_verified": 1, "metadata_only": 1}
    assert all(p.exists() for p in files)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", ""),
        ("id", "item-1"),
        ("name", "decision.png"),
        ("name", "another.mp4"),
        ("parent", "other"),
        ("trashed", True),
        ("bytes", True),
        ("bytes", 9),
        ("sha256", "wrong"),
    ],
)
def test_bad_delivery_is_held(tmp_path: Path, field: str, value: object) -> None:
    files, listing = fixture(tmp_path)
    listing["files"][0][field] = value
    with pytest.raises(ValueError):
        DELIVERY["verify"](files, listing, "owner", "walks")
    assert all(p.is_file() for p in files)


def test_wrong_target_truncated_or_duplicate_file(tmp_path: Path) -> None:
    files, listing = fixture(tmp_path)
    verify = DELIVERY["verify"]
    for change in (
        {"account": "other"},
        {"folder": "other"},
        {"listing_complete": False},
        {"files": listing["files"][:1]},
        {"files": listing["files"] * 2},
    ):
        with pytest.raises(ValueError):
            verify(files, {**listing, **change}, "owner", "walks")
    with pytest.raises(ValueError):
        verify(files[1:], {**listing, "files": listing["files"][1:]}, "owner", "walks")
    files[0].write_bytes(b"changed!")
    with pytest.raises(ValueError, match="checksum"):
        verify(files, listing, "owner", "walks")
    files[0].unlink()
    files[0].symlink_to(files[1])
    with pytest.raises(ValueError):
        verify(files, listing, "owner", "walks")


def test_timing_uses_real_intervals_including_a_stall() -> None:
    from collections import Counter

    collect = METRICS["interval_summary"]
    assert collect(Counter(), 25)["observed_fps"] is None
    data = collect(Counter({Fraction(1, 60): 60, Fraction(1, 10): 1}), 25)
    assert data["longest_interval_ms"] == 100 and data["over_gap_limit"] == 1
    assert data["observed_fps"] == pytest.approx(61 / 1.1)
    assert data["median_interval_ms"] == pytest.approx(1000 / 60)


def test_role_label_needs_visible_evidence_on_the_active_page(tmp_path: Path) -> None:
    from types import SimpleNamespace

    rec = RECORD["Recorder"](SimpleNamespace(out=tmp_path), None)
    page = SimpleNamespace(bring_to_front=lambda: None)

    def wait_for(**kwargs: str) -> None:
        assert kwargs["state"] == "visible"

    proof = SimpleNamespace(
        page=page, inner_text=lambda: "Processor", wait_for=wait_for
    )
    with pytest.raises(ValueError):
        rec.role(page, "Processor", proof)
    rec.active = True
    with pytest.raises(ValueError):
        rec.role(page, "Manager", proof)
    rec.role(page, "Processor", proof)
    proof.page = None
    with pytest.raises(ValueError):
        rec.role(page, "Processor", proof)
    assert rec.roles == ["Processor"]


def test_media_scripts_are_portable_and_read_only_on_import() -> None:
    for p in HERE.glob("*.py"):
        ast.parse(p.read_text(encoding="utf-8"), feature_version=(3, 11))
    with pytest.raises(ValueError, match="duplicate"):
        json.loads('{"bytes":1,"bytes":2}', object_pairs_hook=DELIVERY["unique"])
    assert os.access(HERE, os.R_OK)
