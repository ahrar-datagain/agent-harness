"""Public preflight, independent case selection and the contents that leave the checkout."""

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from harness_cli import main
from harness_core import leak, matrix

ROOT = Path(__file__).resolve().parents[3]
MATRIX = ROOT / "packages/harness-core/src/harness_core/matrix"


@pytest.mark.parametrize("machine", [False, True])
def test_missing_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    machine: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert main(["release", "check", *(["--json"] if machine else [])]) == 1
    out, err = capsys.readouterr()
    assert "repository" in (out + err).lower() and str(tmp_path) not in out + err
    if machine:
        assert json.loads(out)["verdict"] == "unchecked"
    assert not list(tmp_path.iterdir())


def test_independent_root_and_default(tmp_path: Path) -> None:
    before = matrix.corpus()
    shutil.copytree(MATRIX, tmp_path / "other")
    (tmp_path / "other" / "inputs" / "2c-09.json").unlink()
    alternate = matrix.corpus(resource_root=tmp_path / "other")
    assert before != alternate and matrix.corpus() == before
    partial = matrix.run_matrix({9: lambda rows: ()}, resource_root=tmp_path / "other")
    assert ("09.g.resume", 9) in partial.pending and not partial.ready
    assert ("09.g.resume", 9) in matrix.run_matrix({9: lambda rows: ()}).missing


@pytest.mark.parametrize(
    "file", ["cases.json", "inventory.json", "inputs/2c-09.json", "pin"]
)
def test_acceptance_binds_changes_and_both_commits(file: str) -> None:
    from harness_cli.release_check import changes

    a, b, c = "1" * 40, "2" * 40, "3" * 40
    base = {
        k: (MATRIX / k).read_bytes()
        for k in ("cases.json", "inventory.json", "inputs/2c-09.json")
    }
    base["pin"] = b"first"
    assert not changes(a, b, base, base).digest
    candidate = base.copy()
    item = json.loads(base["cases.json"])["cases"][0]
    if file == "cases.json":
        data = json.loads(base[file])
        item = data["cases"][0]
        item["expected"][str(item["proposals"][0])]["verdict"] = (
            "hold" if item["kind"] == "positive" else "allow"
        )
        candidate[file] = json.dumps(data).encode()
    elif file == "pin":
        candidate[file] = b"other"
    else:
        candidate[file] += b"\n"
    report = changes(a, b, base, candidate)
    assert report.digest and report.details
    if file == "cases.json":
        assert item["id"] in str(report.details) and "allow" in str(report.details)
    assert (
        report.digest == changes(a, b, base, dict(reversed(candidate.items()))).digest
    )
    assert report.digest not in (
        changes(a, c, base, candidate).digest,
        changes(c, b, base, candidate).digest,
        changes(a, b, base, candidate | {"inputs/new-11.json": b"{}"}).digest,
    )


def test_scan_includes_wheel_and_reference(tmp_path: Path) -> None:
    from harness_cli.release_check import scan_outputs

    private = "example" + "-private-marker"
    rules = leak.Ruleset.local(leak.Denylist.parse(private))
    tree = tmp_path / "tree"
    tree.mkdir()
    wheel = tmp_path / "example.whl"
    ref = tree / "reference.md"
    for in_tree, in_wheel in ((False, False), (True, False), (False, True)):
        ref.write_text(private if in_tree else "example")
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("generated.md", private if in_wheel else "example")
        hits = scan_outputs(rules, tree, (wheel,))
        assert bool(hits) == (in_tree or in_wheel)
        assert private not in str(hits)


def test_isolated_wheels_and_resource_shadow(tmp_path: Path) -> None:
    from harness_cli.release_check import build, resources_match

    wheels, lib = build(ROOT, tmp_path)
    assert len(wheels) == len(list((ROOT / "packages").glob("*/pyproject.toml")))
    assert (lib / "yaml/__init__.py").is_file()
    installed = lib / "harness_core"
    source = MATRIX.parent
    assert resources_match(source, installed)
    for name in (
        "skills/budgets.toml",
        "matrix/inventory.json",
        "matrix/inputs/2c-09.json",
    ):
        path = installed / name
        # The install may use hard links into the package cache.
        path.unlink()
        assert not resources_match(source, installed)
        path.symlink_to(source / name)
        assert not resources_match(source, installed)
        path.unlink()
        shutil.copyfile(source / name, path)
        assert resources_match(source, installed)


