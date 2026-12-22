"""`harness skills bundle` and `harness skills inventory`, isolated from the user's home and agents."""

import hashlib
import json
import os
import shutil
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import harness_cli
from harness_core import files, paths, skills
from harness_core.skills import bundle, ownership, tree

REVISION = "a" * 40
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_CHANGES = {
    "os.mkdir",
    "os.rmdir",
    "os.remove",
    "os.rename",
    "os.symlink",
    "os.link",
    "os.chmod",
    "os.truncate",
    "os.utime",
    "tempfile.mkstemp",
    "tempfile.mkdtemp",
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.fork",
    "os.posix_spawn",
}
_active: list[tuple[str, list[str]]] = []


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _active:
        return
    base, seen = _active[-1]
    if event == "open" and isinstance(args[2], int) and args[2] & _WRITES:
        # The captured output of the test itself is not under the home.
        if str(args[0]).startswith(base):
            seen.append("open-for-writing")
    elif event in _CHANGES:
        seen.append(event)
    elif event == "ctypes.dlsym" and "rename" in str(args[1]):
        seen.append("rename")


sys.addaudithook(_audit)


@contextmanager
def watched(base: Path) -> Generator[list[str]]:
    seen: list[str] = []
    _active.append((str(base), seen))
    try:
        yield seen
    finally:
        _active.pop()


def surface(base: Path) -> dict[str, tuple[object, ...]]:
    found: dict[str, tuple[object, ...]] = {}
    for path in sorted(base.rglob("*")):
        info = path.lstat()
        link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
        found[str(path)] = (*tree.key(info), info.st_mode, link)
    return found


