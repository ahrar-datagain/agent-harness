"""The file of a branch or a line is damaged, for example empty after the power went off. Git leaves such a name out of
every list. That is not the same as a name that isn't there, and whoever decides something must not take it for that."""

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from harness_core import land, own_changes, parity, paths, proof_plan, work
from harness_core.errors import HarnessError

from .test_neighbours import ALL_S, Machine, holds
from .test_neighbours import one as one
from .test_workspace_members import ACTOR, LINE, commit, git, landed_with_a_submodule
from .test_workspace_members import cfg as cfg
from .test_workspace_members import root as root

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

QA, MASTER = "refs/remotes/origin/qa", "refs/remotes/origin/master"
SETTINGS = "[verify]\nrequired_commands = [{commands}]\n"


def hurts(repo: Path, ref: str) -> Path:
    """The file of this name is empty. Whoever did not have it before has it now, so nothing is changed twice."""
    file = parity.store(repo) / ref
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"")
    return file


def mends(said: str, away: Path) -> None:
    """Do what it says: move the file away, and then run the command that is named."""
    file = said.partition(": move ")[2].partition(" away, then `")[0]
    Path(file).rename(away)
    way = shlex.split(said.partition(" away, then `")[2].partition("`")[0])
    allowed = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    subprocess.run(way, env=allowed, check=True, capture_output=True, timeout=20)


# ---- A commit that nobody has pushed ------------------------------------------------------------------------------------


def test_what_nobody_can_read_has_pushed_nothing(
    cfg: paths.HarnessPaths, root: Path, tmp_path: Path
) -> None:
    """With its only remote branch damaged, a submodule looked like one that has no remote, and so its commit like pushed."""
    wid, new = landed_with_a_submodule(cfg, root, ["comp/a.py"])
    comp, task = root / "comp", root.parent / "task/comp"
    head = git(root, "rev-parse", "HEAD")

    def close() -> tuple[str, list[str]]:
        closed = work.land_work(
            cfg, root, ACTOR, work_id=wid, landed_sha=head, landed_repo="root"
        )
        assert closed["ok"], closed["reasons"]
        about = closed["decision"]["parity"]["warnings"]
        said = [w["message"] for w in about if "work_elsewhere" in w["code"]]
        lacks = closed["decision"]["certification"]["reasons"]
        return " ".join(said), [w for w in lacks if w.startswith("work_elsewhere")]

    git(comp, "update-ref", "-d", "refs/remotes/origin/HEAD")
    git(comp, "update-ref", LINE, "HEAD")
    git(task, "update-ref", "-d", "refs/remotes/origin/HEAD")
    assert "No remote branch of it" in close()[0]
    file = hurts(comp, LINE)
    hurts(task, LINE).unlink()
    said, (why,) = close()
    assert (
        f"Git cannot read origin/main: move {file} away, then `git -C {comp} fetch"
        in said
    )
    assert "No remote branch" not in said and "nobody here can tell" in why
    assert "because Git cannot read a remote branch" in why
    mends(said, tmp_path / "away")
    # Now it is known again that nobody has pushed it.
    assert "No remote branch of it" in close()[0]
    # Another branch that has it is enough, whatever else is damaged.
    git(comp, "update-ref", "refs/remotes/origin/next", new)
    hurts(comp, LINE)
    assert close() == ("", [])


def test_a_damaged_branch_of_ones_own_says_nothing_of_what_is_pushed(
    root: Path,
) -> None:
    git(root, "update-ref", LINE, "HEAD")
    new = commit(root, "a.py", "A = 2")
    git(root, "branch", "mine")
    # Git makes no copy of a repository with a damaged branch any more.
    other = root.parent / "other"
    git(root.parent, "clone", "-q", str(root), str(other))
    hurts(root, "refs/heads/mine")
    broken: dict[str, str] = {}
    assert land.pushed([root], new, broken) is False and not broken
    # Without any remote there is nobody to push it for.
    git(root, "update-ref", "-d", LINE)
    assert land.pushed([root], new, broken) is True and not broken
    # Of two stores one knows that it is not pushed there, and the other one can't be read.
    git(root, "update-ref", QA, "HEAD~1")
    git(other, "update-ref", QA, "HEAD~1")
    git(other, "update-ref", "-d", "refs/remotes/origin/mine")
    hurts(other, LINE)
    for stores in ([root, other], [other, root]):
        broken.clear()
        assert land.pushed(stores, new, broken) is None and [*broken] == [LINE]


def test_a_landing_says_that_nobody_knows_whether_a_submodule_is_pushed(
    cfg: paths.HarnessPaths, root: Path
) -> None:
    landed_with_a_submodule(cfg, root, ["comp/a.py"])
    task = root.parent / "task"
    new = commit(task / "comp", "a.py", "A = 5")
    git(task, "commit", "-qm", "next", "comp")

    def warns() -> list[str]:
        ready = land.land_branch(cfg, root, ACTOR, "topic")
        return [w for w in ready["warnings"] if "remote branch" in w]

    (said,) = warns()
    assert "is on no remote branch that is known here" in said
    file = hurts(task / "comp", LINE)
    (said,) = warns()
    assert said.startswith(
        f"Nobody here can tell whether commit {new[:12]} of the submodule 'comp' is"
    )
    assert f"Git cannot read origin/main: move {file} away" in said


