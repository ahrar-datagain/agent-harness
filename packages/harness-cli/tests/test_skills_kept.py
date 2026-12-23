"""A folder that ever stood in an agent's folder is never deleted: it is moved, whole, and its new place is said.

An agent or an editor can write in such a folder, and can have it open, up to
the last moment. So no check of its text made before can allow its removal.
"""

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from harness_cli.discovery import locations, skill_homes
from harness_core.skills import install, ownership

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
KEPT = re.compile(r"Kept, not deleted: (.+?)\.(?:\n|$|\")")


def elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent's folder is on another volume than the harness state."""

    def another(_: ownership.Destination) -> bool:
        return True

    monkeypatch.setattr(install, "cross_volume", another)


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
@pytest.mark.parametrize("how", ["edited", "open_folder", "open_file"])
def test_a_move_keeps_the_folder_that_was_worked_in_and_says_where(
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
    (live / "mine.txt").write_text("precious")
    reader = os.open(live, os.O_RDONLY | os.O_DIRECTORY)
    writer = (live / "notes.txt").open("w") if how == "open_file" else None
    if writer:
        writer.write("first half, ")
        writer.flush()
    try:
        code, out = moved(capsys, folder)
        assert code == 0 and RELEASE in (live / "SKILL.md").read_text()
        # Whoever had the folder open goes on in it.
        entry = os.open("SKILL.md", os.O_RDONLY, dir_fd=reader)
        assert CHECKOUT in os.read(entry, 4096).decode()
        os.close(entry)
        if writer:
            writer.write("second half")
    finally:
        os.close(reader)
        if writer:
            writer.close()
    # It is that same folder, whole, where the line says.
    (kept,) = named(out, folder)
    assert kept.stat().st_ino == first
    assert (kept / "mine.txt").read_text() == "precious"
    if how == "open_file":
        assert (kept / "notes.txt").read_text() == "first half, second half"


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
        line for line in out.splitlines() if " / second" in line and "Kept" in line
    ]
    (kept,) = named(line, folder)
    assert kept.stat().st_ino == before
    assert (kept / "notes.txt").read_text() == "precious"
    assert "Text of the next release." in (live / "SKILL.md").read_text()


@needs_copy
def test_what_no_entry_names_is_shown_until_a_person_removes_it(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Doctor and the inventory ask the places, not only the list. No repair clears or uses what lies there."""
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    live = folders(home)["antigravity"] / "second"
    (live / "notes.txt").write_text("precious")
    release(tmp_path, REV_B, "Text of the next release.")
    (kept,) = named(run(capsys, "doctor", "--fix")[1], live.parent)
    entry = next((kept.parent.parent / "kept").iterdir())

    def lines() -> set[str]:
        """What doctor says about kept objects. The inventory says the same, for people and for programs."""
        found = {
            row["message"] for row in doctor(capsys)[1] if "kept" in row["message"]
        }
        out = run(capsys, "skills", "inventory")[1]
        assert all(what in out for what in found)
        listed = json.loads(run(capsys, "skills", "inventory", "--json")[1])["kept"]
        assert {item["what"] for item in listed["issues"]} == found
        assert listed["listed"] == len(list(entry.parent.glob("*.json"))) - damaged
        return found

    damaged = 0
    assert lines() == set()
    text = entry.read_text()
    entry.write_text("{")
    damaged = 1
    (invalid, unresolved) = sorted(lines())
    assert place(invalid.split(": ")[1].rstrip("."), live.parent) == entry
    assert str(kept.name) in unresolved
    entry.write_text(text)
    damaged = 0
    assert lines() == set()
    entry.unlink()
    (only,) = lines()
    assert only == unresolved
    for _ in range(2):
        assert run(capsys, "doctor", "--fix")[0] == 3
        assert lines() == {only} and (kept / "notes.txt").read_text() == "precious"
    shutil.rmtree(kept)
    assert lines() == set()


def listed(capsys: pytest.CaptureFixture[str], label: str) -> list[dict[str, Any]]:
    """What the list says about one placement, newest first, and that the lines for people say the same."""
    document = json.loads(run(capsys, "skills", "inventory", "--kept", "--json")[1])
    out = run(capsys, "skills", "inventory", "--kept")[1]
    for item in document["objects"]:
        assert (
            f"{item['at']}. It lies in {item['place']}. Its place was {item['stood']}."
            in out
        )
    return [
        item
        for item in document["objects"]
        if f"{item['provider']} / {item['skill']}" == label
    ]


@needs_copy
@pytest.mark.parametrize("volume", ["same", "another"])
@pytest.mark.parametrize("kind", ["folder", "link"])
def test_the_list_says_enough_to_put_a_thing_back_by_hand(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    volume: str,
) -> None:
    if volume == "another":
        elsewhere(monkeypatch)
    agent(home, "agy" if kind == "folder" else "claude")
    label = f"{'Antigravity' if kind == 'folder' else 'Claude Code'} / second"
    live = folders(home)["antigravity" if kind == "folder" else "claude"] / "second"
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    if kind == "folder":
        (live / "notes.txt").write_text("precious")
    first = live.lstat().st_ino
    release(tmp_path, REV_B, "Text of the next release.")
    run(capsys, "doctor", "--fix")

    (row,) = listed(capsys, label)
    assert (row["kind"], row["why"]) == (kind, "repair")
    kept = place(row["place"], live.parent)
    assert kept.lstat().st_ino == first and place(row["stood"], live.parent) == live
    # No command is printed: what stands in either place can be another thing by the time it is pasted.
    assert "mv " not in run(capsys, "skills", "inventory", "--kept")[1]

    # As the page says: look at both, move what is there now aside, then move the kept one back.
    live.rename(home / "aside")
    kept.rename(live)
    assert listed(capsys, label) == []
    # No record names it now. No repair and no later release takes its place.
    release(tmp_path, "c" * 40, "Text of a third release.")
    for _ in range(2):
        code, rows = doctor(capsys, "doctor", "--fix")
        assert code == 3 and not [
            item for item in rows if item["code"] == "skills.kept"
        ]
        assert live.lstat().st_ino == first


def test_the_list_says_where_a_link_cannot_be_proven(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a volume that gives a new link the file handle of an old one, a person decides."""
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Text of the next release.")
    real = ownership.stable_identity

    def links_unproven(scratch: Path, mode: str = "copy") -> bool | None:
        return False if mode == "link" else real(scratch, mode)

    monkeypatch.setattr(ownership, "stable_identity", links_unproven)
    run(capsys, "doctor", "--fix")
    (row,) = listed(capsys, "Claude Code / second")
    assert row["kind"] == "link (not proven to be the same one)"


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

    (kept,) = named(moved(capsys, folder, "--take")[1], folder)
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
