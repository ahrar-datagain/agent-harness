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
from dataclasses import replace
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
    # Nothing is left of the landing. This is somebody else's, however often one asks.
    for _ in range(3):
        report = lands(cfg, root)
        assert (report["verdict"], report["ok"]) == ("ALREADY_APPLIED", True), report
        assert report["warnings"] == [
            f"'{place}' is not the checkout that was landed, so it and its branch"
            " 'topic' stay. Review them with checkout-audit."
        ]
        assert place.is_dir() and git(root, "branch", "--list", "topic")
    second = commit(place, "c", "more")
    assert git(root, "rev-parse", "HEAD") == first
    # Another commit is another landing, with what it was landed from.
    report = lands(cfg, root)
    assert report["ok"] and report["applied"] and report["ahead"] == 1, report
    assert git(root, "rev-parse", "HEAD") == second and not place.exists()


def test_a_landing_that_was_taken_back_stays_out_whatever_is_made_again(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root)["ok"] and not task(root).exists()
    git(root, "revert", "--no-edit", "HEAD")
    head = git(root, "rev-parse", "HEAD")
    git(root, "worktree", "add", "-qb", "topic", str(task(root)), tip)
    for _ in range(3):
        report = lands(cfg, root)
        assert report["verdict"] == "ALREADY_APPLIED" and len(report["warnings"]) == 2
        assert git(root, "rev-parse", "HEAD") == head and not (root / "b").exists()
        assert task(root).is_dir() and git(root, "branch", "--list", "topic")


@pytest.mark.parametrize("again", [False, True], ids=["first run", "second try"])
@pytest.mark.parametrize("at", ["after the move", "before the removal"])
def test_what_is_put_in_the_place_of_a_source_meanwhile_is_not_removed(
    cfg: paths.HarnessPaths, root: Path, at: str, again: bool
) -> None:
    tip = commit(task(root), "b", "feature")
    if again:
        assert lands(cfg, root, cleanup=False)["ok"]
    where: tuple[Any, str] = (
        (locks, "close_migration_slots")
        if at == "after the move"
        else (parity, "cleanup_contents")
    )
    does = getattr(*where)
    made: list[str] = []

    def replaces(*given: Any, **named: Any) -> Any:
        said = does(*given, **named)
        # The first run asks for the contents once more, before it moves the root.
        if not made and git(root, "rev-parse", "HEAD") == tip:
            git(root, "worktree", "remove", "--force", str(task(root)))
            git(root, "worktree", "add", "-q", str(task(root)), "topic")
            made.append(parity.registration(task(root)))
        return said

    with patch.object(*where, replaces):
        report = lands(cfg, root)
    assert report["ok"] and made == [parity.registration(task(root))], report
    assert git(root, "rev-parse", "topic") == tip
    assert [x for x in report["warnings"] if str(task(root)) in x], report["warnings"]
    for _ in range(2):
        assert lands(cfg, root)["ok"] and task(root).is_dir()


@pytest.mark.parametrize("log", [True, False], ids=["with a log", "no log"])
def test_only_the_branch_that_was_landed_is_removed(
    cfg: paths.HarnessPaths, root: Path, log: bool
) -> None:
    if not log:
        git(root, "config", "core.logAllRefUpdates", "false")
        git(root, "worktree", "remove", str(task(root)))
        git(root, "branch", "-D", "topic")
        git(root, "worktree", "add", "-qb", "topic", str(task(root)))
    tip = commit(task(root), "b", "feature")
    # The checkout is gone and the branch is not, as after an interruption.
    assert lands(cfg, root, cleanup=False)["ok"]
    git(root, "worktree", "remove", str(task(root)))
    report = lands(cfg, root)
    assert report["verdict"] == "ALREADY_APPLIED" and report["ok"], report
    assert bool(git(root, "branch", "--list", "topic")) is not log
    if not log:
        # Without a log nobody can say whether it is the same one. A person can.
        (said,) = report["warnings"]
        assert said.startswith("The record does not say if branch 'topic' is the one")
        git(root, *shlex.split(said.split("`")[1])[3:])
        assert not git(root, "branch", "--list", "topic")
    # Made again from the landed commit, it is somebody's new branch.
    git(root, "branch", "topic", tip)
    for _ in range(2):
        report = lands(cfg, root)
        assert report["verdict"] == "ALREADY_APPLIED" and report["ok"], report
        assert git(root, "rev-parse", "topic") == tip and len(report["warnings"]) == 1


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
    planned = records(cfg, root).rows[git(root, "rev-parse", "topic")].commit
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


