"""A landing that was not finished, and the same landing typed again.

Git says whether the root holds a commit. The record says only which commit a source
became. Everything here follows from these two.
"""

import json
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import (
    land,
    landings,
    locks,
    parity,
    paths,
    radar,
    unit_board,
    work,
)
from harness_core.errors import HarnessError, value_free_main

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LINE = "refs/remotes/origin/main"
ACTOR = radar.Actor("writer", "codex", True)


def git(repo: Path, *args: str, data: str = "") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=data,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout.strip()


def commit(repo: Path, path: str, value: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(value + "\n")
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", f"{path} {value}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    return paths.resolve()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A root checkout on `main` that is level with its line, and `topic` checked out beside it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "user@example.org")
    git(repo, "config", "user.name", "Writer")
    git(repo, "remote", "add", "origin", str(tmp_path / "offline"))
    commit(repo, "a", "initial")
    git(repo, "update-ref", LINE, "HEAD")
    git(repo, "worktree", "add", "-qb", "topic", str(tmp_path / "task"))
    return repo


def task(root: Path) -> Path:
    return root.parent / "task"


def subjects(root: Path) -> list[str]:
    return git(root, "log", "--reverse", "--format=%s", "main").splitlines()


def lands(
    cfg: paths.HarnessPaths, root: Path, source: str = "topic", **asked: Any
) -> dict[str, Any]:
    return land.land_branch(cfg, root, ACTOR, source, apply=True, **asked)


def records(cfg: paths.HarnessPaths, root: Path) -> landings.Records:
    with radar.open_db(cfg, root) as db:
        return landings.read(db, ["repo"])["repo"]


@pytest.mark.parametrize("another", [False, True], ids=["alone", "another in between"])
@pytest.mark.parametrize("ahead", [False, True], ids=["fast-forward", "replay"])
def test_the_same_command_finishes_a_landing(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ahead: bool,
    another: bool,
) -> None:
    commit(task(root), "b", "feature")
    if ahead:
        commit(root, "c", "local")
    git(root, "worktree", "lock", str(task(root)))
    monkeypatch.chdir(root)
    typed = ["land", "topic", "--apply", "--workspace", str(root)]

    def types(status: int, *words: str) -> list[str]:
        capsys.readouterr()
        assert harness_cli.main([*typed, *words]) == status, capsys.readouterr()
        return capsys.readouterr().out.splitlines()

    first = types(3)
    landed = git(root, "rev-parse", "HEAD")
    where = f"commit {landed} is on the root checkout of repo."
    assert first[0] == f"APPLIED, do not re-apply: {where}"
    assert [x for x in first if x.startswith("land (repo): APPLIED_INCOMPLETE")]
    unlock = f"git -C {root} worktree unlock {task(root)}"
    left = (
        f"The source is still here: '{task(root)}' is locked. Unlock it with `{unlock}`."
        " Then run the same landing again."
    )
    assert f"  [apply-error] Applied locally. {left}" in first
    if another:
        # An unfinished landing does not stop the next one, and is not forgotten for it.
        git(
            root,
            "branch",
            "other",
            git(root, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "other"),
        )
        assert lands(cfg, root, "other")["ok"]
    told = subjects(root)
    second = types(3)
    assert second[0] == f"ALREADY APPLIED, do not re-apply: {where}"
    assert "land (repo): ALREADY_APPLIED" in second and f"  - {left}" in second
    said = json.loads("\n".join(types(3, "--json")))
    assert said["already_applied"] and not said["applied"] and not said["ok"]
    assert said["landed_sha"] == landed and said["apply_error"] == left
    # The command it names, run as printed, and then the same landing.
    subprocess.run(shlex.split(unlock), check=True, capture_output=True, timeout=20)
    third = types(0)
    assert third[0] == second[0] and "  - " not in "\n".join(third)
    assert not task(root).exists() and not git(root, "branch", "--list", "topic")
    # With nothing left to name the source, its record still says what it became.
    assert types(0)[0] == second[0]
    assert types(0, "--keep")[0] == second[0]
    assert subjects(root) == told and told.count("b feature") == 1


def _claimed(cfg: paths.HarnessPaths, root: Path) -> None:
    radar.claim_paths(cfg, task(root), radar.Actor("peer", "codex", True), ["b"])


