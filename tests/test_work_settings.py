"""An unversioned policy change is visible without changing the close decision."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import harness_cli
from harness_core import paths, radar, work
from harness_core.leak.repository import git


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("T3CODE_THREAD_ID", "fixture-worker")
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "sample@example.org")
    (root / ".git/info/exclude").write_text(".harness.toml\n")
    (root / "note").write_text("item")
    git(root, "add", "--", "note")
    git(root, "commit", "-qm", "sample")
    return root


def test_unversioned_change_is_one_advisory_for_submit_and_close(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = paths.resolve()
    actor = radar.current_actor()
    settings = repo / ".harness.toml"
    settings.write_text('[verify.mappings]\n"note"=["test_note.py"]\n')
    (repo / "test_note.py").touch()
    git(repo, "add", "--", "test_note.py")
    git(repo, "commit", "-qm", "test file")
    item = work.start_work(
        config, repo, actor, title="Start", raw_files=["note"], offline=True, now=1000
    )["item"]
    first = item["verify_start_digest"]
    assert first.startswith("verify-settings-v1:")
    settings.write_text(
        '# only spelling\n[parity]\ndisplay_limit=8\n[verify.mappings]\n"note" = [ "test_note.py" ]\n'
    )
    submitted = work.submit_work(
        config, repo, actor, work_id=item["id"], publish_comment=False, now=1010
    )
    assert submitted["ok"] and "settings_warning" not in submitted
    settings.write_text("[verify]\n")
    repeated = work.start_work(
        config, repo, actor, title="Start", raw_files=["note"], offline=True, now=1015
    )["item"]
    assert repeated["id"] == item["id"] and repeated["verify_start_digest"] == first
    capsys.readouterr()
    args = [item["id"], "--workspace", str(repo)]
    assert harness_cli.main(["work", "submit", *args, "--no-comment", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    warning = data["settings_warning"]
    assert warning.count("verify-settings-v1:") == 2 and first in warning
    assert "1970-01-01" in warning and "test_note.py" not in warning
    assert harness_cli.main(["work", "done", *args, "--keep-resources"]) == 0
    text = capsys.readouterr().out
    assert text.count(first) == 1 and "settings changed" in text
    with work.open_db(config, repo) as db:
        assert db is not None
        row = db.execute(
            "SELECT status, verify_start_digest, pending_sync_json FROM work_items WHERE id=?",
            (item["id"],),
        ).fetchone()
        assert row[0] == "done" and row[1] == first
        assert first not in row[2]


# The 12e46c1 work_items layout, before landing, judgment and settings columns.
_OLD = """CREATE TABLE IF NOT EXISTS work_items(
  id TEXT PRIMARY KEY,
  colophon_key TEXT NOT NULL DEFAULT '',
  colophon_workspace_id TEXT NOT NULL DEFAULT '',
  project_key TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'in_progress',
  remote_status TEXT NOT NULL DEFAULT '',
  active_contract_gen INTEGER NOT NULL DEFAULT 0,
  certified INTEGER NOT NULL DEFAULT 0,
  thread_id TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  checkout TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',
  repo TEXT NOT NULL DEFAULT '',
  files_json TEXT NOT NULL DEFAULT '[]',
  scope_json TEXT NOT NULL DEFAULT '{}',
  last_receipt_id TEXT NOT NULL DEFAULT '',
  last_tree_sha TEXT NOT NULL DEFAULT '',
  last_review_ref TEXT NOT NULL DEFAULT '',
  landed_sha TEXT NOT NULL DEFAULT '',
  synced INTEGER NOT NULL DEFAULT 0,
  pending_sync_json TEXT NOT NULL DEFAULT '[]',
  version INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
) STRICT;"""
_PEER = {
    "landed_on_json": "TEXT NOT NULL DEFAULT '{}'",
    "judged_version": "INTEGER NOT NULL DEFAULT 0",
}


@pytest.mark.parametrize("first", ["neither", "landing", "both", "settings"])
def test_opening_an_older_store_preserves_the_original_row(
    repo: Path, first: str
) -> None:
    cfg = paths.resolve()
    database = work.db_path(cfg, repo)
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db:
        db.execute(_OLD)
        db.execute(
            "INSERT INTO work_items(id,title,thread_id,created_at,updated_at) VALUES('sample','existing',?,1000,1000)",
            (radar.current_actor().thread_id,),
        )
        if first == "settings":
            db.execute("ALTER TABLE work_items ADD COLUMN verify_start_digest TEXT")
        else:
            for name, kind in _PEER.items():
                if first == "both" or (first == "landing" and name == "landed_on_json"):
                    db.execute(f"ALTER TABLE work_items ADD COLUMN {name} {kind}")
        db.commit()
    with work.open_db(cfg, repo, write=True) as db:
        assert db is not None
        names = {r[1] for r in db.execute("PRAGMA table_info(work_items)")}
        assert "verify_start_digest" in names
        for name, kind in _PEER.items():
            if name not in names:
                db.execute(f"ALTER TABLE work_items ADD COLUMN {name} {kind}")
        assert tuple(
            db.execute(
                "SELECT title, verify_start_digest, landed_on_json, judged_version FROM work_items"
            ).fetchone()
        ) == ("existing", None, "{}", 0)
    result = work.submit_work(
        cfg,
        repo,
        radar.current_actor(),
        work_id="sample",
        publish_comment=False,
        now=1020,
    )
    assert "settings_warning" not in result


@pytest.mark.parametrize("command", ["start", "submit", "close"])
def test_unreadable_advisory_never_hides_a_success(
    repo: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    from typing import Any

    from harness_core import verify_policy
    from harness_core.errors import HarnessError

    cfg = paths.resolve()
    actor = radar.current_actor()

    def start() -> dict[str, Any]:
        return work.start_work(
            cfg, repo, actor, title="Original", raw_files=["note"], offline=True
        )["item"]

    wid = "" if command == "start" else start()["id"]
    calls: list[str] = []
    opening = work.open_db

    def observe(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("write"):
            calls.append("write")
        return opening(*args, **kwargs)

    def damaged(_: Path) -> verify_policy.VerifyPolicy:
        calls.append("read")
        raise HarnessError("workspace_policy_unreadable")

    monkeypatch.setattr(work, "open_db", observe)
    monkeypatch.setattr(verify_policy, "load", damaged)
    if command == "start":
        item = start()
        assert item["verify_start_digest"] is None
        wid = item["id"]
    else:
        if command == "submit":
            result = work.submit_work(
                cfg, repo, actor, work_id=wid, publish_comment=False
            )
        else:
            result = work.done_work(
                cfg, repo, actor, work_id=wid, release_resources=False
            )
        assert (
            result["ok"]
            and result["settings_warning"] == "Verification settings could not be read."
        )
    assert calls.count("read") == 1 and calls[0] == "read" and "write" in calls
    with opening(cfg, repo) as db:
        assert db is not None
        row = db.execute(
            "SELECT status,verify_start_digest FROM work_items WHERE id=?", (wid,)
        ).fetchone()
        assert (row[1] is None) == (command == "start")
        if command == "close":
            assert row[0] == "done"
