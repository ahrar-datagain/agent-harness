"""Whose a folder of notes is, and who may read it. Folder names and notes are synthetic."""

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from harness_core import paths, radar, workspace_policy
from harness_core.errors import HarnessError, render
from harness_core.memory import policy, stores


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "home"
    base.mkdir()
    for key in list(os.environ):
        if key.startswith(
            ("XDG_", "CODEX_", "CLAUDE", "T3CODE_", "ANTIGRAVITY_", "HARNESS_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(base))
    return base


def repo(path: Path, *readers: str) -> Path:
    (path / ".git").mkdir(parents=True)
    if readers:
        table = f"[memory]\nproject_readers = {json.dumps(readers)}\n"
        (path / ".harness.toml").write_text(table)
    return path


def claude_folder(home: Path, checkout: Path) -> Path:
    folder = home / ".claude" / "projects" / stores.folder_name(checkout) / "memory"
    folder.mkdir(parents=True)
    return folder


def found(workspace: Path) -> list[stores.Store]:
    return stores.project_stores(paths.resolve(), workspace)


def test_folder_name_replaces_everything_but_letters_and_digits() -> None:
    assert (
        stores.folder_name(Path("/srv/My_App.v2/work tree"))
        == "-srv-My-App-v2-work-tree"
    )
    with pytest.raises(HarnessError) as caught:
        stores.folder_name(Path("/" + "d" * 201))
    assert caught.value.code == "memory_project_unresolved"


def test_a_checkout_resolves_to_its_own_folder(home: Path, tmp_path: Path) -> None:
    checkout = repo(tmp_path / "work" / "app")
    folder = claude_folder(home, checkout)
    (only,) = found(checkout)
    assert (only.folder, only.present, only.checkout) == (folder, True, checkout)
    assert (only.unclear, only.foreign, only.scope) == ("", False, "project")


def test_a_linked_worktree_resolves_to_the_main_checkout(
    home: Path, tmp_path: Path
) -> None:
    main = repo(tmp_path / "work" / "app", "claude")
    folder = claude_folder(home, main)
    tree = tmp_path / "trees" / "task-1"
    tree.mkdir(parents=True)
    (main / ".git" / "worktrees" / "task-1").mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {main}/.git/worktrees/task-1\n")
    # What the worktree's own policy file says is not what holds for the notes.
    (tree / ".harness.toml").write_text('[memory]\nproject_readers = ["any"]\n')
    (only,) = found(tree)
    assert only.folder == folder and only.rules.project_readers == ("claude",)


def test_a_container_resolves_to_its_own_folder_and_each_child_repository(
    home: Path, tmp_path: Path
) -> None:
    container = tmp_path / "work" / "product"
    backend, frontend = repo(container / "backend"), repo(container / "frontend")
    expected = [claude_folder(home, p) for p in (container, backend)]
    assert [s.folder for s in found(container) if s.present] == expected
    absent = [s for s in found(container) if not s.present]
    assert len(absent) == 1 and stores.folder_name(frontend) in str(absent[0].folder)


def test_each_repository_of_a_container_keeps_its_own_rules_unless_the_container_has_some(
    home: Path, tmp_path: Path
) -> None:
    container = tmp_path / "work" / "product"
    backend, frontend = repo(container / "backend"), repo(container / "frontend")
    for checkout in (container, backend, frontend):
        claude_folder(home, checkout)
    (backend / ".harness.toml").write_text(
        '[memory]\nproject_readers = ["claude"]\nold_after_days = 30\n'
    )

    def rules() -> list[tuple[tuple[str, ...], int]]:
        return [
            (s.rules.project_readers, s.rules.old_after_days) for s in found(container)
        ]

    unsaid = (policy.DEFAULT_PROJECT_READERS, 60)
    assert rules() == [unsaid, (("claude",), 30), unsaid]
    # One policy file at the container holds for all of it, as everywhere in the harness.
    (container / ".harness.toml").write_text("[memory]\nold_after_days = 90\n")
    assert rules() == [(policy.DEFAULT_PROJECT_READERS, 90)] * 3


type Setting = Callable[[Path, Path, pytest.MonkeyPatch], None]


def link_the_notes(folder: Path, _: Path, patch: pytest.MonkeyPatch) -> None:
    folder.rename(folder.with_name("elsewhere"))
    folder.symlink_to(folder.with_name("elsewhere"))


def link_the_project(folder: Path, _: Path, patch: pytest.MonkeyPatch) -> None:
    folder.parent.rename(folder.parent.with_name("team"))
    folder.parent.symlink_to(folder.parent.with_name("team"))


def not_a_folder(folder: Path, _: Path, patch: pytest.MonkeyPatch) -> None:
    folder.rename(folder.with_name("elsewhere"))
    folder.write_text("a file\n")


def move_by_setting(folder: Path, checkout: Path, patch: pytest.MonkeyPatch) -> None:
    (checkout / ".claude").mkdir()
    (checkout / ".claude" / "settings.local.json").write_text(
        json.dumps({"autoMemoryDirectory": str(folder.parent.parent / "-shop")})
    )


def name_by_session(_: Path, __: Path, patch: pytest.MonkeyPatch) -> None:
    patch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", "-shop")


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (link_the_notes, "link"),
        (link_the_project, "link"),
        (not_a_folder, "not_folder"),
        (move_by_setting, "moved"),
        (name_by_session, "renamed"),
    ],
)
def test_a_folder_nobody_can_place_is_given_to_nobody(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Setting,
    why: str,
) -> None:
    checkout = repo(tmp_path / "work" / "app", "any")
    folder = claude_folder(home, checkout)
    change(folder, checkout, monkeypatch)
    (only,) = found(checkout)
    assert only.unclear == why and why in stores.UNCLEAR and not only.present
    assert stores.readers(only) == ()
    assert not any(stores.may_read(only, name) for name in ("claude", "shell", "codex"))
    with pytest.raises(HarnessError) as caught:
        stores.usable(only)
    assert caught.value.code == "memory_store_unclear"


