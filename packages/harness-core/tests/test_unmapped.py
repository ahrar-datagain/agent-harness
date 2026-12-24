"""Static import advice must stay independent of whether the checks passed."""

import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths, radar, receipts, verify, verify_policy


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def test_land_without_the_parity_mapping(repo: Path) -> None:
    from harness_core import unmapped

    root = Path(__file__).resolve().parents[3]
    source = "packages/harness-core/src/harness_core/land.py"
    parity = "tests/test_parity.py"
    policy = verify_policy.validate_verify(
        {"mappings": {source: ["tests/test_harness_v3.py"]}}
    )
    # Keep future suites from crowding the parity test out of the bounded sample.
    # Use the real test file, import statement and source layout.
    (repo / source).parent.mkdir(parents=True)
    (repo / source).touch()
    (repo / "tests").mkdir()
    (repo / parity).write_bytes((root / parity).read_bytes())
    (repo / "tests/test_harness_v3.py").touch()
    grouped = {repo: [source]}
    plans, _ = verify.plan_tests(repo, grouped, policy)
    assert parity not in plans[repo][0].tests
    result = unmapped.import_gaps(paths.resolve(), repo, grouped, plans, policy)
    row = result["sources"][source]
    assert parity in row["tests"], row
    assert "tests/test_harness_v3.py" not in row["tests"]
    assert tomllib.loads(row["mapping"])[source] == [
        "tests/test_harness_v3.py",
        *row["tests"],
    ]


