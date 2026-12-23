"""`brief`, a handoff, `gc` and `doctor` speak of notes only where a workspace has set them up. Every note is synthetic."""

import json
import os
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

import harness_cli
from harness_cli import onboarding
from harness_core import context_pack, gc, paths, radar
from harness_core.memory import index, notes, notice, record, retire, stores

DAY = 86_400
T0 = 1_700_000_000
SET = '[memory]\nproject_readers = ["any"]\nretire_after_days = 60\n'
KEPT = '[memory]\nproject_readers = ["claude", "shell"]\nretire_after_days = 60\n'
SAID = f"{notice.HINT} Project notes are for Claude sessions and a person at a terminal only."
READ_BY_CLAUDE = '[memory]\nproject_readers = ["claude"]\n'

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


@pytest.mark.parametrize(
    "policy", ["", "[handoff]\nage_minutes = 90\n", "[ui]\nx = 1\n", "not toml"]
)
def test_nothing_is_said_or_made_where_no_table_is_set(
    repo: Repo,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
) -> None:
    checkout, folder = repo("work/app")
    if policy:
        agree(
            checkout, policy
        )  # `harness gc` gives the age of an uncommitted file in seconds
    before = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
    config = paths.resolve()
    assert (
        notice.hint(checkout) == "" and notice.advice(config, checkout, "claude") == []
    )
    assert notice.health(config, checkout, "claude") is None
    assert "Notes" not in radar.build_brief(config, checkout, shm_root=checkout)[0]
    if policy in ("", "[handoff]\nage_minutes = 90\n"):
        assert not any("harness memory" in text for text in said(checkout).values())
    with_it = [swept(capsys), swept(capsys, "--json")]
    assert "otes" not in with_it[0][1] and '"notes"' not in with_it[1][1]
    # The same as a build without it prints.
    monkeypatch.setattr(notice, "advice", lambda *_, **__: [])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    assert swept(capsys) == with_it[0]
    assert not config.memory_dir.exists()
    assert {p.name: p.stat().st_mtime_ns for p in folder.iterdir()} == before


def test_a_session_hears_at_its_start_how_to_ask_only_where_the_table_is_set(
    repo: Repo,
) -> None:
    checkout, _ = repo("work/app")

    def at_the_start() -> list[str]:
        text, _ = radar.build_brief(
            paths.resolve(), checkout, quiet_if_clean=True, shm_root=checkout
        )
        return text.splitlines()

    assert at_the_start() == []
    agree(checkout, SET)
    # Where everybody may read there is nothing to say about it.
    assert at_the_start()[1:] == [notice.HINT]
    agree(checkout, KEPT)
    assert at_the_start()[1:] == [SAID]


