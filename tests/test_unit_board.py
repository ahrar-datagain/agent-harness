"""Git and store fixtures only. No live model or service required."""

import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import paths

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")


def git(repo: Path, *args: str, data: str = "") -> str:
    from harness_core.leak import repository

    # Use the harness Git deadline and process-group teardown. Importing
    # 1,000 distinct refs can take over ten seconds on a busy filesystem.
    return repository.git(repo, *args, data=data.encode()).decode().strip()


def init(repo: Path) -> Path:
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Synthetic")
    git(repo, "config", "user.email", "synthetic@example.invalid")
    commit(repo, "start")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def commit(repo: Path, body: str) -> str:
    (repo / "a").write_text(body + "\n")
    git(repo, "add", "--", "a")
    git(repo, "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


def observe(
    root: Path, capsys: pytest.CaptureFixture[str], expected: int = 0
) -> dict[str, Any]:
    rc = harness_cli.main(["radar", "units", "--workspace", str(root), "--json"])
    out = capsys.readouterr().out
    assert rc == expected, out
    assert str(root) not in out
    report = json.loads(out)
    assert set(report) == {
        "schema",
        "observed_at",
        "repos",
        "units",
        "work_count",
        "waiting_tickets",
        "unknown_count",
        "unknowns",
        "run_sync_at",
    }
    assert report["schema"] == 1 and report["unknown_count"] == len(report["unknowns"])
    return report


def test_two_repos(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "space"
    first = init(root / "api")
    second = init(root / "web")
    for repo in (first, second):
        git(repo, "switch", "-qc", "topic")
        commit(repo, "topic")
        git(repo, "switch", "-q", "main")
    commit(first, "different")
    git(second, "update-ref", "refs/remotes/origin/main", "topic")
    before = {
        p: p.read_bytes()
        for repo in (first, second)
        for p in (repo / "a", repo / ".git/index", repo / ".git/HEAD")
    }
    objects = set((first / ".git/objects").rglob("*"))
    report = observe(root, capsys)
    api, web = report["units"]
    assert (
        api["repo"] == "api"
        and api["conflicts"] == ["a"]
        and api["merge"] == "conflict"
    )
    assert web["repo"] == "web" and web["merge"] == "clean" and web["branch"] == "topic"
    assert api["based_on_main"] is False and web["based_on_main"] is True
    assert report["repos"][1]["behind"] == 1
    assert all("thread" not in row for row in report["units"])
    assert all(p.read_bytes() == body for p, body in before.items())
    assert objects == set((first / ".git/objects").rglob("*"))
    assert not paths.resolve().state.exists()


def same_lines(root: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """Exercise the CLI and the actual inventory used by landing and cleanup."""
    from harness_core import parity

    report = observe(root, capsys)
    snapshot = parity.leftovers_snapshot(
        paths.resolve(), root, claims=[], lease_minutes=30
    )
    assert [r["remote"] for r in report["repos"]] == [
        r["line"].removeprefix(parity.REMOTE) if r["line"] else None
        for r in snapshot["repos"]
    ]
    return report


def test_qa_root_and_secondary_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import unit_board

    repo = init(tmp_path / "repo")
    git(repo, "remote", "add", "origin", str(tmp_path / "offline"))
    git(repo, "branch", "--set-upstream-to", "origin/main")
    git(repo, "switch", "-qc", "conflict")
    commit(repo, "other")
    git(repo, "switch", "-qc", "qa", "main")
    qa = commit(repo, "integration")
    git(repo, "update-ref", "refs/remotes/origin/qa", qa)
    git(repo, "update-ref", "refs/remotes/origin/main", qa)
    git(repo, "branch", "--set-upstream-to", "origin/qa")
    git(repo, "branch", "at-qa")
    git(repo, "branch", "production", "main")
    git(
        repo,
        "branch",
        "forward",
        git(repo, "commit-tree", "HEAD^{tree}", "-p", qa, "-m", "next"),
    )
    report = same_lines(repo, capsys)
    (header,) = report["repos"]
    assert header["main"] == "qa" and header["remote"] == "origin/qa"
    assert header["head"] == header["comparison_head"] == qa
    assert header["checkout"] == "clean" and header["behind"] == 0
    assert {line["branch"] for line in header["other_lines"]} == {"main", "production"}
    topics = {u["branch"]: u for u in report["units"]}
    assert set(topics) == {"at-qa", "forward", "conflict"}
    assert topics["at-qa"]["ahead"] == 0 and not topics["at-qa"]["fast_forward"]
    assert topics["forward"]["fast_forward"] and topics["forward"]["merge"] == "clean"
    assert topics["conflict"]["merge"] == "conflict"
    assert not topics["conflict"]["based_on_main"]
    assert not any(i["reason"] == "main_not_checked_out" for i in report["unknowns"])
    text = unit_board.render(report)
    assert "local qa" in text and "based on main" not in text and "fast-forward" in text


def diverged_qa(repo: Path) -> tuple[str, str]:
    git(repo, "remote", "add", "origin", str(repo.parent / "offline"))
    git(repo, "switch", "-qc", "qa")
    local = commit(repo, "local")
    git(repo, "branch", "applied-here")
    git(repo, "switch", "-qc", "forward", "main")
    commit(repo, "first")
    cached = commit(repo, "second")
    git(repo, "update-ref", "refs/remotes/origin/qa", cached)
    git(repo, "branch", "at-remote")
    commit(repo, "after")
    git(repo, "switch", "-qc", "conflict", "origin/qa^")
    commit(repo, "competing")
    git(repo, "switch", "-q", "qa")
    git(repo, "branch", "--set-upstream-to", "origin/qa")
    return local, cached


def test_diverged_root_preserves_comparison_and_local_bindings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import radar, unit_board, work

    repo = init(tmp_path / "repo")
    local, cached = diverged_qa(repo)
    cfg = paths.resolve()
    scope = {"repo": [dict(branch="qa", checkout=str(repo), commit=local)]}
    with work.open_db(cfg, repo, write=True) as db:
        db.execute(
            """INSERT INTO work_items(id,title,scope_json,thread_id,created_at,updated_at)
               VALUES('W','hidden',?,'writer',1,1)""",
            (json.dumps(scope),),
        )
    with radar.open_db(cfg, repo, write=True) as db:
        db.execute(
            "INSERT INTO meta(key,value) VALUES('last_apply:repo',?)",
            (json.dumps(["applied-here", local, local, ["applied-here"]]),),
        )
    report = same_lines(repo, capsys)
    (header,) = report["repos"]
    assert (header["ahead"], header["behind"]) == (1, 2)
    assert header["head"] == local and header["comparison_head"] == cached
    assert header["comparison_source"] == "cached"
    rows = {r.get("branch"): r for r in report["units"]}
    assert rows[None]["members"] == ["repo"] and rows[None]["work"][0]["id"] == "W"
    assert rows["applied-here"]["applied"]
    assert rows["at-remote"]["ahead"] == 0 and not rows["at-remote"]["fast_forward"]
    assert rows["forward"]["ahead"] == 1 and rows["forward"]["based_on_main"]
    assert rows["forward"]["fast_forward"] and rows["forward"]["merge"] == "clean"
    assert rows["conflict"]["merge"] == "conflict" and rows["conflict"][
        "conflicts"
    ] == ["a"]
    assert not rows["conflict"]["based_on_main"]
    assert not any(i["reason"] == "line_diverged" for i in report["unknowns"])
    (warning,) = header["warnings"]
    assert (
        warning["code"] == "line_diverged"
        and "--apply, wait until the root is reconciled" in warning["message"]
    )
    command = warning["next_command"]
    assert command == f"git rev-list --left-right --abbrev-commit {local}...{cached} --"
    assert sorted(s[0] for s in git(repo, *command.split()[1:]).splitlines()) == [
        "<",
        ">",
        ">",
    ]
    text = unit_board.render(report)
    assert "units measured against cached origin/qa" in text
    assert (
        text.index(warning["message"])
        < text.index(command)
        < text.index("fast-forward")
    )


def test_policy_and_cached_landing_tip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import unit_board

    root = tmp_path / "space"
    first = init(root / "one")
    second = init(root / "two")
    git(first, "switch", "-qc", "releases/next")
    local = git(first, "rev-parse", "HEAD")
    git(first, "switch", "-qc", "incoming")
    cached = commit(first, "incoming")
    git(first, "update-ref", "refs/remotes/upstream/releases/next", cached)
    git(first, "switch", "-qc", "topic", "releases/next")
    commit(first, "topic")
    git(first, "switch", "-q", "releases/next")
    git(second, "branch", "topic")
    (root / ".harness.toml").write_text(
        '[parity]\nline="origin/main"\n[parity.repos]\none="refs/remotes/upstream/releases/next"\n'
    )
    report = same_lines(root, capsys)
    one, two = report["repos"]
    assert one["main"] == "releases/next" and one["head"] == local
    assert one["behind"] == 1 and one["comparison_head"] == cached
    assert one["warnings"] == two["warnings"] == []
    assert two["main"] == "main" and two["remote"] == "origin/main"
    assert two["comparison_head"] == two["head"]
    topic = next(
        u for u in report["units"] if u["repo"] == "one" and u["branch"] == "topic"
    )
    assert topic["merge"] == "conflict" and not topic["based_on_main"]
    assert "cached upstream/releases/next" in unit_board.render(report)


@pytest.mark.parametrize(
    "state",
    [
        "topic",
        "detached",
        "untracked",
        "shallow",
        "unresolved",
        "no_line",
        "tracked_topic",
        "diverged",
        "remote_only",
    ],
)
def test_line_states(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    from harness_core import unit_board

    repo = init(tmp_path / "root")
    git(repo, "branch", "retained")
    if state in ("topic", "detached"):
        git(repo, "branch", "qa")
        git(repo, "update-ref", "refs/remotes/origin/qa", "HEAD")
        git(
            repo,
            "switch",
            "--detach" if state == "detached" else "-c",
            "HEAD" if state == "detached" else "topic",
        )
    elif state == "tracked_topic":
        git(repo, "remote", "add", "origin", str(tmp_path / "offline"))
        git(repo, "switch", "-qc", "feature")
        git(repo, "update-ref", "refs/remotes/origin/feature", "HEAD")
        git(repo, "branch", "--set-upstream-to", "origin/feature")
    elif state == "diverged":
        git(
            repo,
            "update-ref",
            "refs/remotes/origin/main",
            git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "remote"),
        )
        commit(repo, "local")
        git(repo, "switch", "-qc", "topic", "origin/main")
    elif state == "remote_only":
        git(repo, "switch", "-qc", "feature")
        git(repo, "update-ref", "refs/remotes/origin/qa", "HEAD")
    elif state == "shallow":
        (repo / ".git/shallow").write_text(git(repo, "rev-parse", "HEAD") + "\n")
    elif state == "unresolved":
        (repo / ".harness.toml").write_text('[parity]\nline="origin/unpublished"\n')
    else:
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        if state == "no_line":
            git(repo, "switch", "-qc", "topic")
    report = same_lines(repo, capsys)
    (header,) = report["repos"]
    unit = next(u for u in report["units"] if u["branch"] == "retained")
    reasons = {i["reason"] for i in report["unknowns"]}
    if state in ("topic", "detached"):
        assert header["main"] == "qa" and header["comparison_head"] == header["head"]
        assert any(u["checkout"] == "clean" for u in report["units"])
        assert ("root_detached" if state == "detached" else "root_on_topic") in reasons
        assert "fallback" in unit_board.render(report)
    elif state == "untracked":
        assert "tracking_unavailable" in reasons
        assert header["comparison_head"] == header["head"] and unit["ahead"] == 0
    elif state == "diverged":
        assert header["comparison_source"] == "fallback_cached"
        assert header["warnings"][0]["code"] == "line_diverged"
        assert "fallback" in header["warnings"][0]["message"]
        assert "line_diverged" not in reasons and unit["ahead"] == 0
    elif state == "remote_only":
        assert header["main"] is None and header["remote"] == "origin/qa"
        assert header["comparison_source"] == "fallback_cached" and unit["ahead"] == 0
    elif state == "tracked_topic":
        assert (
            header["remote"] == "origin/feature"
            and "tracking_unavailable" not in reasons
        )
        assert "root_on_topic" in reasons and header["comparison_head"] is None
        assert {u["branch"] for u in report["units"]} == {"retained", "feature"}
    else:
        assert header["comparison_head"] is None and unit["ahead"] is None
        assert unit["merge"] is None and unit["fast_forward"] is None
        assert {
            "shallow": "shallow_history",
            "unresolved": "invalid_remote_line",
            "no_line": "main_unavailable",
        }[state] in reasons


def test_missing_empty_and_unreadable_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import unit_board, work

    repo = init(tmp_path / "root")
    cfg = paths.resolve()
    missing = observe(repo, capsys)
    assert missing["work_count"] is None
    assert any(i["reason"] == "work_store_missing" for i in missing["unknowns"])
    assert "work items unknown" in unit_board.render(missing)
    assert not work.db_path(cfg, repo).exists()
    with work.open_db(cfg, repo, write=True):
        pass
    empty = observe(repo, capsys)
    assert empty["work_count"] == 0
    assert empty["waiting_tickets"] == []
    assert not any(i["field"] == "work" for i in empty["unknowns"])
    # A closed item can be waiting for its ticket without becoming active again.
    close = dict(
        op="land_v2", ref="123456abcdef", transition="done", body="hidden note"
    )
    with work.open_db(cfg, repo, write=True) as db:
        db.execute(
            """INSERT INTO work_items(id,title,status,thread_id,colophon_key,
               pending_sync_json,created_at,updated_at)
               VALUES('closed','Example','done','writer','DEMO-1',?,1,1)""",
            (json.dumps([close]),),
        )
    pending = observe(repo, capsys)
    assert pending["work_count"] == 0
    (notice,) = pending["waiting_tickets"]
    assert "DEMO-1 (done)" in notice and "writer" in notice
    assert (
        "waiting for the ticket service" in notice and "--settle 123456abcdef" in notice
    )
    assert "hidden note" not in notice and notice in unit_board.render(pending)
    work.db_path(cfg, repo).write_bytes(b"not sqlite")
    unreadable = observe(repo, capsys)
    assert unreadable["work_count"] is None
    assert any(i["reason"] == "work_unavailable" for i in unreadable["unknowns"])


def test_checkout_locations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from harness_core import unit_board

    root = tmp_path / "space"
    repo = init(root / "repo")
    inside = root / "areas" / "inside"
    outside = tmp_path / "never-display"
    git(repo, "worktree", "add", "-qb", "topic", str(inside))
    git(repo, "worktree", "add", "-q", "--detach", str(outside))
    (inside / "a").write_text("dirty")
    (outside / "a").write_text("dirty")
    report = observe(root, capsys)
    rows = {r["kind"]: r for r in report["units"]}
    assert rows["branch"]["location"] == "areas/inside"
    entries = git(repo, "worktree", "list", "--porcelain").split("\n\n")
    number = next(
        i
        for i, entry in enumerate(entries, 1)
        if entry.startswith(f"worktree {outside}\n")
    )
    assert rows["detached"]["location"] == number
    text = unit_board.render(report)
    assert "areas/inside" in text and f"worktree #{number}" in text
    assert "never-display" not in text + json.dumps(report)
    assert all(r["checkout"] == "dirty" for r in rows.values())


def test_secondary_line_keeps_checkout_and_bound_work(tmp_path: Path) -> None:
    from harness_core import radar, unit_board, work

    repo = init(tmp_path / "root")
    other = tmp_path / "outside-secondary"
    git(repo, "worktree", "add", "-qb", "production", str(other))
    (other / "a").write_text("dirty")
    cfg = paths.resolve()
    with work.open_db(cfg, repo, write=True) as db:
        db.execute("""INSERT INTO work_items(id,title,status,repo,branch,thread_id,created_at,updated_at)
            VALUES('W','hidden','submitted','root','production','writer',80,81)""")
    with radar.open_db(cfg, repo, write=True) as db:
        db.execute(
            """INSERT INTO claims(path,thread_id,claimed_at,updated_at,checkout)
            VALUES('a','peer',90,96,?), ('b','writer',90,96,?), ('c','writer',90,96,?)""",
            (str(other), str(other), str(repo)),
        )
    report = unit_board.observe(cfg, repo, now=100)
    (line,) = report["repos"][0]["other_lines"]
    assert line["branch"] == "production" and line["checkout"] == "dirty"
    assert line["location"] == 2 and "outside-secondary" not in json.dumps(report)
    # The writer's bound production work covers its claim there only.
    assert sorted(u["kind"] for u in report["units"]) == ["claim", "claim", "work"]
    assert report["work_count"] == 1
    assert not any(
        i["reason"] in ("scope_unresolved", "scope_unknown") for i in report["unknowns"]
    )


def stores(root: Path) -> None:
    import sqlite3
    from contextlib import closing

    from harness_core import radar, receipts, selection, selection_facts, t3_runs, work

    cfg = paths.resolve()
    with (
        radar.open_db(cfg, root, write=True),
        work.open_db(cfg, root, write=True),
        receipts.open_db(cfg, root, write=True),
    ):
        pass
    host = cfg.home / ".t3" / "userdata"
    host.mkdir(parents=True)
    (host / "statev2.sqlite").touch()
    salt = b"synthetic"
    path = selection.db_path()
    with closing(sqlite3.connect(path)) as db:
        path.chmod(0o600)
        db.executescript("""
        PRAGMA user_version=1;
        CREATE TABLE state(host TEXT,salt BLOB,pending INTEGER,synced REAL);
        CREATE TABLE runs(run_id TEXT PRIMARY KEY,thread_id TEXT,ordinal INTEGER,instance TEXT,line TEXT,status TEXT,
             requested_at REAL,started_at REAL,completed_at REAL,verify_clean INTEGER);
        CREATE INDEX adjacent ON runs(thread_id,ordinal);
        CREATE TABLE run_facts(signal TEXT,link TEXT,run_id TEXT,verdict TEXT,PRIMARY KEY(signal,link));
        CREATE INDEX evidence_run ON run_facts(run_id,signal);
        CREATE TABLE fact_cursor(shard TEXT);
        INSERT INTO runs VALUES ('earlier','writer-private',1,'local','first','completed',75,76,87,1),
          ('recent','writer-private',2,'local','next','running',88,90,NULL,NULL),
          ('outside','never-visible',3,'hidden','unrelated','running',91,95,NULL,NULL);
        """)
        db.execute("ALTER TABLE runs ADD COLUMN workspace_hash TEXT")
        db.execute("UPDATE runs SET workspace_hash='first-scope'")
        db.execute(
            "INSERT INTO state VALUES(?,?,0,100)", (t3_runs.source_id(salt), salt)
        )
        db.execute(
            "INSERT INTO run_facts VALUES('verify',?,'earlier',NULL)",
            (selection_facts.link_key("v1"),),
        )
        db.commit()


def attempt(
    root: Path, repo: str, tree: str, *, passed: bool = True, identifier: str = "v1"
) -> None:
    from harness_core import receipts

    with receipts.open_db(paths.resolve(), root, write=True) as db:
        step = dict(
            name="pytest-mapped",
            ok=passed,
            status="passed" if passed else "failed",
            plan_hash="recorded",
        )
        db.execute(
            """INSERT INTO receipts(receipt_id,repo,tree_sha,thread_id,targets_hash,policy_hash,files_digest,
            created_at,steps_json,ok,run_tests) VALUES(?,?,?,'writer-private','targets','policy','digest',85,?,?,1)""",
            (identifier, repo, tree, json.dumps([step]), int(passed)),
        )


def test_scoped_evidence(tmp_path: Path) -> None:
    from harness_core import radar, unit_board, work

    repo = init(tmp_path / "repo")
    git(repo, "switch", "-qc", "branch")
    prior = commit(repo, "v1")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    stores(repo)
    cfg = paths.resolve()
    attempt(repo, "repo", tree)
    with work.open_db(cfg, repo, write=True) as db:
        db.execute("""INSERT INTO work_items(id,title,status,repo,branch,thread_id,created_at,updated_at)
            VALUES('W','not-displayed','submitted','repo','branch','writer-private',80,81),
                  ('X','not-displayed','in_progress','','','',80,81)""")
    with radar.open_db(cfg, repo, write=True) as db:
        db.execute(
            """INSERT INTO claims(path,thread_id,claimed_at,updated_at,checkout)
          VALUES('a','peer',90,96,?), ('b','peer',90,91,?)""",
            (str(repo), str(repo)),
        )
    git(repo, "switch", "-q", "main")
    report = unit_board.observe(cfg, repo, now=100)
    assert report["work_count"] == 2
    assert "writer-private" not in json.dumps(report)
    assert "not-displayed" not in json.dumps(report)
    assert "unrelated" not in json.dumps(report)
    topics = {r["kind"]: r for r in report["units"]}
    row = topics["branch"]
    assert row["work"][0]["id"] == "W"
    assert (
        row["receipts"][0]["tests_passed"] and row["receipts"][0]["match"] == "exact"
    ), report
    assert row["thread"]["line"] == "next" and row["verify_run"]["line"] == "first"
    assert topics["claim"]["claimed_paths"] == 2 and topics["claim"]["age_seconds"] == 4
    assert topics["work"]["work"][0]["id"] == "X"
    attempt(repo, "repo", tree, identifier="v2", passed=False)
    git(repo, "switch", "-q", "branch")
    commit(repo, "v2")
    after = unit_board.observe(cfg, repo, now=101)
    latest = next(r for r in after["units"] if r["kind"] == "branch")["receipts"][0]
    assert latest["match"] == "older" and latest["commit"] == prior and not latest["ok"]
    assert "older fail" in unit_board.render(after)


def test_shared_work_and_claims(tmp_path: Path) -> None:
    from harness_core import radar, unit_board, work

    root = tmp_path / "space"
    first = init(root / "one")
    second = init(root / "two")
    for repo in (first, second):
        git(repo, "branch", "same")
    stores(root)
    attempt(root, "two", git(second, "rev-parse", "HEAD^{tree}"))
    cfg = paths.resolve()
    scope = {
        repo.name: [dict(branch="same", checkout=str(repo), commit="")]
        for repo in (first, second)
    }
    with work.open_db(cfg, root, write=True) as db:
        db.execute(
            """INSERT INTO work_items(id,title,scope_json,thread_id,created_at,updated_at)
            VALUES('shared','hidden',?,'worker',1,1)""",
            (json.dumps(scope),),
        )
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(
            """INSERT INTO claims(path,thread_id,claimed_at,updated_at,checkout)
        VALUES('two/file','writer-private',90,99,?),('one/file','expired',1,1,?)""",
            (str(root), str(root)),
        )
    report = unit_board.observe(cfg, root, now=14498)
    assert report["work_count"] == 1
    assert len(report["units"]) == 3, report
    assert [r["work"][0]["id"] for r in report["units"] if r["kind"] == "branch"] == [
        "shared",
        "shared",
    ]
    row = next(r for r in report["units"] if r["kind"] == "claim")
    assert row["repo"] == "two" and row["thread"]["line"] == "next"


def test_legacy_and_additive(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from harness_core import unit_board, work

    root = init(tmp_path / "root")
    git(root, "branch", "topic")
    cfg = paths.resolve()
    path = work.db_path(cfg, root)
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""CREATE TABLE work_items(id TEXT,thread_id TEXT,status TEXT,repo TEXT,branch TEXT);
           INSERT INTO work_items VALUES('legacy','owner','submitted','root','topic');""")
        before = unit_board.observe(cfg, root)
        assert before["work_count"] == 1
        assert before["units"][0]["work"][0]["id"] == "legacy"
        db.execute("ALTER TABLE work_items ADD COLUMN extra TEXT")
        assert unit_board.observe(cfg, root)["units"] == before["units"]
        assert len(db.execute("PRAGMA table_info(work_items)").fetchall()) == 6


def test_registration_states(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from shutil import rmtree

    repo = init(tmp_path / "root")
    gone = tmp_path / "gone"
    git(repo, "worktree", "add", "--quiet", "-b", "lost", str(gone))
    rmtree(gone)
    git(repo, "worktree", "add", "--quiet", "--detach", str(tmp_path / "detached"))
    report = observe(repo, capsys)
    assert {u["kind"] for u in report["units"]} == {"branch", "detached"}
    assert (
        next(u for u in report["units"] if u["branch"] == "lost")["checkout"]
        == "missing"
    )
    assert not gone.exists()
    assert any(r["reason"] == "folder_missing" for r in report["unknowns"])


def test_fatal_and_check_usage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not observe(tmp_path, capsys, 1)["repos"]
    assert harness_cli.main(["radar", "--check", "units"]) == 2


def test_cherry_pick(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = init(tmp_path / "root")
    git(repo, "switch", "-qc", "source")
    source = commit(repo, "patch")
    git(repo, "switch", "-q", "main")
    (repo / "other").write_text("another change")
    git(repo, "add", "other")
    git(repo, "commit", "-qm", "intervening")
    git(repo, "cherry-pick", source)
    unit = observe(repo, capsys)["units"][0]
    assert unit["patch_equivalent"] and unit["ahead"] == 1 and unit["merge"] == "clean"


def shim(repo: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    import os
    from shutil import which

    script = repo.parent / "git"
    marker = repo.parent / "preview-marker"
    monkeypatch.setenv("REAL_GIT", str(which("git")))
    monkeypatch.setenv("MARKER", str(marker))
    script.write_text(
        """#!/bin/sh
if test -n "$GIT_OBJECT_DIRECTORY"; then
  echo "$GIT_OBJECT_DIRECTORY" > "$MARKER"
"""
        + body
        + """
fi
exec "$REAL_GIT" "$@"
"""
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", str(script.parent) + os.pathsep + os.environ["PATH"])
    return marker


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("exit 128", "merge_failed"),
        ("printf '1\\000incomplete\\000\\000'; exit 0", "merge_malformed"),
        ("exec sleep 20", "merge_timeout"),
        ('exec "$REAL_GIT" "$@"', ""),
    ],
)
def test_preview_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, error: str
) -> None:
    from harness_core import merge_preview

    repo = init(tmp_path / "repo")
    tip = git(repo, "rev-parse", "HEAD")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(merge_preview, "SCRATCH_ROOT", scratch)
    marker = shim(repo, monkeypatch, body)
    (preview,) = merge_preview.previews(
        repo,
        tip,
        [tip],
        workspace=repo,
        timeout=0.5 if error == "merge_timeout" else 10,
    )
    assert preview.error == error
    assert bool(preview.tree) == (not error)
    # A timeout can kill the shim before it finishes writing the marker.
    # Check the parent's contents even when the child never reported its path.
    assert not list(scratch.iterdir())
    if error != "merge_timeout":
        assert Path(marker.read_text().strip()).parent == scratch


def test_a_group_that_has_ended_is_no_failure_on_a_mac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS answers EPERM for it, where Linux says that there is no such process."""
    import os
    import sys

    from harness_core import _preview_worker

    def ended(_group: int, _signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "killpg", ended)
    asked = ["worker", str(os.getppid()), "workspace", "10", str(tmp_path), "version"]
    monkeypatch.setattr(sys, "argv", asked)
    before = signal.getsignal(signal.SIGTERM)
    try:
        assert _preview_worker.main() == 0
    finally:
        signal.signal(signal.SIGTERM, before)
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not Path("/dev/shm").is_dir(), reason="no swept scratch parent")
@pytest.mark.parametrize("interrupt", [signal.SIGKILL, signal.SIGTERM, signal.SIGINT])
def test_killed_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: int
) -> None:
    import os
    import shutil
    import sys
    import time
    from contextlib import suppress

    from harness_core.processes import finish_group

    repo = init(tmp_path / "repo")
    git(repo, "branch", "branch")
    # Hold a real merge-tree open on stdin until the supervisor stops it.
    marker = shim(
        repo,
        monkeypatch,
        'echo "$$ $PPID" > "$MARKER.pid"\n'
        'GIT_TRACE="$MARKER.started" exec "$REAL_GIT" "$@" < "$MARKER.pipe"',
    )
    pid_file = marker.with_suffix(".pid")
    started = marker.with_suffix(".started")
    pipe = marker.with_suffix(".pipe")
    os.mkfifo(pipe)
    # Allow for CLI startup and the Git inventory on a busy machine.
    # The cleanup deadline starts separately after killing the caller.
    deadline = time.monotonic() + 45
    with (
        pipe.open("r+b", buffering=0),
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "harness_cli",
                "radar",
                "units",
                "--workspace",
                str(repo),
            ],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as child,
    ):
        try:
            while (
                (not started.exists() or not started.stat().st_size)
                and child.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.025)
            assert child.poll() is None and started.exists() and started.stat().st_size
            scratch = Path(marker.read_text().strip())
            assert scratch.parent == Path("/dev/shm") and scratch.is_dir()
            git_pid, worker_pid = map(int, pid_file.read_text().split())
            assert os.getpgid(git_pid) == git_pid
            child.send_signal(interrupt)
            code = child.wait(timeout=12)
            assert code == (130 if interrupt == signal.SIGINT else -interrupt)
            if interrupt == signal.SIGINT:
                # The CLI must reap its cleanup owner before returning.
                with pytest.raises(ProcessLookupError):
                    os.kill(worker_pid, 0)
            deadline = time.monotonic() + 8
            while scratch.exists() and time.monotonic() < deadline:
                time.sleep(0.025)
            with pytest.raises(ProcessLookupError):
                os.killpg(git_pid, 0)
            assert not scratch.exists()
        except BaseException:
            # A failing teardown regression must not orphan the test Git.
            if pid_file.exists() and pid_file.stat().st_size:
                with suppress(ProcessLookupError):
                    os.killpg(int(pid_file.read_text().split()[0]), signal.SIGKILL)
                folder = Path(marker.read_text().strip())
                if (
                    folder.parent == Path("/dev/shm")
                    and f"-preview-{child.pid}-" in folder.name
                ):
                    with suppress(FileNotFoundError):
                        shutil.rmtree(folder)
            raise
        finally:
            finish_group(child)


def test_no_scratch_keeps_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import merge_preview, parity

    repo = init(tmp_path / "repo")
    git(repo, "branch", "unit")
    original = parity.checked_path

    def missing(path: Path, *, allow_missing: bool = False) -> Path:
        if path == merge_preview.scratch_root():
            raise FileNotFoundError
        return original(path, allow_missing=allow_missing)

    monkeypatch.setattr(parity, "checked_path", missing)
    result = observe(repo, capsys)
    assert result["units"][0]["merge"] is None
    assert (
        result["units"][0]["ahead"] == 0 and result["repos"][0]["checkout"] == "clean"
    )
    assert any(i["reason"] == "scratch_unavailable" for i in result["unknowns"])


def test_merge_framing() -> None:
    from harness_core import merge_preview

    tree = b"f" * 40
    ok = b"1\0" + tree + b"\0\0"
    conflict = b"0\0" + tree + b"\0a\nb\0\0"
    rows = merge_preview.parse_previews(conflict + ok, 2)
    assert (
        rows[0].conflicts == ("a\nb",)
        and not rows[0].tree
        and rows[1].tree == tree.decode()
    )
    assert not merge_preview.parse_previews(b"0\0" + tree + b"\0\0", 1)[0].tree
    for raw in (
        ok,
        ok + ok[:-1],
        ok + ok + ok,
        ok + b"2\0" + tree + b"\0\0",
        ok + conflict.replace(b"0\0", b"1\0", 1),
    ):
        with pytest.raises(ValueError):
            merge_preview.parse_previews(raw, 2)


def test_json_summarizes_history(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = init(tmp_path / "repo")
    base = git(repo, "rev-parse", "main")
    sizes: list[int] = []
    for depth in (2, 400):
        data = "".join(
            "commit refs/heads/topic\n"
            "committer Fixture <fixture@example.invalid> 1700000000 +0000\ndata 3\nnew\n"
            + (f"from {base}\n" if i == 0 else "")
            + f"M 100644 inline a\ndata {len(str(i))}\n{i}\n\n"
            for i in range(depth)
        )
        git(repo, "fast-import", "--quiet", data=data)
        report = observe(repo, capsys)
        (unit,) = report["units"]
        assert report["repos"][0]["head"] == base
        assert unit["tip"] == git(repo, "rev-parse", "topic")
        assert unit["tree"] == git(repo, "rev-parse", "topic^{tree}")
        assert unit["ahead"] == depth and unit["based_on_main"]
        sizes.append(len(json.dumps(report)))
    # Only the two extra digits in the ahead count grow with this history.
    assert sizes[1] == sizes[0] + 2


def populate(repo: Path, count: int) -> None:
    base = git(repo, "rev-parse", "main^")
    data = "".join(
        f"commit refs/heads/u{i}\ncommitter Fixture <fixture@example.invalid> 1700000000 +0000\ndata 3\nnew\nfrom {base}\nM 100644 inline a\ndata {len(str(i))}\n{i}\n\n"
        for i in range(count)
    )
    git(repo, "fast-import", "--quiet", data=data)


@pytest.mark.skipif(not Path("/dev/shm").is_dir(), reason="no swept scratch parent")
def test_bulk_units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3
    import time
    from unittest.mock import patch

    from harness_core import unit_board

    counts: list[tuple[int, int, int]] = []
    for n in (1, 100, 1000):
        with monkeypatch.context() as mp:
            root = tmp_path / str(n)
            mp.setenv("HOME", str(root / "home"))
            repo = init(root / "repo")
            commit(repo, "main")
            populate(repo, n)
            stores(repo)
            marker = shim(
                repo,
                mp,
                """  "$REAL_GIT" "$@" || exit $?
  du -sk "$GIT_OBJECT_DIRECTORY" | cut -f1 >> "$MARKER"
  exit 0""",
            )
            calls: list[int] = []
            connect = sqlite3.connect

            def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                db = connect(*args, **kwargs)
                db.set_trace_callback(lambda _: calls.append(1))
                return db

            start = time.monotonic()
            with (
                patch("subprocess.Popen", wraps=subprocess.Popen) as proc,
                patch("sqlite3.connect", side_effect=traced) as dbs,
            ):
                board = unit_board.observe(paths.resolve(), repo)
                counts.append((proc.call_count, dbs.call_count, len(calls)))
            elapsed = time.monotonic() - start
            assert len(board["units"]) == n
            assert all(
                row["merge"] == "conflict" and row["conflicts"] == ["a"]
                for row in board["units"]
            ), board["unknowns"][:2]
            scratch, kib = marker.read_text().splitlines()
            assert not Path(scratch).exists()
            print(n, counts[-1], round(elapsed * 1000), kib)
    assert len(set(counts)) == 1 and counts[0][1] == 4


def test_terminal_evidence_and_unavailable_store(tmp_path: Path) -> None:
    from harness_core import selection, unit_board, work

    repo = init(tmp_path / "repo")
    git(repo, "switch", "-qc", "feature")
    commit(repo, "feature")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    git(repo, "switch", "-q", "main")
    cfg = paths.resolve()
    stores(repo)
    attempt(repo, "repo", tree)
    with work.open_db(cfg, repo, write=True) as db:
        db.execute(
            """INSERT INTO work_items(id,title,status,repo,branch,thread_id,last_tree_sha,created_at,updated_at)
            VALUES('closed','hidden','landed','repo','feature','writer-private',?,1,2)""",
            (tree,),
        )
    report = unit_board.observe(cfg, repo)
    assert report["units"][0]["work"][0]["status"] == "landed"
    selection.db_path().chmod(0o644)
    report = unit_board.observe(cfg, repo)
    assert any(i["reason"] == "selection_unsafe" for i in report["unknowns"])
    assert "thread" not in report["units"][0]
    assert selection.db_path().stat().st_mode & 0o777 == 0o644


def test_standalone_preview_refuses_inherited_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import patch

    from harness_core import merge_preview, parity
    from harness_core.errors import HarnessError

    repo = init(tmp_path / "repo")
    tip = git(repo, "rev-parse", "HEAD")
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        with (
            monkeypatch.context() as mp,
            patch(
                "subprocess.Popen", side_effect=AssertionError("unexpected Git launch")
            ) as launch,
        ):
            mp.setenv(key, "")
            with pytest.raises(HarnessError, match="parity_ambiguous_environment"):
                parity.read(repo, "rev-parse", "HEAD")
            for workspace in (repo, None):
                (result,) = merge_preview.previews(
                    repo, tip, [tip], workspace=workspace
                )
                assert (
                    result.error == "parity_ambiguous_environment" and not result.tree
                )
            launch.assert_not_called()


@pytest.mark.skipif(not Path("/dev/shm").is_dir(), reason="no swept scratch parent")
def test_preview_linked_common_objects_and_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import merge_preview

    repo = init(tmp_path / "repo")
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "topic", str(linked))
    tip = commit(linked, "topic")
    base = git(repo, "rev-parse", "HEAD")
    expected = git(linked, "rev-parse", "HEAD^{tree}")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path / "outside"))
    monkeypatch.setenv("EXPECTED_PARENT", str(tmp_path))
    marker = shim(
        linked,
        monkeypatch,
        '''  test "$GIT_CEILING_DIRECTORIES" = "$EXPECTED_PARENT" || exit 99
  exec "$REAL_GIT" "$@"''',
    )
    (result,) = merge_preview.previews(linked, base, [tip], workspace=linked)
    assert result.tree == expected and not result.error
    assert not Path(marker.read_text().strip()).exists()
    (repo / ".git" / "objects").rename(tmp_path / "moved-objects")
    (result,) = merge_preview.previews(linked, base, [tip], workspace=linked)
    assert result.error == "object_directory_missing" and not result.tree


