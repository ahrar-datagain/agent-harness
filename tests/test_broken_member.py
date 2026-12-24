"""One of several repositories of a workspace is broken. Whoever shows something names it and shows the others all the
same. Whoever changes something refuses the whole workspace, and names the right one."""

import json
import os
import shutil
import signal
import time
from pathlib import Path

import pytest

import harness_cli
from harness_core import (
    gc,
    migration_giver,
    migration_map,
    migration_view,
    parity,
    paths,
    radar,
    unit_board,
)
from harness_core.errors import HarnessError

from .test_workspace_members import cfg as cfg
from .test_workspace_members import commit, git, group

pytestmark = pytest.mark.usefixtures("isolated_agent_environment")

BROKEN: dict[str, tuple[bytes, str]] = {
    "gone": (
        b"gitdir: /nonexistent/x\n",
        "leads to /nonexistent/x, which is not there",
    ),
    "empty": (b"", "does not say where the repository is"),
    "words": (b"hello\n", "does not say where the repository is"),
    "bytes": (b"gitdir: \xff\xfe\n", "which is not there"),
}


def numbered(repo: Path) -> None:
    (repo / "alembic/versions").mkdir(parents=True)
    commit(repo, "alembic/versions/0001_a.py", "revision = '0001'\ndown_revision = None")  # fmt: skip


def breaks(repo: Path, way: str = "gone") -> None:
    shutil.rmtree(repo / ".git")
    (repo / ".git").write_bytes(BROKEN[way][0])


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    space = group(tmp_path / "shop", "api", "box", "web")
    for name in ("api", "box", "web"):
        numbered(space / name)
    return space


@pytest.mark.parametrize("way", BROKEN)
def test_the_status_and_the_brief_have_all_others(
    cfg: paths.HarnessPaths, shop: Path, way: str
) -> None:
    whole = radar.format_radar_text(radar.snapshot(cfg, shop))
    assert "Repos: api@main (0 dirty) | box@main (0 dirty) | web@main" in whole
    breaks(shop / "box", way)
    (shop / "web/a.py").write_text("A = 2\n")
    snap = radar.snapshot(cfg, shop)
    said = radar.format_radar_text(snap)
    assert "Repos: api@main (0 dirty) | web@main (1 dirty)" in said
    wrong = [one for one in said.splitlines() if "parity_unsafe_checkout" in one]
    assert len(wrong) == 1 and wrong[0].startswith("NOT READY box ")
    assert not snap["leftovers"]["ready"] and not snap["leftovers"]["complete"]
    brief, _ = radar.build_brief(cfg, shop)
    assert "api@main (0 dirty), web@main (1 dirty)" in brief
    assert "box unsafe_checkout=1" in brief


def test_a_folder_in_which_nothing_can_be_read_says_only_that(
    cfg: paths.HarnessPaths, shop: Path
) -> None:
    for name in ("api", "box", "web"):
        breaks(shop / name)
    snap = radar.snapshot(cfg, shop)
    codes = [(i["repo"], i["code"]) for i in snap["leftovers"]["issues"]]
    assert codes == [(n, "parity_unsafe_checkout") for n in ("api", "box", "web")]
    assert "Repos: none that can be read" in radar.format_radar_text(snap)
    maps, broken = migration_map.each(cfg, shop)
    assert not maps and [repo.name for repo in broken] == ["api", "box", "web"]


def test_a_repository_that_is_broken_itself_is_refused_as_before(
    cfg: paths.HarnessPaths, shop: Path
) -> None:
    breaks(shop / "box")
    snap = radar.snapshot(cfg, shop / "box")
    assert [i["code"] for i in snap["leftovers"]["issues"]] == ["parity_unsafe_checkout"]  # fmt: skip
    assert not snap["repos"]


