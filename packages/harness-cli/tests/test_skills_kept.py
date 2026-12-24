"""A folder that ever stood in an agent's folder is never deleted: it is moved, whole, and its new place is said.

An agent or an editor can write in such a folder, and can have it open, up to
the last moment. So no check of its text made before can allow its removal.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import harness_cli
from harness_cli.discovery import locations, skill_homes
from harness_core.skills import install, kept, ownership, placing, swap

from . import test_release_placements as shared
from .test_onboarding import agent
from .test_release_placements import (
    REV_A,
    REV_B,
    doctor,
    dying,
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
    if said.endswith(" beside the agent's skills folder, not beside a link to it"):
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
        assert listed["listed"] == len(objects(capsys)[0]["objects"]) == there
        return found

    there = 1
    assert lines() == set()
    text = entry.read_text()
    entry.write_text("{")
    there = 0
    (invalid, unresolved) = sorted(lines())
    assert place(invalid.split(": ")[1].rstrip("."), live.parent) == entry
    assert str(kept.name) in unresolved
    entry.write_text(text)
    there = 1
    assert lines() == set()
    entry.unlink()
    there = 0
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
        said = (
            f"{item['at']}. It lies in {item['place']}. Its place was {item['stood']}."
        )
        assert (said in out) is not item["only_names_release"]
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
    # Where others make files at the same moment, the volume may not show in time that it gives a new link a new sign.
    shown = row["kind"].partition(" (not proven")[0]
    assert (shown, row["why"]) == (kind, "repair")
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


def objects(capsys: pytest.CaptureFixture[str]) -> tuple[dict[str, Any], str]:
    """What the list says to a program and to a person."""
    code, out, _ = run(capsys, "skills", "inventory", "--kept", "--json")
    said = run(capsys, "skills", "inventory", "--kept")
    assert code == said[0] == 0
    return json.loads(out), said[1]


@pytest.mark.parametrize("how", ["linked", "configured"])
@pytest.mark.parametrize("volume", ["same", "another"])
def test_a_folder_outside_the_home_is_named_and_never_what_its_skills_lead_to(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    volume: str,
) -> None:
    """A link stands there after the take. Followed, it is the release's own bundle that all agents share."""
    agent(home, "claude")
    outside = tmp_path / "volume/claude/skills"
    outside.mkdir(parents=True)
    if how == "linked":
        folders(home)["claude"].symlink_to(outside)
        folder, stood = folders(home)["claude"], "$HOME/.claude/skills/second"
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(outside.parent))
        folder, stood = outside, "second in the agent's skills folder"
    if volume == "another":
        elsewhere(monkeypatch)
    release(tmp_path, REV_A)
    (outside / "second").mkdir()
    (outside / "second/SKILL.md").write_text("my own\n")
    first = (outside / "second").stat().st_ino

    code, out = moved(capsys, folder, "--take", "--dry-run")
    assert code == 0 and f"Compare {stood} with $DATA/skill-releases/" in out
    code, out = moved(capsys, folder, "--take")
    assert code == 0 and "<path" not in out
    (kept,) = named(out, folder)
    assert kept.stat().st_ino == first and (outside / "second").is_symlink()
    document, said = objects(capsys)
    (row,) = document["objects"]
    assert (row["provider"], row["stood"]) == ("Claude Code", stood)
    assert place(row["place"], folder) == kept
    assert f"Its place was {stood}." in said
    assert "<path" not in said and "skill-releases" not in said


