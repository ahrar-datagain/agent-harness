"""The file of a branch or a line is damaged, for example empty after the power went off. Git leaves such a name out of
every list. That is not the same as a name that isn't there, and whoever decides something must not take it for that."""

import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from harness_core import (
    candidate,
    gc,
    land,
    landings,
    move_code,
    move_there,
    neighbours_list,
    own_changes,
    parity,
    paths,
    proof_plan,
    radar,
    strict_verification,
    ui_proof,
    unit_board,
    work,
    work_scope,
    workspace_policy,
)
from harness_core.damaged_names import REST
from harness_core.errors import HarnessError
from harness_core.neighbours import CLASH

from .check_who_has import ACTOR as AUTHOR
from .check_who_has import Day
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


def mends(said: str) -> None:
    """Run the command that is named."""
    way = next(part for part in said.split("`") if "mv " in part)
    allowed = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    subprocess.run(
        ["sh", "-c", way], env=allowed, check=True, capture_output=True, timeout=20
    )


def tells(said: str, what: str, file: Path | str = "") -> bool:
    """That this cannot be read, and the command that puts its file aside if nobody has done it yet."""
    way = r"(: |\. Run )`git -C \S+ rev-parse [^|`]+ \|\| \{ mv "
    return bool(re.search(re.escape(what) + way + re.escape(str(file)), said))


# ---- A commit that nobody has pushed ------------------------------------------------------------------------------------


