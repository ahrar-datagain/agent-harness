"""Observe mode must be safe to chain and must publish one screened result."""

import datetime as dt
import hashlib
import io
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import clock, leak, paths, publication, skills
from harness_core import decisions as d


def digest(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


IDENT = digest("delivery")[:32]


@dataclass
class Invocation:
    args: list[str]
    body: dict[str, Any]
    denylist: Path
    root: Path
    home: skills.Home
    state: Path

    def execute(self, boundary: str = "handoff", raw: str | None = None) -> int:
        from harness_cli import decision_read

        with patch.object(
            sys, "stdin", io.StringIO(json.dumps(self.body) if raw is None else raw)
        ):
            return decision_read.run(["read", "--boundary", boundary, *self.args])


@pytest.fixture
def call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Invocation:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "empty"))
    state = tmp_path / "state"
    locations = paths.resolve(state_dir=str(state))
    denylist = tmp_path / "list"
    denylist.write_text("")
    key = d.DecisionKey(
        digest("tenant"), digest("acme"), digest("unit"), "edit", 1, digest("input")
    )
    scope = d.Scope(
        1,
        digest("workflow"),
        digest("actor"),
        "writer",
        digest("lead"),
        ("edit",),
        (digest("target"),),
        (),
        (),
        clock.utc_stamp(clock.read_ns() + 10**14),
    )
    source = d.Provenance(
        "person",
        digest("request"),
        digest("bytes"),
        scope.lead,
        "person",
        digest("run"),
    )
    store = d.DecisionStore(
        locations, key.tenant, key.project, denylist=leak.Denylist.empty(), tz=dt.UTC
    )
    event = d.Event(
        d.RecordRef(key, "scope", digest("scope")),
        digest("event")[:32],
        1,
        source,
        scope,
    )
    ref = store.append(event, expected_revision=0).version
    root = tmp_path / "releases/2.0.0"
    skill = root / "skills/example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Example\n")
    data = skills.build_manifest(root, harness_version="2.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    home = skills.Home("example", tmp_path / "example")
    home.skills_dir.mkdir()
    (home.skills_dir / "example").symlink_to(skill)
    args = [
        "--state-dir",
        str(state),
        "--release-root",
        str(root),
        "--releases-root",
        str(root.parent),
        "--home",
        f"example={home.skills_dir}",
        "--pin",
        hashlib.sha256(data).hexdigest(),
        "--skill",
        "0",
        "--zone",
        "UTC",
        "--event-id",
        IDENT,
        "--scope",
        json.dumps(ref.to_dict()),
        "--denylist",
        str(denylist),
    ]
    body = dict(
        schema="agent-harness/intake/1",
        actor=scope.actor,
        role=scope.role,
        run=source.run,
        target=scope.targets[0],
        policy_version=1,
        workflow=scope.workflow,
        runtime=digest("runtime"),
        venue="local",
        mode="private",
        observations=[],
        formal=None,
        effect=None,
    )
    return Invocation(args, body, denylist, root, home, state)


def failure(capture: pytest.CaptureFixture[str], call: Invocation) -> str:
    out, err = capture.readouterr()
    assert not out and len(err.splitlines()) == 1
    assert str(call.root.parent.parent) not in err and "private detail" not in err
    assert call.body["actor"] not in err
    return err


@pytest.mark.parametrize(
    ("boundary", "verdict", "status"),
    [
        ("handoff", "hold", 3),
        ("acceptance", "hold", 3),
        ("progress", "allow", 0),
        ("resume", "report", 0),
    ],
)
def test_verdict_and_status(
    call: Invocation,
    capsys: pytest.CaptureFixture[str],
    boundary: str,
    verdict: str,
    status: int,
) -> None:
    with (
        patch.object(
            publication, "publication_stamp", wraps=publication.publication_stamp
        ) as stamp,
        patch.object(leak, "scan_text", wraps=leak.scan_text) as scan,
        patch.object(skills, "check", wraps=skills.check) as check,
        patch.object(d.DecisionStore, "append") as write,
    ):
        for _ in range(2):
            assert call.execute(boundary) == status
            out, err = capsys.readouterr()
            assert not err and len(out.splitlines()) == 1 and str(call.root) not in out
            obj = json.loads(out)
            assert (
                obj["verdict"] == verdict
                and obj["action"] == "edit"
                and obj["advisory"]
            )
            assert obj["candidate"] is None and obj["change"] is None
            if status == 3:
                assert {"missing_formal", "authority"} <= set(obj["unmet"]) and obj[
                    "corrective_step"
                ]
            if boundary != "progress":
                assert obj["readiness"]["files_present"] == "ok"
                assert obj["readiness"]["skill_discovered"] == "unmeasured"
                check.assert_called_once()
                assert list(check.call_args.args[1]) == [call.home]
                assert check.call_args.kwargs["repair"] is False
                check.reset_mock()
            else:
                check.assert_not_called()
            stamp.assert_called_once()
            assert stamp.call_args.kwargs["zone"] == "UTC"
            stamp.reset_mock()
            assert (
                publication.PublicationStamp.from_dict(obj["publication"]).event_id
                == IDENT
            )
            scan.assert_called_once()
            rules, data = scan.call_args.args
            assert (
                rules.has_denylist
                and rules.classes == leak.STRICT
                and data == out.encode()
            )
            scan.reset_mock()
        write.assert_not_called()


@pytest.mark.parametrize("selection", ["previous", "no_root", "copy"])
def test_home_selection(
    call: Invocation, capsys: pytest.CaptureFixture[str], selection: str
) -> None:
    dest = call.home.skills_dir / "example"
    if selection == "previous":
        old = call.root.parent / "1.0.0"
        shutil.copytree(call.root, old)
        dest.unlink()
        dest.symlink_to(old / "skills/example")
    if selection == "no_root":
        index = call.args.index("--releases-root")
        del call.args[index : index + 2]
    proof = call.root.parent.parent / "ownership"
    if selection == "copy":
        proof.write_text("[]")
        proof.chmod(0o600)
        call.args.extend(["--ownership", str(proof), "--copy"])
    before = dest.readlink()
    with patch.object(skills, "check", wraps=skills.check) as check:
        assert call.execute() == 3
        obj = json.loads(capsys.readouterr().out)
        if selection == "copy":
            assert check.call_args.kwargs["ownership"] == proof
            assert check.call_args.args[1][0].mode == "copy"
        else:
            assert obj["files_state"] == (
                "foreign" if selection == "no_root" else "stale_link"
            )
            assert obj["readiness"]["files_present"] != "ok"
    assert dest.readlink() == before and not (call.state / "skills").exists()


@pytest.mark.parametrize(
    "fault",
    [
        "truncated",
        "duplicate",
        "nan",
        "override",
        "future",
        "nested",
        "policy",
        "boolean",
        "unsafe",
        "role",
    ],
)
def test_untrusted_input(
    call: Invocation, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    body = call.body
    if fault == "policy":
        del body["policy_version"]
    elif fault == "override":
        body.update(authority=True, boundary="progress")
    elif fault == "future":
        body["schema"] = "agent-harness/intake/2"
    elif fault == "nested":
        body["observations"] = [{"role": "person"}]
    elif fault == "boolean":
        body["policy_version"] = True
    elif fault == "unsafe":
        body["target"] = "../private detail"
    elif fault == "role":
        body["role"] = "private detail"
    raw = json.dumps(body)
    raw = {
        "truncated": raw[:-1],
        "duplicate": '{"actor":"private detail",' + raw[1:],
        "nan": raw.replace('"policy_version": 1', '"policy_version": NaN'),
    }.get(fault, raw)
    assert call.execute(raw=raw) == 1
    failure(capsys, call)


@pytest.mark.parametrize(
    "fault", ["missing", "hit", "scanner", "read", "interrupted", "usage"]
)
def test_no_partial_observation(
    call: Invocation, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    if fault == "missing":
        del call.args[-2:]
    if fault == "hit":
        call.denylist.write_text("verdict\n")
    if fault == "usage":
        call.args.extend(["--private", "private detail"])
    if fault in ("scanner", "read", "interrupted"):
        target, name = (leak, "scan_text") if fault == "scanner" else (skills, "check")
        exc = (
            KeyboardInterrupt()
            if fault == "interrupted"
            else OSError(f"{call.root} private detail")
        )
        with patch.object(target, name, side_effect=exc):
            status = call.execute()
    else:
        status = call.execute()
    assert status == {"usage": 2, "interrupted": 130}.get(fault, 1)
    err = failure(capsys, call)
    if fault == "missing":
        assert "--denylist" in err


def test_clock_gap_is_visible(
    call: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch.object(
        publication,
        "publication_stamp",
        return_value=publication.PublicationStamp(IDENT, "unavailable", None),
    ):
        assert call.execute() == 3
    obj = json.loads(capsys.readouterr().out)
    assert obj["publication"]["clock_status"] == "unavailable"
    assert obj["publication"]["published_at"] is None and "clock" in obj["unmet"]


def test_boundary_cannot_be_overridden(
    call: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    call.args.extend(["--boundary=progress"])
    assert call.execute() == 2
    failure(capsys, call)


def test_publication_identifies_only_the_verified_release(
    call: Invocation, capsys: pytest.CaptureFixture[str]
) -> None:
    pin_index = call.args.index("--pin") + 1
    actual = call.args[pin_index]
    for pin, expected in ((actual, actual), (digest("different release"), None)):
        call.args[pin_index] = pin
        assert call.execute() == 3
        payload = json.loads(capsys.readouterr().out)
        assert payload["release_id"] == expected
        if expected is None:
            assert "unverifiable_release" in payload["unmet"]


@pytest.mark.parametrize(
    ("boundary", "explicit", "expected"),
    [
        ("progress", True, 0),
        ("handoff", True, 3),
        ("resume", True, 0),
        ("progress", False, 0),
        ("handoff", False, 3),
        ("resume", False, 3),
    ],
)
def test_broken_host_zone(
    call: Invocation,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    explicit: bool,
    expected: int,
) -> None:
    monkeypatch.setenv("TZ", "Invalid/BrokenZone")
    if not explicit:
        i = call.args.index("--zone")
        del call.args[i : i + 2]
    with patch.object(leak, "scan_text", wraps=leak.scan_text) as scan:
        assert call.execute(boundary) == expected
        out, err = capsys.readouterr()
        assert not err and "BrokenZone" not in out
        scan.assert_called_once()
        assert scan.call_args.args[1] == out.encode()
    result = json.loads(out)
    stamp = publication.PublicationStamp.from_dict(result["publication"])
    assert stamp.event_id == IDENT
    if explicit:
        assert (
            stamp.clock_status == "ok"
            and stamp.published_at
            and stamp.published_at.tz == "UTC"
        )
        assert "clock" not in result["unmet"]
    else:
        assert stamp.clock_status == "unavailable" and stamp.published_at is None
        if boundary != "progress":
            assert "clock" in result["unmet"]
    if expected == 3:
        assert result["verdict"] == "hold"
    else:
        assert result["verdict"] == ("allow" if boundary == "progress" else "report")


def test_zone_fallback_preserves_input_errors(
    call: Invocation,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    i = call.args.index("--zone")
    call.args[i + 1] = "Invalid/BrokenZone"
    assert call.execute("progress") == 1
    assert "clock_zone_unknown" in failure(capsys, call)
    monkeypatch.setenv("TZ", "Invalid/BrokenZone")
    del call.args[i : i + 2]
    call.args[call.args.index("--event-id") + 1] = "private detail"
    assert call.execute("progress") == 1
    assert "publication_invalid" in failure(capsys, call)


def test_store_and_publication_share_explicit_zone(
    call: Invocation,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "UTC")
    zone = "Etc/GMT+2"
    call.args[call.args.index("--zone") + 1] = zone
    with patch.object(d, "DecisionStore", wraps=d.DecisionStore) as store:
        assert call.execute("resume") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["publication"]["published_at"]["tz"] == zone
    store.assert_called_once()
    assert store.call_args.kwargs.get("tz") == clock.zone(zone)
