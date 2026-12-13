"""Import roots require evidence from this project, environment or approval."""

import sys
from pathlib import Path

import pytest

from harness_evidence.run import run_suite
from harness_evidence.workspace import export_verified, snapshot, source_roots

from .test_workspace_snapshot import commit, repository


@pytest.mark.parametrize("folder", ["src", "lib", "packages/unit/src"])
@pytest.mark.parametrize(
    "evidence", ["package", "namespace", "data", "conftest", "pythonpath", "person"]
)
def test_layout_alone_is_not_an_import_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, evidence: str
) -> None:
    repo = repository(tmp_path, monkeypatch)
    directory = repo.root / folder
    directory.mkdir(parents=True)
    if evidence in ("package", "pythonpath", "person"):
        (directory / "__init__.py").write_bytes(b"")
    if evidence == "data":
        (directory / "note.txt").write_text("data")
        import_line = "answer=42"
    else:
        (directory / "nested_code.py").write_text("answer=42\n")
        if evidence in ("package", "namespace"):
            import_line = f"from {folder.replace('/', '.')}.nested_code import answer"
        else:
            import_line = "from nested_code import answer"
    if evidence == "pythonpath":
        (repo.root / "pytest.ini").write_text(f"[pytest]\npythonpath={folder}\n")
    if evidence == "conftest":
        (repo.root / "conftest.py").write_text(
            f"import sys,os\nsys.path.insert(0,os.path.abspath({folder!r}))\n"
        )
    want = evidence in ("conftest", "pythonpath", "person")
    (repo.root / "test_sample.py").write_text(f"""import sys
from pathlib import Path
{import_line}
def test_check():
    assert answer==42
    assert (Path({folder!r}).resolve() in [Path(p).resolve() for p in sys.path]) == {want!r}
""")
    commit(repo)
    snap = snapshot(repo)
    roots = source_roots(snap, (folder,) if evidence == "person" else ())
    dest = tmp_path / "export"
    with export_verified(repo, dest, snap):
        result = run_suite(
            (sys.executable, "-m", "pytest", "-q"),
            dest,
            timeout=20,
            checkout=repo.root,
            roots=roots,
        )
    assert result.code == 0 and not result.gap and result.report
    assert result.report.attempts[0].outcome == "passed"


def test_declared_but_uninstalled_is_a_candidate_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = repository(tmp_path, monkeypatch)
    (repo.root / "nested").mkdir()
    (repo.root / "nested/__init__.py").write_bytes(b"")
    (repo.root / "nested/value.py").write_text("result=42\n")
    (repo.root / "pyproject.toml").write_text(
        '[tool.setuptools]\npackage-dir={""="nested"}\n'
    )
    (repo.root / "test_local.py").write_text("""import sys
from pathlib import Path
from nested.value import result
def test_here():
    assert result==42
    assert Path('nested').resolve() not in [Path(p).resolve() for p in sys.path]
""")
    commit(repo)
    snap = snapshot(repo)
    dest = tmp_path / "export"
    with export_verified(repo, dest, snap):
        result = run_suite(
            (sys.executable, "-m", "pytest", "-q"),
            dest,
            timeout=20,
            checkout=repo.root,
            roots=source_roots(snap),
        )
    assert result.code == 0 and not result.gap


def test_explicit_folder_comes_after_stdlib_but_before_other_distributions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = repository(tmp_path, monkeypatch)
    src = repo.root / "src"
    src.mkdir()
    (src / "queue.py").write_text("answer=1\n")
    (src / "logging.py").write_text("answer=1\n")
    (src / "tiny_example.py").write_text("answer=42\n")
    (
        repo.root / "test_imports.py"
    ).write_text("""import queue,logging,tiny_example,sys,sysconfig
from pathlib import Path
def test_paths():
    checks = (hasattr(queue, 'Queue'), hasattr(logging, 'getLogger'), tiny_example.answer == 42)
    print("import checks queue logging tiny_example", checks, flush=True)
    paths = [str(Path(p).resolve()) for p in sys.path]
    def positions(value):
        if not value:
            return None
        physical = str(Path(value).resolve())
        return (value == physical, [i for i,p in enumerate(sys.path) if p == value],
                [i for i,p in enumerate(paths) if p == value],
                [i for i,p in enumerate(paths) if p == physical])
    print("import positions: canonical, raw matches, original assertion matches, resolved matches")
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        print("import positions", key, positions(sysconfig.get_path(key)), flush=True)
    print("import positions extensions", positions(sysconfig.get_config_var('DESTSHARED')), flush=True)
    print("import positions src", positions(str(Path('src').resolve())), flush=True)
    assert queue.Queue and logging.getLogger() and tiny_example.answer==42
    library=paths.index(str(Path(sysconfig.get_path('stdlib')).resolve()))
    project=paths.index(str(Path('src').resolve()))
    packages=paths.index(str(Path(sysconfig.get_path('purelib')).resolve()))
    assert library < project < packages
    for folder in (sysconfig.get_path('platstdlib'), sysconfig.get_config_var('DESTSHARED')):
        if folder and str(Path(folder).resolve()) in paths:
            assert paths.index(str(Path(folder).resolve())) < project
""")
    commit(repo)
    snap = snapshot(repo)
    dest = tmp_path / "export"
    with export_verified(repo, dest, snap):
        result = run_suite(
            (sys.executable, "-m", "pytest", "-q", "-s", "--tb=short"),
            dest,
            timeout=25,
            checkout=repo.root,
            roots=source_roots(snap, ("src",)),
            diagnostics=True,
        )
    assert result.code == 0 and result.report and not result.gap
