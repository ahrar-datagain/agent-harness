"""What a store holds every program to that writes to it, whatever version that program is."""

import contextlib
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

import harness_cli
from harness_core import colophon_tickets, land, paths, radar, receipts, work
from harness_core.errors import HarnessError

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
        ("update-ref", "refs/remotes/origin/main", "HEAD"),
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


# How the versions before the rules write a close, word for word.
CLOSE = """UPDATE work_items
               SET status=?,
                   certified=?,
                   landed_sha=CASE WHEN ? != '' THEN ? ELSE landed_sha END,
                   pending_sync_json=?,
                   synced=CASE WHEN ? = 1 THEN 0 ELSE synced END,
                   version=version + 1,
                   updated_at=?
               WHERE id=?"""
REQUIRED = """[land.environments.stage]
base_url = "https://app.example.org"
require_deployed_on = ["origin/main"]
"""


def _started(cfg: paths.HarnessPaths, ws: Path) -> str:
    return work.start_work(
        cfg, ws, WRITER, title="Item", offline=True, raw_files=FILE, now=1000
    )["item"]["id"]


def _status(cfg: paths.HarnessPaths, ws: Path, wid: str) -> str:
    item = work.get_contract_spec(cfg, ws, WRITER, work_id=wid)["item"]
    return str(item["status"])


def _older_close(
    cfg: paths.HarnessPaths, ws: Path, wid: str, status: str = "done"
) -> None:
    with closing(sqlite3.connect(work.db_path(cfg, ws))) as db, db:
        db.execute(CLOSE, (status, 0, "", "", "[]", 0, 1001, wid))


