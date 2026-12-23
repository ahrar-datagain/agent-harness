"""On a machine with a release two commands write in an agent's folder, the repair and the move, and one rule tells them apart.

Who else would write there, or would decide by another rule, is refused.
"""

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, get_args

import pytest

import harness_cli
from harness_cli import skills as authoring
from harness_core import paths
from harness_core.skills import bundle, move, ownership, placements

from . import test_release_placements as shared
from .test_onboarding import agent
from .test_release_placements import (
    REV_A,
    REV_B,
    doctor,
    dying,
    folders,
    from_checkout,
    release,
    row,
    run,
    state_folders,
    store_root,
    surface,
)

home = shared.home

RELEASE = "Text of the installed release."
LATER = "Text of the next release."

# --- one rule -----------------------------------------------------------------------------------------------------

# What can stand in a place, and whether that is anything at all.
KINDS = {
    "checkout_link": True,
    "release_link": True,
    "other_link": True,
    "copy": True,
    "directory": True,
    "other": True,
    "missing": False,
}
# What the checkout's record says of an object, where the release's says nothing of it.
BY_CHECKOUT = {
    "current": "move",
    "equal_unproven": "move",
    "invalid": "nobody",
    "none": "person",
    "identity_changed": "person",
    "pending": "person",
}
# What the release's record says of it. It is asked first.
BY_RELEASE: dict[str, str | dict[str, str]] = {
    "current": "repair",
    "equal_unproven": "repair",
    "pending": "repair",
    "invalid": "nobody",
    "none": BY_CHECKOUT,
    "identity_changed": BY_CHECKOUT,
}


@dataclass(frozen=True)
class Case:
    kind: str
    record: str
    release_record: str

    @property
    def writer(self) -> str:
        """The decision, written down here a second time and in another form than the code's."""
        if not KINDS[self.kind]:
            return "nobody" if self.release_record == "invalid" else "repair"
        said = BY_RELEASE[self.release_record]
        return said if isinstance(said, str) else said[self.record]

    def row(self) -> placements.Placement:
        text = "/tree/skills/second" if self.kind.endswith("_link") else None
        return placements.Placement(
            home=0,
            skill="second",
            kind=cast(placements.Kind, self.kind),
            target=Path(text) if text else None,
            resolves_to=None,
            release_id=None,
            match="differs",
            reason=None,
            record=cast(placements.Record, self.record),
            record_reason="skill_receipt_invalid" if self.record == "invalid" else None,
            receipt=None,
            text=text,
            release_record=cast(placements.Record, self.release_record),
            release_reason="skill_receipt_invalid"
            if self.release_record == "invalid"
            else None,
        )


def every_case() -> Iterator[Case]:
    for kind, record, release_record in product(KINDS, BY_CHECKOUT, BY_RELEASE):
        yield Case(kind, record, release_record)


def test_a_new_kind_of_object_or_record_is_decided_before_it_is_used() -> None:
    """A word that the code learns and this file does not know fails here, until somebody decides who writes there."""
    for decided, words in (
        (KINDS, placements.Kind),
        (BY_CHECKOUT, placements.Record),
        (BY_RELEASE, placements.Record),
    ):
        assert set(decided) == set(get_args(words.__value__))
    assert {case.writer for case in every_case()} == set(
        get_args(placements.Writer.__value__)
    )


def test_one_writer_and_no_other_acts_on_every_combination_of_records_and_object() -> (
    None
):
    left_alone: Callable[..., Any] = getattr(authoring, "_left_alone")
    refuses: Callable[..., str | None] = getattr(move, "_Run").refuses
    ways = {name: f"harness skills move --{name}" for name in ("move", "copy", "take")}
    asked = 0
    for case in every_case():
        asked += 1
        listed = case.row()
        assert listed.writer == case.writer, case
        note = left_alone(listed, ways)
        if case.writer in ("move", "person"):
            # Doctor, install and onboard leave it, and name the step that settles it.
            assert note is not None, case
            if case.writer == "person":
                assert ("--take" in note.fix) == (case.kind != "other"), case
            else:
                assert any(ways[step] in note.fix for step in ("move", "copy")), case
        else:
            # A repair acts there, or the row itself names the file that cannot be read.
            unread = case.writer == "nobody" and case.release_record != "invalid"
            assert (note is not None) == unread, case
        if case.writer == "repair":
            continue
        # What the move does there, by itself and with a person's word.
        stood = ownership.Identity("link", os.geteuid(), 1, 1, "/tree", None)
        for take in (None, "link"):
            run_of = SimpleNamespace(
                spec=SimpleNamespace(skills={"second": ()}),
                accept_links=True,
                take=take,
            )
            why = refuses(
                run_of, Path("/no/such/second"), stood, case.writer, case.record
            )
            acts = case.writer == "move" or (case.writer == "person" and bool(take))
            assert (why is None) == acts, (case, take, why)
    # Every combination that can be, and not a handful of them.
    assert asked == len(KINDS) * len(BY_CHECKOUT) * len(BY_RELEASE)


