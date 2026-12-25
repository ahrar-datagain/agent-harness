"""A landing that was not finished, and the same landing typed again.

Git says whether the root holds a commit. The record says only which commit a source
became. Everything here follows from these two.
"""

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import (
    gc,
    land,
    landed_sources,
    landings,
    locks,
    merge_preview,
    parity,
    paths,
    radar,
    unit_board,
    work,
)
from harness_core.errors import HarnessError, value_free_main

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LINE = "refs/remotes/origin/main"
# The version that was installed before the first one with a row for each attempt.
OLDER = "6731eabaa555dbc283bf1e021b2e85ab1fa8883b"
OLDER_SAID = (
    "An older version landed it and did not write down where that began, so nobody can"
    " tell from here whether the root still has all of it."
)
ACTOR = radar.Actor("writer", "codex", True)


def git(repo: Path, *args: str, data: str = "", at: str = "") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env={**os.environ, "GIT_COMMITTER_DATE": at} if at else None,
        input=data,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout.strip()


def commit(repo: Path, path: str, value: str, at: str = "") -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(value + "\n")
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", f"{path} {value}", at=at)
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
    # Git's logs say that the root and its line were there before the branch was made.
    commit(repo, "a", "initial", at="2026-12-01T00:00:00+00:00")
    git(repo, "update-ref", LINE, "HEAD", at="2026-12-01T00:00:00+00:00")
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


def pinned(root: Path, source: str, *words: str) -> str:
    """The printed command for the same landing again: by commit, not by a name."""
    more = ("--repo=.", f"--workspace={root}")
    return shlex.join(["harness", "land", source, *words, *more])


def still_here(root: Path, tip: str, place: Path | None = None, why: str = "") -> str:
    """What a later try says of a source that is still there. It removes nothing."""
    if why:
        return f"Still here: the checkout '{place}' and the branch 'topic'. {why}"
    ref = f"git -C {root} update-ref -d refs/heads/topic {tip}"
    if place is None:
        return f"Still here: the branch 'topic'. If nobody uses it, `{ref}` removes it."
    looks = (
        f'test "$(git -C {place} rev-parse HEAD) $(git -C {place} symbolic-ref HEAD)"'
        f" = '{tip} refs/heads/topic'"
    )
    return (
        f"Still here: the checkout '{place}' and the branch 'topic'. If nobody uses it,"
        f" `{looks} && git -C {root} worktree remove {place} && {ref}` removes it, with"
        " whatever Git ignores in there by then."
    )


# As it was before the time of a row was written down.
OLDER_TABLE = (
    "CREATE TABLE landed(id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL,"
    " row TEXT NOT NULL, UNIQUE(repo, row))"
)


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
    tip = commit(task(root), "b", "feature")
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
    # A lock says that somebody wants to keep it, so nothing says how it goes.
    here = still_here(root, tip, task(root), f"'{task(root)}' is locked.")
    left = (
        f"The source is still here: '{task(root)}' is locked. Unlock it with `{unlock}`."
        " Run the same landing again to finish it. That removes nothing more."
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
    # What it did is done. It names what is left, and leaves it to a person.
    second = types(0)
    assert second[0] == f"ALREADY APPLIED, do not re-apply: {where}"
    assert "land (repo): ALREADY_APPLIED" in second and "  - " not in "\n".join(second)
    assert f"  [warning] {here}" in second
    said = json.loads("\n".join(types(0, "--json")))
    assert said["already_applied"] and not said["applied"] and said["ok"]
    assert (said["landed_sha"], said["cleanup"]) == (landed, None)
    subprocess.run(shlex.split(unlock), check=True, capture_output=True, timeout=20)
    here = still_here(root, tip, task(root))
    assert f"  [warning] {here}" in types(0) and task(root).is_dir()
    # The command it names, run as printed.
    subprocess.run(["sh", "-c", here.split("`")[1]], check=True, timeout=20)
    assert not task(root).exists() and not git(root, "branch", "--list", "topic")
    # With nothing left to name the source, its record still says what it became.
    assert types(0)[0] == second[0]
    assert types(0, "--keep")[0] == second[0]
    assert subjects(root) == told and told.count("b feature") == 1


def _claimed(cfg: paths.HarnessPaths, root: Path) -> None:
    radar.claim_paths(cfg, task(root), radar.Actor("peer", "codex", True), ["b"])


# What keeps a source, as the first try says it and as a later one does.
KEPT = {
    "dirty": (
        "'{task}' has uncommitted changes.",
        "'{task}' has files that are in no commit: 'b'.",
    ),
    "claimed": ("'{task}' is claimed by peer.", "'{task}' is claimed by peer."),
    "files outside Git": (
        "'{task}' holds files outside Git: 'notes.txt'.",
        "'{task}' has files that are in no commit: 'notes.txt'.",
    ),
    "a running rebase": (
        "'{task}' has a Git operation in progress.",
        "'{task}' has a Git operation in progress, or files whose changes Git was told"
        " not to show.",
    ),
}


@pytest.mark.parametrize("why", KEPT)
def test_no_try_removes_a_source_that_is_in_use_or_says_how(
    cfg: paths.HarnessPaths, root: Path, why: str
) -> None:
    (root / ".git/info/exclude").write_text("notes.txt\n")
    tip = commit(task(root), "b", "feature")
    does = locks.close_migration_slots

    def meanwhile(*given: Any, **named: Any) -> Any:
        # Somebody begins to use it right after the root has moved.
        if why == "dirty":
            (task(root) / "b").write_text("draft")
        elif why == "claimed":
            _claimed(cfg, root)
        elif why == "files outside Git":
            (task(root) / "notes.txt").write_text("mine")
        else:
            slot = Path(git(task(root), "rev-parse", "--absolute-git-dir"))
            (slot / "rebase-merge").mkdir()
        return does(*given, **named)

    with patch.object(locks, "close_migration_slots", meanwhile):
        report = lands(cfg, root)
    assert (report["verdict"], report["ok"]) == ("APPLIED_INCOMPLETE", False), report
    first, later = (said.format(task=task(root)) for said in KEPT[why])
    assert report["apply_error"] == (
        f"Applied locally. The source is still here: {first} Run the same landing again"
        " to finish it. That removes nothing more."
    )
    report = lands(cfg, root)
    assert (report["verdict"], report["ok"]) == ("ALREADY_APPLIED", True), report
    assert report["warnings"] == [still_here(root, tip, task(root), later)]
    assert task(root).is_dir() and git(root, "rev-parse", "topic") == tip
    # Kept on purpose, there is nothing to say.
    assert lands(cfg, root, cleanup=False)["warnings"] == []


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
    for _ in range(3):
        report = lands(cfg, root)
        assert (report["verdict"], report["ok"]) == ("ALREADY_APPLIED", True), report
        assert report["warnings"] == [still_here(root, first, place)]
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


@pytest.mark.parametrize("at", ["after the move", "before the removal"])
def test_what_is_put_in_the_place_of_a_source_meanwhile_is_not_removed(
    cfg: paths.HarnessPaths, root: Path, at: str
) -> None:
    tip = commit(task(root), "b", "feature")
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
    assert made == [parity.registration(task(root))]
    assert (report["verdict"], report["ok"]) == ("APPLIED_INCOMPLETE", False), report
    assert (
        f"The source is still here: '{task(root)}' is not the one that was there when"
        " this landing began." in report["apply_error"]
    )
    assert git(root, "rev-parse", "topic") == tip
    for _ in range(2):
        assert lands(cfg, root)["ok"] and task(root).is_dir()


@pytest.mark.parametrize("log", [True, False], ids=["with a log", "no log"])
@pytest.mark.parametrize("swapped", [True, False], ids=["made again", "the same"])
def test_a_bare_branch_goes_only_where_its_log_says_that_it_is_the_same(
    cfg: paths.HarnessPaths, root: Path, log: bool, swapped: bool
) -> None:
    tip = commit(task(root), "b", "feature")
    git(root, "worktree", "remove", str(task(root)))
    if not log:
        git(root, "config", "core.logAllRefUpdates", "false")
        git(root, "branch", "-D", "topic")
        git(root, "branch", "topic", tip)
    does = locks.close_migration_slots

    def meanwhile(*given: Any, **named: Any) -> Any:
        if swapped:
            git(root, "branch", "-m", "topic", "original")
            git(root, "branch", "topic", tip)
        return does(*given, **named)

    with patch.object(locks, "close_migration_slots", meanwhile):
        report = lands(cfg, root)
    goes = log and not swapped
    assert report["applied"] and report["ok"] is goes, report
    assert bool(git(root, "branch", "--list", "topic")) is not goes
    why = (
        "'topic' is not the one that was there when this landing began."
        if log
        else "Git keeps no log of the branch 'topic', so nobody can tell if it is the one"
        " that was there when this landing began."
    )
    assert (f"The source is still here: {why}" in report["apply_error"]) is not goes
    if not goes:
        (said,) = lands(cfg, root)["warnings"]
        # What the landing brought is known. What else is the branch's own, only its log says.
        assert said == (
            still_here(root, tip)
            if log
            else "Still here: the branch 'topic'. Git's logs do not say any more where the"
            " root stood when it was made, so nobody can tell from here what of it is its own."
        )


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "removed"])
def test_a_later_try_removes_no_branch_that_was_made_in_the_same_second(
    cfg: paths.HarnessPaths, root: Path, monkeypatch: pytest.MonkeyPatch, kept: bool
) -> None:
    tip = commit(task(root), "b", "feature")
    git(root, "worktree", "remove", str(task(root)))
    git(root, "branch", "-D", "topic")
    # Git writes the second and no more, so both logs are the same to the letter.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-22T00:00:00+00:00")
    git(root, "branch", "topic", tip)
    first = parity.branch_identity(root, "topic")
    assert lands(cfg, root, cleanup=not kept)["ok"]
    if kept:
        git(root, "branch", "-D", "topic")
    git(root, "branch", "topic", tip)
    assert first and parity.branch_identity(root, "topic") == first
    for _ in range(2):
        report = lands(cfg, root)
        assert report["verdict"] == "ALREADY_APPLIED" and report["ok"], report
        assert git(root, "rev-parse", "topic") == tip
        assert report["warnings"] == [still_here(root, tip)]


