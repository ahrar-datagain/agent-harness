"""Live runner observations compared with the facts a caller gets from exit alone."""

import sys
from pathlib import Path
from typing import Any

import pytest


def events(tmp_path: Path, body: str, *options: str, collect: bool = False) -> Any:
    (tmp_path / "test_example.py").write_text("import pytest\n" + body)
    argv = (sys.executable, "-m", "pytest", "-q", *options)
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
    from harness_evidence.workspace import export_verified, snapshot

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
        venv.EnvBuilder(with_pip=False, symlinks=True).create(env)
        (site,) = (env / "lib").glob("python*/site-packages")
        (site / "editable.pth").write_text(
            str(working / "src")
            + "\n"
            + str(Path(pytest.__file__).parent.parent)
            + "\n"
        )
        module.write_text("answer=42\n")
        dest = tmp_path / "export"
        with export_verified(repo, dest, snapshot(repo)):
            r = run_suite(
                (str(env / "bin/python"), "-m", "pytest", "-q"),
                dest,
                timeout=20,
                checkout=working,
                roots=("src",),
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
        ["begin", "example", "9.2.0", "1" * 64, [], [], False, False],
        ["case", "a", False],
        ["in", "a"],
        ["ready"],
        ["phase", "a", "setup", "passed"],
        ["phase", "a", "call", "passed"],
        ["phase", "a", "teardown", "passed"],
        ["origins", 1, 0, "e" * 64],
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
