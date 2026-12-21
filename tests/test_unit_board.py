"""Git and store fixtures only. No live model or service required."""

import json
import subprocess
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


@pytest.mark.skipif(not Path("/dev/shm").is_dir(), reason="no swept scratch parent")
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
    assert not Path(marker.read_text().strip()).exists()


@pytest.mark.skipif(not Path("/dev/shm").is_dir(), reason="no swept scratch parent")
def test_killed_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import time

    from harness_core.processes import finish_group

    repo = init(tmp_path / "repo")
    git(repo, "branch", "branch")
    marker = shim(repo, monkeypatch, "exec sleep 30")
    deadline = time.monotonic() + 15
    with subprocess.Popen(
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
    ) as child:
        try:
            while (
                not marker.exists()
                and child.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.025)
            scratch = Path(marker.read_text().strip())
            assert scratch.parent == Path("/dev/shm") and scratch.is_dir()
        finally:
            finish_group(child)
    deadline = time.monotonic() + 8
    while scratch.exists() and time.monotonic() < deadline:
        time.sleep(0.025)
    assert not scratch.exists()


def test_no_scratch_keeps_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_core import parity

    repo = init(tmp_path / "repo")
    git(repo, "branch", "unit")
    original = parity.checked_path

    def missing(path: Path, *, allow_missing: bool = False) -> Path:
        if path == Path("/dev/shm"):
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