def test_new_work_on_a_branch_is_not_taken_for_what_its_folder_had_landed(
    cfg: paths.HarnessPaths, root: Path
) -> None:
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
    assert not records(cfg, root).landed
    (attempt,) = records(cfg, root).begun
    assert attempt.source_oid == git(root, "rev-parse", "topic")
    assert not attempt.applied
    planned = attempt.commit
    assert git(root, "cat-file", "-t", planned) == "commit"
    assert land.land_branch(cfg, root, ACTOR, "topic")["verdict"] == (
        "UP_TO_DATE" if moved else "READY"
    )
    report = lands(cfg, root)
    assert report["ok"] and report["applied"] != moved, report
    assert subjects(root) == ["a initial", "c local", "b feature"]
    # Only a run that moves the root itself knows what it may remove.
    assert task(root).exists() is moved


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
    left = list(dict.fromkeys(x.source_oid for x in records(cfg, root).begun))
    # The one that was just landed, the latest before it, and what is still in use.
    assert left[0] == tip and left[-3:] == [oid(2), oid(1), oid(0)]
    assert left[1:-3] == [oid(n) for n in range(29, 9, -1)], left
    # A record of a commit that was never on the root changes nothing.
    assert land.land_branch(cfg, root, ACTOR, "held")["verdict"] == "READY"


@pytest.mark.parametrize("table", ["none", "of an older version"])
def test_landings_recorded_at_the_same_moment_are_all_kept(
    cfg: paths.HarnessPaths, root: Path, table: str
) -> None:
    # The store is there before two processes write to it at once.
    with radar.open_db(cfg, root, write=True) as db:
        if table != "none":
            db.execute(OLDER_TABLE)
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
    found = records(cfg, root).begun
    assert len(found) == 50 and all(x.at for x in found)


@pytest.mark.parametrize("damage", ["{", "[1, 2, 3]", '{"topic": 4}', '"text"'])
def test_a_damaged_record_stops_no_landing(
    cfg: paths.HarnessPaths, root: Path, damage: str
) -> None:
    commit(task(root), "b", "feature")
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?)", ("last_apply:repo", damage)
        )
        landings.remember(db, "repo", landings.Landing("x", "a" * 40, "b" * 40, ["x"]))
        db.execute("UPDATE landed SET row=?", (damage,))
    report = lands(cfg, root)
    assert report["ok"] and report["applied"], report
    assert [x for x in report["warnings"] if x.startswith("The record of earlier")]
    assert not records(cfg, root).damaged


@pytest.mark.parametrize("fields", [3, 4], ids=["oldest", "older"])
def test_what_an_older_version_wrote_is_read_and_moves_into_the_table(
    cfg: paths.HarnessPaths, root: Path, fields: int
) -> None:
    tip = commit(task(root), "b", "feature")
    git(root, "merge", "-q", "--ff-only", tip)
    names = ["topic", "refs/heads/topic", str(task(root))]
    old = json.dumps(["topic", tip, tip, names][:fields])
    with radar.open_db(cfg, root, write=True) as db:
        db.execute("INSERT INTO meta(key,value) VALUES('last_apply:repo',?)", (old,))
    (row,) = records(cfg, root).landed
    # What it did not write is not known, and stands for nothing.
    assert row.older and (row.line, row.work_id, row.applied) == ("", "", False)
    commit(root, "c", "the root went on")
    report = lands(cfg, root)
    assert report["ok"] and report["landed_sha"] == tip, report
    assert report["warnings"] == [still_here(root, tip, task(root), OLDER_SAID)]
    commit(task(root), "d", "more")
    does = land._run_git  # pyright: ignore[reportPrivateUsage]

    def refuses(repo: Path, args: list[str], **more: Any) -> Any:
        if args[0] == "merge":
            return subprocess.CompletedProcess(args, 1, "", "")
        return does(repo, args, **more)

    def saved() -> list[Any]:
        with radar.open_db(cfg, root) as db:
            asked = "SELECT value FROM meta WHERE key='last_apply:repo'"
            return json.loads(db.execute(asked).fetchone()[0])

    # An attempt that never got there takes nothing away from the older version.
    with patch.object(land, "_run_git", refuses):
        assert not lands(cfg, root, cleanup=False)["applied"]
    assert saved()[1] == tip
    assert lands(cfg, root)["applied"]
    # Nobody knows when that one was landed.
    assert [x.at for x in records(cfg, root).landed if x.source_oid == tip] == [0]
    # What this version writes is what the older ones look for: where the source came
    # from, the commit while it is HEAD, the tip and the names, in this order.
    source, landed, oid, spelt = saved()
    assert (source, landed) == ("topic", git(root, "rev-parse", "HEAD"))
    assert len(oid) == 40 and source in spelt


def test_a_landing_has_the_time_when_it_was_written_down_first(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    """Also beside a version that has no such column, and whose table this one goes on with."""
    a, b = "a" * 40, "b" * 40
    rows = [landings.Landing(name, a, b, [name], onto=a) for name in ("x", "y", "z")]
    raw = [
        json.dumps({"source": x.source, "commit": a, "source_oid": b, "names": []})
        for x in rows
    ]
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(OLDER_TABLE)
        older = "INSERT OR IGNORE INTO landed(repo,row) VALUES('repo',?)"
        db.execute(older, (raw[0],))
    assert [(x.source, x.at) for x in records(cfg, root).begun] == [("x", 0)]
    for now, row in ((100, rows[1]), (200, rows[1]), (300, rows[2])):
        with (
            patch.object(time, "time", lambda now=now: now + 0.9),
            radar.open_db(cfg, root, write=True) as db,
        ):
            landings.remember(db, "repo", row)
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(older, (raw[1],))
    found = records(cfg, root).begun
    assert [(x.source, x.at) for x in found] == [
        ("y", 0),
        ("z", 300),
        ("y", 100),
        ("x", 0),
    ]
    # The time makes no other landing of it.
    assert found[1:3] == rows[:0:-1]
    with radar.open_db(cfg, root, write=True) as db:
        landings.drop(db, "repo", found[1:2])
    assert [x.at for x in records(cfg, root).begun] == [0, 100, 0]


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
    assert git(root, "rev-parse", "HEAD") == double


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
            db.execute("DELETE FROM landed")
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
    tip = commit(task(root), "b", "feature")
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
    assert pinned(root, tip, "--apply", f"--work={item}") in first[4]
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
    tip = commit(task(root), "b", "feature")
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
    # Before it was about to move the root there is no landing that a name could lose.
    words = ["--apply", *(["--json"] if as_json else []), f"--work={item}"]
    again = pinned(root, tip if applied else "topic", *words)
    if as_json:
        moves = {"root_before": before, "root_intended": tip, "root_at": head}
        assert json.loads(said.out) == {
            "ok": False,
            "code": "interrupted",
            "applied": applied,
            "landed_sha": head if applied else "",
            "root_moved": applied,
            **(moves if applied else {}),
            "repo": "repo",
            "work_id": item,
            "next_command": again,
        }
    elif applied:
        assert said.out.splitlines() == [
            f"APPLIED, do not re-apply: commit {head} is on the root checkout of repo.",
            "Interrupted. That was after the commit had come to the root. This command"
            f" finishes the landing: `{again}`.",
        ]
    else:
        assert said.out == (
            "Interrupted. This landing has applied nothing, and the root has not moved.\n"
        )
    gone = not task(root).exists()
    assert harness_cli.main(shlex.split(again)[1:]) == 0
    assert git(root, "rev-parse", "main:b") and subjects(root)[1:] == ["b feature"]
    # Whoever applied it removes the source. The command after that leaves it alone.
    assert task(root).exists() is (applied and not gone)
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

    # An option before the source, as well as one after it.
    typed = ["land", "--repo", "repo", "topic", "--apply", "--keep"]
    typed += ["--workspace", str(root), *(["--json"] if as_json else [])]
    capsys.readouterr()
    with patch.object(locks, "close_migration_slots", interrupts):
        assert value_free_main(lambda: harness_cli.main(typed)) == 130
    said = capsys.readouterr().out
    later = git(root, "rev-parse", "topic")
    again = pinned(root, tip, *["--apply", "--keep", "--json"][: 2 + as_json])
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
            "Interrupted. That was after the commit had come to the root."
            f" {told} This finishes the landing without them: `{again}`.",
        ]
    for words in (
        shlex.split(again)[1:],
        [x for x in again.split()[1:] if x != "--keep"],
    ):
        assert harness_cli.main(words) == 0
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
    does = land._peer_edits  # pyright: ignore[reportPrivateUsage]

    def switches(*given: Any) -> Any:
        git(root, "checkout", "-qb", "elsewhere", before)
        return does(*given)

    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    capsys.readouterr()
    with patch.object(land, "_peer_edits", switches):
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
    assert harness_cli.main(typed) == 0
    assert task(root).exists() == (source == "there")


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
    same = pinned(root, tip, "--apply", "--keep", f"--work={item}")
    assert third == f"When the root holds it again, run `{same}`."
    spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
    assert spec["item"]["status"] == "in_progress"
    git(root, "checkout", "-q", "main")
    assert harness_cli.main([*typed, "--keep"]) == 0
    spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
    assert spec["item"]["status"] == "landed"


def types(
    capsys: pytest.CaptureFixture[str], status: int, words: Sequence[str] | str
) -> str:
    """What a command prints. A printed one is run as it is printed."""
    capsys.readouterr()
    given = shlex.split(words)[1:] if isinstance(words, str) else words
    assert value_free_main(lambda: harness_cli.main(list(given))) == status
    return capsys.readouterr().out


def an_item(cfg: paths.HarnessPaths, root: Path, title: str, *files: str) -> str:
    started = work.start_work(
        cfg, root, ACTOR, title=title, offline=True, raw_files=files or ["b"]
    )
    return str(started["item"]["id"])


