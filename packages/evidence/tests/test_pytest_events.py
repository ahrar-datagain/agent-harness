"""Live runner observations compared with the facts a caller gets from exit alone."""

import os
import sys
from pathlib import Path
from typing import Any

import pytest


def test_unreadable_wrapped_hook_cycle_is_refused(tmp_path: Path) -> None:
    from harness_evidence.run import run_suite

    (tmp_path / "conftest.py").write_text(
        "def pytest_pyfunc_call(pyfuncitem): pass\n"
        "def pytest_collection_finish(session):\n"
        "    pytest_pyfunc_call.__wrapped__ = pytest_pyfunc_call\n"
    )
    (tmp_path / "test_demo.py").write_text("def test_example(): pass\n")
    result = run_suite((sys.executable, "-m", "pytest", "-q"), tmp_path, timeout=20)
    assert result.gap == "check_plugin" and result.report is None


def events(tmp_path: Path, body: str, *options: str, collect: bool = False) -> Any:
    (tmp_path / "test_example.py").write_text("import pytest\n" + body)
    argv = (
        os.environ.get("HARNESS_TEST_INTERPRETER", sys.executable),
        "-m",
        "pytest",
        "-q",
        *options,
    )
    from harness_evidence.run import run_suite

    observed = run_suite(argv, tmp_path, timeout=20, collect=collect)
    assert observed.report is not None, observed.gap
    assert observed.report.exit == observed.code
    return observed.report


BOTH = "def test_one(): pass\ndef test_two(): assert False\n"


def test_prefilter_collection_and_selection(tmp_path: Path) -> None:
    r = events(tmp_path, BOTH, "-k", "one")
    assert len(r.discovered) == 2 and len(r.deselected) == 1 and len(r.selected) == 1
    assert r.exit == 0 and len(r.attempts) == 1


def test_separate_collection(tmp_path: Path) -> None:
    r = events(tmp_path, BOTH, collect=True)
    assert len(r.selected) == 2 and not r.attempts and r.exit == 0


@pytest.mark.parametrize(
    ("body", "outcome", "called"),
    [
        ("def test_one(): pass", "passed", True),
        ("def test_one(): assert False", "failed", True),
        ("@pytest.mark.skip\ndef test_one(): pass", "skipped", False),
        ("@pytest.mark.xfail\ndef test_one(): assert False", "xfail", True),
        ("@pytest.mark.xfail(run=False)\ndef test_one(): pass", "skipped", False),
        ("@pytest.mark.xfail(strict=False)\ndef test_one(): pass", "xpass", True),
        ("@pytest.mark.xfail(strict=True)\ndef test_one(): pass", "xpass", True),
        (
            "@pytest.fixture\ndef a(): raise RuntimeError\ndef test_one(a): pass",
            "error",
            False,
        ),
        (
            "@pytest.fixture\ndef a():\n    yield\n    raise RuntimeError\ndef test_one(a): pass",
            "error",
            True,
        ),
    ],
    ids=[
        "pass",
        "fail",
        "skip",
        "xfail",
        "no-call",
        "xpass",
        "strict",
        "setup",
        "teardown",
    ],
)
def test_real_phase_events(
    tmp_path: Path, body: str, outcome: str, called: bool
) -> None:
    r = events(tmp_path, body)
    (attempt,) = r.attempts
    assert attempt.outcome == outcome and attempt.called == called


def test_collection_failure(tmp_path: Path) -> None:
    r = events(tmp_path, "def invalid(")
    assert r.errors and r.exit != 0