def test_an_older_version_closes_no_item_where_a_deployment_is_required(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    (ws / ".harness.toml").write_text(REQUIRED)
    wid = _started(cfg, ws)
    work.submit_work(cfg, ws, WRITER, work_id=wid, publish_comment=False)
    for status in ("done", "landed"):
        with pytest.raises(sqlite3.IntegrityError, match="a deployment is required"):
            _older_close(cfg, ws, wid, status)
    assert _status(cfg, ws, wid) == "submitted"
    # What claims nothing goes through, and so does all other work.
    _older_close(cfg, ws, wid, "closed_unverified")
    assert _status(cfg, ws, wid) == "closed_unverified"
    with closing(sqlite3.connect(work.db_path(cfg, ws))) as db, db:
        db.execute("UPDATE work_items SET status='in_progress', version=version+1")
    # A line that is never deployed asks nothing, and no more does a missing setting:
    # the next close of this version says so in the store.
    (ws / ".harness.toml").write_text("")
    assert work.done_work(cfg, ws, WRITER, work_id=wid)["ok"]
    _older_close(cfg, ws, wid)


@pytest.mark.parametrize("asked", ["a close", "a hand-in"])
def test_an_older_version_does_not_close_what_was_refused_here(
    cfg: paths.HarnessPaths, ws: Path, asked: str
) -> None:
    (ws / ".harness.toml").write_text(REQUIRED)
    wid = _started(cfg, ws)
    if asked == "a close":
        refused = work.done_work(cfg, ws, WRITER, work_id=wid)
        assert "deployment_unproven" in " ".join(refused["reasons"])
    else:
        refused = work.submit_work(
            cfg, ws, WRITER, work_id=wid, publish_comment=False, require_proof=True
        )
    assert not refused["ok"]
    with pytest.raises(sqlite3.IntegrityError, match="a deployment is required"):
        _older_close(cfg, ws, wid)
    # Settings that ask for none any more take the mark away with the next answer.
    (ws / ".harness.toml").write_text("")
    again = work.done_work(cfg, ws, WRITER, work_id=wid, require_proof=True)
    assert not again["ok"]
    _older_close(cfg, ws, wid)


MANUAL = [{"code": "AC-1", "text": "Look at it", "proof_class": "manual"}]
STAGE = REQUIRED.replace("origin/main", "origin/stage")


def _git(at: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.test")
    done = subprocess.run(
        ["git", "-C", str(at), *who, *args],
        check=True,
        timeout=60,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _marked(cfg: paths.HarnessPaths, ws: Path) -> bool:
    with closing(sqlite3.connect(work.db_path(cfg, ws))) as db:
        mark = "SELECT 1 FROM meta WHERE key='deployment_required'"
        return db.execute(mark).fetchone() is not None


def _unmark(cfg: paths.HarnessPaths, ws: Path) -> None:
    """The store as an older version leaves it that has done all the work until now."""
    with closing(sqlite3.connect(work.db_path(cfg, ws))) as db, db:
        db.execute("DELETE FROM meta WHERE key='deployment_required'")


@pytest.mark.parametrize(
    "asked",
    [
        "a hand-in from the wrong folder",
        "a landing whose source is not committed",
        "a close while the line is not fetched",
        "a landing while the private names cannot be read",
    ],
)
def test_an_older_version_does_not_close_what_was_refused_before_it_was_judged(
    cfg: paths.HarnessPaths,
    ws: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    asked: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("T3CODE_THREAD_ID", WRITER.thread_id)
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(tmp_path / "no-ticket-program"))
    # The root's own line is deployed nowhere. The other one has to be.
    (ws / ".harness.toml").write_text(STAGE)
    _git(ws, "add", "--", ".harness.toml")
    _git(ws, "commit", "-qm", "settings")
    one, two = tmp_path / "one", tmp_path / "two"
    _git(ws, "worktree", "add", "-q", "-b", "one", str(one))
    _git(ws, "worktree", "add", "-q", "-b", "two", str(two))
    wid = _started(cfg, one)
    (one / "app.py").write_text("X = 2\n")
    _git(one, "commit", "-qam", "work")
    for line in ("main", "stage"):
        _git(ws, "update-ref", f"refs/remotes/origin/{line}", "one")
    _git(ws, "merge", "-q", "--ff-only", "one")
    _unmark(cfg, ws)
    landing = ["land", "two", "--apply", "--work", wid, "--workspace", str(ws)]
    if asked == "a hand-in from the wrong folder":
        asks, says = ["work", "submit", wid, "--workspace", str(two)], "source_unclear"
    elif asked == "a landing whose source is not committed":
        (two / "app.py").write_text("X = 3\n")
        asks, says = landing, "dirty"
    elif asked == "a close while the line is not fetched":
        _git(ws, "update-ref", "-d", "refs/remotes/origin/stage")
        asks, says = ["work", "done", wid, "--workspace", str(ws)], "unresolved_remote"
    else:
        cfg.leak_denylist.mkdir(parents=True)
        asks, says = landing, "leak"
    assert harness_cli.main(asks) != 0
    said = capsys.readouterr()
    assert says in said.out + said.err
    assert _marked(cfg, ws)
    with pytest.raises(sqlite3.IntegrityError, match="a deployment is required"):
        _older_close(cfg, ws, wid, "landed")
    assert _status(cfg, ws, wid) == "in_progress"


NOBODY = radar.Actor("", "unknown", True)
Act = Callable[[paths.HarnessPaths, Path, str], object]
# Everything in the core that acts on an item, ended by the first thing that can end it.
ACTS: dict[str, Act] = {
    "start": lambda c, w, _: work.start_work(c, w, NOBODY, title="Other"),
    "create": lambda c, w, i: work.complete_pending_create(c, w, NOBODY, work_id=i),
    "verify": lambda c, w, i: work.verify_work(c, w, NOBODY, work_id=i),
    "submit": lambda c, w, i: work.submit_work(c, w, NOBODY, work_id=i),
    "land": lambda c, w, i: work.land_work(c, w, NOBODY, work_id=i),
    "done": lambda c, w, i: work.done_work(c, w, NOBODY, work_id=i),
    "wait": lambda c, w, i: work.await_deployment(
        *(c, w, NOBODY), work_id=i, landed_sha="", landed_repo="", environment=""
    ),
    "contract": lambda c, w, i: work.define_contract(c, w, NOBODY, work_id=i),
    "proof": lambda c, w, i: work.record_proof_attempt(
        *(c, w, NOBODY), work_id=i, evidence_kind="manual"
    ),
    "waiver": lambda c, w, i: work.grant_waiver(
        *(c, w, NOBODY), work_id=i, criterion_code="AC-1", reason="Seen"
    ),
    "waiver back": lambda c, w, _: work.revoke_waiver(c, w, "none"),
    "sync": lambda c, w, _: work.sync_work(c, w, NOBODY),
    "landing": lambda c, w, i: land.land_branch(
        *(c, w, NOBODY, "gone"), apply=True, work_id=i
    ),
}
# What only looks says nothing about the workspace, and writes nothing.
LOOKS: dict[str, Act] = {
    "status": lambda c, w, _: work.status_work(c, w, WRITER),
    "contract": lambda c, w, i: work.get_contract_spec(c, w, WRITER, work_id=i),
    "decision": lambda c, w, i: work.evaluate_completion_decision(
        c, w, WRITER, work_id=i
    ),
    "landing": lambda c, w, i: land.land_branch(c, w, WRITER, "gone", work_id=i),
}


def test_whatever_acts_on_an_item_marks_the_workspace_before_anything_ends_it(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_COLOPHON_BIN", str(ws / "no-ticket-program"))
    wid = _started(cfg, ws)

    def leaves_a_mark(act: Act) -> bool:
        _unmark(cfg, ws)
        with contextlib.suppress(HarnessError):
            act(cfg, ws, wid)
        return _marked(cfg, ws)

    settings = ws / ".harness.toml"
    # Nothing is required, or nobody can say: no mark, and no other answer than before.
    for text in ("", "[land"):
        settings.write_text(text)
        assert [n for n, act in ACTS.items() if leaves_a_mark(act)] == [], text
        assert work.define_contract(cfg, ws, WRITER, work_id=wid, criteria=MANUAL)
    settings.write_text(REQUIRED)
    assert [n for n, act in ACTS.items() if not leaves_a_mark(act)] == []
    assert [n for n, act in LOOKS.items() if leaves_a_mark(act)] == []
    # Also where this is the first that anybody does here.
    work.db_path(cfg, ws).unlink()
    assert _started(cfg, ws) and _marked(cfg, ws)
    # Once it stands nothing is written for it, so nobody has to be waited for.
    with closing(sqlite3.connect(work.db_path(cfg, ws))) as other:
        other.execute("BEGIN IMMEDIATE")
        work.acting(cfg, ws)


def test_an_older_version_closes_as_before_where_nothing_is_required(
    cfg: paths.HarnessPaths, ws: Path
) -> None:
    wid = _started(cfg, ws)
    work.submit_work(cfg, ws, WRITER, work_id=wid, publish_comment=False)
    _older_close(cfg, ws, wid)
    assert _status(cfg, ws, wid) == "done"


def test_a_closed_item_is_put_back_as_closed_where_a_deployment_is_required(
    cfg: paths.HarnessPaths, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wid = _started(cfg, ws)
    assert work.done_work(cfg, ws, WRITER, work_id=wid)["ok"]
    with work.open_db(cfg, ws, write=True) as db:
        db.execute(
            "UPDATE work_items SET colophon_key='DEMO-1',pending_sync_json='[]',synced=1"
        )
    (ws / ".harness.toml").write_text(REQUIRED)

    def signed_in(**_: object) -> colophon_tickets.ColophonStatus:
        return colophon_tickets.ColophonStatus(
            available=True, authenticated=True, tickets_enabled=True
        )

    def refused(*_: object, **__: object) -> None:
        raise colophon_tickets.TicketCallError("colophon_comment_failed", uncut="no")

    monkeypatch.setattr(colophon_tickets, "whoami", signed_in)
    monkeypatch.setattr(colophon_tickets, "comment_issue", refused)
    # Closed once more, and Colophon refuses the comment: the item stays what it was.
    with pytest.raises(colophon_tickets.TicketCallError):
        work.done_work(
            cfg, ws, WRITER, work_id=wid, unverified_close=True, unverified_reason="x"
        )
    assert _status(cfg, ws, wid) == "done"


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
    _started(cfg, ws)
    store, items = receipts.db_path(cfg, ws), work.db_path(cfg, ws)
    assert _rules(store) == set(receipts.RULES) and _rules(items) == set(work.RULES)
    assert harness_cli.main([*take_out, "--land-transition", "done"]) == 2
    assert "takes no other setting" in capsys.readouterr().err
    assert _rules(store) == set(receipts.RULES)
    assert harness_cli.main(take_out) == 0
    said = capsys.readouterr().out
    assert all(name in said for name in (*receipts.RULES, *work.RULES))
    assert "The next command of this version that writes puts them in again." in said
    # An older version then removes as it always did.
    assert _rules(store) == set() and _rules(items) == set()
    with closing(sqlite3.connect(store)) as db, db:
        db.execute(BY_DAYS[0], (950,))
    assert failed not in _runs(cfg, ws)
    with receipts.open_db(cfg, ws, write=True):
        pass
    assert _rules(store) == set(receipts.RULES)
