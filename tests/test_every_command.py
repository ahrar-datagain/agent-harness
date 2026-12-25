"""Each command of `harness` works once from beginning to end, in an invented repository and an empty home.

Whoever adds a command writes one line for it here. A new test file is hardly ever needed for one."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
from tests import limits

import harness_cli

HELP: Final = "usage"
# What is typed one after the other, how it ends, and words that have to stand in the answer.
_Step = tuple[str, int, str]
STEPS: Final[dict[str, list[_Step]]] = {
    "brief": [("", 0, "Harness brief (shop)")],
    "radar": [
        ("", 0, "Workspace:"),
        ("claim src/shop.py", 0, "Claimed 1 path(s)"),
        ("who src/shop.py", 0, "src/shop.py"),
        ("threads", 0, "No T3 here."),
    ],
    "work": [
        ("start shelf --offline --files src/shop.py", 0, "shelf"),
        ("status", 0, "shelf"),
        ("sync", 3, "OFFLINE"),
    ],
    # The change has no test, and nobody asks for one.
    "verify": [("src/shop.py", 0, "verify: OK")],
    "land": [("check src/shop.py", 0, "land-check: OK")],
    "lock": [
        ("acquire deploy", 0, "Acquired lock 'deploy'"),
        ("status", 0, "deploy"),
        ("release deploy --force", 0, "deploy"),
        ("status", 0, "none active"),
    ],
    "migration": [("status", 0, "no folder of migrations here")],
    "doctor": [("", 3, "checkout")],
    "candidate": [("status", 0, "No units accepted.")],
    "desk": [("", 3, "The desk belongs to threads of T3")],
    "handed": [("", 3, "The desk belongs to threads of T3")],
    "ui": [
        ("status", 0, "none recorded yet"),
        ("routes src/shop.py", 0, "0 affected route(s)"),
    ],
    "consult": [("src/shop.py", 1, "consult_unknown_author")],
    "roster": [("", 1, "settings_missing")],
    "run": [("--limit 20s -- true", 70, "room_not_set")],
    "machines": [("", 0, "[room]")],
    "disk": [("", 0, "GB are free")],
    "move": [("", 0, "names no other machine")],
    "copies": [
        ("status", 1, "There is no copy"),
        ("write", 0, "Everything is in it."),
        ("status", 0, ""),
    ],
    "reach": [("HEAD~1..HEAD", 0, "")],
    "routes": [("", 0, "/prices")],
    "stats": [("", 0, "Harness Scoreboard (shop")],
    "eval": [("list", 1, "evals_cases_not_found")],
    "vault": [("list", 0, "The vault is empty.")],
    "creds": [("list", 0, '"credentials": []')],
    "leak": [("scan --tree", 0, ""), ("status", 3, "Protection is not active")],
    "scale": [("show", 3, "No agent home.")],
    "skills": [("validate", 1, "skill_checkout_missing")],
    "gc": [("", 0, "Harness GC (shop)")],
    "sensors": [
        ("src/shop.py", 0, "sensors: OK"),
        ("src/swallows.py", 3, "arch.silent_except"),
    ],
    "t3-sync": [("--check", 0, "T3")],
    "onboard": [("--help", 0, HELP)],
    "rules": [("status", 1, "No harness checkout found")],
    "history": [("status", 1, "history_zone_unset")],
    "commits": [("status", 1, "No machine is the place")],
    "memory": [("find price", 0, "No note matched."), ("status", 0, "project notes")],
    "verify-changed": [("src/shop.py", 0, "verify: OK")],
    "land-check": [("src/shop.py", 0, "land-check: OK")],
    "task": [("add shelf", 0, "Added task"), ("list", 0, "shelf")],
    "team": [("status", 3, "team_no_session")],
    "tk": [("projects", 3, "tickets_unconfigured")],
    "board": [("--zone UTC append nothing", 1, "board_empty")],
    "status": [("", 0, "no check setup yet")],
    "check": [("--help", 0, HELP)],
    "project": [("propose", 3, "No approval saved.")],
    "release": [("--help", 0, HELP)],
    "decision": [("--help", 0, HELP)],
    "records": [("status", 3, "no_session")],
    "ux": [("inventory", 3, '"stage": "inventory"')],
    "hooks": [("status", 3, "No approved workspace hooks found.")],
    "guard": [("status", 0, "Not set up")],
    "compact": [("status", 3, "Claude Code")],
    "neighbours": [("", 0, "")],
    "handed-there": [("", 0, '"code": "handed_failed"')],
}


@pytest.fixture
def shop(
    tmp_path: Path,
    isolated_agent_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    root, home = tmp_path / "shop", tmp_path / "home"
    (root / "src").mkdir(parents=True)
    home.mkdir()
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(tmp_path / "no-program"))
    (home / ".gitconfig").write_text(
        "[user]\nname = Writer\nemail = writer@example.org\n[init]\ndefaultBranch = main\n"
    )

    def git(*words: str) -> None:
        subprocess.run(["git", *words], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    (root / "pyproject.toml").write_text('[project]\nname = "shop"\nversion = "1"\n')
    (root / "src/shop.py").write_text("def price() -> int:\n    return 1\n")
    (root / "src/swallows.py").write_text(
        "try:\n    import shop\nexcept Exception:\n    pass\n"
    )
    git("add", "--", "pyproject.toml", "src")
    git("commit", "-qm", "at first")
    (root / "src/app.py").write_text(
        "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n"
        '@app.get("/prices")\ndef prices() -> list[int]:\n    return [1]\n'
    )
    git("add", "--", "src/app.py")
    git("commit", "-qm", "the prices")
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("command", STEPS)
def test_it_works_from_beginning_to_end(
    shop: Path,
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    for words, code, says in STEPS[command]:
        with open(os.devnull) as nothing:
            monkeypatch.setattr(sys, "stdin", nothing)
            ended = harness_cli.main([command, *words.split()])
        out, err = capfd.readouterr()
        assert (ended, "Traceback" in err) == (code, False), (words, out, err)
        assert says.lower() in (out + err).lower(), (words, out, err)


def test_no_command_is_left_out(capsys: pytest.CaptureFixture[str]) -> None:
    """Asked for a command that is not there, it names those that people type."""
    assert harness_cli.main(["no-such-command"]) == 2
    named = capsys.readouterr().err.split("{")[1].split("}")[0].split(",")
    assert harness_cli.main(["--help"]) == 0
    older = capsys.readouterr().out.rsplit("{", 1)[1].split("}")[0].split(",")
    assert {*STEPS} == {*named, *older, "neighbours", "handed-there"}


def test_it_starts_as_a_program_of_its_own(shop: Path) -> None:
    """The others run in this process, which has long loaded what a new one still has to find."""
    ran = subprocess.run(
        [sys.executable, "-m", "harness_cli", "lock", "status", "--json"],
        cwd=shop, env={**os.environ, "PYTHONWARNINGS": "error"}, capture_output=True, text=True,
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout) is not None and not ran.stderr


def test_the_101st_test_file_is_refused_and_one_that_is_too_long(
    tmp_path: Path,
) -> None:
    """Also a helper, and one that lies elsewhere. This repository itself keeps to it."""
    for path in ("tests/helper.py", "web/shelf.test.mjs", "src/test_shelf.py"):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text("x\n" * limits.MOST_LINES)
    (tmp_path / "src/shelf.py").write_text("x\n" * 5000)
    for number in range(limits.MOST_FILES - 3):
        (tmp_path / f"tests/test_{number}.py").touch()
    assert not limits.wrong(tmp_path)
    (tmp_path / "tests/helper.py").write_text("x\n" * (limits.MOST_LINES + 1))
    (tmp_path / "tests/one_more.py").touch()
    many, long = limits.wrong(tmp_path)
    assert many.startswith("101 test files") and "Write the case into a file" in many
    assert long.startswith("tests/helper.py has 1001 lines")
    here = Path(limits.__file__).parents[1]
    assert not limits.wrong(here)
    ci = (here / ".github/workflows/ci.yml").read_text()
    assert f"timeout -k 10 {limits.MOST_MINUTES}m uv run --no-sync pytest\n" in ci
