"""A folder that ever stood in an agent's folder is never deleted: it is moved, whole, and its new place is said.

An agent or an editor can write in such a folder, and can have it open, up to
the last moment. So no check of its text made before can allow its removal.
"""

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from harness_core.skills import install, ownership, placing, swap

from . import test_release_placements as shared
from .test_onboarding import agent
from .test_release_placements import (
    REV_A,
    REV_B,
    folders,
    from_checkout,
    needs_copy,
    release,
    run,
    state_folders,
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
@pytest.mark.parametrize("how", ["edited", "open_folder"])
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
@pytest.mark.parametrize("writer", ["install", "onboard"])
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


def objects(capsys: pytest.CaptureFixture[str]) -> tuple[dict[str, Any], str]:
    """What the list says to a program and to a person."""
    code, out, _ = run(capsys, "skills", "inventory", "--kept", "--json")
    said = run(capsys, "skills", "inventory", "--kept")
    assert code == said[0] == 0
    return json.loads(out), said[1]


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


@pytest.mark.parametrize("volume", ["same"])
@pytest.mark.parametrize("what", ["folder", "link"])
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
