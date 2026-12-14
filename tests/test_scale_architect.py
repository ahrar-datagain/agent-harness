"""Run the portable skill tools against synthetic inputs. No services or live data."""

import ast
import hashlib
import json
import os
import signal
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

SKILL = Path(__file__).resolve().parents[1] / "skills/scale-architect"
TOOLS = SKILL / "scripts"
DEMO = SKILL / "references/example"
POLICY = DEMO / "policy.json"
RUN = DEMO / "observed.json"
OBS = DEMO / "observations.txt"
REV = "1" * 40
POLICY_PIN = "d65314c96db1f216c0f8c622425f0a66422e0f2fd784140d5b20a8ea0ad870bc"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def example() -> dict[str, Any]:
    return json.loads(RUN.read_bytes())


def execute(
    tool: str, *args: str | Path, code: int = 0, raw: bytes = b""
) -> dict[str, Any]:
    return invoke([sys.executable, "-I", "-B", TOOLS / f"{tool}.py", *args], code, raw)


def invoke(command: list[str | Path], code: int, raw: bytes = b"") -> dict[str, Any]:
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as p:
        try:
            stdout, stderr = p.communicate(raw, timeout=12)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            raise
    assert p.returncode == code, (stdout, stderr)
    assert b"Traceback" not in stderr
    if code == 2:
        assert not stdout and b"private-input" not in stderr
        return {}
    assert not stderr
    return json.loads(stdout)


def test_composite_action_passes_failures_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = SKILL.parents[1] / ".github/actions/scale-check"
    spec = import_module("yaml").safe_load((action / "action.yml").read_text())
    (step,) = spec["runs"]["steps"]
    assert step["shell"] == "bash"
    command: list[str | Path] = ["/bin/bash", "-c", step["run"]]
    monkeypatch.setenv("GITHUB_ACTION_PATH", str(action))
    monkeypatch.setenv(
        "PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
    )
    inputs = {
        "STAGE": "review",
        "POLICY": str(POLICY),
        "POLICY_PIN": POLICY_PIN,
        "REVISION": REV,
        "REPORT": str(RUN),
        "REPORT_PIN": "",
        "SOURCES": "",
    }
    assert inputs.keys() == step["env"].keys()
    for k, v in inputs.items():
        monkeypatch.setenv(k, v)
    assert invoke(command, 0)["stage"] == "review"
    monkeypatch.setenv("STAGE", "release")
    invoke(command, 2)
    folder = tmp_path / "shared evidence"
    folder.mkdir()
    (folder / sha(OBS.read_bytes())).write_bytes(OBS.read_bytes())
    monkeypatch.setenv("SOURCES", str(folder))
    monkeypatch.setenv("REPORT_PIN", sha(RUN.read_bytes()))
    assert invoke(command, 0)["verified_source_files"] == 1
    data = example()
    p = tmp_path / "one report.json"
    monkeypatch.setenv("REPORT", str(p))
    for ok, code in [(False, 1), (None, 3)]:
        data["checks"]["scope_isolation"]["ok"] = ok
        p.write_text(json.dumps(data))
        monkeypatch.setenv("REPORT_PIN", sha(p.read_bytes()))
        assert invoke(command, code)["stage"] == "release"
    monkeypatch.setenv("STAGE", "--help")
    invoke(command, 2)