def placed_again_from_a_checkout(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> tuple[Path, ownership.Destination]:
    """A release's link is deleted by hand, and a build that knows no release puts one to a checkout there."""
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    link = folders(home)["claude"] / "second"
    link.unlink()
    launcher = home / ".local/bin/harness"
    leads = os.readlink(launcher)
    launcher.unlink()
    run(capsys, "skills", "install")
    launcher.symlink_to(leads)
    assert os.readlink(link) == str(tmp_path / "checkout/skills/second")
    path = link.parent.resolve() / link.name
    return link, ownership.Destination(path, state_folders()[0], path, None, "link")


def test_a_checkout_link_in_the_place_of_a_release_link_is_the_moves(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The release's record names something gone. The checkout's names this link, so doctor and move agree on it."""
    link, _ = placed_again_from_a_checkout(home, tmp_path, capsys)
    _, rows = doctor(capsys, "doctor", "--fix")
    line = row(rows, "Claude Code / second")
    assert line["state"] == "you" and "It links into a checkout" in line["message"]
    assert "--accept-links" in line["next"] and "--take" not in line["next"]
    code, _, _ = run(
        capsys, "skills", "move", "--accept-links", "--home", f"claude={link.parent}"
    )
    assert code == 0 and RELEASE in (link / "SKILL.md").read_text()


def test_a_place_whose_checkout_record_cannot_be_read_is_nobodys(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    link, dest = placed_again_from_a_checkout(home, tmp_path, capsys)
    dest.receipt.write_text("{")
    before = surface(link.parent)
    _, rows = doctor(capsys, "doctor", "--fix")
    assert (
        "Cannot read the installation record"
        in row(rows, "Claude Code / second")["message"]
    )
    only = ("--home", f"claude={link.parent}", "--skill", "second")
    for word in ("--accept-links", "--take"):
        code, out, _ = run(capsys, "skills", "move", word, *only)
        assert code == 3 and "[skill_receipt_invalid]" in out, word
        assert surface(link.parent) == before


# --- only where it has looked ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("stop", [True, False], ids=["stopped", "moved"])
@pytest.mark.parametrize("home_is", ["unreadable_once", "link_to_nothing"])
@pytest.mark.parametrize("writer", [["skills", "install"], ["doctor", "--fix"]])
def test_a_repair_writes_nothing_in_a_folder_that_it_could_not_list(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    writer: list[str],
    home_is: str,
    stop: bool,
) -> None:
    """Without a row nobody has said whose a place is. That is no permission to write there."""
    agent(home, "claude")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["claude"]
    link, only = folder / "second", ("--home", f"claude={folder}", "--skill", "second")
    first = link.lstat().st_ino

    with monkeypatch.context() as patch:
        if stop:
            dying(patch)
        # The command answers any end of its own with an exit code.
        code = run(capsys, "skills", "move", "--accept-links", *only)[0]
        assert (code == 0) != stop
    records = state_folders()[1]
    before, held = surface(folder), surface(records)
    aside = home / "aside"
    real, failed = os.stat, 0

    def failing(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        """One look at the folder fails, and everything after it works again. Doctor looks three times."""
        nonlocal failed
        if path == folder and (writer[0] == "doctor" or not failed):
            failed += 1
            raise OSError(5, "read error")
        return real(path, *args, **kwargs)

    if home_is == "link_to_nothing":
        folder.rename(aside)
        folder.symlink_to(tmp_path / "volume/skills")
    with monkeypatch.context() as patch:
        if home_is == "unreadable_once":
            patch.setattr(os, "stat", failing)
        code, out, _ = run(capsys, *writer)
    assert code == 3 and bool(failed) == (home_is == "unreadable_once"), out
    assert "could not be read, so nothing is written there." in out
    assert not (tmp_path / "volume").exists()
    if home_is == "link_to_nothing":
        # Nothing took its place, so it can come back.
        folder.unlink()
        aside.rename(folder)
    assert surface(folder) == before and surface(records) == held
    # Read again, a stopped one is ended by what is there: nothing had been exchanged.
    run(capsys, "doctor", "--fix")
    assert (link.lstat().st_ino == first) == stop


@pytest.mark.parametrize("came", ["installed", "moved", "stopped"])
def test_a_folder_that_is_gone_is_made_again_and_the_renamed_one_is_left(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    came: str,
) -> None:
    """The agent is set up and has no skills folder, so it gets one, also after a move that had stopped in the old one."""
    agent(home, "claude")
    if came != "installed":
        from_checkout(capsys)
    release(tmp_path, REV_A)
    folder, aside = folders(home)["claude"], home / "aside"
    if came == "installed":
        assert run(capsys, "skills", "install")[0] == 0
    else:
        with monkeypatch.context() as patch:
            if came == "stopped":
                dying(patch)
            run(capsys, "skills", "move", "--accept-links", "--all")
    before = relative(folder)
    folder.rename(aside)
    run(capsys, "doctor", "--fix")
    assert relative(aside) == before
    assert RELEASE in (folder / "second/SKILL.md").read_text()
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


def relative(root: Path) -> dict[str, tuple[object, ...]]:
    """Each link and folder of an agent's folder, by its name in it."""
    return {
        path.name: (path.is_symlink(), path.lstat().st_ino) for path in root.iterdir()
    }


# --- no third writer ----------------------------------------------------------------------------------------------


def low_level(pin: str, folder: Path, *more: str) -> list[list[str]]:
    """Both spellings of the low-level repair, as somebody would type them for one agent."""
    given = ("--release-root", str(store_root(pin)), "--pin", pin)
    where = ("--home", f"claude={folder}", *more)
    return [
        ["skills", "repair", *given, *where],
        ["skills", "check", "--repair", *given, *where],
    ]


@pytest.mark.parametrize("stop", [True, False], ids=["stopped", "moved"])
@pytest.mark.parametrize("records", ["default", "release", "elsewhere"])
def test_the_low_level_repair_touches_nothing_on_a_machine_with_a_release(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    stop: bool,
    records: str,
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    folder = folders(home)["claude"]
    link, only = folder / "second", ("--home", f"claude={folder}", "--skill", "second")
    first = link.lstat().st_ino

    with monkeypatch.context() as patch:
        if stop:
            dying(patch)
        code = run(capsys, "skills", "move", "--accept-links", *only)[0]
        assert (code == 0) != stop
    before = surface(home)
    state = {
        "default": [],
        "release": ["--state-dir", str(state_folders()[1])],
        "elsewhere": ["--state-dir", str(tmp_path / "other-state")],
    }[records]
    for argv in low_level(pin, folder, *state):
        code, out, err = run(capsys, *argv)
        assert (code, out) == (3, ""), argv
        assert "[skill_repair_managed]" in err and "Nothing was changed." in err
        assert "harness doctor --fix" in err and "harness skills move" in err
        assert surface(home) == before and not (tmp_path / "other-state").exists()
    assert (link.lstat().st_ino == first) == stop


def test_no_option_of_the_low_level_repair_makes_a_personal_link_the_releases(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A link into the store that no record names is somebody's own, whatever root is approved on the command line."""
    agent(home, "claude")
    pin = release(tmp_path, REV_A)
    store = store_root(pin).parent
    own = store / "personal/skills/second"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("my work")
    folder = folders(home)["claude"]
    folder.mkdir(parents=True)
    link = folder / "second"
    link.symlink_to(own)
    before = surface(home)
    for argv in low_level(pin, folder, "--releases-root", str(store)):
        assert run(capsys, *argv)[0] == 3
        assert surface(home) == before and link.resolve() == own
    # Reading is still for everybody.
    given = ("--release-root", str(store_root(pin)), "--pin", pin)
    code, out, _ = run(
        capsys, "skills", "check", *given, "--home", f"claude={folder}", "--json"
    )
    assert code == 3 and '"rows"' in out and surface(home) == before


# --- the release is read behind the lock --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "late"),
    [
        (["skills", "install"], (authoring, "release_homes")),
        (["doctor", "--fix"], (authoring, "release_homes")),
        (["skills", "move", "--accept-links", "--all"], (move, "run")),
    ],
)
def test_a_run_that_waited_never_puts_an_earlier_release_back(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    late: tuple[Any, str],
) -> None:
    """It chose its release, waited, and another run brought everything to the next one meanwhile."""
    agent(home, "claude")
    agent(home, "codex")
    moving = argv[1] == "move"
    if moving:
        from_checkout(capsys)
    release(tmp_path, REV_A)
    if not moving:
        assert run(capsys, "skills", "install")[0] == 0
        (folders(home)["codex"] / "second").unlink()
    module, name = late
    real = getattr(module, name)
    calls = 0

    def delayed(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        writes = kwargs.get("repair", True)
        calls += bool(writes)
        if writes and calls == 1:
            release(tmp_path, REV_B, LATER)
            harness_cli.main(["skills", "install"])
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, delayed)
    code, out, _ = run(capsys, *argv)
    assert calls >= 1 and code in (0, 3), out
    for folder in (folders(home)["claude"], folders(home)["codex"]):
        assert LATER in (folder / "second/SKILL.md").read_text(), out
    config = paths.resolve()
    held = ownership.records(config.skill_release_records_dir).values()
    assert {item.release_id for item in held} == {bundle.source(config)[0].release_id}