def state_of(cfg: paths.HarnessPaths, root: Path, item: str) -> str:
    spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
    return str(spec["item"]["status"])


@pytest.mark.parametrize("last", ["the loser", "the winner"])
def test_two_attempts_for_one_source_both_stay_and_the_one_on_the_root_counts(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    last: str,
) -> None:
    git(root, "remote", "remove", "origin")
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    item = an_item(cfg, root, "Won")
    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    typed.append("--json")
    does = land._write_down  # pyright: ignore[reportPrivateUsage]
    said: list[str] = []

    def another(*given: Any, **named: Any) -> None:
        if said:
            return does(*given, **named)
        if last == "the winner":
            does(*given, **named)
        said.append("")
        # A second command lands the same source in the meantime, as another commit.
        with (
            patch.dict("os.environ", GIT_COMMITTER_DATE="2026-12-22T00:00:00+00:00"),
            patch.object(work, "land_work", side_effect=KeyboardInterrupt),
        ):
            assert value_free_main(lambda: harness_cli.main(typed)) == 130
        said[0] = capsys.readouterr().out
        if last == "the loser":
            does(*given, **named)

    with patch.object(land, "_write_down", another):
        assert harness_cli.main(typed) == 3
    landed = git(root, "rev-parse", "HEAD")
    results = {x.commit for x in records(cfg, root).begun}
    assert len(results) == 2 and landed in results
    winner = json.loads(said[0])
    assert winner["applied"] and winner["landed_sha"] == landed
    done = json.loads(types(capsys, 0, winner["next_command"]))
    assert done["landed_sha"] == landed and state_of(cfg, root, item) == "landed"
    assert subjects(root) == ["a initial", "c local", "b feature"]


@pytest.mark.parametrize("how", ["made again", "went on"])
@pytest.mark.parametrize("then", ["finish", "land the new one"])
def test_a_name_that_moved_on_is_refused_for_an_item_that_waits(
    cfg: paths.HarnessPaths,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    how: str,
    then: str,
) -> None:
    git(root, "remote", "remove", "origin")
    first = commit(task(root), "b", "feature")
    commit(root, "c", "local")
    item = an_item(cfg, root, "Waits", "b", "d")
    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    typed += ["--keep"] if how == "went on" else []
    with patch.object(work, "land_work", side_effect=KeyboardInterrupt):
        types(capsys, 130, typed)
    landed = git(root, "rev-parse", "HEAD")
    if how == "made again":
        # Its name and its folder are free again, and somebody takes them.
        git(root, "worktree", "add", "-qb", "topic", str(task(root)), "main")
    second = commit(task(root), "d", "more")
    said = types(capsys, 3, typed).splitlines()
    assert said[0] == (
        f"repo BLOCKED Work {item} has a landing that is not finished: commit"
        f" {first[:12]} of topic is on the root as {landed[:12]}. 'topic' is commit"
        f" {second[:12]} now, which is not in it. Nothing was changed."
    )
    words = ["--apply", *(["--keep"] if how == "went on" else []), f"--work={item}"]
    ways = pinned(root, first, *words), pinned(root, second, *words)
    assert said[1:] == [
        f"To finish that landing: `{ways[0]}`.",
        f"To land what the name is now: `{ways[1]}`.",
    ]
    told = json.loads(types(capsys, 3, [*typed, "--json"]))
    assert (told["code"], told["applied"]) == ("name_moved_on", False)
    assert (told["landed_source"], told["source_now"]) == (first, second)
    assert git(root, "rev-parse", "HEAD") == landed and task(root).is_dir()
    if then == "finish":
        types(capsys, 0, ways[0])
        assert git(root, "rev-parse", "HEAD") == landed
    else:
        types(capsys, 0, ways[1])
        assert (root / "d").read_text() == "more\n"
        # That very commit is landed now, so its name means nothing else any more.
        assert types(capsys, 0, typed).startswith("ALREADY APPLIED")
    assert state_of(cfg, root, item) == "landed"
    # Neither is a run that knows what it may remove.
    assert git(root, "rev-parse", "topic") == second and task(root).is_dir()


