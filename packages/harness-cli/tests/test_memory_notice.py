"""`brief`, a handoff and `doctor` speak of notes wherever there are some. Every note is synthetic."""

import os
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import context_pack, gc, paths, radar
from harness_core.memory import folders, notes, notice, stores

DAY = 86_400
T0 = 1_700_000_000
SET = '[memory]\nproject_readers = ["any"]\n'
KEEPERS = '[memory]\nproject_readers = ["claude", "shell"]\n'

type Repo = Callable[[str], tuple[Path, Path]]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """A repository in a home of its own, with a folder of notes: one list, and one status note that is old."""
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    for key in list(os.environ):
        if key.startswith(
            ("XDG_", "CODEX_", "CLAUDE", "T3CODE_", "ANTIGRAVITY_", "GIT_", "AI_AGENT")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-1")
    # `harness gc` looks at the machine's shared memory too, where other programs come and go.
    shared = tmp_path / "shared-memory"
    shared.mkdir()
    monkeypatch.setattr(gc, "run_gc", partial(gc.run_gc, shm_root=shared))

    def made(where: str) -> tuple[Path, Path]:
        checkout = tmp_path / where
        checkout.mkdir(parents=True)
        for argv in (
            ("init", "-q", "-b", "main"),
            ("config", "user.email", "writer@example.org"),
            ("config", "user.name", "Writer"),
            ("commit", "-q", "--allow-empty", "-m", "start"),
        ):
            subprocess.run(["git", "-C", str(checkout), *argv], check=True)
        name = stores.folder_name(checkout)
        folder = home / ".claude" / "projects" / name / "memory"
        folder.mkdir(parents=True)
        for note, days in (("where-it-stands", 0), ("where-it-stood", 100)):
            path = folder / f"{note}.md"
            path.write_text(
                f"---\nname: {note}\ndescription: Text of {note}\nmetadata:\n  type: project\n---\nBody\n"
            )
            os.utime(path, (T0 - days * DAY, T0 - days * DAY))
        monkeypatch.chdir(checkout)
        return checkout, folder

    return made


def agree(checkout: Path, table: str) -> None:
    """The policy file as a team has it: committed, so that the checkout is clean."""
    (checkout / ".harness.toml").write_text(table)
    for argv in (("add", ".harness.toml"), ("commit", "-q", "-m", "policy")):
        subprocess.run(["git", "-C", str(checkout), *argv], check=True)


def said(checkout: Path, provider: str = "claude") -> dict[str, str]:
    """What each command says about this workspace, as a whole."""
    config = paths.resolve()
    brief, _ = radar.build_brief(config, checkout, shm_root=checkout)
    actor = radar.Actor("thread-1", provider, True)
    packs = [
        context_pack.build_work_handoff(config, checkout, actor),
        context_pack.build_work_handoff(
            config,
            checkout,
            actor,
            mode="lead",
            draft=True,
            notes=dict.fromkeys(
                ("decisions", "in_flight", "unverified", "next_action"), "None."
            ),
        ),
    ]
    assert all(pack["ok"] for pack in packs), packs
    checks = [
        check
        for check in onboarding.workspace_checks(checkout, config)
        if check.code == "workspace.notes"
    ]
    return {
        "brief": brief,
        "work handoff": packs[0]["markdown"],
        "lead handoff": packs[1]["markdown"],
        "doctor": "\n".join(f"{c.state} {c.message} {c.next}" for c in checks),
    }


def swept(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    capsys.readouterr()
    code = harness_cli.main(["gc", *argv])
    return code, capsys.readouterr().out


def at_the_start(checkout: Path) -> list[str]:
    text, _ = radar.build_brief(
        paths.resolve(), checkout, quiet_if_clean=True, shm_root=checkout
    )
    return text.splitlines()


SAID = notice.HINT.format(count="2")


def test_a_session_hears_at_its_start_how_many_notes_there_are_and_how_to_ask(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without any setting, in one line, and no note is opened for it."""
    checkout, folder = repo("work/app")

    def closed(*_: object, **__: object) -> None:
        raise AssertionError("a note was opened")

    with monkeypatch.context() as patched:
        patched.setattr(folders, "read", closed)
        assert at_the_start(checkout)[1:] == [SAID]
    assert "harness memory find" in SAID and "related words" in SAID
    now = said(checkout)
    assert SAID in now["brief"].splitlines()
    assert now["work handoff"].endswith(f"- {SAID}")
    assert now["lead handoff"].endswith(f"## Project notes\n\n{SAID}\n")
    (folder / "MEMORY.md").write_text("- by hand\n")
    for file in folder.glob("where*.md"):
        file.unlink()
    assert at_the_start(checkout) == []
    # Machine-wide notes are for this project too.
    machine = paths.resolve().memory_dir / "machine" / "notes"
    machine.mkdir(parents=True)
    (machine / "tip.md").write_text("A tip\n")
    assert at_the_start(checkout)[1:] == [notice.HINT.format(count="1")]


def test_where_there_are_no_notes_nothing_is_said_or_made(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout, folder = repo("work/app")
    with_notes = swept(capsys)
    for file in folder.iterdir():
        file.unlink()
    folder.rmdir()
    for table in ("", SET):
        (checkout / ".harness.toml").write_text(table)
        texts = said(checkout)
        assert not any("harness memory" in text for text in texts.values())
        assert not texts["doctor"] and not folder.exists()
    (checkout / ".harness.toml").unlink()
    assert not paths.resolve().memory_dir.exists()
    # `gc` has nothing to say about notes, with or without them.
    assert swept(capsys) == with_notes and "otes" not in with_notes[1]


def test_who_does_not_get_the_notes_hears_nothing_from_them(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, folder = repo("work/app")
    agree(checkout, KEEPERS)
    config = paths.resolve()
    assert notice.hint(config, checkout) == SAID
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert notice.hint(config, checkout) == SAID  # a person at a terminal
    assert "ok Notes: 2 in 1 folder." in said(checkout)["doctor"]
    monkeypatch.setenv("ANTIGRAVITY_HARNESS_PATH", "/opt/another-agent")
    texts = said(checkout)
    assert not any("harness memory" in text for text in texts.values())
    assert not texts["doctor"] and str(folder) not in "".join(texts.values())


def test_the_repositories_of_a_folder_are_counted_together(
    repo: Repo, tmp_path: Path
) -> None:
    app, _ = repo("work/app")
    repo("work/shop")
    config = paths.resolve()
    assert notice.hint(config, tmp_path / "work") == notice.HINT.format(count="4")
    assert notice.hint(config, app) == SAID
    health = notice.health(config, tmp_path / "work", "claude")
    assert health == notice.Health(True, "Notes: 4 in 2 folders.")


def test_a_table_that_is_not_valid_in_one_repository_stops_nothing(
    repo: Repo, tmp_path: Path
) -> None:
    app, _ = repo("work/app")
    repo("work/shop")
    (app / ".harness.toml").write_text('[memory]\nold_after_days = "many"\n')
    for text in said(tmp_path / "work").values():
        assert "key=memory.old_after_days" in text


def test_doctor_warns_before_an_index_kept_by_hand_is_cut_off(repo: Repo) -> None:
    checkout, folder = repo("work/app")
    path = folder / notes.INDEX_NAME
    path.write_text("- a line\n" * 119)
    config = paths.resolve()
    assert notice.health(config, checkout, "claude") == notice.Health(
        True, "Notes: 2 in 1 folder."
    )
    path.write_text("- a line\n" * 120)
    health = notice.health(config, checkout, "claude")
    assert health is not None and not health.good
    assert f"at 80% of what a session loads: {path}." in health.message
    assert "harness memory add" in health.next


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open anything")
def test_doctor_says_what_nobody_can_read_or_place(repo: Repo, tmp_path: Path) -> None:
    checkout, folder = repo("work/app")
    config = paths.resolve()
    (folder / "topic").mkdir(mode=0)
    health = notice.health(config, checkout, "claude")
    (folder / "topic").rmdir()
    assert health is not None and not health.good
    assert f"1 folder(s) in {folder} cannot be opened." in health.message
    folder.rename(tmp_path / "elsewhere")
    folder.symlink_to(tmp_path / "elsewhere")
    health = notice.health(config, checkout, "codex")
    assert health is not None and not health.good
    assert f"Nobody gets the notes in {folder}: the folder, or one above" in (
        health.message
    )
    assert notice.hint(config, checkout) == ""
