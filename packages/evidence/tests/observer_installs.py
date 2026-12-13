"""Real offline editable builds in synthetic repositories and their linked fixtures."""

import contextlib
import json
import tempfile
from pathlib import Path

from observer_matrix import child

from harness_core.leak.repository import Repository, git
from harness_evidence import run, workspace

BACKENDS = (
    ("setuptools", "setuptools.build_meta", ""),
    ("setuptools", "setuptools.build_meta", "src"),
    ("hatchling", "hatchling.build", "src"),
    ("uv_build>=0.13.7,<0.14", "uv_build", "src"),
    ("setuptools", "setuptools.build_meta", "lib"),
)


def commit(root: Path, *files: str) -> None:
    git(root, "add", "--", *files)
    git(
        root,
        "-c",
        "user.name=Example",
        "-c",
        "user.email=example@example.com",
        "commit",
        "-qm",
        "fixture",
    )


def install(base: Path, require: str, backend: str, layout: str) -> None:
    project = base / "main"
    project.mkdir()
    git(project, "init", "-q", "--template=")
    library = project / layout / "example"
    library.mkdir(parents=True)
    (library / "__init__.py").write_text("answer=42\n")
    config = f"""[build-system]
requires=["{require}"]
build-backend="{backend}"
[project]
name="example"
version="1.0"
"""
    if not layout:
        config += '\n[tool.setuptools]\npackages=["example"]\n'
    if layout == "lib":
        config += '\n[tool.setuptools]\npackage-dir={""="lib"}\n'
    (project / "pyproject.toml").write_text(config)
    (project / "test_demo.py").write_text("""import example
def test_correct():assert example.answer==42
""")
    commit(
        project,
        (library / "__init__.py").relative_to(project).as_posix(),
        "pyproject.toml",
        "test_demo.py",
    )
    env = base / "env"
    program = str(env / "bin/python")
    child(base, "uv", "--offline", "venv", "--python", "3.12", str(env))
    child(
        base, "uv", "--offline", "pip", "install", "--python", program, "pytest==9.2.0"
    )
    edit = ("-e",) if layout != "lib" else ()
    child(
        base,
        "uv",
        "--offline",
        "pip",
        "install",
        "--python",
        program,
        *edit,
        str(project),
    )
    actual = child(
        base,
        program,
        "-c",
        "import json,example,importlib.metadata as m;d=m.distribution('example');print(json.dumps([d.version,example.answer,json.loads(d.read_text('direct_url.json'))['dir_info'].get('editable',False)]))",
    )
    assert json.loads(actual) == ["1.0", 42, bool(edit)]
    print(
        "verified installed",
        backend,
        layout or "flat",
        "editable" if edit else "wheel",
        flush=True,
    )
    public = child(
        base,
        program,
        "-c",
        """import importlib.metadata as md, importlib.util as u,sys,json
from pathlib import Path
from urllib.parse import unquote,urlparse
spec=u.find_spec('example')
project=Path(sys.argv[1]).resolve()
source=project/sys.argv[2]
orig=Path(spec.origin).resolve()
url=json.loads(md.distribution('example').read_text('direct_url.json'))
print('source on path',any(Path(p).resolve()==source for p in sys.path),
    'resolved in project',orig.is_relative_to(project),
    'distribution matches', 'example' in md.packages_distributions().get('example', []),
    'install origin matches',Path(unquote(urlparse(url['url']).path)).resolve()==project)
""",
        str(project),
        layout or ".",
    )
    print("public evidence", public.strip(), flush=True)
    linked = base / "linked"
    git(project, "worktree", "add", "--detach", "-q", str(linked), "HEAD")
    for number, root in enumerate((project, linked, linked)):
        if number == 2:
            changed = linked / layout / "example/__init__.py"
            changed.write_text("answer=0\n")
            commit(linked, changed.relative_to(linked).as_posix())
        with contextlib.chdir(root):
            repo = Repository.current()
            snap = workspace.snapshot(repo)
            temp = base / f"copy-{number}"
            with workspace.export_verified(repo, temp, snap):
                result = run.run_suite(
                    (program, "-m", "pytest", "-q"),
                    temp,
                    timeout=20,
                    checkout=root,
                    roots=workspace.source_roots(snap),
                )
            print("copy", number, "exit", result.status, "gap", result.gap, flush=True)
            assert result.code == int(number == 2) and result.report and not result.gap
            reason = dict(result.report.roots).get(layout, "root")
            print("copy source evidence", reason, flush=True)
            if layout:
                assert reason in (("path", "editable") if edit else ("build",))
            else:
                assert not result.report.roots
            assert result.report.attempts[0].outcome == (
                "failed" if number == 2 else "passed"
            )


if __name__ == "__main__":
    failures = 0
    for requirement, backend, layout in BACKENDS:
        with tempfile.TemporaryDirectory() as work:
            try:
                install(Path(work).resolve(), requirement, backend, layout)
            except Exception as exc:
                print(
                    "failed", backend, layout or "flat", type(exc).__name__, flush=True
                )
                failures += 1
    raise SystemExit(int(bool(failures)))