def test_old_landings_go_unless_somebody_can_come_back_to_them(
    cfg: paths.HarnessPaths, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(landings, "KEPT", 20)
    never = git(root, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "never landed")
    git(root, "branch", "held", never)
    waits, closed = (
        work.start_work(cfg, root, ACTOR, title=title, offline=True, raw_files=["b"])[
            "item"
        ]["id"]
        for title in ("waits", "closed")
    )
    with work.open_db(cfg, root, write=True) as db:
        db.execute("UPDATE work_items SET status='done' WHERE id=?", (closed,))

    def oid(n: int) -> str:
        return f"{n:040x}"

    with radar.open_db(cfg, root, write=True) as db:
        for n in range(30):
            row = landings.Landing(f"gone-{n}", oid(n), oid(n), [f"gone-{n}"])
            more = {
                0: {"branch": "held"},
                1: {"checkout": str(task(root))},
                2: {"work_id": waits},
                3: {"work_id": closed},
            }.get(n, {})
            landings.remember(db, "repo", replace(row, **more))
    tip = commit(task(root), "b", "feature")
    assert lands(cfg, root)["ok"]
    left = list(records(cfg, root).rows)
    # The one that was just landed, the latest before it, and what is still in use.
    assert left[0] == tip and left[-3:] == [oid(2), oid(1), oid(0)]
    assert left[1:-3] == [oid(n) for n in range(29, 9, -1)]
    # A record of a commit that was never on the root changes nothing.
    assert land.land_branch(cfg, root, ACTOR, "held")["verdict"] == "READY"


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
print("ready", flush=True)
sys.stdin.readline()
for n in range(25):
    with radar.open_db(paths.resolve(), root, write=True) as db:
        landing = landings.Landing(f"{who}-{n}", "a" * 40, f"{who}-{n}", [f"{who}-{n}"])
        landings.remember(db, "repo", landing)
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
    assert len(records(cfg, root).rows) == 50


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
        landings.remember(db, "repo", landings.Landing("x", "a" * 40, "b" * 40, ["x"]))
        db.execute("UPDATE landings SET row=?", (damage,))
    report = lands(cfg, root)
    assert report["ok"] and report["applied"], report
    assert [x for x in report["warnings"] if x.startswith("The record of earlier")]
    assert not records(cfg, root).damaged


@pytest.mark.parametrize("fields", [3, 4, 7], ids=["oldest", "older", "each branch"])
def test_what_older_builds_wrote_is_read_and_moves_into_the_table(
    cfg: paths.HarnessPaths, root: Path, fields: int
) -> None:
    tip = commit(task(root), "b", "feature")
    git(root, "merge", "-q", "--ff-only", tip)
    registration = parity.registration(task(root))
    names = ["topic", "refs/heads/topic", str(task(root))]
    row = ["topic", tip, tip, names, [], registration, git(root, "rev-parse", LINE)]
    key, value = "last_apply:repo", json.dumps(row[:fields])
    if fields == 7:
        key, value = "landed_sources:repo", json.dumps({"topic": [row]})
    with radar.open_db(cfg, root, write=True) as db:
        db.execute("INSERT INTO meta(key,value) VALUES(?,?)", (key, value))
    commit(root, "c", "the root went on")
    report = lands(cfg, root)
    assert report["ok"] and report["landed_sha"] == tip, report
    # Which checkout it was says only the newest form. The others leave it alone.
    assert task(root).is_dir() is (fields < 7)
    if fields < 7:
        assert "The record does not say if" in report["warnings"][0]
        commit(task(root), "d", "more")
    else:
        git(root, "worktree", "add", "-qb", "other", str(task(root)))
        commit(task(root), "d", "more")
    source = "topic" if fields < 7 else "other"
    assert lands(cfg, root, source)["applied"]
    with radar.open_db(cfg, root) as db:
        meta = dict(
            db.execute("SELECT key,value FROM meta WHERE key LIKE '%:repo'").fetchall()
        )
    assert list(meta) == ["last_apply:repo"]
    assert tip in records(cfg, root).rows
    # What this build writes is what the older ones look for: where the source came from,
    # the commit while it is HEAD, the tip and the names, in this order.
    saved = json.loads(meta["last_apply:repo"])
    assert saved[:2] == [source, git(root, "rev-parse", "HEAD")] and len(saved) == 4
    assert len(saved[2]) == 40 and source in saved[3]


def test_the_empty_double_of_an_older_build_is_not_taken_for_the_landing(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    landed = git(root, "rev-parse", "HEAD")
    commit(root, "d", "later")
    # It looks at HEAD alone, so it brings the source in once more, and says only that.
    double = git(root, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "b feature")
    git(root, "merge", "-q", "--ff-only", double)
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(
            "UPDATE meta SET value=? WHERE key='last_apply:repo'",
            (json.dumps(["topic", double, tip, ["topic"]]),),
        )
    report = lands(cfg, root)
    assert report["ok"] and report["landed_sha"] == landed, report
    assert not task(root).exists() and not git(root, "branch", "--list", "topic")


def test_a_source_that_merged_the_root_says_what_it_brings_a_second_time(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    first = commit(task(root), "b", "one")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    commit(root, "b", "one, changed on the root")
    second = commit(task(root), "d", "two")
    assert lands(cfg, root, cleanup=False)["ok"]
    # Its writer brings the root in, and takes the text of the root.
    git(task(root), "merge", "-q", "-X", "theirs", "--no-edit", "main")
    third = commit(task(root), "e", "three")
    said = (
        "2 of the 4 incoming commits were landed before, as other commits. The source has"
        " merged the target since, so the history has both then. To have each once, bring"
        " the new commits alone onto a branch from HEAD with `git cherry-pick`, and land"
        " that."
    )
    preview = land.land_branch(cfg, root, ACTOR, "topic")
    assert preview["changed_files"] == ["e"] and said in preview["warnings"], preview
    report = lands(cfg, root, cleanup=False)
    assert report["ok"] and said in report["warnings"], report
    assert git(root, "rev-parse", "HEAD") == third
    # Both of each are in the history, and the files are as the root had them.
    log = git(root, "log", "--format=%H %s").splitlines()
    for oid, subject in ((first, "b one"), (second, "d two")):
        assert f"{oid} {subject}" in log
        assert len([x for x in log if x.endswith(" " + subject)]) == 2
    assert (root / "b").read_text() == "one, changed on the root\n"
    # From here on it goes on from the root like any other branch.
    commit(task(root), "f", "four")
    assert not any("were landed before" in w for w in lands(cfg, root)["warnings"])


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
            db.execute("DELETE FROM landings")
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
    # An item that is not there is not an open one, and no command closes it.
    unknown = [x if x != item else "LOCAL-none" for x in typed]
    assert harness_cli.main(unknown) == 3
    told = capsys.readouterr().out
    assert told.splitlines()[:2] == [
        again[0],
        "There is no work item LOCAL-none in this workspace, so none was closed. Name the"
        " right one with --work and run the same landing again.",
    ]
    assert "still open" not in told and "work land LOCAL-none" not in told
    assert harness_cli.main([*unknown, "--json"]) == 3
    update = json.loads(capsys.readouterr().out)["work_update"]
    assert (update["code"], update["status"], update["next_command"]) == (
        *("work_item_not_found", "missing", ""),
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


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
def test_an_interruption_is_about_what_was_landed_and_not_about_later_work(
    cfg: paths.HarnessPaths,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    git(root, "remote", "remove", "origin")
    tip = commit(task(root), "b", "feature")

    def interrupts(*_: Any, **__: Any) -> None:
        commit(task(root), "d", "later")
        raise KeyboardInterrupt

    typed = ["land", "topic", "--apply", "--keep", "--workspace", str(root)]
    typed += ["--json"] if as_json else []
    capsys.readouterr()
    with patch.object(locks, "close_migration_slots", interrupts):
        assert value_free_main(lambda: harness_cli.main(typed)) == 130
    said = capsys.readouterr().out
    later = git(root, "rev-parse", "topic")
    again = shlex.join(["harness", "land", tip, *typed[2:]])
    told = (
        f"topic is at another commit since, {later[:12]}, which is not in this landing."
    )
    if as_json:
        report = json.loads(said)
        assert report["applied"] is True and report["landed_sha"] == tip
        assert (report["later_commits"], report["next_command"]) == (told, again)
    else:
        assert said.splitlines() == [
            f"APPLIED, do not re-apply: commit {tip} is on the root checkout of repo.",
            f"Interrupted after that. {told} This finishes the landing without them:"
            f" `{again}`.",
        ]
    # Without --keep the branch stays as well: somebody works on it. So it is not done.
    command = [word for word in shlex.split(again)[1:] if word != "--keep"]
    assert harness_cli.main(command) == 3
    assert f"name its own commit {tip} as the source, with --keep." in (
        capsys.readouterr().out
    )
    assert harness_cli.main(shlex.split(again)[1:]) == 0
    assert subjects(root) == ["a initial", "b feature"]
    assert git(root, "rev-parse", "topic") == later and task(root).is_dir()


@pytest.mark.parametrize(
    "why", ["interrupted", "interrupted before the push", "waits for the push"]
)
@pytest.mark.parametrize(
    "names", [["other"], ["other", "topic"]], ids=["plain", "again"]
)
def test_an_item_is_closed_by_the_same_command_after_other_landings(
    cfg: paths.HarnessPaths,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    why: str,
    names: list[str],
) -> None:
    commit(task(root), "b", "feature")
    item = work.start_work(
        cfg, root, ACTOR, title="Waits", offline=True, raw_files=["b"]
    )["item"]["id"]
    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    if why.startswith("interrupted"):
        at = "land_work" if why == "interrupted" else "remember_integrated"
        if why == "interrupted":
            git(root, "remote", "remove", "origin")
        with patch.object(work, at, side_effect=KeyboardInterrupt):
            assert value_free_main(lambda: harness_cli.main(typed)) == 130
    else:
        assert harness_cli.main(typed) == 3
    assert not task(root).exists() and not git(root, "branch", "--list", "topic")
    landed = git(root, "rev-parse", "HEAD")
    for name in names:
        # The name of the source is given out again, and landed for somebody else.
        git(root, "worktree", "add", "-qb", name, str(task(root)))
        commit(task(root), name, "more")
        assert lands(cfg, root, name)["ok"]
    if why != "interrupted":
        git(root, "update-ref", LINE, "HEAD")
    for _ in range(2):
        capsys.readouterr()
        assert harness_cli.main(typed) == 0
        # By its own landing, and not by the latest one of that name.
        assert f"commit {landed} is on the root" in capsys.readouterr().out
    with work.open_db(cfg, root, write=False) as db:
        said = db.execute("SELECT status FROM work_items").fetchall()
        closes = db.execute(
            "SELECT count(*) FROM work_events WHERE kind='land'"
        ).fetchone()
    assert [row[0] for row in said] == ["landed"] and closes[0] == 1
    more = [f"{name} more" for name in names]
    assert subjects(root) == ["a initial", "b feature", *more]


@pytest.mark.parametrize("source", ["there", "gone"])
def test_a_second_try_finishes_nothing_once_the_root_has_left_the_landing(
    cfg: paths.HarnessPaths,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    git(root, "remote", "remove", "origin")
    before = git(root, "rev-parse", "HEAD")
    tip = commit(task(root), "b", "feature")
    assert lands(cfg, root, cleanup=source == "gone")["ok"]
    item = work.start_work(
        cfg, root, ACTOR, title="Open", offline=True, raw_files=["b"]
    )["item"]["id"]
    does = locks.close_migration_slots

    def switches(*given: Any, **named: Any) -> Any:
        git(root, "checkout", "-qb", "elsewhere", before)
        return does(*given, **named)

    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    capsys.readouterr()
    with patch.object(locks, "close_migration_slots", switches):
        assert harness_cli.main(typed) == 3
    assert capsys.readouterr().out == (
        f"repo BLOCKED The root was moved to {before[:12]} meanwhile, which does not"
        f" hold commit {tip}. Nothing was removed. Look at the root with"
        " checkout-audit before you land this again.\n"
    )
    spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
    assert spec["item"]["status"] == "in_progress"
    assert task(root).exists() == (source == "there")
    git(root, "checkout", "-q", "main")
    assert harness_cli.main(typed) == 0 and not task(root).exists()


@pytest.mark.parametrize("how", ["first", "again", "again, source gone"])
def test_the_root_is_read_once_more_right_before_the_item_is_closed(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    git(root, "remote", "remove", "origin")
    before = git(root, "rev-parse", "HEAD")
    tip = commit(task(root), "b", "feature")
    if how != "first":
        assert lands(cfg, root, cleanup="gone" in how)["ok"]
    item = work.start_work(
        cfg, root, ACTOR, title="Open", offline=True, raw_files=["b"]
    )["item"]["id"]
    does = land.land_branch

    def leaves(*given: Any, **named: Any) -> Any:
        report = does(*given, **named)
        git(root, "checkout", "-qb", "elsewhere", before)
        return report

    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    capsys.readouterr()
    with patch.object(land, "land_branch", leaves):
        assert harness_cli.main([*typed, "--keep"]) == 3
    first, second, third = capsys.readouterr().out.splitlines()[:3]
    assert first.endswith(
        f"APPLIED, do not re-apply: commit {tip} is on the root checkout of repo."
    )
    assert second == (
        f"Work {item} is still open: the root was read once more before the close. The"
        f" root was moved to {before[:12]} meanwhile, which does not hold commit {tip}."
        " Look at the root with checkout-audit before you land this again."
    )
    same = shlex.join(["harness", *typed, "--keep"])
    assert third == f"When the root holds it again, run `{same}`."
    spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
    assert spec["item"]["status"] == "in_progress"
    git(root, "checkout", "-q", "main")
    assert harness_cli.main([*typed, "--keep"]) == 0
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
    part = git(root, "rev-parse", landed + "~1")
    command = f"git cherry-pick -x --keep-redundant-commits {part} {landed}"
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


def way_back(root: Path, said: str, name: str = "anew") -> None:
    """Run the command of the sentence as it is printed, and land that."""
    anew = root.parent / name
    git(root, "worktree", "add", "-qb", name, str(anew))
    command = next(x for x in said.split("`") if x.startswith("git cherry-pick"))
    git(anew, *shlex.split(command)[1:])


def test_the_way_back_brings_in_nothing_that_the_source_had_not_landed(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    before = git(root, "rev-parse", "HEAD")
    commit(task(root), "b", "feature")
    assert lands(cfg, root, cleanup=False)["applied"]
    commit(root, "other", "of somebody else")
    line = git(root, "rev-parse", "HEAD")
    # Another line takes the root in and takes the whole merge back.
    git(root, "checkout", "-q", "-B", "main", before)
    commit(root, "c", "local")
    git(root, "merge", "-q", "--no-edit", line)
    git(root, "revert", "--no-edit", "-m", "1", "HEAD")
    assert not (root / "b").exists() and not (root / "other").exists()
    (said,) = taken_back(lands(cfg, root, cleanup=False))
    way_back(root, said)
    assert lands(cfg, root, "anew")["applied"]
    assert (root / "b").exists() and not (root / "other").exists()
    assert taken_back(lands(cfg, root, cleanup=False)) == []


@pytest.mark.parametrize("how", ["picked", "seen", "picked in the source"])
def test_what_was_taken_back_is_said_through_later_landings_until_it_is_back(
    cfg: paths.HarnessPaths, root: Path, how: str
) -> None:
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["applied"]
    landed = git(root, "rev-parse", "HEAD")
    git(root, "revert", "--no-edit", landed)
    back = git(root, "rev-parse", "HEAD")
    starts, said = f"Commit {back[:12]} took back", ""
    for name in ("d", "e"):
        # The source goes on. Each landing says it, and so does each later try.
        commit(task(root), name, "more")
        for _ in range(2):
            (said,) = taken_back(lands(cfg, root, cleanup=False))
            assert said.startswith(starts) and landed[:12] in said, said
    assert not (root / "b").exists()
    if how == "picked":
        way_back(root, said)
        assert lands(cfg, root, "anew")["applied"]
    elif how == "seen":
        git(task(root), "rebase", "-q", "main")
    else:
        # It is still there in the source, so nothing comes onto the root by that.
        pick = ["cherry-pick", "-x", "--keep-redundant-commits", landed]
        git(task(root), *pick)
    commit(task(root), "f", "more")
    for _ in range(2):
        still = taken_back(lands(cfg, root, cleanup=False))
        assert bool(still) == (how == "picked in the source"), still
    assert (root / "b").exists() == (how == "picked")
    if how == "picked":
        # Taken back once more, it is said once more. So the first landing is known after
        # all the later ones, and not only what was missing when they were made.
        git(root, "revert", "--no-edit", landed)
        assert taken_back(lands(cfg, root, cleanup=False)) != []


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
            (row,) = records(cfg, root).rows.values()
            assert row.onto == before
            # What an older build reads, and no row of the table.
            db.execute("DELETE FROM landings")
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


def test_published_pairs_are_kept_beside_the_landings_and_bounded(
    cfg: paths.HarnessPaths, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(task(root), "b", "feature")
    assert lands(cfg, root, cleanup=False)["ok"]
    (row,) = records(cfg, root).rows.values()

    def pairs(*numbers: int) -> list[landings.Published]:
        return [landings.Published(f"{n:040x}", f"{n + 1:040x}") for n in numbers]

    with radar.open_db(cfg, root, write=True) as db:
        landings.publish(db, "repo", pairs(1, 2, 3))
        # The same again is one row, and what a landing wrote stays what it is.
        again = landings.Published(row.source_oid, "f" * 40)
        landings.publish(db, "repo", [*pairs(3), again])
        landings.publish(db, "other", pairs(1))
        with pytest.raises(HarnessError):
            landings.publish(db, "repo", [landings.Published("HEAD", "f" * 40)])
    found = records(cfg, root)
    assert found.rows == {row.source_oid: row}
    assert found.published == [again, *pairs(3, 2, 1)]
    assert found.became(row.source_oid) == [row.commit, "f" * 40]
    assert found.became("e" * 40) == []
    monkeypatch.setattr(landings, "KEPT", 2)
    asked: list[str] = []
    counts: list[int] = []
    with radar.open_db(cfg, root, write=True) as db:
        db.set_trace_callback(asked.append)
        for many in (range(9, 10), range(10, 1010)):
            asked.clear()
            landings.publish(db, "repo", pairs(*many))
            counts.append(len(asked))
        both = landings.read(db, ["repo", "other"])
    assert counts == [3, 3]
    assert both["repo"].published == pairs(1009, 1008)
    assert both["other"].published == pairs(1)


def test_the_board_keeps_its_marks_beside_another_repository(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    commit(task(root), "b", "feature")
    assert lands(cfg, root, cleanup=False)["ok"]
    commit(root, "e", "the root goes on")
    radar.claim_paths(cfg, root, radar.Actor("peer", "codex", True), ["a"])

    def board() -> dict[str, Any]:
        return unit_board.observe(cfg, root, now=int(time.time()))

    def shown() -> list[tuple[Any, ...]]:
        rows = (u for u in board()["units"] if u["repo"] == "repo")
        return sorted((u["kind"], u["id"], u.get("applied", False)) for u in rows)

    alone = shown()
    assert [kind for kind, _, _ in alone] == ["branch", "claim"] and alone[0][2]
    (root / ".git/info/exclude").write_text("/child\n")
    git(root, "clone", "-q", str(root), str(root / "child"))
    assert shown() == alone
    # Git that cannot answer has not said that nothing was landed.
    with patch.object(parity, "reached", side_effect=HarnessError("leak_git_failed")):
        unread = board()
    assert not [u for u in unread["units"] if u.get("applied")]
    assert "history_unreadable" in {i["reason"] for i in unread["unknowns"]}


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
