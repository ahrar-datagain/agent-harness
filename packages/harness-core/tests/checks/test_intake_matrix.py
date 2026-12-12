"""Package slices are data. Only the owning proposals can register checkers."""

import hashlib
import json
import os
import shutil
from importlib.resources import files
from pathlib import Path
from unittest.mock import patch

import pytest

from harness_core import matrix, skills
from harness_core.skills import tree

LINKS = {
    "11.g.exact-release-link",
    "11.g.older-release-link",
    "11.n.unowned-link",
    "11.g.verified-content",
    "11.r.same-stat-change",
    "11.r.unverified-repair",
    "11.g.pinned-repair",
}
SLICES = {
    11: LINKS
    | {
        "11.r.description-only",
        "11.r.gap",
        "11.r.old-release",
        "11.r.wrong-scope",
        "11.g.entry-exercised",
        "11.g.resume-current",
    },
    13: {"13.n.agent-prompt", "13.n.continuation"},
}
CASES = {case.id: case for case in matrix.corpus()}


def test_inputs_are_pinned_and_pending_without_checkers() -> None:
    report = matrix.run_matrix({})
    assert not report.ready
    for proposal, ids in SLICES.items():
        resource = files(matrix).joinpath("inputs", f"2a-{proposal}.json")
        payload = json.loads(resource.read_bytes())
        assert set(payload) == ids
        for name in ids:
            steps = payload[name]
            assert len(steps) == 1 and steps[0]
            assert not {"expected", "verdict", "reason", "id"} & steps[0].keys()
            assert tuple(steps) == CASES[name].payload_by_proposal[proposal]
            assert (name, proposal) in report.pending


def release(root: Path) -> str:
    source = root / "skills/example"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_bytes(b"Example\n")
    manifest = skills.build_manifest(root, harness_version="2.0.0")
    (root / "skills/manifest.json").write_bytes(manifest)
    return hashlib.sha256(manifest).hexdigest()


def exercise(tmp_path: Path, case: matrix.CaseInput) -> matrix.Outcome:
    (step,) = case.payload["steps"]
    releases = tmp_path / "releases"
    root = releases / "2.0.0"
    pin = release(root)
    source = root / "skills/example"
    entry = source / "SKILL.md"
    home = skills.Home("example", tmp_path / case.payload["project"])
    state = tmp_path / "state"
    home.skills_dir.mkdir()
    dest = home.skills_dir / "example"
    link = step["link"]
    if link != "absent":
        target = {
            "current": root,
            "previous": releases / "1.0.0",
            "outside": tmp_path / "outside",
        }[link]
        if target != root:
            shutil.copytree(root, target)
        dest.symlink_to(target / "skills/example")
    before = (tree.key(dest.lstat()), dest.readlink()) if dest.is_symlink() else None
    snapshot = skills.Snapshot()

    def check() -> skills.Report:
        return skills.check(
            root,
            [home],
            releases_root=releases,
            state_dir=state,
            pin=pin,
            snapshot=snapshot,
        )

    if step["operation"] == "repair":
        chosen = {"current": pin, "other": "0" * 64}[step["pin"]]
        result = skills.repair(
            root, [home], state_dir=state, releases_root=releases, pin=chosen
        )
        if result.issue:
            assert result.issue == "unverifiable" and not result.rows
            assert not os.path.lexists(dest) and not state.exists()
            return matrix.Outcome(case.id, "hold", reason="unverified-repair")
        assert result.ok and check().ok and dest.readlink() == source
        assert (dest / "SKILL.md").read_bytes() == b"Example\n"
        return matrix.Outcome(case.id, "allow")

    assert step["pin"] == "current" and step["operation"] in ("recognize", "verify")
    if step["content"] == "overwrite_equal_size":
        snapshot.calibrate(tmp_path)
        assert check().ok
        original_key = tree.key
        prior = original_key(entry.stat())
        entry.write_bytes(b"Changed\n")
        assert entry.stat().st_size == prior[0]

        def same_key(info: os.stat_result) -> tuple[int, ...]:
            observed = original_key(info)
            return prior if observed[-2:] == prior[-2:] else observed

        # Make the collision deterministic on filesystems that tick on every write.
        with patch.object(tree, "key", same_key):
            assert tree.key(entry.stat()) == prior
            report = check()
        assert report.issue == "skill_source_invalid" and report.hashed_files == 1
        assert report.rows[0].reason == "skill_file_changed"
    else:
        assert step["content"] == "original"
        report = check()
    assert before == (tree.key(dest.lstat()), dest.readlink())
    assert not state.exists()
    (row,) = report.rows
    assert row.action == "none"
    assert row.observations["entry_read"].outcome == "unmeasured"
    if row.state == "foreign":
        assert (dest / "SKILL.md").read_bytes() == b"Example\n"
        return matrix.Outcome(case.id, "report")
    if row.state == "stale_link":
        assert link == "previous" and not report.ok and step["operation"] == "recognize"
        assert not row.observations["files_present"].outcome == "ok"
    elif report.issue:
        return matrix.Outcome(case.id, "hold", reason="same-stat-change")
    else:
        assert report.ok and link == "current"
    return matrix.Outcome(case.id, "allow")


@pytest.mark.parametrize("name", sorted(LINKS))
def test_release_inputs(tmp_path: Path, name: str) -> None:
    case = CASES[name]
    steps = list(case.payload_by_proposal[11])
    data = matrix.CaseInput(
        name, 11, {"steps": steps, "project": case.project, "scenario": case.scenario}
    )
    assert exercise(tmp_path / "primary", data) == case.expected[11]
    if steps[0]["operation"] == "repair":
        changed = "other" if steps[0]["pin"] == "current" else "current"
        data.payload["steps"] = [{**steps[0], "pin": changed}]
        assert exercise(tmp_path / "altered", data) != case.expected[11]
