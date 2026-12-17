"""End-to-end checks for the UX commands using anonymous observations."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import harness_cli

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "skills/workflow-ux/references/example/plan.json"
)


def pin(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path: Path, value: object) -> str:
    path.write_text(json.dumps(value))
    return pin(path)


def receipt(folder: Path, value: bytes) -> str:
    key = hashlib.sha256(value).hexdigest()
    (folder / key).write_bytes(value)
    return key


def run(plan: dict[str, Any], digest: str, folder: Path, base: bool) -> dict[str, Any]:
    case = plan["cases"][0]
    return {
        "schema": "harness-ux-run/1",
        "revision": ("1" if base else "2") * 40,
        "plan": digest,
        "writer": "a" * 64,
        "venue": "private-qa",
        "runtime": "matched-browser",
        "cases": [
            {
                **{
                    k: case[k]
                    for k in (
                        "id",
                        "role",
                        "scope",
                        "fixture",
                        "width",
                        "height",
                        "mode",
                        "items",
                    )
                },
                "operator": "b" * 64,
                "evidence": receipt(folder, b"baseline" if base else b"candidate"),
                "elapsed_ms": 1000,
                "waiting_ms": 250,
                "clicks": 6 if base else 4,
                "keystrokes": 2,
                "repeated_entries": 0,
                "backtracks": 0,
                "mistakes": 0,
                "assists": 0,
                "belief": "done",
                "visible": case["expected"],
                "persisted": case["expected"],
                "groups": 1,
                "ambiguous": 0,
                "unnamed": 0,
                "passed": [
                    "before",
                    "action",
                    "visible",
                    "reload",
                    "persisted",
                    "denied",
                    *case["checks"],
                ],
                "failed": [],
            }
        ],
    }


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "proof"
    folder.mkdir()
    plan = json.loads(EXAMPLE.read_text())
    plan_pin = write(tmp_path / "plan", plan)
    base_pin = write(tmp_path / "before", run(plan, plan_pin, folder, True))
    candidate_pin = write(tmp_path / "after", run(plan, plan_pin, folder, False))
    write(
        tmp_path / "review",
        {
            "schema": "harness-ux-review/1",
            "revision": "2" * 40,
            "plan": plan_pin,
            "baseline": base_pin,
            "run": candidate_pin,
            "reviewer": "c" * 64,
            "cases": [
                {
                    "id": "mixed",
                    "evidence": receipt(folder, b"judgment"),
                    "goal_only": True,
                    "hierarchy": "pass",
                    "language": "pass",
                    "consistency": "pass",
                    "accessibility": "pass",
                    "recovery": "pass",
                    "understanding": "pass",
                }
            ],
        },
    )
    return tmp_path


def command(action: str) -> list[str]:
    r = ["ux", action, "--plan", "plan"]
    if action in ("baseline", "walk", "compare", "review", "verify"):
        r += ["--run", "before" if action == "baseline" else "after"]
    if action in ("compare", "review", "verify"):
        r += ["--baseline", "before"]
    if action in ("review", "verify"):
        r += ["--review", "review"]
    if action == "verify":
        r += ["--revision", "2" * 40, "--evidence-dir", "proof"]
        for flag, filename in (
            ("plan", "plan"),
            ("run", "after"),
            ("baseline", "before"),
            ("review", "review"),
        ):
            r += ["--" + flag + "-sha256", pin(Path(filename))]
    return r


def test_chain(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for stage in ("plan", "inspect", "baseline", "walk", "compare", "review", "verify"):
        assert harness_cli.main(command(stage)) == 0
        data = json.loads(capsys.readouterr().out)
        if stage == "compare":
            assert data["cases"][0]["delta"]["clicks"] == -2
            assert data["cases"][0]["active_ms"] == 750
        if stage == "verify":
            assert data["status"] == "pass"
        assert "own-queue" not in str(data)


@pytest.mark.parametrize(
    ("field", "value", "why"),
    [
        ("ambiguous", 4, "ambiguous_actions"),
        ("unnamed", 1, "unnamed_actions"),
        ("groups", 0, "missing_choice"),
        ("waiting_ms", 2000, "invalid"),
        ("clicks", True, "invalid"),
        ("clicks", 7, "budget"),
        ("role", "manager", "context"),
        ("scope", "all-sites", "context"),
        ("mode", "human", "context"),
        ("width", 390, "context"),
        ("persisted", {"completed": 9, "held": 5}, "false_completion"),
        ("passed", [], "incomplete"),
        ("failed", ["keyboard"], "invalid"),
        ("belief", "abandoned", "abandoned"),
    ],
)
def test_bad_candidate(
    project: Path, capsys: pytest.CaptureFixture[str], field: str, value: Any, why: str
) -> None:
    after = project / "after"
    j = json.loads(after.read_text())
    j["cases"][0][field] = value
    write(after, j)
    assert harness_cli.main(command("compare")) != 0
    assert why in capsys.readouterr().out


def test_pins_and_files(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = command("verify")
    path = project / "after"
    path.write_text(path.read_text() + " ")
    assert harness_cli.main(args) != 0
    assert "pin" in capsys.readouterr().out
    path.write_text(path.read_text().rstrip())
    evidence = next((project / "proof").iterdir())
    evidence.write_bytes(b"private sentence")
    assert harness_cli.main(args) != 0
    assert "private sentence" not in str(capsys.readouterr())