def gate(
    data: dict[str, Any],
    code: int = 0,
    *,
    policy: Path = POLICY,
    revision: str = REV,
    pin: str = POLICY_PIN,
    sources: Path | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    raw = json.dumps(data).encode()
    args: list[str | Path] = [
        "--policy",
        policy,
        "--policy-sha256",
        pin,
        "--revision",
        revision,
    ]
    if sources:
        args += ["--sources", sources, "--evidence-sha256", evidence or sha(raw)]
    return execute(
        "evidence_check", "release" if sources else "review", *args, raw=raw, code=code
    )


def test_portable_example_and_review() -> None:
    for f in TOOLS.glob("*.py"):
        ast.parse(f.read_text(), feature_version=(3, 11))
    assert sha(POLICY.read_bytes()) == POLICY_PIN
    data = example()
    result = gate(data)
    assert result["status"] == "within_policy" and result["stage"] == "review"
    assert result["verified_source_files"] == 0 and not result["gaps"]
    assert result["rows"]["many"]["allowed"]["sql"] == 5
    assert result["rows"]["skew"]["batches"] == 10
    assert result["capacity"]["spare_connections"] == 12
    assert result["capacity"]["estimated_per_s"] == 80
    assert result["capacity"]["estimated_drain_s"] == 20
    assert result["capacity"]["cost_per_completed"] == pytest.approx(4 / 36000)
    assert result["capacity"]["limiting_stage"] == "cpu_ms_per_s"


def test_release_verifies_pins_and_files(tmp_path: Path) -> None:
    data = example()
    content = OBS.read_bytes()
    source = tmp_path / sha(content)
    source.write_bytes(content)
    ok = gate(data, sources=tmp_path)
    assert ok["verified_source_files"] == 1 and ok["stage"] == "release"
    gate(data, 2, pin="a" * 64)
    gate(data, 2, revision="b" * 40)
    gate(data, 2, sources=tmp_path, evidence="c" * 64)
    data["policy_sha256"] = "f" * 64
    gate(data, 2)
    data = example()
    source.write_bytes(content + b"\n")
    gate(data, 2, sources=tmp_path)
    source.unlink()
    gate(data, 2, sources=tmp_path)
    source.symlink_to(OBS)
    gate(data, 2, sources=tmp_path)
    execute(
        "evidence_check",
        "release",
        "--policy",
        POLICY,
        "--policy-sha256",
        POLICY_PIN,
        "--revision",
        REV,
        raw=RUN.read_bytes(),
        code=2,
    )


def test_at_limit_and_above_even_with_fixed_calls() -> None:
    data = example()
    row = data["samples"]["history"]
    row["metrics"]["db_pages"] = 400
    assert not gate(data)["failed"]
    row["metrics"]["db_pages"] += 1
    assert gate(data, 1)["failed"] == [["history", "db_pages", "over_budget"]]
    row["calls"]["sql"] = 1000
    assert ["history", "sql", "calls_over_budget"] in gate(data, 1)["failed"]
    row["correct"] = False
    assert ["history", "outcome"] in gate(data, 1)["failed"]


def test_null_missing_and_false_are_distinct() -> None:
    data = example()
    data["checks"]["scope_isolation"]["ok"] = False
    data["checks"]["outcome"]["source"] = None
    data["samples"]["warm"]["correct"] = None
    del data["samples"]["one"]["metrics"]["peak_bytes"]
    del data["samples"]["many"]["calls"]["cache"]
    del data["checks"]["invalidation"]
    del data["samples"]["skew"]
    data["capacity"] = None
    report = gate(data, 1)
    assert report["failed"] == [["scope_isolation", "failed_check"]]
    assert sorted(report["gaps"]) == sorted(
        [
            ["one", "peak_bytes", "metric_missing"],
            ["many", "cache", "calls_missing"],
            ["warm", "outcome"],
            ["skew", "missing_case"],
            ["invalidation", "missing_check"],
            ["outcome", "unverified"],
            ["capacity_missing"],
        ]
    )
    data["checks"]["scope_isolation"]["ok"] = True
    assert gate(data, 3)["status"] == "incomplete"


@pytest.mark.parametrize("bad", [True, -1, None, "3", 3.1, float("nan"), float("inf")])
def test_bad_calls_never_become_zero(bad: object) -> None:
    data = example()
    data["samples"]["many"]["calls"]["sql"] = bad
    gate(data, 2)


def test_cross_workload_and_input_failures() -> None:
    data = example()
    data["samples"]["many"]["items"] = 999
    gate(data, 2)
    data = example()
    data["checks"]["outcome"]["source"] = "../private-input"
    gate(data, 2)
    data = example()
    data["mode"] = "different"
    gate(data, 2)
    execute(
        "workload_analysis",
        "--policy",
        POLICY,
        raw=b'{"private-input":1,"private-input":0}',
        code=2,
    )
    execute("workload_analysis", "--policy", POLICY, raw=b"\xff", code=2)


def test_comparison_holds_unverified_values(tmp_path: Path) -> None:
    before = example()
    old = tmp_path / "prior.json"
    before["samples"]["many"]["calls"]["sql"] = 1000
    before["samples"]["warm"]["correct"] = False
    old.write_text(json.dumps(before))
    result = execute(
        "workload_analysis",
        "--policy",
        POLICY,
        "--before",
        old,
        raw=RUN.read_bytes(),
        code=3,
    )
    assert result["after_minus_before"]["many"]["calls"]["sql"] == -995
    assert "warm" not in result["after_minus_before"]
    assert ["warm", "comparison_withheld"] in result["gaps"]


def capacity(data: dict[str, Any], code: int = 0) -> dict[str, Any]:
    return execute(
        "capacity_budget", "--policy", POLICY, raw=json.dumps(data).encode(), code=code
    )


def test_overlap_partition_skew_and_backlogs() -> None:
    data = example()
    cap = data["capacity"]
    cap["pools"]["api"]["overlap"] = 2
    assert capacity(data, 1)["spare_connections"] == -4
    cap["pools"]["api"]["overlap"] = 1
    workers = {"count": 20, "per_s": 20, "partitions": 4, "hottest_share": 0.5}
    cap["workers"] = workers
    out = capacity(data, 1)
    assert out["estimated_per_s"] == 40 and out["estimated_drain_s"] is None
    assert out["limiting_stage"] == "hottest_partition"
    assert out["ceilings_per_s"]["worker_slots"] == 80
    assert "backlog_cannot_drain" in out["failed"]
    workers["hottest_share"] = 0.25
    assert not capacity(data)["failed"]
    workers["hottest_share"] = 0.1
    capacity(data, 2)
    cap["workers"]["hottest_share"] = None
    assert "partition_skew_unmeasured" in capacity(data, 3)["gaps"]
    cap["workers"] = None
    cap["backlog"] = 3600
    assert capacity(data)["estimated_drain_s"] == 120
    cap["backlog"] += 1
    assert "drain_over_budget" in capacity(data, 1)["failed"]
    cap["cost"]["completed"] = 0
    capacity(data, 2)


def test_approved_cases_cannot_omit_difficult_shapes(tmp_path: Path) -> None:
    p = json.loads(POLICY.read_bytes())
    data = example()
    for name in ("many", "history", "warm", "skew"):
        del data["samples"][name], p["cases"][name]
    p["paths"] += ["stream", "write", "job", "config", "search", "document"]
    p["batch_size"] = 1
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(p))
    data["policy_sha256"] = pin = sha(policy.read_bytes())
    code = gate(data, 3, policy=policy, pin=pin)
    missing = {x[0] for x in code["gaps"]}
    assert {
        "atomic_commit",
        "resume",
        "restore",
        "duplicates",
        "replay",
        "reconciliation",
        "partial_failure",
        "bounded_document",
        "same_build",
        "missing_1_or_1000",
        "no_unrelated_growth_pair",
        "no_concurrent_skew",
        "no_matching_cold_warm_pair",
        "workers_missing",
        "partitions_missing",
        "per_item_allowance",
    } <= missing


