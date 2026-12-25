"""Which repositories of a workspace are landed in, cleaned up and listed.

A submodule is a part of the repository that names it. A repository that only lies below
another one is its own, and a landing says so where both can be meant.
"""

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import (
    gc,
    land,
    parity,
    paths,
    radar,
    unit_board,
    verify,
    work,
)

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

LINE = "refs/remotes/origin/main"
ACTOR = radar.Actor("writer", "codex", True)


def git(repo: Path, *args: str, at: str = "") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "protocol.file.allow=always", *args],
        env={**os.environ, "GIT_COMMITTER_DATE": at} if at else None,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout.strip()


def commit(repo: Path, path: str, value: str, at: str = "") -> str:
    (repo / path).write_text(value + "\n")
    git(repo, "add", "--", path)
    git(repo, "commit", "-qm", f"{path} {value}", at=at)
    return git(repo, "rev-parse", "HEAD")


def init(repo: Path) -> Path:
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "user@example.org")
    git(repo, "config", "user.name", "Writer")
    # Git's log says that the root was there before any branch was made.
    commit(repo, "a.py", "A = 1", at="2026-12-01T00:00:00+00:00")
    return repo


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> paths.HarnessPaths:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("T3CODE_THREAD_ID", "writer")
    return paths.resolve()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return init(tmp_path / "root")


def below(root: Path, shape: str) -> Path:
    """Another repository below the root, in one of the shapes that people have."""
    comp = init(root.parent / "source")
    at = root / ("libs/comp" if shape == "deeper submodule" else "comp")
    if shape == "clone":
        git(root, "clone", "-q", str(comp), "comp")
        (root / ".git/info/exclude").write_text("/comp\n")
    else:
        if shape == "older submodule":
            git(root, "clone", "-q", str(comp), "comp")
        git(root, "submodule", "add", "-q", str(comp), str(at.relative_to(root)))
        git(root, "commit", "-qm", "component")
        assert (at / ".git").is_dir() == (shape == "older submodule")
    git(at, "config", "user.email", "user@example.org")
    git(at, "config", "user.name", "Writer")
    return at


def topic(repo: Path, name: str = "topic") -> Path:
    """A branch with one commit, in a checkout outside the workspace."""
    checkout = repo.parent / f"task-{repo.name}-{name}"
    if repo.parent.name in ("root", "group"):
        checkout = repo.parent.parent / checkout.name
    git(repo, "worktree", "add", "-qb", name, str(checkout))
    commit(checkout, f"{name}.py", "X = 1")
    return checkout


SHAPES = ["new submodule", "older submodule", "deeper submodule", "clone"]


@pytest.mark.parametrize("shape", [*SHAPES][:1])
def test_a_root_with_another_repository_below_it_is_landed_in(
    cfg: paths.HarnessPaths, root: Path, shape: str
) -> None:
    below(root, shape)
    task = topic(root)
    if shape != "clone":
        git(task, "submodule", "update", "-q", "--init")
        # So it comes in as another commit.
        commit(root, "own.py", "X = 1")
    # Neither the branch nor its folder needs the name of the repository.
    preview = land.land_branch(cfg, root, ACTOR, str(task))
    assert preview["verdict"] == "READY" and preview["repo"] == "root", preview
    named = land.land_branch(cfg, root, ACTOR, "topic", repo_rel="root")
    assert named["verdict"] == "READY", named
    report = land.land_branch(cfg, root, ACTOR, "topic", apply=True)
    assert report["applied"] and (root / "topic.py").exists(), report
    if shape != "clone":
        # Commits can be in the submodule of that checkout alone. Git keeps it.
        said = report["apply_error"]
        why = (
            f"{str(task)!r} has submodules with stores of their own, and commits can be"
            " there that are nowhere else."
        )
        assert not report["ok"] and said == (
            f"Applied locally. The source is still here: {why} Push those, and remove it"
            " yourself. Run the same landing again to finish it. That removes nothing"
            " more."
        )
        report = land.land_branch(cfg, root, ACTOR, "topic", apply=True)
        both = f"the checkout {str(task)!r} and the branch 'topic'"
        assert report["warnings"] == [f"Still here: {both}. {why}"]
        listed = gc.run_gc(cfg, root, include_worktrees=True, include_branches=True)
        (row,) = listed["worktrees_and_branches"]["landed_branches"]
        assert (row["branch"], row["command"], row["why"]) == ("topic", "", why)
        assert why in gc.format_gc_text(listed)
        git(root, "worktree", "remove", "--force", str(task))
        report = land.land_branch(cfg, root, ACTOR, "topic", apply=True)
        (left,) = report["warnings"]
        assert left.startswith("Still here: the branch 'topic'.")
        subprocess.run(shlex.split(left.split("`")[1]), check=True, timeout=20)
    assert report["ok"] and not task.exists(), report
    assert not git(root, "branch", "--list", "topic")
    # Its source is gone, and the same landing still knows where it was.
    again = land.land_branch(cfg, root, ACTOR, "topic", apply=True)
    assert again["verdict"] == "ALREADY_APPLIED" and again["ok"], again


