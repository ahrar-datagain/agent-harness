"""Import decisions made by the selected interpreter, through a real terminal."""

import os
import sys
import venv
from pathlib import Path

import pytest

from .test_check_platform import terminal_command
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout
from .test_project_resolution import configure


def runtime(checkout: Repo, *, inside: bool = False) -> Path:
    env = (checkout.root if inside else checkout.home) / "runtime"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(env)
    (site,) = (env / "lib").glob("python*/site-packages")
    (site / "runner.pth").write_text(str(Path(pytest.__file__).parent.parent) + "\n")
    checkout.env["PATH"] = str(env / "bin") + os.pathsep + checkout.env["PATH"]
    if inside:
        checkout.add(".gitignore", "runtime/\n")
    return site


def checked(checkout: Repo, *args: str) -> str:
    rc, text = terminal_command(checkout, "check", "approve", *args)
    assert rc == 0 and b"Approved locally." in text
    _, output = checkout.call([sys.executable, "-m", "harness_cli", "check"])
    assert "1 of 1 passed." in output
    return text.decode()


@pytest.mark.parametrize("package", [True, False])
def test_qualified_logging_never_replaces_the_standard_library(
    checkout: Repo, package: bool
) -> None:
    (checkout.root / "src").mkdir()
    (checkout.root / "tests").mkdir()
    if package:
        checkout.add("src/__init__.py", "")
    checkout.add("src/logging.py", "LEVEL=3\n")
    checkout.add(
        "src/app.py", "from src.logging import LEVEL\ndef level(): return LEVEL\n"
    )
    checkout.add(
        "tests/test_app.py",
        "import logging\nfrom src.app import level\ndef test_level(): assert level()==3 and logging.getLogger()\n",
    )
    checkout.add("pyproject.toml", '[tool.pytest.ini_options]\ntestpaths=["tests"]\n')
    configure(checkout)
    checkout.env["PYTHONDONTWRITEBYTECODE"] = "1"
    checkout.call(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"])
    output = checked(checkout)
    assert "Imports from the copy: .\r\n" in output


def test_environment_inside_checkout_does_not_become_a_source(checkout: Repo) -> None:
    runtime(checkout, inside=True)
    (checkout.root / "src").mkdir()
    checkout.add("src/logging.py", "LEVEL=7\n")
    checkout.add(
        "test_one.py", "import logging\ndef test_normal():assert logging.getLogger()\n"
    )
    configure(checkout)
    text = checked(checkout)
    assert "Imports from the copy: .\r\n" in text


def test_noneditable_workspace_member_uses_the_committed_source(checkout: Repo) -> None:
    site = runtime(checkout)
    member = checkout.root / "packages/unit"
    (member / "src/sample_unit").mkdir(parents=True)
    checkout.add("pyproject.toml", '[project]\nname="sample-workspace"\nversion="1"\n')
    checkout.add(
        "packages/unit/pyproject.toml",
        '[build-system]\nrequires=["uv_build>=0.13.7,<0.14"]\nbuild-backend="uv_build"\n'
        '[project]\nname="sample-unit"\nversion="1"\n',
    )
    module = "packages/unit/src/sample_unit/__init__.py"
    checkout.add(module, "answer = 42\n")
    checkout.add(
        "test_demo.py",
        "import sample_unit\ndef test_member(): assert sample_unit.answer == 42\n",
    )
    configure(checkout)
    checkout.call(
        [
            "uv",
            "--offline",
            "--no-config",
            "pip",
            "install",
            "--python",
            str(checkout.home / "runtime/bin/python"),
            str(member),
        ]
    )
    assert (site / "sample_unit/__init__.py").is_file()
    screen = checked(checkout)
    checkout.add(module, "answer = 0\n")
    checkout.commit()
    # Plain Python still sees the installed wheel.
    checkout.call(
        ["python", "-c", "import sample_unit; assert sample_unit.answer == 42"]
    )
    rc, output = checkout.call([sys.executable, "-m", "harness_cli", "check"], ok=None)
    assert rc == 1 and "1 of 1 failed." in output, output
    assert "packages/unit/src" in screen


def test_stray_initializer_does_not_cancel_editable_evidence(checkout: Repo) -> None:
    site = runtime(checkout)
    (checkout.root / "src").mkdir()
    checkout.add("src/__init__.py", "")
    checkout.add("src/logging.py", "LEVEL=3\n")
    checkout.add("src/library_one.py", "VALUE=3\n")
    checkout.add(
        "test_one.py",
        "import logging,library_one\ndef test_normal():assert library_one.VALUE==3 and logging.getLogger()\n",
    )
    (site / "editable.pth").write_text(str(checkout.root / "src") + "\n")
    configure(checkout)
    output = checked(checkout)
    assert "src (this environment imports from src)" in output


def test_unowned_installed_name_is_a_visible_pinned_choice(checkout: Repo) -> None:
    (checkout.root / "src").mkdir()
    checkout.add("src/packaging.py", "VALUE=1\n")
    checkout.add(
        "test_one.py",
        "from packaging.version import Version\ndef test_external():assert Version('2')>Version('1')\n",
    )
    configure(checkout)
    text = checked(checkout)
    assert (
        "packaging" in text and "--source src" in text and "installed package" in text
    )
    checkout.add("src/pluggy.py", "VALUE=2\n")
    checkout.commit()
    _, output = checkout.call([sys.executable, "-m", "harness_cli", "check"], ok=3)
    assert "The suite changed." in output and "1 of 1 passed." not in output


def test_installed_project_outside_candidates_needs_its_source(checkout: Repo) -> None:
    site = runtime(checkout)
    (site / "local_sample.py").write_text("value=42\n")
    dist = site / "local_sample-1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: local-sample\nVersion: 1\n"
    )
    (dist / "RECORD").write_text("local_sample.py,,\n")
    (dist / "top_level.txt").write_text("local_sample\n")
    checkout.add("pyproject.toml", '[project]\nname="local_sample"\nversion="1"\n')
    (checkout.root / "code_here").mkdir()
    checkout.add("code_here/local_sample.py", "value=0\n")
    checkout.add(
        "test_one.py",
        "import local_sample\ndef test_real():assert local_sample.value==42\n",
    )
    configure(checkout)
    checkout.env["PYTHONDONTWRITEBYTECODE"] = "1"
    checkout.call(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"])
    rc, text = terminal_command(checkout, "check", "approve")
    assert rc == 2 and b"installed build" in text and b"--source DIR" in text
    rc, text = terminal_command(checkout, "check", "approve", "--source", "code_here")
    assert rc == 0 and b"code_here" in text
    _, output = checkout.call([sys.executable, "-m", "harness_cli", "check"], ok=1)
    assert "1 of 1 failed." in output


def test_child_diagnostics_precede_a_distinct_no_report_sentence(
    checkout: Repo,
) -> None:
    checkout.add("test_one.py", "def test_ok(): pass\n")
    configure(checkout)
    checked(checkout)
    checkout.add("pytest.ini", "[pytest]\naddopts=-s\n")
    checkout.add(
        "conftest.py",
        "import sys,os\nprint('fixture-diagnostic',file=sys.stderr,flush=True)\nos._exit(7)\n",
    )
    checkout.commit()
    sentence = "Pytest stopped before reporting any tests."
    code, approval = terminal_command(checkout, "check", "approve")
    assert code == 2
    assert b"fixture-diagnostic" in approval and sentence.encode() in approval
    assert approval.index(b"fixture-diagnostic") < approval.index(sentence.encode())
    checkout.env["AI_AGENT"] = "fixture"
    _, result = checkout.call([sys.executable, "-m", "harness_cli", "check"], ok=7)
    assert "fixture-diagnostic" in result and sentence in result
    _, dated = checkout.call([sys.executable, "-m", "harness_cli", "status"])
    assert sentence in dated and "fixture-diagnostic" not in dated
