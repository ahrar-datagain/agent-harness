"""What a store holds every program to that writes to it, whatever version that program is."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

import harness_cli
from harness_core import paths, radar, receipts

WRITER = radar.Actor("writer", "codex", True)
FILE = ["app.py"]
# How the versions before the rules remove runs and reviews, word for word: those past
# their days, and those that are too many.
BY_DAYS = (
    "DELETE FROM receipts WHERE created_at < ?",
    "DELETE FROM review_receipts WHERE created_at < ?",
)
BY_NUMBER = (
    "DELETE FROM receipts WHERE receipt_id IN "
    "(SELECT receipt_id FROM receipts ORDER BY created_at ASC LIMIT ?)"
)


@pytest.fixture
def cfg(tmp_path: Path) -> paths.HarnessPaths:
    return paths.resolve(
        {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}
    )


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "app.py").write_text("X = 1\n")
    for args in (
        ("init", "-q", "-b", "main"),
        ("add", "--", "app.py"),
        ("-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", "a"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, timeout=60)
    return root


def _pass_then_failure(cfg: paths.HarnessPaths, ws: Path) -> tuple[str, str]:
    """A passing run and then a failed one on its tree, recorded after the clock has stepped back."""
    tree = receipts.compute_tree_fingerprint(ws, FILE)
    ids = [
        receipts.save_receipt(
            cfg,
            ws,
            WRITER,
            fingerprint=tree,
            targets=FILE,
            sensor_findings=[],
            steps=[{"name": "tests", "ok": ok, "exit_code": int(not ok)}],
            ok=ok,
            duration_ms=1,
            now=at,
        )["receipt_id"]
        for ok, at in ((True, 1000), (False, 900))
    ]
    return ids[0], ids[1]


def _runs(cfg: paths.HarnessPaths, ws: Path) -> list[str]:
    with receipts.open_db(cfg, ws) as db:
        rows = db.execute("SELECT receipt_id FROM receipts ORDER BY rowid")
        return [row["receipt_id"] for row in rows]


def _rules(store: Path) -> set[str]:
    with closing(sqlite3.connect(store)) as db:
        named = db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        return {row[0] for row in named}


@pytest.mark.parametrize("limit", ["days", "number"])
def test_an_older_version_removes_no_failure_before_the_pass_it_cancels(
    cfg: paths.HarnessPaths, ws: Path, limit: str
) -> None:
    passed, failed = _pass_then_failure(cfg, ws)
    with closing(sqlite3.connect(receipts.db_path(cfg, ws))) as db, db:
        if limit == "days":
            db.execute(BY_DAYS[0], (950,))
        else:
            db.execute(BY_NUMBER, (1,))
    assert _runs(cfg, ws) == [passed, failed]
    seen = receipts.get_receipts(cfg, ws, [passed])
    assert seen[passed]["failed_later"] == failed
    # Once the pass is past its days too, both go in that one statement.
    with closing(sqlite3.connect(receipts.db_path(cfg, ws))) as db, db:
        db.execute(BY_DAYS[0], (1001,))
    assert _runs(cfg, ws) == []


def test_an_older_version_removes_no_rejection_before_the_pass_it_followed(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    tree = receipts.compute_tree_fingerprint(ws, FILE)
    ids = [
        receipts.save_review_receipt(
            cfg,
            ws,
            radar.Actor("judge", "claude", True),
            fingerprint=tree,
            author_provider="codex",
            reviewer_provider="claudeAgent",
            reviewer_model="claude-test-1",
            verdict=verdict,
            targets=FILE,
            now=at,
        )["review_id"]
        for verdict, at in (("pass", 1000), ("fail", 900))
    ]
    for cutoff, left in ((950, ids), (1001, [])):
        with closing(sqlite3.connect(receipts.db_path(cfg, ws))) as db, db:
            db.execute(BY_DAYS[1], (cutoff,))
            rows = db.execute("SELECT review_id FROM review_receipts ORDER BY rowid")
            assert [row[0] for row in rows] == left


# Another program on the same store: it is reading when the upgrade is made, and removes
# what is past its days afterwards.
OTHER_PROGRAM = f"""
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=20)
def rules():
    return db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0]
db.execute("BEGIN")
print(rules(), flush=True)
sys.stdin.readline()
print(rules(), flush=True)
db.execute("COMMIT")
print(rules(), flush=True)
db.execute({BY_DAYS[0]!r}, (950,))
print(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], flush=True)
"""


def test_an_existing_store_gets_the_rules_in_one_step_while_another_program_is_on_it(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    _pass_then_failure(cfg, ws)
    store = receipts.db_path(cfg, ws)
    # The store as an older version left it: without the rules and without a column.
    with closing(sqlite3.connect(store)) as db, db:
        for name in receipts.RULES:
            db.execute(f"DROP TRIGGER {name}")
        db.execute("ALTER TABLE receipts DROP COLUMN trees_json")

    def shape() -> tuple[set[str], bool]:
        with closing(sqlite3.connect(store)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(receipts)")}
        return _rules(store), "trees_json" in columns

    with subprocess.Popen(
        [sys.executable, "-c", OTHER_PROGRAM, str(store)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other:
        assert other.stdin and other.stdout
        assert other.stdout.readline() == "0\n"
        # An upgrade that is cut off leaves nothing of itself.
        with pytest.raises(KeyboardInterrupt):
            with receipts.open_db(cfg, ws, write=True):
                assert shape() == (set(), False)
                raise KeyboardInterrupt
        assert shape() == (set(), False)
        with receipts.open_db(cfg, ws, write=True):
            pass
        assert shape() == (set(receipts.RULES), True)
        other.stdin.write("\n")
        other.stdin.flush()
        # What it was reading does not change under it. After that it is held to them.
        said, _ = other.communicate(timeout=30)
        assert said.split() == ["0", str(len(receipts.RULES)), "2"]
    assert other.returncode == 0


def test_the_rules_come_out_with_one_command_and_go_in_again_with_the_next_write(
    cfg: paths.HarnessPaths,
    ws: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(tmp_path / "no-ticket-program"))
    take_out = ["work", "config", "--drop-store-rules", "--workspace", str(ws)]
    # Without a store there is nothing to take out, and none is made for it.
    assert harness_cli.main(take_out) == 0
    assert "dropped none" in capsys.readouterr().out
    assert not receipts.db_path(cfg, ws).exists()
    _, failed = _pass_then_failure(cfg, ws)
    store = receipts.db_path(cfg, ws)
    assert _rules(store) == set(receipts.RULES)
    assert harness_cli.main([*take_out, "--land-transition", "done"]) == 2
    assert "takes no other setting" in capsys.readouterr().err
    assert _rules(store) == set(receipts.RULES)
    assert harness_cli.main(take_out) == 0
    said = capsys.readouterr().out
    assert all(name in said for name in receipts.RULES)
    assert "The next command of this version that writes puts them in again." in said
    # An older version then removes as it always did.
    assert _rules(store) == set()
    with closing(sqlite3.connect(store)) as db, db:
        db.execute(BY_DAYS[0], (950,))
    assert failed not in _runs(cfg, ws)
    with receipts.open_db(cfg, ws, write=True):
        pass
    assert _rules(store) == set(receipts.RULES)