@pytest.mark.parametrize("shape", ["new submodule", "older submodule", "clone"])
def test_only_a_repository_of_its_own_is_a_nested_one_and_cleaned_up(
    cfg: paths.HarnessPaths, root: Path, shape: str
) -> None:
    store = Path(git(below(root, shape), "rev-parse", "--absolute-git-dir"))
    lock = store / "index.t3-refresh-99999999-42.lock"
    lock.touch()
    os.utime(lock, (1, 1))
    checks = {c.code: c for c in onboarding.workspace_checks(root, cfg)}
    layout = checks["workspace.nested_git"]
    own = shape == "clone"
    assert (layout.state, "(comp)" in layout.message) == (
        ("you", True) if own else ("ok", False)
    ), layout
    assert ("one git repo with 1 submodule(s)" in layout.message) is not own
    assert gc.clean_dead_git_locks(root) == own and lock.exists() is not own
    if own:
        return
    # It says that it does not know, and calls nothing a trap.
    (root / ".git/index").write_text("damaged")
    (layout,) = (
        c
        for c in onboarding.workspace_checks(root, cfg)
        if c.code == "workspace.nested_git"
    )
    assert layout.state == "you" and "Git could not say" in layout.message


def test_a_submodule_is_looked_after_in_the_repository_that_names_it(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    comp = below(root, "new submodule")
    git(root, "remote", "add", "origin", str(root.parent / "offline"))
    git(root, "update-ref", LINE, "HEAD")
    (root / ".harness.toml").write_text('[parity.repos]\ncomp = "origin/main"\n')
    git(root, "add", ".harness.toml")
    git(root, "commit", "-qm", "settings")
    git(root, "update-ref", LINE, "HEAD")
    snap = parity.leftovers_snapshot(cfg, root)
    # A setting for a submodule stays a valid one.
    assert [r["path"] for r in snap["repos"]] == [str(root)] and snap["ready"], snap
    assert land.fast_forward(cfg, root)["verdict"] == "UP_TO_DATE"
    cleaned = gc.cleanup_worktrees_and_branches(root, config=cfg, apply=True)
    assert cleaned["issues"] == []
    board = unit_board.observe(cfg, root, now=int(time.time()))
    assert [repo["warnings"] for repo in board["repos"]] == [[]], board
    refused = land.land_branch(cfg, root, ACTOR, "main", repo_rel="comp")
    assert (refused["verdict"], refused["code"]) == ("BLOCKED", "repo_is_submodule")
    assert refused["apply_error"] == (
        "comp is a submodule of root and a part of it. Land its commits in its own"
        " repository, then land the commit that moves the pointer in this one."
    )
    # A path in it still belongs to it.
    assert radar.discover_repos(root) == [root, comp]
    (comp / "a.py").write_text("A = 2\n")
    checked = verify.verify_changed(cfg, root, ACTOR, ["comp/a.py"], run_tests=False)
    assert checked["ok"], checked


@pytest.mark.parametrize("where", ["root"])
def test_without_a_name_the_root_is_meant_only_where_the_source_is_there_alone(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    where: str,
) -> None:
    comp = below(root, "clone")
    for repo in (root, comp):
        if where in (repo.name, "both"):
            topic(repo)
    before = [git(repo, "rev-parse", "HEAD") for repo in (root, comp)]
    monkeypatch.chdir(root)
    typed = ["land", "topic", "--apply", "--keep", "--workspace", str(root)]
    named = ["--repo=comp", f"--workspace={root}"]
    capsys.readouterr()
    status = harness_cli.main(typed)
    said = capsys.readouterr().out
    moved = [git(repo, "rev-parse", "HEAD") for repo in (root, comp)]
    if where == "root":
        assert status == 0 and moved[0] != before[0] and moved[1] == before[1], said
        return
    assert status == 3 and moved == before
    if where == "both":
        assert said == (
            "root BLOCKED 'topic' is in root, comp, and a landing is of one. Name it"
            " with `--repo=root` or `--repo=comp`.\n"
        )
    else:
        command = shlex.join(["harness", *typed[:4], *named])
        assert said == (
            "root BLOCKED 'topic' is in comp, and not in root. Name it with"
            f" `--repo=comp`.\nTo land it there: `{command}`.\n"
        )
    assert harness_cli.main([*typed, "--json"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["code"] == "repo_required" and not report["applied"]
    assert report["repos"] == (["root", "comp"] if where == "both" else ["comp"])
    if where == "comp":
        again = ["harness", *typed[:4], "--json", *named]
        assert shlex.split(report["next_command"]) == again
        # As it is printed for a person.
        assert harness_cli.main(shlex.split(said.split("`")[-2])[1:]) == 0
        assert (comp / "topic.py").exists() and not (root / "topic.py").exists()


@pytest.mark.parametrize("where", ["both", "root", "neither"])
@pytest.mark.parametrize(
    "wrong",
    ["no answer in time", "not started", "branch file"],
)
def test_a_repository_that_does_not_answer_is_never_taken_for_one_without_the_source(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    wrong: str,
) -> None:
    comp = below(root, "clone")
    tasks = [topic(repo) for repo in (root, comp) if where in (repo.name, "both")]
    before = [git(repo, "rev-parse", "HEAD") for repo in (root, comp)]
    asked = land._run_git  # pyright: ignore[reportPrivateUsage]
    ref = comp / ".git/refs/heads/topic"
    if wrong == "branch file":
        ref.write_text("damaged\n")
    elif wrong == "closed branch file":
        ref.write_text(before[1] + "\n")
        ref.chmod(0)
        if os.access(ref, os.R_OK):
            pytest.skip("This user can open every file.")
    elif wrong == "store":
        (comp / ".git/packed-refs").write_text("damaged damaged\n")

    def fails(repo: Path, args: list[str], **more: Any) -> Any:
        if repo == comp and "topic" in " ".join(args):
            if wrong == "no answer in time":
                raise subprocess.TimeoutExpired(["git", "-C", str(repo), *args], 15)
            if wrong == "not started":
                raise OSError("no more processes")
        return asked(repo, args, **more)

    monkeypatch.setattr(land, "_run_git", fails)
    report = land.land_branch(cfg, root, ACTOR, "topic", apply=True)
    assert not report["applied"] and report.get("code") == "repo_required", report
    unsure = "Git could not say whether 'topic' is in comp"
    if where == "neither":
        assert report["repos"] == ["comp"]
        assert report["apply_error"] == (
            f"{unsure}, and it is not in root. Name it with `--repo=comp`."
        )
    else:
        assert report["repos"] == ["root", "comp"]
        assert report["apply_error"] == (
            f"{unsure}, and it is in root. Name it with `--repo=root` or `--repo=comp`."
        )
    monkeypatch.undo()
    if ref.exists():
        ref.unlink()
    (comp / ".git/packed-refs").unlink(missing_ok=True)
    assert [git(repo, "rev-parse", "HEAD") for repo in (root, comp)] == before
    assert all(task.exists() for task in tasks)


def group(folder: Path, *names: str) -> Path:
    folder.mkdir()
    for name in names:
        init(folder / name)
    return folder


@pytest.mark.parametrize("workspace", ["repository", "folder"])
@pytest.mark.parametrize("wrong", ["separate store", "unreadable"])
def test_what_is_wrong_in_a_neighbour_stops_no_landing_and_is_not_in_it(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workspace: str,
    wrong: str,
) -> None:
    if workspace == "folder":
        ws = group(root.parent / "group", "api")
        repo = ws / "api"
    else:
        ws = repo = root
        (root / ".git/info/exclude").write_text("/neighbour\n/.harness.toml\n")
    neighbour = ws / "neighbour"
    store = root.parent / "store"
    if wrong == "separate store":
        git(
            root,
            "clone",
            "-q",
            f"--separate-git-dir={store}",
            str(root),
            str(neighbour),
        )
    elif wrong == "linked checkout":
        # Of a repository that is somewhere else.
        elsewhere = init(root.parent / "elsewhere")
        git(elsewhere, "worktree", "add", "-qb", "other", str(neighbour))
    else:
        init(neighbour)
    if wrong == "unreadable":
        (neighbour / ".git/HEAD").write_text("damaged\n")
    if wrong == "line missing":
        (ws / ".harness.toml").write_text('[parity.repos]\nneighbour = "origin/qa"\n')
    task = topic(repo)
    # Whoever looks after the workspace is still told.
    issues = parity.leftovers_snapshot(cfg, ws)["issues"]
    assert [i for i in issues if "neighbour" in str(i)], issues
    monkeypatch.chdir(root.parent)
    typed = ["land", "topic", f"--repo={repo.name}", "--workspace", str(ws), "--json"]
    for more in ([], ["--apply"]):
        capsys.readouterr()
        assert harness_cli.main([*typed, *more]) == 0, capsys.readouterr()
        out = capsys.readouterr().out
        assert "neighbour" not in out and str(store) not in out
    assert json.loads(out)["applied"]
    assert (repo / "topic.py").exists() and not task.exists()


def task_with_submodules(root: Path) -> Path:
    """A linked checkout keeps its own stores for the submodules in it."""
    task = root.parent / "task"
    git(root, "worktree", "add", "-qb", "topic", str(task))
    git(task, "submodule", "update", "-q", "--init", "--recursive")
    for at in (task / "comp", task / "comp/inner"):
        if at.exists():
            git(at, "config", "user.email", "user@example.org")
            git(at, "config", "user.name", "Writer")
    return task


def test_a_landing_brings_the_commit_of_a_submodule_and_waits_until_it_stands_there(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    comp = below(root, "new submodule")
    old = git(comp, "rev-parse", "HEAD")
    task = task_with_submodules(root)
    new = commit(task / "comp", "a.py", "A = 2")
    commit(task, "a.py", "A = 3")
    git(task, "commit", "-qm", "next", "comp")
    item = work.start_work(
        cfg, root, ACTOR, title="Both", offline=True, raw_files=["a.py", "comp/a.py"]
    )["item"]["id"]
    refs = git(comp, "for-each-ref")
    monkeypatch.chdir(root)

    def types(status: int, *words: str) -> str:
        capsys.readouterr()
        typed = ["land", "topic", *words, "--workspace", str(root)]
        assert harness_cli.main(typed) == status, capsys.readouterr()
        return capsys.readouterr().out

    def has() -> bool:
        return not subprocess.run(
            ["git", "-C", str(comp), "cat-file", "-e", new], timeout=20, check=False
        ).returncode

    alone = (
        f"  [warning] Commit {new[:12]} of the submodule 'comp' is in"
        f" '{task / 'comp'}' alone. The landing brings it into the root's checkout of"
        " the submodule before the root moves.\n"
    )
    assert alone in types(0) and not has()
    # Whoever takes the root from its remote needs that commit as well.
    unpushed = (
        f"  [warning] Commit {new[:12]} of the submodule 'comp' is on no remote branch"
        " that is known here. Push it before the root, or nobody else can check the root"
        " out.\n"
    )
    assert unpushed in types(0)
    git(task / "comp", "push", "-q", "origin", "HEAD:refs/heads/next")
    assert unpushed not in types(0) and not has()
    apply = ["--apply", "--keep", "--work", item]
    first = types(3, *apply)
    assert first.startswith("APPLIED") and alone in first and has()
    # Objects came with a name, so that Git keeps them, and nothing else: no branch and no file.
    name = f"{new} commit\trefs/harness/landing/{new}"
    assert git(comp, "rev-parse", "HEAD") == old
    assert {*git(comp, "for-each-ref").splitlines()} == {*refs.splitlines(), name}
    # It asks no remote: nobody but this machine has the commit yet.
    update = f"git -C {root} submodule update --no-fetch --recursive -- comp"
    for _ in range(2):
        # Its item is judged by what the root names. That does not stand there yet.
        again = types(3, *apply)
        assert again.startswith("ALREADY APPLIED") and f"Run `{update}`." in again
        spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
        assert spec["item"]["status"] == "in_progress"
    subprocess.run(shlex.split(update), check=True, capture_output=True, timeout=20)
    assert git(comp, "rev-parse", "HEAD") == new
    assert types(0, *apply).startswith("ALREADY APPLIED")
    spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)
    assert spec["item"]["status"] == "landed"


def landed_with_a_submodule(
    cfg: paths.HarnessPaths, root: Path, files: list[str], *, handed_in: bool = True
) -> tuple[str, str]:
    """An item whose work is on the line. The root's checkout of the submodule still has the commit before it.

    Returns the item and the commit that the root names for the submodule.
    """
    comp = below(root, "new submodule")
    git(root, "remote", "add", "origin", str(root.parent / "never"))
    git(root, "update-ref", LINE, "HEAD")
    git(root, "branch", "-q", "--set-upstream-to=origin/main")
    task = task_with_submodules(root)
    git(task / "comp", "update-ref", LINE, "HEAD")
    wid = work.start_work(
        cfg, task, ACTOR, title="Below", offline=True, raw_files=files
    )["item"]["id"]
    new = commit(task / "comp", "a.py", "A = 2")
    if "a.py" in files:
        commit(task, "a.py", "A = 3")
    git(task, "commit", "-qm", "next", "comp")
    if handed_in:
        assert work.submit_work(cfg, task, ACTOR, work_id=wid)["ok"]
    made = land.land_branch(cfg, root, ACTOR, "topic", apply=True, cleanup=False)
    assert made["applied"], made
    git(root, "update-ref", LINE, "HEAD")
    assert git(comp, "rev-parse", "HEAD") != new
    return wid, new
