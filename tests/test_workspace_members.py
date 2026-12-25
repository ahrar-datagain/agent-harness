"""Which repositories of a workspace are landed in, cleaned up and listed.

A submodule is a part of the repository that names it. A repository that only lies below
another one is its own, and a landing says so where both can be meant.
"""

import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import (
    gc,
    land,
    landings,
    locks,
    migration_map,
    parity,
    paths,
    radar,
    unit_board,
    verify,
    work,
    work_scope,
)
from harness_core.errors import HarnessError

from .test_certification_states import (
    _review,  # pyright: ignore[reportPrivateUsage]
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


@pytest.mark.parametrize("shape", SHAPES)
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


@pytest.mark.parametrize("where", ["root", "comp", "both"])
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
    ["no answer in time", "not started", "branch file", "closed branch file", "store"],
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


@pytest.fixture
def twins(root: Path) -> dict[str, Path]:
    """A root and an independent repository below it that has the same name."""
    child = root / "root"
    git(root, "clone", "-q", str(init(root.parent / "source")), str(child))
    git(child, "config", "user.email", "user@example.org")
    git(child, "config", "user.name", "Writer")
    (root / ".git/info/exclude").write_text("/root\n")
    for repo, at in ((root, "of-root"), (child, "of-child")):
        git(repo, "worktree", "add", "-qb", "topic", str(root.parent / at))
        commit(root.parent / at, f"{at}.py", "X = 1")
    return {".": root, "./root": child}


@pytest.mark.parametrize("meant", [".", "./root"])
def test_a_child_with_the_name_of_its_root_is_told_apart_everywhere(
    cfg: paths.HarnessPaths,
    root: Path,
    twins: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    meant: str,
) -> None:
    monkeypatch.chdir(root.parent)
    typed = ["topic", "--apply", "--workspace", str(root)]

    def types(status: int, *words: str) -> str:
        capsys.readouterr()
        assert harness_cli.main(["land", *words, *typed]) == status
        return capsys.readouterr().out

    heads = {name: git(repo, "rev-parse", "HEAD") for name, repo in twins.items()}
    both = "Name it with `--repo=.` or `--repo=./root`.\n"
    assert types(3) == (
        "root BLOCKED 'topic' is in ., ./root, and a landing is of one. " + both
    )
    assert types(3, "--repo=root") == (
        "root BLOCKED 'root' is the name of two repositories here: ., ./root. " + both
    )
    assert json.loads(types(3, "--json"))["repos"] == [".", "./root"]
    out = types(0, f"--repo={meant}")
    now = {name: git(repo, "rev-parse", "HEAD") for name, repo in twins.items()}
    assert [name for name in twins if now[name] != heads[name]] == [meant]
    key = "root" if meant == "." else "./root"
    assert out.startswith(
        f"APPLIED, do not re-apply: commit {now[meant]} is on the root"
    )
    assert f" checkout of {key}." in out
    # The other source is as it was, and so is what is recorded about it.
    other = next(name for name in twins if name != meant)
    assert git(twins[other], "branch", "--list", "topic")
    assert not git(twins[meant], "branch", "--list", "topic")
    with radar.open_db(cfg, root) as db:
        found = landings.read(db, ["root", "./root"])
    assert {name for name, records in found.items() if records.landed} == {key}
    assert types(0, f"--repo={meant}").startswith("ALREADY APPLIED")
    assert types(0, f"--repo={other}").startswith("APPLIED")


def test_an_item_in_a_child_with_the_name_of_its_root_is_about_that_child(
    cfg: paths.HarnessPaths, root: Path, twins: dict[str, Path]
) -> None:
    child = twins["./root"]
    (child / "a.py").write_text("A = 2\n")
    (child / "b.py").write_text("B = 1\n")
    checkout = work._Checkout(root)  # pyright: ignore[reportPrivateUsage]
    # The item's own uncommitted file is not somebody else's.
    assert checkout.others(["root/a.py"]) == ["root/b.py"]
    item = work.start_work(
        cfg, root, ACTOR, title="Child", offline=True, raw_files=["root/a.py"]
    )["item"]
    assert {key: at[0]["checkout"] for key, at in item["scope"].items()} == {
        "./root": str(child)
    }
    # Until now both had one key. The folder says which one was meant.
    old = {"root": [{"checkout": str(child), "branch": "main", "commit": ""}]}
    assert work_scope.read_scope(root, old) == ({"./root": old["root"]}, [])
    close = work_scope.close_projection(cfg, root, {**item, "scope": old})
    assert close["repos"] == ["./root"], close
    (dirty,) = close["issues"]
    assert (dirty["code"], dirty["paths"]) == ("parity_item_dirty", ["root/a.py"])
    # Each was landed on a line of its own.
    on = {"root": "refs/remotes/origin/one", "./root": "refs/remotes/origin/two"}
    for repo, line in ((root, on["root"]), (child, on["./root"])):
        git(repo, "update-ref", line, "HEAD")
    unit = parity.UnitRefs(item={**item, "landed_on": on})
    states = parity.unit_snapshot(cfg, root, unit=unit)["repos"]
    assert {state["repo"]: state["line"] for state in states} == on
    radar.claim_paths(cfg, root, radar.Actor("peer", "codex", True), ["root/b.py"])
    board = unit_board.observe(cfg, root, now=int(time.time()))
    assert {u["repo"] for u in board["units"] if u["kind"] == "claim"} == {"./root"}
    assert len({u["id"] for u in board["units"]}) == len(board["units"])
    # Without the child its file would lie in the root, and a rejection there go unseen.
    child.rename(root.parent / "elsewhere")
    lost = work.evaluate_completion_decision(cfg, root, ACTOR, work_id=item["id"])
    (why,) = lost["reasons"]
    assert why.startswith("repository_gone: this item also has files in ./root, and")
    assert "(./root: root/a.py)" in why


@pytest.mark.parametrize("source", ["another", "the checkout itself"])
def test_a_linked_checkout_as_the_workspace_means_its_repository(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
) -> None:
    task = topic(root)
    named = task
    if source == "another":
        named = root.parent / "here"
        git(root, "worktree", "add", "-qb", "here", str(named))
    monkeypatch.chdir(root.parent)
    where = ["--workspace", str(named)]
    assert harness_cli.main(["land", "--ff-only", "--apply", *where]) == 0
    capsys.readouterr()
    typed = ["land", "topic", "--apply", *where]
    status = harness_cli.main(typed)
    out = capsys.readouterr().out
    head = git(root, "rev-parse", "HEAD")
    assert out.startswith(f"APPLIED, do not re-apply: commit {head} is on the root")
    assert (root / "topic.py").exists() and named.is_dir()
    if source == "another":
        assert status == 0 and not task.exists()
        return
    # Whoever named it can be in it. A later try finishes the landing and leaves it.
    assert status == 3 and f"'{task}' is the folder this command" in out
    assert harness_cli.main(["land", "topic", "--apply", "--workspace", str(root)]) == 0
    out = capsys.readouterr().out
    assert f"Still here: the checkout '{task}' and the branch 'topic'." in out
    assert task.is_dir()
    subprocess.run(["sh", "-c", out.split("`")[1]], check=True, timeout=20)
    assert not task.exists() and not git(root, "branch", "--list", "topic")


def test_a_plain_folder_asks_for_the_name_and_says_which_there_are(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    folder = tmp_path / "group"
    folder.mkdir()
    for name in ("api", "web"):
        git(init(folder / name), "branch", "topic")
    for report in (
        land.land_branch(cfg, folder, ACTOR, "topic"),
        land.fast_forward(cfg, folder),
    ):
        assert (report["verdict"], report["code"]) == ("BLOCKED", "repo_required")
        assert report["apply_error"] == (
            "This folder has several repositories: api, web. Name it with `--repo=api`"
            " or `--repo=web`."
        )


def test_the_list_of_members_costs_one_call_and_a_choice_one_for_each_store(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    commit(root, "b.py", "B = 1")
    git(root, "branch", "topic")
    empty = init(root.parent / "empty")
    head = git(root, "rev-parse", "HEAD")
    counts: list[tuple[int, int, int]] = []
    for size in (1, 50):
        for n in range(size):
            part = root / f"part-{size}-{n}"
            part.mkdir()
            (part / ".git").write_text(f"gitdir: ../.git/modules/{part.name}\n")
            entry = f"160000,{head},{part.name}"
            git(root, "update-index", "--add", "--cacheinfo", entry)
        with patch("subprocess.Popen", wraps=subprocess.Popen) as started:
            assert parity.members(root) == [root]
            listed = started.call_count
            assert land._resolve_target_repo(  # pyright: ignore[reportPrivateUsage]
                cfg, root, "", "topic"
            ) == (root, "root")
            alone = started.call_count - listed
        clones = [root / f"clone-{size}-{n}" for n in range(size)]
        for clone in clones:
            shutil.copytree(empty, clone)
        with patch("subprocess.Popen", wraps=subprocess.Popen) as started:
            assert land._resolve_target_repo(  # pyright: ignore[reportPrivateUsage]
                cfg, root, "", "topic"
            ) == (root, "root")
            chosen = started.call_count
        counts.append((listed, alone, chosen))
        for clone in clones:
            shutil.rmtree(clone)
    print("Git processes: members, no choice, a choice", counts)
    # One list of the index. Where there is a choice, one question to the root and each.
    assert counts == [(1, 1, 1 + 2), (1, 1, 1 + 51)]


def group(folder: Path, *names: str) -> Path:
    folder.mkdir()
    for name in names:
        init(folder / name)
    return folder


@pytest.mark.parametrize("where", ["beside", "inside"])
def test_a_worktree_is_no_repository_of_its_own_wherever_it_lies(
    cfg: paths.HarnessPaths, tmp_path: Path, where: str
) -> None:
    space = group(tmp_path / "group", "api", "web")
    api = space / "api"
    (api / "alembic/versions").mkdir(parents=True)
    commit(api, "alembic/versions/0001_a.py", "revision = '0001'\ndown_revision = None")
    ws, mains = (space, [api, space / "web"]) if where == "beside" else (api, [api])
    fix = ws / "fix"
    git(api, "worktree", "add", "-qb", "fix", str(fix))
    assert fix in radar.discover_repos(ws)
    assert parity.members(ws) == mains
    assert [row["repo"] for row in migration_map.of_workspace(cfg, ws)] == ["api"]
    units = unit_board.observe(cfg, ws)["units"]
    assert [u["repo"] for u in units if u.get("branch") == "fix"] == ["api"]


def test_a_folder_that_only_has_a_worktree_has_the_migrations_of_its_repository(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    api = init(tmp_path / "api")
    (api / "alembic/versions").mkdir(parents=True)
    commit(api, "alembic/versions/0001_a.py", "revision = '0001'\ndown_revision = None")
    space = group(tmp_path / "group", "web")
    for name in ("one", "two"):
        git(api, "worktree", "add", "-qb", name, str(space / name))
    # They are listed: nothing else here says that this repository exists.
    assert parity.members(space) == [space / "one", space / "two", space / "web"]
    assert [row["repo"] for row in migration_map.of_workspace(cfg, space)] == ["api"]


@pytest.mark.parametrize("workspace", ["repository", "folder"])
@pytest.mark.parametrize(
    "wrong", ["separate store", "unreadable", "line missing", "linked checkout"]
)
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


@pytest.mark.parametrize("shape", ["new submodule", "older submodule"])
def test_an_item_in_a_submodule_is_one_of_the_repository_that_names_it(
    cfg: paths.HarnessPaths, root: Path, shape: str
) -> None:
    below(root, shape)
    item = work.start_work(
        cfg, root, ACTOR, title="Part", offline=True, raw_files=["comp/a.py"]
    )["item"]
    assert list(item["scope"]) == ["root"] and item["files"] == ["comp/a.py"]
    board = unit_board.observe(cfg, root, now=int(time.time()))
    placed = [u for u in board["units"] if u["work"]]
    assert [u["repo"] for u in placed] == ["root"], board["units"]
    unknown = {i["reason"] for i in board["unknowns"]}
    assert not unknown & {"scope_unresolved", "scope_unknown"}, board["unknowns"]


def nested(root: Path) -> tuple[Path, Path]:
    """A submodule with a submodule in it, both checked out."""
    inner = init(root.parent / "inner")
    comp = below(root, "new submodule")
    git(comp, "submodule", "add", "-q", str(inner), "inner")
    git(comp, "commit", "-qm", "inner")
    # Whoever checks it out anew has to find it.
    git(root.parent / "source", "pull", "-q", "--ff-only", str(comp), "HEAD")
    git(root, "commit", "-qm", "next", "comp")
    git(comp / "inner", "config", "user.email", "user@example.org")
    git(comp / "inner", "config", "user.name", "Writer")
    return comp, comp / "inner"


@pytest.mark.parametrize("shape", [*SHAPES, "never checked out"])
def test_a_file_belongs_to_the_repository_whose_index_names_its_submodule(
    root: Path, shape: str
) -> None:
    at = below(root, "new submodule" if shape == "never checked out" else shape)
    before = git(root, "rev-parse", "HEAD")
    first = git(at, "rev-parse", "HEAD")
    # What is checked out says nothing about what is named.
    second = commit(at, "a.py", "A = 2")
    folder = at.relative_to(root).as_posix()
    if shape == "never checked out":
        git(root, "submodule", "deinit", "-q", "-f", folder)
    names = ["b.py", f"{folder}/a.py", f"{folder}-other/a.py", "elsewhere.py"]
    found = work_scope.owners(root, names)
    if shape == "clone":
        assert found["comp"] == work_scope.Part("comp", at, "", ["a.py"], [])
        assert found["root"].paths == ["b.py", "comp-other/a.py", "elsewhere.py"]
        return
    (owner,) = found.values()
    assert (owner.repo, owner.commit) == (root, "")
    assert owner.files == sorted(["b.py", f"{folder}-other/a.py", "elsewhere.py"])
    assert owner.parts == [work_scope.Part(folder, at, first, ["a.py"], [])]
    # The pointer is the item's path in the tree of the root.
    alone = work_scope.owners(root, [f"{folder}/a.py"])["root"]
    assert (alone.files, alone.paths) == ([], [folder])
    if shape == "never checked out":
        return
    git(root, "commit", "-qm", "next", folder)
    head = git(root, "rev-parse", "HEAD")
    for asked, named in ((before, first), (head, second)):
        (owner,) = work_scope.owners(root, names, {"root": asked}).values()
        assert owner.commit == asked and [p.commit for p in owner.parts] == [named]
    with pytest.raises(HarnessError):
        work_scope.owners(root, names, {"root": "1" * 40})


def test_a_submodule_in_a_submodule_is_named_step_by_step(root: Path) -> None:
    comp, inner = nested(root)
    names = ["comp/a.py", "comp/inner/a.py"]
    (owner,) = work_scope.owners(root, names).values()
    (part,) = owner.parts
    assert (part.key, part.commit) == ("comp", git(comp, "rev-parse", "HEAD"))
    assert (part.files, part.paths) == (["a.py"], ["a.py", "inner"])
    named = git(inner, "rev-parse", "HEAD")
    assert part.parts == [
        work_scope.Part("comp/inner", inner, named, ["a.py"], []),
    ]
    # The commit that the root names is not here: where the next one is can be seen, and
    # which commit is named for it cannot.
    git(root, "update-index", "--cacheinfo", f"160000,{'1' * 40},comp")
    (owner,) = work_scope.owners(root, names).values()
    assert owner.parts[0].commit == "1" * 40
    assert [(p.key, p.commit) for p in owner.parts[0].parts] == [("comp/inner", "")]


def test_where_files_belong_costs_the_same_for_one_and_a_thousand(root: Path) -> None:
    below(root, "new submodule")
    counts: list[int] = []
    for size in (1, 1000):
        names = [f"{at}/{n % 50}/{n}.py" for n in range(size) for at in ("comp", "src")]
        with patch("subprocess.Popen", wraps=subprocess.Popen) as started:
            (owner,) = work_scope.owners(root, names).values()
        assert len(owner.files) == len(owner.parts[0].files) == size
        counts.append(started.call_count)
    print("Git processes for 1 and 1,000 files", counts)
    # The members, the submodules of the root, and those of the submodule.
    assert counts == [3, 3]


@pytest.mark.parametrize("now", ["as it was", "no submodule any more", "moved away"])
def test_an_item_that_an_older_build_bound_to_a_submodule_counts_for_the_root(
    cfg: paths.HarnessPaths, root: Path, now: str
) -> None:
    comp = below(root, "older submodule")
    item = work.start_work(
        cfg, root, ACTOR, title="Part", offline=True, raw_files=["comp/a.py"]
    )["item"]
    # What 12e46c1 wrote for it. It did not start an item in the other forms.
    place = root.parent / "gone/comp" if now == "moved away" else comp
    old = {"comp": [{"checkout": str(place), "branch": "main", "commit": ""}]}
    with work.open_db(cfg, root, write=True) as db:
        db.execute("UPDATE work_items SET scope_json=?", (json.dumps(old),))
    if now == "no submodule any more":
        git(root, "rm", "-q", "--cached", "comp")
        git(root, "commit", "-qm", "no component")
        shutil.rmtree(comp)
    known = now == "as it was"
    meant = {"root": [{"checkout": str(root), "branch": "main", "commit": ""}]}
    assert work_scope.read_scope(root, old) == (
        (meant, []) if known else ({}, ["comp"])
    )
    board = unit_board.observe(cfg, root, now=int(time.time()))
    (placed,) = [u for u in board["units"] if u["work"]]
    assert placed["work"][0]["id"] == item["id"]
    reasons = {i["reason"] for i in board["unknowns"]}
    assert ("scope_unresolved" in reasons) is not known, board["unknowns"]
    close = work_scope.close_projection(
        cfg, root, {"id": item["id"], "files": ["comp/a.py"], "scope": old}
    )
    codes = {(i["code"], i["repo"]) for i in close["issues"]}
    assert (("parity_scope_unknown", "comp") in codes) is not known, close
    with work.open_db(cfg, root) as db:
        (stored,) = db.execute("SELECT scope_json FROM work_items").fetchone()
    assert json.loads(stored) == old


@pytest.mark.parametrize("shape", ["new submodule", "older submodule"])
def test_a_close_sees_what_changed_in_a_submodule_for_the_item_and_no_more(
    cfg: paths.HarnessPaths, root: Path, shape: str
) -> None:
    comp = below(root, shape)
    git(root, "remote", "add", "origin", str(root.parent / "offline"))
    git(root, "update-ref", LINE, "HEAD")
    item = {
        "id": "W",
        "files": ["comp/a.py"],
        "scope": work_scope.bind(root, ["comp/a.py"]),
    }

    def codes() -> dict[str, list[str]]:
        said = work_scope.close_projection(cfg, root, item)["issues"]
        return {i["code"]: i["paths"] for i in said}

    assert codes() == {}
    commit(comp, "other.py", "O = 1")
    git(root, "commit", "-qm", "other", "comp")
    git(root, "update-ref", LINE, "HEAD")
    # An edit of somebody else in the same submodule is none of the item's.
    (comp / "other.py").write_text("O = 2\n")
    assert codes() == {}
    (comp / "a.py").write_text("A = 2\n")
    assert codes() == {"parity_item_dirty": ["comp"]}
    git(comp, "commit", "-qm", "two", "a.py")
    assert codes() == {"parity_item_dirty": ["comp"]}
    git(root, "commit", "-qm", "next", "comp")
    # The root names it now, and its line does not.
    assert list(codes()) == ["parity_ahead"]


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


ROOT_IN_STAGE = (
    '[land.environments.stage]\nbase_url = "https://app.example.org"\n'
    '[land.environments.stage.repos]\nroot = ["origin/main"]\n'
)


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


@pytest.mark.parametrize("named", [False, True], ids=["as_handed_in", "by_commit"])
@pytest.mark.parametrize(
    "files", [["comp/a.py"], ["a.py", "comp/a.py"]], ids=["submodule", "both"]
)
def test_an_item_in_a_submodule_is_closed_by_the_commit_its_root_names(
    cfg: paths.HarnessPaths, root: Path, files: list[str], named: bool
) -> None:
    wid, new = landed_with_a_submodule(cfg, root, files, handed_in=not named)
    head = git(root, "rev-parse", "HEAD")
    closed = (
        work.land_work(cfg, root, ACTOR, work_id=wid, landed_sha=head)
        if named
        else work.done_work(cfg, root, ACTOR, work_id=wid)
    )
    assert closed["ok"], closed["reasons"]
    with work.open_db(cfg, root) as db:
        (meta,) = db.execute(
            "SELECT meta_json FROM work_events WHERE work_id=? AND kind='land'", (wid,)
        ).fetchone()
    basis = json.loads(meta)["basis"]
    assert basis["commits"] == {"root": head, "comp": new}
    assert basis["trees"]["comp"] == git(root / "comp", "rev-parse", f"{new}^{{tree}}")


def test_a_commit_of_the_submodule_itself_counts_until_the_one_above_is_named(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    wid, new = landed_with_a_submodule(cfg, root, ["comp/a.py"])
    head, old = (git(at, "rev-parse", "HEAD") for at in (root, root / "comp"))

    def judged(sha: str = "", repo: str | None = None) -> str:
        closed = work.land_work(
            cfg, root, ACTOR, work_id=wid, landed_sha=sha, landed_repo=repo
        )
        assert closed["ok"], closed["reasons"]
        with work.open_db(cfg, root) as db:
            (meta,) = db.execute(
                "SELECT meta_json FROM work_events WHERE work_id=? AND kind='land'"
                " ORDER BY id DESC LIMIT 1",
                (wid,),
            ).fetchone()
        return json.loads(meta)["basis"]["commits"]["comp"]

    assert judged(old, "comp") == old
    assert judged() == old
    assert judged(head, "root") == new
    assert judged() == new


@pytest.mark.parametrize(
    ("close_by", "pushed", "named"),
    [
        ("mine", ["landed"], True),  # 1: on no remote branch of the submodule
        ("root", [], True),  # 2: the published root names one that nobody else can get
        (
            "mine",
            ["landed", "mine"],
            True,
        ),  # 3: pushed, and the published root names another
        ("root", ["landed"], False),
        ("landed", ["landed"], False),
        ("older", ["landed"], False),  # it is in what the published root names
    ],
)
def test_a_commit_of_a_submodule_that_is_not_published_is_named(
    cfg: paths.HarnessPaths, root: Path, close_by: str, pushed: list[str], named: bool
) -> None:
    wid, new = landed_with_a_submodule(cfg, root, ["comp/a.py"])
    comp = root / "comp"
    older = git(comp, "rev-parse", "HEAD")
    git(root, "submodule", "update", "-q", "--init", "--", "comp")
    mine = commit(comp, "a.py", "A = 77")
    git(comp, "checkout", "-q", new)
    shas = {"mine": mine, "landed": new, "older": older}
    for one in pushed:
        git(comp, "update-ref", f"refs/remotes/origin/{one}", shas[one])
    shas["root"] = git(root, "rev-parse", "HEAD")
    closed = work.land_work(
        cfg,
        root,
        ACTOR,
        work_id=wid,
        landed_sha=shas[close_by],
        landed_repo="root" if close_by == "root" else "comp",
    )
    assert closed["ok"] and not closed["certified"], closed["reasons"]
    lacks = closed["decision"]["certification"]["reasons"]
    said = [why for why in lacks if why.startswith("work_elsewhere")]
    assert len(said) == named, lacks
    judged = new if close_by == "root" else shas[close_by]
    assert all("comp" in why and judged[:12] in why for why in said)


def test_each_sentence_about_a_submodule_leads_on(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    """Push it, have the root name it, and close by that commit."""
    wid, new = landed_with_a_submodule(cfg, root, ["comp/a.py"])
    comp, task = root / "comp", root.parent / "task/comp"

    def said(sha: str, repo: str) -> str:
        closed = work.land_work(
            cfg, root, ACTOR, work_id=wid, landed_sha=sha, landed_repo=repo
        )
        assert closed["ok"], closed["reasons"]
        about = [
            w for w in closed["decision"]["parity"]["warnings"] if "comp" in w["paths"]
        ]
        return " ".join(w["message"] for w in about if "work_elsewhere" in w["code"])

    head = git(root, "rev-parse", "HEAD")
    git(comp, "update-ref", LINE, "HEAD")
    nobody = said(head, "root")
    assert f"counts by {new}. No remote branch" in nobody
    assert f"`git -C {comp} fetch`" in nobody
    # Whoever pushed it did that in the task folder. That one knows, and the root does not.
    git(task, "update-ref", LINE, new)
    assert not said(head, "root")
    git(root, "submodule", "update", "-q", "--init", "--", "comp")
    later = commit(comp, "a.py", "A = 77")
    assert "Have the lead publish it in the submodule first." in said(later, "comp")
    git(comp, "update-ref", LINE, later)
    behind = said(later, "comp")
    assert f"{LINE} names {new} for it, which does not have that." in behind
    assert f"It is on {LINE} there, so only root is behind." in behind
    # Another branch of the server is not the line because Git cannot read the line.
    git(comp, "update-ref", "refs/remotes/origin/master", later)
    (line := parity.store(comp) / LINE).write_text("")
    unknown = said(later, "comp")
    assert "names" in unknown and "only root is behind" not in unknown
    line.write_text(later + "\n")
    git(root, "commit", "-qm", "next", "comp")
    git(root, "update-ref", LINE, "HEAD")
    assert f"--sha <commit> --workspace={root} --repo=root`" in behind
    assert not said(git(root, "rev-parse", "HEAD"), "root")
    # The commit that was given before is in what the root names now.
    assert not said(later, "comp")


def test_a_submodule_in_a_submodule_that_nobody_pushed_is_named_too(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    comp, inner = nested(root)
    git(root, "remote", "add", "origin", str(root.parent / "never"))
    git(root, "update-ref", LINE, "HEAD")
    wid = work.start_work(
        cfg, root, ACTOR, title="Deep", offline=True, raw_files=["comp/inner/a.py"]
    )["item"]["id"]
    new = commit(inner, "a.py", "A = 2")
    git(comp, "commit", "-qm", "next", "inner")
    git(comp, "update-ref", LINE, "HEAD")
    git(root, "commit", "-qm", "next", "comp")
    git(root, "update-ref", LINE, "HEAD")
    for pushed in False, True:
        if pushed:
            git(inner, "update-ref", LINE, new)
        closed = work.done_work(cfg, root, ACTOR, work_id=wid)
        assert closed["ok"], closed["reasons"]
        lacks = closed["decision"]["certification"]["reasons"]
        named = [why for why in lacks if why.startswith("work_elsewhere")]
        assert len(named) == (not pushed), lacks
        assert all(f"comp/inner at commit {new[:12]}" in why for why in named)


def run(said: str) -> None:
    """Do what the last command in a sentence says. Here the remote is a folder."""
    allowed = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    way = shlex.split(said.split("`")[-2])
    subprocess.run(way, env=allowed, check=True, capture_output=True, timeout=20)


@pytest.mark.parametrize("deeper", [False, True], ids=["comp", "comp/inner"])
def test_a_submodule_that_is_checked_out_nowhere_is_asked_whether_it_is_pushed(
    cfg: paths.HarnessPaths, root: Path, deeper: bool
) -> None:
    """M-37: Git keeps its store. Where no store can answer, nothing is certified, and it says so."""
    kept, source = root / ".git/modules/comp", root.parent / "source"
    if deeper:
        comp, inner = nested(root)
        git(root, "remote", "add", "origin", str(root.parent / "never"))
        git(root, "update-ref", LINE, "HEAD")
        item = work.start_work(
            cfg, root, ACTOR, title="Deep", offline=True, raw_files=["comp/inner/a.py"]
        )
        wid, new = item["item"]["id"], commit(inner, "a.py", "A = 2")
        git(comp, "commit", "-qm", "next", "inner")
        git(source, "fetch", "-q", str(comp), "HEAD:refs/heads/next")
        git(comp, "fetch", "-q")
        git(root, "commit", "-qm", "next", "comp")
        git(root, "update-ref", LINE, "HEAD")
        kept, source = kept / "modules/inner", root.parent / "inner"
    else:
        wid, new = landed_with_a_submodule(cfg, root, ["comp/a.py"])
        git(root, "worktree", "remove", "--force", str(root.parent / "task"))
    git(root, "submodule", "deinit", "-q", "-f", "--", "comp")

    def said() -> str:
        closed = work.done_work(cfg, root, ACTOR, work_id=wid)
        assert closed["ok"], closed["reasons"]
        lacks = closed["decision"]["certification"]["reasons"]
        about = [why for why in lacks if why.startswith("work_elsewhere")]
        warned = closed["decision"]["parity"]["warnings"]
        told = [w["message"] for w in warned if "elsewhere" in w["code"]]
        assert len(about) == len(told) < 2, (about, told)
        return "".join(told)

    if deeper:
        # Git does not read this one while its folder is gone. The update brings it back.
        assert "nobody here can tell" in (unknown := said())
        run(unknown)
    nobody = said()
    assert f"counts by {new}. No remote branch" in nobody
    git(source, "fetch", "-q", str(kept), f"{new}:refs/heads/next")
    run(nobody)
    assert not said()
    git(root, "submodule", "deinit", "-q", "-f", "--", "comp")
    shutil.rmtree(root / ".git/modules/comp")
    unknown = said()
    assert (
        "The submodule 'comp' counts" in unknown and "nobody here can tell" in unknown
    )
    run(unknown)
    assert not said() and (root / "comp/a.py").exists()


def test_a_close_says_that_the_commit_of_a_submodule_is_not_here_and_how_it_comes(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    """M-38: after a pull of the root alone its store of the submodule lacks what is named."""
    comp = below(root, "new submodule")
    git(root, "remote", "add", "origin", str(root.parent / "never"))
    git(root, "update-ref", LINE, "HEAD")
    wid = work.start_work(
        cfg, root, ACTOR, title="Sub", offline=True, raw_files=["comp/a.py"]
    )["item"]["id"]
    old = git(comp, "rev-parse", "HEAD")
    new = commit(root.parent / "source", "a.py", "A = 9")
    git(root, "update-index", "--cacheinfo", f"160000,{new},comp")
    git(root, "commit", "-qm", "pulled")
    git(root, "update-ref", LINE, "HEAD")

    def refused() -> tuple[str, str]:
        closed = work.done_work(cfg, root, ACTOR, work_id=wid)
        assert not closed["ok"]
        [why] = closed["reasons"]
        warned = closed["decision"]["parity"]["warnings"]
        return why, " ".join(w["message"] for w in warned)

    # What nobody pushed is somebody's work, whatever is named.
    commit(comp, "b.py", "B = 1")
    assert "another writer" in refused()[0]
    git(comp, "checkout", "-q", old)
    why, beside = refused()
    assert "another writer" not in why and "What is named is not here yet" in why
    assert new in beside and "nobody here can tell" in beside
    assert "only root is behind" not in beside
    run(why)
    assert git(comp, "rev-parse", "HEAD") == new
    closed = work.done_work(cfg, root, ACTOR, work_id=wid)
    assert closed["ok"], closed["reasons"]
    lacks = closed["decision"]["certification"]["reasons"]
    assert not [why for why in lacks if why.startswith("work_elsewhere")], lacks


def test_an_older_submodule_in_the_root_is_not_closed_for_the_work_that_was_landed(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    """Nobody handed the item in, so what lies in the root is judged, and that is from before the work."""
    wid, new = landed_with_a_submodule(cfg, root, ["comp/a.py"], handed_in=False)
    refused = work.done_work(cfg, root, ACTOR, work_id=wid)
    assert not refused["ok"]
    (issue,) = refused["decision"]["parity"]["issues"]
    assert issue["code"] == "parity_item_dirty" and issue["paths"] == ["comp"]
    git(root, "submodule", "update", "-q", "--init", "--", "comp")
    closed = work.done_work(cfg, root, ACTOR, work_id=wid)
    assert closed["ok"], closed["reasons"]
    with work.open_db(cfg, root) as db:
        (meta,) = db.execute(
            "SELECT meta_json FROM work_events WHERE work_id=? AND kind='land'", (wid,)
        ).fetchone()
    assert json.loads(meta)["basis"]["commits"]["comp"] == new


def test_an_item_in_a_submodule_stays_open_where_its_commit_is_not_here(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    wid, _ = landed_with_a_submodule(cfg, root, ["comp/a.py"])
    elsewhere = commit(root.parent / "task/comp", "a.py", "A = 4")
    git(root, "update-index", "--cacheinfo", f"160000,{elsewhere},comp")
    git(root, "commit", "-qm", "names what is not here")
    head = git(root, "rev-parse", "HEAD")
    refused = work.land_work(cfg, root, ACTOR, work_id=wid, landed_sha=head)
    (why,) = [r for r in refused["reasons"] if r.startswith("submodule_commit_missing")]
    assert not refused["ok"] and elsewhere[:12] in why
    assert "`git submodule update --init -- comp`" in why


def test_a_rejection_of_the_root_holds_an_item_in_a_submodule(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    wid, _ = landed_with_a_submodule(cfg, root, ["comp/a.py"])
    now = int(time.time())

    def held() -> list[str]:
        decided = work.evaluate_completion_decision(cfg, root, ACTOR, work_id=wid)
        return [r for r in decided["reasons"] if r.startswith("evaluation_rejected")]

    assert held() == []
    _review(cfg, root, [".gitmodules", "comp"], now, verdict="fail")
    (why,) = held()
    # Nothing of the item lies in the root but the submodule, so that is what a pass is about.
    assert f"`harness consult --work-id {wid} -- .gitmodules comp`" in why
    _review(cfg, root, ["a.py"], now + 1)
    assert held() == [why]
    _review(cfg, root, [".gitmodules", "comp"], now + 2)
    assert held() == []


def test_the_deployment_of_the_root_is_asked_for_an_item_in_a_submodule(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    wid, _ = landed_with_a_submodule(cfg, root, ["comp/a.py"])
    (root / ".harness.toml").write_text(ROOT_IN_STAGE)
    refused = work.done_work(cfg, root, ACTOR, work_id=wid)
    assert not refused["ok"]
    assert [r for r in refused["reasons"] if r.startswith("deployment_unproven: root:")]


def test_a_hand_in_in_a_submodule_says_that_the_root_waits_for_its_deployment(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    comp = below(root, "new submodule")
    (root / ".harness.toml").write_text(ROOT_IN_STAGE)
    git(root, "add", ".harness.toml")
    git(root, "commit", "-qm", "settings")
    git(root, "remote", "add", "origin", str(root.parent / "never"))
    git(root, "update-ref", LINE, "HEAD")
    git(comp, "update-ref", LINE, "HEAD")
    git(root, "branch", "-q", "--set-upstream-to=origin/main")
    wid = work.start_work(
        cfg, root, ACTOR, title="Below", offline=True, raw_files=["comp/a.py"]
    )["item"]["id"]
    # No commit names what lies in the root now, so none can be shown deployed.
    committed = (root / "a.py").read_text()
    (root / "a.py").write_text("A = 9")
    decided = work.evaluate_completion_decision(cfg, root, ACTOR, work_id=wid)
    missing = "deployment_commit_missing: root has uncommitted changes"
    assert any(why.startswith(missing) for why in decided["reasons"])
    (root / "a.py").write_text(committed)
    commit(comp, "a.py", "A = 2")
    git(root, "commit", "-qm", "next", "comp")
    handed_in = work.submit_work(cfg, root, ACTOR, work_id=wid)
    assert handed_in["ok"], handed_in
    assert "the settings require root to be deployed" in handed_in["deployment_pending"]


@pytest.mark.parametrize("deeper", [False, True], ids=["comp", "comp/inner"])
def test_a_close_says_that_a_submodule_only_stands_behind_and_how_it_catches_up(
    cfg: paths.HarnessPaths, root: Path, deeper: bool
) -> None:
    comp = nested(root)[0] if deeper else below(root, "new submodule")
    git(root, "remote", "add", "origin", str(root.parent / "offline"))
    git(root, "update-ref", LINE, "HEAD")
    changed = "comp/inner" if deeper else "comp"
    file = f"{changed}/a.py"
    item = work.start_work(cfg, root, ACTOR, title="W", offline=True, raw_files=[file])
    wid = item["item"]["id"]
    task = task_with_submodules(root)
    commit(task / changed, "a.py", "A = 2")
    commit(task / changed, "b.py", "B = 1")
    if deeper:
        git(task / "comp", "commit", "-qm", "next", "inner")
    git(task, "commit", "-qm", "next", "comp")
    # Landed without the item, so nothing says which commit it is.
    landed = land.land_branch(cfg, root, ACTOR, "topic", apply=True, cleanup=False)
    assert landed["applied"], landed
    git(root, "update-ref", LINE, "HEAD")
    for name in {"comp", changed}:
        # Pushed as well, or the close would say so.
        source = git(task / name, "rev-parse", "HEAD")
        git(root / name, "update-ref", LINE, source)
    head = git(root, "rev-parse", "HEAD")

    def refused() -> str:
        closed = work.done_work(cfg, root, ACTOR, work_id=wid)
        assert not closed["ok"]
        [said] = closed["reasons"]
        return said

    said = refused()
    assert "The submodule 'comp' in" in said and "Nobody changed it" in said
    assert "another writer" not in said and "--no-fetch" in said
    # With an edit of the item's file in it, it is somebody's work again.
    (root / file).write_text("A = 3\n")
    assert "Uncommitted edits in" in refused()
    git(root / changed, "checkout", "-q", "--", "a.py")
    # Whoever names the commit is not told of work that nobody did.
    named = work.close_subject(cfg, root, item["item"], {"root": head})
    assert not named.work_elsewhere and not named.stops
    # No update works while somebody has a file open that it changes. The commit does.
    (root / changed / "b.py").write_text("B = 'open'\n")
    stuck = refused()
    assert f"'{changed}/b.py' is open" in stuck and "submodule update" not in stuck
    assert f"--sha {head}" in stuck
    named = work.close_subject(cfg, root, item["item"], {"root": head})
    assert not named.work_elsewhere and not named.stops
    (root / changed / "b.py").unlink()
    assert said == refused()
    way = shlex.split(said.split("`")[1])
    subprocess.run(way, check=True, capture_output=True, timeout=20)
    assert (comp / "a.py").exists() and (root / file).read_text() == "A = 2\n"
    assert work.done_work(cfg, root, ACTOR, work_id=wid)["ok"]


@pytest.mark.parametrize("item", [False, True], ids=["no item", "an item"])
def test_a_landing_that_cannot_bring_the_commit_of_a_submodule_does_not_begin(
    cfg: paths.HarnessPaths, root: Path, monkeypatch: pytest.MonkeyPatch, item: bool
) -> None:
    comp = below(root, "new submodule")
    task = task_with_submodules(root)
    new = commit(task / "comp", "a.py", "A = 2")
    git(task, "commit", "-qm", "next", "comp")
    head = git(root, "rev-parse", "HEAD")
    run = land._run_git  # pyright: ignore[reportPrivateUsage]

    def fails(repo: Path, args: list[str], **more: Any) -> Any:
        if args[0] == "fetch":
            said = "error: unable to write file: No space left on device\n"
            return subprocess.CompletedProcess(args, 128, "", said)
        return run(repo, args, **more)

    monkeypatch.setattr(land, "_run_git", fails)
    files = ["a.py", "comp/a.py"]
    wid = (
        work.start_work(cfg, root, ACTOR, title="W", offline=True, raw_files=files)[
            "item"
        ]["id"]
        if item
        else ""
    )
    asked = land.land_branch(cfg, root, ACTOR, "topic", apply=True, work_id=wid)
    assert (asked["verdict"], asked["applied"]) == ("BLOCKED", False), asked
    name = f"+{new}:refs/harness/landing/{new}"
    way = f"git -C {comp} fetch {task / 'comp'} {name}"
    assert asked["apply_error"] == (
        f"Commit {new[:12]} of the submodule 'comp' is in '{task / 'comp'}' alone, and"
        " Git could not bring it into the root's checkout of it: unable to write file:"
        " No space left on device. Nothing was changed."
        f" Run `{way}`, then the same landing again."
    )
    assert git(root, "rev-parse", "HEAD") == head
    monkeypatch.undo()
    subprocess.run(shlex.split(way), check=True, capture_output=True, timeout=20)
    report = land.land_branch(cfg, root, ACTOR, "topic", apply=True)
    (said,) = [w for w in report["warnings"] if new[:12] in w]
    assert report["applied"] and "is on no remote branch" in said


@pytest.mark.parametrize("where", ["neither", "root does not use it", "one below"])
def test_a_commit_of_a_submodule_that_the_landing_cannot_or_need_not_bring(
    cfg: paths.HarnessPaths, root: Path, where: str
) -> None:
    comp, inner = nested(root)
    task = task_with_submodules(root)
    if where == "neither":
        new = "1" * 40
        git(task, "update-index", "--cacheinfo", f"160000,{new},comp")
        git(task, "commit", "-qm", "next")
    else:
        new = commit(task / "comp/inner", "a.py", "A = 2")
        git(task / "comp", "commit", "-qm", "next", "inner")
        git(task, "commit", "-qm", "next", "comp")
    if where == "root does not use it":
        git(root, "submodule", "deinit", "-q", "-f", "comp")
    report = land.land_branch(cfg, root, ACTOR, "topic", apply=True, cleanup=False)
    assert report["applied"], report
    said = [w for w in report["warnings"] if "of the submodule" in w]
    others = [w for w in said if "is on no remote branch" not in w]
    # Nobody here can say it of a commit that nobody here has.
    assert len(said) - len(others) == (where != "neither")
    said = others
    if where == "neither":
        update = f"git -C {root} submodule update --init --recursive -- comp"
        assert said == [
            f"Commit {new[:12]} of the submodule 'comp' is not in the root's checkout of"
            f" it, and not in the source. After the landing, `{update}` asks its remote"
            " for it."
        ]
    elif where == "one below":
        # Both the commit that the root names and the one that this one names.
        assert len(said) == 2 and "'comp/inner'" in said[1]
        assert git(inner, "cat-file", "-t", new) == "commit"
        assert "update --no-fetch --recursive -- comp`" in report["apply_error"]
        git(root, "submodule", "update", "-q", "--no-fetch", "--recursive")
        assert git(inner, "rev-parse", "HEAD") == new
        assert not git(root, "status", "--porcelain")
    else:
        assert said == [] and report["ok"] and not (comp / ".git").exists()


HIDDEN = ["staged", "overlooked", "ignored", "one below", "staged one below"]


@pytest.mark.parametrize("how", HIDDEN)
def test_a_submodule_behind_its_commit_is_found_whatever_hides_it(
    cfg: paths.HarnessPaths,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    how: str,
) -> None:
    """What is checked out and the index can both be behind, and agree with each other."""
    comp, inner = nested(root)
    task = task_with_submodules(root)
    commit(task, "a.py", "A = 3")
    commit(task / "comp/inner", "a.py", "A = 2")
    git(task / "comp", "commit", "-qm", "next", "inner")
    git(task, "commit", "-qm", "next", "comp")
    item = work.start_work(
        cfg, root, ACTOR, title="Inner", offline=True, raw_files=["a.py", "comp/a.py"]
    )["item"]["id"]
    monkeypatch.chdir(root)

    def types(status: int) -> str:
        capsys.readouterr()
        typed = ["land", "topic", "--apply", "--keep", "--work", item]
        typed += ["--workspace", str(root)]
        assert harness_cli.main(typed) == status, capsys.readouterr()
        spec = work.get_contract_spec(cfg, root, ACTOR, work_id=item)["item"]
        assert spec["status"] == ("in_progress" if status else "landed")
        return capsys.readouterr().out

    below = "one below" in how
    old = git(inner, "rev-parse", "HEAD")
    if how == "ignored":
        git(root, "config", "submodule.comp.ignore", "all")
    update = f"`git -C {root} submodule update --no-fetch --recursive -- comp`"
    assert update in types(3)
    above, name = (comp, "inner") if below else (root, "comp")
    if below:
        # The upper one stands right, and somebody goes back in the one that is in it.
        subprocess.run(shlex.split(update.strip("`")), check=True, timeout=20)
        git(inner, "checkout", "-q", old)
    if "staged" in how:
        git(above, "add", "--", name)
    elif how == "overlooked":
        git(root, "update-index", "--assume-unchanged", "comp")
    # Asked again and again: it does not close the item by itself.
    said = ""
    for _ in range(2):
        said = types(3)
        assert ("somebody has staged that" in said) == ("staged" in how)
        assert (update in said) == ("staged" not in how)
    if "staged" in how:
        show = f"git -C {above} diff --cached --ignore-submodules=none -- {name}"
        assert f"`{show}` shows it" in said
        assert name in git(above, *shlex.split(show)[3:])
        git(above, "restore", "--staged", name)
        assert update in types(3)
    subprocess.run(shlex.split(update.strip("`")), check=True, timeout=20)
    assert types(0).startswith("ALREADY APPLIED")
    assert git(inner, "rev-parse", "HEAD") == git(
        task / "comp/inner", "rev-parse", "HEAD"
    )


def test_a_setting_that_hides_a_submodule_takes_nothing_out_of_a_landing(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    comp = below(root, "new submodule")
    task = task_with_submodules(root)
    new = commit(task / "comp", "a.py", "A = 2")
    git(task, "commit", "-qm", "next", "comp")
    git(root, "config", "submodule.comp.ignore", "all")
    assert not git(root, "diff", "--name-only", "main", "topic")
    seen = land.land_branch(cfg, root, ACTOR, "topic", run_tests=True)
    assert seen["changed_files"] == ["comp"] and seen["verdict"] == "BLOCKED", seen
    assert any("is in" in w and "alone" in w for w in seen["warnings"])
    # A pointer that somebody else has moved in the root is in the way of it.
    commit(comp, "a.py", "A = 9")
    kept = land.land_branch(cfg, root, ACTOR, "topic", apply=True, cleanup=False)
    assert not kept["applied"] and "'comp'" in kept["apply_error"], kept
    git(comp, "reset", "-q", "--hard", "HEAD~1")
    done = land.land_branch(cfg, root, ACTOR, "topic", apply=True, cleanup=False)
    assert done["applied"] and git(comp, "cat-file", "-t", new) == "commit"
    assert "names another version of the submodule 'comp'" in done["apply_error"]


def test_a_damaged_sibling_in_the_task_folder_keeps_its_checkout_alone(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    ws = group(tmp_path / "group", "api", "web")
    folder = cfg.home / ".t3/worktrees/project/t3-one"
    folder.mkdir(parents=True)
    for name in ("api", "web"):
        git(ws / name, "worktree", "add", "-qb", "t3/topic", str(folder / name))
        commit(folder / name, "topic.py", "X = 1")
    (ws / "web/.git/HEAD").write_text("damaged\n")
    report = land.land_branch(cfg, ws, ACTOR, str(folder), repo_rel="api", apply=True)
    assert report["ok"] and report["applied"], report
    assert not (folder / "api").exists() and (folder / "web/topic.py").exists()
    kept = report["cleanup"]["pending_siblings"]
    assert kept == [{"repo": "web", "path": str(folder / "web")}]
    assert not git(ws / "api", "branch", "--list", "t3/topic")


def _task_folder(
    cfg: paths.HarnessPaths, tmp_path: Path, web: str
) -> tuple[Path, Path]:
    """A workspace with two repositories, and one task folder with a checkout of each.

    In `api` the branch `t3/topic` has a commit. In `web` the branch is `web`, and clean.
    """
    ws = group(tmp_path / "group", "api", "web")
    folder = cfg.home / ".t3/worktrees/project/t3-one"
    folder.mkdir(parents=True)
    for name, branch in (("api", "t3/topic"), ("web", web)):
        git(ws / name, "remote", "add", "origin", str(tmp_path / "offline"))
        git(ws / name, "update-ref", LINE, "HEAD")
        git(ws / name, "worktree", "add", "-qb", branch, str(folder / name))
    commit(folder / "api", "topic.py", "X = 1")
    return ws, folder


@pytest.mark.parametrize("then", ["free", "busy", "made again"])
def test_a_later_try_names_the_task_folder_and_leaves_what_is_in_it(
    cfg: paths.HarnessPaths, tmp_path: Path, then: str
) -> None:
    ws, folder = _task_folder(cfg, tmp_path, "t3/topic")
    web = folder / "web"
    lock = Path(git(web, "rev-parse", "--absolute-git-dir")) / "index.lock"
    lock.touch()

    def lands() -> dict[str, Any]:
        return land.land_branch(cfg, ws, ACTOR, str(folder), repo_rel="api", apply=True)

    first = lands()
    assert first["applied"] and not first["ok"]
    assert first["apply_error"] == (
        f"Applied locally. The task folder '{folder}' is still here: '{web}' has a Git"
        " operation in progress. Run the same landing again to finish it. That removes"
        " nothing more. Review it with checkout-audit."
    )
    assert not (folder / "api").exists() and web.is_dir()
    if then != "busy":
        lock.unlink()
    if then == "made again":
        git(ws / "web", "worktree", "remove", str(web))
        git(ws / "web", "worktree", "add", "-q", str(web), "t3/topic")
    for _ in range(2):
        again = lands()
        assert again["verdict"] == "ALREADY_APPLIED" and again["ok"], again
        assert again["warnings"] == [
            f"Still here: the task folder '{folder}'. Review it with checkout-audit."
        ]
        assert web.is_dir() and git(ws / "web", "branch", "--list", "t3/topic")


@pytest.mark.parametrize("when", ["while it lands", "after it", "after --keep"])
def test_a_checkout_that_moves_to_the_landed_name_in_another_repository_stays(
    cfg: paths.HarnessPaths, tmp_path: Path, when: str
) -> None:
    ws, folder = _task_folder(cfg, tmp_path, "peer-old")
    does = locks.close_migration_slots

    def lands(**asked: Any) -> dict[str, Any]:
        source = str(folder)
        return land.land_branch(
            cfg, ws, ACTOR, source, repo_rel="api", apply=True, **asked
        )

    def switches(*given: Any, **named: Any) -> Any:
        # The checkout is the same one, so its registration says nothing.
        if when == "while it lands":
            git(folder / "web", "switch", "-qc", "t3/topic")
        return does(*given, **named)

    with patch.object(locks, "close_migration_slots", switches):
        assert lands(cleanup=when != "after --keep")["applied"]
    if when != "while it lands":
        git(folder / "web", "switch", "-qc", "t3/topic")
    for _ in range(2):
        assert (folder / "web").is_dir()
        assert git(ws / "web", "branch", "--list", "t3/topic", "peer-old")
        assert lands()["verdict"] == "ALREADY_APPLIED"
    assert git(folder / "web", "branch", "--show-current") == "t3/topic"


def test_a_landing_asks_git_no_more_beside_fifty_repositories(
    cfg: paths.HarnessPaths, tmp_path: Path
) -> None:
    empty = init(tmp_path / "empty")
    counts: list[list[int]] = []
    for size in (1, 50):
        ws = init(tmp_path / f"root-{size}")
        (ws / ".git/info/exclude").write_text("/clone-*\n")
        for n in range(size):
            shutil.copytree(empty, ws / f"clone-{n}")
        topic(ws)
        counts.append([])
        for name, apply in ((ws.name, False), ("", False), (ws.name, True)):
            with patch("subprocess.Popen", wraps=subprocess.Popen) as started:
                report = land.land_branch(
                    cfg, ws, ACTOR, "topic", repo_rel=name, apply=apply
                )
            assert report["ok"], report
            # Without a name each of them is asked for the source, once.
            counts[-1].append(started.call_count - (0 if name else size))
    print("Git processes: named, without a name less one each, applied", counts)
    assert counts[0] == counts[1]