@pytest.mark.parametrize("forced", [False, True])
def test_editable_import_observed_in_real_environment(
    tmp_path: Path, forced: bool
) -> None:
    import venv

    from pytest import MonkeyPatch

    from harness_core.leak.repository import Repository, git
    from harness_evidence.run import run_suite
    from harness_evidence.workspace import export_verified, snapshot, source_roots

    working = tmp_path / "source"
    working.mkdir()
    with MonkeyPatch.context() as change:
        change.chdir(working)
        change.setenv("GIT_CONFIG_NOSYSTEM", "1")
        change.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
        git(working, "init", "-q")
        repo = Repository.current()
        (working / "src").mkdir()
        module = working / "src" / "example.py"
        module.write_text("answer=41\n")
        force = (
            f"import sys\nsys.path.insert(0,{str(working / 'src')!r})\n"
            if forced
            else ""
        )
        (working / "test_case.py").write_text(
            force
            + "import example\ndef test_source(): assert example.answer in (41,42)\n"
        )
        repo.run("add", "--", "src", "test_case.py")
        repo.run(
            "-c",
            "user.name=Example",
            "-c",
            "user.email=example@example.com",
            "commit",
            "-qm",
            "fixture",
        )
        env = tmp_path / "runtime"
        selected = os.environ.get("HARNESS_TEST_INTERPRETER")
        if selected:
            from .observer_matrix import child

            child(tmp_path, selected, "-m", "venv", "--without-pip", str(env))
            (packages,) = (Path(selected).parents[1] / "lib").glob(
                "python*/site-packages"
            )
        else:
            venv.EnvBuilder(with_pip=False, symlinks=True).create(env)
            packages = Path(pytest.__file__).parent.parent
        (site,) = (env / "lib").glob("python*/site-packages")
        (site / "editable.pth").write_text(
            str(working / "src") + "\n" + str(packages) + "\n"
        )
        module.write_text("answer=42\n")
        dest = tmp_path / "export"
        with export_verified(repo, dest, snapshot(repo)):
            r = run_suite(
                (str(env / "bin/python"), "-m", "pytest", "-q"),
                dest,
                timeout=20,
                checkout=working,
                roots=source_roots(snapshot(repo)),
            )
        assert r.code == 0 and r.report is not None
        if forced:
            assert r.gap == "check_working_import"
        else:
            assert r.gap is None and r.report.copied >= 2


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "duplicate",
        "nonce",
        "bad_exit",
        "missing_phase",
        "bad_hash",
        "lost_selection",
    ],
)
def test_corrupt_frames_never_read_as_a_complete_run(defect: str) -> None:
    import hashlib
    import io
    import json

    from harness_evidence.pytest_events import read

    data: list[list[object]] = [
        ["begin", "example", "9.2.0", "3.15", "1" * 64, [], False],
        ["case", "a", False],
        ["in", "a", "python"],
        ["ready", []],
        ["phase", "a", "setup", "passed"],
        ["phase", "a", "call", "passed"],
        ["phase", "a", "teardown", "passed"],
        ["origins", 1, 0, "e" * 64, None, False, [], [], False, False],
    ]

    def message(broken: bool) -> bytes:
        records = data.copy()
        if broken and defect == "missing_phase":
            del records[5]
        if broken and defect == "lost_selection":
            del records[2]
        prefix = b"".join(json.dumps(s).encode() + b"\n" for s in records)
        digest = hashlib.sha256(prefix).hexdigest()
        if broken and defect == "bad_hash":
            digest = "invalid"
        last = (
            json.dumps(
                [
                    "end",
                    len(records),
                    digest,
                    "0" if broken and defect == "bad_exit" else 0,
                ]
            ).encode()
            + b"\n"
        )
        return prefix + (
            last * 2
            if broken and defect == "duplicate"
            else b""
            if broken and defect == "missing"
            else last
        )

    assert read(io.BytesIO(message(False)), "example").exit == 0
    with pytest.raises(ValueError):
        read(io.BytesIO(message(True)), "changed" if defect == "nonce" else "example")


@pytest.mark.parametrize(
    ("filename", "body"),
    [
        ("pytest.ini", "[pytest]\npython_files = test_*.py *_test.py\n"),
        ("tox.ini", "[pytest]\npython_files = test_*.py *_test.py\n"),
        ("setup.cfg", "[tool:pytest]\npython_files = test_*.py *_test.py\n"),
        (
            "pyproject.toml",
            '[tool.pytest.ini_options]\npython_files = ["test_*.py", "*_test.py"]\n',
        ),
    ],
)
def test_explicit_setting_equal_to_default_is_still_a_choice(
    tmp_path: Path, filename: str, body: str
) -> None:
    (tmp_path / filename).write_text(body)
    r = events(tmp_path, BOTH, collect=True)
    assert r.settings == ("python_files=['test_*.py', '*_test.py']",)


def test_presentation_flags_do_not_change_selected_settings(tmp_path: Path) -> None:
    r = events(tmp_path, BOTH, "-rA", collect=True)
    assert r.settings == ()
    changed = events(tmp_path, BOTH, "--import-mode=prepend", collect=True)
    assert changed.settings and changed.controls != r.controls


def test_declared_but_unregistered_option_is_visible_and_pinned(tmp_path: Path) -> None:
    config = tmp_path / "pyproject.toml"
    config.write_text("[tool.pytest.ini_options]\nreruns = 2\n")
    first = events(tmp_path, BOTH, collect=True)
    assert "reruns (declared but not in effect)" in first.settings
    assert not first.retry
    config.write_text("[tool.pytest.ini_options]\nreruns = 3\n")
    second = events(tmp_path, BOTH, collect=True)
    assert first.controls != second.controls
    (tmp_path / "conftest.py").write_text(
        "def pytest_addoption(parser):parser.addini('reruns','retry setting')\n"
    )
    active = events(tmp_path, BOTH, collect=True)
    assert active.controls != second.controls and active.retry
    assert "reruns=3" in active.settings


def test_newer_pytest_settings_on_an_earlier_runner(tmp_path: Path) -> None:
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nstrict_xfail=true\nstrict_parametrization_ids=true\nstrict=true\n"
    )
    result = events(tmp_path, BOTH, collect=True)
    if result.version.startswith("8.3."):
        assert all(
            f"{name} (declared but not in effect)" in result.settings
            for name in ("strict_xfail", "strict_parametrization_ids", "strict")
        )
    else:
        assert "strict_xfail=True" in result.settings
