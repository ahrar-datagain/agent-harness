"""What tests take for T3 is built as the real one."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from tests import t3_tables


def test_a_pretended_t3_is_built_as_the_one_on_this_machine(tmp_path: Path) -> None:
    """No test may reach for what belongs to the machine, and `conftest.py` refuses it. This is the one thing that has to be
    compared with it. So a program of its own does that, and it reads how T3 builds its tables and never a row."""
    argv = [sys.executable, "-m", "tests.t3_tables", "--check"]
    root = Path(__file__).parents[1]
    done = subprocess.run(argv, cwd=root, env={"HOME": str(tmp_path)}, capture_output=True, text=True, timeout=60)  # fmt: skip
    if done.returncode == t3_tables.NO_T3:
        pytest.skip(done.stdout.strip())
    said = f"T3 builds its tables in another way now. Look at it, then: uv run python -m tests.t3_tables\n{done.stdout}"
    assert (done.returncode, done.stderr) == (0, ""), said


def test_what_a_test_leaves_out_is_empty_and_no_column_is_missing() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        t3_tables.make(db)
        threads = "orchestration_v2_projection_threads"
        db.execute(f"INSERT INTO {threads}(thread_id) VALUES('t1')")
        db.row_factory = sqlite3.Row
        row = dict(db.execute(f"SELECT * FROM {threads}").fetchone())
    assert row["title"] == "" and row["deleted_at"] is None and "payload_json" in row