KEPT = {
    "dirty": "'{task}' has uncommitted changes.",
    "claimed": "'{task}' is claimed by peer.",
    "files outside Git": "'{task}' holds files outside Git: 'notes.txt'.",
    "a running rebase": "'{task}' has a Git operation in progress.",
}


@pytest.mark.parametrize("why", KEPT)
def test_a_second_try_keeps_a_source_that_is_in_use_and_says_why(
    cfg: paths.HarnessPaths, root: Path, why: str
) -> None:
    (root / ".git/info/exclude").write_text("notes.txt\n")
    tip = commit(task(root), "b", "feature")
    assert lands(cfg, root, cleanup=False)["ok"]
    if why == "dirty":
        (task(root) / "b").write_text("draft")
    elif why == "claimed":
        _claimed(cfg, root)
    elif why == "files outside Git":
        (task(root) / "notes.txt").write_text("mine")
    else:
        slot = Path(git(task(root), "rev-parse", "--absolute-git-dir"))
        (slot / "rebase-merge").mkdir()
    report = lands(cfg, root)
    assert (report["verdict"], report["ok"]) == ("ALREADY_APPLIED", False)
    assert report["apply_error"] == (
        f"The source is still here: {KEPT[why].format(task=task(root))}"
        " Then run the same landing again."
    )
    assert task(root).is_dir() and git(root, "rev-parse", "topic") == tip
    # Kept on purpose, there is nothing left to do.
    assert lands(cfg, root, cleanup=False)["ok"]


@pytest.mark.parametrize("same", [True, False], ids=["same place", "elsewhere"])
@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
def test_a_checkout_made_again_is_never_removed_as_if_it_was_landed(
    cfg: paths.HarnessPaths, root: Path, finished: bool, same: bool
) -> None:
    first = commit(task(root), "b", "feature")
    if finished:
        assert lands(cfg, root)["ok"] and not task(root).exists()
    else:
        assert lands(cfg, root, cleanup=False)["ok"]
        git(root, "worktree", "remove", str(task(root)))
        git(root, "branch", "-D", "topic")
    # Made again with the same name and tip: a new writer's place, before the first edit.
    place = task(root) if same else root.parent / "elsewhere"
    git(root, "worktree", "add", "-qb", "topic", str(place), first)
    report = lands(cfg, root)
    # Nothing is left of the landing. This is somebody else's.
    assert (report["verdict"], report["ok"]) == ("ALREADY_APPLIED", True), report
    assert report["warnings"] == [
        f"'{place}' is not the checkout that was landed, so it and its branch 'topic'"
        " stay. Review them with checkout-audit."
    ]
    # What it was is forgotten, so from now on it is a source like any other.
    assert place.is_dir() and not records(cfg, root).sources
    report = lands(cfg, root)
    assert (report["verdict"], report["ok"]) == ("UP_TO_DATE", True), report
    assert place.is_dir() and git(root, "branch", "--list", "topic")
    second = commit(place, "c", "more")
    assert git(root, "rev-parse", "HEAD") == first
    report = lands(cfg, root)
    assert report["ok"] and report["applied"] and report["ahead"] == 1, report
    assert git(root, "rev-parse", "HEAD") == second and not place.exists()


