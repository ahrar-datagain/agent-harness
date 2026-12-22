"""Both quick checks compare occurrences, not line numbers or whole-file health."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, radar, verify


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=10
    )


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    folder = tmp_path / "example"
    folder.mkdir()
    _git(folder, "init", "-q", "-b", "main")
    _git(folder, "config", "user.name", "Writer")
    _git(folder, "config", "user.email", "dev@example.org")
    return folder


def _base(repo: Path, text: str, name: str = "sample.py") -> Path:
    target = repo / name
    target.write_text(text)
    _git(repo, "add", "--", name)
    _git(repo, "commit", "-qm", "fixture")
    return target


def test_occurrences_preserve_multiplicity_and_moves(repo: Path) -> None:
    from shutil import which

    from harness_core import changed_findings, leak
    from harness_core.leak.registration import State
    from harness_core.leak.repository import Repository
    from harness_core.leak.review import Review

    term = "Synthetic" + "RestrictedExample"
    rules = leak.Ruleset.local(leak.Denylist.parse(term))

    def review(repository: Repository) -> Review:
        return Review(repository, rules, State(strict=True), {}, None)

    def tools(root: Path, name: str) -> list[str] | None:
        exe = which(name)
        return [exe] if exe else [str(Path(sys.executable).parent / name)]

    source = f"# {term}\nvalue=1\n\n\ndef read(db, rows):\n    for row in rows:\n        db.execute(row)\n"
    target = _base(repo, source)
    moved = target.with_name("renamed.py")
    target.rename(moved)
    moved.write_text(source + f"        db.execute(row)\n\n\n# {term}\nadded=2\n")
    result = changed_findings.compare(repo, {repo: [moved.name]}, tools, review)
    assert not result.errors, result
    assert sorted(row["category"] for row in result.older) == [
        "format",
        "leak",
        "sensor",
    ], result
    assert sorted(row["category"] for row in result.new) == [
        "format",
        "leak",
        "sensor",
    ], result
    assert term not in json.dumps(result.report())


def _checks(repo: Path, target: Path) -> list[dict[str, Any]]:
    cfg, actor = paths.resolve(), radar.current_actor()
    return [
        verify.verify_changed(cfg, repo, actor, [target]),
        radar.land_check(cfg, repo, actor, [target]),
    ]


def test_an_old_and_a_new_format_edit_in_one_replacement(repo: Path) -> None:
    target = _base(repo, "a=1\n\nb = 2\n")
    target.write_text("a=1\n\nb = 3\n")
    for result in _checks(repo, target):
        assert result["ok"] and result["older_count"] == 1, result
    target.write_text("a=1\n\nb=3\n")
    for result in _checks(repo, target):
        assert not result["ok"] and result["older_count"] == 1
        assert [f["line"] for f in result["format_findings"]] == [3]


def test_moved_sensor_and_duplicate(repo: Path) -> None:
    block = "def read(db, rows):\n    for row in rows:\n        db.execute(row)\n"
    target = _base(repo, block)
    target.write_text("value = 1\n\n\n" + block)
    for result in _checks(repo, target):
        assert result["ok"] and result["older_count"] == 1, result
    target.write_text(block + "        db.execute(row)\n")
    for result in _checks(repo, target):
        assert not result["ok"] and result["older_count"] == 1
        assert len(result["sensor_findings"]) == 1
    target.write_text("value = 2\n")
    for result in _checks(repo, target):
        assert result["ok"] and result["older_count"] == 0


def test_private_matches_are_counted_not_disclosed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name = "Synthetic" + "RestrictedExample"
    private = paths.resolve().leak_denylist
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_text(name + "\n")
    private.chmod(0o600)
    target = _base(repo, name + "\n", "memo.txt")
    target.write_text("new heading\n" + name + "\n")
    for command in ("verify-changed", "land-check"):
        assert harness_cli.main([command, "--workspace", str(repo), target.name]) == 0
        out = capsys.readouterr().out
        assert "1 older" in out and name not in out
    target.write_text(name + "\n" + name + "\n")
    for command in ("verify-changed", "land-check"):
        assert (
            harness_cli.main([command, "--json", "--workspace", str(repo), target.name])
            == 3
        )
        out = capsys.readouterr().out
        result = json.loads(out)
        assert (
            name not in out
            and result["older_count"] == 1
            and len(result["leak_hits"]) == 1
        )


def test_559_existing_findings_and_constant_process_count(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def source(n: int) -> str:
        return (
            "def read(db, rows):\n    for row in rows:\n"
            + "        db.execute(row)\n" * n
        )

    files = [f"source_{i}.py" for i in range(1000)]
    for i, rel in enumerate(files):
        (repo / rel).write_text(
            source(4 if i < 139 else 3) if i < 140 else "ready = True\n"
        )
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-qm", "existing findings")
    cfg, actor = paths.resolve(), radar.current_actor()
    launches: list[str] = []
    popen = subprocess.Popen

    def track(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        launches.append(Path(cmd[0]).name)
        return popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", track)

    def measure(n: int, count: int, extra: int = 0) -> tuple[int, int]:
        launches.clear()
        verified = verify.verify_changed(
            cfg, repo, actor, files[:n], run_tests=False, use_cache=False
        )
        cost = len(launches)
        launches.clear()
        landed = radar.land_check(
            cfg,
            repo,
            actor,
            files[:n],
            use_receipt=False,
            include_reviewer_suggestion=False,
        )
        for report in (verified, landed):
            assert report["ok"] == (extra == 0), report.get("comparison_errors")
            assert report["older_count"] == count
            assert len(report["sensor_findings"]) == extra
        return cost, len(launches)

    one = measure(1, 4)
    many = measure(1000, 559)
    print("verify/land subprocess counts", one, many)
    assert one == many
    (repo / files[0]).write_text("# shifted\n" + source(5))
    measure(140, 559, 1)
    (repo / files[0]).write_text(source(3))
    measure(140, 558)


def test_same_line_new_context_and_raw_actor_rule(repo: Path) -> None:
    target = _base(repo, "def run(db, rows):\n    db.execute(rows)\n")
    target.write_text(
        "def run(db, rows):\n    for row in rows:\n        db.execute(rows)\n"
    )
    for result in _checks(repo, target):
        assert not result["ok"] and result["older_count"] == 0
        assert result["sensor_findings"][0]["rule"] == "arch.n_plus_one_loop"
    target.write_text("def check(actor, owner):\n    return actor.thread_id == owner\n")
    for result in _checks(repo, target):
        assert (
            not result["ok"]
            and result["sensor_findings"][0]["rule"] == "arch.raw_thread_equality"
        )


def test_current_and_legacy_receipts_are_distinct(repo: Path) -> None:
    from harness_core import receipts

    target = _base(repo, "a=1\n")
    cfg, actor = paths.resolve(), radar.current_actor()
    fp = receipts.compute_tree_fingerprint(repo, [target.name])
    old = receipts.save_receipt(
        cfg,
        repo,
        actor,
        fingerprint=fp,
        targets=[target.name],
        steps=[],
        sensor_findings=[],
        duration_ms=1,
        run_tests=False,
        ok=True,
    )
    verified = verify.verify_changed(cfg, repo, actor, [target])
    assert verified["ok"] and not verified["cached"] and verified["older_count"] == 1
    assert verified["receipt"]["policy_hash"] != old["policy_hash"]
    cached = verify.verify_changed(cfg, repo, actor, [target])
    assert cached["cached"] and cached["older_count"] == 1
    assert (
        radar.land_check(cfg, repo, actor, [target])["receipt"]["receipt_id"]
        == verified["receipt_id"]
    )


def test_lint_anchors_come_from_both_runs(repo: Path) -> None:
    target = _base(repo, "import os\n")
    target.write_text("# shifted\nimport os\n")
    for result in _checks(repo, target):
        assert result["ok"] and result["older_count"] == 1, result
        assert result["older_findings"][0]["rule"] == "F401"
    target.write_text("import os\nimport sys\n")
    for result in _checks(repo, target):
        assert not result["ok"] and result["older_count"] == 1
        assert [(d["rule"], d["line"]) for d in result["lint_findings"]] == [
            ("F401", 2)
        ]
    target.write_text("import sys\n")
    for result in _checks(repo, target):
        assert not result["ok"] and result["older_count"] == 0


def test_removing_the_use_introduces_a_lint_finding_on_an_unchanged_line(
    repo: Path,
) -> None:
    target = _base(repo, "import os\n\nname = os.name\n")
    target.write_text("import os\n")
    for result in _checks(repo, target):
        assert not result["ok"] and result["older_count"] == 0
        assert result["lint_findings"][0]["rule"] == "F401"


@pytest.mark.parametrize("failure", ["unreadable", "invalid"])
def test_failed_linked_base_read_cannot_turn_into_a_pass(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    from harness_core import changed_findings
    from harness_core.leak.repository import git as read

    _base(repo, "value = 1\n")
    linked = repo.parent / "task"
    _git(repo, "worktree", "add", "-qb", "topic", str(linked))

    def broken(root: Path, *args: str, **kwargs: Any) -> bytes:
        if args[0] == "merge-base":
            if failure == "invalid":
                return b"not-an-oid\n"
            return read(root, "rev-parse", "--verify", "refs/heads/absent")
        return read(root, *args, **kwargs)

    monkeypatch.setattr(changed_findings, "git", broken)
    assert (
        harness_cli.main(["verify", "sample.py", "--workspace", str(linked), "--json"])
        == 3
    )
    report = json.loads(capsys.readouterr().out)
    assert report["comparison_errors"] and not report["ok"]


def test_a_history_that_cannot_be_read_is_said_with_the_way_on(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _base(repo, "old=1\n")
    task = repo.parent / "task"
    _git(repo, "worktree", "add", "-qb", "topic", str(task))
    lost = (repo / ".git/refs/heads/main").read_text().strip()
    # Both sides go on from the commit that is lost, so they share it.
    _base(repo, "other = 1\n", "other.py")
    _base(task, "mine = 1\n", "mine.py")
    (task / "sample.py").write_text("old=1\nnew = 2\n")
    aside = repo.parent / "aside"
    (repo / ".git/objects" / lost[:2] / lost[2:]).rename(aside)
    harness_cli.main(["verify", "sample.py", "--workspace", str(task), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert not report["ok"]
    (error,) = report["comparison_errors"]
    assert error.startswith(
        "Could not compare task (LeakError): Git cannot read a part"
    )
    assert error.endswith(f"`git -C {task} fsck --connectivity-only` names it.")


def test_a_cut_history_is_said_and_charges_nobody_with_old_findings(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _base(repo, "old=1\n")
    clone = repo.parent / "clone"
    # Only a URL makes Git cut the history of a local clone.
    _git(repo, "clone", "-q", "--depth", "1", repo.as_uri(), str(clone))
    task = repo.parent / "task"
    _git(clone, "worktree", "add", "-qb", "topic", str(task))
    _base(repo, "other = 1\n", "other.py")
    _base(repo, "other = 2\n", "other.py")
    _git(clone, "fetch", "-q", "--depth", "1")
    _git(clone, "reset", "-q", "--hard", "origin/main")
    (task / "sample.py").write_text("old=1\nnew = 2\n")

    def check() -> dict[str, Any]:
        harness_cli.main(["verify", "sample.py", "--workspace", str(task), "--json"])
        return json.loads(capsys.readouterr().out)

    report = check()
    assert not report["ok"] and not report["format_findings"], report
    assert report["comparison_errors"] == [
        "Could not compare task (CutHistory): its history is cut (a shallow clone), so"
        " the commit it shares with the root checkout cannot be found. Run `git fetch"
        " --unshallow` there and check again."
    ]
    _git(task, "fetch", "-q", "--unshallow")
    report = check()
    assert report["ok"] and not report["comparison_errors"], report
    assert report["older_count"] == 1