@pytest.mark.skipif(not Path("/dev/shm").is_dir(), reason="no swept scratch parent")
def test_a_comparison_runs_in_the_version_that_asked_for_it(tmp_path: Path) -> None:
    """The one that is installed can be another, and isolated Python finds only that."""
    from harness_core import merge_preview

    repo, seen = init(tmp_path / "repo"), tmp_path / "seen"
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-qc", "topic")
    tip = commit(repo, "topic")
    own = tmp_path / "own/harness_core"
    shutil.copytree(
        Path(merge_preview.__file__).parent,
        own,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    with (own / "merge_preview.py").open("a") as copy:
        copy.write('    Path(os.environ["SEEN"]).write_text(__file__)\n')
    asks = """
import sys
from pathlib import Path
from harness_core.merge_preview import Merge, compare
repo, base, tip = sys.argv[1:]
(result,) = compare(Path(repo), [Merge(base, tip, (base,))], Path(repo))
print([result.error, *result.changes])
"""
    done = subprocess.run(
        [sys.executable, "-c", asks, str(repo), base, tip],
        env={**os.environ, "PYTHONPATH": str(own.parent), "SEEN": str(seen)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert seen.read_text() == str(own / "merge_preview.py")
    changed = git(repo, "diff", "--name-only", base, tip).splitlines()
    assert done.stdout.strip() == str(["", *changed])


@pytest.mark.parametrize("source", ["count", "global", "config_only"])
def test_preview_effective_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from harness_core import merge_preview, parity, paths, unit_board

    repo = init(tmp_path / "repo")
    git(repo, "branch", "topic")
    tip = git(repo, "rev-parse", "HEAD")
    prior = merge_preview.GitControls(repo)
    if source == "count":
        monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "merge.fixture.driver")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
        monkeypatch.setenv("GIT_CONFIG_KEY_1", "filter.fixture.clean")
        monkeypatch.setenv("GIT_CONFIG_VALUE_1", "cat")
    else:
        config = tmp_path / "global"
        config.write_text(
            '[merge "fixture"]\n  driver = false\n[filter "fixture"]\n  clean = cat\n'
        )
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        if source == "config_only":
            monkeypatch.setenv("GIT_CONFIG", "/dev/null")
    keys = parity.read(repo, "config", "--name-only", "--null", "--list").split(b"\0")
    assert b"merge.fixture.driver" in keys and b"filter.fixture.clean" in keys
    controls = merge_preview.GitControls(repo)
    assert controls.external_driver and "filter.fixture.clean=" in controls.filters
    assert (
        merge_preview.previews(repo, tip, [tip], workspace=repo, controls=prior)[
            0
        ].error
        == "external_merge_driver"
    )
    report = unit_board.observe(paths.resolve(), repo)
    assert report["units"][0]["merge"] is None
    assert any(i["reason"] == "external_merge_driver" for i in report["unknowns"])
    for workspace in (repo, None):
        (result,) = merge_preview.previews(repo, tip, [tip], workspace=workspace)
        assert result.error == "external_merge_driver" and not result.tree


def test_latest_run_scoped_to_workspace_receipt(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from harness_core import selection, selection_facts, unit_board

    first = init(tmp_path / "left" / "repo")
    second = init(tmp_path / "right" / "repo")
    for repo in (first, second):
        git(repo, "branch", "unit")
    stores(first)
    attempt(first, "repo", git(first, "rev-parse", "HEAD^{tree}"))
    attempt(
        second, "repo", git(second, "rev-parse", "HEAD^{tree}"), identifier="foreign"
    )
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("""INSERT INTO runs VALUES ('alien','writer-private',3,'foreign','other-scope','failed',
                     102,104,108,0,'second-scope')""")
        db.execute(
            "INSERT INTO run_facts VALUES ('verify',?,'alien',NULL)",
            (selection_facts.link_key("foreign"),),
        )
        db.commit()
    cfg = paths.resolve()
    local = unit_board.observe(cfg, first, now=109)
    other = unit_board.observe(cfg, second, now=109)
    assert local["units"][0]["verify_run"]["line"] == "first"
    assert local["units"][0]["thread"]["line"] == "next", local["units"][0]["thread"]
    assert other["units"][0]["thread"]["line"] == "other-scope"
    assert "other-scope" not in json.dumps(local) + unit_board.render(local)
    assert "first-scope" not in json.dumps(local)
    assert "next" not in json.dumps(other)


def test_later_failure_and_rewound_work_link(tmp_path: Path) -> None:
    from harness_core import unit_board, work

    repo = init(tmp_path / "repo")
    git(repo, "switch", "-qc", "feature")
    commit(repo, "feature")
    tip = git(repo, "rev-parse", "HEAD^{tree}")
    git(repo, "switch", "-q", "main")
    cfg = paths.resolve()
    stores(repo)
    attempt(repo, "repo", tip)
    with work.open_db(cfg, repo, write=True) as db:
        db.execute(
            """INSERT INTO work_items(id,title,status,repo,branch,thread_id,created_at,updated_at,last_receipt_id,last_tree_sha)
            VALUES('W','never-render','submitted','repo','feature','writer-private',80,81,'v1',?)""",
            (tip,),
        )

    def read() -> dict[str, Any]:
        return unit_board.observe(cfg, repo, now=100)

    assert read()["units"][0]["receipts"][0]["ok"]
    attempt(repo, "repo", tip, identifier="v2", passed=False)
    result = read()["units"][0]["receipts"]
    assert len(result) == 1 and result[0]["match"] == "exact" and not result[0]["ok"]
    # A second branch keeps the old tree in the keyed lookup. Its newer
    # failed attempt must not remove the first unit's explicit work pointer.
    git(repo, "branch", "retained", "feature")
    git(repo, "update-ref", "refs/heads/feature", "main")
    after = read()
    assert after["units"][0]["receipts"][0]["match"] == "different"
    assert not after["units"][1]["receipts"][0]["ok"]
    assert not any(i["reason"] == "component_unknown" for i in after["unknowns"])
    assert any(i["reason"] == "linked_tree_differs" for i in after["unknowns"])


@pytest.mark.parametrize("event", ["moved", "unreadable", "failed_initial"])
def test_changed_pin_keeps_captured_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    from harness_core import parity, radar, unit_board

    root = tmp_path / "space"
    first = init(root / "left" / "lib")
    second = init(root / "right" / "lib")
    for repo in (first, second):
        git(repo, "switch", "-qc", "feature")
        commit(repo, "feature")
        git(repo, "switch", "-q", "main")
        attempt(
            root,
            repo.relative_to(root).as_posix(),
            git(repo, "rev-parse", "feature^{tree}"),
            identifier=repo.parent.name,
        )

    # Discovery currently stops at direct children. Exercise deeper canonical
    # keys here without changing the product's discovery policy.
    def members(_root: Path) -> list[Path]:
        return [first, second]

    monkeypatch.setattr(radar, "discover_repos", members)
    read = parity.ref_inventory
    pins = 0

    def move(
        repo: Path, inventory: bytes | None = None, **named: Any
    ) -> tuple[dict[str, str], dict[str, str]]:
        nonlocal pins
        if repo == first:
            pins += 1
            if (event == "failed_initial" and pins == 1) or (
                event == "unreadable" and pins == 2
            ):
                raise OSError
            if pins == 2:
                git(repo, "update-ref", "refs/heads/feature", "main")
        return read(repo, inventory, **named)

    monkeypatch.setattr(parity, "ref_inventory", move)
    report = unit_board.observe(paths.resolve(), root)
    assert [i["scope"] for i in report["unknowns"] if i["field"] == "inventory"] == [
        "repo/left/lib"
    ]
    unchanged = next(r for r in report["units"] if r["repo"] == "right/lib")
    assert unchanged["ahead"] == 1 and unchanged["receipts"][0]["match"] == "exact"
    if event != "failed_initial":
        changed = next(r for r in report["units"] if r["repo"] == "left/lib")
        assert (
            changed["merge"] is None
            and changed["ahead"] is None
            and changed["fast_forward"] is None
            and report["repos"][0]["comparison_head"] is None
            and changed["receipts"] == []
        )


def test_unlinked_claim_never_uses_global_thread_id(tmp_path: Path) -> None:
    from harness_core import radar, unit_board

    root = init(tmp_path / "repo")
    stores(root)
    cfg = paths.resolve()
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(
            """INSERT INTO claims(path,thread_id,claimed_at,updated_at,checkout)
        VALUES('a','writer-private',90,99,?)""",
            (str(root),),
        )
    report = unit_board.observe(cfg, root, now=100)
    row = report["units"][0]
    assert row["kind"] == "claim" and row["thread"]["role"] == "claimant"
    assert set(row["thread"]) == {"ref", "role"}
    assert any(i["reason"] == "run_scope_unproven" for i in report["unknowns"])


@pytest.mark.parametrize("count", [1, 1000])
def test_one_lookup_per_distinct_participant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    import sqlite3

    from harness_core import unit_board, work

    root = init(tmp_path / "repo")
    cfg = paths.resolve()
    git(
        root,
        "update-ref",
        "--stdin",
        data="".join(f"update refs/heads/topic{i} HEAD\n" for i in range(count)),
    )
    tree = git(root, "rev-parse", "HEAD^{tree}")
    attempt(root, "repo", tree)
    with work.open_db(cfg, root, write=True) as db:
        db.execute(
            """WITH RECURSIVE n(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM n WHERE i+1<?)
            INSERT INTO work_items(id,thread_id,repo,branch,last_tree_sha,status,title,created_at,updated_at)
            SELECT 'w'||i,'writer-private','repo','topic'||i,'unused','in_progress','fixture',1,1 FROM n""",
            (count,),
        )
        db.execute(
            """INSERT INTO work_items(id,thread_id,repo,branch,last_tree_sha,status,title,created_at,updated_at)
            VALUES('closed','writer-private','repo','topic0',?,'landed','fixture',1,1)""",
            (tree,),
        )
    steps: list[int] = []
    statements: list[str] = []
    connect = sqlite3.connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        if str(work.db_path(cfg, root)) in str(args[0]):
            db.set_trace_callback(statements.append)
            db.set_progress_handler(lambda: steps.append(1), 100)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    board = unit_board.observe(cfg, root)
    assert board["work_count"] == count + 1 and len(board["units"]) == count
    assert {w["id"] for w in board["units"][0]["work"]} == {"w0", "closed"}
    # One active read, one terminal evidence read and one ordered pending queue
    # read at either size. Closed tickets can be waiting without a matching tip.
    reads = [q for q in statements if "work_items" in q and "SELECT" in q]
    assert len(reads) == 3
    assert sum("json_each(w.pending_sync_json)" in q for q in reads) == 1
    assert 0 < len(steps) < 10000


def test_scratch_missing_between_preflight_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import merge_preview, unit_board

    root = init(tmp_path / "repo")
    git(root, "branch", "unit")
    scratch = tmp_path / "swept"
    scratch.mkdir()
    monkeypatch.setattr(merge_preview, "SCRATCH_ROOT", scratch)
    popen = subprocess.Popen

    def race(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        if any(str(arg).endswith("_preview_worker.py") for arg in args[0]):
            scratch.rmdir()
        return popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", race)
    result = unit_board.observe(paths.resolve(), root)
    assert result["units"][0]["merge"] is None
    assert any(i["reason"] == "scratch_missing" for i in result["unknowns"])
    assert "scratch directory is missing" in unit_board.render(result)


def test_unproven_or_competing_workspace_hashes(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    from harness_core import selection, selection_facts

    root = init(tmp_path / "repo")
    stores(root)
    with closing(sqlite3.connect(selection.db_path())) as db:
        db.execute("""INSERT INTO runs VALUES ('alien','writer-private',3,'foreign','other-scope','failed',
                     102,104,108,0,'second-scope')""")
        db.execute(
            "INSERT INTO run_facts VALUES ('verify',?,'alien',NULL)",
            (selection_facts.link_key("foreign"),),
        )
        db.commit()
        threads = {"writer-private"}
        _, latest, observed, _ = selection.read_unit_runs(
            threads, {("verify", "v1"), ("verify", "foreign")}
        )
        assert latest == {} and len(observed) == 2
        db.execute("UPDATE runs SET workspace_hash=NULL WHERE run_id='earlier'")
        db.commit()
        _, latest, observed, _ = selection.read_unit_runs(threads, {("verify", "v1")})
        assert latest == {} and observed["verify", "v1"]["line"] == "first"


def test_preview_directory_disappears_during_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core import merge_preview, unit_board

    root = init(tmp_path / "repo")
    git(root, "branch", "unit")
    scratch = tmp_path / "isolated"
    scratch.mkdir()
    monkeypatch.setattr(merge_preview, "SCRATCH_ROOT", scratch)
    # Even successful Git output must not survive the loss of the private
    # directory before the worker can finish its observation.
    shim(
        root,
        monkeypatch,
        """  "$REAL_GIT" "$@" || exit $?
  rmdir "$GIT_OBJECT_DIRECTORY" || exit 1
  exit 0""",
    )
    result = unit_board.observe(paths.resolve(), root)
    assert result["units"][0]["merge"] is None
    assert any(i["reason"] == "scratch_unavailable" for i in result["unknowns"])
    assert not list(scratch.iterdir())
