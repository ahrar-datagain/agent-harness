"""`harness skills move`: the one command that changes where an existing placement comes from.

Every home here is a scratch folder with a scratch launcher. Nothing in the
user's own home is read except, in the last test, the installed launcher, which
is only executed against the scratch home.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

import harness_cli
from harness_cli import skills as authoring
from harness_core import files, skills
from harness_core.skills import move, ownership

from . import test_release_placements as shared
from .test_onboarding import agent
from .test_release_placements import (
    CLAUDE,
    GO_ON,
    MOVE,
    REV_A,
    REV_B,
    SYSTEMS,
    WRITERS,
    doctor,
    dying,
    folders,
    from_checkout,
    manage,
    needs_copy,
    older,
    on,
    real_launcher,
    release,
    row,
    run,
    state_folders,
    store_root,
    surface,
)

# The scratch home with its checkout: the same fixture those tests use.
home = shared.home

SETTLED = "moved to the installed release. Agents read"


def put_back(
    capsys: pytest.CaptureFixture[str], home: Path, *only: str
) -> list[tuple[str, str]]:
    """Go back by hand as the page says, for all on the list that ever stood somewhere, and say what that was."""
    out = run(capsys, "skills", "inventory", "--kept", "--json")[1]
    stood = [
        item
        for item in json.loads(out)["objects"]
        if item["why"] != "prepared" and (not only or item["skill"] in only)
    ]
    for item in stood:
        kept = Path(item["place"]).expanduser()
        live = Path(os.path.expandvars(item["stood"]))
        live.rename(home / f"aside-{kept.name}")
        kept.rename(live)
    return sorted((item["skill"], item["why"]) for item in stood)


def receipts(
    folder: Path, name: str
) -> tuple[ownership.Destination, ownership.Destination]:
    old_records, new_records, _ = state_folders()
    path = folder.resolve() / name
    return (
        ownership.Destination(path, old_records, path, None, "link"),
        ownership.Destination(path, new_records, path, None, "link"),
    )


def test_move_needs_an_installed_release_with_a_usable_bundle(
    home: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    watched = (home / ".claude", *state_folders()[:2])
    before = surface(*watched)
    for flags in ([], ["--dry-run"]):
        code, out, err = run(capsys, "skills", "move", *flags)
        assert (code, out) == (3, "")
        assert (
            "This machine has no installed release, so there is nothing to move to."
            in err
        )

    manage(REV_A)
    for flags in ([], ["--dry-run"]):
        code, out, err = run(capsys, "skills", "move", *flags)
        assert (code, out) == (3, "")
        assert "carries no skill bundle." in err and "[skill_bundle_unrecorded]" in err
    assert surface(*watched) == before


UNCHOSEN = (
    "A move that writes must be told where. Pass --home PROVIDER=DIR for one agent's skills "
    "folder, or --all for every discovered folder. Nothing was changed. [skill_move_unchosen]"
)


@pytest.mark.parametrize("flags", [[], ["--skill", "second"], ["--json"]])
def test_a_move_that_writes_is_refused_until_it_is_told_where(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    """A forgotten option must not be able to change every agent's folder in one run."""
    agent(home, "claude")
    agent(home, "codex")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    new_records = state_folders()[1]
    before = surface(home)

    code, out, err = run(capsys, "skills", "move", *flags)
    assert (code, out) == (3, "")
    assert err.strip() == UNCHOSEN
    # Refused before anything is locked or made: no lock, no record folder, no other state.
    assert not new_records.exists() and not (new_records / move.LOCK).exists()
    assert surface(home) == before


