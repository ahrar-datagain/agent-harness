"""Recording a note, replacing one, and what may be machine-wide. Every note and name here is synthetic."""

import errno
import hashlib
import json
import os
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.clock import ManualClock
from harness_core.errors import HarnessError
from harness_core.memory import archive, notes, policy, stores, write

RULES = policy.MemoryPolicy()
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
    return stores.project_stores(config, tmp_path, RULES, explicit=folder)[0][0]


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
    written = write.add(config, store, draft(), RULES, clock=CLOCK)
    assert written.path == store.real / "build-cache.md"
    assert (written.replaced, written.archived, written.left_out) == (None, None, ())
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
    assert sorted(p.name for p in store.real.iterdir()) == ["build-cache.md"]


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
    note = notes.parse(text, stem="x")
    assert note.description == description
    assert (note.name, note.type, note.modified) == (
        "build-cache",
        "feedback",
        1796180894,
    )
    assert notes.source_lines(text) == (2, 3)


@pytest.mark.parametrize("name", ["true", "2026", "v1.2", "No", "null", "plain-name"])
def test_a_name_reads_back_as_text_whatever_it_looks_like(name: str) -> None:
    text = write.render(draft(name), now_ns=CLOCK.now_ns())
    line = text.splitlines()[1]
    assert line == (f"name: {name}" if name == "plain-name" else f'name: "{name}"')
    assert notes.parse(text, stem="x").name == name


def test_the_name_of_the_replaced_note_is_kept_whatever_it_holds(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    (store.real / "old.md").write_text("---\nname: a: b #c\n---\n\nText.\n")
    new = write.add(config, store, draft(), RULES, replaces="old")
    assert '  supersedes: "a: b #c"\n' in new.path.read_text()
    assert notes.parse(new.path.read_text(), stem="x").supersedes == "a: b #c"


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
        write.add(config, store, draft(**fields), RULES)
    assert code_of(caught) == code
    assert not list(store.real.iterdir())


def test_a_name_is_taken_once_and_a_large_note_is_refused(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    first = write.add(config, store, draft(), RULES)
    before = first.path.read_bytes()
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft(description="Another writer"), RULES)
    assert code_of(caught) == "memory_note_exists" and first.path.read_bytes() == before
    small = policy.MemoryPolicy(max_note_bytes=400)
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft("big", body="x" * 400), small)
    assert code_of(caught) == "memory_note_too_large"
    assert caught.value.detail["max"] == 400 and not (store.real / "big.md").exists()


def test_a_token_shaped_value_is_refused_and_a_credential_sentence_is_only_reported(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    # Put together here, so that this file itself holds no line shaped like a credential.
    dsn = (
        "postgres://" + "svc_reader:" + "Xk29vQmB7tLp4Zs" + "@db.internal.test:5432/app"
    )
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft(body=f"first\nConnect with {dsn}\n"), RULES)
    assert code_of(caught) == "memory_note_has_credential"
    assert caught.value.detail == {"line": 11, "pattern": "token.dsn", "count": 1}
    assert not list(store.real.iterdir())
    said = write.add(
        config,
        store,
        draft(body="first\nThe staging password is kept in the vault.\n"),
        RULES,
    )
    assert said.left_out == (11,)


def test_a_missing_or_linked_folder_is_never_written(
    config: paths.HarnessPaths, tmp_path: Path
) -> None:
    absent = stores.project_stores(config, tmp_path, RULES, explicit=tmp_path / "none")[
        0
    ][0]
    with pytest.raises(HarnessError) as caught:
        write.add(config, absent, draft(), RULES)
    assert (
        code_of(caught) == "memory_store_missing" and not (tmp_path / "none").exists()
    )
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    linked = stores.project_stores(config, tmp_path, RULES, explicit=tmp_path / "link")[
        0
    ][0]
    with pytest.raises(HarnessError) as caught:
        write.add(config, linked, draft(), RULES)
    assert code_of(caught) == "memory_store_linked" and not list(real.iterdir())


def rows(run: Path) -> list[dict[str, object]]:
    return [
        json.loads(line) for line in (run / archive.MANIFEST).read_text().splitlines()
    ]