def test_what_nobody_can_read_has_pushed_nothing(
    cfg: paths.HarnessPaths, root: Path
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
    kept = parity.store(comp) / "damaged-remotes%2Forigin%2Fmain"
    # If the server does not answer, the line is still one that nobody can read.
    fetch = f"git -C {comp} fetch origin +refs/heads/main:{LINE}"
    fetch += f" || {{ mv {kept} {file}; false; }}"
    whole = f"git -C {comp} rev-parse --verify --quiet '{LINE}^{{commit}}'"
    way = f"`{whole} || {{ mv {file} {kept} && {{ {fetch}; }}; }}` brings it back"
    assert f"Git cannot read origin/main: {way}" in said
    assert "No remote branch" not in said and "nobody here can tell" in why
    assert "because Git cannot read a remote branch" in why
    mends(said)
    assert kept.exists()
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
    broken: dict[str, parity.Way] = {}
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
    assert tells(said, "Git cannot read origin/main", file)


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


FEAT, HEAD = "refs/heads/feat", "refs/remotes/origin/HEAD"
DEVELOP, TOPIC = "refs/remotes/origin/develop", "refs/remotes/origin/topic"


@pytest.mark.parametrize("how", ["empty", "zeros", "other words", "shut"])
@pytest.mark.parametrize(
    ("lines", "follows", "damaged", "whole", "stays"),
    [
        # What the branch follows comes before all others. Nobody knows that of a damaged one.
        ([QA, LINE, DEVELOP], LINE, FEAT, "main", False),
        ([QA, LINE, DEVELOP], "", FEAT, "qa", False),
        # The line that the server calls its own, which this branch follows.
        ([LINE, DEVELOP], DEVELOP, HEAD, "develop", False),
        ([LINE, DEVELOP], DEVELOP, DEVELOP, "develop", False),
        # It is the only one that can be meant.
        ([DEVELOP], "", HEAD, "develop", False),
        ([DEVELOP], "", DEVELOP, "develop", False),
        # Whether it was this one is nowhere else.
        ([LINE, DEVELOP, TOPIC], TOPIC, HEAD, "main", False),
        # And here it decides nothing.
        ([LINE, DEVELOP, TOPIC], TOPIC, DEVELOP, "main", True),
        ([QA, LINE, DEVELOP], LINE, HEAD, "main", True),
        ([QA, LINE, DEVELOP], LINE, DEVELOP, "main", True),
        ([LINE, DEVELOP], "", HEAD, "main", True),
        ([LINE, DEVELOP], "", DEVELOP, "main", True),
        ([LINE, DEVELOP], DEVELOP, "refs/heads/main", "develop", True),
    ],
)
def test_no_other_line_is_approved_in_the_place_of_one_that_nobody_can_tell(
    root: Path,
    lines: list[str],
    follows: str,
    damaged: str,
    whole: str,
    stays: bool,
    how: str,
) -> None:
    git(root, "remote", "add", "origin", str(root.parent / "never"))
    for ref in lines:
        name = ref.rpartition("/")[2]
        commit(root, ".harness.toml", f'[verify.mappings]\n"a.py" = ["{name}.py"]')
        git(root, "update-ref", ref, "HEAD")
    git(root, "symbolic-ref", HEAD, DEVELOP)
    git(root, "switch", "-qc", "feat")
    commit(root, ".harness.toml", '[verify.mappings]\n"a.py" = ["feat.py"]')
    if follows:
        git(root, "branch", "-q", f"--set-upstream-to={follows}")
    assert approves(root) == whole
    file = parity.store(root) / damaged
    said = {"empty": "", "zeros": "0" * 40 + "\n", "other words": "no commit\n"}
    if how == "shut":
        file.chmod(0)
    else:
        file.write_text(said[how])
    assert approves(root) == (whole if stays else "unknown")
    file.chmod(0o644)


def approves(root: Path) -> str:
    """Whose settings hold, by the test that they name, or why none do."""
    (found,) = proof_plan.approved_settings(root, [root]).values()
    if found.policy is None:
        return found.issue
    return found.policy.mappings["a.py"][0].removesuffix(".py")


@pytest.mark.parametrize("damaged", ["HEAD", "trunk", "topic", ""])
def test_the_only_remote_can_have_another_name(root: Path, damaged: str) -> None:
    git(root, "remote", "add", "up", str(root.parent / "never"))
    commit(root, ".harness.toml", '[verify.mappings]\n"a.py" = ["trunk.py"]')
    for name in ("trunk", "topic"):
        git(root, "update-ref", f"refs/remotes/up/{name}", "HEAD")
    git(root, "symbolic-ref", "refs/remotes/up/HEAD", "refs/remotes/up/trunk")
    if damaged:
        hurts(root, f"refs/remotes/up/{damaged}")
    known = damaged not in ("HEAD", "trunk")
    assert approves(root) == ("trunk" if known else "unknown")
    # One that leads to a line that is gone is not damaged, and names none.
    (parity.store(root) / "refs/remotes/up/HEAD").write_text(
        "ref: refs/remotes/up/gone\n"
    )
    assert approves(root) == "no_line"


def test_nothing_is_approved_while_a_name_can_be_missing_that_nobody_can_name(
    root: Path,
) -> None:
    """Git says nothing at all of a folder that nobody may open, and what it lists looks whole."""
    commit(root, ".harness.toml", '[verify.mappings]\n"a.py" = ["main.py"]')
    git(root, "update-ref", LINE, "HEAD")
    commit(root, ".harness.toml", '[verify.mappings]\n"a.py" = ["local.py"]')
    assert approves(root) == "main"
    lines = parity.store(root) / "refs/remotes/origin"
    lines.chmod(0)
    try:
        assert "origin" not in git(root, "for-each-ref")
        assert approves(root) == "unknown"
    finally:
        lines.chmod(0o755)
    assert approves(root) == "main"


def test_a_repository_that_lost_all_its_names_is_not_a_new_one(tmp_path: Path) -> None:
    new = tmp_path / "new"
    git(tmp_path, "init", "-q", "-b", "main", "--ref-format=reftable", str(new))
    assert approves(new) == "unborn"
    git(new, "config", "user.email", "user@example.org")
    git(new, "config", "user.name", "Writer")
    commit(new, ".harness.toml", '[verify.mappings]\n"a.py" = ["main.py"]')
    assert approves(new) == "main"
    (parity.store(new) / "reftable/tables.list").write_text("")
    assert git(new, "for-each-ref") == "" and approves(new) == "unknown"


# ---- Looking, landing and closing -----------------------------------------------------------------------------------------


@pytest.fixture
def day(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Day:
    """EX-2 is handed in on the branch `mine`. `third` is somebody else's, with a commit of its own."""
    monkeypatch.setenv("T3CODE_THREAD_ID", AUTHOR.thread_id)
    one = Day(cfg, tmp_path / "day")
    one.commit(one.folder("third"), "of-third")
    one.git(one.root, "worktree", "remove", "--force", str(one.at / "third"))
    one.item("EX-2", "mine", "main")
    return one


def issues(day: Day) -> dict[str, tuple[str, str]]:
    """The issues about names that nobody can read, as `harness radar` has them."""
    (repo,) = parity.leftovers_snapshot(day.config, day.root)["repos"]
    about = ("parity_line_missing", "parity_name_unreadable")
    return {
        i["code"]: (i["message"], i["next_command"])
        for i in repo["issues"]
        if i["code"] in about
    }


def ready(day: Day) -> dict[str, Any]:
    return land.land_branch(day.config, day.root, AUTHOR, "mine")


def closes(day: Day) -> dict[str, Any]:
    return work.done_work(day.config, day.root, AUTHOR, work_id="EX-2")


def test_a_damaged_branch_of_somebody_else_holds_nobody_up(day: Day) -> None:
    file = hurts(day.root, "refs/heads/third")
    kept = day.root / ".git/damaged-heads%2Fthird"
    # Whoever looks at everything hears of it, with a command that is enough by itself.
    said, way = issues(day)["parity_name_unreadable"]
    assert said == "Git cannot read the branch third"
    assert f"mv {file} {kept} && {{ git -C {day.root} update-ref refs/heads/" in way
    assert not parity.leftovers_snapshot(day.config, day.root)["ready"]
    # Landing and closing go on.
    assert ready(day)["verdict"] == "READY"
    day.land("mine", "EX-2")
    day.publish(day.head(day.root))
    closed = closes(day)
    assert closed["ok"], closed["reasons"]
    mends(way)
    assert not issues(day) and day.git(day.root, "rev-parse", "third")


def test_a_branch_that_stands_on_nothing_stops_no_look_and_nobody_else(
    day: Day,
) -> None:
    """Git hands it out with zeros. Whoever asked for its history would get none for all branches."""
    tip = day.git(day.root, "rev-parse", "third")
    day.git(day.root, "pack-refs", "--all")
    packed = day.root / ".git/packed-refs"
    packed.write_text(packed.read_text().replace(tip, "0" * 40))
    said, way = issues(day)["parity_name_unreadable"]
    assert said == "Git cannot read the branch third"
    way_ = f"git -C {day.root} update-ref refs/heads/third {tip} {'0' * 40}"
    assert way == way_
    day.land("mine", "EX-2")
    day.publish(day.head(day.root))
    closed = closes(day)
    assert closed["ok"], closed["reasons"]
    day.git(day.root, *shlex.split(way)[3:])
    assert not issues(day)


@pytest.mark.parametrize("apply", [False, True])
def test_a_damaged_source_is_not_one_that_is_not_there(day: Day, apply: bool) -> None:
    tip = day.git(day.root, "rev-parse", "mine")
    hurts(day.root, "refs/heads/mine")
    for spelled in ("mine", "refs/heads/mine"):
        refused = land.land_branch(day.config, day.root, AUTHOR, spelled, apply=apply)
        assert refused["verdict"] == "BLOCKED" and not refused["applied"]
        assert refused["code"] == "git_cannot_read"
        assert tells(refused["apply_error"], "Git cannot read the branch mine")
    mends(refused["apply_error"])
    assert day.git(day.root, "rev-parse", "mine") == tip
    assert ready(day)["verdict"] == "READY"
    # One that was never there is still called that.
    other = land.land_branch(day.config, day.root, AUTHOR, "never")
    assert other["code"] == "invalid_source"


@pytest.mark.parametrize("spelled", ["", "origin/main", LINE])
def test_no_landing_and_no_close_is_measured_by_a_damaged_line(
    day: Day, spelled: str
) -> None:
    file = hurts(day.root, LINE)
    refused = land.land_branch(day.config, day.root, AUTHOR, "mine", into_ref=spelled)
    assert refused["verdict"] == "BLOCKED"
    assert tells(refused["apply_error"], "Git cannot read origin/main", file)
    moved = land.fast_forward(day.config, day.root)
    assert not moved["applied"] and f" mv {file} " in moved["apply_error"]
    assert "git push" not in str(issues(day))
    (code,) = issues(day)
    assert code == "parity_line_missing"
    closed = closes(day)
    assert not closed["ok"]
    # A sentence, and then the command.
    (said,) = [why for why in closed["reasons"] if "Git cannot read" in why]
    assert tells(said, " Git cannot read origin/main", file)


@pytest.fixture
def doubt(day: Day) -> Iterator[str]:
    """Nobody may open a folder of names. Git leaves out what is in it, and says nothing."""
    git(day.root, "branch", "sub/hidden", "third")
    # So the line itself is no question.
    git(day.root, "branch", "-q", "--set-upstream-to=origin/main", "main")
    folder = day.root / ".git/refs/heads/sub"
    folder.chmod(0)
    yield f"nobody knows which ones are missing: `git -C {day.root} refs verify`"
    folder.chmod(0o700)


def test_a_landing_waits_only_for_a_name_that_it_needs(day: Day, doubt: str) -> None:
    assert ready(day)["verdict"] == "READY"
    for spelled in ("sub/hidden", "refs/heads/sub/hidden"):
        refused = land.land_branch(day.config, day.root, AUTHOR, spelled)
        assert refused["verdict"] == "BLOCKED" and doubt in refused["apply_error"]
    # Whoever looks at everything hears of it.
    asked = parity.leftovers_snapshot(day.config, day.root)
    assert not asked["ready"] and not asked["complete"]
    (issue,) = [i for i in asked["issues"] if "unreadable" in i["code"]]
    assert issue["code"] == "parity_names_unreadable" and doubt in issue["message"]
    assert doubt not in land.fast_forward(day.config, day.root)["apply_error"]


def test_a_close_waits_only_for_a_name_that_it_needs(day: Day, doubt: str) -> None:
    day.land("mine", "EX-2")
    day.publish(day.head(day.root))
    git(day.root, "branch", "-m", "mine", "other")
    closed = closes(day)
    assert not closed["ok"] and doubt in " ".join(closed["reasons"])
    git(day.root, "branch", "-m", "other", "mine")
    closed = closes(day)
    assert closed["ok"], closed["reasons"]


@pytest.mark.parametrize("by", ["commit", "name", "older"])
def test_a_damaged_name_is_not_forgotten_where_nobody_can_tell_what_is_needed(
    day: Day, by: str
) -> None:
    """A commit says of no branch that it is not needed. All damaged ones were left out then."""
    tip = day.git(day.root, "rev-parse", "mine")
    hurts(day.root, "refs/heads/mine")
    source = {"commit": tip, "name": "mine", "older": "mine~1"}[by]
    for unit in (None, parity.UnitRefs(source=source)):
        (repo,) = parity.leftovers_snapshot(
            day.config, day.root, topics="ancestry", unit=unit
        )["repos"]
        assert [*repo["damaged"]] == ["mine"]
        assert "parity_name_unreadable" in {i["code"] for i in repo["issues"]}


def test_what_git_says_and_nobody_knows_stands_in_the_radar_and_stops_nothing(
    day: Day,
) -> None:
    """The file of the last merge had no line break at its end, and nothing could be landed or closed any more."""
    (day.root / ".git/ORIG_HEAD").write_text(day.git(day.root, "rev-parse", "main"))
    snap = radar.snapshot(day.config, day.root, self_thread="author")
    (line,) = [
        x for x in radar.format_radar_text(snap).splitlines() if "ORIG_HEAD" in x
    ]
    assert line.startswith("repo: Git says something that the harness does not know: ")
    assert ready(day)["verdict"] == "READY"
    assert land.fast_forward(day.config, day.root)["apply_error"] == ""
    day.land("mine", "EX-2")
    day.publish(day.head(day.root))
    closed = closes(day)
    assert closed["ok"], closed["reasons"]


def test_nothing_is_removed_while_names_can_be_missing(day: Day) -> None:
    folder = day.folder("done")
    day.commit(folder, "of-done")
    day.land("done")
    day.publish(day.head(day.root))
    git(day.root, "branch", "sub/hidden", "third")
    (day.root / ".git/refs/heads/sub").chmod(0)
    for whole in (False, True):
        if whole:
            (day.root / ".git/refs/heads/sub").chmod(0o700)
        gc.cleanup_worktrees_and_branches(day.root, config=day.config, apply=True)
        assert ("done" in git(day.root, "branch", "--list", "done")) is not whole
        assert folder.exists() is not whole


def test_a_hook_asks_for_nothing_more(day: Day, doubt: str) -> None:
    said = parity.leftovers_snapshot(day.config, day.root, advisory=True)
    assert not [i for i in said["issues"] if "unreadable" in i["code"]]


def test_a_submodule_is_not_pushed_while_names_can_be_missing(root: Path) -> None:
    git(root, "update-ref", LINE, "HEAD")
    new = commit(root, "a.py", "A = 2")
    folder = root / ".git/refs/remotes/origin"
    folder.chmod(0)
    broken: dict[str, parity.Way] = {}
    # Without any remote branch it would count as pushed.
    assert land.pushed([root], new, broken) is None and [*broken] == [REST]
    folder.chmod(0o700)
    broken.clear()
    assert land.pushed([root], new, broken) is False and not broken


def test_a_folder_whose_own_head_is_damaged_holds_up_only_its_own_item(
    day: Day,
) -> None:
    other, mine = day.folder("other"), day.at / "mine"
    for folder in (other, mine):
        git(folder, "switch", "-q", "--detach")
    (day.root / ".git/worktrees/other/HEAD").write_bytes(b"")
    (code,) = issues(day)
    assert code == "parity_name_unreadable"
    # A hook sees it without asking for more.
    quick = parity.leftovers_snapshot(day.config, day.root, advisory=True)
    assert [i["paths"] for i in quick["issues"] if i["code"] == code] == [[str(other)]]
    assert ready(day)["verdict"] == "READY"
    (day.root / ".git/worktrees/mine/HEAD").write_bytes(b"")
    closed = closes(day)
    assert not closed["ok"]
    assert f"Git cannot read what {mine} stands on" in " ".join(closed["reasons"])


def test_no_secret_in_a_damaged_name_is_shown_anywhere(day: Day) -> None:
    name = "fix-ghp_" + "0123456789abcdef" * 2 + "0123"
    git(day.root, "branch", name)
    hurts(day.root, f"refs/heads/{name}")
    row = move_code.describe(day.at / "mine", "one")
    shown = [
        parity.leftovers_snapshot(day.config, day.root),
        radar.snapshot(day.config, day.root),
        unit_board.observe(day.config, day.root),
        move_code.stays(row, [name]),
        ready(day),
        closes(day),
    ]
    assert "ghp_" not in json.dumps(shown, default=str)
    # Whoever names it themselves hears why there is no answer to it.
    refused = land.land_branch(day.config, day.root, AUTHOR, name)
    assert "not shown here" in refused["apply_error"]


@pytest.mark.parametrize("setting", [False, True])
def test_a_line_from_the_settings_is_not_wrong_there_because_it_is_damaged(
    day: Day, setting: bool
) -> None:
    if setting:
        day.commit(day.root, ".harness.toml", '[parity]\nline = "origin/main"\n')
    hurts(day.root, LINE)
    (repo,) = parity.leftovers_snapshot(day.config, day.root)["repos"]
    assert repo["line"] == LINE and repo["line_source"] == "unreadable"
    assert not [i for i in repo["issues"] if i["code"] == "parity_config_invalid"]
    # No second one of these takes its place.
    git(day.root, "update-ref", MASTER, "main")
    (repo,) = parity.leftovers_snapshot(day.config, day.root)["repos"]
    assert repo["line"] == LINE and not repo["line_oid"]


def test_where_the_root_is_on_a_damaged_branch_that_one_is_named(day: Day) -> None:
    """Git calls it an ambiguous argument, no such ref or an unknown revision, whatever it is asked."""
    hurts(day.root, "refs/heads/main")
    for refused in (ready(day), land.fast_forward(day.config, day.root)):
        assert tells(refused["apply_error"], "Git cannot read the branch main")
    assert "parity_line_missing" in issues(day)
    closed = closes(day)
    assert not closed["ok"]
    assert "Git cannot read the branch main" in " ".join(closed["reasons"])
    mends(ready(day)["apply_error"])
    assert ready(day)["verdict"] == "READY"
    # Nobody knows what it follows, so another line is no answer.
    hurts(day.root, "refs/heads/main")
    broken: dict[str, parity.Way] = {}
    refs, upstreams = parity.ref_inventory(day.root, broken=broken)
    branch = parity.worktrees(day.root)[0]["branch"]
    assert branch == "refs/heads/main" == parity.stands_on(day.root)
    line = parity.resolve_line(refs, upstreams, branch, "", broken)
    assert line == (branch, "unreadable")
    line = parity.resolve_line(refs, upstreams, branch, "origin/main", broken)
    assert line == (LINE, "config")


def test_where_git_fails_only_a_damaged_branch_of_that_folder_is_named(
    day: Day,
) -> None:
    hurts(day.root, "refs/heads/mine")
    assert "fsck" in parity.unreadable(day.root)
    said = parity.unreadable(day.at / "mine")
    assert said.startswith("Git cannot read the branch mine: ")
    assert said.endswith("` brings it back.")


def test_an_item_whose_own_branch_is_damaged_is_not_closed(day: Day) -> None:
    """Nobody can say whether something lies there that was never handed in."""
    day.land("mine", "EX-2")
    day.publish(day.head(day.root))
    hurts(day.root, "refs/heads/mine")
    closed = closes(day)
    assert not closed["ok"]
    (said,) = [why for why in closed["reasons"] if "Git cannot read" in why]
    assert "the branch mine" in said
    mends(said)
    closed = closes(day)
    assert closed["ok"], closed["reasons"]


def test_a_hand_in_from_a_folder_with_a_damaged_branch_says_so(day: Day) -> None:
    folder = day.at / "mine"
    hurts(day.root, "refs/heads/mine")
    trees = {t["worktree"]: t for t in parity.worktrees(day.root)}
    assert trees[str(folder)]["branch"] == "refs/heads/mine"
    with pytest.raises(work.LocalRefusal, match="item_source_unclear") as refused:
        day.submit(folder, "EX-2")
    said = refused.value.said
    assert tells(said, "Git cannot read the branch mine")
    mends(said)
    day.submit(folder, "EX-2")
    # A folder without its file says nothing of itself.
    (folder / ".git").unlink()
    assert parity.stands_on(folder) == ""


@pytest.mark.parametrize("ref", [LINE, "refs/heads/mine"])
def test_a_hand_in_from_another_folder_says_what_it_cannot_be_measured_by(
    day: Day, ref: str
) -> None:
    """It is measured by the line, and by where the item was before."""
    file = hurts(day.root, ref)
    with pytest.raises(work.LocalRefusal, match="item_source_unclear") as refused:
        day.submit(day.folder("other"), "EX-2")
    name = "origin/main" if ref == LINE else "the branch mine"
    assert tells(refused.value.said, f"Git cannot read {name}", file)


def test_no_item_starts_from_another_line_than_the_damaged_one(day: Day) -> None:
    git(day.root, "update-ref", MASTER, "third")
    other = day.git(day.root, "rev-parse", "third")
    file = hurts(day.root, LINE)

    def starts(key: str) -> str:
        day.start(day.folder(key), key)
        with work.open_db(day.config, day.root, write=False) as db:
            assert db is not None
            asked = "SELECT meta_json FROM work_events WHERE work_id=? AND kind='start'"
            (said,) = db.execute(asked, (key,)).fetchone()
        return str(said)

    assert other not in starts("EX-8")
    file.unlink()
    assert other in starts("EX-9")


def test_a_release_candidate_is_built_on_no_other_line_than_the_damaged_one(
    day: Day, candidate_enabled: None
) -> None:
    git(day.root, "remote", "set-url", "origin", str(day.root))

    def asks(action: str, **more: Any) -> dict[str, Any]:
        return candidate.run(day.config, day.root, AUTHOR, action, **more)

    assert asks("accept", unit="a", owner="author", sources=["mine"])["ok"]
    assert asks("status")["ok"]
    file = hurts(day.root, LINE)
    said = ""
    for action in ("status", "refresh"):
        with pytest.raises(work.LocalRefusal, match="candidate_base_missing") as no:
            asks(action)
        assert tells((said := no.value.said), "Git cannot read origin/main", file)
    git(day.root, "update-ref", MASTER, "main")
    with pytest.raises(work.LocalRefusal, match="candidate_base_missing"):
        asks("refresh")
    mends(said)
    assert asks("status")["ok"]


def test_a_deleted_file_is_not_compared_with_another_commit_than_the_line(
    day: Day, tmp_path: Path
) -> None:
    assert parity.deletion_base(day.root, day.root)[0]
    file = hurts(day.root, LINE)
    with pytest.raises(parity.Damaged) as no:
        parity.deletion_base(day.root, day.root)
    assert no.value.way.said == "Git cannot read origin/main"
    day.git(day.root, "rm", "-q", "item")
    repos = [radar.git_repo_status(day.root, day.root)]
    _, (failure,) = strict_verification.classify_missing(day.root, ["item"], repos)
    assert f" mv {file} " in failure["fix"] and failure["fix"].endswith("Then retry.")


def test_nobody_says_that_an_earlier_landing_got_nowhere_on_a_damaged_branch(
    day: Day,
) -> None:
    tip = day.git(day.root, "rev-parse", "main")
    row = landings.Landing(
        "mine", tip, tip, ["mine"], line=LINE, applied=False, root_branch="main"
    )
    assert landings.went(day.root, [row]) == [row]
    # Another damaged branch does not matter for that.
    hurts(day.root, "refs/heads/third")
    assert landings.went(day.root, [row]) == [row]
    # Git takes a name also for the folder of longer ones.
    file = hurts(day.root, "refs/heads/gone/further")
    assert landings.went(day.root, [replace(row, root_branch="gone")]) == []
    file.unlink()
    hurts(day.root, "refs/heads/main")
    with pytest.raises(parity.Damaged) as no:
        landings.went(day.root, [row])
    assert no.value.way.said == "Git cannot read the branch main"


@pytest.mark.parametrize(
    ("damaged", "told"),
    [
        # It was cut off, and the root was on `dev` then.
        ("refs/heads/dev", "the branch dev"),
        ("refs/heads/third", ""),
    ],
)
@pytest.mark.parametrize("replayed", [False, True])
def test_no_close_takes_a_landing_for_one_that_got_nowhere(
    day: Day, replayed: bool, damaged: str, told: str
) -> None:
    tip = day.git(day.root, "rev-parse", "mine")
    made = day.git(day.root, "rev-parse", "main") if replayed else tip
    git(day.root, "branch", "dev", "mine")
    row = landings.Landing(
        *("mine", made, tip, ["mine"]),
        line=LINE,
        work_id="EX-2",
        applied=False,
        root_branch="dev",
    )
    with radar.open_db(day.config, day.root, write=True) as db:
        landings.remember(db, "repo", row)
    hurts(day.root, damaged)
    closed = " ".join(closes(day)["reasons"])
    assert ("Git cannot read" in closed) is bool(told) and told in closed


def test_a_release_on_a_damaged_line_is_not_one_that_never_was(
    day: Day, candidate_enabled: None
) -> None:
    tip = day.git(day.root, "rev-parse", "mine")
    made = day.git(day.root, "rev-parse", "main")
    git(day.root, "branch", "-q", "--set-upstream-to=origin/main", "main")
    git(day.root, "update-ref", QA, made)
    with radar.open_db(day.config, day.root, write=True) as db:
        landings.publish(db, "repo", [landings.Published(tip, made, line=QA)])
    asked = work.get_contract_spec(day.config, day.root, AUTHOR, work_id="EX-2")
    assert work_scope.results(day.config, day.root, asked["item"], {}) == {"repo": made}
    hurts(day.root, QA)
    said = " ".join(closes(day)["reasons"])
    assert tells(said, "item_source_unclear: repo. Git cannot read origin/qa")


STAGE = '[land.environments.stage]\nbase_url = "https://web.example.org"\nrequire_deployed_on = ["origin/{}"]\n'


@pytest.mark.parametrize(
    ("line", "damaged", "environment", "unknown"),
    [
        # What the line is called is known, whatever its file has.
        ("main", LINE, "stage", False),
        # A landing would go to another line, and the commit could be on this one as well.
        ("qa", QA, "", True),
        ("qa", "refs/heads/third", "", False),
        ("qa", "refs/heads/main", "", True),
    ],
)
def test_nobody_says_that_a_commit_is_not_on_a_line_that_cannot_be_read(
    day: Day, line: str, damaged: str, environment: str, unknown: bool
) -> None:
    git(day.root, "update-ref", QA, "main")
    git(day.root, "branch", "-q", "--set-upstream-to=origin/main", "main")
    (day.root / ".harness.toml").write_text(STAGE.format(line))
    tip = day.git(day.root, "rev-parse", "third")
    file = hurts(day.root, damaged)
    asked = ui_proof.deployments_asked(
        day.root, {"repo"}, purpose="inspect", commits={"repo": tip}
    )
    assert asked.environments == ({"repo": environment} if environment else {})
    if unknown:
        lines, way = asked.unplaced["repo"]
        assert lines == [f"origin/{line}"] and f" mv {file} " in way
    else:
        assert not asked.unplaced


def test_a_close_says_why_nobody_knows_the_line(day: Day) -> None:
    git(day.root, "update-ref", QA, "main")
    (day.root / ".harness.toml").write_text(STAGE.format("qa"))
    file = hurts(day.root, "refs/heads/main")
    (said,) = [y for y in closes(day)["reasons"] if "deployment_line_unknown" in y]
    what = "whether repo lands there: Git cannot read the branch main"
    assert tells(said, what, file)
    assert "is on no branch" not in said


def test_a_landing_that_goes_on_says_which_branch_nobody_can_read(day: Day) -> None:
    """It was cut off right after the root moved. Then somebody put the root on another branch."""
    does = land._advance  # pyright: ignore[reportPrivateUsage]

    def stops(*given: Any, **named: Any) -> Any:
        does(*given, **named)
        raise KeyboardInterrupt

    def lands() -> dict[str, Any]:
        return land.land_branch(
            day.config, day.root, AUTHOR, "mine", apply=True, cleanup=False
        )

    with patch.object(land, "_advance", stops), pytest.raises(KeyboardInterrupt):
        lands()
    day.git(day.root, "switch", "-qc", "next")
    hurts(day.root, "refs/heads/main")
    left = lands()["apply_error"]
    assert tells(left, "stopped after that (Git cannot read the branch main")


def test_the_settings_name_a_line_that_is_here_and_damaged(day: Day) -> None:
    (day.root / ".harness.toml").write_text(STAGE.format("main"))
    assert workspace_policy.validate(day.root, purpose="land") == ""
    hurts(day.root, LINE)
    with pytest.raises(HarnessError) as no:
        workspace_policy.validate(day.root, purpose="land")
    assert no.value.detail["reason"] == "unreadable_remote_line"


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


def why(machine: Machine) -> str:
    return " ".join(machine.seen()["machines"][0]["unread"])


@pytest.mark.parametrize("log", [True, False], ids=["with a log", "without one"])
def test_a_thread_whose_branch_is_damaged_keeps_its_changes_and_no_others(
    one: Machine, log: bool
) -> None:
    """Git calls every file in its folder new. So first the thread had no change any more, and soon all files."""
    a, b = one.thread("alpha"), one.thread("beta")
    one.edits(a, "found = 0", "found = 7")
    one.commits(a, "of alpha")
    one.edits(a, "found = 1", "found = 8")
    one.edits(b, "{}", "[]", "words.json")
    was = {"alpha": ["other", "total"], "beta": []}
    assert holds(one) == was and not why(one)
    file = hurts(one.root, "refs/heads/alpha")
    kept = file.parents[2] / "logs/refs/heads/alpha"
    said = parity.unreadable(a) if log else ""
    if not log:
        kept.unlink()
    for later in (0, ALL_S, 4 * ALL_S, 9 * ALL_S):
        one.ask(a)
        assert holds(one, later) == was
        (row,) = [
            row
            for row in neighbours_list.listing(one.config.state, None, 0)["threads"]
            if row["thread"] == "mcp:alpha"
        ]
        assert set(row["changes"]["project"]) == {"app.py"}
        assert "could not read alpha of project (branch_unreadable)" in why(one)
    assert not one.told("beta")
    if log:
        mends(said)
        one.edits(a, "found *= row", "found += 2 * row")
        assert holds(one, 30 * ALL_S) == was and not why(one)


@pytest.mark.parametrize("again", [False, True], ids=["", "in another folder"])
def test_what_a_damaged_branch_made_is_known_to_whoever_looks_for_the_first_time(
    one: Machine, again: bool
) -> None:
    a = one.thread("alpha")
    one.edits(a, "found = 0", "found = 7")
    one.commits(a, "of alpha")
    if again:
        # Now only the log of the branch says that it was made there.
        one.git("worktree", "remove", "--force", str(a))
        one.git("worktree", "add", "-q", str(a), "alpha")
    hurts(one.root, "refs/heads/alpha")
    assert holds(one) == {"alpha": ["total"]}


def test_a_new_branch_without_a_commit_is_not_a_damaged_one(one: Machine) -> None:
    a = one.thread("alpha")
    one.edits(a, "found = 0", "found = 7")
    one.commits(a, "of alpha")
    assert holds(one)["alpha"] == ["total"]
    one.git("switch", "-q", "--orphan", "fresh", at=a)
    (a / "own.py").write_text("x = 1\n")
    one.ask(a)
    assert holds(one, ALL_S)["alpha"] == [] and not why(one)


def test_a_damaged_branch_does_not_keep_others_from_hearing_of_a_clash(
    one: Machine,
) -> None:
    a, b, third = (one.thread(name) for name in ("alpha", "beta", "gamma"))
    one.edits(third, "found = 0", "found = 5")
    one.look()
    hurts(one.root, "refs/heads/gamma")
    one.edits(a, "found = 0", "found = 7")
    one.edits(b, "found = 0", "found = 9")
    for later in (0, ALL_S):
        one.look(time.time() + later)
    found = {
        thing["peer"]: thing.get("lines") for thing in one.seen("alpha")["overlaps"]
    }
    assert {who.rpartition(":")[2]: lines for who, lines in found.items()} == {
        "beta": CLASH,
        "gamma": "",
    }


# ---- Whoever else only shows ----------------------------------------------------------------------------------------------


def test_the_board_names_what_it_cannot_measure(day: Day) -> None:
    for ref in ("refs/heads/third", QA):
        hurts(day.root, ref)
    board = unit_board.observe(day.config, day.root)
    named = [i["scope"] for i in board["unknowns"] if i["reason"] == "name_unreadable"]
    assert sorted(named) == ["repo/origin/qa", "repo/third"]
    said = unit_board.render(board)
    assert "  ? repo/third tip name_unreadable" in said
    assert "How a branch comes back that Git cannot read: harness radar" in said
    assert str(day.root) not in said + json.dumps(board)
    assert any(unit["branch"] == "mine" for unit in board["units"])
    # The line it would use is still that one, and not the next.
    assert board["repos"][0]["remote"] == "origin/qa"


@pytest.mark.parametrize("line", [LINE, QA])
def test_the_board_does_not_call_a_damaged_line_wrong(day: Day, line: str) -> None:
    git(day.root, "update-ref", QA, "main")
    name = line.removeprefix(parity.REMOTE)
    (day.root / ".harness.toml").write_text(f'[parity]\nline = "{name}"\n')
    hurts(day.root, line)
    board = unit_board.observe(day.config, day.root)
    reasons = {i["reason"] for i in board["unknowns"]}
    assert "name_unreadable" in reasons and "invalid_remote_line" not in reasons
    # And nothing is measured against another one in its place.
    (header,) = board["repos"]
    assert header["remote"] == name and not header["comparison_head"]


def test_a_thread_that_moves_hears_what_is_damaged(day: Day) -> None:
    folder = day.at / "mine"
    row = move_code.describe(folder, "one")
    hurts(day.root, "refs/heads/third")
    assert not [one for one in move_code.stays(row, ["mine"]) if "third" in one]
    (said,) = [one for one in move_code.stays(row, ["third"]) if "third" in one]
    assert said.startswith("mine: ") and tells(said, "Git cannot read the branch third")
    assert said.endswith("` brings it back. Until then it stays here")
    hurts(day.root, "refs/heads/mine")
    with pytest.raises(move_there.No, match="Git cannot read the branch mine") as no:
        move_code.describe(folder, "one")
    mends(str(no.value))
    assert move_code.describe(folder, "one") == row


def test_a_damaged_stash_comes_back_from_its_log(day: Day) -> None:
    (day.root / "item").write_text("open")
    git(day.root, "stash", "-q")
    stood = git(day.root, "rev-parse", "stash")
    hurts(day.root, "refs/stash")
    _, way = issues(day)["parity_name_unreadable"]
    mends(way)
    assert git(day.root, "rev-parse", "stash") == stood


def test_a_thread_hears_first_that_its_own_branch_is_damaged(day: Day) -> None:
    folder = day.at / "mine"
    hurts(day.root, "refs/heads/third")
    said, _ = radar.build_brief(day.config, folder, self_thread="author")
    assert "Git cannot read" not in said and "name_unreadable=1" in said
    file = hurts(day.root, "refs/heads/mine")
    said, _ = radar.build_brief(day.config, folder, self_thread="author")
    (line,) = [
        one for one in said.splitlines() if "Git cannot read the branch mine" in one
    ]
    assert tells(line, "Git cannot read the branch mine", file)
    assert line.endswith("` brings it back.")
    # In the root as well, whatever it follows.
    hurts(day.root, "refs/heads/main")
    said, _ = radar.build_brief(day.config, day.root, self_thread="author")
    assert tells(said, "Git cannot read the branch main")
    assert "Git cannot read the branch mine" not in said