def test_all_takes_every_discovered_folder_and_cannot_be_given_with_a_folder(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    agent(home, "codex")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    homes = folders(home)
    before = surface(home)

    # Both at once says two different things. Nothing is done.
    for extra in ([], ["--dry-run"]):
        code, out, err = run(
            capsys, "skills", "move", "--all", "--home", f"x={homes['claude']}", *extra
        )
        assert (code, out) == (2, "")
        assert "--home PROVIDER=DIR | --all" in err and "[skill_usage]" in err
    assert surface(home) == before

    # A preview needs neither and lists every folder. With --all it is the same preview.
    code, listed, _ = run(capsys, "skills", "move", "--accept-links", "--dry-run")
    assert code == 0 and "Claude Code / second" in listed and "Codex / second" in listed
    assert (
        run(capsys, "skills", "move", "--accept-links", "--dry-run", "--all")[1]
        == listed
    )
    assert surface(home) == before

    code, out, err = run(capsys, "skills", "move", "--accept-links", "--all")
    assert (code, err) == (0, "") and out.count(SETTLED) == 4
    for folder in (homes["claude"], homes["codex"]):
        assert os.readlink(folder / "second") == str(store_root(pin) / "skills/second")
    # Typed twice it finds nothing more to do.
    code, out, _ = run(capsys, "skills", "move", "--accept-links", "--all")
    assert (code, out) == (0, "No placement to move.\n")


def test_a_run_for_one_folder_leaves_every_other_folder_and_its_records_as_they_were(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    agent(home, "codex")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    homes = folders(home)
    named = homes["claude"]
    others = [
        homes["codex"],
        *([homes["antigravity"]] if sys.platform == "linux" else []),
    ]
    for folder in others:
        assert sorted(path.name for path in folder.iterdir()) == ["example", "second"]
    # The unnamed folders, and for each placement in them its record folder in
    # both places, whether or not it exists.
    kept = [
        *others,
        *(
            record.private
            for folder in others
            for name in ("example", "second")
            for record in receipts(folder, name)
        ),
    ]
    before = surface(*kept)
    assert before
    named_before = surface(named)

    only = ["--home", f"claude={named}"]
    for changed in (True, False):
        code, out, err = run(capsys, "skills", "move", "--accept-links", *only)
        # Byte for byte and inode for inode.
        assert surface(*kept) == before
        assert (code, err) == (0, ""), out
        assert "Codex" not in out and "Antigravity" not in out
        assert (surface(named) != named_before) == changed
        named_before = surface(named)
    # Only the named folder's placements have a record from a release.
    made = {path.name for path in state_folders()[1].iterdir() if path.is_dir()}
    assert made == {receipts(named, name)[1].key for name in ("example", "second")}


def test_a_preview_says_what_each_placement_would_get_and_changes_nothing(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    before = surface(home / ".claude", home / ".gemini", *state_folders()[:2])

    code, out, err = run(capsys, "skills", "move", "--accept-links", "--dry-run")
    assert (code, err) == (0, "")
    assert "Claude Code / example  would move to the installed release" in out
    assert "Claude Code / second  would move to the installed release" in out
    if sys.platform == "linux":
        assert (
            "Antigravity / example  would move to the installed release. "
            "Agents read the same files."
        ) in out
        assert "Antigravity / second  would move to the installed release" in out
    assert "Nothing was changed." in out
    assert surface(home / ".claude", home / ".gemini", *state_folders()[:2]) == before

    code, out, _ = run(
        capsys, "skills", "move", "--accept-links", "--dry-run", "--json"
    )
    document = json.loads(out)
    assert code == 0 and document["schema"] == "agent-harness/skill-move/1"
    assert document["dry_run"] is True
    assert {(step["action"], step["kept"]) for step in document["steps"]} == {
        ("would_move", None)
    }
    assert surface(home / ".claude", home / ".gemini", *state_folders()[:2]) == before


def test_a_moved_placement_is_in_order_everywhere_and_holds_nobody_up(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A, "Text of the checkout, edited after the release.")
    folder = folders(home)["claude"]
    link = folder / "second"
    old, new = receipts(folder, "second")
    recorded = surface(old.private)
    only = ("--accept-links", "--home", f"claude={folder}", "--skill", "second")

    code, out, err = run(capsys, "skills", "move", *only)
    assert (code, err) == (0, "") and "example" not in out
    kept = json.loads(run(capsys, "skills", "inventory", "--kept", "--json")[1])
    (item,) = kept["objects"]
    assert out.splitlines() == [
        "claude / second  moved to the installed release. Agents read the same files. "
        f"Kept, not deleted: {item['place']}.",
        "Look at the agent. What was replaced stays kept: see harness skills inventory --kept.",
    ]
    assert os.readlink(link) == str(store_root(pin) / "skills/second")
    assert surface(old.private) == recorded and new.read({}) is not None

    # Nothing is open. The next repair works on in the same folder.
    _, rows = doctor(capsys)
    moved = row(rows, "Claude Code / second")
    assert (moved["state"], moved["message"]) == (
        "ok",
        "Claude Code / second comes from the installed release.",
    )
    (folder / "example").unlink()
    run(capsys, "doctor", "--fix")
    assert os.readlink(folder / "example") == str(store_root(pin) / "skills/example")
    code, rows = doctor(capsys)
    assert code == 0 and {item["state"] for item in rows} == {"ok"}


def test_every_object_can_be_put_back_as_it_was(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    homes = folders(home)
    count = 4 if sys.platform == "linux" else 2
    watched = (homes["claude"], homes["antigravity"], state_folders()[0])
    before = surface(*watched)
    _, rows_before = doctor(capsys)

    code, out, _ = run(capsys, "skills", "move", "--accept-links", "--all")
    assert code == 0 and surface(*watched) != before
    assert out.count("Kept, not deleted: ") == len(put_back(capsys, home)) == count
    # Inode for inode: the same links and the same folders, and the same checkout records.
    assert surface(*watched) == before
    assert doctor(capsys)[1] == rows_before
    # No repair undoes that.
    code, _ = doctor(capsys, "doctor", "--fix")
    assert code == 3 and surface(*watched) == before
    # And everything can be moved again.
    code, out, _ = run(capsys, "skills", "move", "--accept-links", "--all")
    assert code == 0 and out.count(SETTLED) == count


@SYSTEMS
def test_what_no_record_names_is_left_with_the_command_that_settles_it(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    system: str,
) -> None:
    on(system, monkeypatch)
    agent(home, "claude")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    folder = folders(home)["claude"]
    # The user's own folder under a shipped name: nothing records it.
    (folder / "second").unlink()
    receipts(folder, "second")[0].forget()
    (folder / "second").mkdir()
    (folder / "second/SKILL.md").write_text("my own\n")
    (folder / "second/notes.md").write_text("more of my own\n")
    before = surface(folder / "second")
    take = f"{MOVE} --take {CLAUDE} --skill second"
    settles = f"See what it is with {take} --dry-run. To give its place to the release, run {take}."

    # The option for links does not reach it, and neither does a repair.
    code, out, _ = run(capsys, "skills", "move", "--accept-links", "--all")
    assert code == 3
    assert f"Claude Code / example  {SETTLED}" in out
    assert (
        "Claude Code / second  left as it is. No installation record proves it is the harness's own. "
        f"{settles} [skill_move_unproven]"
    ) in out
    for writer in WRITERS:
        assert run(capsys, *writer)[0] == 3
    left = row(doctor(capsys)[1], "Claude Code / second")
    assert (left["state"], left["next"]) == ("you", settles)
    assert surface(folder / "second") == before

    # Pasted as it stands: first the look, then the word.
    argv = [os.path.expandvars(word) for word in shlex.split(take)[1:]]
    code, out, _ = run(capsys, *argv, "--dry-run")
    assert code == 0 and surface(folder / "second") == before
    assert (
        "claude-code / second  would move to the installed release. "
        "Agents read other text: it holds more entries than the release [skill_tree_entries]. "
        "A folder stands there. Compare $HOME/.claude/skills/second with "
    ) in out
    code, out, _ = run(capsys, *argv)
    assert code == 0 and "A folder stood there. Compare " in out
    assert os.readlink(folder / "second") == str(store_root(pin) / "skills/second")
    assert put_back(capsys, home, "second") == [("second", "take")]
    assert surface(folder / "second") == before

    code, out, _ = run(capsys, *argv)
    (kept,) = re.findall(r"Kept, not deleted: (\S+)\.\n", out)
    place = Path(kept).expanduser()
    assert (place / "notes.md").read_text() == "more of my own\n"
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


@pytest.mark.parametrize(
    "flags",
    [
        ["--all"],
        ["--all", "--skill", "second"],
        ["--home", "a=/one"],
        ["--home", "a=/one", "--home", "b=/two", "--skill", "second"],
        ["--home", "a=/one", "--skill", "example", "--skill", "second"],
        ["--dry-run"],
    ],
)
def test_a_take_without_one_folder_and_one_skill_is_refused(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    before = surface(home)
    code, out, err = run(capsys, "skills", "move", "--take", *flags)
    assert (code, out) == (3, "") and "[skill_take_unchosen]" in err
    assert surface(home) == before


def test_links_wait_for_the_word_that_they_are_the_harness_own(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    # The checkout and the release hold the same text for one skill and not for the other.
    release(tmp_path, REV_A)
    before = surface(home / ".claude", state_folders()[0])
    for flags in (["--dry-run"], ["--all"]):
        code, out, err = run(capsys, "skills", "move", *flags)
        assert (code, err) == (3, "")
        for name in ("example", "second"):
            assert (
                f"Claude Code / {name}  left as it is. It equals its record, but a link's record "
                f"cannot prove it is the same link. To move it, run {GO_ON}. "
                "[skill_move_link]"
            ) in out
    assert surface(home / ".claude", state_folders()[0]) == before

    code, out, _ = run(capsys, "skills", "move", "--accept-links", "--dry-run")
    assert code == 0
    assert (
        "Claude Code / example  would move to the installed release. Agents read the same files."
        in out
    )
    assert (
        "Claude Code / second  would move to the installed release. Agents read other text: "
        in out
    )


def test_the_command_a_line_gives_can_be_pasted_as_it_is(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A line that leaves something for a person ends with a command that settles it."""
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)

    def typed(text: str) -> list[str]:
        """The first command of a line, read the way a shell reads it."""
        (command,) = re.findall(r"harness skills move[^.]*?\"[^\"]+\"", text)[:1]
        return [os.path.expandvars(word) for word in shlex.split(command)[1:]]

    def nexts() -> list[str]:
        return [
            item["next"] for item in doctor(capsys)[1] if item["code"] == "skills.link"
        ]

    # Every placement is a checkout's: one line each. The command of each is run once.
    given = {tuple(typed(text)) for text in nexts()}
    assert len(given) == (2 if sys.platform == "linux" else 1)
    for argv in given:
        assert run(capsys, *argv)[0] == 0, argv
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


def test_a_folder_the_shell_could_misread_or_a_private_word_is_left_for_the_reader(
    home: Path,
) -> None:
    def screened(text: str) -> str:
        return text.replace("somebody", "<redacted>")

    def told(folder: Path, provider: str = "Claude Code") -> str:
        return authoring._ways(skills.Home(provider, folder), screened)["copy"]  # pyright: ignore[reportPrivateUsage]

    copy = f"{MOVE} {CLAUDE}"
    assert told(home / ".claude/skills") == copy
    assert told(home / "with space/skills") == copy.replace(".claude", "with space")
    for folder in (
        home / "a$b/skills",
        home / 'a"b/skills',
        home / "a`b/skills",
        Path("/elsewhere/skills"),
    ):
        assert told(folder) == f"{MOVE} --home PROVIDER=DIR"
    # A word that is shown nowhere else is not shown in the command either.
    assert told(home / "somebody/skills").endswith("--home PROVIDER=DIR")
    assert told(home / ".claude/skills", "somebody").endswith("--home PROVIDER=DIR")


def test_an_agents_folder_that_cannot_be_read_is_not_a_folder_with_nothing_in_it(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["claude"]
    folder.chmod(0o000)
    try:
        for flags in (["--dry-run"], []):
            code, out, _ = run(
                capsys, "skills", "move", "--accept-links", "--all", *flags
            )
            assert code == 3
            assert (
                "Claude Code  could not be read, so nothing in this agent's folder was looked at. "
                "[skill_tree_unreadable]"
            ) in out
            assert "No placement" not in out
        code, out, _ = run(
            capsys, "skills", "move", "--accept-links", "--all", "--json"
        )
        assert code == 3 and json.loads(out)["unread"] == [
            {"home": 0, "provider": "Claude Code", "reason": "skill_tree_unreadable"}
        ]
    finally:
        folder.chmod(0o755)
    # A folder named by hand that is not there is a slip of the hand, not an empty folder.
    code, out, _ = run(
        capsys, "skills", "move", "--dry-run", "--home", f"claude={home / 'no-such'}"
    )
    assert code == 3 and "[skill_home_missing]" in out


def test_placements_that_were_moved_follow_the_next_release_without_a_word(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """After the move, an ordinary repair leads every placement on: no option and no person."""
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    homes = folders(home)
    assert run(capsys, "skills", "move", "--accept-links", "--all")[0] == 0
    assert all(item["state"] == "ok" for item in doctor(capsys)[1])
    # No record of a link can prove that it is the same link, and none is asked to.
    listed = json.loads(run(capsys, "skills", "inventory", "--json")[1])["placements"]
    assert {
        item["release_receipt"]["state"]
        for item in listed
        if item["kind"] == "release_link"
    } == {"equal_unproven"}

    for revision, writer in zip((REV_B, "c" * 40), (["doctor", "--fix"], ["onboard"])):
        pin = release(tmp_path, revision, f"Text of release {revision[0]}.")
        assert doctor(capsys)[0] == 3
        run(capsys, *writer)
        for name in ("example", "second"):
            assert os.readlink(homes["claude"] / name) == str(
                store_root(pin) / "skills" / name
            )
            if sys.platform == "linux":
                assert (homes["antigravity"] / name / "SKILL.md").read_bytes() == (
                    store_root(pin) / "skills" / name / "SKILL.md"
                ).read_bytes()
        assert all(item["state"] == "ok" for item in doctor(capsys)[1])


@needs_copy
def test_one_copy_replaced_by_hand_does_not_hold_the_others_back(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its old record names an earlier release for good. It says nothing about the folder any more."""
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    folder = folders(home)["antigravity"]
    (folder / "example").rename(home / "aside")
    (folder / "example").mkdir()
    (folder / "example/SKILL.md").write_text("edited and copied in by hand\n")
    for revision in (REV_B, "c" * 40):
        pin = release(tmp_path, revision, f"Text of release {revision[0]}.")
        run(capsys, "doctor", "--fix")
        assert (folder / "second/SKILL.md").read_bytes() == (
            store_root(pin) / "skills/second/SKILL.md"
        ).read_bytes()
        rows = doctor(capsys)[1]
        assert row(rows, "Antigravity / second")["state"] == "ok"
        assert "no record proves" in row(rows, "Antigravity / example")["message"]
    assert (folder / "example/SKILL.md").read_text() == "edited and copied in by hand\n"


def test_a_name_that_matches_no_placement_is_said_so(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    code, out, err = run(capsys, "skills", "move", "--all", "--skill", "no-such-skill")
    assert (code, out) == (3, "")
    assert "No placement of no-such-skill was found in the chosen folders." in err
    assert not state_folders()[1].exists()


@needs_copy
def test_a_placement_keeps_its_kind_whatever_the_home_option_says(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agent(home, "agy")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    # The option names a folder and no kind. A copy must stay a copy for this agent.
    code, out, _ = run(capsys, "skills", "move", "--home", f"x={folder}")
    assert code == 0 and out.count(SETTLED) == 2
    for name in ("example", "second"):
        assert (folder / name).is_dir() and not (folder / name).is_symlink()
        assert (folder / name / "SKILL.md").read_bytes() == (
            store_root(pin) / "skills" / name / "SKILL.md"
        ).read_bytes()
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}

    # The same holds for an ordinary repair that is given the folder by hand.
    (folder / "second/SKILL.md").write_text("edited in the home\n")
    code, out, _ = run(capsys, "skills", "install", "--home", f"x={folder}")
    assert code == 0 and "x / second  installed" in out
    assert (folder / "second").is_dir() and not (folder / "second").is_symlink()


@pytest.mark.parametrize("which", ["checkout", "release"])
def test_a_move_names_the_record_that_it_cannot_read(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    only = ("--all", "--skill", "second")
    old, new = receipts(folders(home)["claude"], "second")
    if which == "release":
        assert run(capsys, "skills", "move", "--accept-links", *only)[0] == 0
    damaged = new if which == "release" else old
    damaged.receipt.write_text("{")
    code, out, _ = run(capsys, "skills", "move", "--accept-links", *only)
    records = "skills-release" if which == "release" else "skills"
    assert code == 3
    assert (
        "Claude Code / second  left alone. Cannot read the installation record "
        f"~/.local/state/agent-harness/{records}/{new.key}/receipt.json. "
        "If its permissions are not 0600, set them to that and run the same command again. "
        "Otherwise delete that file and run harness doctor for the next step. [skill_receipt_invalid]"
    ) in out


def test_every_way_to_the_moves_lock_starts_at_a_command_a_person_types() -> None:
    """By search over the source. A hook must never take the lock or wait on it.

    A new caller makes this fail, and whoever adds it has to show that no hook
    reaches it.
    """
    packages = Path(harness_cli.__file__).resolve().parents[3]
    sources = {
        str(path.relative_to(packages)): path.read_text()
        for path in packages.glob("*/src/**/*.py")
    }

    def users(needle: str) -> list[str]:
        return sorted(name for name, text in sources.items() if needle in text)

    cli = "harness-cli/src/harness_cli"
    # The move itself, and a repair around its read and its check.
    assert users("door(records") == [
        f"{cli}/skills.py",
        "harness-core/src/harness_core/skills/move.py",
    ]
    assert users("move.run(") == [f"{cli}/skills.py"]
    # A repair is reached from `skills install`, and from onboard and doctor --fix.
    assert users("release_homes(") == [f"{cli}/onboarding.py", f"{cli}/skills.py"]
    assert users(".rows(repair=True)") == [f"{cli}/onboarding.py"]
    # Those two are started by the command table and by nothing else.
    assert (
        users("onboard_main")
        == users("doctor_main")
        == [
            f"{cli}/__init__.py",
            f"{cli}/onboarding.py",
        ]
    )


def holding_the_lock(tmp_path: Path) -> subprocess.Popen[str]:
    """Another process that holds the move's lock until its input closes."""
    lock = state_folders()[1] / move.LOCK
    files.ensure_private_dir(lock.parent)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from harness_core import files\n"
            "with files.exclusive_lock(sys.argv[1]):\n"
            "    print('held', flush=True)\n"
            "    sys.stdin.read()\n",
            str(lock),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
    return holder


def test_while_a_move_runs_reads_return_and_writers_give_up_having_written_nothing(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    agent(home, "codex")
    monkeypatch.setattr(move, "LOCK_WAIT_S", 0.3)
    holder = holding_the_lock(tmp_path)
    try:
        watched = (home / ".claude", home / ".agents", state_folders()[0])
        before = surface(*watched)
        # Reads take no lock: each returns with its usual rows.
        code, rows = doctor(capsys)
        assert code == 3 and row(rows, "Codex / second")["state"] == "fix"
        code, out, _ = run(capsys, "skills", "install", "--dry-run")
        assert code == 3 and "Codex / second  would install" in out
        assert run(capsys, "skills", "inventory")[0] == 0
        assert run(capsys, "skills", "move", "--accept-links", "--dry-run")[0] == 0

        # Writers wait their short while and then say why they did nothing.
        code, out, err = run(capsys, "skills", "install")
        assert (code, out) == (1, "") and "[state_lock_busy]" in err
        assert "Another skills move or repair is running." in err
        code, out, err = run(capsys, "skills", "move", "--accept-links", "--all")
        assert (code, out) == (1, "") and "[state_lock_busy]" in err
        for command, flags in (("onboard", ()), ("doctor", ("--fix",))):
            code, rows = doctor(capsys, command, *flags)
            busy = [item for item in rows if item["code"] == "skills.busy"]
            assert code != 0 and len(busy) == 1
            assert busy[0]["message"] == "Another skills move or repair is running."
        assert surface(*watched) == before
        assert not ownership.records(state_folders()[1])
    finally:
        assert holder.stdin is not None and holder.stdout is not None
        holder.stdin.close()
        holder.wait(30)
        holder.stdout.close()
    assert run(capsys, "skills", "move", "--accept-links", "--all")[0] == 0


def killed_move(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, *, after: bool
) -> None:
    """A move of everything that dies at its first exchange, before it or right after it."""
    with monkeypatch.context() as patch:
        dying(patch, after=after)
        code = harness_cli.main(["skills", "move", "--accept-links", "--all"])
        assert code not in (0, 3)
    capsys.readouterr()


@pytest.mark.skipif(
    sys.platform != "linux", reason="Needs a copy home as well as a link home."
)
@pytest.mark.parametrize("at", ["before_the_exchange", "after_the_exchange", "moved"])
def test_the_installed_older_build_changes_nothing_at_any_stop_of_a_move(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    at: str,
) -> None:
    launcher = real_launcher()
    if launcher is None:
        pytest.skip("No managed installed build on this machine.")
    if older(launcher, tmp_path, "skills", "move", "--help")[0] == 0:
        pytest.skip("The installed build already knows the move.")
    agent(home, "claude")
    agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    if at == "moved":
        assert run(capsys, "skills", "move", "--accept-links", "--all")[0] == 0
    else:
        killed_move(capsys, monkeypatch, after=at == "after_the_exchange")

    # The older build knows no scratch launcher: under this home it sees a plain machine.
    (home / ".local/bin/harness").unlink()
    homes = folders(home)
    watched = (homes["claude"], homes["antigravity"], *state_folders()[:2])
    before = surface(*watched)
    for argv in (
        ("skills", "install", "--dry-run"),
        ("skills", "install"),
        ("onboard",),
        ("doctor", "--fix"),
    ):
        code, out = older(launcher, tmp_path, *argv)
        assert code in (0, 3), out
        assert surface(*watched) == before, (argv, out)


@pytest.mark.skipif(sys.platform != "linux", reason="Runs the installed build.")
def test_a_link_the_older_build_points_elsewhere_after_a_stopped_move_is_judged_afresh(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the exchange the link is still the older build's own, and it may place it from another checkout."""
    launcher = real_launcher()
    if launcher is None:
        pytest.skip("No managed installed build on this machine.")
    if older(launcher, tmp_path, "skills", "move", "--help")[0] == 0:
        pytest.skip("The installed build already knows the move.")
    agent(home, "claude")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    killed_move(capsys, monkeypatch, after=False)

    scratch_launcher = home / ".local/bin/harness"
    leads = os.readlink(scratch_launcher)
    scratch_launcher.unlink()
    shutil.copytree(tmp_path / "checkout", tmp_path / "other")
    code, out = older(launcher, tmp_path, "skills", "install", checkout="other")
    assert code == 0, out
    scratch_launcher.symlink_to(leads)
    folder = folders(home)["claude"]
    placed = {link.name: os.readlink(link) for link in folder.iterdir()}
    assert {Path(text).parents[1] for text in placed.values()} == {tmp_path / "other"}

    # A repair ends what was begun and leaves the link: its checkout's record names it.
    before = surface(folder)
    run(capsys, "doctor", "--fix")
    assert surface(folder) == before
    code, out, _ = run(capsys, "skills", "move", "--accept-links", "--all")
    assert code == 0 and out.count(SETTLED) == len(placed)
    # What the stopped run had prepared is listed too, and as what it is: it never stood in the folder.
    listed = run(capsys, "skills", "inventory", "--kept")[1]
    assert listed.count("prepared by a command that was interrupted") == 1
    assert listed.count("It was meant for ") == 1
    assert put_back(capsys, home) == [(name, "move") for name in sorted(placed)]
    assert surface(folder) == before


@pytest.mark.parametrize("checkout_record", ["readable", "damaged"])
def test_after_a_move_that_was_stopped_the_checkouts_record_says_whose_a_placement_is(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    checkout_record: str,
) -> None:
    """The run that ends the stopped one has to say what the next look says, and not call it nobody's."""
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    for number in (1, 2) if sys.platform == "linux" else (1,):
        with monkeypatch.context() as patch:
            dying(patch, number=number)
            code = harness_cli.main(["skills", "move", "--accept-links", "--all"])
            assert code not in (0, 3)
    for held in ownership.records(state_folders()[1]).values():
        if checkout_record == "damaged" and held.pending is not None:
            record = state_folders()[0] / held.destination_key / "receipt.json"
            record.write_text("{")
    capsys.readouterr()

    said = run(capsys, "skills", "install")[1].splitlines()
    code = "skill_receipt_invalid" if checkout_record == "damaged" else "skill_checkout"
    left = [line for line in said if "left as it is" in line or "receipt" in line]
    assert (
        left and "--take" not in "".join(left) and "skill_unproven" not in "".join(left)
    )
    assert any(f"[{code}" in line for line in left), left


def edited_checkout(tmp_path: Path) -> None:
    """The first skill, the same everywhere until now, gets another text in the checkout."""
    root = tmp_path / "checkout"
    text = root / "skills/example/SKILL.md"
    text.write_text(text.read_text() + "Changed in the checkout after the move.\n")
    raw = skills.build_manifest(root, harness_version=version("harness-core"))
    (root / "skills/manifest.json").write_bytes(raw)


@needs_copy
@pytest.mark.parametrize("build", ["installed", "same_code"])
def test_an_older_build_never_replaces_a_moved_copy_that_equalled_the_release(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], build: str
) -> None:
    """It reads only the checkout's records. After a move none of them may name what stands there."""
    launcher = real_launcher()
    if build == "installed":
        if launcher is None:
            pytest.skip("No managed installed build on this machine.")
        if older(launcher, tmp_path, "skills", "move", "--help")[0] == 0:
            pytest.skip("The installed build already knows the move.")
    agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    live, only = folder / "example", ("--home", f"agy={folder}", "--skill", "example")
    first = live.stat().st_ino
    assert run(capsys, "skills", "move", *only)[0] == 0
    before = surface(folder)
    edited_checkout(tmp_path)

    # The older build knows no scratch launcher: under this home it sees a plain machine.
    scratch = home / ".local/bin/harness"
    leads = os.readlink(scratch)
    scratch.unlink()
    if build == "installed" and launcher is not None:
        for argv in (("doctor", "--fix"), ("skills", "install")):
            _, out = older(launcher, tmp_path, *argv)
            assert "Changed in the checkout" not in (live / "SKILL.md").read_text(), out
    else:
        for argv in (("doctor", "--fix"), ("skills", "install")):
            run(capsys, *argv)
    assert surface(folder) == before
    scratch.symlink_to(leads)
    assert put_back(capsys, home) == [("example", "move")]
    assert live.stat().st_ino == first


@needs_copy
def test_a_folder_that_was_put_back_stays_a_persons_own_through_the_next_release(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Also where the folder held exactly the release's files, so that nothing seemed to change."""
    agent(home, "agy")
    pin = release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    live, only = folder / "second", ("--home", f"agy={folder}", "--skill", "second")
    shutil.copytree(store_root(pin) / "skills/second", live)
    first, text = live.stat().st_ino, (live / "SKILL.md").read_text()

    # The bundle cannot be written in, and so neither can a copy of it by hand.
    for more in (["--dry-run"], []):
        code, out, _ = run(capsys, "skills", "move", "--take", *only, *more)
        assert code == 3 and "[skill_folder_closed]" in out
        assert "Give that folder write permission yourself." in out
    live.chmod(0o755)
    code, out, _ = run(capsys, "skills", "move", "--take", *only, "--dry-run")
    assert code == 0 and "Agents read the same files. A folder stands there." in out
    assert run(capsys, "skills", "move", "--take", *only)[0] == 0
    assert put_back(capsys, home) == [("second", "take")]
    assert live.stat().st_ino == first

    release(tmp_path, REV_B, "Text of the next release.")
    code, rows = doctor(capsys, "doctor", "--fix")
    assert code == 3 and row(rows, "Antigravity / second")["state"] == "you"
    assert live.stat().st_ino == first and (live / "SKILL.md").read_text() == text
