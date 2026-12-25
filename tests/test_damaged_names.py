"""The file of a branch or a line is damaged, for example empty after the power went off. Git leaves such a name out of
every list. That is not the same as a name that isn't there, and whoever decides something must not take it for that."""

import json
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from harness_core import (
    gc,
    land,
    move_code,
    parity,
    paths,
    proof_plan,
    radar,
    unit_board,
    work,
)

from .check_who_has import ACTOR as AUTHOR
from .check_who_has import Day
from .test_neighbours import Machine
from .test_neighbours import one as one
from .test_workspace_members import ACTOR, LINE, commit, git, landed_with_a_submodule
from .test_workspace_members import cfg as cfg
from .test_workspace_members import root as root

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

QA, MASTER = "refs/remotes/origin/qa", "refs/remotes/origin/master"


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


# ---- The settings that somebody has approved ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "upstream", "damaged", "approved"),
    [
        ([LINE], "", [], "published"),
        ([LINE], "", [LINE], ""),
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


FEAT, HEAD = "refs/heads/feat", "refs/remotes/origin/HEAD"
DEVELOP, TOPIC = "refs/remotes/origin/develop", "refs/remotes/origin/topic"


@pytest.mark.parametrize("how", ["empty"])
@pytest.mark.parametrize(
    ("lines", "follows", "damaged", "whole", "stays"),
    [
        # What the branch follows comes before all others. Nobody knows that of a damaged one.
        ([QA, LINE, DEVELOP], LINE, FEAT, "main", False),
        ([QA, LINE, DEVELOP], "", FEAT, "qa", False),
        # The line that the server calls its own, which this branch follows.
        ([LINE, DEVELOP], DEVELOP, HEAD, "develop", False),
        ([LINE, DEVELOP], DEVELOP, DEVELOP, "develop", False),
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


@pytest.mark.parametrize("spelled", [""])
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


# ---- What counts as published in the list of who works where --------------------------------------------------------------


def why(machine: Machine) -> str:
    return " ".join(machine.seen()["machines"][0]["unread"])


# ---- Whoever else only shows ----------------------------------------------------------------------------------------------


def test_a_damaged_stash_comes_back_from_its_log(day: Day) -> None:
    (day.root / "item").write_text("open")
    git(day.root, "stash", "-q")
    stood = git(day.root, "rev-parse", "stash")
    hurts(day.root, "refs/stash")
    _, way = issues(day)["parity_name_unreadable"]
    mends(way)
    assert git(day.root, "rev-parse", "stash") == stood
