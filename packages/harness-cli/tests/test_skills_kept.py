"""A folder that ever stood in an agent's folder is never deleted: it is moved, whole, and its new place is said.

An agent or an editor can write in such a folder, and can have it open, up to
the last moment. So no check of its text made before can allow its removal.
"""

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli.discovery import locations, skill_homes
from harness_core.skills import install, ownership, placing, swap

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
    store_root,
    surface,
)

home = shared.home

CHECKOUT = "Text of the checkout, edited after the release."
RELEASE = "Text of the installed release."
MOVE_ALL = ("skills", "move", "--accept-links", "--all")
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
    if kind == "folder":
        release(tmp_path, REV_A)
        assert run(capsys, "skills", "install")[0] == 0
        (live / "notes.txt").write_text("precious")
        first = live.lstat().st_ino
        release(tmp_path, REV_B, "Text of the next release.")
        run(capsys, "doctor", "--fix")
    else:
        # A link of the harness's own is not kept. One into a checkout is.
        from_checkout(capsys)
        first = live.lstat().st_ino
        release(tmp_path, REV_A)
        assert run(capsys, *MOVE_ALL)[0] == 0

    (row,) = listed(capsys, label)
    assert (row["kind"], row["why"]) == (kind, "repair" if kind == "folder" else "move")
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
    from_checkout(capsys)
    release(tmp_path, REV_A)
    real = ownership.stable_identity

    def links_unproven(scratch: Path, mode: str = "copy") -> bool | None:
        return False if mode == "link" else real(scratch, mode)

    monkeypatch.setattr(ownership, "stable_identity", links_unproven)
    assert run(capsys, *MOVE_ALL)[0] == 0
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
    if kind == "folder":
        release(tmp_path, REV_A)
        assert run(capsys, "skills", "install")[0] == 0
    else:
        from_checkout(capsys)
    first = live.lstat().st_ino
    release(tmp_path, REV_B, "Text of the next release.")
    argv = ["doctor", "--fix"] if kind == "folder" else list(MOVE_ALL)
    with monkeypatch.context() as patch:
        dying(patch, after=True, number=1 if kind == "folder" else 2)
        assert harness_cli.main(argv) not in (0, 3)
    capsys.readouterr()
    assert live.lstat().st_ino != first

    document, said = objects(capsys)
    assert "second" not in {row["skill"] for row in document["objects"]}
    assert document["unfinished"] == 1 and not document["issues"]
    assert "Run harness doctor --fix first." in said
    run(capsys, "doctor", "--fix")
    document, said = objects(capsys)
    (row,) = [row for row in document["objects"] if row["skill"] == "second"]
    assert document["unfinished"] == 0 and "doctor --fix first" not in said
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


def test_doctor_looks_beside_the_folder_of_an_agent_that_is_gone(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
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


def test_the_harness_own_links_leave_nothing_behind_however_many_releases_come(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Such a link is only a name in one of our own closed releases. A list full of them hides what matters."""
    agent(home, "claude")
    folder = folders(home)["claude"]
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    for number in (1, 2, 3):
        pin = release(tmp_path, str(number) * 40, f"Text of release {number}.")
        run(capsys, "doctor", "--fix")
        for name in ("example", "second"):
            assert os.readlink(folder / name) == str(store_root(pin) / "skills" / name)
        document, said = objects(capsys)
        assert (document["listed"], document["unfinished"]) == (0, 0), number
        assert not document["issues"] and "0 kept." in said
    # Neither at the place nor on the list.
    private = [path.parent for path in state_folders()[1].glob("*/receipt.json")]
    assert len(private) == 2
    for at in private:
        assert os.listdir(at / "backups") == os.listdir(at / "kept") == []
    assert {row["state"] for row in doctor(capsys)[1]} == {"ok"}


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
    assert live.lstat().st_ino == mine and objects(capsys)[0]["objects"] == []
    assert moved(capsys, live.parent, "--take")[0] == 0
    (row,) = objects(capsys)[0]["objects"]
    assert (row["skill"], row["why"]) == ("second", "take")
    # A Mac cannot prove that it is the same one, and says so.
    assert row["kind"].partition(" (not proven")[0] == "link"
    assert place(row["place"], live.parent).lstat().st_ino == mine
