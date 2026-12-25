"""Install, onboard and doctor on a machine with an installed release: skills come from its bundle.

Every home here is a scratch folder. A scratch launcher and release record make
the machine a managed one, exactly as the selector reads it.
"""

import hashlib
import json
import os
import shutil
import stat
import sys
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_cli import skills as authoring
from harness_cli.discovery import discover
from harness_core import files, paths, skills
from harness_core.skills import bundle, ownership, placing, swap

from .skills_watched import watched
from .test_onboarding import agent, program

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


@pytest.mark.parametrize("writer", [*WRITERS][:1])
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


@pytest.mark.parametrize("writer", [*WRITERS][:1])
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


@pytest.mark.parametrize("writer", [*WRITERS][:1])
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
@pytest.mark.parametrize("writer", [*WRITERS][:1])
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


@pytest.mark.parametrize("writer", [*WRITERS][:1])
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


@pytest.mark.parametrize("writer", [*WRITERS][:1])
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


def stop_at_exchange(number: int) -> None:
    """A repair that is stopped right before its exchange of this number."""
    with pytest.MonkeyPatch.context() as patch:
        dying(patch, number=number)
        assert harness_cli.main(["skills", "install"]) not in (0, 3)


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


@pytest.mark.parametrize("writer", [*WRITERS][:1])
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