def test_both_aliases_and_receipt_reuse(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "service.py").write_text("value = 1\n")
    (repo / "policy.yml").touch()
    (repo / "test_other.py").write_text(
        "import service as sample\nraise AssertionError\n"
    )
    args = ["--workspace", str(repo), "service.py", "policy.yml"]
    assert harness_cli.main(["verify", *args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "untested" and not report["steps"]
    assert report["untested"] == ["policy.yml", "service.py"]
    assert report["import_gaps"]["count"] == 1
    assert report["import_gaps"]["tests"] == ["test_other.py"]
    assert list(report["import_gaps"]["sources"]) == ["service.py"]
    assert report["receipt"]["unselected_importers"] == 1
    assert harness_cli.main(["verify-changed", *args]) == 0
    text = capsys.readouterr().out
    assert "receipt cached" in text and "[untested] policy.yml" in text
    assert '"service.py" = ["test_other.py"]' in text
    assert all(
        word in text
        for word in ("dynamic", "another module", "JavaScript", "TypeScript")
    )
    assert harness_cli.main(["land-check", *args, "--json"]) == 0
    check = json.loads(capsys.readouterr().out)
    assert check["receipt"]["unselected_importers"] == 1
    assert harness_cli.main(["land-check", *args]) == 0
    assert "1 importing Python test file" in capsys.readouterr().out
    test = repo / "test_other.py"
    test.rename(repo / "renamed_test.py")
    assert harness_cli.main(["verify", *args, "--json"]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["cached"] and updated["import_gaps"]["sources"]["service.py"][
        "tests"
    ] == ["renamed_test.py"]
    (repo / "renamed_test.py").unlink()
    assert harness_cli.main(["verify", *args, "--json"]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["cached"] and updated["import_gaps"]["count"] == 0
    assert updated["import_gaps"]["tests"] == []
    assert "dynamic imports" in updated["import_gaps"]["limitations"]
    assert harness_cli.main(["verify", *args]) == 0
    assert "dynamic imports" not in capsys.readouterr().out
    assert updated["receipt"]["unselected_importers"] == 1


def test_shared_importer_and_selected_union(repo: Path) -> None:
    (repo / "pytest.ini").touch()
    (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (repo / "a.py").write_text("value = 1\n")
    (repo / "b.py").write_text("value = 2\n")
    (repo / "test_a.py").write_text(
        "import a, b\n\ndef test_run():\n    assert a.value < b.value\n"
    )
    (repo / "test_shared.py").write_text(
        "import a, b\nfrom b import value\nraise AssertionError\n"
    )
    report = verify.verify_changed(
        paths.resolve(), repo, radar.current_actor(), ["a.py", "b.py"]
    )
    assert report["ok"] and report["status"] == "passed", report
    gaps = report["import_gaps"]
    assert gaps["count"] == report["receipt"]["unselected_importers"] == 1
    assert gaps["tests"] == ["test_shared.py"]
    for name in ("a.py", "b.py"):
        assert gaps["sources"][name]["tests"] == ["test_shared.py"]
        assert gaps["sources"][name]["count"] == 1
    assert "test_shared.py" not in report["steps"][-1]["command"]


def test_inventory_and_sibling_isolation(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for label in ("one", "two"):
        member = repo / label
        member.mkdir()
        subprocess.run(["git", "init", "-q", str(member)], check=True, timeout=10)
        (member / "pkg").mkdir()
        (member / "pkg/service.py").write_text("value = 1\n")
        (member / "widget.ts").touch()
    (repo / "one/pkg/other_test.py").write_text("from . import service as api\n")
    (repo / "two/widget.spec.ts").touch()
    (repo / "one/.gitignore").write_text("ignore.py\n")
    (repo / "one/ignore.py").touch()
    (repo / ".harness.toml").write_text(
        '[verify.mappings]\n"one/widget.ts" = ["one/pkg/other_test.py"]\n'
    )
    args = ["--workspace", str(repo), "--unmapped"]
    assert harness_cli.main(["verify", *args, "--json"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    expected = ["one/pkg/service.py", "two/pkg/service.py"]
    assert inventory["count"] == 2 and inventory["unmapped"] == expected
    assert not receipts.db_path(paths.resolve(), repo).exists()
    assert harness_cli.main(["verify-changed", *args]) == 0
    inventory_text = capsys.readouterr().out
    assert all(name in inventory_text for name in expected)
    assert "2 source" in inventory_text and "JavaScript" in inventory_text
    report = verify.verify_changed(
        paths.resolve(), repo, radar.current_actor(), expected
    )
    assert report["ok"]
    gaps = report["import_gaps"]
    assert gaps["sources"][expected[0]]["tests"] == ["one/pkg/other_test.py"]
    assert gaps["sources"][expected[1]]["count"] == 0


def test_legacy_receipt_and_migration(repo: Path) -> None:
    import sqlite3

    cfg, actor = paths.resolve(), radar.current_actor()
    (repo / "item.py").write_text("value = 1\n")
    (repo / "test_indirect_name.py").write_text("from item import value\n")
    first = verify.verify_changed(cfg, repo, actor, ["item.py"])
    assert first["receipt"]["unselected_importers"] == 1
    db = sqlite3.connect(receipts.db_path(cfg, repo))
    try:
        db.execute("ALTER TABLE receipts DROP COLUMN unselected_importers")
        db.commit()
    finally:
        db.close()
    legacy = receipts.get_receipt(cfg, repo, first["receipt_id"])
    assert legacy and legacy["unselected_importers"] is None
    cached = verify.verify_changed(cfg, repo, actor, ["item.py"])
    assert cached["cached"] and cached["receipt"]["unselected_importers"] is None
    assert cached["import_gaps"]["count"] == 1
    fresh = verify.verify_changed(cfg, repo, actor, ["item.py"], use_cache=False)
    assert fresh["receipt"]["unselected_importers"] == 1
    old = receipts.get_receipt(cfg, repo, first["receipt_id"])
    assert old and old["unselected_importers"] is None


def test_bad_imports_and_links_do_not_change_verdict(repo: Path) -> None:
    (repo / "app.py").write_text("value = 1\n")
    (repo / "test_unknown.py").write_text("from app import (\n")
    (repo.parent / "outside.py").write_text("import app\n")
    (repo / "test_link.py").symlink_to(repo.parent / "outside.py")
    report = verify.verify_changed(
        paths.resolve(), repo, radar.current_actor(), ["app.py"]
    )
    assert report["ok"] and report["status"] == "untested"
    assert report["import_gaps"]["incomplete"] == ["test_unknown.py"]
    assert report["receipt"]["unselected_importers"] is None
    assert not report["import_gaps"]["sources"]["app.py"]["tests"]


def test_import_index_cost_and_skew(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from harness_core import context_pack, unmapped
    from harness_core.leak.repository import git

    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=10)
    cfg = paths.resolve()
    policy = verify_policy.validate_verify({})
    files = [f"src/package/module{i}.py" for i in range(1000)]
    (repo / "src/package").mkdir(parents=True)
    for name in files:
        (repo / name).touch()
    shared = repo / "test_many.py"
    shared.write_text(
        "".join(f"from package import module{i} as m{i}\n" for i in range(1000))
    )
    for i in range(1000):
        (repo / f"test_different_{i}.py").write_text(
            "from package.module0 import value\n"
        )
    calls: list[str] = []
    queries: list[str] = []
    connect, parse = sqlite3.connect, unmapped.parse_imports

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(queries.append)
        return conn

    def parsed(path: str, text: str) -> list[dict[str, Any]]:
        calls.append("parse")
        return parse(path, text)

    def listed(repo: Path, *args: str) -> bytes:
        calls.append("git")
        return git(repo, *args)

    monkeypatch.setattr(sqlite3, "connect", traced)
    monkeypatch.setattr(unmapped, "parse_imports", parsed)
    monkeypatch.setattr(unmapped, "git", listed)

    def run(size: int) -> dict[str, Any]:
        calls.clear()
        queries.clear()
        result = unmapped.import_gaps(cfg, repo, {repo: files[:size]}, {}, policy)
        assert calls.count("git") == 1
        return result

    cold = run(1)
    assert calls.count("parse") == 1001
    assert cold["count"] == 1001
    row = cold["sources"][files[0]]
    assert row["count"] == 1001 and len(row["tests"]) == 10
    assert run(1) == cold
    assert calls == ["git"]
    count = len(queries)
    assert count > 0
    many = run(1000)
    assert calls == ["git"] and len(queries) == count
    assert many["count"] == 1001 and many["sources"][files[0]] == row
    assert many["tests"] == sorted(
        ["test_many.py", *(f"test_different_{i}.py" for i in range(1000))]
    )
    assert all(many["sources"][f]["tests"] == ["test_many.py"] for f in files[1:])
    # Other parser keys in the shared cache cannot replace these import facts.
    context_pack.cached_file_facts(
        cfg,
        repo,
        [(".", "test_many.py", shared.read_text())],
        parser_version="symbols-test",
        extract=lambda path, text: [],
    )
    assert run(1) == cold and calls == ["git"]
    assert len(queries) == count
    shared.write_text("import package.module1\n")
    assert run(1)["count"] == 1000 and calls.count("parse") == 1
    print("warm SQL statements for one and 1000 sources", count, count)


def test_non_python_untested_is_separate(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "workflow.yml").touch()
    args = ["verify", "--workspace", str(repo), "workflow.yml"]
    assert harness_cli.main(args) == 0
    text = capsys.readouterr().out
    assert "[untested] workflow.yml" in text
    assert "0 distinct importing" not in text and "JavaScript" not in text
    assert harness_cli.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["import_gaps"]["count"] is None
    assert report["receipt"]["unselected_importers"] is None
    assert report["import_gaps"]["sources"] == {}


def test_explicit_and_disabled_selection(repo: Path) -> None:
    from harness_core import unmapped

    (repo / "thing.py").write_text("value = 1\n")
    (repo / "test_other.py").write_text(
        "from thing import value\n\n\ndef test_value():\n    assert value == 1\n"
    )
    policy = verify_policy.validate_verify({})
    files = {repo: ["thing.py", "test_other.py"]}
    plans, _ = verify.plan_tests(repo, files, policy)
    assert (
        unmapped.import_gaps(paths.resolve(), repo, files, plans, policy)["count"] == 0
    )
    report = verify.verify_changed(
        paths.resolve(), repo, radar.current_actor(), files[repo], run_tests=False
    )
    assert report["ok"] and not report["receipt"]["run_tests"]
    assert report["import_gaps"]["sources"]["thing.py"]["tests"] == ["test_other.py"]


def test_package_aliases_count_a_file_only_once(repo: Path) -> None:
    from harness_core import unmapped

    (repo / "src/pkg").mkdir(parents=True)
    (repo / "src/pkg/data.py").touch()
    (repo / "test_direct.py").write_text("import src.pkg.data as data\n")
    (repo / "test_both.py").write_text("from src.pkg import data\nimport pkg.data\n")
    source = "src/pkg/data.py"
    gaps = unmapped.import_gaps(
        paths.resolve(), repo, {repo: [source]}, {}, verify_policy.validate_verify({})
    )
    assert gaps["count"] == gaps["sources"][source]["count"] == 2


def test_nested_roots_and_complete_names(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sources = ["backend/app/services/x.py", "packages/demo/lib/example/y.py"]
    for source in sources:
        (repo / source).parent.mkdir(parents=True)
        (repo / source).write_text("value = 1\n")
    names = [f"test_import_{i:02}.py" for i in range(13)]
    for name in reversed(names):
        (repo / name).write_text("from app.services import x\nimport example.y\n")
    args = ["verify", "--workspace", str(repo), *sources]
    assert harness_cli.main([*args, "--json"]) == 0
    gaps = json.loads(capsys.readouterr().out)["import_gaps"]
    assert gaps["count"] == 13 and gaps["tests"] == names
    for source in sources:
        assert gaps["sources"][source]["count"] == 13
        assert gaps["sources"][source]["tests"] == names[:10]
    assert harness_cli.main(args) == 0
    text = capsys.readouterr().out
    assert text.count("3 more") == 2 and names[9] in text and names[10] not in text
    assert "single-part" in text and "dynamic imports" in text


def test_import_advisory_is_mapped_to_all_its_producers() -> None:
    root = Path(__file__).resolve().parents[3]
    policy = verify_policy.validate_verify(
        tomllib.loads((root / ".harness.toml").read_text())["verify"]
    )
    for module in ("verify", "context_pack", "receipts"):
        selection = verify.select_tests(
            root, root, [f"packages/harness-core/src/harness_core/{module}.py"], policy
        )
        assert "packages/harness-core/tests/test_unmapped.py" in selection.python, (
            module
        )