# ---- The settings that somebody has approved ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "upstream", "damaged", "approved"),
    [
        ([LINE], "", [], "published"),
        ([LINE], "", [LINE], ""),
        # Another line is approved as well, but only where nobody has the one before it.
        ([QA, LINE], "", [QA], ""),
        ([QA, LINE], "", [LINE], "published"),
        ([LINE, MASTER], "", [LINE], ""),
        ([LINE, MASTER], "", [MASTER], "published"),
        # What the branch follows comes before all others.
        ([QA, LINE], "origin/main", [QA], "published"),
        ([QA, LINE], "origin/main", [LINE], ""),
        ([], "", [], "local"),
        ([], "", ["refs/heads/main"], ""),
        ([], "", ["refs/heads/other"], "local"),
        ([LINE], "", ["refs/heads/other", "refs/remotes/origin/other"], "published"),
    ],
)
def test_the_settings_on_the_local_branch_are_not_approved_by_a_damaged_line(
    root: Path, lines: list[str], upstream: str, damaged: list[str], approved: str
) -> None:
    def settings(name: str) -> str:
        return f'[verify.mappings]\n"a.py" = ["test_{name}.py"]\n'

    commit(root, ".harness.toml", settings("published"))
    for ref in lines:
        git(root, "update-ref", ref, "HEAD")
    if upstream:
        git(root, "remote", "add", "origin", str(root.parent / "never"))
        git(root, "branch", "-q", f"--set-upstream-to={upstream}")
    commit(root, ".harness.toml", settings("local"))
    for ref in damaged:
        hurts(root, ref)
    (found,) = proof_plan.approved_settings(root, [root]).values()
    if approved:
        assert found.policy and found.policy.mappings["a.py"] == (
            f"test_{approved}.py",
        )
    else:
        assert found.policy is None and found.issue == "unknown"


def test_nothing_else_is_approved_in_the_place_of_a_damaged_name(root: Path) -> None:
    def issue() -> str:
        (found,) = proof_plan.approved_settings(root, [root]).values()
        return found.issue

    git(root, "switch", "-qc", "trunk")
    assert issue() == ""
    # The local main comes before what is checked out.
    file = hurts(root, "refs/heads/main")
    assert issue() == "unknown"
    file.unlink()
    # A line that is called otherwise is no local repository without any line.
    file = hurts(root, "refs/remotes/origin/trunk")
    assert issue() == "no_line"
    file.unlink()
    # And a damaged branch is no repository without a commit.
    hurts(root, "refs/heads/trunk")
    assert issue() == "unknown"


# ---- What counts as published in the list of who works where --------------------------------------------------------------


def test_a_damaged_line_stands_where_it_stood_last(one: Machine) -> None:
    """The local branch of that name took its place. So nobody heard of what lies there and is not pushed yet."""
    one.edits(one.root, "found = 1", "found = 9")
    one.commits(one.root, "not pushed")
    a = one.thread("alpha", own=False, folder=one.root)
    line = one.git("rev-parse", LINE)
    file = one.root / ".git" / LINE
    file.write_bytes(b"")
    assert own_changes.published(one.root, [LINE], ()) == ([line], [line])
    assert a == one.root


def test_a_damaged_local_branch_matters_only_where_nobody_knows_the_line(
    one: Machine,
) -> None:
    line = one.git("rev-parse", LINE)
    one.edits(one.root, "found = 1", "found = 9")
    tip = one.commits(one.root, "not pushed")
    file, log = (
        one.root / ".git/refs/heads/main",
        one.root / ".git/logs/refs/heads/main",
    )
    file.write_bytes(b"")
    kept = log.read_bytes()
    log.unlink()
    assert own_changes.published(one.root, [LINE], ()) == ([line], [line])
    (one.root / ".git" / LINE).unlink()
    # Another machine has told where the line stands.
    assert own_changes.published(one.root, [LINE], [line]) == ([line], [])
    with pytest.raises(HarnessError, match="line_unreadable"):
        own_changes.published(one.root, [LINE], ())
    log.write_bytes(kept)
    assert own_changes.published(one.root, [LINE], ()) == ([tip], [])


def test_where_no_log_says_where_it_stood_the_last_list_goes_on(one: Machine) -> None:
    a = one.thread("alpha")
    one.edits(a, "found = 0", "found = 7")
    one.commits(a, "of alpha")
    assert holds(one) == {"alpha": ["total"]}
    (one.root / ".git/logs" / LINE).unlink(missing_ok=True)
    file = one.root / ".git" / LINE
    was = file.read_bytes()
    file.write_bytes(b"")
    with pytest.raises(HarnessError, match="line_unreadable"):
        own_changes.published(one.root, [LINE], ())
    b = one.thread("beta", start="alpha")
    one.edits(b, "found = 1", "found = 9")
    one.commits(b, "of beta")
    found = holds(one, ALL_S + 1)
    assert found["alpha"] == ["total"]
    (machine,) = one.seen()["machines"]
    assert any(
        "could not read project (line_unreadable)" in why for why in machine["unread"]
    )
    file.write_bytes(was)
    assert holds(one, 3 * ALL_S) == {"alpha": ["total"], "beta": ["other"]}
