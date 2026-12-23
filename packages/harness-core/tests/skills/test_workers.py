"""Whole-tree publication under actual contention and process death."""

import hashlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from harness_core import skills

needs_copy = pytest.mark.skipif(
    sys.platform == "darwin",
    reason="Managed copies require Linux directory identity handles, unavailable on macOS.",
)


@contextmanager
def workers(count: int, args: list[str]) -> Generator[list[subprocess.Popen[str]]]:
    pool: list[subprocess.Popen[str]] = []
    try:
        for _ in range(count):
            pool.append(
                subprocess.Popen(
                    [sys.executable, *args],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            )
        yield pool
    finally:
        for child in pool:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.communicate(timeout=10)


def args_for(root: Path, copy: bool) -> list[str]:
    pin = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(pin)
    return [
        "skills",
        "check",
        "--repair",
        "--release-root",
        str(root),
        "--pin",
        hashlib.sha256(pin).hexdigest(),
        "--home",
        "example=" + str(root.parent / "home"),
        "--state-dir",
        str(root.parent / "state"),
        "--json",
        *(["--copy"] if copy else []),
    ]


@pytest.mark.parametrize("copy", [False, pytest.param(True, marks=needs_copy)])
def test_ten_repair_processes(release: Path, fs_type: str, copy: bool) -> None:
    with workers(10, ["-m", "harness_cli", *args_for(release, copy)]) as children:
        actions: list[str] = []
        for child in children:
            out, err = child.communicate(timeout=30)
            assert child.returncode == 0, err
            row = json.loads(out)["rows"][0]
            assert row["state"] == "ok"
            actions.append(row["action"])
    assert actions.count("none") == 9
    home = release.parent / "home"
    assert list(home.iterdir()) == [home / "example"]
    assert (home / "example").is_symlink() != copy
    assert (home / "example/references/note.md").read_bytes() == (
        release / "skills/example/references/note.md"
    ).read_bytes()


KILL = """
import os, signal, sys
from harness_core.skills import placing
from harness_cli import main
operation = placing.publish
after = sys.argv.pop(1) == "after"
def stop(*args, **kwargs):
    if after:
        operation(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)
placing.publish = stop
sys.exit(main())
"""


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("copy", [False, pytest.param(True, marks=needs_copy)])
def test_killed_after_stage_or_after_publish(
    release: Path, fs_type: str, when: str, copy: bool
) -> None:
    args = args_for(release, copy)
    home = release.parent / "home/example"
    if copy:
        with workers(1, ["-m", "harness_cli", *args]) as children:
            _, err = children[0].communicate(timeout=20)
            assert children[0].returncode == 0, err
        (home / "SKILL.md").write_text("prior")
        (home / "references/note.md").write_text("old")
    with workers(1, ["-c", KILL, when, *args]) as children:
        _, err = children[0].communicate(timeout=20)
        assert children[0].returncode == -signal.SIGKILL, err
    if when == "before":
        if copy:
            assert (home / "SKILL.md").read_text() == "prior"
            assert (home / "references/note.md").read_text() == "old"
        else:
            assert not home.is_symlink()
    else:
        for path in ("SKILL.md", "references/note.md"):
            assert (home / path).read_bytes() == (
                release / "skills/example" / path
            ).read_bytes()
    with workers(1, ["-m", "harness_cli", *args]) as children:
        out, err = children[0].communicate(timeout=20)
        assert children[0].returncode == 0, err + out
    assert list(home.parent.iterdir()) == [home]
    if copy:
        # What the killed one had prepared is kept as well: no later run can know that nobody saw it.
        prepared = (release / "skills/example/SKILL.md").read_text()
        kept = [
            path.read_text() for path in (release.parent / "state").rglob("SKILL.md")
        ]
        assert sorted(kept) == sorted(["prior", *([prepared] * (when == "before"))])
