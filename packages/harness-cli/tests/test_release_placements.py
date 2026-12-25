"""Install, onboard and doctor on a machine with an installed release: skills come from its bundle.

Every home here is a scratch folder. A scratch launcher and release record make
the machine a managed one, exactly as the selector reads it.
"""

import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest

import harness_cli
from harness_cli import skills as authoring
from harness_cli.discovery import discover
from harness_core import files, paths, skills
from harness_core.skills import bundle, ownership, placing, swap

from .test_onboarding import agent, program
from .test_skills_inventory import watched

needs_copy = pytest.mark.skipif(
    sys.platform != "linux",
    reason="Antigravity gets copies only on Linux, where a folder's identity can be proven.",
)
REV_A, REV_B = "a" * 40, "b" * 40
MOVE = "harness skills move"
# The forms of the move as a line about one of Claude Code's placements gives them.
CLAUDE = '--home "claude-code=$HOME/.claude/skills"'
GO_ON = f"{MOVE} --accept-links {CLAUDE}"
WRITERS = [["skills", "install"], ["onboard"], ["doctor", "--fix"]]


def tree_at(
    root: Path, note: str, names: tuple[str, ...] = ("example", "second")
) -> str:
    """A skills tree whose second skill carries ``note``. The first is the same everywhere."""
    for name in names:
        skill = root / "skills" / name
        skill.mkdir(parents=True, exist_ok=True)
        text = note if name == "second" else "The same in every release."
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Check an example.\n---\n# {name}\n\n{text}\n"
        )
    raw = skills.build_manifest(root, harness_version=version("harness-core"))
    (root / "skills/manifest.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def manage(revision: str | None) -> None:
    """Give the scratch home a managed launcher whose record names ``revision``."""
    config = paths.resolve()
    prefix = config.data / "runtime" / ("1" * 40)
    binary = prefix / "bin/harness"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.touch(mode=0o755)
    launcher = config.home / ".local/bin/harness"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not launcher.is_symlink():
        launcher.symlink_to(binary)
    record = {} if revision is None else {"installed_revision": revision}
    files.atomic_write(prefix / "release.json", json.dumps(record).encode())


def release(
    tmp_path: Path,
    revision: str,
    note: str = "Text of the installed release.",
    names: tuple[str, ...] = ("example", "second"),
) -> str:
    """Publish a bundle for ``revision`` and make it the installed release."""
    export = tmp_path / f"export-{revision[:4]}"
    pin = tree_at(export, note, names)
    bundle.emit(export, bundle.Store.of(paths.resolve()), revision=revision, pin=pin)
    manage(revision)
    return pin


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch home with stub agents, and a checkout whose skills differ from any release."""
    base = tmp_path / "home"
    (base / "bin").mkdir(parents=True)
    for key in os.environ.copy():
        if key.startswith(("XDG_", "GIT_")) or key in (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "T3CODE_HOME",
            "HARNESS_CHECKOUT",
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setenv("PATH", str(base / "bin"))
    program(
        base / "bin",
        "git",
        'test "$GIT_OPTIONAL_LOCKS" = 0 && test "$GIT_NO_LAZY_FETCH" = 1 || exit 2',
    )
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / "packages/harness-cli").mkdir(parents=True)
    (root / "packages/harness-core").mkdir()
    (root / "pyproject.toml").touch()
    tree_at(root, "Text of the checkout, edited after the release.")
    monkeypatch.chdir(root)
    return base


class Killed(BaseException):
    """The process ends here, and no handler gets to say anything."""


def dying(patch: pytest.MonkeyPatch, *, after: bool = False, number: int = 1) -> None:
    """The process is gone at its exchange of this number, just before it or just after it.

    A command answers any end of its own with an exit code, and that is neither 0 nor 3.
    """
    made = 0

    def publish(*args: Any) -> None:
        nonlocal made
        made += 1
        if made < number or after:
            swap.publish(*args)
        if made == number:
            raise Killed

    def nothing(*args: object) -> None:
        """What is gone takes nothing back."""

    patch.setattr(placing, "publish", publish)
    patch.setattr(placing, "_withdraw", nothing)


# The line a command prints has to work on the system it runs on. A Mac gives no
# folder a proven identity, and every agent there gets links.
SYSTEMS = pytest.mark.parametrize("system", ["this one", "a Mac"])


def on(system: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if system == "a Mac":
        monkeypatch.setattr(ownership, "sys", SimpleNamespace(platform="darwin"))


def folders(home: Path) -> dict[str, Path]:
    return {
        "claude": home / ".claude/skills",
        "codex": home / ".agents/skills",
        "antigravity": home / ".gemini/config/skills",
    }


def surface(*roots: Path) -> dict[str, object]:
    """Every link target and file content under the roots: what a write would disturb."""
    found: dict[str, object] = {}
    for root in roots:
        for path in sorted(root.rglob("*")) if root.exists() else []:
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                found[str(path)] = ("link", os.readlink(path), info.st_ino)
            elif stat.S_ISREG(info.st_mode):
                found[str(path)] = ("file", path.read_bytes(), info.st_ino)
            else:
                found[str(path)] = ("folder", info.st_ino)
    return found


def state_folders() -> tuple[Path, Path, Path]:
    config = paths.resolve()
    return config.skills_dir, config.skill_release_records_dir, config.data


def doctor(
    capsys: pytest.CaptureFixture[str], command: str = "doctor", *flags: str
) -> tuple[int, list[dict[str, Any]]]:
    code = harness_cli.main([command, "--json", *flags])
    out, _ = capsys.readouterr()
    data = json.loads(out)
    assert data["exit_code"] == code
    return code, [row for row in data["checks"] if row["section"] == "skills"]


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = harness_cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def row(rows: list[dict[str, Any]], label: str) -> dict[str, Any]:
    (found,) = [item for item in rows if item["message"].startswith(label)]
    return found


def store_root(pin: str) -> Path:
    return bundle.Store.of(paths.resolve()).root(pin)


def deleted(pin: str) -> None:
    """Delete a published bundle as the page says: with the permission first."""
    root = store_root(pin)
    for path in (root, *root.rglob("*")):
        path.chmod(path.stat().st_mode | stat.S_IWUSR)
    shutil.rmtree(root)


def damaged(pin: str) -> None:
    """Change one file of a published bundle, the way only its owner can: with the permission first."""
    path = store_root(pin) / "skills/second/SKILL.md"
    path.chmod(0o644)
    path.write_bytes(path.read_bytes()[::-1])


def from_checkout(capsys: pytest.CaptureFixture[str]) -> None:
    """Place every skill the way an unmanaged machine does: from the checkout."""
    assert run(capsys, "skills", "install")[0] == 0


def test_without_an_installed_release_the_checkout_is_the_source_as_before(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    code, out, _ = run(capsys, "skills", "install")
    assert code == 0 and "Claude Code / second  installed" in out
    assert (
        folders(home)["claude"] / "second"
    ).resolve() == Path.cwd() / "skills/second"
    _, rows = doctor(capsys)
    assert "immediately live" in row(rows, "Claude Code / second")["message"]
    assert not paths.resolve().skill_release_records_dir.exists()


@pytest.mark.parametrize("writer", WRITERS)
def test_a_missing_placement_is_created_from_the_bundle(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], writer: list[str]
) -> None:
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    pin = release(tmp_path, REV_A)
    old_records, new_records, _ = state_folders()
    before = surface(home / ".claude", home / ".gemini", old_records, new_records)

    code, rows = doctor(capsys)
    missing = row(rows, "Claude Code / second")
    assert (code, missing["state"]) == (3, "fix")
    assert missing["message"] == "Claude Code / second is missing."
    assert missing["next"] == "Run harness doctor --fix."
    code, out, _ = run(capsys, "skills", "install", "--dry-run")
    assert code == 0 and "Claude Code / second  would install" in out
    # Reading changed nothing, in the homes or in either folder of records.
    assert (
        surface(home / ".claude", home / ".gemini", old_records, new_records) == before
    )

    run(capsys, *writer)
    link = folders(home)["claude"] / "second"
    assert os.readlink(link) == str(store_root(pin) / "skills/second")
    assert "installed release" in (link / "SKILL.md").read_text()
    if sys.platform == "linux":
        copy = folders(home)["antigravity"] / "second"
        assert copy.is_dir() and not copy.is_symlink()
        assert (copy / "SKILL.md").read_bytes() == (link / "SKILL.md").read_bytes()
    # The receipts are in the folder an older build never reads.
    assert len(ownership.records(new_records)) == (4 if sys.platform == "linux" else 2)
    assert not ownership.records(old_records)

    code, rows = doctor(capsys)
    placed = row(rows, "Claude Code / second")
    assert (placed["state"], placed["message"]) == (
        "ok",
        "Claude Code / second comes from the installed release.",
    )
    assert all(item["state"] == "ok" for item in rows), rows
    code, out, _ = run(capsys, "skills", "install")
    assert code == 0 and "Claude Code / second  already installed" in out
    assert f"Skills come from the installed release {REV_A[:12]}." in out


def test_after_an_installation_one_command_brings_the_skills_and_touches_nothing_else(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Three versions came in one day, and the links of two skills still led to the text of the day before."""
    agent(home, "claude")
    agent(home, "codex")
    release(tmp_path, REV_A)
    run(capsys, "skills", "install")
    own = folders(home)["claude"] / "example"
    own.unlink()
    own.mkdir()
    (own / "SKILL.md").write_text("Somebody's own.")
    others = [home / ".codex/hooks.json", home / ".claude/settings.json"]
    for file in others:
        file.parent.mkdir(exist_ok=True)
        file.write_text('{"hooks": {"Stop": []}}')
    before = [(file.read_bytes(), file.stat().st_ino) for file in others]

    pin = release(tmp_path, REV_B, "Text of the next release.")
    link = folders(home)["claude"] / "second"
    code, out, _ = run(capsys, "skills", "install", "--dry-run")
    assert code == 3 and "3 would be placed, 0 were there already, 1 left" in out
    assert "Text of the installed release." in (link / "SKILL.md").read_text()
    code, out, _ = run(capsys, "skills", "install")
    assert (
        code == 3 and "3 placed now, 0 were there already, 1 left as they are." in out
    )
    assert os.readlink(link) == str(store_root(pin) / "skills/second")
    assert (own / "SKILL.md").read_text() == "Somebody's own."
    code, out, _ = run(capsys, "skills", "install")
    assert "0 placed now, 3 were there already, 1 left as they are." in out
    assert [(file.read_bytes(), file.stat().st_ino) for file in others] == before


def test_a_skill_that_is_placed_although_something_came_in_between_counts_as_placed(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    run(capsys, "skills", "install")
    pin = release(tmp_path, REV_B, "Text of the next release.")
    link = folders(home)["claude"] / "second"
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "SKILL.md").write_text("Somebody's own.")

    def arrive(stage: Path, destination: Path, *kinds: Any) -> None:
        if destination == link:
            link.unlink()
            theirs.rename(link)
        swap.publish(stage, destination, *kinds)

    with monkeypatch.context() as patch:
        patch.setattr(placing, "publish", arrive)
        code, out, _ = run(capsys, "skills", "install")
    assert code == 3 and "[skill_kept_unexpected]" in out
    assert os.readlink(link) == str(store_root(pin) / "skills/second")
    assert "2 placed now, 0 were there already, 0 left as they are." in out
    code, out, _ = run(capsys, "skills", "install")
    assert code == 0 and "0 placed now, 2 were there already, 0 left" in out


def test_links_that_a_script_has_bent_follow_again_once_a_person_has_said_so(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A script led the links of each release to the next one by itself. No record fits them, so nothing follows any more."""
    agent(home, "claude")
    release(tmp_path, REV_A)
    run(capsys, "skills", "install")
    pin = release(tmp_path, REV_B, "Text of the next release.")
    folder = folders(home)["claude"]
    for name in ("example", "second"):
        (folder / name).unlink()
        (folder / name).symlink_to(store_root(pin) / "skills" / name)
    newest = release(tmp_path, "c" * 40, "Text of the newest release.")
    code, out, _ = run(capsys, "skills", "install")
    assert code == 3 and "0 placed now, 0 were there already, 2 left" in out
    assert "next release" in (folder / "second/SKILL.md").read_text()

    for name in ("example", "second"):
        only = ("--home", f"claude={folder}", "--skill", name)
        assert run(capsys, "skills", "move", "--take", *only, "--dry-run")[0] == 0
        code, out, _ = run(capsys, "skills", "move", "--take", *only)
        assert code == 0 and "Kept, not deleted" in out
        assert os.readlink(folder / name) == str(store_root(newest) / "skills" / name)
    code, out, _ = run(capsys, "skills", "install")
    assert code == 0 and "0 placed now, 2 were there already, 0 left" in out
    last = release(tmp_path, "d" * 40, "Text of the last release.")
    code, out, _ = run(capsys, "skills", "install")
    assert code == 0 and "2 placed now, 0 were there already, 0 left" in out
    assert os.readlink(folder / "second") == str(store_root(last) / "skills/second")


@pytest.mark.parametrize(
    ("state", "code_name", "sentence"),
    [
        ("no_bundle", "skill_bundle_unrecorded", "carries no skill bundle."),
        ("damaged", "skill_file_changed", "fails its check."),
        ("no_revision", "installed_revision_unavailable", "cannot be read."),
        ("runtime_gone", "runtime_unreadable", "cannot be read."),
    ],
)
def test_an_installed_release_without_a_usable_bundle_is_read_but_never_written_from(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    state: str,
    code_name: str,
    sentence: str,
) -> None:
    agent(home, "claude")
    if state == "no_bundle":
        manage(REV_A)
    else:
        pin = release(tmp_path, REV_A)
        if state == "damaged":
            damaged(pin)
        elif state == "runtime_gone":
            # What an upgrade passes through: the launcher still points into the runtime.
            shutil.rmtree(paths.resolve().data / "runtime" / ("1" * 40))
        else:
            manage(None)
    watched = (home / ".claude", *state_folders()[:2])
    before = surface(*watched)

    code, rows = doctor(capsys)
    (only,) = rows
    assert (code, only["code"], only["state"]) == (3, "skills.no_bundle", "you")
    assert only["message"].endswith(sentence)
    if state == "no_bundle":
        assert only["message"] == (
            f"The installed release {REV_A[:12]} carries no skill bundle."
        )
        assert (
            f"harness skills bundle --release-root CLEAN_TREE --revision {REV_A}"
            in (only["next"])
        )
    for dry in ([], ["--dry-run"]):
        code, out, err = run(capsys, "skills", "install", *dry)
        assert (code, out) == (3, "")
        assert sentence in err and f"[{code_name}]" in err
    for command, flags in (("onboard", ()), ("doctor", ("--fix",))):
        code, rows = doctor(capsys, command, *flags)
        assert code == 3 and [item["code"] for item in rows] == ["skills.no_bundle"]
    # Not even from the checkout, which is right there and valid.
    assert surface(*watched) == before
    assert not folders(home)["claude"].exists()


def test_release_root_is_refused_on_a_machine_with_an_installed_release(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    code, out, err = run(capsys, "skills", "install", "--release-root", str(Path.cwd()))
    assert (code, out) == (3, "")
    assert "never from a checkout" in err and "[skill_release_only]" in err
    assert str(tmp_path) not in err
    assert not folders(home)["claude"].exists()


@pytest.mark.parametrize("writer", WRITERS)
def test_a_placement_made_from_a_checkout_is_reported_and_left_as_it_is(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], writer: list[str]
) -> None:
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    # Now a release is installed, and a third agent is set up after it.
    pin = release(tmp_path, REV_A, "Text of the checkout, edited after the release.")
    agent(home, "codex")
    homes = folders(home)
    old_records, new_records, _ = state_folders()
    before = surface(homes["claude"], homes["antigravity"], old_records)

    code, rows = doctor(capsys)
    link = row(rows, "Claude Code / second")
    assert (code, link["state"]) == (3, "you")
    assert link["message"] == (
        "Claude Code / second  left as it is. It links into a checkout, "
        "so saved edits there reach agents at once."
    )
    assert link["next"] == f"Move it to the installed release with {GO_ON}."
    if sys.platform == "linux":
        copy = row(rows, "Antigravity / second")
        assert copy["state"] == "you" and copy["message"] == (
            "Antigravity / second  left as it is. It is a copy made from a checkout "
            "that matches the installed release."
        )
    assert row(rows, "Codex / second")["state"] == "fix"

    code, out, _ = run(capsys, *writer)
    assert code == 3
    if writer == ["skills", "install"]:
        assert (
            f"Move it to the installed release with {GO_ON}. [skill_checkout_link]"
            in out
        )
        assert "Codex / second  installed" in out
    # Only the empty home was written. Each existing placement kept its source.
    assert surface(homes["claude"], homes["antigravity"], old_records) == before
    assert (homes["claude"] / "second").resolve() == Path.cwd() / "skills/second"
    assert os.readlink(homes["codex"] / "second") == str(
        store_root(pin) / "skills/second"
    )
    assert {record.skill for record in ownership.records(new_records).values()} == {
        "example",
        "second",
    }
    assert len(ownership.records(new_records)) == 2

    # The checkout moves on and then loses a skill: the rows say what an agent now gets.
    if sys.platform == "linux":
        (homes["antigravity"] / "second/SKILL.md").write_text("edited in the home\n")
    shutil.rmtree(Path.cwd() / "skills/second")
    _, rows = doctor(capsys)
    assert row(rows, "Claude Code / second")["message"] == (
        "Claude Code / second  left as it is. It links into a checkout that is gone, "
        "so agents cannot load it."
    )
    if sys.platform == "linux":
        assert row(rows, "Antigravity / second")["message"].endswith(
            "a copy made from a checkout that differs from the installed release."
        )
    run(capsys, *writer)
    assert not (homes["claude"] / "second").exists()
    assert (homes["claude"] / "second").is_symlink()
    # A checkout that can no longer be told as one: the old receipt still names the link.
    shutil.rmtree(Path.cwd() / ".git")
    _, rows = doctor(capsys)
    assert (
        "links into a checkout that is gone"
        in row(rows, "Claude Code / second")["message"]
    )


def test_a_moved_placement_with_a_leftover_checkout_record_is_in_order(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    old_records = state_folders()[0]
    link = folders(home)["claude"] / "second"
    # The state the move leaves if it stops after its new receipt: a release link
    # with a current receipt, and the old receipt still there.
    link.unlink()
    assert (
        run(capsys, "skills", "install")[0] == 3
    )  # the other link is still a checkout's
    assert os.readlink(link) == str(store_root(pin) / "skills/second")
    leftover = surface(old_records)

    _, rows = doctor(capsys)
    assert row(rows, "Claude Code / second")["state"] == "ok"
    for writer in WRITERS:
        run(capsys, *writer)
    assert surface(old_records) == leftover
    code, out, _ = run(capsys, "skills", "inventory")
    assert code == 0
    (line,) = [text for text in out.splitlines() if text.startswith("  second")]
    assert (
        "release record matches but cannot prove it is the same link, for this release; "
        "checkout record names another object" in line
    )


@pytest.mark.parametrize("writer", WRITERS)
def test_a_move_that_stopped_half_way_blocks_every_write_in_that_home(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    writer: list[str],
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    pin = release(tmp_path, REV_A)
    agent(home, "codex")
    homes = folders(home)
    old_records, new_records, _ = state_folders()
    # What a move leaves when it stops before its exchange: an unfinished receipt
    # in the release folder that names the checkout link as the object to replace.
    target = homes["claude"].resolve() / "second"
    new = ownership.Destination(target, new_records, target, None, "link")
    first = target.lstat().st_ino

    with monkeypatch.context() as patch:
        dying(patch)
        code = harness_cli.main(
            ["skills", "move", "--accept-links", "--all", "--skill", "second"]
        )
        assert code not in (0, 3)
    capsys.readouterr()
    held = new.read({})
    assert held is not None and held.pending is not None
    # A placement that needs work in the same home.
    (homes["claude"] / "example").unlink()
    recorded = surface(old_records)

    stopped = row(doctor(capsys)[1], "Claude Code / second")
    assert stopped["state"] == "fix", stopped
    assert run(capsys, *writer)[0] == 3
    # It ends what was begun, by what is there: the checkout's link, and nothing exchanged.
    assert target.lstat().st_ino == first and surface(old_records) == recorded
    assert new.read({}) is None
    left_line = row(doctor(capsys)[1], "Claude Code / second")
    assert (left_line["state"], left_line["next"]) == (
        "you",
        f"Move it to the installed release with {GO_ON}.",
    )
    # Its neighbour and another home are not held up by it.
    for link in (homes["claude"] / "example", homes["codex"] / "second"):
        assert os.readlink(link) == str(store_root(pin) / "skills" / link.name)


@needs_copy
@pytest.mark.parametrize("writer", WRITERS)
def test_a_release_copy_that_drifted_is_put_back_and_the_edit_kept_aside(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], writer: list[str]
) -> None:
    agent(home, "agy")
    pin = release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    copy = folders(home)["antigravity"] / "second/SKILL.md"
    copy.write_text("edited in the home\n")

    code, rows = doctor(capsys)
    drifted = row(rows, "Antigravity / second")
    assert (code, drifted["state"]) == (3, "fix")
    assert drifted["message"] == "Antigravity / second is in need of repair."
    run(capsys, *writer)
    assert (
        copy.read_bytes() == (store_root(pin) / "skills/second/SKILL.md").read_bytes()
    )
    backups = list(state_folders()[1].glob("*/backups/*/SKILL.md"))
    assert [path.read_text() for path in backups] == ["edited in the home\n"]
    assert all(item["state"] == "ok" for item in doctor(capsys)[1])


@pytest.mark.parametrize("writer", WRITERS)
def test_a_release_link_whose_bundle_is_gone_is_linked_to_the_installed_one(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], writer: list[str]
) -> None:
    agent(home, "claude")
    first = release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    second = release(tmp_path, REV_B, "Text of the next release.")
    deleted(first)
    link = folders(home)["claude"] / "second"

    code, rows = doctor(capsys)
    broken = row(rows, "Claude Code / second")
    assert (code, broken["state"]) == (3, "fix")
    run(capsys, *writer)
    assert os.readlink(link) == str(store_root(second) / "skills/second")


@pytest.mark.parametrize("writer", WRITERS)
@pytest.mark.parametrize("leads", ["no bundle", "gone", "this bundle"])
def test_a_link_nobody_recorded_is_left_alone_wherever_it_leads(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    writer: list[str],
    leads: str,
) -> None:
    """That a link leads into the store does not make it the harness's own. Only its record does."""
    agent(home, "claude")
    pin = release(tmp_path, REV_A)
    folder = folders(home)["claude"]
    folder.mkdir(parents=True)
    store = bundle.Store.of(paths.resolve())
    target = {
        "no bundle": store.releases / "personal/skills/second",
        "gone": store.releases / ("0" * 64) / "skills/second",
        "this bundle": store.root(pin) / "skills/second",
    }[leads]
    if leads == "no bundle":
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text("Somebody's own text.\n")
    link = folder / "second"
    link.symlink_to(target)
    before = surface(folder)

    code, rows = doctor(capsys)
    own = row(rows, "Claude Code / second")
    assert (code, own["state"]) == (3, "you")
    assert "no record proves is the harness's own" in own["message"]
    code, _, _ = run(capsys, *writer)
    assert code == 3
    assert {path: seen for path, seen in surface(folder).items() if path in before} == (
        before
    )
    # Its neighbour, which nobody placed, was created.
    assert os.readlink(folder / "example") == str(store.root(pin) / "skills/example")


@pytest.mark.parametrize("writer", WRITERS)
def test_installing_the_next_release_moves_release_placements_to_its_bundle(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], writer: list[str]
) -> None:
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    first = release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    homes = folders(home)
    unchanged = (
        (homes["antigravity"] / "example").stat().st_ino
        if sys.platform == "linux"
        else None
    )
    second = release(tmp_path, REV_B, "Text of the next release.")
    assert first != second

    code, rows = doctor(capsys)
    assert code == 3
    # One digest names the whole bundle, so every link follows, changed skill or not.
    assert row(rows, "Claude Code / example")["state"] == "fix"
    assert row(rows, "Claude Code / second")["state"] == "fix"
    if sys.platform == "linux":
        assert row(rows, "Antigravity / example")["state"] == "ok"
        assert row(rows, "Antigravity / second")["state"] == "fix"

    run(capsys, *writer)
    for name in ("example", "second"):
        assert os.readlink(homes["claude"] / name) == str(
            store_root(second) / "skills" / name
        )
    assert "next release" in (homes["claude"] / "second/SKILL.md").read_text()
    if sys.platform == "linux":
        assert "next release" in (homes["antigravity"] / "second/SKILL.md").read_text()
        # The copy of the unchanged skill was not replaced, only recorded again.
        assert (homes["antigravity"] / "example").stat().st_ino == unchanged
    receipts = ownership.records(state_folders()[1]).values()
    assert {record.release_id for record in receipts} == {second}
    assert all(item["state"] == "ok" for item in doctor(capsys)[1])
    # The earlier bundle is still there: nothing deletes a bundle.
    assert store_root(first).is_dir()


def test_homes_on_different_earlier_releases_each_follow_to_the_installed_one(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    agent(home, "codex")
    release(tmp_path, REV_B, "Text of the next release.")
    codex = folders(home)["codex"]
    assert run(capsys, "skills", "install", "--home", f"Codex={codex}")[0] == 0
    third = release(tmp_path, "c" * 40, "Text of a third release.")

    code, out, _ = run(capsys, "skills", "install")
    assert code == 0 and out.count("  installed") == 4
    for folder in (folders(home)["claude"], codex):
        assert os.readlink(folder / "second") == str(
            store_root(third) / "skills/second"
        )

    # One home may hold records of two earlier releases. Each placement follows by its own:
    # every record there says that the harness placed this very object from a release.
    fourth = release(tmp_path, "d" * 40, "Text of a fourth release.")
    records = state_folders()[1]
    target = codex.resolve() / "second"
    dest = ownership.Destination(target, records, target, None, "link")
    held = dest.read({})
    assert held is not None
    dest.save(replace(held, release_id="e" * 64))
    code, out, _ = run(capsys, "skills", "install")
    assert code == 0 and out.count("  installed") == 4
    assert os.readlink(codex / "second") == str(store_root(fourth) / "skills/second")


THREE = ("example", "second", "third")


def dropped_and_shipped_again(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release(tmp_path, REV_A, "First.", THREE)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Second.")
    assert run(capsys, "skills", "install")[0] == 3


def moved_under_two_releases(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".local/bin/harness").unlink(missing_ok=True)
    from_checkout(capsys)
    move = ("skills", "move", "--accept-links", "--all")
    release(tmp_path, REV_A, "First.")
    assert run(capsys, *move, "--skill", "example")[0] == 0
    release(tmp_path, REV_B, "Second.")
    assert run(capsys, *move)[0] == 0


def stopped_between_two_placements(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release(tmp_path, REV_A, "First.", THREE)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Second.", THREE)
    stop_at_exchange(2)
    capsys.readouterr()


def stop_at_exchange(number: int) -> None:
    """A repair that is stopped right before its exchange of this number."""
    with pytest.MonkeyPatch.context() as patch:
        dying(patch, number=number)
        assert harness_cli.main(["skills", "install"]) not in (0, 3)


@pytest.mark.parametrize(
    "came",
    [
        dropped_and_shipped_again,
        moved_under_two_releases,
        stopped_between_two_placements,
    ],
)
def test_a_folder_with_placements_of_two_earlier_releases_follows_to_the_installed_one(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    came: Callable[[Path, Path, pytest.CaptureFixture[str]], None],
) -> None:
    """Two of these three ways there need no interruption at all."""
    agent(home, "claude")
    came(home, tmp_path, capsys)
    records = ownership.records(state_folders()[1]).values()
    assert len({record.release_id for record in records}) == 2
    third = release(tmp_path, "c" * 40, "Third.", THREE)
    # Doctor says that a repair settles them, and then one does.
    said = {item["next"] for item in doctor(capsys)[1]}
    assert said == {"Run harness doctor --fix."}
    assert {item["state"] for item in doctor(capsys, "doctor", "--fix")[1]} == {"ok"}
    for name in THREE:
        assert os.readlink(folders(home)["claude"] / name) == str(
            store_root(third) / "skills" / name
        )


def left(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """The one line about a placement that `doctor --fix` leaves for a person."""
    (line,) = [
        item
        for item in doctor(capsys, "doctor", "--fix")[1]
        if item["state"] != "ok" and item["code"] in ("skills.link", "skills.retired")
    ]
    assert line["state"] == "you" and line["next"]
    return line


def take(
    line: dict[str, Any], capsys: pytest.CaptureFixture[str], option: str = "--take"
) -> None:
    """Do what the line says as a person would: paste its last command."""
    command = line["next"].rpartition("run ")[2].rstrip(".")
    assert command.startswith(f"harness skills move {option} ")
    argv = [os.path.expandvars(word) for word in shlex.split(command)[1:]]
    assert run(capsys, *argv)[0] == 0


@SYSTEMS
@pytest.mark.parametrize("next_release", [False, True])
def test_the_line_for_an_interrupted_placement_that_was_replaced_settles_it(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    next_release: bool,
    system: str,
) -> None:
    on(system, monkeypatch)
    agent(home, "claude")
    release(tmp_path, REV_A, "First.")
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Second.")
    link = folders(home)["claude"] / "example"
    # Stopped right after its exchange.
    with mock.patch.object(placing, "settle", side_effect=Killed):
        assert harness_cli.main(["skills", "install"]) not in (0, 3)
    capsys.readouterr()
    link.unlink()
    link.mkdir()
    (link / "SKILL.md").write_text("my own\n")
    if next_release:
        release(tmp_path, "c" * 40, "Third.")

    # A look says that a repair goes on from here. It does, and says what is left.
    said = row(doctor(capsys)[1], "Claude Code / example")
    assert (said["state"], said["message"].partition("  ")[2], said["next"]) == (
        "fix",
        "left as it is. An installation from the release was interrupted here, "
        "and its place holds something else now.",
        "Run harness doctor --fix. It ends the installation and names the next step.",
    )
    line = left(capsys)
    assert "A folder stands there that no record proves" in line["message"]
    assert (link / "SKILL.md").read_text() == "my own\n"
    take(line, capsys)
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


@pytest.mark.parametrize("next_release", [False, True])
def test_the_line_for_an_interrupted_placement_whose_record_was_changed_settles_it(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], next_release: bool
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A, "First.")
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Second.")
    stop_at_exchange(1)
    capsys.readouterr()
    if next_release:
        release(tmp_path, "c" * 40, "Third.")
    # Edited by hand, so that nothing can be told from it.
    (record,) = [
        path
        for path in state_folders()[1].glob("*/receipt.json")
        if json.loads(path.read_text())["pending"]
    ]
    broken = json.loads(record.read_text())
    record.write_text(json.dumps({**broken, "generation": 1}))
    line = left(capsys)
    found = re.fullmatch(
        r"Delete ~/(\S+/receipt\.json) and run harness doctor for the next step\.",
        line["next"],
    )
    assert found is not None
    (home / found[1]).unlink()
    take(left(capsys), capsys)
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


@needs_copy
def test_the_line_for_a_copy_without_write_permission_settles_it(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "agy")
    release(tmp_path, REV_A, "First.", THREE)
    assert run(capsys, "skills", "install")[0] == 0
    copy = folders(home)["antigravity"] / "second"
    copy.chmod(0o555)
    release(tmp_path, REV_B, "Second.", THREE)
    line = left(capsys)
    assert "Its folder has no write permission" in line["message"]
    assert "First." in (copy / "SKILL.md").read_text()
    assert stat.S_IMODE(copy.stat().st_mode) == 0o555
    assert line["next"] == (
        "Give that folder write permission yourself. Then run the same command again."
    )
    copy.chmod(0o755)
    assert {item["state"] for item in doctor(capsys, "doctor", "--fix")[1]} == {"ok"}
    assert "Second." in (copy / "SKILL.md").read_text()


@needs_copy
def test_the_line_for_a_folder_the_system_lets_nobody_change_settles_it(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "agy")
    release(tmp_path, REV_A, "First.", THREE)
    assert run(capsys, "skills", "install")[0] == 0
    folder = folders(home)["antigravity"]
    copy = folder / "second"
    folder.chmod(0o555)
    try:
        for revision, note in ((REV_B, "Second."), ("c" * 40, "Third.")):
            release(tmp_path, revision, note, THREE)
            line = left(capsys)
            assert "The system refused a step here." in line["message"]
            assert "permissions of the agent's skills folder" in line["next"]
            assert "First." in (copy / "SKILL.md").read_text()
    finally:
        folder.chmod(0o755)
    assert {item["state"] for item in doctor(capsys, "doctor", "--fix")[1]} == {"ok"}
    assert "Third." in (copy / "SKILL.md").read_text()


def test_a_placement_of_a_skill_the_release_dropped_is_reported_and_kept(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, names=("example",))
    link = folders(home)["claude"] / "second"
    target = os.readlink(link)

    for writer in WRITERS:
        run(capsys, *writer)
    code, rows = doctor(capsys)
    (retired,) = [item for item in rows if item["code"] == "skills.retired"]
    assert (code, retired["state"]) == (3, "you")
    assert retired["message"] == (
        "Claude Code / second  left as it is. It is no longer part of the installed release."
    )
    code, out, _ = run(capsys, "skills", "install")
    assert code == 3 and "Claude Code / second  left as it is." in out
    # What it says above it also counts below.
    assert "0 placed now, 1 were there already, 1 left as they are." in out
    assert "[skill_retired]" in out
    assert os.readlink(link) == target and (link / "SKILL.md").is_file()
    # The line names the step for one nobody needs, and then nothing is left to say.
    assert retired["next"].endswith("move it out of the agent's skills folder.")
    link.rename(tmp_path / "moved-out")
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}
    # Neither is there about somebody's own skill of that name.
    link.mkdir()
    (link / "SKILL.md").write_text("my own\n")
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


@needs_copy
@pytest.mark.parametrize("command", ["install", "doctor", "move"])
def test_a_volume_that_was_not_proven_in_one_run_is_asked_again_before_a_folder_is_moved(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """Other programs can take every freed number while the volume is asked. The next run asks again."""
    agent(home, "agy")
    if command == "move":
        from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["antigravity"]
    before = surface(folder)
    argv = {
        "install": ("skills", "install"),
        "doctor": ("doctor", "--fix"),
        "move": ("skills", "move", "--accept-links", "--all"),
    }[command]

    def answered(answer: bool | None) -> str:
        """What a new run says on a volume that gives this answer. It changes nothing."""

        def probe(_: Path, mode: str) -> bool | None:
            return answer

        with monkeypatch.context() as patch:
            patch.setattr(ownership, "_PROVEN", {})
            patch.setattr(ownership, "_probe_generation", probe)
            code, out, _ = run(capsys, *argv)
        assert code == (1 if command == "move" else 3) and surface(folder) == before
        return out

    again, aside = "Run the same command again", "the agent's whole skills folder aside"
    out = answered(False)
    # First what costs nothing. The other volume is only for one that says so every time.
    assert (
        0 < out.index(again) < out.index("If it says so every time") < out.index(aside)
    )
    assert "cannot exchange" not in out
    # One that has no such numbers at all is no better the next time.
    out = answered(None)
    assert again not in out and f"Put {aside}" in out

    monkeypatch.setattr(ownership, "_PROVEN", {})
    assert run(capsys, *argv)[0] in (0, 3)
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


@pytest.mark.parametrize("command", ["install", "doctor"])
def test_an_agents_home_that_is_a_link_to_a_real_folder_is_an_ordinary_one(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """Dotfiles kept elsewhere, and no skills folder yet. Only a link that leads nowhere is held for a lost volume."""
    agent(home, "claude")
    (home / "dotfiles").mkdir()
    (home / ".claude").rename(home / "dotfiles/claude")
    (home / ".claude").symlink_to(home / "dotfiles/claude")
    release(tmp_path, REV_A)
    argv = {"install": ("skills", "install"), "doctor": ("doctor", "--fix")}[command]
    assert "could not be read" not in run(capsys, "skills", "inventory")[1]
    run(capsys, *argv)
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}
    assert (home / "dotfiles/claude/skills/second/SKILL.md").is_file()


@needs_copy
@pytest.mark.parametrize("still_there", [True, False])
def test_an_installation_that_was_stopped_is_ended_also_when_the_next_release_dropped_the_skill(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], still_there: bool
) -> None:
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Text of the next release.")
    stop_at_exchange(1)
    capsys.readouterr()
    release(tmp_path, "c" * 40, names=("example",))
    live = folders(home)["antigravity"] / "second"
    if not still_there:
        live.rename(tmp_path / "moved-out")
    records = state_folders()[1]
    (key,) = [
        key for key, record in ownership.records(records).items() if record.pending
    ]
    # No row of a repair is about a skill the release has no more. The line has the command.
    code, rows = doctor(capsys, "doctor", "--fix")
    (line,) = [item for item in rows if item["state"] != "ok"]
    assert (code, line["code"]) == (3, "skills.kept")
    # An installation says it in the same words, and does not end it by itself.
    said = f"{line['message']} {line['next']} [skill_pending]\n"
    for flags in (["--dry-run"], []):
        code, out, _ = run(capsys, "skills", "install", *flags)
        assert (code, out.count(said), "ok: " in out) == (3, 1, False)
        assert ", 1 left as they are." in out
        assert ownership.records(records)[key].pending is not None
    # One for another folder has nothing to say about this one.
    (home / "elsewhere").mkdir()
    other = ("--home", f"claude={home / 'elsewhere'}")
    code, out, _ = run(capsys, "skills", "install", *other)
    assert code == 0 and "interrupted" not in out
    take(line, capsys, "--home")
    record = ownership.records(records).get(key)
    assert record is None or record.pending is None
    code, out, _ = run(capsys, "skills", "install")
    assert (code == 3) is still_there and "interrupted" not in out
    code, rows = doctor(capsys)
    left_over = [item["code"] for item in rows if item["state"] != "ok"]
    assert left_over == ["skills.retired"] * still_there
    assert live.exists() is still_there
    # What the stopped command had prepared is found, as whatever else is kept.
    out = run(capsys, "skills", "inventory", "--kept")[1]
    assert "second  folder, prepared by a command that was interrupted" in out


@pytest.mark.parametrize(
    "asked",
    [
        pytest.param(
            "_probe_generation",
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="Only Linux is asked this."
            ),
        ),
        "_probe",
    ],
)
def test_a_step_the_system_refused_while_a_volume_is_asked_is_no_answer_about_the_volume(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    asked: str,
) -> None:
    """A full disk, for one. Nobody has to move a folder for that."""
    agent(home, "claude")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Text of the next release.")
    folder = folders(home)["claude"]
    before = surface(folder)

    def full(*_: object) -> bool:
        raise OSError(28, "no space")

    with monkeypatch.context() as patch:
        module = ownership if asked == "_probe_generation" else swap
        patch.setattr(ownership, "_PROVEN", {})
        patch.setattr(swap, "_CAPABILITIES", {})
        patch.setattr(module, asked, full)
        code, out, _ = run(capsys, "doctor", "--fix")
    assert code == 3 and surface(folder) == before
    assert "The system refused a step here. Check the free space" in out
    assert "another volume" not in out
    assert run(capsys, "doctor", "--fix")[0] in (0, 3)
    assert {item["state"] for item in doctor(capsys)[1]} == {"ok"}


def test_a_machine_with_an_installed_release_needs_no_checkout_for_its_skills(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent(home, "claude")
    pin = release(tmp_path, REV_A)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    code, rows = doctor(capsys)
    assert code == 3 and row(rows, "Claude Code / second")["state"] == "fix"
    code, out, err = run(capsys, "skills", "install")
    assert (code, err) == (0, "") and "Claude Code / second  installed" in out
    assert os.readlink(folders(home)["claude"] / "second") == str(
        store_root(pin) / "skills/second"
    )
    _, rows = doctor(capsys)
    assert [item["state"] for item in rows] == ["ok", "ok"]


def test_an_unreadable_release_record_is_named_in_the_folder_it_is_in(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent(home, "claude")
    from_checkout(capsys)
    old_records, new_records, _ = state_folders()
    target = folders(home)["claude"].resolve() / "second"
    (folders(home)["claude"] / "second").unlink()
    release(tmp_path, REV_A)
    run(capsys, "skills", "install")
    new = ownership.Destination(target, new_records, target, None, "link")
    old = ownership.Destination(target, old_records, target, None, "link")
    # The same placement has a readable record left in the checkout's folder.
    assert old.receipt.is_file() and new.key == old.key
    new.receipt.write_text("{")
    where = f"~/.local/state/agent-harness/skills-release/{new.key}/receipt.json"

    code, out, _ = run(capsys, "skills", "install")
    assert code == 3
    assert (
        f"Claude Code / second  left alone. Cannot read the installation record {where}. "
        "If its permissions are not 0600, set them to that and run the same command again. "
        "Otherwise delete that file and run harness doctor for the next step. [skill_receipt_invalid]"
    ) in out
    _, rows = doctor(capsys)
    broken = row(rows, "Claude Code / second")
    assert broken["state"] == "you" and where in broken["message"]
    assert broken["next"].endswith(
        "delete that file and run harness doctor for the next step."
    )
    # Without its record nothing proves the link is the harness's own, although it
    # leads into the bundle. The other folder's record was never the one meant.
    new.receipt.unlink()
    settled = row(doctor(capsys)[1], "Claude Code / second")
    assert settled["state"] == "you" and settled["message"] == (
        "Claude Code / second  left as it is. A link stands there that no record proves "
        "is the harness's own. It holds the installed release's files."
    )
    assert old.receipt.is_file()


@pytest.mark.parametrize("writer", WRITERS)
def test_an_interrupted_placement_from_the_release_is_finished(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    writer: list[str],
) -> None:
    agent(home, "claude")
    pin = release(tmp_path, REV_A)

    stop_at_exchange(2)
    capsys.readouterr()
    link = folders(home)["claude"] / "second"
    assert not os.path.lexists(link)
    before = surface(home / ".claude", state_folders()[1])

    code, rows = doctor(capsys)
    waiting = row(rows, "Claude Code / second")
    assert (code, waiting["state"]) == (3, "fix")
    assert waiting["message"] == "Claude Code / second is in need of repair."
    code, out, _ = run(capsys, "skills", "install", "--dry-run")
    assert code == 0
    assert "Claude Code / second  would finish an interrupted installation" in out
    # Whether it is placed then depends on what the end of the earlier one finds.
    assert "0 would be placed, 1 were there already, 0 left as they are." in out
    assert "1 begun earlier would be ended first." in out
    assert surface(home / ".claude", state_folders()[1]) == before

    run(capsys, *writer)
    assert os.readlink(link) == str(store_root(pin) / "skills/second")
    assert all(item["state"] == "ok" for item in doctor(capsys)[1])


def test_a_bundle_that_changes_under_the_check_is_a_failure_named_as_the_bundle(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent(home, "claude")
    pin = release(tmp_path, REV_A)
    real_check = skills.check

    def check(root: Path, *args: Any, **kwargs: Any) -> skills.Report:
        # Verified a moment ago, then damaged before the placements are checked.
        damaged(pin)
        return real_check(root, *args, **kwargs)

    monkeypatch.setattr(skills, "check", check)
    code, out, err = run(capsys, "skills", "install")
    assert (code, out) == (1, "")
    assert "The published bundle for this digest fails its check." in err
    assert "[skill_bundle_damaged]" in err and "checkout" not in err
    assert not folders(home)["claude"].exists()


def test_checking_a_managed_machine_opens_nothing_for_writing_and_starts_no_process(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The read every command starts with: doctor, a preview and the first half of a repair."""
    agent(home, "claude")
    if sys.platform == "linux":
        agent(home, "agy")
    from_checkout(capsys)
    release(tmp_path, REV_A)
    agent(home, "codex")
    homes = folders(home)
    assert run(capsys, "skills", "install", "--home", f"Codex={homes['codex']}")[0] == 0
    (homes["codex"] / "example").unlink()
    (homes["claude"] / "example").unlink()
    before = surface(tmp_path)

    with watched(tmp_path) as attempts:
        config = paths.resolve()
        store = bundle.Store.of(config)
        found = bundle.installed(config, store)
        listed = discover(config.home)
        report = authoring.release_homes(
            found, store, listed, repair=False, display=str
        )
    assert attempts == []
    assert surface(tmp_path) == before
    # Every kind of row was in the read: missing, in order, and a checkout's.
    states = Counter(row.state for row in report.rows)
    assert states["missing"] == 2 and states["ok"] >= 1 and states["foreign"] >= 1
    assert {note.code for note in report.notes.values()} >= {"skill_checkout_link"}


@pytest.mark.parametrize("count", [1, 1000])
def test_checking_a_managed_machine_lists_each_folder_once_at_one_skill_and_at_a_thousand(
    home: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    config = paths.resolve()
    store = bundle.Store.of(config)
    names = tuple(f"skill-{number:04d}" for number in range(count))
    draft = store.releases / "draft"
    pin = tree_at(draft, "", names)
    root = store.root(pin)
    draft.rename(root)
    found = bundle.candidate(root, pin)
    records = config.skill_release_records_dir
    records.mkdir(parents=True, mode=0o700)
    placed, empty = home / "placed/skills", home / "empty/skills"
    for folder in (placed, empty):
        folder.mkdir(parents=True)
    # One home holds a recorded release link for every skill. The other holds nothing.
    for name in names:
        link = placed / name
        link.symlink_to(root / "skills" / name)
        dest = ownership.Destination(link, records, link, None, "link")
        made = ownership.identify(link)
        assert made is not None
        dest.private.mkdir(mode=0o700)
        dest.receipt.write_text(
            json.dumps(ownership.Receipt(dest.key, name, made, pin, 1, None).document())
        )
        dest.receipt.chmod(0o600)
    listed_homes = [skills.Home("placed", placed), skills.Home("empty", empty)]

    receipt_reads = 0
    real_read_state = files.read_state

    def read_state(path: Any, **kwargs: Any) -> Any:
        nonlocal receipt_reads
        receipt_reads += str(path).endswith("receipt.json")
        return real_read_state(path, **kwargs)

    listings: Counter[tuple[int, int]] = Counter()
    real_listdir, real_scandir = os.listdir, os.scandir

    def identity(target: Any) -> tuple[int, int]:
        info = os.fstat(target) if isinstance(target, int) else os.stat(target)
        return info.st_dev, info.st_ino

    def listdir(target: Any = ".") -> list[Any]:
        listings[identity(target)] += 1
        return cast("list[Any]", real_listdir(target))

    def scandir(target: Any = ".") -> Any:
        listings[identity(target)] += 1
        return real_scandir(target)

    with monkeypatch.context() as patch:
        patch.setattr(files, "read_state", read_state)
        patch.setattr(os, "listdir", listdir)
        patch.setattr(os, "scandir", scandir)
        with watched(home) as attempts:
            report = authoring.release_homes(
                found, store, listed_homes, repair=False, display=str
            )

    assert attempts == []
    assert Counter((row.home, row.state) for row in report.rows) == {
        (0, "ok"): count,
        (1, "missing"): count,
    }
    assert report.notes == {} and report.retired == []
    # No home is listed: each skill is asked for by its name. The one folder that is
    # listed holds the records of release placements, once whatever their number.
    for folder, times in ((placed, 0), (empty, 0), (records, 1)):
        assert listings[identity(folder)] == times
    # A receipt is read once for the listing and twice by the check of its own
    # placement, which reads it again at the end to see that nothing moved
    # meanwhile. Never once per other placement.
    assert receipt_reads == 3 * count


def real_launcher() -> Path | None:
    """The user's own installed launcher, if it is a managed one. Never a scratch one."""
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    launcher = home / ".local/bin/harness"
    try:
        real = launcher.resolve(strict=True)
    except OSError:
        return None
    managed = real.parent.name == "bin" and real.parent.parent.parent.name == "runtime"
    return launcher if managed and os.access(real, os.X_OK) else None


def older(
    launcher: Path, scratch: Path, *argv: str, checkout: str = "checkout"
) -> tuple[int, str]:
    """Run the installed build with nothing of this session in its environment."""
    process = subprocess.Popen(
        [str(launcher), *argv],
        cwd=scratch / checkout,
        env={
            "HOME": str(scratch / "home"),
            "PATH": "/usr/bin:/bin",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        text=True,
    )
    try:
        out, _ = process.communicate(timeout=300)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError, PermissionError:
            pass
        process.wait()
    return process.returncode, out


@pytest.mark.skipif(
    sys.platform != "linux", reason="Needs a copy home as well as a link home."
)
def test_the_installed_older_build_refuses_release_placements_and_changes_nothing(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = real_launcher()
    if launcher is None:
        pytest.skip("No managed installed build on this machine.")
    if older(launcher, tmp_path, "skills", "move", "--help")[0] == 0:
        pytest.skip("The installed build already takes skills from its release.")
    agent(home, "claude")
    agent(home, "agy")
    release(tmp_path, REV_A)
    assert run(capsys, "skills", "install")[0] == 0
    # The older build knows no scratch launcher: under this home it sees a plain machine.
    (home / ".local/bin/harness").unlink()
    homes = folders(home)
    before = surface(homes["claude"], homes["antigravity"], state_folders()[1])

    # Install refuses all four. Onboarding and doctor pass the two whose bytes equal the
    # checkout's skill and refuse the two that differ. None of them writes.
    for argv, refused in (
        (("skills", "install", "--dry-run"), 4),
        (("skills", "install"), 4),
        (("onboard",), 2),
        (("doctor", "--fix"), 2),
    ):
        code, out = older(launcher, tmp_path, *argv)
        assert code == 3, out
        assert out.count("left alone. Something else has that name.") == refused, out
        assert out.count("second  left alone.") == 2, out
        assert (
            surface(homes["claude"], homes["antigravity"], state_folders()[1]) == before
        )


@pytest.mark.parametrize("moving", [False, True])
def test_what_the_line_about_a_volume_says_ends_with_the_releases_skills(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    moving: bool,
) -> None:
    agent(home, "claude")
    if moving:
        from_checkout(capsys)
    release(tmp_path, REV_A)
    folder = folders(home)["claude"]
    if not moving:
        assert run(capsys, "skills", "install")[0] == 0
        release(tmp_path, REV_B, "Text of the next release.")
    own = folder / "my-own"
    own.mkdir()
    (own / "SKILL.md").write_text("mine")

    def unable(*_: object) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(swap, "supported", unable)
        if moving:
            code, out, _ = run(capsys, "skills", "move", "--accept-links", "--all")
            assert code == 1 and "Copy only your own skills into it" in out
        else:
            line = row(doctor(capsys, "doctor", "--fix")[1], "Claude Code / second")
            assert line["state"] == "you"
            assert "Put the agent's whole skills folder aside." in line["next"]

    # Letter for letter: aside, an empty one elsewhere, a link to it, the own skills, doctor.
    aside, elsewhere = home / "skills-aside", tmp_path / "volume/skills"
    folder.rename(aside)
    elsewhere.mkdir(parents=True)
    folder.symlink_to(elsewhere)
    shutil.copytree(aside / "my-own", folder / "my-own")
    code, rows = doctor(capsys, "doctor", "--fix")
    assert all(item["state"] == "ok" for item in rows), rows
    text = "Text of the installed release." if moving else "Text of the next release."
    for name in ("example", "second"):
        assert (folder / name).resolve().is_relative_to(state_folders()[2].resolve())
    assert text in (folder / "second/SKILL.md").read_text()
    assert (folder / "my-own/SKILL.md").read_text() == "mine"


@pytest.mark.parametrize("names", [("second",), ("example", "second")])
def test_an_interrupted_placement_that_was_replaced_is_reason_enough_for_a_repair(
    home: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    names: tuple[str, ...],
) -> None:
    """Nothing else is wrong. Doctor still has to do what its own line says, and not say it again."""
    agent(home, "claude")
    release(tmp_path, REV_A, names=names)
    assert run(capsys, "skills", "install")[0] == 0
    release(tmp_path, REV_B, "Text of the next release.", names=names)
    real = placing.settle

    def stopped(dest: ownership.Destination, *args: Any) -> Any:
        if dest.path.name == "second":
            raise OSError(5, "stopped")
        return real(dest, *args)

    with monkeypatch.context() as patch:
        patch.setattr(placing, "settle", stopped)
        run(capsys, "skills", "install")
    link = folders(home)["claude"] / "second"
    link.unlink()
    link.mkdir()
    (link / "SKILL.md").write_text("mine")

    code, rows = doctor(capsys)
    line = row(rows, "Claude Code / second")
    assert (code, line["state"]) == (3, "fix")
    assert "It ends the installation and names the next step." in line["next"]
    assert [item["state"] for item in rows].count("fix") == 1
    # Once is enough, and the next line is about what stands there now.
    line = left(capsys)
    assert "interrupted" not in line["message"] and "--take" in line["next"]
    assert (link / "SKILL.md").read_text() == "mine"
    take(line, capsys)
    assert "Text of the next release." in (link / "SKILL.md").read_text()
