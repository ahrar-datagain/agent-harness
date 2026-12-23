"""A folder that ever stood in an agent's folder is never deleted: it is moved, whole, and its new place is said.

An agent or an editor can write in such a folder, and can have it open, up to
the last moment. So no check of its text made before can allow its removal.
"""

import json
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness_cli.discovery import locations, skill_homes
from harness_core.skills import install as placing
from harness_core.skills import ownership, swap

from . import test_release_placements as shared
from .test_onboarding import agent
from .test_release_placements import (
    REV_A,
    REV_B,
    doctor,
    folders,
    from_checkout,
    needs_copy,
    release,
    run,
    state_folders,
    surface,
)

home = shared.home

CHECKOUT = "Text of the checkout, edited after the release."
RELEASE = "Text of the installed release."
KEPT = re.compile(r"The folder that stood there is kept in (.+?)\.(?:\n|$|\")")


def elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent's folder is on another volume than the harness state."""

    def another(_: ownership.Destination) -> bool:
        return True

    monkeypatch.setattr(placing, "cross_volume", another)


def moved(
    capsys: pytest.CaptureFixture[str], folder: Path, *flags: str, skill: str = "second"
) -> tuple[int, str]:
    where = ("--home", f"agent={folder}", "--skill", skill)
    code, out, _ = run(capsys, "skills", "move", *where, *flags)
    return code, out


def place(said: str, folder: Path) -> Path:
    """The folder a line names, found from nothing but its words."""
    if said.endswith(" beside the agent's skills folder"):
        return folder.resolve().parent / said.split(" ", 1)[0]
    # As a shell reads it.
    return Path(os.path.expandvars(os.path.expanduser(said)))


def named(out: str, folder: Path) -> list[Path]:
    return [place(said, folder) for said in KEPT.findall(out)]


@needs_copy
@pytest.mark.parametrize("volume", ["same", "another"])
@pytest.mark.parametrize("how", ["added", "edited", "open_folder", "open_file"])
def test_an_undo_keeps_the_folder_that_was_worked_in_and_says_where(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    volume: str,
) -> None:
    agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    live = folder / "second"
    first = live.stat().st_ino
    if volume == "another":
        elsewhere(monkeypatch)
    assert moved(capsys, folder)[0] == 0
    assert RELEASE in (live / "SKILL.md").read_text()
    placed = live.stat().st_ino

    reader = os.open(live, os.O_RDONLY | os.O_DIRECTORY)
    writer = (live / "notes.txt").open("w") if how == "open_file" else None
    if writer:
        writer.write("first half, ")
        writer.flush()
    elif how == "added":
        (live / "mine.txt").write_text("precious")
    elif how == "edited":
        (live / "SKILL.md").write_text("precious")
    try:
        code, out = moved(capsys, folder, "--undo")
        assert code == 0 and "put back as it was." in out
        # The very folder that was there before is back.
        assert live.stat().st_ino == first
        assert CHECKOUT in (live / "SKILL.md").read_text()
        # Whoever had the moved one open goes on in it.
        entry = os.open("SKILL.md", os.O_RDONLY, dir_fd=reader)
        text = os.read(entry, 4096).decode()
        os.close(entry)
        assert text == "precious" if how == "edited" else RELEASE in text
        if writer:
            writer.write("second half")
    finally:
        os.close(reader)
        if writer:
            writer.close()
    # It is that same folder, whole, where the line says.
    (kept,) = named(out, folder)
    assert kept.stat().st_ino == placed
    if how == "added":
        assert (kept / "mine.txt").read_text() == "precious"
    if how == "open_file":
        assert (kept / "notes.txt").read_text() == "first half, second half"

    # Nothing is left to do, and a second move and undo keep a second folder.
    assert "No placement to put back." in moved(capsys, folder, "--undo")[1]
    assert moved(capsys, folder)[0] == 0
    (again,) = named(moved(capsys, folder, "--undo")[1], folder)
    assert again != kept and kept.is_dir() and again.is_dir()