@pytest.mark.parametrize("source", ["its name", "its folder"])
def test_each_command_that_is_printed_runs_the_tests_as_the_typed_one_does(
    cfg: paths.HarnessPaths,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    git(root, "remote", "remove", "origin")
    (root / ".git/info/exclude").write_text(".venv\n.pytest_cache/\n__pycache__/\n")
    commit(root, "pytest.ini", "[pytest]")
    git(task(root), "merge", "-q", "--ff-only", "main")
    for place in (root, task(root)):
        (place / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    first = commit(task(root), "tests/test_b.py", "def test_b() -> None:\n    pass")
    commit(root, "c", "local")
    item = an_item(cfg, root, "Tested", "tests/test_b.py")
    named = "topic" if source == "its name" else str(task(root))
    typed = ["land", named, "--apply", "--keep", "--work", item]
    typed += ["--workspace", str(root), "--json"]
    with patch.object(work, "land_work", side_effect=KeyboardInterrupt):
        types(capsys, 130, typed)
    second = commit(task(root), "tests/test_c.py", "def test_c() -> None:\n    pass")
    told = json.loads(types(capsys, 3, [*typed, "--run-tests"]))
    assert (told["landed_source"], told["source_now"]) == (first, second)
    # A checkout with edits is not that commit, and no other one is looked for.
    (task(root) / "draft").write_text("draft")
    said = json.loads(types(capsys, 3, told["other_command"]))
    assert "--run-tests requires" in " ".join(said["reasons"])
    (task(root) / "draft").unlink()
    done = json.loads(types(capsys, 0, told["other_command"]))
    assert done["applied"] and done["receipt"]["run_tests"], done
    assert (root / "tests/test_c.py").exists() and task(root).is_dir()


@pytest.mark.parametrize("moved", [False, True], ids=["got nowhere", "cut off"])
def test_an_attempt_stops_its_own_name_and_no_other_branch_of_the_item(
    cfg: paths.HarnessPaths, root: Path, moved: bool
) -> None:
    git(root, "branch", "follow-up")
    git(root, "worktree", "add", "-q", str(root.parent / "next"), "follow-up")
    tip = commit(task(root), "b", "feature")
    commit(root.parent / "next", "d", "follow-up")
    item = an_item(cfg, root, "Several", "b", "d")
    cut_off(cfg, root, moved=moved, work_id=item)
    # Then its commit is there by itself, or was there already.
    git(root, "merge", "-q", "--ff-only", tip)
    commit(task(root), "b", "went on")
    own = lands(cfg, root, work_id=item, cleanup=False)
    assert own["code"] == "name_moved_on" and own["landed_source"] == tip, own
    other = lands(cfg, root, "follow-up", work_id=item, cleanup=False)
    assert other["applied"] and other["ok"], other


@pytest.mark.parametrize("line", [LINE, "refs/remotes/origin/stage", ""])
def test_only_a_landing_on_the_same_line_is_one_to_come_back_to(
    cfg: paths.HarnessPaths, root: Path, line: str
) -> None:
    held = git(root, "rev-parse", "HEAD")
    item = an_item(cfg, root, "Waits")
    row = landings.Landing(
        *("before", held, "c" * 40, ["before"], list[str](), held, line, item),
        applied=True,
    )
    with radar.open_db(cfg, root, write=True) as db:
        landings.remember(db, "repo", row)
    commit(task(root), "b", "feature")
    report = lands(cfg, root, work_id=item)
    assert (report.get("code") == "name_moved_on") is (line == LINE), report
    # Whoever names no item, or another one, did not mean that landing.
    assert lands(cfg, root)["applied"] is (line == LINE)


def test_a_printed_command_works_once_git_has_dropped_the_source(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(root, "remote", "remove", "origin")
    tip = commit(task(root), "b", "feature")
    commit(root, "c", "local")
    item = an_item(cfg, root, "Late")
    typed = ["land", "topic", "--apply", "--work", item, "--workspace", str(root)]
    with patch.object(work, "land_work", side_effect=KeyboardInterrupt):
        said = json.loads(types(capsys, 130, [*typed, "--json"]))
    git(root, "reflog", "expire", "--expire=now", "--all")
    git(root, "gc", "-q", "--prune=now")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "cat-file", "-e", tip)
    done = json.loads(types(capsys, 0, said["next_command"]))
    assert done["landed_sha"] == git(root, "rev-parse", "HEAD")
    assert state_of(cfg, root, item) == "landed"


def test_an_attempt_for_another_item_says_nothing_about_that_item(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    mine, theirs = (an_item(cfg, root, title) for title in ("Mine", "Theirs"))
    does = land._run_git  # pyright: ignore[reportPrivateUsage]

    def refuses(repo: Path, args: list[str], **more: Any) -> Any:
        if args[0] == "merge":
            return subprocess.CompletedProcess(args, 1, "", "")
        return does(repo, args, **more)

    with patch.object(land, "_run_git", refuses):
        assert not lands(cfg, root, work_id=theirs)["applied"]
    # The same commit gets there for somebody else.
    assert lands(cfg, root, work_id=mine, cleanup=False)["landed_sha"] == tip
    known = records(cfg, root)
    assert known.became(tip) == [tip]
    assert [x.applied for x in known.begun if x.work_id == theirs] == [False]
    assert not [x for x in known.landed if x.work_id == theirs]
    assert not known.for_item(theirs).landed
    assert [x.commit for x in known.for_item(mine).landed] == [tip]
    # Once it is asked for that item too, the root holds it for that one as well.
    assert lands(cfg, root, work_id=theirs, cleanup=False)["ok"]
    (own,) = records(cfg, root).for_item(theirs).landed
    assert (own.commit, own.line, own.applied) == (tip, LINE, True)


def test_results_on_two_sides_of_a_merge_are_named_and_not_chosen_from(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    fork = git(root, "rev-parse", "HEAD")
    tree = git(root, "rev-parse", f"{tip}^{{tree}}")
    sides = [
        git(root, "commit-tree", tree, "-p", fork, "-m", side)
        for side in ("one", "two")
    ]
    parents = [word for side in sides for word in ("-p", side)]
    both = git(root, "commit-tree", tree, *parents, "-m", "both")
    git(root, "merge", "-q", "--ff-only", both)
    with radar.open_db(cfg, root, write=True) as db:
        for side in sides:
            row = landings.Landing("topic", side, tip, ["topic"], onto=fork)
            landings.remember(db, "repo", replace(row, applied=True))
    report = lands(cfg, root)
    assert (report["code"], report["applied"]) == ("several_results", False), report
    assert all(side[:12] in report["apply_error"] for side in sides)
    assert git(root, "rev-parse", "HEAD") == both and task(root).is_dir()


@pytest.mark.parametrize("order", ["alone", "before", "after"])
@pytest.mark.parametrize("reverted", [False, True], ids=["", "taken back"])
def test_the_rows_of_the_build_in_between_are_read_with_the_others(
    cfg: paths.HarnessPaths, root: Path, order: str, reverted: bool
) -> None:
    tip = commit(task(root), "b", "feature")
    onto = commit(root, "c", "local")
    landed = git(root, "commit-tree", f"{tip}^{{tree}}", "-p", onto, "-m", "b feature")
    tree = git(root, "merge-tree", "--write-tree", onto, tip).splitlines()[0]
    landed = git(root, "commit-tree", tree, "-p", onto, "-m", "b feature")
    git(root, "merge", "-q", "--ff-only", landed)
    if reverted:
        git(root, "revert", "--no-edit", landed)
    head, item = git(root, "rev-parse", "HEAD"), an_item(cfg, root, "Between")
    between = {
        **{"source": "topic", "commit": landed, "source_oid": tip, "names": ["topic"]},
        **{"revisions": [], "registration": "1-2", "onto": onto, "line": LINE},
        **{"work_id": item, "branch": "topic", "checkout": "", "identity": ""},
        "beside": "",
    }
    planned = landings.Landing("topic", "d" * 40, tip, ["topic"], onto=onto)
    with radar.open_db(cfg, root, write=True) as db:
        if order == "before":
            landings.remember(db, "repo", planned)
        db.execute(
            "CREATE TABLE landings(id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT"
            " NULL, source_oid TEXT NOT NULL, row TEXT NOT NULL,"
            " UNIQUE(repo, source_oid))"
        )
        db.execute(
            "INSERT OR REPLACE INTO landings(repo,source_oid,row) VALUES(?,?,?)",
            ("repo", tip, json.dumps(between)),
        )
        if order == "after":
            landings.remember(db, "repo", planned)
    found = records(cfg, root)
    assert not found.damaged and landed in {x.commit for x in found.begun}
    # It did not say if the root had moved, so it is no landing to anybody before Git
    # was asked. The same landing once more asks, and finishes it for its item.
    assert not found.landed and not found.became(tip)
    report = lands(cfg, root)
    assert (report["verdict"], report["landed_sha"]) == ("ALREADY_APPLIED", landed)
    assert git(root, "rev-parse", "HEAD") == head
    assert bool(taken_back(report)) is reverted
    assert lands(cfg, root, work_id=item)["ok"]
    assert git(root, "rev-parse", "HEAD") == head
    assert records(cfg, root).for_item(item).became(tip) == [landed]


def cut_off(
    cfg: paths.HarnessPaths, root: Path, *, moved: bool, work_id: str = ""
) -> None:
    """A landing that is killed right before the root moves, or right after it."""
    does = land._advance  # pyright: ignore[reportPrivateUsage]

    def stops(*given: Any, **named: Any) -> Any:
        if moved:
            does(*given, **named)
        raise Killed

    with patch.object(land, "_advance", stops), pytest.raises(Killed):
        lands(cfg, root, work_id=work_id, cleanup=False)


def to_dev(root: Path, at: str = "HEAD") -> str:
    """Somebody puts the root on a branch of another line."""
    git(root, "checkout", "-qB", "dev", at)
    git(root, "update-ref", "refs/remotes/origin/dev", "HEAD")
    git(root, "branch", "-q", "--set-upstream-to=origin/dev")
    return "refs/remotes/origin/dev"


@pytest.mark.parametrize(
    "then", ["the printed command", "without its item", "never again"]
)
def test_a_landing_that_was_cut_off_is_held_to_its_line_whatever_comes_next(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str], then: str
) -> None:
    """The line it went to has to be deployed, and the one that has the commit later has not."""
    settings = '[land.environments.stage]\nbase_url = "https://app.example.org"'
    commit(root, ".harness.toml", settings + '\nrequire_deployed_on = ["origin/main"]')
    git(root, "update-ref", LINE, "HEAD")
    commit(task(root), "b", "feature")
    item = an_item(cfg, root, "Held")
    where = ["--workspace", str(root), "--json"]
    typed = ["land", "topic", "--apply", "--keep", *where]
    does = land._advance  # pyright: ignore[reportPrivateUsage]

    def stops(*given: Any, **named: Any) -> Any:
        does(*given, **named)
        raise KeyboardInterrupt

    with patch.object(land, "_advance", stops):
        named = ["--work", item] if then == "without its item" else []
        said = json.loads(types(capsys, 130, [*typed, *named]))
    landed = git(root, "rev-parse", "HEAD")
    assert said["applied"] and not records(cfg, root).landed
    assert [x.applied for x in records(cfg, root).begun] == [False]
    if then != "never again":
        again = said["next_command"] if then == "the printed command" else typed
        assert json.loads(types(capsys, 0, again))["landed_sha"] == landed
    done = [x for x in records(cfg, root).landed if x.applied]
    # What was begun for an item is not finished for it by somebody who names none.
    assert [(x.commit, x.line, x.work_id) for x in done] == (
        [(landed, LINE, "")] if then == "the printed command" else []
    )
    to_dev(root)
    close = ["work", "land", item, "--sha", landed, "--allow-cross-thread", *where]
    told = json.loads(types(capsys, 3, close))
    assert any(r.startswith("deployment_unproven: repo:") for r in told["reasons"])
    assert state_of(cfg, root, item) == "in_progress"
    if then == "never again":
        # Taken off that branch again, it is on the other line alone.
        git(root, "branch", "-f", "main", f"{landed}~1")
        types(capsys, 0, close)
        assert state_of(cfg, root, item) == "landed"


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "cut off"])
@pytest.mark.parametrize("ahead", [False, True], ids=["fast-forward", "replay"])
def test_a_close_without_a_commit_asks_for_the_same_deployment_after_a_cut_off_landing(
    cfg: paths.HarnessPaths,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    finished: bool,
    ahead: bool,
) -> None:
    settings = '[land.environments.stage]\nbase_url = "https://app.example.org"'
    commit(root, ".harness.toml", settings + '\nrequire_deployed_on = ["origin/main"]')
    git(root, "update-ref", LINE, "HEAD")
    git(task(root), "merge", "-q", "--ff-only", "main")
    started = work.start_work(
        cfg, task(root), ACTOR, title="Unnamed", offline=True, raw_files=["b"]
    )
    item = started["item"]["id"]
    commit(task(root), "b", "feature")
    if ahead:
        commit(root, "c", "local")
    if finished:
        assert lands(cfg, root, cleanup=False)["ok"]
    else:
        cut_off(cfg, root, moved=True)
    to_dev(root)
    done = ["work", "done", item, "--allow-cross-thread", "--workspace", str(root)]
    told = json.loads(types(capsys, 3, [*done, "--json"]))
    assert [r for r in told["reasons"] if r.startswith("deployment_unproven: repo:")]
    assert state_of(cfg, root, item) == "in_progress"


def test_a_branch_that_was_landed_twice_is_held_to_the_line_of_what_it_became(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = '[land.environments.stage]\nbase_url = "https://app.example.org"'
    commit(root, ".harness.toml", settings + '\nrequire_deployed_on = ["origin/main"]')
    git(root, "update-ref", LINE, "HEAD")
    git(task(root), "merge", "-q", "--ff-only", "main")
    item = work.start_work(
        cfg, task(root), ACTOR, title="Twice", offline=True, raw_files=["b"]
    )["item"]["id"]
    for n in ("one", "two"):
        # Its name alone says no more which of the two results is meant.
        commit(task(root), "b", n)
        commit(root, "c", n)
        assert lands(cfg, root, cleanup=False)["applied"]
    to_dev(root)
    done = ["work", "done", item, "--allow-cross-thread", "--json", "--workspace"]

    def refused(place: Path) -> str:
        told = json.loads(types(capsys, 3, [*done, str(place)]))
        assert state_of(cfg, root, item) == "in_progress"
        (said,) = [
            r for r in told["reasons"] if r.startswith("deployment_unproven: repo:")
        ]
        return said

    # In the root the item is judged by the commit that runs there. In its own folder it
    # is judged by the source, and then the command names the other one.
    landed = git(root, "rev-parse", "HEAD")
    assert "made of it" not in refused(root)
    said = refused(task(root))
    assert f"origin/main has what a landing made of it, {landed}. Close" in said
    named = said.split("`")[3]
    assert f"--sha={landed} --repo=repo" in named
    again = types(capsys, 3, named)
    assert "deployment_unproven: repo:" in again and "made of it" not in again


def test_what_git_cannot_say_of_a_cut_off_landing_closes_nothing(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    item = work.start_work(
        cfg, task(root), ACTOR, title="Silent", offline=True, raw_files=["b"]
    )["item"]["id"]
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    cut_off(cfg, root, moved=True)
    git(root, "update-ref", LINE, "HEAD")
    done = ["work", "done", item, "--allow-cross-thread", "--workspace", str(root)]
    asks = landings.went
    # Each time that it is asked, the first in the decision and the last right before
    # the item is closed.
    for silent in range(1, 9):
        asked = 0

        def once(*given: Any, silent: int = silent) -> list[landings.Landing]:
            nonlocal asked
            asked += 1
            if asked == silent:
                raise HarnessError("leak_git_failed")
            return asks(*given)

        with patch.object(landings, "went", once):
            closed = not value_free_main(lambda: harness_cli.main(done))
        assert (state_of(cfg, root, item) == "done") is closed
        assert closed is (asked < silent)
        if closed:
            assert silent > 2, capsys.readouterr()
            return
    pytest.fail("it was never closed")


def test_a_refused_landing_does_not_stand_for_its_item_once_its_commit_came_by_itself(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    item = work.start_work(
        cfg, task(root), ACTOR, title="Goes on", offline=True, raw_files=["b"]
    )["item"]["id"]
    tip = commit(task(root), "b", "feature")
    cut_off(cfg, root, moved=False, work_id=item)
    # Somebody else brings it to the line, and the writer goes on.
    git(root, "merge", "-q", "--ff-only", tip)
    git(root, "update-ref", LINE, "HEAD")
    commit(task(root), "b", "not published")
    done = ["work", "done", item, "--allow-cross-thread", "--json"]
    told = json.loads(types(capsys, 3, [*done, "--workspace", str(task(root))]))
    assert "parity_item_unpublished" in " ".join(told["reasons"]), told["reasons"]
    assert state_of(cfg, root, item) == "in_progress"


def test_an_attempt_that_got_nowhere_does_not_say_where_its_commit_is(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    item = an_item(cfg, root, "Elsewhere")
    cut_off(cfg, root, moved=False, work_id=item)
    dev = to_dev(root)
    git(root, "merge", "-q", "--ff-only", tip)
    assert lands(cfg, root, work_id=item, cleanup=False)["ok"]
    done = [x for x in records(cfg, root).landed if x.applied]
    assert [(x.commit, x.line, x.work_id) for x in done] == [(tip, dev, item)]


def by_an_older_version(root: Path, tmp_path: Path, how: str) -> None:
    """`topic` landed and removed by the version that was installed before this one."""
    if how == "as it leaves it":
        tip = git(root, "rev-parse", "topic")
        git(root, "merge", "-q", "--ff-only", "topic")
        git(root, "worktree", "remove", str(task(root)))
        git(root, "branch", "-qD", "topic")
        names = sorted(["topic", "refs/heads/topic", str(task(root))])
        with radar.open_db(paths.resolve(), root, write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('last_apply:repo',?)",
                (json.dumps(["topic", tip, tip, names]),),
            )
        return
    here, build = Path(__file__).parents[1], tmp_path / "older"
    there = ["git", "-C", str(here), "rev-parse", "-q", "--verify", OLDER + "^{commit}"]
    if subprocess.run(there, capture_output=True, timeout=20, check=False).returncode:
        pytest.skip("this copy has no history, so the older version is not in it")
    if not build.exists():
        build.mkdir()
        packed = tmp_path / "older.tar"
        git(here, "archive", "-o", str(packed), OLDER, "packages")
        shutil.unpack_archive(packed, build, filter="data")
    found = os.pathsep.join(str(x) for x in sorted(build.glob("packages/*/src")))
    typed = ["land", "topic", "--apply", "--workspace", str(root)]
    done = subprocess.run(
        [sys.executable, "-m", "harness_cli", *typed],
        env={**os.environ, "PYTHONPATH": found},
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert not done.returncode, done.stdout + done.stderr
    assert not git(root, "branch", "--list", "topic")


@pytest.mark.parametrize("how", ["as it leaves it", "the real one"])
@pytest.mark.parametrize("first", ["the attempt", "the older version"])
def test_an_attempt_that_was_cut_off_hides_no_landing_of_an_older_version(
    cfg: paths.HarnessPaths, root: Path, tmp_path: Path, first: str, how: str
) -> None:
    """The root was level with the source, so both name the very same commit."""
    tip, before = commit(task(root), "b", "feature"), git(root, "rev-parse", "HEAD")
    if first == "the attempt":
        cut_off(cfg, root, moved=False)
        by_an_older_version(root, tmp_path, how)
    else:
        by_an_older_version(root, tmp_path, how)
        # Somebody takes it away. The next attempt gets nowhere, and it is put back.
        git(root, "reset", "-q", "--hard", before)
        git(root, "worktree", "add", "-qb", "topic", str(task(root)), tip)
        cut_off(cfg, root, moved=False)
        git(root, "merge", "-q", "--ff-only", tip)
        git(root, "worktree", "remove", str(task(root)))
        git(root, "branch", "-qD", "topic")

    def seen() -> list[tuple[str, str]]:
        # For the close of any item. An attempt alone is nothing for it.
        found = records(cfg, root).for_item("LOCAL-any").landed
        return [(x.source_oid, x.commit) for x in found if x.older]

    assert git(root, "rev-parse", "HEAD") == tip and seen() == [(tip, tip)]
    # The next landing tells older versions of itself in the same place.
    git(root, "worktree", "add", "-qb", "other", str(task(root)))
    commit(task(root), "c", "next")
    assert lands(cfg, root, "other")["ok"] and seen() == [(tip, tip)]
    assert lands(cfg, root)["verdict"] == "ALREADY_APPLIED"


def test_two_items_finish_the_landing_of_an_older_version_and_both_keep_it(
    cfg: paths.HarnessPaths, root: Path, tmp_path: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    by_an_older_version(root, tmp_path, "as it leaves it")
    items = [an_item(cfg, root, title) for title in ("One", "Two")]
    for item in items:
        assert lands(cfg, root, work_id=item)["verdict"] == "ALREADY_APPLIED"
    known = records(cfg, root)
    for item in items:
        own = [x for x in known.for_item(item).landed if x.work_id == item]
        assert [(x.commit, x.line, x.applied) for x in own] == [(tip, LINE, True)]


def test_an_attempt_that_never_got_there_does_not_hide_what_an_older_version_did(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    tip = commit(task(root), "b", "feature")
    commit(root, "c", "local")
    with patch.object(land, "_advance", side_effect=Killed), pytest.raises(Killed):
        lands(cfg, root)
    # The older version lands the same source, removes it and leaves its one mark.
    tree = git(root, "merge-tree", "--write-tree", "HEAD", tip).splitlines()[0]
    landed = git(root, "commit-tree", tree, "-p", "HEAD", "-m", "by the older one")
    git(root, "merge", "-q", "--ff-only", landed)
    git(root, "worktree", "remove", str(task(root)))
    git(root, "branch", "-D", "topic")
    old = json.dumps(["topic", landed, tip, ["topic"]])
    with radar.open_db(cfg, root, write=True) as db:
        db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('last_apply:repo',?)", (old,)
        )
    report = lands(cfg, root)
    assert (report["verdict"], report.get("landed_sha")) == ("ALREADY_APPLIED", landed)


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
@pytest.mark.parametrize("moved", [True, False], ids=["moved", "not moved"])
@pytest.mark.parametrize("what", ["a source", "--ff-only"])
def test_an_interrupted_catch_up_says_that_the_root_moved(
    cfg: paths.HarnessPaths,
    root: Path,
    capsys: pytest.CaptureFixture[str],
    what: str,
    moved: bool,
    as_json: bool,
) -> None:
    before = git(root, "rev-parse", "HEAD")
    tip = commit(task(root), "b", "feature")
    git(root, "update-ref", LINE, tip)
    does = land._run_git  # pyright: ignore[reportPrivateUsage]

    def interrupts(repo: Path, args: list[str], **more: Any) -> Any:
        if args[0] != "merge":
            return does(repo, args, **more)
        if moved:
            does(repo, args, **more)
        raise KeyboardInterrupt

    typed = ["land", "topic" if what == "a source" else what, "--apply"]
    typed += ["--workspace", str(root), *(["--json"] if as_json else [])]
    with patch.object(land, "_run_git", interrupts):
        said = types(capsys, 130, typed)
    head = git(root, "rev-parse", "HEAD")
    assert head == (tip if moved else before)
    words = ["--apply", *(["--json"] if as_json else [])]
    again = pinned(root, *([tip] if what == "a source" else [what]), *words)
    if as_json:
        told = json.loads(said)
        assert (told["applied"], told["root_moved"]) == (moved, moved)
        assert (told["root_before"], told["root_at"]) == (before, head)
        # Nothing was made of the source, so nothing can be named for it.
        assert (told["landed_sha"], told["next_command"]) == ("", again)
    elif moved:
        assert said == (
            f"Interrupted. The root was moved from {before[:12]} to {tip[:12]}, its"
            " cached line. Nothing else was applied. This command says what is left:"
            f" `{again}`.\n"
        )
    else:
        assert said == (
            "Interrupted. This landing has applied nothing, and the root has not moved.\n"
        )
    assert "UP_TO_DATE" in types(capsys, 0, again) or not moved
    assert git(root, "rev-parse", "HEAD") == tip and task(root).is_dir()


def test_a_printed_command_asks_for_the_same_as_the_typed_one(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tip = commit(task(root), "b", "feature")
    flags = [
        *("--rechain-migrations", "--run-tests", "--check-callers", "--require-visual"),
        *("--require-visual-review", "--require-proof", "--require-walkthrough"),
        *("--require-evaluator", "--apply", "--keep", "--json"),
    ]
    values = {
        **{"--repo": "repo", "--into": "HEAD", "--work": "-odd", "--env": "a b"},
        **{"--expected-frontend-sha": "f" * 40, "--expected-backend-sha": "topic"},
        **{"--expected-deployment-id": "$(x)", "--workspace": str(root)},
    }
    asked: list[dict[str, Any]] = []

    def begins(*given: Any, begun: Any, range_check: Any, **named: Any) -> Any:
        asked.append({"source": given[3], **named})
        row = landings.Landing("topic", tip, tip, ["topic"])
        begun(land.Move(root, "repo", tip, tip, row, tip))
        raise KeyboardInterrupt

    # The options before the source and after it, in both spellings.
    before = [f"{k}={v}" for k, v in values.items()]
    after = [x for k, v in values.items() if v != "-odd" for x in (k, v)]
    with patch.object(land, "land_branch", begins):
        for typed in (
            ["land", *before, *flags, "topic"],
            ["land", "--work=-odd", *after, "topic", *flags],
            ["land", *flags, "topic", *before],
        ):
            said = json.loads(types(capsys, 130, typed))
            types(capsys, 130, said["next_command"])
            first, second = asked[-2:]
            assert (first.pop("source"), second.pop("source")) == ("topic", tip)
            assert (first.pop("repo_rel"), second.pop("repo_rel")) == ("repo", ".")
            assert first == second and first["work_id"] == "-odd"


def test_gc_names_a_landed_branch_with_its_command_and_removes_none(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tip = commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    landed = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", LINE, "HEAD")
    typed = ["gc", "--worktrees", "--branches", "--workspace", str(root)]
    for more in ([], ["--fix"]):
        capsys.readouterr()
        harness_cli.main([*typed, *more, "--json"])
        report = json.loads(capsys.readouterr().out)["worktrees_and_branches"]
        (row,) = report["landed_branches"]
        assert (row["branch"], row["landed_as"]) == ("topic", [landed])
        assert row["command"] and (row["why"], row["ignored"]) == ("", [])
        assert not report["removed_worktrees"] and not report["deleted_branches"]
        harness_cli.main([*typed, *more])
        assert f"topic (landed as {landed[:12]}): `{row['command']}`" in (
            capsys.readouterr().out
        )
        assert task(root).is_dir() and git(root, "rev-parse", "topic") == tip

    def runs() -> bool:
        done = subprocess.run(["sh", "-c", row["command"]], capture_output=True)
        return not done.returncode

    # Whoever works there by now stops it: on another branch, with a commit, or an edit.
    git(task(root), "switch", "-qc", "mine")
    assert not runs() and task(root).is_dir() and git(root, "rev-parse", "topic") == tip
    git(task(root), "switch", "-q", "topic")
    (task(root) / "b").write_text("draft")
    assert not runs() and git(root, "rev-parse", "topic") == tip
    commit(task(root), "b", "more")
    assert not runs() and task(root).is_dir()
    git(task(root), "reset", "-q", "--hard", tip)
    assert runs() and not task(root).exists()
    assert not git(root, "branch", "--list", "topic")


def listed(cfg: paths.HarnessPaths, root: Path) -> list[dict[str, Any]]:
    """What `gc` says of landed branches that are still there. Every command is in both."""
    report = gc.run_gc(cfg, root, include_worktrees=True, include_branches=True)
    rows = report["worktrees_and_branches"]["landed_branches"]
    said = gc.format_gc_text(report)
    assert said.count("update-ref") == len([r for r in rows if r["command"]])
    assert all((r["command"] or r["why"]) in said for r in rows)
    assert all(bool(r["command"]) is not bool(r["why"]) for r in rows)
    return rows


def test_gc_gives_no_command_for_what_was_not_landed_or_what_git_cannot_say(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    silent = patch.object(
        parity, "reached", side_effect=HarnessError("parity_scan_failed")
    )
    cut_off(cfg, root, moved=False)
    assert not listed(cfg, root)
    with silent:
        assert not listed(cfg, root)
    cut_off(cfg, root, moved=True)
    (row,) = listed(cfg, root)
    assert row["landed_as"] == [git(root, "rev-parse", "HEAD")] and not row["command"]
    assert row["why"].startswith("That landing was cut off. To land it again finishes")
    # As it says there.
    assert lands(cfg, root)["verdict"] == "ALREADY_APPLIED"
    (row,) = listed(cfg, root)
    assert row["command"]
    with silent:
        (row,) = listed(cfg, root)
    assert (row["command"], row["landed_as"]) == ("", [])
    assert row["why"] == "Git could not say whether the root has all of it."


SINCE = {
    "nothing": "",
    "work beside it": "",
    "taken back and in again": "",
    "a revert": "The root does not have all of it any more",
    "a revert by hand": "The root does not have all of it any more",
    "a part by hand": "The root does not have all of it any more",
    "the same lines anew": "The root has changed the same places in 'w' since",
}


@pytest.mark.parametrize("ahead", [False, True], ids=["fast-forward", "replay"])
def test_a_removal_command_is_given_only_while_the_root_has_all_that_was_landed(
    cfg: paths.HarnessPaths, root: Path, ahead: bool
) -> None:
    lines = [str(n) for n in range(30)]

    def writes(where: Path, change: dict[int, str]) -> str:
        now = (where / "w").read_text().split("\n") if change else lines
        for at, text in change.items():
            now[at] = text
        return commit(where, "w", "\n".join(now).rstrip("\n"))

    # The branch takes over what the root has had for longer. That is not its own.
    (root / "w").write_text("\n".join(lines) + "\n")
    git(root, "add", "w")
    git(root, "commit", "-qm", "w", at="2026-12-02T00:00:00+00:00")
    git(task(root), "merge", "-q", "--ff-only", "main")
    writes(task(root), {3: "three", 20: "twenty"})
    if ahead:
        commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    landed = git(root, "rev-parse", "HEAD")
    for what, why in SINCE.items():
        git(root, "reset", "-q", "--hard", landed)
        if what == "work beside it":
            writes(root, {11: "eleven"})
        elif what in ("a revert", "taken back and in again"):
            git(root, "revert", "--no-edit", landed)
            if what != "a revert":
                git(root, "revert", "--no-edit", "HEAD")
        elif what == "a revert by hand":
            writes(root, {3: "3", 20: "20"})
        elif what == "a part by hand":
            writes(root, {3: "3"})
        elif what == "the same lines anew":
            writes(root, {3: "THREE"})
        (row,) = listed(cfg, root)
        assert row["landed_as"] == [landed]
        assert (row["why"].startswith(why) and bool(why)) is not bool(row["command"])
        said = " ".join(lands(cfg, root)["warnings"])
        assert ("removes it" in said) is not bool(why)
        assert f"Still here: the checkout '{task(root)}'" in said and why in said


@pytest.mark.parametrize("ahead", [False, True], ids=["fast-forward", "replay"])
def test_an_earlier_landing_that_was_taken_back_keeps_the_branch_that_went_on(
    cfg: paths.HarnessPaths, root: Path, ahead: bool
) -> None:
    tip = commit(task(root), "b", "feature")
    if ahead:
        commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    first = git(root, "rev-parse", "HEAD")
    commit(task(root), "b", "feature, next version")
    # A branch that was made from it has all of it too, and another name.
    git(root, "branch", "other", "topic")
    assert lands(cfg, root, cleanup=False)["ok"]
    assert lands(cfg, root, "other", cleanup=False)["ok"]
    rows = listed(cfg, root)
    assert [r["branch"] for r in rows if r["command"]] == ["other", "topic"], rows
    git(root, "reset", "-q", "--hard", first)
    git(root, "revert", "--no-edit", first)
    git(task(root), "reset", "-q", "--hard", tip)
    commit(task(root), "d", "more")
    git(root, "branch", "-f", "other", "topic")
    assert lands(cfg, root, cleanup=False)["applied"]
    assert not (root / "b").exists() and (root / "d").exists()
    rows = listed(cfg, root)
    assert {r["branch"] for r in rows} == {"other", "topic"}
    assert all("does not have all of it" in r["why"] for r in rows), rows


@pytest.mark.parametrize("branch", ["topic", "made from it"])
@pytest.mark.parametrize(
    "came", ["cut off", "by an older version", "merged by hand", "forwarded by hand"]
)
def test_a_commit_that_was_taken_back_leaves_its_branch_without_a_command(
    cfg: paths.HarnessPaths, root: Path, came: str, branch: str
) -> None:
    """However the first commit came to the root, the later landing does not speak for it."""
    tip = commit(task(root), "b", "feature")
    if branch != "topic":
        git(task(root), "switch", "-qc", "made")
    if came != "forwarded by hand":
        commit(root, "c", "local")
    if came == "cut off":
        cut_off(cfg, root, moved=True)
    elif came == "by an older version":
        git(root, "cherry-pick", "topic")
        mark = json.dumps(["topic", git(root, "rev-parse", "HEAD"), tip, ["topic"]])
        with radar.open_db(cfg, root, write=True) as db:
            db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('last_apply:repo',?)",
                (mark,),
            )
    else:
        git(root, "merge", "-q", "--no-edit", "topic")
    merged = ["-m", "1"] if came == "merged by hand" else []
    git(root, "revert", "--no-edit", *merged, "HEAD")
    commit(task(root), "d", "more")
    source = "topic" if branch == "topic" else "made"
    assert lands(cfg, root, source, cleanup=False)["applied"]
    assert not (root / "b").exists() and (root / "d").exists()
    rows = [r for r in listed(cfg, root) if r["branch"] == source]
    assert [r["command"] for r in rows] == [""], rows
    assert rows[0]["why"].startswith("The root does not have all of it any more")
    said = " ".join(lands(cfg, root, source)["warnings"])
    assert "Still here" in said and "removes it" not in said and "&&" not in said


@pytest.mark.parametrize(
    "takes", [False, True], ids=["straight", "takes over the root"]
)
@pytest.mark.parametrize("at_once", [False, True], ids=["one by one", "at once"])
def test_a_commit_that_undid_another_one_counts_when_it_is_taken_back(
    cfg: paths.HarnessPaths, root: Path, at_once: bool, takes: bool
) -> None:
    """The two leave nothing to see in the whole, so the whole alone cannot tell."""
    text = "\n".join(str(n) for n in range(30))
    commit(root, "w", text, at="2026-12-02T00:00:00+00:00")
    git(task(root), "merge", "-q", "--ff-only", "main")
    commit(task(root), "w", text + "\ndebug")
    commit(root, "c", "local", at="2026-12-03T00:00:00+00:00")
    if not at_once:
        assert lands(cfg, root, cleanup=False)["applied"]
    if takes:
        git(task(root), "merge", "-q", "--no-edit", "main")
    commit(task(root), "w", text)
    assert lands(cfg, root, cleanup=False)["applied"]
    landed = git(root, "rev-parse", "HEAD")
    # The root goes on at a place that the branch, at most, has from there.
    commit(root, "c", "of the root")
    (row,) = listed(cfg, root)
    assert row["command"], row
    git(root, "revert", "--no-edit", landed)
    assert "debug" in (root / "w").read_text()
    (row,) = listed(cfg, root)
    assert not row["command"]
    assert row["why"].startswith("The root does not have all of it any more"), row


@pytest.mark.parametrize("since", [2, 5], ids=["before the branch", "after it"])
def test_a_branch_that_joined_two_histories_is_judged_like_any_other(
    cfg: paths.HarnessPaths, root: Path, since: int
) -> None:
    """The line went over to a history of its own, and the branch brought both together.

    Git merges two commits without a common root only when it is told to, and where the
    branch began with such a line, there is no commit that all of them go back to. In both
    cases no branch of the list got an answer, not even one that has nothing to do with it.
    """

    def day(n: int) -> str:
        return f"2026-12-{n:02}T00:00:00+00:00"

    text = "\n".join(str(n) for n in range(30))
    commit(root, "w", text, at=day(2))
    git(task(root), "switch", "-qc", "joins", "main", at=day(3))
    commit(task(root), "w", text + "\ndebug", at=day(4))
    git(task(root), "switch", "-q", "--orphan", "far")
    commit(task(root), "README", "of the line")
    git(root, "update-ref", LINE, "far", at=day(since))
    git(task(root), "switch", "-q", "joins")
    joins = ("merge", "-q", "--no-edit", "--allow-unrelated-histories", LINE)
    git(task(root), *joins, at=day(6))
    commit(task(root), "w", text, at=day(7))
    # The line is the root's again, or the root could not move.
    git(root, "update-ref", LINE, "main", at=day(8))
    git(root, "branch", "-D", "far")
    git(root, "switch", "-qc", "plain")
    commit(root, "p", "of its own")
    git(root, "switch", "-q", "main")
    assert lands(cfg, root, "joins", cleanup=False)["applied"]
    commit(task(root), "d", "more")
    for name in ("plain", "joins"):
        assert lands(cfg, root, name, cleanup=False)["applied"]
    landed = git(root, "rev-parse", "HEAD")

    def offered() -> list[str]:
        rows = listed(cfg, root)
        assert {r["branch"] for r in rows} == {"joins", "plain"}
        lost = [r["why"] for r in rows if not r["command"]]
        assert all("does not have all of it" in why for why in lost), rows
        return sorted(r["branch"] for r in rows if r["command"])

    assert offered() == ["joins", "plain"]
    # The last commit is taken back, or the one before it, which undid the first one.
    for commit_there in (landed, "joins~1"):
        git(root, "reset", "-q", "--hard", landed)
        git(root, "revert", "--no-edit", commit_there)
        assert offered() == ["plain"], commit_there


def test_what_the_line_had_first_is_not_the_branchs_own(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    """A checkout made from a line that is ahead of the root, as T3 makes them."""
    before = git(root, "rev-parse", "HEAD")
    ahead = commit(root, "a", "of somebody else", at="2026-12-02T00:00:00+00:00")
    git(root, "update-ref", "--create-reflog", LINE, ahead, at="2026-12-02T00:00:00Z")
    git(root, "reset", "-q", "--hard", before)
    # The root stood there for a moment. Its log is as if it never had.
    log = root / ".git/logs/refs/heads/main"
    log.write_bytes(log.read_bytes().partition(b"\n")[0] + b"\n")
    git(root, "worktree", "add", "-qb", "ahead", str(root.parent / "ahead"), LINE)
    commit(root.parent / "ahead", "b", "feature")
    git(root, "merge", "-q", "--ff-only", LINE)
    assert lands(cfg, root, "ahead", cleanup=False)["ok"]
    # The root goes on at the very place of that other commit.
    commit(root, "a", "of the root")
    (row,) = listed(cfg, root)
    assert row["branch"] == "ahead" and row["command"], row


def test_a_branch_whose_beginning_nobody_knows_gets_no_command(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    (row,) = listed(cfg, root)
    assert row["command"]
    log = root / ".git/logs/refs/heads/topic"
    whole = log.read_bytes()
    # Git drops old lines by itself, the oldest first. Or it never kept a log.
    for left in (whole.partition(b"\n")[2], b"", None):
        log.unlink()
        if left is not None:
            log.write_bytes(left)
        (row,) = listed(cfg, root)
        assert not row["command"] and row["why"].startswith("Git's logs do not say")
        log.write_bytes(whole)
    assert listed(cfg, root)[0]["command"]
    # A root that was put on another branch since says nothing of that time. Its line does.
    git(root, "checkout", "-qb", "other")
    assert listed(cfg, root)[0]["command"]
    (root / ".git/logs" / LINE).unlink()
    (row,) = listed(cfg, root)
    assert not row["command"] and row["why"].startswith("Git's logs do not say")


@pytest.mark.parametrize("first", ["the root", "another branch", "a second before"])
def test_who_had_a_commit_first_is_not_known_within_one_second(
    cfg: paths.HarnessPaths, root: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """The logs have the same commits and times for both, and one was taken back.

    The first line of a branch names the commit that it was made from, and not who had it.
    So neither gets a command. Where the root had the commit a second before, there is one.
    """
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-20T00:00:01Z")
    if first != "another branch":
        before = first == "a second before"
        begin = commit(root, "b", "of the root", at="2026-12-20T00:00:00Z" * before)
        git(root, "branch", "made", begin)
        commit(root, "b", "of the root, next version")
    else:
        begin = commit(task(root), "b", "feature")
        git(root, "branch", "made", begin)
        git(root, "merge", "-q", "--ff-only", "topic")
        git(root, "revert", "--no-edit", begin)
    log = parity.ref_moves(root, "refs/heads/main")
    (made,) = parity.ref_moves(root, "refs/heads/made")
    assert made[1] == log[1][1] == begin
    assert made[2] - log[1][2] == (first == "a second before")
    git(task(root), "switch", "-q", "made")
    commit(task(root), "d", "more")
    assert lands(cfg, root, "made", cleanup=False)["ok"]
    (row,) = [r for r in listed(cfg, root) if r["branch"] == "made"]
    assert bool(row["command"]) is (first == "a second before"), row


@pytest.mark.parametrize("driver", [False, True], ids=["no driver", "a driver"])
def test_the_list_runs_no_merge_driver_and_writes_no_object(
    cfg: paths.HarnessPaths, root: Path, tmp_path: Path, driver: bool
) -> None:
    # After a commit Git looks in the background whether to tidy up, and has a lock there.
    git(root, "config", "maintenance.auto", "false")
    commit(task(root), "b", "one\ntwo\nthree")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    ran = tmp_path / "it ran"
    if driver:
        # It says that all is well, whatever is in the files, and leaves a trace.
        does = f"touch {shlex.quote(str(ran))}"
        git(root, "config", "merge.custom.driver", does)
        commit(root, ".gitattributes", "b merge=custom")
    commit(root, "b", "one\nTWO\nthree")
    store = root / ".git/objects"
    before = sorted(store.rglob("*"))
    (row,) = listed(cfg, root)
    assert not ran.exists() and not row["command"], (ran.exists(), row["command"])
    if driver:
        assert row["why"].startswith("This repository has a merge driver of its own.")
    else:
        assert row["why"].startswith("The root has changed the same places in 'b'")
    assert sorted(store.rglob("*")) == before


def test_without_shared_memory_git_is_asked_in_the_temporary_folder(
    cfg: paths.HarnessPaths,
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As on a Mac: no `/dev/shm`, and a link on the way to the temporary folder."""
    folder = tmp_path / "private/temporary"
    folder.mkdir(parents=True)
    (tmp_path / "var").symlink_to(tmp_path / "private")
    monkeypatch.setattr(merge_preview, "SCRATCH_ROOT", tmp_path / "missing")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "var/temporary"))
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    (row,) = listed(cfg, root)
    assert row["command"], row
    # A folder inside the workspace is refused as ever, and the sentence says which.
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    (row,) = listed(cfg, root)
    assert not row["command"] and row["landed_as"] == [git(root, "rev-parse", "HEAD")]
    assert row["why"].startswith(
        f"Git had no folder to compare in (tried: {str(root)!r}"
    )
    assert not list(folder.iterdir()) and not list(root.glob("harness-*"))


def test_gc_names_what_goes_with_a_checkout_and_keeps_what_is_nowhere_else(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    (root / ".git/info/exclude").write_text(".env\nnode_modules/\n")
    commit(task(root), "b", "feature")
    commit(root, "c", "local")
    assert lands(cfg, root, cleanup=False)["ok"]
    (task(root) / "node_modules").mkdir()
    (task(root) / "node_modules/x").write_text("built")
    (row,) = listed(cfg, root)
    assert row["command"] and row["ignored"] == ["node_modules"]
    place = str(task(root))
    for what, keeps in {
        "an ignored file": f"{place!r} has files that are in no commit: '.env'.",
        "a claim": f"{place!r} is claimed by peer.",
        "a lock": f"{place!r} is locked.",
        "no folder": f"Its checkout {place!r} is registered here and not there.",
    }.items():
        if what == "an ignored file":
            (task(root) / ".env").write_text("mine")
        elif what == "a claim":
            (task(root) / ".env").unlink()
            _claimed(cfg, root)
        elif what == "a lock":
            radar.release_paths(cfg, task(root), "peer", ["b"])
            git(root, "worktree", "lock", place)
        else:
            git(root, "worktree", "unlock", place)
            task(root).rename(root.parent / "moved away")
        (row,) = listed(cfg, root)
        assert (row["command"], row["why"]) == ("", keeps), what


def landed_beside(cfg: paths.HarnessPaths, root: Path, sizes: Sequence[int]) -> None:
    """Branches `b0`, `b1` and so on, landed in this order, with so many commits each."""
    git(root, "worktree", "remove", str(task(root)))
    git(root, "branch", "-D", "topic")
    for n, size in enumerate(sizes):
        git(root, "switch", "-qc", f"b{n}", "main")
        for k in range(size):
            commit(root, f"d{n}/{k}", "feature")
    git(root, "switch", "-q", "main")
    commit(root, "c", "local")
    for n in range(len(sizes)):
        assert lands(cfg, root, f"b{n}", cleanup=False)["ok"]


def test_single_commits_are_asked_about_only_where_the_whole_branch_passes(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    sizes = [3, 1, 3]
    landed_beside(cfg, root, sizes)
    landed = git(root, "rev-parse", "HEAD")
    with patch.object(merge_preview, "compare", wraps=merge_preview.compare) as asked:
        assert all(row["command"] for row in listed(cfg, root))
        # One for each branch. Then one for each commit before the tip.
        assert [len(x.args[1]) for x in asked.call_args_list] == [3, 4]
        asked.reset_mock()
        git(root, "revert", "--no-edit", f"{landed}~{sum(sizes)}..{landed}")
        rows = listed(cfg, root)
    assert [r["branch"] for r in rows] == ["b0", "b1", "b2"]
    assert not any(r["command"] for r in rows), rows
    assert all("does not have all of it" in r["why"] for r in rows), rows
    assert [len(x.args[1]) for x in asked.call_args_list] == [3]


@pytest.mark.parametrize("cut_off", [False, True], ids=["between two", "in a batch"])
def test_a_list_without_enough_time_finishes_the_newest_landings_first(
    cfg: paths.HarnessPaths, root: Path, cut_off: bool
) -> None:
    """Each merge takes ten seconds here, by a clock that nothing else moves."""
    landed_beside(cfg, root, [1, 1, 2, 1, 1])
    now, given = [0.0], list[tuple[int, float]]()
    does = merge_preview.compare

    def slow(
        repo: Path, merges: Sequence[Any], workspace: Path, *, timeout: float
    ) -> list[merge_preview.Preview]:
        given.append((len(merges), timeout))
        now[0] += 10 * len(merges)
        if cut_off and given[1:]:
            return [merge_preview.Preview("", (), "merge_timeout")] * len(merges)
        return does(repo, merges, workspace)

    with (
        patch.object(merge_preview, "compare", slow),
        patch.object(landed_sources, "_FIRST", 2),
        patch("harness_core.landed_sources.time.monotonic", lambda: now[0]),
    ):
        rows = {row["branch"]: row for row in listed(cfg, root)}
    # The third newest passes as a whole. There is no time for its first commit any more.
    assert given == [(2, 30.0), (1, 10.0)]
    assert [name for name, row in rows.items() if row["command"]] == ["b3", "b4"]
    late = [row["why"] for name, row in rows.items() if name in ("b0", "b1", "b2")]
    assert late == [landed_sources._LATE] * 3  # pyright: ignore[reportPrivateUsage]
    assert late[0].startswith("Git is asked for at most 30 seconds, about the newest")
    # With the time for it, each of them has its command.
    assert all(row["command"] for row in listed(cfg, root))


def test_the_time_for_a_list_begins_with_the_reading_of_the_history(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    """Nobody waits for a long history and then for the merges as well."""
    landed_beside(cfg, root, [1, 1])
    now, reads = [0.0], parity.read

    def slow(repo: Path, *args: str, **more: Any) -> bytes:
        now[0] += 31 if "--topo-order" in args else 0
        return reads(repo, *args, **more)

    with (
        patch.object(parity, "read", slow),
        patch("harness_core.landed_sources.time.monotonic", lambda: now[0]),
        patch.object(merge_preview, "compare") as asked,
    ):
        rows = listed(cfg, root)
    assert not asked.called and len(rows) == 2
    assert all("at most 30 seconds" in row["why"] for row in rows), rows


def test_the_cost_of_the_list_does_not_grow(
    cfg: paths.HarnessPaths, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two more for six branches with six commits each than for one with one.

    One of them asks whether Git has overlooked that a source is there as it was. The two
    more are the second batch, for the single commits. The batches double in size, as long
    as there is time for it. A slow machine splits into more and smaller ones, and that is
    wanted: a batch that is cut off answers for none of its branches. Each branch that is
    reached gets the same answer. So the clock stands still here, or this would count how
    fast the machine is. Git's clock goes on by days: a quick machine lands the first branch
    and makes the next one within one second, and then nobody can tell which came first.
    """
    git(root, "worktree", "remove", str(task(root)))
    git(root, "branch", "-D", "topic")
    counts: list[int] = []
    for size in (1, 6):
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"2026-12-{size + 1:02}T00:00:00Z")
        for n in range(size):
            git(root, "switch", "-qc", f"t{size}-{n}", "main")
            for k in range(size):
                commit(root, f"d{size}/{n}-{k}", "feature")
        git(root, "switch", "-q", "main")
        commit(root, "c", f"local {size}")
        for n in range(size):
            assert lands(cfg, root, f"t{size}-{n}", cleanup=False)["ok"]
        with radar.open_db(cfg, root) as db:
            found = landings.read(db, ["repo"])["repo"]
        snap = parity.leftovers_snapshot(cfg, root)
        (repo,) = snap["repos"]
        with (
            patch("harness_core.landed_sources.time.monotonic", lambda: 0.0),
            patch("subprocess.Popen", wraps=subprocess.Popen) as started,
        ):
            rows = landed_sources.look(repo, repo["branches"], found, [], root)
        assert len([r for r in rows if r.command]) == len(rows)
        counts.append(started.call_count)
    print("Git processes for the list of landed branches", counts)
    assert counts[0] <= 7 and counts[1] <= 9


@pytest.mark.parametrize("when", ["as the close begins", "inside its write", "silent"])
def test_the_root_that_leaves_the_landing_during_the_close_leaves_the_item_open(
    cfg: paths.HarnessPaths, root: Path, capsys: pytest.CaptureFixture[str], when: str
) -> None:
    git(root, "remote", "remove", "origin")
    tip, before = commit(task(root), "b", "feature"), git(root, "rev-parse", "HEAD")
    item = an_item(cfg, root, "Leaves")
    typed = ["land", "topic", "--apply", "--keep", "--work", item]
    typed += ["--workspace", str(root)]
    closes, left = work.land_work, land.left_since
    runs = land._run_git  # pyright: ignore[reportPrivateUsage]
    waited: list[float] = []

    def goes() -> None:
        git(root, "checkout", "-qB", "elsewhere", before)

    def close(*given: Any, **named: Any) -> Any:
        if when == "as the close begins":
            goes()
        return closes(*given, **named)

    def asked(report: Any, *, waiting: bool = False) -> str:
        if not waiting or when == "as the close begins":
            return left(report, waiting=waiting)
        if when == "inside its write":
            goes()
            return left(report, waiting=waiting)

        def silent(
            repo: Path, args: list[str], *, timeout: float = 15, **_: Any
        ) -> Any:
            waited.append(timeout)
            raise subprocess.TimeoutExpired(["git"], timeout)

        with patch.object(land, "_run_git", silent):
            said = left(report, waiting=waiting)
        assert land._run_git is runs  # pyright: ignore[reportPrivateUsage]
        return said

    with (
        patch.object(work, "land_work", close),
        patch.object(land, "left_since", asked),
    ):
        said = types(capsys, 3, typed)
    assert said.startswith("APPLIED") and "read once more before the close" in said
    assert state_of(cfg, root, item) == "in_progress"
    # Somebody else waits for that write. It is asked once, for seconds.
    assert [round(x) for x in waited] == ([3] if when == "silent" else [])
    git(root, "checkout", "-q", "main")
    (again,) = [x for x in said.split("`") if x.startswith("harness land")]
    assert tip in again
    types(capsys, 0, again)
    assert state_of(cfg, root, item) == "landed"


def test_a_migration_number_stays_reserved_where_the_root_has_left_the_landing(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    folder = "alembic/versions"
    before = commit(root, f"{folder}/0001.py", "revision='0001'\ndown_revision=None")
    git(root, "update-ref", LINE, "HEAD")
    slot = locks.allocate_migration(cfg, root, ACTOR)["revision"]
    git(task(root), "merge", "-q", "--ff-only", "main")
    text = f"revision='{slot}'\ndown_revision='0001'"
    commit(task(root), f"{folder}/{slot}.py", text)
    does = land._advance  # pyright: ignore[reportPrivateUsage]

    def leaves(*given: Any, **named: Any) -> Any:
        said = does(*given, **named)
        git(root, "checkout", "-qb", "elsewhere", before)
        return said

    with patch.object(land, "_advance", leaves):
        report = lands(cfg, root)
    assert report["verdict"] == "BLOCKED" and "was moved to" in report["apply_error"]
    assert [m["revision"] for m in locks.list_migrations(cfg, root)] == [slot]
    git(root, "checkout", "-q", "main")
    assert lands(cfg, root)["ok"] and not locks.list_migrations(cfg, root)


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
            row = records(cfg, root).landed[0]
            assert row.onto == before
            # What an older build reads, and no row of the table.
            db.execute("DELETE FROM landed")
    elif case == "seen":
        git(task(root), "rebase", "-q", "main")
    commit(task(root), "f", "more")
    read = parity.read

    def silent(repo: Path, *args: str, **named: Any) -> bytes:
        if args[0] == "rev-list" and "--no-commit-header" in args:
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


@pytest.mark.usefixtures("candidate_enabled")
def test_published_pairs_are_kept_beside_the_landings_and_bounded(
    cfg: paths.HarnessPaths, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(task(root), "b", "feature")
    assert lands(cfg, root, cleanup=False)["ok"]
    rows = records(cfg, root).begun
    # What was about to happen, and that it did.
    assert [x.applied for x in rows] == [True, False]
    row = rows[0]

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
    assert (found.begun, found.landed) == (rows, [row])
    assert found.published == [again, *pairs(3, 2, 1)]
    assert found.became(row.source_oid) == [row.commit, "f" * 40]
    assert found.became("e" * 40) == []
    # On another line it is another fact.
    stage = replace(again, line="refs/remotes/origin/stage")
    with radar.open_db(cfg, root, write=True) as db:
        landings.publish(db, "repo", [stage])
    assert records(cfg, root).published[:2] == [stage, again]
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
