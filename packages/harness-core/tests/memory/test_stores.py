"""Which folders are a workspace's notes, and who may read them. Folder names and notes are synthetic."""

import json
import os
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.errors import HarnessError
from harness_core.memory import policy, stores

DEFAULT = policy.MemoryPolicy()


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


def repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    return path


def claude_folder(home: Path, checkout: Path) -> Path:
    folder = home / ".claude" / "projects" / stores.folder_name(checkout) / "memory"
    folder.mkdir(parents=True)
    return folder


def test_folder_name_replaces_everything_but_letters_and_digits(tmp_path: Path) -> None:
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
    found, warnings = stores.project_stores(paths.resolve(), checkout, DEFAULT)
    assert not warnings and len(found) == 1
    only = found[0]
    assert (only.real, only.source, only.present, only.linked) == (
        folder,
        "derived",
        True,
        False,
    )
    assert only.scope == "project" and len(only.id) == 20


def test_a_linked_worktree_resolves_to_the_main_checkout(
    home: Path, tmp_path: Path
) -> None:
    main = repo(tmp_path / "work" / "app")
    folder = claude_folder(home, main)
    tree = tmp_path / "trees" / "task-1"
    tree.mkdir(parents=True)
    (main / ".git" / "worktrees" / "task-1").mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {main}/.git/worktrees/task-1\n")
    found, _ = stores.project_stores(paths.resolve(), tree, DEFAULT)
    assert [s.real for s in found] == [folder]


def test_a_container_resolves_to_its_own_folder_and_each_child_repository(
    home: Path, tmp_path: Path
) -> None:
    container = tmp_path / "work" / "product"
    backend, frontend = repo(container / "backend"), repo(container / "frontend")
    expected = [claude_folder(home, p) for p in (container, backend)]
    found, _ = stores.project_stores(paths.resolve(), container, DEFAULT)
    assert [s.real for s in found if s.present] == expected
    absent = [s for s in found if not s.present]
    assert len(absent) == 1 and stores.folder_name(frontend) in str(absent[0].folder)


def test_a_new_note_goes_to_the_store_of_the_checkout_the_caller_stands_in(
    home: Path, tmp_path: Path
) -> None:
    container = tmp_path / "work" / "product"
    backend, frontend = repo(container / "backend"), repo(container / "frontend")
    own, back = claude_folder(home, container), claude_folder(home, backend)
    (backend / "src" / "deep").mkdir(parents=True)
    found, _ = stores.project_stores(paths.resolve(), container, DEFAULT)
    assert [s.checkout for s in found] == [container, backend, frontend]

    def target(cwd: Path) -> Path | None:
        chosen = stores.writing_store(found, cwd)
        return chosen.real if chosen.present else None

    assert target(backend / "src" / "deep") == back
    assert target(container) == own
    assert (
        target(frontend) is None
    )  # Claude has never opened it: there is no folder to write in


def test_a_relocated_folder_is_honoured_from_claude_settings(
    home: Path, tmp_path: Path
) -> None:
    checkout = repo(tmp_path / "work" / "app")
    claude_folder(home, checkout)
    shared = home / "shared-notes" / "app"
    shared.mkdir(parents=True)
    (checkout / ".claude").mkdir()
    (checkout / ".claude" / "settings.local.json").write_text(
        json.dumps({"autoMemoryDirectory": "~/shared-notes/app"})
    )
    found, warnings = stores.project_stores(paths.resolve(), checkout, DEFAULT)
    assert not warnings
    assert [(s.real, s.source) for s in found] == [(shared, "claude_settings")]
    # An unreadable settings file is reported, never silently skipped, and the derived folder is used.
    (checkout / ".claude" / "settings.local.json").write_text("{not json")
    found, warnings = stores.project_stores(paths.resolve(), checkout, DEFAULT)
    assert warnings == ["claude_settings_unreadable"]
    assert found[0].source == "derived"


def test_policy_and_an_explicit_folder_come_first(home: Path, tmp_path: Path) -> None:
    checkout = repo(tmp_path / "work" / "app")
    claude_folder(home, checkout)
    chosen = home / "elsewhere"
    chosen.mkdir()
    by_policy = policy.MemoryPolicy(dir="~/elsewhere")
    found, _ = stores.project_stores(paths.resolve(), checkout, by_policy)
    assert [(s.real, s.source) for s in found] == [(chosen, "policy")]
    flagged = tmp_path / "flagged"
    flagged.mkdir()
    found, _ = stores.project_stores(
        paths.resolve(), checkout, by_policy, explicit=flagged
    )
    assert [(s.real, s.source) for s in found] == [(flagged, "flag")]


def test_a_linked_memory_folder_is_one_store_under_its_real_path(
    home: Path, tmp_path: Path
) -> None:
    first, second = repo(tmp_path / "a"), repo(tmp_path / "b")
    real = home / "real-notes"
    real.mkdir()
    for checkout in (first, second):
        project = home / ".claude" / "projects" / stores.folder_name(checkout)
        project.mkdir(parents=True)
        (project / "memory").symlink_to(real)
    one, _ = stores.project_stores(paths.resolve(), first, DEFAULT)
    two, _ = stores.project_stores(paths.resolve(), second, DEFAULT)
    assert one[0].linked and one[0].present
    assert one[0].real == two[0].real == real and one[0].id == two[0].id


def test_claude_config_dir_and_project_name_overrides(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = repo(tmp_path / "work" / "app")
    other = tmp_path / "claude-config"
    folder = other / "projects" / "team-notes" / "memory"
    folder.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    monkeypatch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", "team-notes")
    found, _ = stores.project_stores(paths.resolve(), checkout, DEFAULT)
    assert [s.real for s in found] == [folder]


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
    ],
)
def test_only_listed_providers_read_project_notes(
    env: dict[str, str], provider: str
) -> None:
    assert stores.caller(env) == provider
    narrow = policy.MemoryPolicy(project_readers=policy.CLAUDE_ONLY)
    assert stores.may_read(narrow, provider) is (provider == "claude")
    assert stores.may_read(
        policy.MemoryPolicy(project_readers=policy.EVERYONE), provider
    )
    wider = policy.MemoryPolicy(project_readers=("claude", "codex", "shell"))
    assert stores.may_read(wider, provider) is (
        provider in ("claude", "codex", "shell")
    )