def test_receiver_compares_individual_observations() -> None:
    from dataclasses import asdict

    from harness_cli.release_check import compare

    rows: dict[str, list[dict[str, object]]] = {}
    for case in matrix.corpus():
        for proposal in case.proposals:
            rows.setdefault(str(proposal), []).append(asdict(case.expected[proposal]))
    data = {"observations": rows, "pass": True}

    def assess() -> matrix.MatrixReport:
        return compare(data, MATRIX, (MATRIX / "inventory.json").read_bytes())

    baseline = assess()
    assert baseline.ready and len(baseline.executed) == 320
    record = rows["1"].pop()
    pair = (str(record["id"]), 1)
    assert pair in assess().missing
    rows["1"].extend((record, record))
    assert pair in assess().duplicate
    rows["1"].pop()
    rows["1"][-1] = dict(
        record, verdict="report" if record["verdict"] != "report" else "allow"
    )
    assert pair in assess().failed
    rows["1"][-1] = dict(record, id="01.r.unlisted")
    assert ("01.r.unlisted", 1) in assess().unexpected
    rows["1"][-1] = dict(record, counts=[("called", False)])
    assert assess().issues


def test_history_includes_superseded_files_identities_and_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_cli.release_check import export, history
    from harness_core.leak.repository import Repository

    from .test_leak_cli import Repo

    local = Repo(tmp_path)
    local.git("config", "user.email", "example@users.noreply.github.com")
    local.add("guide", "example")
    local.commit()
    base = local.git("rev-parse", "HEAD")
    term = "example" + "-private-marker"
    local.git("config", "user.name", term)
    local.add("guide", term)
    local.commit(term)
    flagged = local.git("rev-parse", "HEAD")
    local.git("config", "user.name", "Example")
    local.add("guide", "example")
    local.commit()
    tip = local.git("rev-parse", "HEAD")
    (local.root / "guide").write_text("uncommitted")
    monkeypatch.chdir(local.root)
    repo = Repository.current()
    export(repo, tip, tmp_path / "tree")
    assert (tmp_path / "tree/guide").read_text() == "example"
    policy = leak.Ruleset.local(leak.Denylist.parse(term))
    issues = history(repo, base, tip, policy)
    assert len(issues) >= 4 and term not in str(issues)
    assert "message" in str(issues) and "author" in str(issues)
    assert "guide" in str(issues) and flagged[:12] in str(issues)
    assert not history(repo, flagged, tip, policy)


def test_worker_environment_does_not_inherit_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_cli.release_check import DRIVER, observe

    monkeypatch.setenv("EXAMPLE_PRIVATE", "hidden")
    monkeypatch.setenv("SSH_AUTH_SOCK", "unused")
    tree = tmp_path / "tree"
    driver = tree / DRIVER
    driver.parent.mkdir(parents=True)
    driver.write_text(
        "import json,sys,os,pathlib\n"
        "print(json.dumps(dict(empty=not list(pathlib.Path.home().iterdir()),"
        "isolated=sys.flags.isolated,site=sys.flags.no_site,environment=sorted(os.environ))))\n"
    )
    out = observe(tree, tmp_path / "lib", tmp_path)
    assert out["empty"] and out["isolated"] and out["site"]
    assert set(out["environment"]) <= {
        "PATH",
        "TMPDIR",
        "HOME",
        "LC_CTYPE",
        "PYTHONNOUSERSITE",
    }


def test_usage_never_echoes_a_value(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["release", "check", "--example-private"]) == 2
    assert "example-private" not in capsys.readouterr().err