def test_a_folder_of_another_user_is_given_to_nobody(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = repo(tmp_path / "work" / "app")
    claude_folder(home, checkout)
    monkeypatch.setattr(os, "geteuid", lambda: 4_000_000)
    assert found(checkout)[0].unclear == "owner"


def test_claude_config_dir_is_followed_as_one_place(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Named directly or through a link, it is the same folder, with the same owner, rules and state."""
    checkout = repo(tmp_path / "work" / "app", "claude")
    other = tmp_path / "claude-config"
    folder = other / "projects" / stores.folder_name(checkout) / "memory"
    folder.mkdir(parents=True)
    (tmp_path / "door").symlink_to(other)
    seen: list[stores.Store] = []
    for named in (other, tmp_path / "door"):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(named))
        seen += found(checkout)
    assert [s.folder for s in seen] == [folder, folder]
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "claude-config")
    with pytest.raises(HarnessError) as caught:
        found(checkout)
    assert caught.value.code == "memory_claude_config_dir_relative"


@pytest.mark.parametrize(
    ("dashed", "nested", "together"),
    [
        (("claude",), ("any",), ("claude",)),
        (("any",), ("codex",), ("codex",)),
        (("claude", "codex"), ("codex", "shell"), ("codex",)),
        (("claude",), ("codex",), ()),
        ((), (), policy.DEFAULT_PROJECT_READERS),
        ((), ("claude",), ("claude",)),
    ],
)
def test_two_projects_with_one_folder_both_have_to_allow_a_reader(
    home: Path,
    tmp_path: Path,
    dashed: tuple[str, ...],
    nested: tuple[str, ...],
    together: tuple[str, ...],
) -> None:
    """``app-x`` and ``app/x`` give the same name, so Claude Code keeps their notes in one folder. Who asks from
    where, or in which order the two are found, makes no difference."""
    one, two = (
        repo(tmp_path / "work" / "app-x", *dashed),
        repo(tmp_path / "work" / "app" / "x", *nested),
    )
    folder = claude_folder(home, one)
    assert stores.folder_name(one) == stores.folder_name(two)
    for where in (one, two):
        (only,) = found(where)
        assert only.folder == folder and set(stores.readers(only)) == set(together)


def test_a_policy_that_cannot_be_read_closes_a_folder_for_whoever_shares_it(
    home: Path, tmp_path: Path
) -> None:
    one, two = repo(tmp_path / "work" / "app-x"), repo(tmp_path / "work" / "app" / "x")
    claude_folder(home, one)
    (two / ".harness.toml").write_text('[memory]\nreaders = "claude"\n')
    with pytest.raises(HarnessError) as caught:
        found(one)
    assert caught.value.code == "workspace_policy_invalid"
    # Which other project it is, or what stands in its table, is nobody's business here.
    assert caught.value.detail == {"repository": "another_project"}
    assert "readers" not in render(caught.value)
    with pytest.raises(HarnessError) as caught:
        found(two)
    assert caught.value.detail["repository"] == "x"
    assert caught.value.detail["key"] == "memory.readers"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list anything")
def test_who_cannot_be_ruled_out_as_an_owner_keeps_the_notes_closed(
    home: Path, tmp_path: Path
) -> None:
    """``app`` can be passed through but not listed. What is in it may have the same notes folder."""
    one = repo(tmp_path / "work" / "app-x", "any")
    repo(tmp_path / "work" / "app" / "x", "claude")
    folder = claude_folder(home, one)
    assert stores.readers(found(one)[0]) == ("claude",)
    (tmp_path / "work" / "app").chmod(0o111)
    try:
        (only,) = found(one)
        held = stores.holding(paths.resolve(), tmp_path, folder / "a.md")
        # A folder that is no part of the way is no reason.
        other = repo(tmp_path / "work" / "shop", "any")
        claude_folder(home, other)
        assert stores.readers(found(other)[0]) == ("any",)
    finally:
        (tmp_path / "work" / "app").chmod(0o700)
    assert only.unclear == "unknown" and not only.present
    assert not any(stores.may_read(only, name) for name in ("claude", "shell", "codex"))
    assert held is not None and held.unclear == "unknown"
    assert found(one)[0].unclear == ""


def test_a_file_among_the_notes_keeps_the_rules_of_its_project(
    home: Path, tmp_path: Path
) -> None:
    """Whoever names it, from wherever and by whatever name."""
    mine = repo(tmp_path / "work" / "app", "any")
    closed = repo(tmp_path / "away" / "shop", "claude")
    wide = repo(tmp_path / "away" / "my_site.v2", "codex", "claude")
    own, theirs, open_ = (claude_folder(home, p) for p in (mine, closed, wide))
    gone = claude_folder(home, tmp_path / "away" / "deleted")
    config = paths.resolve()

    def readers(file: Path) -> tuple[str, ...] | None:
        held = stores.holding(config, mine, file.resolve())
        return None if held is None else stores.readers(held)

    assert readers(own / "a.md") == ("any",)
    assert readers(theirs / "topic" / "a.md") == ("claude",)
    assert readers(open_ / "a.md") == ("claude",)  # another project's: never for Codex
    assert readers(gone / "a.md") == policy.KEEPERS
    (tmp_path / "door").symlink_to(theirs)
    assert readers(tmp_path / "door" / "a.md") == ("claude",)
    for outside in (mine / "draft.md", theirs.parent / "x.md", home / "a.md"):
        assert readers(outside) is None
    machine = stores.machine_store(config).folder
    assert not stores.kept_by_harness(config, own / "a.md")
    config.ensure_state_dir(machine)
    assert stores.kept_by_harness(config, machine / "a.md")


def test_a_linked_worktree_has_the_rules_of_its_main_checkout(
    home: Path, tmp_path: Path
) -> None:
    """For a file in the folder that is named after it, and where another project has the same folder name."""
    main = repo(tmp_path / "away" / "closed", "claude")
    tree = tmp_path / "work" / "app" / "x"
    tree.mkdir(parents=True)
    (main / ".git" / "worktrees" / "x").mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {main}/.git/worktrees/x\n")
    mine = repo(tmp_path / "work" / "app-x", "any")
    folder = claude_folder(home, tree)
    held = stores.holding(paths.resolve(), tmp_path, folder / "a.md")
    assert held is not None and stores.readers(held) == ("claude",)
    assert stores.readers(found(mine)[0]) == ("claude",)
    (main / ".harness.toml").write_text("[memory]\nproject_readers = []\n")
    held = stores.holding(paths.resolve(), tmp_path, folder / "a.md")
    assert held is not None and stores.readers(held) == ()


def _unreadable(tree: Path, main: Path) -> None:
    (tree / ".git").chmod(0)


def _empty(tree: Path, main: Path) -> None:
    (tree / ".git").write_text("")


def _something_else(tree: Path, main: Path) -> None:
    (tree / ".git").write_text("no such line\n")


def _link_to_nothing(tree: Path, main: Path) -> None:
    (tree / ".git").unlink()
    (tree / ".git").symlink_to(main / "nothing")


def _main_moved(tree: Path, main: Path) -> None:
    main.rename(main.with_name("elsewhere"))


def _main_with_an_empty_git(tree: Path, main: Path) -> None:
    _main_without_git(tree, main)
    (main / ".git").write_text("")


def _main_that_leads_nowhere(tree: Path, main: Path) -> None:
    _main_without_git(tree, main)
    (main / ".git").write_text("gitdir: /nonexistent/.git/worktrees/x\n")


def _main_without_git(tree: Path, main: Path) -> None:
    (main / ".git").rename(main / "git-is-gone")
    (main / ".harness.toml").unlink()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
@pytest.mark.parametrize(
    "broken",
    [
        _unreadable,
        _empty,
        _something_else,
        _link_to_nothing,
        _main_moved,
        _main_without_git,
        _main_with_an_empty_git,
        _main_that_leads_nowhere,
    ],
)
def test_a_linked_worktree_that_leads_nowhere_opens_nothing(
    home: Path, tmp_path: Path, broken: Callable[[Path, Path], None]
) -> None:
    """Its main checkout's rules hold for it. Where nobody finds that checkout, nobody knows the rules."""
    main = repo(tmp_path / "away" / "closed", "claude")
    tree = tmp_path / "work" / "app" / "x"
    tree.mkdir(parents=True)
    (main / ".git" / "worktrees" / "x").mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {main}/.git/worktrees/x\n")
    mine = repo(tmp_path / "work" / "app-x", "any")
    folder = claude_folder(home, tree)
    broken(tree, main)
    # A file in the folder named after it, a session that starts in it, and another project with the same folder name.
    held = stores.holding(paths.resolve(), tmp_path, folder / "a.md")
    for one in (held, *found(tree), *found(mine)):
        assert one is not None and one.unclear == "unknown"
        assert stores.readers(one) == () and not one.present
        # The worktree, or its main checkout where that is what leads nowhere.
        assert one.doubt in (tree, main)
        assert one.why.startswith(f"{one.doubt} cannot be read, or its .git does not")


def linked(tree: Path, main: Path) -> Path:
    """A linked worktree of ``main``, as Git makes one."""
    known = main / ".git" / "worktrees" / tree.parent.name
    known.mkdir(parents=True)
    tree.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {known}\n")
    return tree


@pytest.fixture
def closing() -> Iterator[Callable[[Path, int], None]]:
    """Take rights away for one test, and give them back so that its folders can be removed."""
    closed: list[Path] = []

    def close(path: Path, mode: int = 0) -> None:
        closed.append(path)
        path.chmod(mode)

    yield close
    for path in closed:
        path.chmod(0o700)


def said(home: Path, folder: Path, session: Path) -> set[tuple[str, ...]]:
    """Who gets the notes named after ``folder``, asked for as a file and by a session in ``session``."""
    name = home / ".claude" / "projects" / stores.folder_name(folder) / "memory"
    there = stores.holding(paths.resolve(), home, name / "a.md")
    assert there is not None
    return {stores.readers(one) for one in (there, *found(session))}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
@pytest.mark.parametrize("how", ["git", "link", "empty", "repository", "folder"])
def test_a_task_folder_that_cannot_be_read_whole_opens_nothing(
    home: Path, tmp_path: Path, how: str, closing: Callable[..., None]
) -> None:
    """A folder of linked worktrees has the rules of the folder that their main checkouts are in."""
    product, task = tmp_path / "work" / "product", tmp_path / "tasks" / "one"
    main, _ = repo(product / "backend"), repo(product / "frontend")
    (product / ".harness.toml").write_text('[memory]\nproject_readers = ["claude"]\n')
    tree = linked(task / "backend", main)
    claude_folder(home, task)
    assert said(home, task, task) == {("claude",)}
    if how == "git":
        (tree / ".git").chmod(0)
    elif how == "link":
        _link_to_nothing(tree, main)
    elif how == "empty":
        _empty(tree, main)
    else:
        closing(tree if how == "repository" else task, 0 if how != "folder" else 0o111)
    assert said(home, task, task) == {()}


def test_one_repository_that_leads_on_does_not_vouch_for_the_others(
    home: Path, tmp_path: Path
) -> None:
    """The folder that the good one leads to is certain by itself, and what is said about it is the more careful of the two."""
    product = repo(tmp_path / "work" / "product")
    main, task = repo(product / "backend"), tmp_path / "tasks" / "one"
    linked(task / "backend", main)
    claude_folder(home, product)
    (only, *_) = found(task)
    assert only.checkout == product and not only.unclear
    (task / "frontend").mkdir()
    (task / "frontend" / ".git").write_text("")
    (only, *_) = found(task)
    assert only.checkout == product and only.unclear == "unknown"
    # The same where the task folder has the name of the folder that it leads to, whichever of the two is found first.
    for at, name, other in (
        ("one", "app/product", "app-product"),
        ("two", "app-product", "app/product"),
    ):
        whole, task = tmp_path / at / name, tmp_path / at / other
        linked(task / "part", repo(whole / "part"))
        claude_folder(home, whole)
        assert not found(whole)[0].unclear
        (task / "more").mkdir()
        (task / "more" / ".git").write_text("")
        assert found(whole)[0].doubt == task / "more"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_rules_around_a_repository_do_not_end_where_something_cannot_be_read(
    home: Path, tmp_path: Path, closing: Callable[..., None]
) -> None:
    """A folder of repositories is known by them. If one cannot be looked into, nobody knows whether its table holds."""
    product, others = tmp_path / "work" / "product", tmp_path / "trees" / "one"
    backend, frontend = repo(product / "backend"), repo(product / "frontend")
    (product / ".harness.toml").write_text('[memory]\nproject_readers = ["claude"]\n')
    tree = linked(others / "x", backend)
    # What a repository says for itself does not count here, and neither does it for a folder inside.
    (backend / ".harness.toml").write_text('[memory]\nproject_readers = ["any"]\n')
    (backend / "src").mkdir()
    for one in (product, backend, backend / "src", tree):
        claude_folder(home, one)
    assert said(home, tree, backend) == said(home, backend, product) == {("claude",)}
    assert said(home, backend / "src", backend) == {("claude",)}
    closing(frontend)
    assert said(home, tree, backend) == said(home, backend, product) == {()}
    assert said(home, backend / "src", backend) == {()}
    assert {one.doubt for one in (*found(product), *found(backend))} == {frontend}
    frontend.chmod(0o700)
    # A third one that leads nowhere changes nothing for the other two. They still show what the folder is.
    (product / "third").mkdir()
    (product / "third" / ".git").write_text("")
    assert said(home, tree, backend) == {("claude",)}
    assert [one.unclear for one in found(product)] == ["unknown", "", "", "unknown"]
    (product / "third" / ".git").unlink()
    closing(product, 0o111)
    assert said(home, tree, backend) == {()}
    assert [one.doubt for one in found(backend)] == [product]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_a_closed_folder_of_another_user_is_no_checkout_of_this_one(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    closing: Callable[..., None],
) -> None:
    """Such as the files of a database beside the repositories."""
    product = tmp_path / "work" / "product"
    repo(product / "backend")
    (product / "data").mkdir()
    claude_folder(home, product)
    closing(product / "data")
    assert found(product)[0].unclear == "unknown"

    def is_own(entry: os.DirEntry[str]) -> bool:
        return entry.name != "data"

    monkeypatch.setattr(workspace_policy, "is_own", is_own)
    assert not found(product)[0].unclear


def test_a_folder_inside_a_worktree_has_the_rules_of_its_main_checkout(
    home: Path, tmp_path: Path
) -> None:
    main = repo(tmp_path / "away" / "closed", "claude")
    tree = linked(tmp_path / "trees" / "one" / "x", main)
    (tree / "src").mkdir()
    claude_folder(home, tree / "src")
    assert said(home, tree / "src", tree) == {("claude",)}
    _empty(tree, main)
    assert said(home, tree / "src", tree) == {()}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_a_folder_inside_a_worktree_has_the_rules_around_its_main_checkout(
    home: Path, tmp_path: Path, closing: Callable[..., None]
) -> None:
    """Not those around the worktree. That is so for whoever names it, and for a project with the same folder name."""
    product, trees = tmp_path / "work" / "product", tmp_path / "trees" / "one"
    backend, frontend = repo(product / "backend", "any"), repo(product / "frontend")
    (product / ".harness.toml").write_text('[memory]\nproject_readers = ["claude"]\n')
    tree, same = linked(trees / "x", backend), repo(trees / "x-src", "any")
    (tree / "src").mkdir()
    claude_folder(home, tree / "src")
    for session in (tree / "src", same):
        assert said(home, tree / "src", session) == {("claude",)}
    closing(frontend)
    for session in (tree / "src", same):
        assert said(home, tree / "src", session) == {()}


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
@pytest.mark.parametrize("how", ["closed", "empty"])
def test_a_plain_folder_in_a_task_folder_has_the_rules_that_its_worktrees_lead_to(
    home: Path, tmp_path: Path, how: str, closing: Callable[..., None]
) -> None:
    product, task = tmp_path / "work" / "product", tmp_path / "tasks" / "one"
    (product / "docs").mkdir(parents=True)
    (product / ".harness.toml").write_text('[memory]\nproject_readers = ["claude"]\n')
    main = repo(product / "backend")
    tree = linked(task / "backend", main)
    (task / "docs").mkdir()
    claude_folder(home, task / "docs")
    assert said(home, task / "docs", task / "docs") == {("claude",)}
    if how == "empty":
        _empty(tree, main)
    else:
        closing(tree)
    assert said(home, task / "docs", task / "docs") == {()}
    assert found(task / "docs")[0].doubt == tree


def test_a_repository_that_is_removed_meanwhile_is_no_doubt(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command lists a folder once, so what it knows of it can be older than what it finds there."""
    product = tmp_path / "work" / "product"
    repo(product / "backend")
    gone = repo(product / "gone") / ".git"
    (product / "docs").mkdir()
    real = radar.repo_owner

    def removed(one: Path) -> Path | None:
        if one == gone.parent and gone.is_dir():
            gone.rmdir()
        return real(one)

    monkeypatch.setattr(radar, "repo_owner", removed)
    for asked in (product, product / "docs"):
        gone.mkdir(exist_ok=True)
        assert not found(asked)[0].unclear and not gone.is_dir()


def test_of_another_project_only_the_path_is_said_that_the_name_gives_away(
    home: Path, tmp_path: Path
) -> None:
    mine = repo(tmp_path / "work" / "app-x", "any")
    other, main = tmp_path / "work" / "app" / "x", repo(tmp_path / "away" / "zephyr")
    folder = claude_folder(home, mine)
    inner = other / "client-zephyr"
    inner.mkdir(parents=True)
    (inner / ".git").write_text("")
    held = stores.holding(paths.resolve(), home, folder / "a.md")
    for one in (held, *found(mine)):
        assert one is not None and one.unclear == "another" and one.doubt == other
        assert "zephyr" not in one.why and str(other) in one.why
        assert stores.readers(one) == ()
    # Whoever works there is told the whole path.
    (own,) = [one for one in found(other) if one.checkout == other]
    assert own.doubt == inner and str(inner) in own.why
    # A linked worktree: where its main checkout is, its name does not say.
    (inner / ".git").unlink()
    inner.rmdir()
    other.rmdir()
    linked(other, main)
    (tmp_path / "away" / ".harness.toml").write_text("[memory]\n")
    (tmp_path / "away" / "vesper").mkdir()
    (tmp_path / "away" / "vesper" / ".git").write_text("")
    assert not found(mine)[0].present and "away" not in found(mine)[0].why


def test_a_submodule_is_a_checkout_of_its_own(home: Path, tmp_path: Path) -> None:
    outer = repo(tmp_path / "work" / "app")
    (outer / ".git" / "modules" / "part").mkdir(parents=True)
    part = outer / "part"
    part.mkdir()
    (part / ".git").write_text("gitdir: ../.git/modules/part\n")
    claude_folder(home, part)
    (only,) = found(part)
    assert only.checkout == part and only.present and not only.unclear


def test_notes_in_the_folder_of_a_linked_worktree_are_named(
    home: Path, tmp_path: Path
) -> None:
    checkout = repo(tmp_path / "work" / "app")
    claude_folder(home, checkout)
    for number in range(3):
        tree = tmp_path / "trees" / f"t{number}"
        known = checkout / ".git" / "worktrees" / f"t{number}"
        known.mkdir(parents=True)
        (known / "gitdir").write_text(f"{tree}/.git\n")
    folder = claude_folder(home, tmp_path / "trees" / "t1")
    claude_folder(home, tmp_path / "trees" / "nobodys")
    (own,) = found(checkout)
    assert stores.beside(own) == [folder]
    assert stores.beside(stores.machine_store(paths.resolve())) == []


def test_the_way_back_from_a_name_looks_at_no_more_folders_than_the_path_has(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many projects or notes there are. Nothing that is no part of the way is listed."""
    checkout = repo(tmp_path / "work" / "app")
    folder = claude_folder(home, checkout)
    for n in range(50):
        (folder / f"note-{n}.md").write_text("text\n")
        (tmp_path / "work" / f"other{n}" / "deep").mkdir(parents=True)
    listed: list[Path] = []
    real = os.scandir

    def scandir(where: Path) -> object:
        listed.append(Path(where))
        return real(where)

    monkeypatch.setattr(os, "scandir", scandir)
    found(checkout)
    assert set(listed) == {checkout, *checkout.parents}


def test_a_new_note_goes_to_the_store_of_the_checkout_the_caller_stands_in(
    home: Path, tmp_path: Path
) -> None:
    container = tmp_path / "work" / "product"
    backend, frontend = repo(container / "backend"), repo(container / "frontend")
    own, back = claude_folder(home, container), claude_folder(home, backend)
    (backend / "src" / "deep").mkdir(parents=True)
    here = found(container)
    assert [s.checkout for s in here] == [container, backend, frontend]

    def target(cwd: Path) -> Path | None:
        chosen = stores.writing_store(here, cwd)
        return chosen.folder if chosen.present else None

    assert target(backend / "src" / "deep") == back
    assert target(container) == own
    # Claude has never opened it: there is no folder to write in.
    assert target(frontend) is None


@pytest.mark.parametrize(
    ("env", "provider"),
    [
        ({"CLAUDE_CODE_SESSION_ID": "s"}, "claude"),
        ({"T3CODE_THREAD_ID": "t", "CLAUDE_CODE_SESSION_ID": "s"}, "claude"),
        ({"CODEX_THREAD_ID": "c"}, "codex"),
        ({"T3CODE_THREAD_ID": "t", "CODEX_THREAD_ID": "c"}, "codex"),
        ({"ANTIGRAVITY_CONVERSATION_ID": "a"}, "antigravity"),
        ({"T3CODE_THREAD_ID": "t"}, "t3"),
        ({}, "shell"),
        # Signs that name no session: whoever has one is no person at a terminal.
        ({"CLAUDECODE": "1"}, "claude"),
        ({"ANTIGRAVITY_HARNESS_PATH": "/opt/a"}, "antigravity"),
        ({"AI_AGENT": "some-other-tool_1"}, "agent"),
        # An agent that a Claude session started is not Claude.
        ({"CLAUDE_CODE_SESSION_ID": "c", "CODEX_THREAD_ID": "t"}, "codex"),
        (
            {"CLAUDE_CODE_SESSION_ID": "c", "ANTIGRAVITY_HARNESS_PATH": "/opt/a"},
            "antigravity",
        ),
        ({"CLAUDECODE": "1", "ANTIGRAVITY_HARNESS_PATH": "/opt/a"}, "antigravity"),
        ({"CLAUDE_CODE_SESSION_ID": "c", "AI_AGENT": "some-other-tool_1"}, "agent"),
        ({"CODEX_THREAD_ID": "t", "ANTIGRAVITY_HARNESS_PATH": "/opt/a"}, "agent"),
        # The sign of a child is one of an agent, with or without a session beside it.
        ({"CODEX_SUBAGENT_ID": "s"}, "codex"),
        ({"CLAUDE_CODE_SESSION_ID": "c", "CODEX_SUBAGENT_ID": "s"}, "codex"),
        ({"CLAUDE_CODE_AGENT_ID": "a"}, "claude"),
        ({"ANTIGRAVITY_ROOT_CONVERSATION_ID": "r"}, "antigravity"),
        ({"CLAUDE_CODE_SESSION_ID": "c", "AI_AGENT": "claude-code_2_agent"}, "claude"),
        # Where a program keeps its files is a setting that people have too.
        ({"CODEX_HOME": "/c", "CLAUDE_CONFIG_DIR": "/d", "T3CODE_HOME": "/t"}, "shell"),
    ],
)
def test_only_listed_providers_read_project_notes(
    env: dict[str, str], provider: str
) -> None:
    assert stores.caller(env) == provider

    def store(*readers: str, scope: str = "project", foreign: bool = False):
        rules = policy.MemoryPolicy(project_readers=readers)
        return stores.Store(scope, Path("/notes"), True, rules=rules, foreign=foreign)

    assert stores.may_read(store("claude"), provider) is (provider == "claude")
    assert stores.may_read(store("any"), provider)
    assert stores.may_read(store("claude", "codex", "shell"), provider) is (
        provider in ("claude", "codex", "shell")
    )
    # Another project's notes are for the keepers, and only as far as that project's own table allows them.
    assert stores.may_read(store("any", foreign=True), provider) is (
        provider in ("claude", "shell")
    )
    assert stores.may_read(store("claude", "codex", foreign=True), provider) is (
        provider == "claude"
    )
    assert stores.may_read(store("claude", scope="machine"), provider)