def seal(root: Path) -> str:
    data = skills.build_manifest(root, harness_version="1.0.0")
    (root / "skills/manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "home"
    base.mkdir()
    for key in os.environ.copy():
        if key.startswith("XDG_") or key in (
            "CODEX_HOME",
            "CLAUDE_CONFIG_DIR",
            "T3CODE_HOME",
            "HARNESS_CHECKOUT",
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.chdir(tmp_path)
    return base


@pytest.fixture
def export(tmp_path: Path) -> Path:
    root = tmp_path / "export"
    for name in ("example", "second"):
        skill = root / "skills" / name
        (skill / "references").mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Read the note\n---\n[Note](references/note.md)\n"
        )
        (skill / "references/note.md").write_text("Write an example.\n")
    return root


def install(revision: str) -> None:
    config = paths.resolve()
    prefix = config.data / "runtime" / ("1" * 40)
    binary = prefix / "bin/harness"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.touch()
    binary.chmod(0o700)
    launcher = config.home / ".local/bin/harness"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not launcher.is_symlink():
        launcher.symlink_to(binary)
    files.atomic_write(
        prefix / "release.json", json.dumps({"installed_revision": revision}).encode()
    )


def test_bundle_publishes_reports_and_refuses(
    home: Path, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = seal(export)
    args = ["skills", "bundle", "--release-root", str(export), "--revision", REVISION]
    assert harness_cli.main([*args, "--pin", pin]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        f"Published the bundle {pin[:12]} (2 skills, 4 files).",
        f"Recorded that revision {REVISION[:12]} ships it.",
    ]
    assert not err
    root = home / ".local/share/agent-harness/skill-releases" / pin
    assert (root / "skills/second/references/note.md").read_text() == (
        "Write an example.\n"
    )
    record = home / ".local/share/agent-harness/skill-revisions" / f"{REVISION}.json"
    assert json.loads(record.read_bytes())["release_id"] == pin

    assert harness_cli.main([*args, "--pin", pin, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "revision": REVISION,
        "release_id": pin,
        "published": False,
        "recorded": False,
        "skills": 2,
        "files": 4,
        "closed": False,
    }
    assert harness_cli.main([*args, "--pin", pin]) == 0
    out, _ = capsys.readouterr()
    assert "was already published and passes its check" in out
    assert "was already recorded" in out

    # A tree with an editor leftover is not the release, whatever digest is claimed.
    (export / "skills/example/.DS_Store").write_bytes(b"x")
    assert harness_cli.main([*args, "--pin", pin]) == 3
    out, err = capsys.readouterr()
    assert not out and "[skill_file_extra]" in err
    assert harness_cli.main([*args, "--pin", "0" * 64]) == 3
    out, err = capsys.readouterr()
    assert "[skill_manifest_pin]" in err and "harness release check --json" in err
    assert str(home) not in err and str(export) not in err


@pytest.mark.parametrize(
    "argv",
    [
        ["bundle"],
        ["bundle", "--release-root", "x", "--pin", "0" * 64],
        ["bundle", "--release-root", "x", "--revision", REVISION, "--pin", "0", "--no"],
        ["inventory", "--pin", "0" * 64],
        ["inventory", "--release-root", "x"],
        ["inventory", "--home", "nodirectory"],
        ["inventory", "extra"],
    ],
)
def test_usage_errors_change_nothing_and_echo_nothing(
    home: Path, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert harness_cli.main(["skills", *argv]) == 2
    out, err = capsys.readouterr()
    assert not out and "skill_usage" in err
    assert "nodirectory" not in err and "extra" not in err
    assert not list(home.iterdir())


def test_inventory_before_any_bundle_exists(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No launcher at all: a contributor's machine.
    assert harness_cli.main(["skills", "inventory"]) == 0
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert lines[0] == (
        "No installed release was found, so there is nothing to compare with. "
        "There is no launcher ~/.local/bin/harness, or the runtime it leads to could not be read. "
        "[runtime_unreadable]"
    )
    assert lines[1].startswith("Names known only from a release cannot be listed yet.")
    assert lines[2] == "Entries not named: Claude Code 0, Codex 0, Antigravity 0."
    assert lines[3:] == [
        "Claude Code  (no skills folder)",
        "Codex  (no skills folder)",
        "Antigravity  (no skills folder)",
        "0 placements.",
        "This listing looked at 0 entries in the agents' folders and read 0 installation records.",
    ]
    assert not err

    # An older release: installed, and nothing recorded for its revision.
    install(REVISION)
    claude = home / ".claude/skills"
    (claude / "someone-elses-skill").mkdir(parents=True)
    assert harness_cli.main(["skills", "inventory"]) == 0
    out, _ = capsys.readouterr()
    lines = out.splitlines()
    assert lines[0] == (
        f"The installed release {REVISION[:12]} carries no skill bundle, so there is nothing to compare with."
    )
    assert lines[2] == "Entries not named: Claude Code 1, Codex 0, Antigravity 0."
    assert "someone-elses-skill" not in out
    assert harness_cli.main(["skills", "inventory", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["schema"] == "agent-harness/skill-inventory/1"
    assert document["reference"] == {
        "source": "installed",
        "state": "no_bundle",
        "reason": "skill_bundle_unrecorded",
        "revision": REVISION,
        "release_id": None,
        "skills": None,
    }
    assert document["placements"] == []
    assert [(h["provider"], h["state"], h["unnamed"]) for h in document["homes"]] == [
        ("Claude Code", "ok", 1),
        ("Codex", "absent", 0),
        ("Antigravity", "absent", 0),
    ]


@pytest.mark.parametrize(
    ("case", "reason", "words"),
    [
        (
            "from_a_checkout",
            "unmanaged_launcher",
            "The launcher ~/.local/bin/harness does not lead into the harness runtime. "
            "That is so on a machine that runs the harness from a checkout.",
        ),
        (
            "no_revision",
            "installed_revision_unavailable",
            "The runtime's release.json names no revision. "
            "Look at release.json in the runtime folder the launcher leads to.",
        ),
        (
            "linked",
            "runtime_linked",
            "The launcher names the harness runtime, but something on the way there is a link. "
            "Look at the runtime folder in the harness data folder: "
            "below the data folder no folder or file may be a link.",
        ),
        (
            "cannot_run",
            "launcher_not_executable",
            "The launcher leads to bin/harness in the harness runtime, but that is not a file you can run. "
            "Look at its type and mode.",
        ),
    ],
)
def test_the_listing_says_in_words_why_no_installed_release_was_found(
    home: Path, capsys: pytest.CaptureFixture[str], case: str, reason: str, words: str
) -> None:
    """A reason is never only a code in brackets: each says what to look at."""
    install(REVISION)
    config = paths.resolve()
    prefix = config.data / "runtime" / ("1" * 40)
    launcher = config.home / ".local/bin/harness"
    if case == "from_a_checkout":
        elsewhere = home / "checkout/.venv/bin/harness"
        elsewhere.parent.mkdir(parents=True)
        elsewhere.touch(mode=0o700)
        launcher.unlink()
        launcher.symlink_to(elsewhere)
    elif case == "no_revision":
        files.atomic_write(prefix / "release.json", b"{}")
    elif case == "linked":
        (prefix / "bin").rename(config.data / "kept")
        (prefix / "bin").symlink_to(config.data / "kept")
    else:
        (prefix / "bin/harness").chmod(0o600)
    assert harness_cli.main(["skills", "inventory"]) == 0
    out, err = capsys.readouterr()
    assert not err
    assert out.splitlines()[0] == (
        f"No installed release was found, so there is nothing to compare with. {words} [{reason}]"
    )
    assert harness_cli.main(["skills", "inventory", "--json"]) == 0
    reference = json.loads(capsys.readouterr().out)["reference"]
    # Only a launcher that leads elsewhere leaves the machine without a release.
    # In the other cases it has one, and what it holds cannot be told.
    state = "unmanaged" if case == "from_a_checkout" else "no_release"
    assert (reference["state"], reference["reason"]) == (state, reason)


@pytest.mark.parametrize("made_from", ["checkout", "release"])
def test_a_linked_records_folder_is_said_in_words(
    home: Path, capsys: pytest.CaptureFixture[str], made_from: str
) -> None:
    config = paths.resolve()
    elsewhere = home / "records-elsewhere"
    elsewhere.mkdir()
    config.state.mkdir(parents=True)
    folder, key = {
        "checkout": (config.skills_dir, "records_reason"),
        "release": (config.skill_release_records_dir, "release_records_reason"),
    }[made_from]
    folder.symlink_to(elsewhere)
    assert harness_cli.main(["skills", "inventory"]) == 0
    out, _ = capsys.readouterr()
    assert (
        f"The folder of {made_from} installation records is a link, so no record was read. "
        "[skill_locations_invalid]"
    ) in out.splitlines()
    assert harness_cli.main(["skills", "inventory", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document[key] == "skill_locations_invalid"


def test_each_folder_of_records_that_cannot_be_read_is_named(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = paths.resolve()
    # Something that is not a folder where the release records belong.
    config.skill_release_records_dir.parent.mkdir(parents=True)
    config.skill_release_records_dir.write_text("not a folder")
    assert harness_cli.main(["skills", "inventory"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[2] == (
        "The release installation records could not be read. [skill_io_error]"
    )
    assert "checkout installation records" not in out and not err
    assert harness_cli.main(["skills", "inventory", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert (document["records_reason"], document["release_records_reason"]) == (
        None,
        "skill_io_error",
    )


def test_inventory_against_the_installed_bundle_and_a_candidate(
    home: Path, export: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = seal(export)
    install(REVISION)
    assert (
        harness_cli.main(
            [
                "skills",
                "bundle",
                "--release-root",
                str(export),
                "--revision",
                REVISION,
                "--pin",
                pin,
            ]
        )
        == 0
    )
    config = paths.resolve()
    store = bundle.Store.of(config)
    claude = skills.Home("Claude Code", home / ".claude/skills")
    placed = skills.repair(
        store.root(pin),
        [claude],
        pin=pin,
        state_dir=config.skill_release_records_dir,
        releases_root=store.releases,
    )
    assert placed.ok
    codex = home / ".agents/skills"
    (home / ".codex").mkdir()
    codex.mkdir(parents=True)
    shutil.copytree(export / "skills/example", codex / "example")
    (codex / "example/references/note.md").write_text("Edited by hand.\n")
    (codex / "second").symlink_to(tmp_path / "outside-every-root")
    (codex / "private-skill").mkdir()
    capsys.readouterr()

    before = surface(home)
    with watched(home) as attempts:
        assert harness_cli.main(["skills", "inventory"]) == 0
        human, err = capsys.readouterr()
        assert harness_cli.main(["skills", "inventory", "--json"]) == 0
        document = json.loads(capsys.readouterr().out)
    assert attempts == [] and not err
    assert surface(home) == before
    # The key that would name an outside path is created on first use. It was not.
    assert not (config.state / "salt").exists()

    data = "$DATA/skill-releases/" + pin + "/skills/"
    assert human.splitlines() == [
        f"Compared with the installed release {REVISION[:12]} (skills digest {pin[:12]}, 2 skills).",
        "Entries not named: Claude Code 0, Codex 1, Antigravity 0.",
        "Claude Code",
        f"  example  link into a release   matches; release record matches but cannot prove it is the same link, for this release  -> {data}example",
        f"  second   link into a release   matches; release record matches but cannot prove it is the same link, for this release  -> {data}second",
        "Codex",
        "  example  directory             differs: a file has another size [skill_file_size]; no record",
        "  second   link elsewhere        its target is gone; no record  -> <path:redacted>",
        "Antigravity  (no skills folder)",
        "4 placements: 2 links into a release, 1 directory, 1 link elsewhere.",
        "2 of 4 match what they were compared with.",
        "Bundles in the store: 1.",
        f"  {pin[:12]}  in use: the installed release, 2 links, 2 records",
        "This listing looked at 5 entries in the agents' folders and read 2 installation records.",
    ]
    assert str(home) not in human and "private-skill" not in human
    assert str(tmp_path) not in json.dumps(document)
    assert document["summary"] == {
        "placements": 4,
        "kinds": {"directory": 1, "other_link": 1, "release_link": 2},
        "bundle": {"differs": 1, "match": 2, "target_missing": 1},
        "receipts": {"none": 4},
        "release_receipts": {"equal_unproven": 2, "none": 2},
    }
    assert document["placements"][2] == {
        "home": 1,
        "skill": "example",
        "kind": "directory",
        "target": None,
        "link_text": None,
        "resolves_to": None,
        "release_id": None,
        "bundle": "differs",
        "reason": "skill_file_size",
        "receipt": {
            "state": "none",
            "reason": None,
            "mode": None,
            "checkout": None,
            "release_id": None,
            "pins_reference": None,
        },
        "release_receipt": {
            "state": "none",
            "reason": None,
            "mode": None,
            "checkout": None,
            "release_id": None,
            "pins_reference": None,
        },
        "move": {"phase": "none", "since": None},
    }

    # A link's text is in the document letter for letter, its place shown the way a path is.
    assert [row["link_text"] for row in document["placements"]] == [
        data + "example",
        data + "second",
        None,
        "<path:redacted>",
    ]

    # The next release, before it is installed: which placements would it change?
    (export / "skills/second/references/note.md").write_text("Next release.\n")
    later = seal(export)
    listing = ["skills", "inventory", "--release-root", str(export), "--pin", later]
    with watched(home) as attempts:
        assert harness_cli.main(listing) == 0
    out, _ = capsys.readouterr()
    assert attempts == [] and surface(home) == before
    lines = out.splitlines()
    assert lines[0] == (
        f"Compared with the tree given as --release-root (skills digest {later[:12]}, 2 skills)."
    )
    assert (
        "  example  link into a release   matches; release record matches but cannot prove it is the same link, for another release"
        in lines[3]
    )
    assert (
        "  second   link into a release   differs: a file has another size [skill_file_size]"
        in lines[4]
    )
    assert lines[-4] == "1 of 4 match what they were compared with."
    # Listed against another tree, the installed release's bundle is still marked as that.
    assert lines[-3:-1] == [
        "Bundles in the store: 1.",
        f"  {pin[:12]}  in use: the installed release, 2 links, 2 records",
    ]
    assert lines[-1].startswith("This listing looked at 5 entries")

    # One folder chosen by hand, and a candidate that is not what its digest says.
    only = ["skills", "inventory", "--home", f"mine={codex}", "--json"]
    assert harness_cli.main(only) == 0
    document = json.loads(capsys.readouterr().out)
    assert [h["provider"] for h in document["homes"]] == ["mine"]
    assert len(document["placements"]) == 2
    (export / "skills/second/.DS_Store").write_bytes(b"x")
    assert harness_cli.main(listing) == 1
    out, err = capsys.readouterr()
    assert not out and "[skill_file_extra]" in err
    assert "so nothing was listed" in err and str(export) not in err


def test_a_relative_agent_folder_is_explained(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/folder")
    assert harness_cli.main(["skills", "inventory"]) == 1
    out, err = capsys.readouterr()
    assert not out and err.strip() == "Set CLAUDE_CONFIG_DIR to a full path."


def test_a_row_that_needs_a_look_says_why_and_shows_the_links_own_text(
    home: Path, export: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = seal(export)
    install(REVISION)
    publish = ["skills", "bundle", "--release-root", str(export), "--pin", pin]
    assert harness_cli.main([*publish, "--revision", REVISION]) == 0
    store = bundle.Store.of(paths.resolve())
    # A second bundle that ships `example` only, and a store folder that is a link to the first.
    shutil.rmtree(export / "skills/second")
    older = seal(export)
    alone = ["skills", "bundle", "--release-root", str(export), "--pin", older]
    assert harness_cli.main([*alone, "--revision", "b" * 40]) == 0
    relinked = "6" * 64
    (store.releases / relinked).symlink_to(store.root(pin))
    shutil.copytree(store.root(pin) / "skills/example", home / "tree/skills/example")
    (home / "a").symlink_to(home / "b")
    (home / "b").symlink_to(home / "a")
    first, second, third = (home / f"agents/{name}/skills" for name in "abc")
    for folder in (first, second, third):
        folder.mkdir(parents=True)
    (first / "example").symlink_to(home / "a")
    (first / "second").symlink_to(store.root(older) / "skills/second")
    (second / "example").symlink_to("../../../tree/skills/example")
    (second / "second").symlink_to(store.releases / relinked / "skills/second")
    (third / "example").symlink_to(f"{home}/tree/skills/../skills/example")
    (third / "second").symlink_to(f"{home}/tree/missing/skills/second")
    # A text that leaves every folder the harness names and comes back: the
    # folders it passes outside are not shown, so the text is not.
    outside = tmp_path / "private-area"
    outside.mkdir()
    fourth = home / "agents/d/skills"
    fourth.mkdir(parents=True)
    (fourth / "example").symlink_to(
        f"{home}/../private-area/../home/tree/skills/example"
    )
    (fourth / "second").symlink_to("../../../../private-area/../home/tree/skills/x")
    capsys.readouterr()

    listing = ["skills", "inventory"]
    for name, folder in (
        ("one", first),
        ("two", second),
        ("three", third),
        ("four", fourth),
    ):
        listing += ["--home", f"{name}={folder}"]
    assert harness_cli.main(listing) == 0
    human, err = capsys.readouterr()
    assert harness_cli.main([*listing, "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert not err and str(home) not in human
    data = "$DATA/skill-releases/"
    foreign = (
        "no record and no bundle says what the link leads to, so it was not opened"
    )
    # The store's bundles are listed after the placements.
    human = human.partition("Bundles in the store")[0]
    rows = [line for line in human.splitlines() if line.startswith("  ")]
    assert rows == [
        "  example  link elsewhere        cannot be followed: it leads through more links in a row "
        "than the system follows, so nothing was opened: point it at the folder itself "
        "[skill_target_loop]; no record  -> $HOME/a",
        "  second   link elsewhere        its target is gone: the bundle it leads into does not list "
        "this skill, so it was not opened [skill_not_in_bundle]; no record"
        f"  -> {data}{older}/skills/second",
        f"  example  link elsewhere        not compared: {foreign} [skill_target_foreign]; no record"
        "  -> $HOME/tree/skills/example  (link text: ../../../tree/skills/example)",
        "  second   link elsewhere        not compared: the store's folder for this release is "
        "itself a link and has to be the folder itself, so it was not opened: remove that link "
        "from the harness data folder [skill_bundle_linked]; no record"
        f"  -> {data}{relinked}/skills/second = {data}{pin}/skills/second",
        f"  example  link elsewhere        not compared: {foreign} [skill_target_foreign]; no record"
        "  -> $HOME/tree/skills/example  (link text: $HOME/tree/skills/../skills/example)",
        "  second   link elsewhere        its target is gone; no record"
        "  -> $HOME/tree/missing/skills/second",
        f"  example  link elsewhere        not compared: {foreign} [skill_target_foreign]; no record"
        "  -> $HOME/tree/skills/example  (link text: <path:redacted>)",
        "  second   link elsewhere        its target is gone; no record"
        "  -> $HOME/tree/skills/x  (link text: <path:redacted>)",
    ]
    assert "private-area" not in human and "private-area" not in json.dumps(document)
    assert [
        (row["bundle"], row["reason"], row["link_text"])
        for row in document["placements"]
    ] == [
        ("target_missing", "skill_target_loop", "$HOME/a"),
        ("target_missing", "skill_not_in_bundle", f"{data}{older}/skills/second"),
        ("not_compared", "skill_target_foreign", "../../../tree/skills/example"),
        ("not_compared", "skill_bundle_linked", f"{data}{relinked}/skills/second"),
        ("not_compared", "skill_target_foreign", "$HOME/tree/skills/../skills/example"),
        ("target_missing", None, "$HOME/tree/missing/skills/second"),
        ("not_compared", "skill_target_foreign", "<path:redacted>"),
        ("target_missing", None, "<path:redacted>"),
    ]
    assert [row["resolves_to"] for row in document["placements"]] == [
        None,
        None,
        "$HOME/tree/skills/example",
        f"{data}{pin}/skills/second",
        "$HOME/tree/skills/example",
        None,
        "$HOME/tree/skills/example",
        None,
    ]


def test_a_step_that_is_no_folder_and_a_recorded_text_of_another_form_are_said_in_words(
    home: Path, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = seal(export)
    install(REVISION)
    publish = ["skills", "bundle", "--release-root", str(export), "--pin", pin]
    assert harness_cli.main([*publish, "--revision", REVISION]) == 0
    config = paths.resolve()
    shutil.copytree(export / "skills/example", home / "tree/skills/example")
    (home / "tree/a-file").write_text("not a folder")
    folder = home / "agents/skills"
    folder.mkdir(parents=True)
    (folder / "example").symlink_to(home / "tree/a-file/skills/example")
    # The harness holds a record for this link, and no text it writes ends in another skill's name.
    (folder / "second").symlink_to(home / "tree/skills/example")
    dest = ownership.Destination(
        folder / "second", config.skills_dir, folder / "second", None, "link"
    )
    placed = ownership.identify(dest.path)
    assert placed is not None
    dest.private.mkdir(parents=True)
    for private in (config.state, config.skills_dir, dest.private):
        private.chmod(0o700)
    dest.receipt.write_text(
        json.dumps(
            ownership.Receipt(dest.key, "second", placed, pin, 1, None, True).document()
        )
    )
    dest.receipt.chmod(0o600)
    capsys.readouterr()

    assert harness_cli.main(["skills", "inventory", "--home", f"mine={folder}"]) == 0
    human, err = capsys.readouterr()
    assert not err and str(home) not in human
    human = human.partition("Bundles in the store")[0]
    assert [line for line in human.splitlines() if line.startswith("  ")] == [
        "  example  link elsewhere        cannot be followed: a step on the way is not a folder, "
        "or a name is too long, so nothing was opened: correct the link or remove it "
        "[skill_target_path]; no record  -> $HOME/tree/a-file/skills/example",
        "  second   link elsewhere        not compared: the harness recorded this link, its text "
        "is not in the form the harness writes and it leads to nothing the harness knows, so it "
        "was not opened: install the skill again [skill_target_form]; checkout record matches but cannot "
        "prove it is the same link, for this release  -> $HOME/tree/skills/example",
    ]


def test_a_data_folder_that_is_not_where_its_path_leads_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Where the data folder is, is worked out once. The walk has to reach the folder the system finds."""
    config = paths.resolve()
    config.data.mkdir(parents=True)
    decoy = home / "decoy"
    decoy.mkdir()
    real = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        return decoy if self == config.data else real(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert harness_cli.main(["skills", "inventory"]) == 1
    out, err = capsys.readouterr()
    assert not out
    assert "The harness data folder is not the folder its path leads to." in err
    assert "So nothing was listed." in err and str(home) not in err


def test_a_text_that_leads_outside_the_named_folders_is_not_shown_nor_the_place_it_names(
    home: Path, export: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A link inside the home leads to a folder outside every folder the harness names.

    By its letters a text through that link lies inside the home. The names in
    it are the names of folders outside.
    """
    pin = seal(export)
    install(REVISION)
    publish = ["skills", "bundle", "--release-root", str(export), "--pin", pin]
    assert harness_cli.main([*publish, "--revision", REVISION]) == 0
    outside = tmp_path / "private-area"
    for inner in ("kept-apart/nested/skills/example", "other-folder/skills/second"):
        (outside / inner).mkdir(parents=True)
    (home / "way-out").symlink_to(outside / "kept-apart")
    # A link outside that leads back in, and one inside that leads up.
    (outside / "side-door").symlink_to(home / "tree")
    (home / "to-parent").symlink_to(tmp_path)
    # Another way into the home, as where a home folder is itself a link.
    (tmp_path / "byway").symlink_to(home)
    # A link in the home whose own place is outside.
    (home / "links").mkdir()
    (home / "links/second").symlink_to(outside / "other-folder/skills/second")
    shutil.copytree(export / "skills/example", home / "tree/skills/example")
    shutil.copytree(export / "skills/example", home / "deep/dir/skills/example")
    (home / "inner-link").symlink_to(home / "deep/dir")
    texts = {
        # Through the link and on, to a folder that is there.
        "direct": f"{home}/way-out/nested/skills/example",
        # Up again from where the link led: a sibling of the folder outside.
        "escape": f"{home}/way-out/../other-folder/skills/second",
        # The system reaches nothing. The deepest folder it does reach is outside.
        "broken-outside": f"{home}/way-out/nested/missing/skills/second",
        # Out through the link and back in: it ends inside the home.
        "returns": f"{home}/way-out/nested/../../../home/tree/skills/example",
        # Out through one link and back in through another that lies outside.
        "by-two-links": f"{home}/way-out/../side-door/skills/example",
        # Up by a link as by `..`: the next name is one of the folder above the home.
        "up-by-a-link": f"{home}/to-parent/home/tree/skills/example",
        # The system stops at a missing name. A reader goes on through the link.
        "broken-then-out": f"{home}/tree/missing/../../way-out/nested/skills/second",
        # Up from where the link led, written from the link's own folder.
        "relative": "../../../way-out/../other-folder/skills/second",
        # Nothing outside: a missing step, and a link that stays inside.
        "broken-inside": f"{home}/tree/missing/skills/second",
        "inside": f"{home}/inner-link/../tree/skills/second",
        "inside-and-there": f"{home}/inner-link/../dir/skills/example",
        # A text that comes in by another way names only folders of the home.
        "another-way-in": f"{tmp_path}/byway/tree/skills/example",
        # Every name is the home's own, and the place the system finds is outside.
        "ends-at-a-way-out": f"{home}/links/second",
    }
    listing = ["skills", "inventory"]
    for label, written in texts.items():
        folder = home / "agents" / label / "skills"
        folder.mkdir(parents=True)
        name = written.rstrip("/").rsplit("/", 1)[1]
        (folder / name).symlink_to(written)
        listing += ["--home", f"{label}={folder}"]
    capsys.readouterr()

    assert harness_cli.main(listing) == 0
    human, err = capsys.readouterr()
    assert harness_cli.main([*listing, "--json"]) == 0
    out = capsys.readouterr().out
    document = json.loads(out)
    assert not err
    for secret in (
        "private-area",
        "kept-apart",
        "nested",
        "other-folder",
        "side-door",
        "byway",
        str(tmp_path),
    ):
        assert secret not in human and secret not in out, secret
    shown = {
        document["homes"][row["home"]]["provider"]: (
            row["target"],
            row["link_text"],
            row["resolves_to"],
        )
        for row in document["placements"]
        if row["kind"] != "missing"
    }
    hidden = "<path:redacted>"
    assert shown == {
        "direct": (hidden, hidden, hidden),
        "escape": (hidden, hidden, hidden),
        "broken-outside": (hidden, hidden, None),
        # The place it names is one of the home's and is shown. Its text names folders outside.
        "returns": (
            "$HOME/tree/skills/example",
            hidden,
            "$HOME/tree/skills/example",
        ),
        "by-two-links": (
            "$HOME/tree/skills/example",
            hidden,
            "$HOME/tree/skills/example",
        ),
        "up-by-a-link": (hidden, hidden, "$HOME/tree/skills/example"),
        "broken-then-out": (hidden, hidden, None),
        "relative": (hidden, hidden, hidden),
        "broken-inside": (
            "$HOME/tree/missing/skills/second",
            "$HOME/tree/missing/skills/second",
            None,
        ),
        # Up from where the link led, not from where it lies: the place the system
        # stops at, and the one it finds.
        "inside": (
            "$HOME/deep/tree/skills/second",
            "$HOME/inner-link/../tree/skills/second",
            None,
        ),
        "inside-and-there": (
            "$HOME/deep/dir/skills/example",
            "$HOME/inner-link/../dir/skills/example",
            "$HOME/deep/dir/skills/example",
        ),
        "another-way-in": (
            "$HOME/tree/skills/example",
            "$HOME/tree/skills/example",
            "$HOME/tree/skills/example",
        ),
        "ends-at-a-way-out": (hidden, hidden, hidden),
    }
    lines = [line for line in human.splitlines() if "link elsewhere" in line]
    assert [line.split("  -> ", 1)[1] for line in lines] == [
        hidden,
        hidden,
        hidden,
        f"$HOME/tree/skills/example  (link text: {hidden})",
        f"$HOME/tree/skills/example  (link text: {hidden})",
        f"{hidden} = $HOME/tree/skills/example",
        hidden,
        hidden,
        "$HOME/tree/missing/skills/second",
        "$HOME/deep/tree/skills/second  (link text: $HOME/inner-link/../tree/skills/second)",
        "$HOME/deep/dir/skills/example  (link text: $HOME/inner-link/../dir/skills/example)",
        "$HOME/tree/skills/example",
        hidden,
    ]


def test_a_data_folder_reached_through_a_link_still_shows_its_release_links(
    home: Path, export: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The folder above the harness data folder is a link to another place, as on a second disk.

    A text into the store passes that other place on its way. Nothing of it
    is shown: the store's own name stands for the names up to there.
    """
    volume = tmp_path / "volume/share"
    volume.mkdir(parents=True)
    (home / ".local").mkdir()
    (home / ".local/share").symlink_to(volume)
    pin = seal(export)
    install(REVISION)
    publish = ["skills", "bundle", "--release-root", str(export), "--pin", pin]
    assert harness_cli.main([*publish, "--revision", REVISION]) == 0
    config = paths.resolve()
    assert volume in config.data.resolve().parents
    folder = home / "agents/skills"
    folder.mkdir(parents=True)
    for name in ("example", "second"):
        (folder / name).symlink_to(
            config.data / "skill-releases" / pin / "skills" / name
        )
    capsys.readouterr()

    listing = ["skills", "inventory", "--home", f"mine={folder}"]
    assert harness_cli.main([*listing, "--json"]) == 0
    out, err = capsys.readouterr()
    assert not err and str(tmp_path) not in out and "volume" not in out
    placed = f"$DATA/skill-releases/{pin}/skills/"
    assert [
        (row["bundle"], row["target"], row["link_text"], row["resolves_to"])
        for row in json.loads(out)["placements"]
    ] == [
        ("match", placed + name, placed + name, placed + name)
        for name in ("example", "second")
    ]


def test_slashes_to_spare_before_a_text_do_not_hide_it(
    home: Path, export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The system reads any number of slashes at the start as one. So does the listing."""
    pin = seal(export)
    install(REVISION)
    publish = ["skills", "bundle", "--release-root", str(export), "--pin", pin]
    assert harness_cli.main([*publish, "--revision", REVISION]) == 0
    shutil.copytree(export / "skills", home / "tree/skills")
    folder = home / "agents/skills"
    folder.mkdir(parents=True)
    (folder / "example").symlink_to(f"///{home}/tree/skills/example")
    (folder / "second").symlink_to(f"//{home}/tree//skills/../skills/second")
    capsys.readouterr()

    listing = ["skills", "inventory", "--home", f"mine={folder}"]
    assert harness_cli.main([*listing, "--json"]) == 0
    out, err = capsys.readouterr()
    assert not err and str(home) not in out
    assert [
        (row["target"], row["link_text"], row["resolves_to"])
        for row in json.loads(out)["placements"]
    ] == [
        (
            "$HOME/tree/skills/example",
            "$HOME/tree/skills/example",
            "$HOME/tree/skills/example",
        ),
        (
            "$HOME/tree/skills/second",
            "$HOME/tree//skills/../skills/second",
            "$HOME/tree/skills/second",
        ),
    ]
