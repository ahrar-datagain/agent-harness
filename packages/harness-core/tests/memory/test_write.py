"""Recording a note, replacing one, and what may be machine-wide. Every note and name here is synthetic."""

import dataclasses
import errno
import os
from pathlib import Path
from typing import Any

import pytest

from harness_core import files, paths
from harness_core.clock import ManualClock
from harness_core.errors import HarnessError
from harness_core.memory import ask, folders, notes, policy, retire, stores, write

CLOCK = ManualClock(1_796_180_894_129_000_000)


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(config: paths.HarnessPaths, tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.Store("project", folder, True)


def draft(name: str = "build-cache", **changes: str) -> write.Draft:
    fields = {
        "description": "Keep the build cache outside the checkout",
        "type": "feedback",
        "body": "It survives a clean.\n",
    }
    return write.Draft(name=name, **{**fields, **changes})


def code_of(caught: pytest.ExceptionInfo[HarnessError]) -> str:
    return caught.value.code


def test_a_note_is_one_file_in_the_format_claude_writes(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    written = write.add(config, store, draft(), clock=CLOCK)
    assert written.path == store.folder / "build-cache.md"
    assert written == write.Written(store.folder / "build-cache.md", 0)
    assert (written.path.stat().st_mode & 0o777) == 0o600
    assert written.path.read_text() == (
        "---\n"
        "name: build-cache\n"
        'description: "Keep the build cache outside the checkout"\n'
        "metadata:\n"
        "  node_type: memory\n"
        "  type: feedback\n"
        "  modified: 2026-12-02T03:08:14.129Z\n"
        "---\n"
        "\n"
        "It survives a clean.\n"
    )
    # Nobody adds an index line: the note is the only file written in the folder.
    assert sorted(p.name for p in store.folder.iterdir()) == ["build-cache.md"]


@pytest.mark.parametrize(
    "description",
    [
        "Rule: never commit by hand, always `harness land`",
        'She said "no" # and meant it',
        "  type: project".strip() + " is not a field here",
        "Ünïcode — and a backslash \\ too",
        "'single quoted'",
    ],
)
def test_any_one_line_description_reads_back_as_written(description: str) -> None:
    text = write.render(draft(description=description), now_ns=CLOCK.now_ns())
    note = notes.read(text, file="x.md").note
    assert note.description == description
    assert (note.name, note.type) == ("build-cache", "feedback")


@pytest.mark.parametrize("name", ["true", "2026", "v1.2", "No", "null", "plain-name"])
def test_a_name_reads_back_as_text_whatever_it_looks_like(name: str) -> None:
    text = write.render(draft(name), now_ns=CLOCK.now_ns())
    line = text.splitlines()[1]
    assert line == (f"name: {name}" if name == "plain-name" else f'name: "{name}"')
    assert notes.read(text, file="x.md").note.name == name


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"name": "../escape"}, "paths_name_invalid"),
        ({"name": "has space"}, "paths_name_invalid"),
        ({"name": "MEMORY"}, "memory_name_reserved"),
        ({"name": "memory"}, "memory_name_reserved"),
        ({"name": "api-token-rotation"}, "memory_name_credential"),
        ({"type": "sticky"}, "memory_type_invalid"),
        ({"description": ""}, "memory_description_invalid"),
        ({"description": "two\nlines"}, "memory_description_invalid"),
        ({"description": " padded "}, "memory_description_invalid"),
        ({"body": "nul \x00 byte"}, "memory_body_invalid"),
    ],
)
def test_a_note_that_could_not_be_read_back_is_refused_and_nothing_is_written(
    config: paths.HarnessPaths, store: stores.Store, changes: dict[str, str], code: str
) -> None:
    fields = {"name": "build-cache", **changes}
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft(**fields))
    assert code_of(caught) == code
    assert not list(store.folder.iterdir())


