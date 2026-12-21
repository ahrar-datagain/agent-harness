"""Tests for architectural AST sensors, verify-changed, cold review packets, gc, and evals."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import harness_cli
from harness_core import gc, paths, radar, sensors, verify


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)


def test_architectural_sensors_and_workspace_config(tmp_path: Path) -> None:
    ws = tmp_path / "app"
    (ws / "src").mkdir(parents=True)
    (ws / "alembic/versions").mkdir(parents=True)

    # 1. N+1 loop + silent except + hardcoded customer branch in Python
    bad_py = ws / "src/billing.py"
    bad_py.write_text(
        "def run(db, ids, customer_name):\n"
        "    if customer_name == 'acme-corp':\n"
        "        return []\n"
        "    out = []\n"
        "    for i in ids:\n"
        "        out.append(db.execute('SELECT 1', (i,)))\n"
        "    try:\n"
        "        return out\n"
        "    except Exception:\n"
        "        pass\n"
    )
    # 2. Awaited I/O inside a TS loop
    bad_ts = ws / "src/client.ts"
    bad_ts.write_text(
        "export async function sync(ids: string[]) {\n"
        "  for (const id of ids) {\n"
        "    await fetch('/api/' + id);\n"
        "  }\n"
        "}\n"
    )
    # 3. Broad git stage in shell script
    bad_sh = ws / "src/land.sh"
    bad_sh.write_text("#!/bin/sh\ngit add -A\n")
    # 4. Alembic multi-head
    (ws / "alembic/versions/001.py").write_text(
        "revision = '001'\ndown_revision = None\n"
    )
    (ws / "alembic/versions/002a.py").write_text(
        "revision = '002a'\ndown_revision = '001'\n"
    )
    (ws / "alembic/versions/002b.py").write_text(
        "revision = '002b'\ndown_revision = '001'\n"
    )

    hits = sensors.scan_paths(
        ws,
        [
            "src/billing.py",
            "src/client.ts",
            "src/land.sh",
            "alembic/versions/002b.py",
        ],
    )
    rules = {h.rule for h in hits}
    assert rules == {
        "arch.n_plus_one_loop",
        "arch.silent_except",
        "arch.hardcoded_customer_branch",
        "arch.broad_git_stage",
        "arch.alembic_multi_head",
    }
    assert all(h.fix for h in hits)

    # Inline allow comments AND single-query loop iterables (`for row in db.execute(...)`) pass cleanly.
    ok_py = ws / "src/intentional.py"
    ok_py.write_text(
        "def iter_once(db):\n"
        "    return [row for row in db.execute('SELECT id FROM items')]\n\n"
        "def batch(db, chunks):\n"
        "    for chunk in chunks:\n"
        "        db.execute('SELECT 1', chunk)  # harness: allow-loop-io bounded 500-row chunks\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:  # harness: allow-silent-except best-effort telemetry\n"
        "        pass\n"
    )
    assert sensors.scan_paths(ws, ["src/intentional.py"]) == []

    # Per-workspace .harness-sensors.json config disables rules or ignores globs.
    (ws / ".harness-sensors.json").write_text(
        json.dumps(
            {
                "disabled_rules": [
                    "arch.hardcoded_customer_branch",
                    "arch.silent_except",
                ],
                "ignore_globs": ["src/land.sh"],
            }
        )
    )
    filtered = sensors.scan_paths(ws, ["src/billing.py", "src/land.sh"])
    assert {h.rule for h in filtered} == {"arch.n_plus_one_loop"}


def test_evals_calibration_and_rubric_scoring() -> None:
    root = Path(__file__).resolve().parents[3]
    runner = root / "evals/runner.py"
    proc = subprocess.run(
        [sys.executable, str(runner), "--calibrate", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["checked"] >= 5


def test_verify_changed_and_cold_review_packet(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "verify-thread-1")
    cfg = paths.resolve({"HOME": str(home)})

    ws = tmp_path / "repo"
    _init_git(ws)
    (ws / "src").mkdir()
    (ws / "tests").mkdir()
    mod = ws / "src/calc.py"
    mod.write_text("def add(a: int, b: int) -> int:\n    return a + b\n")
    tst = ws / "tests/test_calc.py"
    tst.write_text(
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"
        "from calc import add\n\n"
        "def test_add() -> None:\n    assert add(2, 3) == 5\n"
    )
    subprocess.run(
        ["git", "-C", str(ws), "add", "--", "src/calc.py", "tests/test_calc.py"],
        check=True,
    )
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", "init"], check=True)

    # Edit calc.py cleanly and run verify-changed + land-check --review-packet.
    mod.write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n")
    (ws / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    (ws / "pytest.ini").touch()
    actor = radar.current_actor()
    res = verify.verify_changed(cfg, ws, actor, ["src/calc.py"], run_tests=True)
    assert res["ok"] is True
    assert res["sensor_findings"] == []

    # Review packet emits clean diff + architecture-grounded independent rubric.
    assert (
        harness_cli.main(
            ["land-check", "--workspace", str(ws), "--review-packet", "src/calc.py"]
        )
        == 0
    )
    packet = capsys.readouterr().out
    assert "# Cross-Provider Architecture-Aware Review Packet" in packet
    assert "return a + b + 0" in packet
    assert "Independent Review Rubric (Full Codebase & Architecture Access)" in packet

    # Introduce an N+1 loop -> sensors, verify-changed, and land-check all fail loud with fix hint.
    mod.write_text(
        "def load_all(db, ids):\n"
        "    return [db.execute('SELECT 1', (i,)) for i in ids]\n"
    )
    # Use explicit for loop for sensor check
    mod.write_text(
        "def load_all(db, ids):\n"
        "    out = []\n"
        "    for i in ids:\n"
        "        out.append(db.execute('SELECT 1', (i,)))\n"
        "    return out\n"
    )
    assert harness_cli.main(["sensors", "--workspace", str(ws), "src/calc.py"]) == 3
    s_out = capsys.readouterr().out
    assert "arch.n_plus_one_loop" in s_out and "fix:" in s_out

    assert harness_cli.main(["land-check", "--workspace", str(ws), "src/calc.py"]) == 3
    assert "arch.n_plus_one_loop" in capsys.readouterr().out


def test_gc_detects_and_safely_cleans_locks_claims_scratch_and_bloat(
    tmp_path: Path,
) -> None:
    cfg = paths.resolve({"HOME": str(tmp_path)})
    ws = tmp_path / "proj"
    _init_git(ws)

    # 1. Expired radar claim
    actor = radar.Actor("old-thread", "codex", True)
    radar.claim_paths(cfg, ws, actor, ["a.py"], now=1_700_000_000)

    # 2. Dead-PID stale git lock (>24h old) AND live-PID lock (must NOT be removed!)
    dead_lock = ws / ".git" / "index.t3-refresh-999999-123.lock"
    dead_lock.write_text("")
    os.utime(dead_lock, (1_700_000_000, 1_700_000_000))
    live_lock = ws / ".git" / f"index.t3-refresh-{os.getpid()}-456.lock"
    live_lock.write_text("")
    os.utime(live_lock, (1_700_000_000, 1_700_000_000))

    # 3. Rule-file bloat (>250 lines)
    (ws / "AGENTS.md").write_text("# Rules\n" * 300)

    # 4. Stale /dev/shm scratch dir (open=0, >12h old)
    shm = tmp_path / "shm"
    shm.mkdir()
    stale = shm / f"harness-{radar.workspace_id(ws)}-stale-run"
    stale.mkdir()
    with (stale / "big.bin").open("wb") as fh:
        fh.truncate(60 * 1024 * 1024)
    os.utime(stale, (1_700_000_000, 1_700_000_000))

    # Read-only audit detects everything without modifying disk.
    audit = gc.run_gc(cfg, ws, apply=False, shm_root=shm, now=1_800_000_000.0)
    assert audit["expired_radar_claims"] == 1
    assert len(audit["stale_git_locks"]) == 2
    assert len(audit["rule_bloat"]) == 1
    assert len(audit["scratch_items"]) == 1
    assert dead_lock.exists() and live_lock.exists() and stale.exists()

    # --fix removes ONLY expired claims, dead >24h lock, and open=0 stale scratch dir; preserves live lock!
    fixed = gc.run_gc(
        cfg, ws, apply=True, scratch=True, shm_root=shm, now=1_800_000_000.0
    )
    assert not dead_lock.exists()
    assert live_lock.exists()
    assert not stale.exists()
    assert fixed["cleaned"]
    txt = gc.format_gc_text(fixed)
    assert "Rule-file bloat" in txt and "Cleaned:" in txt


def test_apply_lean_shared_rules_preserves_custom_sections_and_headings(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[3]
    script = root / "scripts" / "apply-lean-shared-rules.py"
    draft = root / "docs" / "lean-shared-rules-draft.md"

    original = (
        "# Global Claude Rules\n\n"
        "## Personal Setup (keep verbatim)\n\n"
        "- Custom line one\n"
        "- Custom line two\n\n"
        "## One checkout per repository (owner, 2026-12-02; SmartPay since 24 Nov)\n\n"
        + ("- Verbose old rule paragraph.\n" * 60)
        + "\n## Private Claude Only\n\n"
        "- Must survive untouched!\n\n"
        "## Engineering\n\n"
        + ("- Verbose old engineering paragraph.\n" * 80)
        + '\n## "Present" is not "supported"\n\n'
        + ("- Verbose old backend rule.\n" * 30)
        + "\n## No new test databases (owner, 2026-11-21)\n\n"
        + ("- Verbose old DB rule.\n" * 20)
        + "\n## Tail Section\n\n"
        "- Final custom line.\n"
    )
    target = tmp_path / "CLAUDE.md"
    target.write_text(original, encoding="utf-8")

    # 1. Dry-run reports savings and does NOT modify target or create backup.
    dry = subprocess.run(
        [
            sys.executable,
            str(script),
            "--target",
            str(target),
            "--draft",
            str(draft),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0, (dry.stdout, dry.stderr)
    assert "Dry-run only" in dry.stdout
    assert target.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("CLAUDE.md.backup-*")) == []

    # 2. Apply creates backup, updates ONLY the 4 synced sections, preserves headings & custom sections.
    applied = subprocess.run(
        [
            sys.executable,
            str(script),
            "--target",
            str(target),
            "--draft",
            str(draft),
            "--apply",
            "--no-sync",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert applied.returncode == 0, (applied.stdout, applied.stderr)
    backups = list(tmp_path.glob("CLAUDE.md.backup-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == original

    updated = target.read_text(encoding="utf-8")
    assert (
        "## Personal Setup (keep verbatim)\n\n- Custom line one\n- Custom line two"
        in updated
    )
    assert "## Private Claude Only\n\n- Must survive untouched!" in updated
    assert "## Tail Section\n\n- Final custom line." in updated
    assert (
        "## One checkout per repository (owner, 2026-12-02; SmartPay since 24 Nov)"
        in updated
    )
    assert "## No new test databases (owner, 2026-11-21)" in updated
    assert "Verbose old rule paragraph." not in updated
    assert "Verbose old engineering paragraph." not in updated
    assert len(updated.encode("utf-8")) < len(original.encode("utf-8"))

    # 3. Missing required section fails loud without mutating target.
    broken = tmp_path / "BROKEN.md"
    broken.write_text("## Engineering\n\n- Only one section\n", encoding="utf-8")
    fail = subprocess.run(
        [
            sys.executable,
            str(script),
            "--target",
            str(broken),
            "--draft",
            str(draft),
            "--apply",
            "--no-sync",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail.returncode != 0
    assert (
        broken.read_text(encoding="utf-8") == "## Engineering\n\n- Only one section\n"
    )