@needs_copy
@pytest.mark.parametrize(
    ("stood", "stop"),
    [("copy", "exchange_back"), ("link", "exchange_back"), ("link", "move_at")],
)
def test_an_undo_stopped_after_the_exchange_keeps_the_folder_when_it_goes_on(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    stood: str,
    stop: str,
) -> None:
    agent(home, "agy")
    folder = folders(home)["antigravity"]
    live, own = folder / "second", home / "own"
    if stood == "copy":
        from_checkout(capsys)
    release(tmp_path, REV_A)
    if stood == "link":
        own.mkdir()
        (own / "SKILL.md").write_text(CHECKOUT)
        folder.mkdir(parents=True)
        live.symlink_to(own)
    assert moved(capsys, folder, *(["--take"] if stood == "link" else []))[0] == 0
    (live / "mine.txt").write_text("precious")
    placed = live.stat().st_ino

    real: Callable[..., None] = getattr(swap, stop)

    def stopped(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        raise OSError(5, "stopped")

    with monkeypatch.context() as patch:
        patch.setattr(swap, stop, stopped)
        assert moved(capsys, folder, "--undo")[0] == 1
    # The first text is back, and the move says that its undo is not finished.
    assert CHECKOUT in (live / "SKILL.md").read_text()
    code, rows = doctor(capsys)
    (line,) = [row for row in rows if " / second" in row["message"]]
    assert code == 3 and "Taking its move back stopped half-way." in line["message"]

    code, out = moved(capsys, folder, "--undo")
    assert code == 0 and CHECKOUT in (live / "SKILL.md").read_text()
    (kept,) = named(out, folder)
    assert kept.stat().st_ino == placed
    assert (kept / "mine.txt").read_text() == "precious"
    assert "No placement to put back." in moved(capsys, folder, "--undo")[1]


@needs_copy
def test_a_close_needs_no_unchanged_files_and_the_next_repair_keeps_the_edited_folder(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    live = folder / "second"
    first = live.stat().st_ino
    assert moved(capsys, folder)[0] == 0
    (live / "mine.txt").write_text("precious")
    placed = live.stat().st_ino

    differs = "Against the installed release: only there: mine.txt."
    code, out = moved(capsys, folder, "--close", "--dry-run")
    assert code == 0 and "would be closed." in out and differs in out
    code, out = moved(capsys, folder, "--close")
    assert code == 0 and "closed. Its way back has ended." in out and differs in out
    # What the move had replaced is kept, and what it placed stays in its place.
    (kept,) = named(out, folder)
    assert kept.stat().st_ino == first and CHECKOUT in (kept / "SKILL.md").read_text()
    assert live.stat().st_ino == placed

    code, out, _ = run(capsys, "doctor", "--fix")
    assert RELEASE in (live / "SKILL.md").read_text()
    assert not (live / "mine.txt").exists()
    (edited,) = named(out, folder)
    assert (edited / "mine.txt").read_text() == "precious"
    assert edited.stat().st_ino == placed and kept.is_dir()


@needs_copy
@pytest.mark.parametrize("volume", ["same", "another"])
@pytest.mark.parametrize("writer", ["install", "onboard", "doctor", "doctor_json"])
def test_an_ordinary_repair_says_where_the_folder_it_replaced_is_kept(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    writer: str,
    volume: str,
) -> None:
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    folder = folders(home)["antigravity"]
    live = folder / "second"
    (live / "notes.txt").write_text("precious")
    before = live.stat().st_ino
    release(tmp_path, REV_B, "Text of the next release.")
    if volume == "another":
        elsewhere(monkeypatch)

    argv = {
        "install": ["skills", "install"],
        "onboard": ["onboard"],
        "doctor": ["doctor", "--fix"],
        "doctor_json": ["doctor", "--fix", "--json"],
    }[writer]
    _, out, _ = run(capsys, *argv)
    if writer == "doctor_json":
        out = "\n".join(json.loads(out)["changes"])
    (line,) = [
        line for line in out.splitlines() if " / second" in line and "kept" in line
    ]
    (kept,) = named(line, folder)
    assert kept.stat().st_ino == before
    assert (kept / "notes.txt").read_text() == "precious"
    assert "Text of the next release." in (live / "SKILL.md").read_text()


def test_a_repair_from_a_checkout_says_it_too(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "agy")
    from_checkout(capsys)
    folder = folders(home)["antigravity"]
    if (folder / "second").is_symlink():
        pytest.skip("This system gives this agent links.")
    (folder / "second/notes.txt").write_text("precious")
    _, out, _ = run(capsys, "skills", "install")
    (kept,) = named(out, folder)
    assert (kept / "notes.txt").read_text() == "precious"


AGENTS = ["Claude Code", "Codex", "Antigravity", "T3 Antigravity 1"]


def test_every_agent_the_harness_knows_is_asked_below(home: Path) -> None:
    (home / ".t3/userdata/providers/antigravity/first").mkdir(parents=True)
    assert [found.provider for found in locations(home)] == AGENTS


@needs_copy
@pytest.mark.parametrize("provider", AGENTS)
def test_a_folder_kept_on_the_agents_own_volume_is_where_no_agent_reads_skills(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    (home / ".t3/userdata/providers/antigravity/first").mkdir(parents=True)
    release(tmp_path, REV_A)
    elsewhere(monkeypatch)
    every = skill_homes(locations(home), absent=True)
    (folder,) = [item.skills_dir for item in every if item.provider == provider]
    live = folder / "second"
    live.mkdir(parents=True)
    (live / "SKILL.md").write_text("My own.")
    first = live.stat().st_ino

    def kept_outside(kept: Path) -> None:
        assert kept.is_dir() and kept.parent.parent == folder.resolve().parent
        for item in every:
            root = item.skills_dir.resolve()
            assert not kept.is_relative_to(root) and not root.is_relative_to(kept)
        # An agent that looks through its whole folder finds the placement alone.
        found = [Path(at) for at, _, files in os.walk(folder) if "SKILL.md" in files]
        assert found in ([live], [])

    # Taken back, the release's folder is kept. Closed, the person's own is.
    assert moved(capsys, folder, "--take")[0] == 0
    copied = not live.is_symlink()
    _, out = moved(capsys, folder, "--undo")
    assert live.stat().st_ino == first
    assert len(named(out, folder)) == copied
    for kept in named(out, folder):
        kept_outside(kept)
    assert moved(capsys, folder, "--take")[0] == 0
    (kept,) = named(moved(capsys, folder, "--close")[1], folder)
    assert kept.stat().st_ino == first
    kept_outside(kept)


@needs_copy
def test_nothing_is_kept_inside_another_agents_skills_folder(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A folder given by hand can lie in one that an agent the run was not told about reads."""
    release(tmp_path, REV_A)
    elsewhere(monkeypatch)
    folder = home / ".agents/skills/team/skills"
    live = folder / "second"
    live.mkdir(parents=True)
    (live / "SKILL.md").write_text("My own.")
    first = live.stat().st_ino
    code, out = moved(capsys, folder, "--take")
    assert code == 1 and "[skill_stage_exposed]" in out
    assert "outside that agent's one" in out
    assert live.stat().st_ino == first and os.listdir(folder.parent) == ["skills"]


@pytest.mark.parametrize("writer", ["take", "install", "onboard", "doctor"])
def test_a_run_that_writes_stops_where_one_agents_folder_cannot_be_told(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    writer: str,
) -> None:
    """It could keep a folder where that agent reads skills, or give another agent the wrong kind."""
    agent(home, "agy")
    release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    live = folder / "second"
    live.mkdir(parents=True)
    (live / "SKILL.md").write_text("My own.")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "somewhere/relative")
    before = surface(home / ".gemini", *state_folders()[:2])
    where = ("--home", f"agy={folder}")
    argv = {
        "take": ["skills", "move", "--take", *where, "--skill", "second"],
        "install": ["skills", "install", *where],
        "onboard": ["onboard"],
        "doctor": ["doctor", "--fix"],
    }[writer]
    code, out, err = run(capsys, *argv)
    assert code == 1 and "Set CLAUDE_CONFIG_DIR to a full path." in out + err
    assert surface(home / ".gemini", *state_folders()[:2]) == before


@pytest.mark.parametrize("folder", ["XDG_STATE_HOME", "XDG_DATA_HOME"])
@pytest.mark.parametrize("writer", ["take", "install", "doctor"])
def test_nothing_is_kept_where_the_harness_folders_and_an_agents_skills_meet(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    writer: str,
    folder: str,
) -> None:
    """The run is for another agent, and nothing it was told names the one whose folder this is."""
    agent(home, "agy")
    codex = home / ".agents/skills"
    codex.mkdir(parents=True)
    monkeypatch.setenv(folder, str(codex))
    release(tmp_path, REV_A)
    live = folders(home)["antigravity"] / "second"
    live.mkdir(parents=True)
    (live / "SKILL.md").write_text("My own.")
    first, skills_there = live.stat().st_ino, sorted(codex.rglob("SKILL.md"))
    where = ("--home", f"agy={live.parent}")
    argv = {
        "take": ["skills", "move", "--take", *where, "--skill", "second"],
        "install": ["skills", "install", *where],
        "doctor": ["doctor", "--fix"],
    }[writer]
    code, out, err = run(capsys, *argv)
    # Doctor looks at every agent, so for it the two folders overlap to begin with.
    said = {"doctor": "could not verify the skill locations"}
    why = said.get(writer, "An agent reads skills in or around a folder")
    assert code == 1 and why in out + err
    assert live.stat().st_ino == first and os.listdir(live.parent) == ["second"]
    assert sorted(codex.rglob("SKILL.md")) == skills_there


@needs_copy
@pytest.mark.parametrize("stop", [False, True])
def test_the_releases_folder_is_kept_where_the_exchange_met_somebody_else(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    stop: bool,
) -> None:
    """Another program puts its own folder there just before the exchange. That comes back."""
    agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    live = folder / "second"
    publish, back = swap.publish, swap.exchange_back
    readers: list[int] = []

    def late(stage: Path, path: Path, new: str, old: str | None) -> None:
        shutil.move(live, tmp_path / "aside")
        live.mkdir()
        (live / "SKILL.md").write_text("Theirs.")
        publish(stage, path, new, old)
        readers.append(os.open(live, os.O_RDONLY | os.O_DIRECTORY))

    def stopped(stage: Path, path: Path) -> None:
        back(stage, path)
        raise OSError(5, "stopped")

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", late)
        if stop:
            patch.setattr(swap, "exchange_back", stopped)
        code, out = moved(capsys, folder)
    assert code == 1 and (live / "SKILL.md").read_text() == "Theirs."
    if stop:
        code, out = moved(capsys, folder, "--undo")
        assert code == 0 and (live / "SKILL.md").read_text() == "Theirs."
    (reader,) = readers
    try:
        entry = os.open("SKILL.md", os.O_RDONLY, dir_fd=reader)
        assert RELEASE in os.read(entry, 4096).decode()
        os.close(entry)
        (kept,) = named(out, folder)
        assert kept.stat().st_ino == os.fstat(reader).st_ino
    finally:
        os.close(reader)