@needs_copy
def test_one_folder_that_cannot_be_read_hides_nothing_else(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if not os.geteuid():
        pytest.skip("Root reads everything.")
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    folder = folders(home)["antigravity"]
    for name in ("example", "second"):
        (folder / name / "notes.txt").write_text("precious")
    out = run(capsys, "doctor", "--fix")[1]
    (line,) = [at for at in out.splitlines() if " / example" in at and "Kept" in at]
    shut = named(line, folder)[0].parent
    shut.chmod(0)
    try:
        document, said = objects(capsys)
        assert [row["skill"] for row in document["objects"]] == ["second"]
        (issue,) = document["issues"]
        assert issue["reason"] == "skill_kept_unread" and issue["what"] in said
        assert "Antigravity / second  folder, " in said
    finally:
        shut.chmod(0o700)
    assert len(objects(capsys)[0]["objects"]) == 2


@pytest.mark.parametrize("kind", ["folder", "link"])
def test_what_an_unfinished_installation_holds_is_not_offered_to_put_back(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """Put back before the installation is ended, it would be replaced once more by the next repair."""
    if kind == "folder" and sys.platform != "linux":
        pytest.skip("This system gives this agent links.")
    agent(home, "agy" if kind == "folder" else "claude")
    live = folders(home)["antigravity" if kind == "folder" else "claude"] / "second"
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    first = live.lstat().st_ino
    release(tmp_path, REV_B, "Text of the next release.")
    with monkeypatch.context() as patch:
        dying(patch, after=True, number=1 if kind == "folder" else 2)
        assert harness_cli.main(["doctor", "--fix"]) not in (0, 3)
    capsys.readouterr()
    assert live.lstat().st_ino != first

    document, said = objects(capsys)
    assert "second" not in {row["skill"] for row in document["objects"]}
    (issue,) = document["issues"]
    assert issue["reason"] == "skill_pending" and issue["what"] in said
    # A repair has a line for this place already.
    assert not [at for at in doctor(capsys)[1] if at["code"] == "skills.kept"]
    run(capsys, "doctor", "--fix")
    document, said = objects(capsys)
    (row,) = [row for row in document["objects"] if row["skill"] == "second"]
    assert not document["issues"] and "interrupted" not in said
    kept = place(row["place"], live.parent)
    assert kept.lstat().st_ino == first


@needs_copy
def test_the_listing_counts_what_is_there_and_not_what_once_was(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    folder = folders(home)["antigravity"]
    (folder / "second/notes.txt").write_text("precious")
    (kept,) = named(run(capsys, "doctor", "--fix")[1], folder)
    assert "Kept, not deleted: 1 on the list." in run(capsys, "skills", "inventory")[1]
    # The page allows it: an entry whose object is gone does no harm.
    shutil.rmtree(kept)
    assert "Kept, not deleted:" not in run(capsys, "skills", "inventory")[1]
    document, said = objects(capsys)
    assert (document["listed"], document["objects"]) == (0, []) and "0 kept." in said


@pytest.mark.parametrize("left_over", ["another agent", "no agent", "no bundle"])
def test_doctor_looks_beside_the_folder_of_an_agent_that_is_gone(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], left_over: str
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    if left_over == "no agent":
        shutil.rmtree(home / ".claude")
    elif left_over == "no bundle":
        shared.manage(REV_B)
    gone = folders(home)["codex"]
    left = (
        gone.parent
        / f".harness-{hashlib.sha256(os.fsencode(gone / 'second')).hexdigest()}"
    )
    (left / "mine").mkdir(parents=True)
    (issue,) = objects(capsys)[0]["issues"]
    said = [row["message"] for row in doctor(capsys)[1] if row["code"] == "skills.kept"]
    assert issue["reason"] == "skill_kept_unresolved" and said == [issue["what"]]


def test_a_file_that_came_into_the_place_is_not_called_a_folder(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    live = folders(home)["claude"] / "second"
    release(tmp_path, REV_B, "Text of the next release.")

    def late(stage: Path, path: Path, new: str, old: str | None) -> None:
        if path == live:
            live.unlink()
            live.write_text("a file\n")
        swap.publish(stage, path, new, old)

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", late)
        run(capsys, "doctor", "--fix")
    (row,) = [row for row in objects(capsys)[0]["objects"] if row["skill"] == "second"]
    assert (row["why"], row["kind"]) == ("unexpected", "no folder and no link")


def test_a_link_somebody_made_is_kept_also_where_it_names_our_own_release(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Letter for letter the one that stood there. No record of ours names this one, so no repair replaces it."""
    agent(home, "claude")
    live = folders(home)["claude"] / "second"
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    live.rename(home / "aside")
    live.symlink_to(os.readlink(home / "aside"))
    mine = live.lstat().st_ino
    release(tmp_path, REV_B, "Text of the next release.")
    run(capsys, "doctor", "--fix")
    kept = [row for row in objects(capsys)[0]["objects"] if row["skill"] == "second"]
    assert live.lstat().st_ino == mine and kept == []
    assert moved(capsys, live.parent, "--take")[0] == 0
    (row,) = [row for row in objects(capsys)[0]["objects"] if row["skill"] == "second"]
    assert row["why"] == "take"
    # A Mac cannot prove that it is the same one, and says so.
    assert row["kind"].partition(" (not proven")[0] == "link"
    assert place(row["place"], live.parent).lstat().st_ino == mine


def content(path: Path) -> str:
    """What is in a place itself, and never what a link there leads to."""
    if path.is_symlink():
        return os.readlink(path)
    return (path / "SKILL.md" if path.is_dir() else path).read_text()


@pytest.mark.parametrize("volume", ["same", "another"])
@pytest.mark.parametrize("what", ["folder", "link", "our text", "our own", "file"])
def test_whatever_stood_there_is_kept_and_the_list_says_where(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    volume: str,
) -> None:
    """The rule itself. Whose it was decides if anybody is asked first, and never if it is deleted."""
    agent(home, "claude")
    if volume == "another":
        elsewhere(monkeypatch)
    live = folders(home)["claude"] / "second"
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    ours = os.readlink(live)
    release(tmp_path, REV_B, "Text of the next release.")
    if what in ("folder", "link", "our text"):
        live.unlink()
    if what == "folder":
        live.mkdir()
        (live / "SKILL.md").write_text("my own\n")
    elif what == "link":
        (home / "my-skills/second").mkdir(parents=True)
        live.symlink_to(home / "my-skills/second")
    elif what == "our text":
        live.symlink_to(ours)
        # A file system gives a number again that has become free. Then the record names this link too.
        record = state_folders()[1] / ownership.key(live) / "receipt.json"
        said = json.loads(record.read_text())
        said["ino"] = live.lstat().st_ino
        record.write_text(json.dumps(said))

    def late(stage: Path, path: Path, new: str, old: str | None) -> None:
        if path == live:
            live.unlink()
            live.write_text("a file\n")
        swap.publish(stage, path, new, old)

    with monkeypatch.context() as patch:
        if what == "file":
            patch.setattr(placing, "publish", late)
            first, text = None, "a file\n"
        else:
            first, text = live.lstat().st_ino, content(live)
        run(capsys, "doctor", "--fix")
    if what in ("folder", "link"):
        assert live.lstat().st_ino == first
        assert moved(capsys, live.parent, "--take")[0] == 0
    assert os.readlink(live) != ours and "next release" in content(live / "SKILL.md")

    document, said = objects(capsys)
    (row,) = [row for row in document["objects"] if row["skill"] == "second"]
    there = place(row["place"], live.parent)
    assert content(there) == text and first in (None, there.lstat().st_ino)
    # One line for all the links that only name a skill of ours. Each other one has its own.
    assert row["only_names_release"] is (what in ("our text", "our own"))
    assert (row["place"] in said) is not row["only_names_release"]
    links = sum(at["only_names_release"] for at in document["objects"])
    assert links and f"{links} of them " in said and "See each with --json." in said


@pytest.mark.parametrize("volume", ["same", "another"])
def test_a_kept_link_is_named_and_never_what_it_leads_to(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    volume: str,
) -> None:
    """Whoever moved that by the words of the line would take the source away and leave the link."""
    agent(home, "claude")
    if volume == "another":
        elsewhere(monkeypatch)
    outside, source = tmp_path / "volume/claude/skills", home / "my-skills/second"
    outside.mkdir(parents=True)
    source.mkdir(parents=True)
    folder = folders(home)["claude"]
    folder.symlink_to(outside)
    (folder / "second").symlink_to(source)
    first = (folder / "second").lstat().st_ino
    release(tmp_path, REV_A)
    code, out = moved(capsys, folder, "--take")
    (there,) = named(out, folder)
    compared = re.findall(r"Compare (.+) with ", out)
    document, said = objects(capsys)
    (row,) = document["objects"]
    assert code == 0 and there.is_symlink() and there.lstat().st_ino == first
    assert [place(at, folder) for at in (*compared, row["place"])] == [there, there]
    assert f"It lies in {row['place']}." in said and "my-skills" not in said


def followed(
    capsys: pytest.CaptureFixture[str], line: str, folder: Path | None = None
) -> tuple[int, str]:
    """Type the command a line ends with. ``folder`` is filled in where the line leaves it to the reader."""
    command = re.sub(r" \[\w+\]$", "", line).rpartition("run harness ")[2]
    if folder:
        command = command.replace("PROVIDER=DIR", shlex.quote(f"agent={folder}"))
    argv = [os.path.expandvars(at) for at in shlex.split(command.removesuffix("."))]
    code, out, _ = run(capsys, *argv)
    return code, out


@pytest.mark.parametrize("where", ["in the home", "outside"])
@pytest.mark.parametrize("stop", ["before", "after"])
@pytest.mark.parametrize("stood", ["folder", "nothing"])
def test_one_interrupted_in_a_folder_named_by_hand_says_the_command_that_ends_it(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    stop: str,
    stood: str,
) -> None:
    """Doctor never comes to such a folder by itself."""
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    folder = (home if where == "in the home" else tmp_path) / "named-by-hand/skills"
    live = folder / "second"
    folder.mkdir(parents=True)
    argv = ["skills", "install", "--home", f"claude={folder}"]
    if stood == "folder":
        live.mkdir()
        (live / "SKILL.md").write_text("my own\n")
        argv[1:2] = ["move", "--take", "--skill", "second"]
    with monkeypatch.context() as patch:
        dying(patch, after=stop == "after", number=1 if stood == "folder" else 2)
        assert harness_cli.main(argv) not in (0, 3)
    run(capsys, "doctor", "--fix")

    document, said = objects(capsys)
    (issue,) = document["issues"]
    (line,) = [at for at in said.splitlines() if at.endswith("[skill_pending]")]
    assert line == f"{issue['what']} {issue['next']} [skill_pending]"
    (told,) = [at for at in doctor(capsys)[1] if at["code"] == "skills.kept"]
    assert (told["message"], told["next"]) == (issue["what"], issue["next"])
    if stood == "nothing":
        assert "second in a folder that no agent here reads" in line
    elif where == "in the home":
        assert "Its place is $HOME/named-by-hand/skills/second." in line
    else:
        # What is not shown is in the file the line names.
        (file,) = re.findall(r"(\S+) has the whole path\.", line)
        assert json.loads(place(file, folder).read_text())["path"] == str(live)
    if stood == "folder" or stop == "before":
        assert re.search(r"What lies in \S+ belongs to it\.", line)
    shown = where == "in the home" and stood == "folder"
    assert ("PROVIDER=DIR" in line) is not shown

    others = surface(folder / "example", folders(home)["claude"])
    before = content(live) if live.exists() else None
    look = ("skills", "move", "--dry-run", "--home", f"agent={folder}")
    code, out, _ = run(capsys, *look, "--skill", "second")
    assert (
        code == 3
        and f"To end it, run harness skills move{'' if where == 'outside' else ' --home '}"
        in out
    )
    code, out = followed(capsys, line, None if shown else folder)
    ended = stop == "after" or stood == "nothing"
    assert code == (0 if ended else 3)
    assert ("ended the installation that" in out) is ended
    assert ("was interrupted here is ended." in out) is not ended
    assert surface(folder / "example", folders(home)["claude"]) == others
    assert (content(live) if live.exists() else None) == before
    document, said = objects(capsys)
    assert document["issues"] == [] and "interrupted. " not in said
    if stood == "folder" and stop == "after":
        (row,) = [row for row in document["objects"] if row["why"] == "take"]
        assert content(place(row["place"], folder)) == "my own\n"
    if stop == "before":
        # The line about what stands there now, and the one about what is ended.
        assert ("harness skills move --take" in out) is (stood == "folder")
        assert KEPT.search(out)


@pytest.mark.parametrize("still_shipped", [True, False])
@pytest.mark.parametrize("sub", ["kept", "backups"])
def test_a_step_refused_in_the_records_names_their_folder_and_never_deletes_one(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    still_shipped: bool,
    sub: str,
) -> None:
    if not os.geteuid():
        pytest.skip("Root writes everywhere.")
    agent(home, "claude")
    live = folders(home)["claude"] / "second"
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Text of the next release.")
    with monkeypatch.context() as patch:
        dying(patch, number=2)
        assert harness_cli.main(["skills", "install"]) not in (0, 3)
    capsys.readouterr()
    names = ("example", "second") if still_shipped else ("example",)
    release(tmp_path, "c" * 40, "Text of a third release.", names)
    records = f"~/.local/state/agent-harness/skills-release/{ownership.key(live)}"
    shut = place(records, live) / sub
    # Nothing is written in the list where the entry is there already.
    for entry in (shut.parent / kept.LIST).iterdir():
        entry.unlink()
    shut.chmod(0o500)
    line: dict[str, Any] = {}
    try:
        for _ in range(2):
            rows = doctor(capsys, "doctor", "--fix")[1]
            (line,) = [at for at in rows if at["state"] != "ok"]
            if still_shipped:
                said = line["next"]
            else:
                assert line["code"] == "skills.kept"
                said = followed(capsys, line["next"])[1]
                if sub == "backups":
                    # Only what is put there needs that permission, and ending it puts nothing there.
                    assert "ended the installation" in said
                    return
            assert (
                "Delete" not in said and f" {records} with the folders in it." in said
            )
            assert "Then run the same command again." in said
    finally:
        shut.chmod(0o700)
    if still_shipped:
        run(capsys, "doctor", "--fix")
    else:
        assert followed(capsys, line["next"])[0] == 0
    assert not objects(capsys)[0]["issues"]


def test_one_whose_folder_is_gone_is_ended_after_the_folder_is_made_again(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    folder = home / "for-a-trial/skills"
    (folder / "second").mkdir(parents=True)
    (folder / "second/SKILL.md").write_text("my own\n")
    with monkeypatch.context() as patch:
        dying(patch, after=True)
        where = ("--home", f"claude={folder}", "--skill", "second")
        assert harness_cli.main(["skills", "move", "--take", *where]) not in (0, 3)
    capsys.readouterr()
    shutil.rmtree(folder.parent)
    (issue,) = objects(capsys)[0]["issues"]
    assert issue["next"].startswith("To end it, make that folder again and run ")
    folder.mkdir(parents=True)
    assert followed(capsys, issue["next"])[0] == 0
    document, _ = objects(capsys)
    (row,) = document["objects"]
    assert not document["issues"]
    assert content(place(row["place"], folder)) == "my own\n"


def test_one_interrupted_from_a_checkout_is_ended_by_the_command_for_a_checkout(
    home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no release here, so the move has nothing to move to."""
    folder = home / "named-by-hand/skills"
    folder.mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(install, "publish", mock.Mock(side_effect=shared.Killed))
        argv = ["skills", "install", "--home", f"claude={folder}"]
        assert harness_cli.main(argv) not in (0, 3)
    capsys.readouterr()
    (issue,) = objects(capsys)[0]["issues"]
    (told,) = [at for at in doctor(capsys)[1] if at["code"] == "skills.kept"]
    assert (told["message"], told["next"]) == (issue["what"], issue["next"])
    assert "run uv run harness skills install --home PROVIDER=DIR." in told["next"]
    code, _ = followed(capsys, told["next"], folder)
    assert code == 0 and (folder / "second/SKILL.md").is_file()
    assert not objects(capsys)[0]["issues"]


@pytest.mark.parametrize("what", ["record", "entry"])
def test_a_file_of_ours_that_lacks_only_a_permission_is_not_first_of_all_deleted(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    if not os.geteuid():
        pytest.skip("Root reads everything.")
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Text of the next release.")
    run(capsys, "doctor", "--fix")
    private = state_folders()[1] / ownership.key(folders(home)["claude"] / "second")
    (entry,) = (private / kept.LIST).iterdir()
    file = private / "receipt.json" if what == "record" else entry
    file.chmod(0)
    (first, *_) = [at for at in doctor(capsys)[1] if at["state"] != "ok"]
    assert file.name in first["message"]
    assert first["next"].startswith("If its permissions are not 0600, set them to that")
    file.chmod(0o600)
    assert {at["state"] for at in doctor(capsys)[1]} == {"ok"}