def test_a_name_is_taken_once_and_a_large_note_is_refused(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    first = write.add(config, store, draft())
    before = first.path.read_bytes()
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft(description="Another writer"))
    assert code_of(caught) == "memory_note_exists" and first.path.read_bytes() == before
    # On some machines that is the same file, and a machine-wide note goes to all of them.
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft(first.path.stem.upper()))
    assert code_of(caught) == "memory_note_exists"
    small = dataclasses.replace(store, rules=policy.MemoryPolicy(max_note_bytes=400))
    with pytest.raises(HarnessError) as caught:
        write.add(config, small, draft("big", body="x" * 400))
    assert code_of(caught) == "memory_note_too_large"
    assert caught.value.detail["max"] == 400 and not (store.folder / "big.md").exists()


def test_a_token_shaped_value_is_refused_and_a_credential_sentence_is_only_reported(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    # Put together here, so that this file itself holds no line shaped like a credential.
    dsn = (
        "postgres://" + "svc_reader:" + "Xk29vQmB7tLp4Zs" + "@db.internal.test:5432/app"
    )
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft(body=f"first\nConnect with {dsn}\n"))
    assert code_of(caught) == "memory_note_has_credential"
    assert caught.value.detail == {
        **{"in": "body", "line": 2},
        **{"pattern": "token.dsn", "count": 1},
    }
    assert not list(store.folder.iterdir())
    said = write.add(
        config,
        store,
        draft(body="first\nThe staging password is kept in the vault.\n"),
    )
    assert said.left_out == 1


def test_a_missing_folder_or_one_of_an_unknown_owner_is_never_written(
    config: paths.HarnessPaths, store: stores.Store, tmp_path: Path
) -> None:
    absent = stores.Store("project", tmp_path / "none", False)
    with pytest.raises(HarnessError) as caught:
        write.add(config, absent, draft())
    assert (
        code_of(caught) == "memory_store_missing" and not (tmp_path / "none").exists()
    )
    unclear = dataclasses.replace(store, unclear="moved")
    with pytest.raises(HarnessError) as caught:
        write.add(config, unclear, draft())
    assert code_of(caught) == "memory_store_unclear" and not list(
        store.folder.iterdir()
    )


def current(config: paths.HarnessPaths, store: stores.Store) -> list[str]:
    return sorted(s.rel for s in ask.look(config, store).notes if s.current)


