"""End-to-end checks for the UX commands using anonymous observations."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import harness_cli

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "skills/walkthrough/references/example/plan.json"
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
                "navigations": 1,
                "popups": 0,
                "dialogs": 1,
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


def test_private_brief_hides_the_solution(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness_cli.main(command("inspect") + ["--brief"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"task", "before", "participants"}
    assert not any(
        token in str(data)
        for token in (
            "eligible",
            "candidate",
            "completed",
            "increase",
            "reviewer notes",
        )
    )


@pytest.mark.parametrize(
    "defect",
    [
        "author",
        "operator",
        "unseen",
        "reused",
        "missing",
        "stale",
        "revealed",
        "fixture",
        "symlink",
        "duplicate",
        "baseline",
        "steps",
        "false-success",
        "evidence",
    ],
)
def test_verify_requires_provenance(
    project: Path, capsys: pytest.CaptureFixture[str], defect: str
) -> None:
    review = json.loads(Path("review").read_bytes())
    report = json.loads(Path("after").read_bytes())
    item = report["cases"][0]
    rating = review["cases"][0]
    if defect == "author":
        review["reviewer"] = report["writer"]
    if defect == "operator":
        review["reviewer"] = item["operator"]
    if defect == "unseen":
        rating["hierarchy"] = "unseen"
    if defect == "reused":
        rating["evidence"] = item["evidence"]
    if defect == "missing":
        review["cases"] = []
    if defect == "stale":
        review["revision"] = "5" * 40
    if defect == "revealed":
        rating["goal_only"] = False
    if defect == "fixture":
        report["venue"] = "fixture"
    if defect == "duplicate":
        report["cases"].append(item)
    if defect == "steps":
        item["passed"].reverse()
    if defect == "baseline":
        review["baseline"] = None
    if defect == "false-success":
        item["passed"].remove("members")
        item["failed"].append("members")
    if defect == "evidence":
        (project / "proof" / rating["evidence"]).unlink()
    if defect == "symlink":
        target = project / "proof" / rating["evidence"]
        backup = target.rename(project / "elsewhere")
        target.symlink_to(backup)
    review["run"] = write(Path("after"), report)
    write(Path("review"), review)
    assert harness_cli.main(command("verify")) in (2, 3)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] != "pass"
    if defect == "false-success":
        assert result["false_completions"] == 1 and "delta" not in result["cases"][0]


def test_bad_baseline_can_be_recorded_but_not_turned_into_savings(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = json.loads(Path("before").read_bytes())
    baseline["cases"][0]["belief"] = "abandoned"
    write(Path("before"), baseline)
    assert harness_cli.main(command("baseline")) == 0
    assert json.loads(capsys.readouterr().out)["abandoned"] == 1
    assert harness_cli.main(command("compare")) == 3
    r = json.loads(capsys.readouterr().out)["cases"][0]
    assert "delta" not in r and "unmeasured_clicks" in r["issues"]


def test_pattern_inventory_is_advisory_and_private(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = project / "source"
    root.mkdir()
    (root / "Panel.tsx").write_text("<Old/><New /> <Old/><dialog>")
    (root / "linked.tsx").symlink_to(root / "Panel.tsx")
    (root / "node_modules").mkdir()
    (root / "node_modules/w.tsx").write_text("<Old />")
    write(
        project / "patterns",
        {
            "schema": "harness-ux-patterns/1",
            "patterns": [
                {"component": "New", "status": "approved", "direction": "Reuse"},
                {
                    "component": "Old",
                    "status": "legacy",
                    "direction": "Migrate when touched",
                },
            ],
        },
    )
    args = ["ux", "inventory", "--root", "source", "--patterns", "patterns"]
    assert harness_cli.main(args) == 0
    default = capsys.readouterr().out
    assert "Panel" not in default and "Migrate" not in default
    assert json.loads(default)["pattern_files"] == [1, 1]
    assert harness_cli.main(args + ["--paths"]) == 0
    private = json.loads(capsys.readouterr().out)
    assert private["files"][0]["file"] == "Panel.tsx" and private["skipped_links"] == 1
    assert private["directions"][1]["status"] == "legacy"
    (root / "bad.html").write_bytes(b"\xff")
    assert harness_cli.main(args) == 3


@pytest.mark.parametrize("size", [1, 1000])
def test_one_batch_with_skew_and_no_per_item_reader(
    project: Path, capsys: pytest.CaptureFixture[str], size: int
) -> None:
    plan = json.loads(Path("plan").read_bytes())
    start = plan["cases"][0]
    plan["cases"] = [
        {
            **start,
            "id": str(i),
            "items": 1000 if i == 0 else 1,
            "expected": {"completed": 1000 if i == 0 else 1, "held": 0},
        }
        for i in range(size)
    ]
    plan_hash = write(Path("plan"), plan)
    report = json.loads(Path("after").read_bytes())
    report["plan"] = plan_hash
    one = report["cases"][0]
    report["cases"] = [
        {
            **one,
            "id": case["id"],
            "items": case["items"],
            "visible": case["expected"],
            "persisted": case["expected"],
            "evidence": hashlib.sha256(case["id"].encode()).hexdigest(),
        }
        for case in reversed(plan["cases"])
    ]
    write(Path("after"), report)
    assert harness_cli.main(command("walk")) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] == size and result["cases"][0]["active_ms_per_item"] == 0.75
    if size > 1:
        report["cases"][0]["id"] = "unexpected"
        write(Path("after"), report)
        assert harness_cli.main(command("walk")) == 3
        assert "coverage" in capsys.readouterr().out


@pytest.mark.parametrize(
    "raw", ['{"schema":"A","schema":"B"}', '{"id":NaN}', '{"plan":"private sentence"}']
)
def test_bad_json(project: Path, capsys: pytest.CaptureFixture[str], raw: str) -> None:
    Path("plan").write_text(raw)
    assert harness_cli.main(command("plan")) == 2
    assert "private sentence" not in str(capsys.readouterr())


def test_unrated_template_requires_the_reviewer(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = command("review")[:-2] + ["--template"]
    assert harness_cli.main(args) == 0
    template = json.loads(capsys.readouterr().out)
    assert template["reviewer"] is None
    assert template["cases"][0]["goal_only"] is False
    assert template["cases"][0]["understanding"] == "unseen"
    assert template["baseline"] == pin(project / "before")
    write(project / "review", template)
    assert harness_cli.main(command("verify")) == 2
    assert harness_cli.main(command("inspect") + ["--brief", "--case", "2"]) == 2
    assert harness_cli.main(command("inspect") + ["--brief", "--case", "1"]) == 0


def test_baseline_requires_comparable_success(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = json.loads((project / "before").read_text())
    base["cases"][0]["clicks"] = 1
    write(project / "before", base)
    assert harness_cli.main(command("compare")) == 3
    assert "regression_clicks" in capsys.readouterr().out
    base["cases"][0]["scope"] = "different"
    write(project / "before", base)
    assert harness_cli.main(command("compare")) == 3
    assert "delta" not in json.loads(capsys.readouterr().out)["cases"][0]
    assert harness_cli.main(command("compare")[:-2]) == 3