def scan(source: Path, before: Path | None = None, code: int = 3) -> dict[str, Any]:
    return execute(
        "complexity_checks",
        source,
        *(["--before", before] if before else []),
        code=code,
    )


def test_scanner_reports_growth_without_running_code(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate.py"
    earlier = tmp_path / "old.py"
    earlier.write_text(
        "rows = db.execute(keys)\nby_id = {row.id: row for row in rows}\n"
    )
    assert scan(earlier, code=0)["hints"] == []
    candidate.write_text("""raise RuntimeError('private-input')
async def single(k):
    return await db.execute(k)
async def outer(k):
    return await single(k)
async def work(keys):
    return [await outer(k) for k in keys]
""")
    current = scan(candidate, earlier)
    assert current["hints"] == [
        dict(line=7, kind="helper_database_in_loop", growth=True)
    ]
    assert scan(candidate, candidate, 0)["hints"][0]["growth"] is False
    assert scan(earlier, candidate, 0)["removed"] == 1
    candidate.write_text("if :")
    scan(candidate, code=2)
    candidate.unlink()
    candidate.symlink_to(earlier)
    scan(candidate, code=2)


def test_cycles_nested_iterations_and_receivers(tmp_path: Path) -> None:
    file = tmp_path / "worker.py"
    file.write_text("""def a(k):
    return b(k)
def b(k):
    if k:
        return redis.get(k)
    return a(k)
for x in ids:
    for y in more:
        a(x)
    client.post(x)
    if x in [a, b]:
        db.commit()
""")
    hints = scan(file)["hints"]
    assert {h["kind"] for h in hints} == {
        "helper_cache_in_loop",
        "remote_in_loop",
        "nested_iteration",
        "linear_membership",
        "database_in_loop",
    }


@pytest.mark.parametrize("classes", [1, 1000])
def test_identical_method_names_do_not_cross_classes(
    tmp_path: Path, classes: int
) -> None:
    f = tmp_path / "work.py"
    f.write_text(
        "".join(
            f"class Reader{i}:\n"
            f"    def hydrate(self,k): return {'db.get(k)' if i == 0 else 'k'}\n"
            "    def render(self,keys): return [self.hydrate(k) for k in keys]\n"
            for i in range(classes)
        )
    )
    assert scan(f)["hints"] == [
        dict(line=3, kind="helper_database_in_loop", growth=True)
    ]


def test_query_hints_are_distinct_from_observations(tmp_path: Path) -> None:
    f = tmp_path / "input.sql"
    f.write_text(
        "SELECT * FROM items OFFSET 10;\nREFRESH MATERIALIZED VIEW x;\nFOR EACH ROW\n"
    )
    hints = scan(f)["hints"]
    assert [(h["line"], h["kind"]) for h in hints] == [
        (1, "deep_offset"),
        (1, "broad_select"),
        (2, "full_refresh"),
        (3, "row_trigger"),
    ]
    f.write_text("SELECT id FROM items WHERE id > :last LIMIT :size")
    assert not scan(f, code=0)["hints"]