@pytest.mark.parametrize("way", BROKEN)
def test_the_migrations_of_all_others_are_shown(
    cfg: paths.HarnessPaths,
    shop: Path,
    way: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaks(shop / "box", way)
    monkeypatch.chdir(shop)
    assert harness_cli.main(["migration", "status"]) == 0
    said = capsys.readouterr().out.splitlines()
    heads = [line.split(" · ")[0] for line in said if " · alembic/versions · " in line]
    assert heads == ["api", "web"]
    (line,) = [one for one in said if one.startswith("NOT READ: box")]
    assert BROKEN[way][1] in line and f"`git -C {shop / 'box'} status`" in line
    assert harness_cli.main(["migration", "status", "--json"]) == 0
    found = json.loads(capsys.readouterr().out)
    assert [m["repo"] for m in found["maps"]] == ["api", "web"]
    assert [one["repo"] for one in found["unread"]] == ["box"]
    # Whoever asks for that one alone is told so, and a healthy one is not held up.
    assert harness_cli.main(["migration", "status", "--repo", "box"]) == 1
    assert "NOT READ: box" in capsys.readouterr().out
    assert harness_cli.main(["migration", "status", "--repo", "api"]) == 0
    assert "NOT READ" not in capsys.readouterr().out


def test_a_setting_that_makes_no_sense_is_refused_all_the_same(
    cfg: paths.HarnessPaths, shop: Path
) -> None:
    """That is no repository that Git cannot open, and nobody may take it for one."""
    breaks(shop / "box")
    (shop / ".harness.toml").write_text("[migrations]\nsurprise = 1\n")
    with pytest.raises(HarnessError, match="workspace_policy_invalid"):
        migration_map.each(cfg, shop)


def test_whoever_closes_a_number_or_reads_in_the_background(
    cfg: paths.HarnessPaths, shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    breaks(shop / "box")
    # A change needs all of them.
    for ask in (migration_map.of_workspace, migration_giver.mains):
        with pytest.raises(HarnessError, match="leak_git_failed"):
            ask(cfg, shop, "")
    assert migration_giver.mains(cfg, shop, "", shown=True) == [
        shop / "api",
        shop / "web",
    ]
    # The map of a healthy one is read again, although its neighbour is broken.
    web = shop / "web"
    commit(web, "alembic/versions/0002_b.py", "revision = '0002'\ndown_revision = '0001'")  # fmt: skip
    monkeypatch.setattr("sys.argv", ["reader", "", str(web)])

    def calm(_: int) -> int:
        return 0

    monkeypatch.setattr(os, "nice", calm)
    migration_map.reader()
    signal.alarm(0)
    (found,) = migration_view.last(cfg.state, web, web / ".git")
    assert found["next"] == "0003"


def test_the_units_of_all_others_are_shown(cfg: paths.HarnessPaths, shop: Path) -> None:
    git(shop / "web", "branch", "of-web")
    breaks(shop / "box")
    board = unit_board.observe(cfg, shop)
    assert {u["repo"] for u in board["units"]} >= {"web"}
    assert {repo["repo"] for repo in board["repos"]} == {"api", "web"}
    wrong = [i for i in board["unknowns"] if i["reason"] == "parity_unsafe_checkout"]
    assert [i["scope"] for i in wrong] == ["repo/box"]


def test_whoever_changes_something_refuses_all_of_it_and_names_the_right_one(
    cfg: paths.HarnessPaths, shop: Path
) -> None:
    breaks(shop / "box")
    with pytest.raises(parity.UnsafeCheckout) as refused:
        parity.checked_workspace(shop)
    assert refused.value.issue()["repo"] == "box"
    # The inventory that landing, cleaning up and a handoff decide by.
    inventory = parity.leftovers_snapshot(cfg, shop)
    assert not inventory["repos"] and not inventory["complete"]
    assert [i["repo"] for i in inventory["issues"]] == ["box"]
    # Also if it is handed one that was only made to be shown.
    shown = parity.leftovers_snapshot(cfg, shop, shown=True)
    assert [repo["repo"] for repo in shown["repos"]] == ["api", "web"]
    git(shop / "api", "branch", "merged")
    for snapshot in (None, inventory, shown):
        report = gc.cleanup_worktrees_and_branches(
            shop, apply=True, config=cfg, snapshot=snapshot
        )
        assert [i["repo"] for i in report["issues"]] == ["box"]
        assert not report["deleted_branches"] and not report["merged_branches"]
    assert git(shop / "api", "rev-parse", "merged")


def test_one_that_nobody_may_look_into_stops_a_clean_up_as_well(
    cfg: paths.HarnessPaths, shop: Path
) -> None:
    """The system refuses it here, and not our own check. A clean-up knows only one name for what it may not touch."""
    slots = shop / "box/.git/worktrees"
    slots.mkdir()
    slots.chmod(0)
    git(shop / "api", "branch", "merged")
    try:
        assert "api@main" in radar.format_radar_text(radar.snapshot(cfg, shop))
        shown = parity.leftovers_snapshot(cfg, shop, shown=True)
        assert [repo["repo"] for repo in shown["repos"]] == ["api", "web"]
        report = gc.cleanup_worktrees_and_branches(shop, apply=True, config=cfg, snapshot=shown)  # fmt: skip
    finally:
        slots.chmod(0o700)
    assert [(i["repo"], i["code"]) for i in report["issues"]] == [("box", "parity_unsafe_checkout")]  # fmt: skip
    assert not report["deleted_branches"] and git(shop / "api", "rev-parse", "merged")


def test_a_checkout_in_a_folder_of_a_thread_is_the_one_that_counts(
    cfg: paths.HarnessPaths, shop: Path, tmp_path: Path
) -> None:
    """There lie worktrees, and the repositories that they belong to lie somewhere else."""
    desk = tmp_path / "desk"
    desk.mkdir()
    for name in ("api", "box", "web"):
        git(shop / name, "worktree", "add", "-qb", "mine", str(desk / name))
    assert len(radar.snapshot(cfg, desk)["repos"]) == 3
    (desk / "box/.git").write_text("gitdir: /nonexistent/x\n")
    snap = radar.snapshot(cfg, desk)
    assert [repo["name"] for repo in snap["repos"]] == ["api", "web"]
    codes = [(i["repo"], i["code"]) for i in snap["leftovers"]["issues"]]
    assert [n for n, code in codes if code == "parity_unsafe_checkout"] == ["box"]


def test_it_costs_no_more_for_many(
    cfg: paths.HarnessPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each repository is checked once for this, from its files."""
    space = group(tmp_path / "many", *(f"r{n}" for n in range(12)))
    breaks(space / "r3")
    seen: list[str] = []
    real = parity.checked_checkout

    def counted(path: Path, **more: Path | None) -> Path:
        seen.append(path.name)
        return real(path, **more)

    monkeypatch.setattr(parity, "checked_checkout", counted)
    began = time.monotonic()
    asked, torn = parity.usable(space)
    assert asked == space and [repo.name for repo in torn] == ["r3"]
    assert sorted(seen) == sorted(f"r{n}" for n in range(12))
    assert time.monotonic() - began < 5