def test_a_branch_made_again_without_a_checkout_is_the_source(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    assert lands(cfg, root)["ok"]
    git(root, "branch", "topic", tip)
    report = lands(cfg, root)
    assert report["verdict"] == "ALREADY_APPLIED" and report["ok"], report
    assert not git(root, "branch", "--list", "topic")


def test_a_branch_whose_checkout_is_gone_already_is_removed_by_either_name(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    for name in ("topic", str(task(root))):
        commit(task(root), "b", name)
        assert lands(cfg, root, cleanup=False)["ok"]
        git(root, "worktree", "remove", str(task(root)))
        report = lands(cfg, root, name)
        assert report["verdict"] == "ALREADY_APPLIED" and report["ok"], report
        assert not git(root, "branch", "--list", "topic")
        git(root, "worktree", "add", "-qb", "topic", str(task(root)))
    # New work on the branch is not taken for what was landed from the missing folder.
    commit(task(root), "b", "landed")
    assert lands(cfg, root, cleanup=False)["ok"]
    commit(task(root), "b", "new")
    git(root, "worktree", "remove", str(task(root)))
    refused = lands(cfg, root, str(task(root)))
    assert (refused["verdict"], refused["code"]) == ("BLOCKED", "invalid_source")
    assert refused["apply_error"] == (
        f"repo has no branch, commit or checkout {str(task(root))!r}. Its branch 'topic'"
        " has new commits. Land that."
    )
    assert git(root, "branch", "--list", "topic")


def test_a_source_without_a_record_stays_and_is_said_to(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    git(root, "merge", "-q", "--ff-only", commit(task(root), "b", "by hand"))
    report = lands(cfg, root)
    assert (report["verdict"], report["ok"]) == ("UP_TO_DATE", True), report
    assert (
        "No landing of topic is recorded here, so it stays. Review it with"
        " checkout-audit." in report["warnings"]
    )
    assert task(root).is_dir() and git(root, "branch", "--list", "topic")


class Killed(BaseException):
    """The process ends here. No handler sees it."""


@pytest.mark.parametrize("moved", [False, True], ids=["before", "after"])
def test_a_landing_killed_around_the_move_is_neither_lost_nor_repeated(
    cfg: paths.HarnessPaths, root: Path, moved: bool
) -> None:
    commit(task(root), "b", "feature")
    before = commit(root, "c", "local")
    run = land._run_git  # pyright: ignore[reportPrivateUsage]

    def killed(
        repo: Path, args: list[str], *, timeout: int = 15
    ) -> subprocess.CompletedProcess[str]:
        if args[0] == "merge":
            if moved:
                run(repo, args, timeout=timeout)
            raise Killed
        return run(repo, args, timeout=timeout)

    with patch.object(land, "_run_git", killed), pytest.raises(Killed):
        lands(cfg, root)
    assert (git(root, "rev-parse", "HEAD") != before) == moved
    # The record is there either way, with a commit that Git has. It counts for nothing
    # while the root does not hold that commit.
    planned = records(cfg, root).sources["topic"][0].commit
    assert git(root, "cat-file", "-t", planned) == "commit"
    assert land.land_branch(cfg, root, ACTOR, "topic")["verdict"] == (
        "UP_TO_DATE" if moved else "READY"
    )
    report = lands(cfg, root)
    assert report["ok"] and report["applied"] != moved, report
    assert subjects(root) == ["a initial", "c local", "b feature"]
    assert not task(root).exists() and not git(root, "branch", "--list", "topic")


def test_a_landing_that_never_reached_the_root_does_not_hide_the_one_before(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    commit(task(root), "b", "one")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    # The root goes on in the same file, and so does the writer in another one.
    commit(root, "b", "one, changed on the root")
    commit(task(root), "d", "two")
    with (
        patch.object(land, "_advance", side_effect=Killed),
        pytest.raises(Killed),
    ):
        lands(cfg, root)
    report = lands(cfg, root)
    assert report["ok"] and report["applied"], report
    assert (root / "b").read_text() == "one, changed on the root\n"
    assert subjects(root)[-1] == "d two" and subjects(root).count("b one") == 1


def test_only_living_branches_keep_a_record(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    never = git(root, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "never landed")
    git(root, "branch", "held", never)
    with radar.open_db(cfg, root, write=True) as db:
        for name in ("held", *(f"gone-{n}" for n in range(300))):
            landings.remember(
                db,
                "repo",
                landings.Landing(name, never, never, [name]),
                branch=name,
                branches={"held", *(f"gone-{n}" for n in range(300))},
                before=None,
            )
    assert len(records(cfg, root).sources) == 301
    # A record of a commit that is there, but was never on the root, changes nothing.
    assert land.land_branch(cfg, root, ACTOR, "held")["verdict"] == "READY"
    assert lands(cfg, root)["ok"]
    # The next landing drops every record whose branch is gone.
    assert set(records(cfg, root).sources) == {"held", "topic"}
    # And its own goes with the one after it, once its branch is removed.
    assert lands(cfg, root, "held")["applied"]
    assert set(records(cfg, root).sources) == {"held"}
    assert git(root, "merge-base", tip, "HEAD") == tip


def test_landings_recorded_at_the_same_moment_are_all_kept(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    with radar.open_db(cfg, root, write=True):
        pass  # The store is there before two processes write to it at once.
    program = """
import sys
from pathlib import Path
from harness_core import landings, paths, radar
who, root = sys.argv[1], Path(sys.argv[2])
every = {f"{w}-{n}" for w in "xy" for n in range(25)}
print("ready", flush=True)
sys.stdin.readline()
for n in range(25):
    with radar.open_db(paths.resolve(), root, write=True) as db:
        landing = landings.Landing(f"{who}-{n}", "a" * 40, "b" * 40, [f"{who}-{n}"])
        landings.remember(
            db, "repo", landing, branch=landing.source, branches=every, before=None
        )
"""
    both = [
        subprocess.Popen(
            [sys.executable, "-c", program, who, str(root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        for who in "xy"
    ]
    try:
        for one in both:
            assert one.stdout and one.stdout.readline() == "ready\n"
        for one in both:
            assert one.stdin
            one.stdin.write("go\n")
            one.stdin.flush()
        for one in both:
            one.communicate(timeout=60)
            assert one.returncode == 0
    finally:
        for one in both:
            one.kill()
            one.wait()
    assert len(records(cfg, root).sources) == 50


@pytest.mark.parametrize("damage", ["{", "[1, 2, 3]", '{"topic": 4}', '"text"'])
def test_a_damaged_record_stops_no_landing(
    cfg: paths.HarnessPaths, root: Path, damage: str
) -> None:
    commit(task(root), "b", "feature")
    with radar.open_db(cfg, root, write=True) as db:
        db.executemany(
            "INSERT INTO meta(key,value) VALUES(?,?)",
            [("last_apply:repo", damage), ("landed_sources:repo", damage)],
        )
    report = lands(cfg, root)
    assert report["ok"] and report["applied"], report
    assert [x for x in report["warnings"] if x.startswith("The record of earlier")]
    assert not records(cfg, root).damaged


@pytest.mark.parametrize("fields", [3, 4], ids=["oldest", "older"])
def test_older_builds_and_this_one_read_each_other(
    cfg: paths.HarnessPaths, root: Path, fields: int
) -> None:
    tip = commit(task(root), "b", "feature")
    git(root, "merge", "-q", "--ff-only", tip)
    git(root, "worktree", "remove", str(task(root)))
    row = ["topic", tip, tip, ["topic", str(task(root))]]
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(
            "INSERT INTO meta(key,value) VALUES('last_apply:repo',?)",
            (json.dumps(row[:fields]),),
        )
    commit(root, "c", "the root went on")
    report = lands(cfg, root, cleanup=fields == 4)
    assert report["ok"] and report["landed_sha"] == tip, report
    assert bool(git(root, "branch", "--list", "topic")) == (fields == 3)
    if fields == 3:
        git(root, "worktree", "add", "-q", str(task(root)), "topic")
        # An older build did not say which checkout it landed, so none is removed for it.
        kept = lands(cfg, root)
        assert kept["ok"] and "The record does not say if" in str(kept["warnings"])
        assert task(root).is_dir()
        # What this build writes is what the older ones look for: where the source came
        # from, the commit while it is HEAD, the tip and the names, in this order.
        commit(task(root), "d", "more")
        assert lands(cfg, root)["ok"]
        with radar.open_db(cfg, root) as db:
            saved = json.loads(
                db.execute(
                    "SELECT value FROM meta WHERE key='last_apply:repo'"
                ).fetchone()[0]
            )
        assert saved[0] == "topic" and saved[1] == git(root, "rev-parse", "HEAD")
        assert len(saved[2]) == 40 and "topic" in saved[3]


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "by its content"])
def test_what_is_on_the_line_is_neither_shown_nor_added_again(
    cfg: paths.HarnessPaths, root: Path, recorded: bool
) -> None:
    commit(task(root), "b", "one")
    git(task(root), "commit", "-q", "--allow-empty", "-m", "a note")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ahead"] == 2
    commit(root, "e", "the root goes on")
    if recorded:
        # Over a landed change, so only the record can tell that it landed.
        commit(root, "b", "one, changed on the root")
    else:
        with radar.open_db(cfg, root, write=True) as db:
            db.execute("DELETE FROM meta WHERE key LIKE '%:repo'")
    commit(task(root), "d", "two")
    preview = land.land_branch(cfg, root, ACTOR, "topic")
    # Without a record an empty commit cannot be known to be there. It is kept, as Git does.
    added = 1 if recorded else 2
    assert (preview["verdict"], preview["ahead"]) == ("READY", added), preview
    assert preview["changed_files"] == ["d"]
    assert len(preview["already_there"]) == 3 - added
    assert (
        f"{3 - added} of the 3 incoming commits are on HEAD already and are not added"
        " again." in preview["warnings"]
    )
    report = lands(cfg, root, cleanup=False)
    assert report["ok"] and report["commits"] == preview["commits"], report
    log = subjects(root)
    assert log.count("b one") == 1 and log[-1] == "d two"
    assert log.count("a note") == added
    assert (root / "b").read_text() == (
        "one, changed on the root\n" if recorded else "one\n"
    )
    # Nothing is left to add now, and the preview says that too.
    again = land.land_branch(cfg, root, ACTOR, "topic")
    assert (again["verdict"], again["ahead"]) == ("UP_TO_DATE", 0), again
    assert again["reasons"] == [
        "All 3 incoming commit(s) of topic are on HEAD already."
    ]


def test_a_commit_that_conflicts_although_the_tip_does_not_is_said_before_the_apply(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    commit(task(root), "a", "for a moment")
    clashing = git(task(root), "rev-parse", "HEAD")
    commit(task(root), "a", "initial")
    commit(task(root), "b", "feature")
    target = commit(root, "a", "local")
    for apply in (False, True):
        report = land.land_branch(cfg, root, ACTOR, "topic", apply=apply)
        assert report["verdict"] == "BLOCKED" and not report["applied"], report
        assert report["reasons"] == [
            f"Commit {clashing[:12]} conflicts with HEAD in 'a', although the tip of the"
            f" source does not. In the source checkout, run git rebase {target}, verify"
            " again and retry the landing."
        ]
        assert report["conflicts"] == ["a"]
    assert git(root, "rev-parse", "HEAD") == target


def test_a_plan_leaves_out_what_is_before_its_base_and_needs_no_checkout(
    root: Path, tmp_path: Path
) -> None:
    left_out = commit(task(root), "b", "held back")
    commit(task(root), "d", "feature")
    clash = commit(task(root), "a", "for a moment")
    source = commit(task(root), "a", "initial")
    target = commit(root, "c", "local")
    # Nothing but objects is asked for, and nothing but objects is written.
    pool = tmp_path / "pool.git"
    git(root, "init", "-q", "--bare", str(pool))
    (pool / "objects/info/alternates").write_text(f"{root / '.git/objects'}\n")
    git(pool, "config", "user.email", "user@example.org")
    git(pool, "config", "user.name", "Writer")

    everything = land.plan(pool, target, source)
    assert everything.files == ["b", "d"] and len(everything.commits) == 4
    comes = land.plan(pool, target, source, base=left_out)
    assert (comes.fork, comes.base, comes.behind) == (left_out, left_out, 1)
    assert comes.changes == comes.files == ["d"] and comes.landed is None
    tip, tree = land.prepare(pool, comes)
    assert tree == comes.tree
    assert git(pool, "ls-tree", "--name-only", tip).split() == ["a", "c", "d"]
    said = git(pool, "log", "--reverse", "--format=%s", f"{target}..{tip}")
    assert said.splitlines() == ["d feature", "a for a moment", "a initial"]
    # The result can be the target of the next one. "d" is there and is not added again.
    more = land.plan(pool, tip, source)
    assert more.changes == ["b"] and more.there == [everything.commits[1][0]]
    assert git(pool, "for-each-ref") == "" and git(root, "rev-parse", "main") == target

    with pytest.raises(land.Refused) as refused:
        land.plan(pool, target, source, base=target)
    assert refused.value.code == "invalid_base"
    other = commit(root, "a", "local")
    stops = land.plan(pool, other, source, base=left_out)
    assert (stops.clashing, stops.conflicts) == (clash, ["a"])
    with pytest.raises(HarnessError) as unprepared:
        land.prepare(pool, stops)
    assert unprepared.value.code == "land_not_mergeable"


def test_a_landed_migration_is_not_chained_again(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    folder = "alembic/versions"
    commit(root, f"{folder}/0001.py", "revision='0001'\ndown_revision=None")
    git(root, "update-ref", LINE, "HEAD")
    git(task(root), "merge", "-q", "--ff-only", "main")
    slot = locks.allocate_migration(cfg, root, ACTOR)["revision"]
    commit(
        task(root), f"{folder}/{slot}.py", f"revision='{slot}'\ndown_revision='0001'"
    )
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    commit(root, f"{folder}/0003.py", f"revision='0003'\ndown_revision='{slot}'")
    commit(task(root), "d", "more")
    report = lands(cfg, root)
    assert report["ok"] and report["migrations"]["added"] == [], report
    assert not locks.list_migrations(cfg, root)


def test_a_second_try_closes_the_item_after_the_push_and_leaves_a_closed_one_alone(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commit(task(root), "b", "feature")
    item = work.start_work(
        cfg, root, ACTOR, title="Landed", offline=True, raw_files=["b"]
    )["item"]["id"]
    monkeypatch.chdir(root)
    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]

    def types(status: int) -> list[str]:
        capsys.readouterr()
        assert harness_cli.main(typed) == status, capsys.readouterr()
        return capsys.readouterr().out.splitlines()

    def events() -> tuple[str, int]:
        with work.open_db(cfg, root, write=False) as db:
            return (
                db.execute("SELECT status FROM work_items").fetchone()[0],
                db.execute("SELECT count(*) FROM work_events").fetchone()[0],
            )

    waits = f"Work {item} is still open: landed here, not pushed yet."
    first = types(3)
    assert first[1] == waits
    assert "As of the last fetch or push" in first[2]
    assert (
        shlex.join(["git", "-C", str(root), "push", "origin", "HEAD:refs/heads/main"])
        in first[3]
    )
    assert shlex.join(["harness", *typed]) in first[4]
    assert sum("push origin" in line for line in first) == 1
    state = work.get_contract_spec(cfg, root, ACTOR, work_id=item)["item"]
    assert {s["branch"]: s["commit"] for s in state["scope"]["repo"]}["topic"] == git(
        root, "rev-parse", "HEAD"
    )
    # The landing is finished. The item is not, so the command says so again.
    again = types(3)
    assert again[0].startswith("ALREADY APPLIED") and again[1] == waits
    git(root, "update-ref", LINE, "HEAD")
    # Someone else has landed here since the push. Our own result is already on the line.
    commit(root, "unrelated", "newer")
    closed = types(0)
    assert closed[0] == again[0]
    assert [x for x in closed if x.startswith(f"work land ({item}): OK [")]
    # An item that is not there is not an unfinished landing either.
    unknown = [x if x != item else "LOCAL-none" for x in typed]
    assert harness_cli.main(unknown) == 3
    assert "Work LOCAL-none is still open: the close stopped with" in (
        capsys.readouterr().out
    )
    before = events()
    assert before[0] == "landed"
    assert types(0)[:2] == [again[0], "Its work item is closed already (landed)."]
    assert events() == before


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
@pytest.mark.parametrize(
    ("at", "after", "applied"),
    [
        ((land, "_prepare_candidate"), False, False),
        ((land, "_advance"), False, False),
        ((land, "_advance"), True, True),
        ((locks, "close_migration_slots"), False, True),
        ((land, "_clean_up"), True, True),
        ((work, "land_work"), False, True),
        ((work, "land_work"), True, True),
    ],
    ids=["checks", "move", "moved", "slots", "cleaned up", "close", "closed"],
)
def test_an_interrupted_landing_says_if_the_root_moved_and_can_be_finished(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    at: tuple[Any, str],
    after: bool,
    applied: bool,
    as_json: bool,
) -> None:
    git(root, "remote", "remove", "origin")
    commit(task(root), "b", "feature")
    before = git(root, "rev-parse", "HEAD")
    item = work.start_work(
        cfg, root, ACTOR, title="Said", offline=True, raw_files=["b"]
    )["item"]["id"]
    does = getattr(*at)

    def interrupts(*given: Any, **named: Any) -> Any:
        if after:
            does(*given, **named)
        raise KeyboardInterrupt

    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    typed += ["--json"] if as_json else []
    capsys.readouterr()
    with patch.object(*at, interrupts):
        assert value_free_main(lambda: harness_cli.main(typed)) == 130
    said = capsys.readouterr()
    head = git(root, "rev-parse", "HEAD")
    assert (head != before) is applied
    again = shlex.join(["harness", *typed])
    if as_json:
        assert json.loads(said.out) == {
            "ok": False,
            "code": "interrupted",
            "applied": applied,
            "landed_sha": head if applied else "",
            "repo": "repo",
            "work_id": item,
            "next_command": again,
        }
    elif applied:
        assert said.out.splitlines() == [
            f"APPLIED, do not re-apply: commit {head} is on the root checkout of repo.",
            f"Interrupted after that. The same command finishes it: `{again}`.",
        ]
    else:
        assert said.out == "Interrupted. This landing has applied nothing.\n"
    assert harness_cli.main(shlex.split(again)[1:]) == 0
    assert git(root, "rev-parse", "main:b") and subjects(root)[1:] == ["b feature"]
    assert not task(root).exists()
    spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
    assert spec["item"]["status"] == "landed"


def taken_back(report: dict[str, Any]) -> list[str]:
    assert report["ok"], report
    return [said for said in report["warnings"] if said.startswith("Commit")]


@pytest.mark.parametrize("ahead", [False, True], ids=["fast-forward", "replay"])
def test_a_landing_that_was_taken_back_is_said_until_it_is_brought_in_again(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ahead: bool,
) -> None:
    commit(task(root), "b", "feature")
    commit(task(root), "d", "feature")
    if ahead:
        commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["applied"]
    landed = git(root, "rev-parse", "HEAD")
    assert taken_back(lands(cfg, root, cleanup=False)) == []
    commit(root, "e", "the root goes on")
    assert taken_back(lands(cfg, root, cleanup=False)) == []
    git(root, "revert", "--no-edit", landed, landed + "~1")
    second, first = git(root, "rev-list", "-2", "HEAD").split()
    monkeypatch.chdir(root)
    capsys.readouterr()
    typed = ["land", "topic", "--apply", "--keep", "--workspace", str(root)]
    assert harness_cli.main(typed) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"ALREADY APPLIED, do not re-apply: commit {landed} is on")
    command = f"git revert --no-edit {second} {first}"
    said = (
        f"Commits {second[:12]}, {first[:12]} took back what this source landed as"
        f" {landed[:12]}. Landing the source does not bring that in again. For that, make"
        f" a checkout from the root and run `{command}` in it, or write the change anew"
        " there, and land that."
    )
    assert f"  [warning] {said}\n" in out
    # The writer goes on in the same branch, and only the new commit comes in.
    commit(task(root), "f", "more")
    preview = land.land_branch(cfg, root, ACTOR, "topic")
    assert taken_back(preview) == [said] and preview["ahead"] == 1
    # The way that is named does bring it in, and then there is nothing left to say.
    anew = root.parent / "anew"
    git(root, "worktree", "add", "-qb", "anew", str(anew))
    git(anew, *shlex.split(command)[1:])
    assert lands(cfg, root, "anew")["applied"]
    assert (root / "b").exists() and (root / "d").exists()
    assert taken_back(land.land_branch(cfg, root, ACTOR, "topic")) == []
    assert taken_back(lands(cfg, root)) == [] and (root / "f").exists()


@pytest.mark.parametrize(
    "case",
    ["one of two", "a merge", "short ID", "older record", "seen", "by hand", "silent"],
)
def test_what_took_a_landing_back_is_found_by_the_sentence_that_git_writes(
    cfg: paths.HarnessPaths, root: Path, case: str
) -> None:
    commit(task(root), "b", "feature")
    commit(task(root), "d", "feature")
    before = commit(root, "c", "local")
    first = lands(cfg, root, cleanup=False)
    landed = git(root, "rev-parse", "HEAD")
    part = git(root, "rev-parse", "HEAD~1")
    if case == "a merge":
        # Somebody merges the root into another line, and that merge is taken back.
        git(root, "checkout", "-q", "-B", "main", before)
        commit(root, "e", "the root goes on")
        git(root, "merge", "-q", "--no-edit", landed)
        git(root, "revert", "--no-edit", "-m", "1", "HEAD")
    elif case == "one of two":
        git(root, "revert", "--no-edit", part)
    elif case == "by hand":
        git(root, "rm", "-q", "b", "d")
        git(root, "commit", "-qm", "take the feature out again")
    elif case == "short ID":
        git(root, "revert", "--no-commit", landed, part)
        said = "".join(f"\nThis reverts commit {x[:9]} (b).\n" for x in (landed, part))
        git(root, "commit", "-qm", "Out again\n" + said)
    else:
        git(root, "revert", "--no-edit", landed, part)
    back = git(root, "rev-parse", "HEAD")
    if case == "older record":
        with radar.open_db(cfg, root, write=True) as db:
            row = records(cfg, root).last
            assert row is not None and row.onto == before
            db.execute(
                "UPDATE meta SET value=? WHERE key='last_apply:repo'",
                (json.dumps(row.row()[:4]),),
            )
            db.execute("DELETE FROM meta WHERE key='landed_sources:repo'")
    elif case == "seen":
        git(task(root), "rebase", "-q", "main")
    commit(task(root), "f", "more")
    read = parity.read

    def silent(repo: Path, *args: str, **named: Any) -> bytes:
        if args[0] == "rev-list" and "--topo-order" in args:
            raise HarnessError("leak_git_failed")
        return read(repo, *args, **named)

    with patch.object(parity, "read", silent if case == "silent" else read):
        report = lands(cfg, root, cleanup=False)
    assert first["ok"] and report["applied"] and report["ahead"] == 1, report
    said = taken_back(report)
    starts = {
        "one of two": f"Commit {back[:12]} took back {part[:12]} of what this source",
        "a merge": f"Commit {back[:12]} took back what this source landed as",
        "short ID": f"Commit {back[:12]} took back what this source landed as",
        # Which commits a landing had is not in it. The last one is known.
        "older record": f"Commit {git(root, 'rev-parse', back + '~1')[:12]} took back"
        f" {landed[:12]} of what this source landed as",
    }
    if case in starts:
        assert len(said) == 1 and said[0].startswith(starts[case]), said
    else:
        assert said == []
    unread = "Git could not say whether a later commit took back what was landed as"
    assert any(x.startswith(unread) for x in report["warnings"]) == (case == "silent")


def test_the_board_marks_each_landed_source_and_says_when_a_landing_waits(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    def board() -> dict[str, Any]:
        return unit_board.observe(cfg, root, now=int(time.time()))

    def marked() -> set[str]:
        return {u["branch"] for u in board()["units"] if u.get("applied")}

    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    assert marked() == {"topic"}
    # Still marked when the root has moved on, and no more once there is new work.
    commit(root, "e", "the root goes on")
    assert marked() == {"topic"}
    assert "topic · " in unit_board.render(board())
    assert "landed, source kept" in unit_board.render(board())
    commit(task(root), "d", "more")
    assert marked() == set()
    # A landing whose commit never reached the root marks nothing.
    with patch.object(land, "_advance", side_effect=Killed), pytest.raises(Killed):
        lands(cfg, root)
    assert marked() == set()
    git(
        root,
        "update-ref",
        LINE,
        git(root, "commit-tree", "HEAD^{tree}", "-p", LINE, "-m", "remote"),
    )
    (warning,) = board()["repos"][0]["warnings"]
    assert warning["message"] == (
        "Local and cached lines have diverged. A preview can still say READY. Landing"
        " with --apply, and --ff-only --apply, wait until the root is reconciled."
    )
    assert land.land_branch(cfg, root, ACTOR, "topic")["verdict"] == "READY"
    assert lands(cfg, root)["verdict"] == land.fast_forward(cfg, root)["verdict"]
    assert land.fast_forward(cfg, root)["verdict"] == "BLOCKED"


def test_the_cost_of_a_landing_and_of_its_second_try_does_not_grow(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    connect = sqlite3.connect
    # A landing before both, so each of them is one of a source that went on.
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    counts: list[list[tuple[int, int]]] = []
    for size in (2, 60):
        for n in range(size):
            commit(task(root), f"dir/{size}-{n}", "feature")
        spare = (f"create refs/heads/spare-{size}-{n} HEAD\n" for n in range(size))
        git(root, "update-ref", "--stdin", data="".join(spare))
        commit(root, "c", f"local {size}")
        measured: list[tuple[int, int]] = []
        for how in ("preview", "apply", "second try"):
            said: list[str] = []

            def trace(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                db = connect(*args, **kwargs)
                db.set_trace_callback(said.append)
                return db

            with (
                patch("sqlite3.connect", side_effect=trace),
                patch("subprocess.Popen", wraps=subprocess.Popen) as started,
            ):
                report = land.land_branch(
                    cfg, root, ACTOR, "topic", apply=how != "preview", cleanup=False
                )
            assert report["ok"], report
            assert how == "second try" or report["ahead"] == size
            # One `commit-tree` for each commit it adds, as before.
            own = size if how == "apply" else 0
            measured.append((started.call_count - own, len(said)))
        counts.append(measured)
    print("Git processes and statements of a preview, an apply, a second try", counts)
    assert counts[0] == counts[1]