def test_check_preserves_error_code_and_interruption(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import Mock

    from harness_cli import release_check
    from harness_core.errors import HarnessError

    for exc, code in (
        (HarnessError("release_missing"), "release_missing"),
        (RuntimeError("example-private"), "unavailable"),
    ):
        monkeypatch.setattr(release_check, "check", Mock(side_effect=exc))
        assert main(["release", "check", "--json"]) == 1
        output = capsys.readouterr().out
        assert json.loads(output)["error"] == code and "example-private" not in output
    monkeypatch.setattr(release_check, "check", Mock(side_effect=KeyboardInterrupt))
    assert main(["release", "check"]) == 130


def test_unpushable_or_empty_range_stops_before_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    from time import time
    from unittest.mock import Mock

    from harness_cli import release_check

    from .test_leak_cli import Repo

    local = Repo(tmp_path)
    local.add("guide", "one")
    local.commit()
    start = local.git("rev-parse", "HEAD")
    local.add("guide", "two")
    local.commit()
    middle = local.git("rev-parse", "HEAD")
    local.add("guide", "three")
    local.commit()
    tip = local.git("rev-parse", "HEAD")
    branch = local.git("commit-tree", "HEAD^{tree}", "-p", start, "-m", "example")
    local.git("update-ref", "refs/remotes/origin/main", tip)
    fetch = local.root / ".git/FETCH_HEAD"
    fetch.touch()
    previous = time() - 3 * 86400
    os.utime(fetch, (previous, previous))
    monkeypatch.chdir(local.root)
    slow = Mock(side_effect=AssertionError)
    for name in ("history", "build", "export"):
        monkeypatch.setattr(release_check, name, slow)
    for sha, count in ((start, 2), (middle, 1), (branch, 2)):
        assert main(["release", "check", "--candidate", sha, "--json"]) == 3
        report = json.loads(capsys.readouterr().out)
        assert report["behind"] == count and report["fetch_age_seconds"] >= 3 * 86400
        assert report["verdict"] == "hold" and len(report["holds"]) == 1
        hint = report["holds"][0].lower()
        assert "merge" in hint and "rebase" in hint and str(count) in hint
        assert "matrix" not in report and not slow.called
    assert main(["release", "check"]) == 0
    text = capsys.readouterr().out.lower()
    assert "nothing to release" in text and "git fetch" in text
    assert not slow.called
    assert main(["release", "check", "--base", start, "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert (
        "too old" in str(report["holds"]).lower()
        and "catalog" in str(report["holds"]).lower()
    )
    assert not slow.called


@pytest.mark.parametrize("size", [20, 21, 75])
def test_human_findings_have_a_complete_json_view(
    size: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from typing import Any

    from harness_cli import release_check

    def findings(args: Any, work: Path, report: dict[str, Any]) -> None:
        report["holds"] = ["Review unpublished commits before pushing."]
        report["findings"] = [f"finding-{i:03d}" for i in range(size)]

    monkeypatch.setattr(release_check, "check", findings)
    assert main(["release", "check"]) == 3
    text = capsys.readouterr().out
    assert text.count("finding-") == 20 and "finding-019" in text
    if size > 20:
        assert str(size) in text and "--json" in text
    assert main(["release", "check", "--json"]) == 3
    assert len(json.loads(capsys.readouterr().out)["findings"]) == size


def test_reader_bound_includes_new_decision_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fnmatch import fnmatch

    from harness_cli.release_check import CORE, binding
    from harness_core.leak.repository import Repository

    def query(self: Repository, *args: str) -> bytes:
        if args[0] == "log":
            paths = args[args.index("--") + 1 :]
            assert all(
                any(fnmatch(str(CORE / "decisions" / module), p) for p in paths)
                for module in (
                    "model.py",
                    "store.py",
                    "storage.py",
                    "contract.py",
                    "sqlite_store.py",
                )
            )
        return b"a" * 40

    monkeypatch.setattr(Repository, "run", query)
    data = {"generation": [1, 4], "marker": 1}
    assert (
        binding(Repository(ROOT, ROOT, ROOT), "b" * 40, ROOT, data, None)[
            "oldest_reader"
        ]
        == "a" * 40
    )