def test_replacing_keeps_the_old_note_exactly_and_takes_it_out_of_the_folder(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    old = write.add(
        config, store, draft("cache-rule", description="First ruling"), RULES
    ).path
    os.utime(old, (1_700_000_000, 1_700_000_000))
    before = old.read_bytes()
    new = write.add(
        config,
        store,
        draft("cache-rule-v2", description="Second ruling"),
        RULES,
        replaces="cache-rule.md",
        clock=CLOCK,
    )
    assert new.replaced == old and not old.exists()
    assert sorted(p.name for p in store.real.iterdir()) == ["cache-rule-v2.md"]
    assert "  supersedes: cache-rule\n" in new.path.read_text()
    assert notes.parse(new.path.read_text(), stem="x").supersedes == "cache-rule"
    assert new.archived is not None and new.archived.read_bytes() == before
    assert new.archived.stat().st_mtime == 1_700_000_000
    run = new.archived.parents[2]
    assert run.parent == config.memory_dir / "archive" and run.name.startswith("run-")
    assert (run.stat().st_mode & 0o777) == 0o700
    first, move, add = rows(run)
    assert first == {
        "op": "format",
        "version": archive.FORMAT,
        "tool": "harness memory add",
    }
    via = Path(str(move.pop("via")))
    assert via.parent == old.parent and via.name.startswith(".cache-rule.md.replaced-")
    assert not via.name.endswith((".md", ".tmp")) and not via.exists()
    assert move == {
        "op": "move",
        "from": str(old),
        "to": str(new.archived),
        "sha256": hashlib.sha256(before).hexdigest(),
        "size": len(before),
        "rule": "replaced",
    }
    assert (
        add["op"] == "add"
        and add["note"] == str(new.path)
        and add["replaces"] == str(old)
    )
    assert add["sha256"] == hashlib.sha256(new.path.read_bytes()).hexdigest()


def test_links_to_a_replaced_note_follow_it_and_the_edits_are_recorded(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    old = store.real / "cache-rule.md"
    old.write_text("---\nname: cache-rule-2025\n---\n\nOld text.\n")
    index_file = store.real / "MEMORY.md"
    index_file.write_text(
        "- [Cache](cache-rule.md) — where it lives\n- [Other](other.md)\n"
    )
    linker = store.real / "other.md"
    linker.write_text(
        "See [[cache-rule-2025]], [[cache-rule|the rule]] and [it](cache-rule.md#why).\n"
    )
    os.utime(linker, (1_700_000_000, 1_700_000_000))
    bystander = store.real / "bystander.md"
    bystander.write_text("Mentions cache-rule.md in words only.\n")
    new = write.add(
        config,
        store,
        draft("cache-location", description="Second ruling"),
        RULES,
        replaces="cache-rule",
    )
    assert new.relinked == ("MEMORY.md", "other.md") and new.not_relinked == ()
    assert index_file.read_text() == (
        "- [Cache](cache-location.md) — where it lives\n- [Other](other.md)\n"
    )
    assert linker.read_text() == (
        "See [[cache-location]], [[cache-location|the rule]] and [it](cache-location.md#why).\n"
    )
    assert linker.stat().st_mtime == 1_700_000_000
    assert bystander.read_text() == "Mentions cache-rule.md in words only.\n"
    assert new.archived is not None
    manifest = rows(new.archived.parents[2])
    assert [row["op"] for row in manifest] == ["format", "move", "add", "edit", "edit"]
    assert (
        Path(str(manifest[4]["original"]))
        .read_text()
        .startswith("See [[cache-rule-2025]]")
    )
    assert sorted(p.name for p in store.real.iterdir()) == [
        "MEMORY.md",
        "bystander.md",
        "cache-location.md",
        "other.md",
    ]


def test_replacing_under_the_same_name_never_leaves_the_name_empty(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    old = write.add(config, store, draft(description="First ruling"), RULES).path
    before = old.read_bytes()
    new = write.add(
        config,
        store,
        draft(description="Second ruling"),
        RULES,
        replaces="build-cache.md",
    )
    assert new.path == old and new.archived is not None
    assert new.archived.read_bytes() == before and old.read_bytes() != before
    assert notes.parse(old.read_text(), stem="x").description == "Second ruling"
    assert sorted(p.name for p in store.real.iterdir()) == ["build-cache.md"]


@pytest.mark.parametrize("new_name", ["build-cache", "build-cache-v2"])
def test_a_save_made_a_moment_before_the_replacement_is_kept_not_lost(
    config: paths.HarnessPaths,
    store: stores.Store,
    monkeypatch: pytest.MonkeyPatch,
    new_name: str,
) -> None:
    old = write.add(config, store, draft(description="First ruling"), RULES).path
    looked_at = old.read_bytes()
    saved = looked_at + b"A line saved by another session.\n"
    real = archive.digest

    def another_session_saves(path: Path) -> tuple[str, int, os.stat_result]:
        seen = real(path)
        if path == old and path.read_bytes() == looked_at:
            fresh = path.with_name("being-saved")
            fresh.write_bytes(saved)
            os.replace(
                fresh, path
            )  # the way Claude's tools save: a new file takes the name
        return seen

    monkeypatch.setattr(archive, "digest", another_session_saves)
    new = write.add(
        config,
        store,
        draft(new_name, description="Second ruling"),
        RULES,
        replaces="build-cache.md",
    )
    assert new.archived is not None and new.archived.read_bytes() == saved
    assert notes.parse(new.path.read_text(), stem="x").description == "Second ruling"
    assert sorted(p.name for p in store.real.iterdir()) == [f"{new_name}.md"]
    assert rows(new.archived.parents[2])[-1] == {
        "op": "moved",
        "to": str(new.archived),
        "sha256": hashlib.sha256(saved).hexdigest(),
        "size": len(saved),
    }


def test_the_old_note_is_kept_whole_when_the_archive_is_on_another_filesystem(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = write.add(config, store, draft(description="First ruling"), RULES).path
    os.utime(old, (1_700_000_000, 1_700_000_000))
    before = old.read_bytes()
    rename = os.rename

    def across(source: Path, target: Path) -> None:
        if Path(target).is_relative_to(config.memory_dir):
            raise OSError(errno.EXDEV, "rename")
        rename(source, target)

    monkeypatch.setattr(os, "rename", across)
    new = write.add(
        config, store, draft("build-cache-v2"), RULES, replaces="build-cache"
    )
    assert new.archived is not None and new.archived.read_bytes() == before
    assert new.archived.stat().st_mtime == 1_700_000_000
    assert (new.archived.stat().st_mode & 0o777) == 0o600
    assert sorted(p.name for p in store.real.iterdir()) == ["build-cache-v2.md"]
    assert [row["op"] for row in rows(new.archived.parents[2])] == [
        "format",
        "move",
        "add",
    ]


def test_an_old_note_that_cannot_reach_the_archive_stays_beside_the_new_one(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = write.add(config, store, draft(description="First ruling"), RULES).path
    before = old.read_bytes()
    rename = os.rename

    def refused(source: Path, target: Path) -> None:
        if Path(target).is_relative_to(config.memory_dir):
            raise OSError(errno.ENOSPC, "rename")
        rename(source, target)

    monkeypatch.setattr(os, "rename", refused)
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft("build-cache-v2"), RULES, replaces="build-cache")
    assert code_of(caught) == "memory_archive_failed"
    (run,) = (config.memory_dir / "archive").iterdir()
    move = rows(run)[1]
    aside = Path(str(move["via"]))
    assert caught.value.raw_paths == (str(aside),) and aside.read_bytes() == before
    assert sorted(p.name for p in store.real.iterdir()) == sorted(
        [aside.name, "build-cache-v2.md"]
    )


def test_an_old_note_removed_in_the_same_moment_leaves_the_new_one_recorded(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = write.add(config, store, draft(description="First ruling"), RULES).path
    real = archive.digest

    def another_session_removes(path: Path) -> tuple[str, int, os.stat_result]:
        seen = real(path)
        os.unlink(path)
        return seen

    monkeypatch.setattr(archive, "digest", another_session_removes)
    new = write.add(
        config, store, draft("build-cache-v2"), RULES, replaces="build-cache"
    )
    assert new.replaced == old and new.archived is None and new.path.is_file()
    (run,) = (config.memory_dir / "archive").iterdir()
    move = rows(run)[1]
    assert rows(run)[-1] == {"op": "abandoned", "to": move["to"]}
    assert sorted(p.name for p in store.real.iterdir()) == ["build-cache-v2.md"]


@pytest.mark.parametrize(
    ("number", "code"),
    [
        (errno.ENOENT, "memory_note_not_found"),
        (errno.EINVAL, "memory_replace_unsupported"),
        (errno.ENOSYS, "memory_replace_unsupported"),
    ],
)
def test_a_same_name_replacement_that_cannot_swap_changes_nothing(
    config: paths.HarnessPaths,
    store: stores.Store,
    monkeypatch: pytest.MonkeyPatch,
    number: int,
    code: str,
) -> None:
    from harness_core.skills import swap

    old = write.add(config, store, draft(description="First ruling"), RULES).path
    before = old.read_bytes()

    def cannot(stage: Path, dest: Path) -> None:
        raise OSError(number, "rename")

    monkeypatch.setattr(swap, "exchange_back", cannot)
    with pytest.raises(HarnessError) as caught:
        write.add(
            config,
            store,
            draft(description="Second ruling"),
            RULES,
            replaces="build-cache",
        )
    assert code_of(caught) == code
    assert {p.name: p.read_bytes() for p in store.real.iterdir()} == {
        "build-cache.md": before
    }
    (run,) = (config.memory_dir / "archive").iterdir()
    assert [p.name for p in run.iterdir() if p.is_file()] == [archive.MANIFEST]
    assert not list(run.rglob("*.md"))
    move = rows(run)[1]
    assert rows(run)[-1] == {"op": "abandoned", "to": move["to"], "note": str(old)}


def test_a_name_taken_in_the_same_moment_leaves_the_old_note_where_it_was(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = write.add(config, store, draft(description="First ruling"), RULES).path
    before = old.read_bytes()
    taken = store.real / "build-cache-v2.md"
    real = archive.digest

    def another_session_takes_the_name(path: Path) -> tuple[str, int, os.stat_result]:
        taken.write_text("Theirs.\n")
        return real(path)

    monkeypatch.setattr(archive, "digest", another_session_takes_the_name)
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft("build-cache-v2"), RULES, replaces="build-cache")
    assert code_of(caught) == "memory_note_exists"
    assert old.read_bytes() == before and taken.read_text() == "Theirs.\n"
    (run,) = (config.memory_dir / "archive").iterdir()
    assert rows(run)[-1] == {
        "op": "abandoned",
        "to": rows(run)[1]["to"],
        "note": str(taken),
    }


def test_a_replacement_that_cannot_happen_changes_nothing(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    old = write.add(config, store, draft("old-note"), RULES).path
    taken = write.add(config, store, draft("taken"), RULES).path
    state = {p.name: p.read_bytes() for p in store.real.iterdir()}
    with pytest.raises(HarnessError) as caught:
        write.add(config, store, draft("taken"), RULES, replaces="old-note.md")
    assert code_of(caught) == "memory_note_exists"
    assert {p.name: p.read_bytes() for p in store.real.iterdir()} == state
    assert old.stat().st_nlink == 1 and taken.exists()
    assert not (config.memory_dir / "archive").exists()


@pytest.mark.parametrize(
    ("given", "rel"),
    [
        ("build-cache", "build-cache.md"),
        ("build-cache.md", "build-cache.md"),
        ("./build-cache.md", "build-cache.md"),
        ("topic/deep", "topic/deep.md"),
    ],
)
def test_a_note_is_named_by_its_path_or_its_file_name(
    config: paths.HarnessPaths, store: stores.Store, given: str, rel: str
) -> None:
    (store.real / "topic").mkdir()
    for name in ("build-cache.md", "topic/deep.md"):
        (store.real / name).write_text("text\n")
    assert write.inside(store, given) == rel
    assert write.inside(store, str(store.real / rel)) == rel


@pytest.mark.parametrize(
    ("given", "reason"),
    [
        ("missing", "no_such_note"),
        ("../outside", "outside_store"),
        ("/etc/hostname", "outside_store"),
        ("MEMORY.md", "not_a_plain_note"),
        ("api-token-notes", "not_a_plain_note"),
        ("linked", "no_such_note"),
        ("topic", "no_such_note"),
        ("folder", "no_such_note"),
        ("elsewhere/deep", "not_a_plain_note"),
        (".hidden/deep", "not_a_plain_note"),
    ],
)
def test_what_is_not_a_plain_note_in_the_store_is_not_found(
    config: paths.HarnessPaths,
    store: stores.Store,
    tmp_path: Path,
    given: str,
    reason: str,
) -> None:
    (store.real.parent / "outside.md").write_text("text\n")
    (store.real / "MEMORY.md").write_text("- index\n")
    (store.real / "api-token-notes.md").write_text("never opened\n")
    (store.real / "linked.md").symlink_to(store.real.parent / "outside.md")
    (store.real / "topic").mkdir()
    (store.real / "folder.md").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "deep.md").write_text("text\n")
    (store.real / "elsewhere").symlink_to(tmp_path / "elsewhere")
    (store.real / ".hidden").mkdir()
    (store.real / ".hidden" / "deep.md").write_text("text\n")
    with pytest.raises(HarnessError) as caught:
        write.inside(store, given)
    assert code_of(caught) == "memory_note_not_found"
    assert caught.value.detail == {"reason": reason}


def machine(config: paths.HarnessPaths) -> stores.Store:
    config.ensure_state_dir(stores.machine_store(config).folder)
    return stores.machine_store(config)


def test_a_machine_wide_note_must_pass_the_leak_scan_with_the_private_list(
    config: paths.HarnessPaths,
) -> None:
    target = machine(config)
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft(), RULES)
    assert code_of(caught) == "memory_private_list_required"
    config.ensure_config_dir(config.config)
    config.leak_denylist.write_text("")
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft(), RULES)
    assert code_of(caught) == "memory_private_list_required"
    config.leak_denylist.write_text("Zorblatt Industries\n")
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft(body="As Zorblatt Industries does.\n"), RULES)
    assert code_of(caught) == "memory_note_not_shareable"
    assert caught.value.detail == {"line": 10, "pattern": "denylist:L1", "count": 1}
    with pytest.raises(HarnessError) as caught:
        write.add(config, target, draft("zorblatt-industries"), RULES)
    assert code_of(caught) == "memory_note_not_shareable"
    assert not list(target.real.iterdir())
    written = write.add(config, target, draft(), RULES)
    assert written.path == config.memory_dir / "machine" / "notes" / "build-cache.md"
    # The same text is accepted in a project store: the gate is about what is machine-wide.