def test_replacing_a_note_leaves_it_where_it_is_and_no_longer_current(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    old = write.add(config, store, draft("cache-rule"), clock=CLOCK).path
    index_file = store.folder / "MEMORY.md"
    index_file.write_text("- [Cache](cache-rule.md)\n")
    before = {
        p: (p.read_bytes(), folders.signature(p.stat())) for p in (old, index_file)
    }
    new = write.add(config, store, draft(), replaces=str(old), clock=CLOCK)
    assert new == write.Written(store.folder / "build-cache.md", 0, old)
    assert current(config, store) == ["build-cache.md"]
    sha = folders.sha256(old.read_bytes())
    assert f'  supersedes: "sha256:{sha} cache-rule.md"\n' in new.path.read_text()
    # The one that took over can be replaced itself. To take a step back, retire the note that made it.
    third = write.add(config, store, draft("third"), replaces="build-cache")
    assert current(config, store) == ["third.md"]
    file = folders.sha256(third.path.read_bytes())
    assert retire.put(store, "third.md", file)
    assert current(config, store) == ["build-cache.md"]
    assert {p: (p.read_bytes(), folders.signature(p.stat())) for p in before} == before
    # One file for each note and one mark. Nothing else was ever needed.
    assert len([p for p in store.folder.rglob("*") if p.is_file()]) == 5


def test_a_note_in_a_folder_with_a_name_that_yaml_reads_otherwise_is_replaced(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    (store.folder / "login: walks #1").mkdir()
    old = store.folder / "login: walks #1" / "how we sign in.md"
    old.write_text("---\nname: a: b #c\n---\n\nText.\n")
    write.add(config, store, draft(), replaces=str(old))
    assert current(config, store) == ["build-cache.md"]


@pytest.mark.parametrize("at", ["before", "after"])
def test_a_command_that_stops_leaves_one_of_the_two_current(
    config: paths.HarnessPaths,
    store: stores.Store,
    monkeypatch: pytest.MonkeyPatch,
    at: str,
) -> None:
    """Stopped right before the new note is there under its name, or right after it."""
    write.add(config, store, draft("old"))
    real = files.atomic_write

    def stop(*given: Any, **how: Any) -> None:
        if at == "after":
            real(*given, **how)
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(
            *((os, "link") if at == "before" else (files, "atomic_write")), stop
        )
        with pytest.raises(KeyboardInterrupt):
            write.add(config, store, draft("new"), replaces="old")
    assert current(config, store) == ["old.md" if at == "before" else "new.md"]
    if at == "before":
        write.add(config, store, draft("new"), replaces="old")
    assert current(config, store) == ["new.md"]


def test_nobody_sees_half_a_note(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It gets its name when all of it is written and flushed. A full disk on the way leaves nothing behind."""
    seen: list[list[str]] = []
    real = os.write

    def slowly(fd: int, data: bytes) -> int:
        seen.append([one.rel for one in ask.look(config, store).notes])
        if len(seen) == 3:
            raise OSError(errno.ENOSPC, "full")
        return real(fd, data[:40])

    monkeypatch.setattr(os, "write", slowly)
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft())
    assert code_of(caught) == "file_no_space"
    assert seen == [[], [], []] and not list(store.folder.iterdir())


@pytest.mark.parametrize("name", ["cache-rule", "Cache-Rule"])
def test_a_note_is_never_replaced_under_its_own_name(
    config: paths.HarnessPaths, store: stores.Store, name: str
) -> None:
    """Also not where a disk takes both spellings for one name."""
    old = write.add(config, store, draft("cache-rule")).path
    before = old.read_bytes()
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft(name, description="x"), replaces="cache-rule")
    assert code_of(caught) == "memory_replace_same_name" and old.read_bytes() == before


def test_a_name_taken_in_the_same_moment_leaves_the_old_note_current(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    write.add(config, store, draft("old"))
    real = files.atomic_write

    def taken(path: Path, data: bytes, **how: bool) -> bool:
        if path.name == "new.md":
            path.write_text("somebody else's\n")
        return real(path, data, **how)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(files, "atomic_write", taken)
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft("new"), replaces="old")
    assert code_of(caught) == "memory_note_exists"
    assert (store.folder / "new.md").read_text() == "somebody else's\n"
    assert current(config, store) == ["new.md", "old.md"]


@pytest.mark.parametrize("how", ["saved", "removed"])
def test_a_note_that_was_changed_just_now_is_not_replaced(
    config: paths.HarnessPaths,
    store: stores.Store,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """After it was read and before the new one is written. Whoever asked has not seen what it says now."""
    old = write.add(config, store, draft("old")).path
    real = write.render

    def meanwhile(*given: Any, **more: Any) -> str:
        old.write_text("saved again\n") if how == "saved" else old.unlink()
        return real(*given, **more)

    monkeypatch.setattr(write, "render", meanwhile)
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft("new"), replaces="old")
    assert code_of(caught) == "memory_note_changed"
    assert not (store.folder / "new.md").exists()


@pytest.mark.parametrize("name", ["login", "signin", "passcode"])
def test_the_line_that_names_the_old_note_is_never_left_out(
    config: paths.HarnessPaths, store: stores.Store, name: str
) -> None:
    """A long value after such a name looks like a password, so the digest comes first."""
    write.add(config, store, draft(name))
    done = write.add(config, store, draft("new"), replaces=name)
    assert done.replaced and not done.left_out and current(config, store) == ["new.md"]


@pytest.mark.parametrize("how", ["saved", "removed"])
def test_a_save_in_the_same_moment_stays_current_and_is_told(
    config: paths.HarnessPaths,
    store: stores.Store,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    old = write.add(config, store, draft("old")).path
    real = files.atomic_write

    def meanwhile(path: Path, data: bytes, **more: bool) -> bool:
        if path.name == "new.md":
            old.write_text("saved again\n") if how == "saved" else old.unlink()
        return real(path, data, **more)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(files, "atomic_write", meanwhile)
    done = write.add(config, store, draft("new"), replaces="old")
    assert done.path.is_file() and done.replaced is None
    assert current(config, store) == ["new.md", *(["old.md"] * (how == "saved"))]


def test_what_nobody_could_see_in_peace_is_not_said(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Somebody saves other notes all the while. Then nobody knows whether the old note was replaced."""
    write.add(config, store, draft("old"))
    real, count = folders.listing, iter(range(100))

    def always_one_more(top: int) -> folders.Listing:
        (store.folder / f"extra-{next(count)}.md").write_text("wombat\n")
        return real(top)

    monkeypatch.setattr(folders, "listing", always_one_more)
    done = write.add(config, store, draft("new"), replaces="old")
    assert done.path.is_file() and done.replaced is None and not done.confirmed


@pytest.mark.parametrize("name", [b"caf\xe9 [1].md", b"foo\tbar.md", b"foo\nbar.md"])
def test_a_name_that_no_line_can_hold_is_refused(
    config: paths.HarnessPaths, store: stores.Store, name: bytes
) -> None:
    """The new note could not say which one it takes over from."""
    with open(os.fsencode(store.folder) + b"/" + name, "wb") as handle:
        handle.write(b"odd\n")
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft("new"), replaces=os.fsdecode(name))
    assert code_of(caught) == "memory_replace_name_odd"
    assert not (store.folder / "new.md").exists()


def test_who_replaces_a_note_a_second_time_hears_by_what_it_was_replaced(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    write.add(config, store, draft("old"))
    write.add(config, store, draft("one"), replaces="old")
    second = write.add(config, store, draft("two"), replaces="old")
    assert second.beside == ("one.md",)
    assert current(config, store) == ["one.md", "two.md"]


def test_a_replacement_that_cannot_happen_changes_nothing(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    write.add(config, store, draft("old"))
    write.add(config, store, draft("taken"))
    state = {p.name: p.read_bytes() for p in store.folder.iterdir()}
    for name, replaces, code in (
        ("new", "nothing-here", "memory_note_not_found"),
        ("taken", "old", "memory_note_exists"),
        ("new", "../old", "memory_note_not_found"),
    ):
        with pytest.raises(HarnessError) as caught:
            write.add(config, store, draft(name), replaces=replaces)
        assert code_of(caught) == code
    assert {p.name: p.read_bytes() for p in store.folder.iterdir()} == state


def machine(config: paths.HarnessPaths) -> stores.Store:
    config.ensure_state_dir(stores.machine_store(config).folder)
    return stores.machine_store(config)


def test_a_machine_wide_note_must_pass_the_leak_scan_with_the_private_list(
    config: paths.HarnessPaths,
) -> None:
    target = machine(config)
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft())
    assert code_of(caught) == "memory_private_list_required"
    config.ensure_config_dir(config.config)
    config.leak_denylist.write_text("")
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft())
    assert code_of(caught) == "memory_private_list_required"
    config.leak_denylist.write_text("Zorblatt Industries\n")
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft(body="As Zorblatt Industries does.\n"))
    assert code_of(caught) == "memory_note_not_shareable"
    assert caught.value.detail == {
        **{"in": "body", "line": 1},
        **{"pattern": "denylist:L1", "count": 1},
    }
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft("zorblatt-industries"))
    assert code_of(caught) == "memory_note_not_shareable"
    assert not list(target.folder.iterdir())
    written = write.add(config, target, draft())
    assert written.path == config.memory_dir / "machine" / "notes" / "build-cache.md"
    # The same text is accepted in a project store: the gate is about what is machine-wide.
