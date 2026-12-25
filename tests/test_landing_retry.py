"""A landing that was not finished, and the same landing typed again.

Git says whether the root holds a commit. The record says only which commit a source
became. Everything here follows from these two.
"""

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_core import (
    gc,
    land,
    landings,
    locks,
    parity,
    paths,
    radar,
    verify,
)
from harness_core.errors import value_free_main

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LINE = "refs/remotes/origin/main"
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


def records(cfg: paths.HarnessPaths, root: Path) -> landings.Records:
    with radar.open_db(cfg, root) as db:
        return landings.read(db, ["repo"])["repo"]


@pytest.mark.parametrize("checked_out", [True, False])
def test_what_has_no_test_lands_and_says_so(
    cfg: paths.HarnessPaths, root: Path, checked_out: bool
) -> None:
    """Whoever asks for the tests gets those that are there. Nobody has to write one."""
    commit(task(root), "b.py", "value = 1")
    if not checked_out:
        git(root, "worktree", "remove", str(task(root)))
    landed = lands(cfg, root, run_tests=True)
    assert landed["applied"], landed
    assert land._NO_TEST in landed["warnings"]  # pyright: ignore[reportPrivateUsage]


RED = "import foo\n\n\ndef test_it():\n    assert foo.X == 1"


@pytest.fixture
def tested(root: Path) -> Path:
    """The checkout of the branch, in a project with two tests of `foo.py`. One of them only the settings can name."""
    (root / ".git/info/exclude").write_text(".venv\n")
    git(root, "reset", "-q", "--hard")
    for path, text in (
        ("pytest.ini", "[pytest]\npythonpath = ."),
        ("foo.py", "X = 1"),
        ("bar.py", "Y = 1"),
        ("tests/test_foo.py", RED),
        ("tests/test_bar.py", "def test_it():\n    pass"),
        ("tests/test_shared.py", RED),
    ):
        commit(root, path, text)
    git(root, "update-ref", LINE, "HEAD")
    there = task(root)
    git(there, "reset", "-q", "--hard", "main")
    (there / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    return there


def every_way(cfg: paths.HarnessPaths, root: Path) -> list[str]:
    """Why a landing with the tests stops: by the path, the name and the number, beside open work, without a checkout."""
    there, before = task(root), git(root, "rev-parse", "main")
    tip = git(there, "rev-parse", "HEAD")

    def why(source: str) -> str:
        said = lands(cfg, root, source, run_tests=True, cleanup=False)
        assert (said["verdict"], said["applied"]) == ("BLOCKED", False), said
        assert land._NO_TEST not in said["warnings"]  # pyright: ignore[reportPrivateUsage]
        [reason] = said["reasons"]
        return reason

    reasons = [why(source) for source in (str(there), "topic", tip)]
    (there / "note").touch()
    reasons.append(why(str(there)))
    git(root, "worktree", "remove", "--force", str(there))
    reasons += [why("topic"), why(tip)]
    assert git(root, "rev-parse", "main") == before
    return reasons


@pytest.mark.parametrize("how", ["gone", "gone beside a green one", "moved", "its own settings", "only its settings"])  # fmt: skip
def test_no_red_test_of_what_a_branch_changes_is_landed(
    cfg: paths.HarnessPaths, root: Path, tested: Path, how: str
) -> None:
    """Three of them count as a change although `harness verify` alone would pass over them."""
    maps = '[verify.mappings]\n"foo.py" = ["tests/test_shared.py"]'
    if "gone" in how:
        git(tested, "rm", "-q", "foo.py")
    if how == "moved":
        git(tested, "mv", "foo.py", "new.py")
    git(tested, "commit", "-qm", how, "--allow-empty")
    if "beside" in how:
        commit(tested, "bar.py", "Y = 2")
    if "settings" in how:
        commit(tested, "tests/test_foo.py", "def test_it():\n    pass")
        commit(tested, "tests/test_shared.py", RED.replace("== 1", "== 3"))
        git(root, "merge", "-q", "--ff-only", "topic")
        git(root, "update-ref", LINE, "HEAD")
        if how == "its own settings":
            commit(tested, "foo.py", "X = 2")
        commit(tested, ".harness.toml", maps)
    by_path, *others = every_way(cfg, root)
    assert by_path == "verify-changed checks failed."
    assert others[1] == by_path
    assert all("--run-tests requires a worktree path" in one for one in others[2:])


@pytest.mark.parametrize("how", ["style", "a test that nothing names"])
def test_a_check_that_failed_counts_until_the_same_one_passes(
    cfg: paths.HarnessPaths, root: Path, tested: Path, how: str
) -> None:
    fails = tested.parent / "fails"
    files = ["new.py"]
    if how == "style":
        commit(tested, "new.py", "X=1")
    else:
        commit(tested, "tests/test_shared.py", f"import pathlib\n\n\ndef test_it():\n    assert not pathlib.Path({str(fails)!r}).exists()")  # fmt: skip
        git(root, "merge", "-q", "--ff-only", "topic")
        git(root, "update-ref", LINE, "HEAD")
        commit(tested, "new.py", "X = 1")
        files.append("tests/test_shared.py")
        fails.touch()
    assert not verify.verify_changed(cfg, tested, ACTOR, files)["ok"]
    fails.unlink(missing_ok=True)
    if how == "style":
        assert all("failed on this tree" in one for one in every_way(cfg, root)[3:])
        return
    for source in (str(tested), "topic"):
        said = lands(cfg, root, source, run_tests=True, cleanup=False)
        assert not said["applied"] and "failed on this tree" in str(said["reasons"])
    assert verify.verify_changed(cfg, tested, ACTOR, files, use_cache=False)["ok"]
    landed = lands(cfg, root, "topic", run_tests=True, cleanup=False)
    assert landed["applied"], landed["reasons"]


def test_what_is_gone_lands_if_its_test_is_green(
    cfg: paths.HarnessPaths, root: Path, tested: Path
) -> None:
    git(tested, "rm", "-q", "bar.py")
    git(tested, "commit", "-qm", "gone")
    assert not lands(cfg, root, run_tests=True)["applied"]
    landed = lands(cfg, root, str(tested), run_tests=True, cleanup=False)
    assert landed["applied"] and land._NO_TEST not in landed["warnings"]  # pyright: ignore[reportPrivateUsage]


def test_a_test_that_goes_with_its_line_in_the_settings_is_not_asked_for(
    cfg: paths.HarnessPaths, root: Path, tested: Path
) -> None:
    commit(root, ".harness.toml", '[verify.mappings]\n"bar.py" = ["tests/check_bar.py"]')  # fmt: skip
    commit(root, "tests/check_bar.py", "def test_it():\n    pass")
    git(root, "rm", "-q", "tests/test_bar.py")
    git(root, "commit", "-qm", "one test")
    git(root, "update-ref", LINE, "HEAD")
    git(tested, "reset", "-q", "--hard", "main")
    git(tested, "rm", "-q", ".harness.toml", "tests/check_bar.py")
    commit(tested, "bar.py", "Y = 2")
    git(root, "worktree", "remove", "--force", str(tested))
    landed = lands(cfg, root, run_tests=True, cleanup=False)
    assert landed["applied"] and land._NO_TEST in landed["warnings"]  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("inside", [True, False])
def test_in_a_folder_of_several_repositories_it_is_the_same(
    cfg: paths.HarnessPaths, root: Path, tested: Path, inside: bool
) -> None:
    """A run from the folder names the files with the name of the repository, and one in the checkout without."""
    around = root.parent / "around"
    around.mkdir()
    (around / "t3.json").write_text("{}")
    git(root, "worktree", "remove", "--force", str(tested))
    api = root.rename(around / "api")
    git(api, "switch", "-q", "topic")
    commit(api, "new.py", "X=1")
    at, files = (api, ["new.py"]) if inside else (around, ["api/new.py"])
    failed = verify.verify_changed(cfg, at, ACTOR, files, run_tests=False, whole_tree=True)  # fmt: skip
    assert not failed["ok"], failed
    git(api, "switch", "-q", "main")

    def reason() -> str:
        said = land.land_branch(cfg, around, ACTOR, "topic", repo_rel="api", run_tests=True, apply=True)  # fmt: skip
        assert not said["applied"], said
        return str(said["reasons"])

    assert "failed on this tree" in reason()
    git(api, "switch", "-q", "topic")
    git(api, "rm", "-q", "foo.py")
    git(api, "commit", "-qm", "gone")
    git(api, "switch", "-q", "main")
    assert "--run-tests requires a worktree path" in reason()


@pytest.mark.parametrize("another", [False], ids=["alone"])
@pytest.mark.parametrize("ahead", [True], ids=["replay"])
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


@pytest.mark.parametrize("at", ["before the removal"])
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


@pytest.mark.parametrize("log", [True], ids=["with a log"])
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


@pytest.mark.parametrize("damage", ["{", "[1, 2, 3]"])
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


def types(
    capsys: pytest.CaptureFixture[str], status: int, words: Sequence[str] | str
) -> str:
    """What a command prints. A printed one is run as it is printed."""
    capsys.readouterr()
    given = shlex.split(words)[1:] if isinstance(words, str) else words
    assert value_free_main(lambda: harness_cli.main(list(given))) == status
    return capsys.readouterr().out


def listed(cfg: paths.HarnessPaths, root: Path) -> list[dict[str, Any]]:
    """What `gc` says of landed branches that are still there. Every command is in both."""
    report = gc.run_gc(cfg, root, include_worktrees=True, include_branches=True)
    rows = report["worktrees_and_branches"]["landed_branches"]
    said = gc.format_gc_text(report)
    assert said.count("update-ref") == len([r for r in rows if r["command"]])
    assert all((r["command"] or r["why"]) in said for r in rows)
    assert all(bool(r["command"]) is not bool(r["why"]) for r in rows)
    return rows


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