def test_where_the_table_is_set_each_says_its_one_thing(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout, folder = repo("work/app")
    plain = said(checkout)
    code, was = swept(capsys)
    agree(checkout, SET)
    now = said(checkout)
    assert notice.HINT in now["brief"].splitlines()
    assert len(now["brief"].splitlines()) == len(plain["brief"].splitlines()) + 1
    assert now["work handoff"].endswith(f"- {notice.HINT}")
    assert now["lead handoff"].endswith(f"## Project notes\n\n{notice.HINT}\n")
    assert now["doctor"].startswith("ok Notes: 2 in 1 folder.") and not plain["doctor"]
    again, out = swept(capsys)
    added = [line for line in out.splitlines() if line not in was.splitlines()]
    assert again == code and added == [
        "  Notes: 1 could be retired. They stay where they are. `harness memory retire` shows them: "
        f"{folder}"
    ]
    # Under --fix it stays advice.
    assert "1 could be retired" in swept(capsys, "--fix")[1]
    assert len(list(folder.iterdir())) == 2
    assert json.loads(swept(capsys, "--json")[1])["notes"] == added


def test_doctor_says_when_the_list_of_retired_notes_is_not_whole(repo: Repo) -> None:
    checkout, folder = repo("work/app")
    (checkout / ".harness.toml").write_text(SET)
    config = paths.resolve()
    (store,) = stores.project_stores(config, checkout)
    with record.writing(config, store) as writer:
        retire.apply(writer, "run-1", [retire.one(store, "where-it-stood")])
    # What is retired is not to be retired, and is still a note.
    assert notice.tidy(config, checkout, "claude") == []
    health = notice.health(config, checkout, "claude")
    assert health == notice.Health(True, "Notes: 2 in 1 folder.")
    first = config.config / "memory" / f"{store.id}.json"
    second = config.memory_dir / "stores" / store.id / "retired.json"
    first.unlink()
    health = notice.health(config, checkout, "claude")
    assert health is not None and not health.good
    assert "One of the two lists of retired notes is gone" in health.message
    second.unlink()
    health = notice.health(config, checkout, "claude")
    assert health is not None and not health.good
    assert "Which notes were retired is not known any more" in health.message
    assert "retire --start-anew" in health.next and str(folder) in health.message


def test_who_does_not_get_the_notes_hears_nothing_from_them(repo: Repo) -> None:
    checkout, folder = repo("work/app")
    (checkout / ".harness.toml").write_text(READ_BY_CLAUDE)
    config = paths.resolve()
    assert notice.advice(config, checkout, "codex") == []
    health = notice.health(config, checkout, "codex")
    assert (
        health is not None
        and str(folder) not in health.message
        and "2" not in health.message
    )
    assert (
        notice.hint(checkout)
        == f"{notice.HINT} Project notes are for Claude sessions only."
    )


def test_gc_and_doctor_know_an_agent_that_names_no_session(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, folder = repo("work/app")
    agree(checkout, KEPT)
    assert "1 could be retired" in swept(capsys)[1]
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert "1 could be retired" in swept(capsys)[1]  # a person at a terminal
    monkeypatch.setenv("ANTIGRAVITY_HARNESS_PATH", "/opt/another-agent")
    assert "otes" not in swept(capsys)[1]
    doctor = said(checkout)["doctor"]
    assert "no folder of project notes for this caller" in doctor
    assert str(folder) not in doctor


def test_a_workspace_with_a_table_and_no_notes_yet_is_in_order(repo: Repo) -> None:
    checkout, folder = repo("work/app")
    (checkout / ".harness.toml").write_text(SET)
    for file in folder.iterdir():
        file.unlink()
    folder.rmdir()
    config = paths.resolve()
    health = notice.health(config, checkout, "claude")
    assert health == notice.Health(
        True, "Notes: no folder of project notes for this caller."
    )
    assert notice.advice(config, checkout, "claude") == []
    assert not folder.exists()


def test_a_repository_in_a_container_speaks_for_itself(
    repo: Repo, tmp_path: Path
) -> None:
    app, folder = repo("work/app")
    repo("work/shop")
    (app / ".harness.toml").write_text(SET)
    config, container = paths.resolve(), tmp_path / "work"
    for where in (container, app):
        assert notice.hint(where) == notice.HINT
        assert [t.folder for t in notice.tidy(config, where, "claude")] == [folder]
        health = notice.health(config, where, "claude")
        assert health is not None and health.message == "Notes: 2 in 1 folder."


def test_a_table_that_is_not_valid_in_one_repository_stops_nothing(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app, _ = repo("work/app")
    repo("work/shop")
    (app / ".harness.toml").write_text('[memory]\nretire_after_days = "many"\n')
    container = tmp_path / "work"
    for text in said(container).values():
        assert "key=memory.retire_after_days" in text
    code, out = swept(capsys, "--workspace", str(container))
    assert code == 0 and "Notes: not looked at. error code=workspace_policy" in out


@pytest.mark.parametrize(
    ("kind", "words"),
    [
        ("missing", "is not written yet"),
        ("by hand", "still the one kept by hand"),
        ("edited", "Somebody edited the start map"),
        ("link", "is a link or too large"),
        ("generated", ""),
    ],
)
def test_doctor_says_what_the_index_file_is(repo: Repo, kind: str, words: str) -> None:
    checkout, folder = repo("work/app")
    (checkout / ".harness.toml").write_text("[memory]\ngenerated_map = true\n")
    path = folder / notes.INDEX_NAME
    sealed = notes.sealed("the map\n")
    if kind == "link":
        path.symlink_to(folder / "where-it-stands.md")
    elif kind != "missing":
        path.write_text(
            {"by hand": "- x\n", "edited": sealed + "- y\n"}.get(kind, sealed)
        )
    health = notice.health(paths.resolve(), checkout, "claude")
    assert health is not None and health.good is (not words) and words in health.message


def test_doctor_warns_before_an_index_kept_by_hand_is_cut_off(repo: Repo) -> None:
    checkout, folder = repo("work/app")
    (checkout / ".harness.toml").write_text(SET)
    path = folder / notes.INDEX_NAME
    path.write_text("- a line\n" * 119)
    health = notice.health(paths.resolve(), checkout, "claude")
    assert health is not None and health.good
    path.write_text("- a line\n" * 120)
    health = notice.health(paths.resolve(), checkout, "claude")
    assert health is not None and not health.good
    assert "at 80% of what a session loads" in health.message
    assert "generated_map = true" in health.next


def test_what_keeps_gc_from_looking_is_said_and_fails_nothing(
    repo: Repo, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, _ = repo("work/app")
    code, _ = swept(capsys)
    (checkout / ".harness.toml").write_text(SET)

    def another_process(_: object) -> None:
        raise index.Busy

    with monkeypatch.context() as patched:
        patched.setattr(index.Index, "look", another_process)
        again, out = swept(capsys)
        assert again == code and "being read by another process now" in out
    monkeypatch.setattr(index, "MIN_SQLITE", (99, 0, 0))
    again, out = swept(capsys)
    assert again == code
    assert "Notes: not looked at. error code=memory_search_unsupported" in out
