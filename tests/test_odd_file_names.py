"""Somebody else can choose the name of a file. It may neither become a command nor stop everybody who works beside it."""

import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

import harness_cli
from harness_core import files

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

NOT_UTF8 = os.fsdecode(b"b\xff\xfe.py")


def git(at: Path, *args: str) -> str:
    ran = subprocess.run(
        ["git", "-C", str(at), *args], capture_output=True, text=True, timeout=30
    )
    assert not ran.returncode, ran.stderr
    return ran.stdout


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", "/nonexistent/x")
    repo = tmp_path / "shop"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py")
    who = ("-c", "user.name=a", "-c", "user.email=a@example.org")
    git(repo, *who, "commit", "-qm", "one")
    monkeypatch.chdir(repo)
    return repo


def test_the_command_to_stage_does_only_that(
    shop: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [
        "s$(touch ran).py",
        "two words.py",
        "x;touch ran;.py",
        "it's.py",
        "l\nm.py",
    ]
    for name in names:
        (shop / name).write_text("x = 1\n")
    harness_cli.main(["land-check", "--", *names])
    _, said, command = capsys.readouterr().out.partition("Safe path-scoped stage: ")
    assert said
    subprocess.run(["sh", "-c", command], cwd=shop, check=True, timeout=30)
    assert not (shop / "ran").exists()
    staged = git(shop, "diff", "--cached", "--name-only", "-z")
    assert sorted(staged.split("\0")[:-1]) == sorted(names)


@pytest.mark.parametrize(
    "command",
    [
        ["radar"],
        ["radar", "--json"],
        ["radar", "who", "a.py", NOT_UTF8],
        ["brief"],
        ["land-check", "a.py"],
        ["land-check", NOT_UTF8],
        ["verify", NOT_UTF8],
        ["doctor", "--workspace", "."],
        ["gc"],
    ],
    ids=lambda command: " ".join(command).replace(NOT_UTF8, "odd"),
)
def test_a_name_that_is_not_utf_8_stops_nobody(
    shop: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
) -> None:
    (shop / NOT_UTF8).write_text("y = 1\n")
    monkeypatch.setenv("T3CODE_THREAD_ID", "one-thread")
    assert harness_cli.main(["radar", "claim", "--", NOT_UTF8]) == 0
    # Everybody who comes after that.
    monkeypatch.setenv("T3CODE_THREAD_ID", "another-thread")
    capsys.readouterr()
    harness_cli.main(command)
    seen = capsys.readouterr()
    assert seen.out and "internal_error" not in seen.out + seen.err


def test_such_a_claim_can_be_taken_back(
    shop: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (shop / NOT_UTF8).write_text("y = 1\n")
    monkeypatch.setenv("T3CODE_THREAD_ID", "one-thread")
    harness_cli.main(["radar", "claim", "--", NOT_UTF8])
    harness_cli.main(["radar", "release", "--", NOT_UTF8])
    assert "Released 1 claim(s)" in capsys.readouterr().out


def test_a_text_that_is_damaged_stays_an_error_of_the_store(tmp_path: Path) -> None:
    with closing(files.open_sqlite(tmp_path / "store", write=True)) as db:
        half = db.execute("SELECT value FROM json_each(?)", (r'["b\udcff"]',))
        assert half.fetchone() == ("b\udcff",)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("SELECT CAST(x'ff' AS TEXT)").fetchone()
