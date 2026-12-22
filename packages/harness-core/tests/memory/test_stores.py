"""Whose a folder of notes is, and who may read it. Folder names and notes are synthetic."""

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.errors import HarnessError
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


def everything(workspace: Path) -> dict[Path, stores.Store]:
    own = found(workspace)
    return {s.folder: s for s in stores.all_project_stores(paths.resolve(), own=own)}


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
    assert len(only.id) == 20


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
        '[memory]\nproject_readers = ["claude"]\nretire_after_days = 30\n'
    )

    def rules() -> list[tuple[tuple[str, ...], int]]:
        return [
            (s.rules.project_readers, s.rules.retire_after_days)
            for s in found(container)
        ]

    unsaid = (policy.DEFAULT_PROJECT_READERS, 60)
    assert rules() == [unsaid, (("claude",), 30), unsaid]
    # One policy file at the container holds for all of it, as everywhere in the harness.
    (container / ".harness.toml").write_text("[memory]\nretire_after_days = 90\n")
    assert rules() == [(policy.DEFAULT_PROJECT_READERS, 90)] * 3


def test_another_projects_folder_keeps_that_projects_rules(
    home: Path, tmp_path: Path
) -> None:
    """Found from the folder's name alone, whatever the project that asks allows."""
    mine = repo(tmp_path / "work" / "app", "any")
    closed, wide, silent = (
        repo(tmp_path / "away" / "shop", "claude"),
        repo(tmp_path / "away" / "my_site.v2", "codex", "claude"),
        repo(tmp_path / "away" / "blog"),
    )
    folders = [claude_folder(home, p) for p in (mine, closed, wide, silent)]
    gone = claude_folder(home, tmp_path / "away" / "deleted")
    known = everything(mine)
    assert set(known) == {*folders, gone}
    assert [known[f].foreign for f in folders] == [False, True, True, True]
    assert [stores.readers(known[f]) for f in folders] == [
        ("any",),
        ("claude",),
        ("claude",),  # another project's notes are never for Codex
        policy.KEEPERS,
    ]
    assert stores.readers(known[gone]) == policy.KEEPERS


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
        # From another project it is that checkout's folder too, not one that anybody may read.
        elsewhere = repo(tmp_path / f"from-{named.name}", "any")
        assert stores.readers(everything(elsewhere)[folder]) == ("claude",)
    assert [s.folder for s in seen] == [folder, folder] and seen[0].id == seen[1].id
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
    third = repo(tmp_path / "away", "any")
    for where in (one, two):
        (only,) = found(where)
        assert only.folder == folder and set(stores.readers(only)) == set(together)
    seen = everything(third)[folder]
    kept = (
        policy.KEEPERS
        if "any" in together
        else [r for r in policy.KEEPERS if r in together]
    )
    assert set(stores.readers(seen)) == set(kept)


def test_a_policy_that_cannot_be_read_closes_a_folder_for_whoever_shares_it(
    home: Path, tmp_path: Path
) -> None:
    one, two = repo(tmp_path / "work" / "app-x"), repo(tmp_path / "work" / "app" / "x")
    claude_folder(home, one)
    (two / ".harness.toml").write_text('[memory]\nreaders = "claude"\n')
    with pytest.raises(HarnessError) as caught:
        found(one)
    assert caught.value.code == "workspace_policy_invalid"
    assert caught.value.detail["repository"] == "x"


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


def test_machine_store_and_state_folders_are_under_the_harness_state(
    home: Path,
) -> None:
    config = paths.resolve()
    machine = stores.machine_store(config)
    assert machine.scope == "machine" and not machine.present
    assert machine.folder == config.memory_dir / "machine" / "notes"
    state = stores.state_dir(config, machine)
    assert state == config.memory_dir / "stores" / machine.id and state.is_dir()
    assert (state.stat().st_mode & 0o777) == 0o700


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
