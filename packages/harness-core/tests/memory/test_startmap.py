"""The generated start map: what it says, how much it may say, and that it never costs a hand-written file.
Every note and name here is synthetic."""

import os
from pathlib import Path

import pytest

from harness_core import paths
from harness_core.clock import ManualClock
from harness_core.errors import HarnessError
from harness_core.memory import archive, index, policy, startmap, stores, write

T0 = 1_800_000_000
OPTED = policy.MemoryPolicy(generated_map=True)
HAND = "- [Build cache](build-cache.md) — written by hand\n"


@pytest.fixture
def config(tmp_path: Path) -> paths.HarnessPaths:
    home = tmp_path / "home"
    home.mkdir()
    return paths.resolve({"HOME": str(home)})


@pytest.fixture
def store(config: paths.HarnessPaths, tmp_path: Path) -> stores.Store:
    folder = tmp_path / "project" / "memory"
    folder.mkdir(parents=True)
    return stores.project_stores(config, tmp_path, OPTED, explicit=folder)[0][0]


def note(
    store: stores.Store,
    name: str,
    kind: str,
    *,
    age: int = 0,
    links: int = 0,
    description: str = "",
) -> None:
    body = "\n".join(f"- [[topic-{n}]]" for n in range(links))
    path = store.real / f"{name}.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description or 'About ' + name}\nmetadata:\n  type: {kind}\n"
        f"---\n\n{body}\n"
    )
    os.utime(path, (T0 - age, T0 - age))


def built(
    config: paths.HarnessPaths, store: stores.Store, rules: policy.MemoryPolicy = OPTED
) -> tuple[str, int, int]:
    state = stores.state_dir(config, store)
    with index.Index(store.real, state, max_note_bytes=rules.max_note_bytes) as cache:
        cache.refresh(refresh_seconds=0, force=True)
        before = cache.statements
        text, named = startmap.build(cache, rules)
        return text, named, cache.statements - before


def test_the_map_says_how_to_ask_and_names_the_notes_to_start_from_in_order(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "older-feedback", "feedback", age=500)
    note(store, "newer-reference", "reference", age=100)
    note(store, "status-now", "project")
    note(store, "small-list", "project", links=10)
    note(store, "big-list", "reference", links=30)
    note(store, "who-they-are", "user", age=900, description="Prefers   short\tanswers")
    text, named, statements = built(config, store)
    lines = text.splitlines()
    assert startmap.is_generated(text) and lines[0].startswith(startmap.MARK)
    assert "`harness memory find WORDS`" in text and "`harness memory add " in text
    assert (
        "- 6 note(s): user 1, feedback 1, project 2, reference 2. Newest: 2027-01-15."
        in lines
    )
    start = lines.index("## A few to start from")
    assert lines[start + 2 :] == [
        "- [who-they-are](who-they-are.md) — Prefers short answers",
        "- [big-list](big-list.md) — About big-list",
        "- [small-list](small-list.md) — About small-list",
        "- [newer-reference](newer-reference.md) — About newer-reference",
        "- [older-feedback](older-feedback.md) — About older-feedback",
        "- … and 1 more: ask.",
    ]
    assert named == 5 and statements == 3


@pytest.mark.parametrize("budget", [512, 1024, 2048, 20_000])
def test_the_map_never_passes_its_budget_and_costs_the_same_at_any_size(
    config: paths.HarnessPaths, tmp_path: Path, budget: int
) -> None:
    rules = policy.MemoryPolicy(generated_map=True, map_bytes=budget)
    seen: list[int] = []
    for size in (0, 1, 600):
        folder = tmp_path / f"memory-{size}"
        folder.mkdir()
        store = stores.project_stores(config, tmp_path, rules, explicit=folder)[0][0]
        for n in range(size):
            note(store, f"rule-{n:04}", "feedback", age=n, description="é" * 300)
        if not size:
            note(store, "only", "project")
        text, named, statements = built(config, store, rules)
        assert len(text.encode()) <= budget, (size, len(text.encode()))
        assert statements == 3 and startmap.is_generated(text)
        assert "`harness memory find WORDS`" in text
        if size == 600:
            # The smallest budget holds little more than how to ask; a larger one names what fits.
            assert (named == 0) if budget == 512 else (0 < named < 600)
            if named:
                assert f"- … and {600 - named:,} more: ask." in text
        seen.append(named)
    assert seen[0] == 0 and seen[1] <= 1


def test_how_to_ask_fits_the_smallest_budget_and_an_impossible_one_is_said_not_cut() -> (
    None
):
    kinds = ("user", "feedback", "project", "reference", "unknown")
    huge: dict[str, int] = {kind: 9_999_999 for kind in kinds}
    smallest = policy.MAP_BYTES[0]
    text, named = startmap.compose(huge, "2026-12-21", [], budget=smallest)
    assert len(text.encode()) <= smallest and named == 0
    with pytest.raises(HarnessError) as caught:
        startmap.compose(huge, "2026-12-21", [], budget=100)
    assert caught.value.code == "memory_map_over_budget"


def test_an_edited_map_counts_as_hand_written() -> None:
    text = startmap.sealed("# Notes\n\n- one line\n")
    assert startmap.is_generated(text)
    assert not startmap.is_generated(text + "- a line added by hand\n")
    assert not startmap.is_generated(text.replace("one line", "another"))
    assert not startmap.is_generated("# An index kept by hand\n")
    assert not startmap.is_generated("")


def history(config: paths.HarnessPaths, store: stores.Store) -> list[Path]:
    folder = stores.state_dir(config, store) / startmap.HISTORY
    return sorted(folder.iterdir()) if folder.is_dir() else []


def test_a_hand_written_index_is_kept_before_the_map_takes_its_place_and_comes_back(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.real / "MEMORY.md"
    index_file.write_text(HAND)
    os.chmod(index_file, 0o640)
    first = startmap.regenerate(config, store, OPTED, clock=ManualClock(T0 * 10**9))
    assert first is not None and first.changed and first.kept is not None
    assert (
        first.kept.read_text() == HAND
        and first.kept.name == archive.sha256(HAND.encode()) + ".md"
    )
    assert startmap.is_generated(index_file.read_text())
    assert (index_file.stat().st_mode & 0o777) == 0o640
    assert sorted(p.name for p in store.real.iterdir()) == [
        "MEMORY.md",
        "build-cache.md",
    ]
    # The same text again: nothing is written, nothing more is kept.
    before = index_file.stat().st_mtime_ns
    again = startmap.regenerate(config, store, OPTED)
    assert again is not None and not again.changed and again.kept is None
    assert index_file.stat().st_mtime_ns == before and len(history(config, store)) == 1
    # A new note: written again, and a generated map is not kept as if someone had written it.
    note(store, "second", "reference")
    third = startmap.regenerate(config, store, OPTED)
    assert third is not None and third.changed and third.kept is None
    assert (
        "[second](second.md)" in index_file.read_text()
        and len(history(config, store)) == 1
    )
    # Someone edits the map by hand: that is kept too, and it is the latest.
    edited = index_file.read_text() + "- my own line\n"
    index_file.write_text(edited)
    note(store, "third", "reference")
    fourth = startmap.regenerate(
        config, store, OPTED, clock=ManualClock((T0 + 60) * 10**9)
    )
    assert (
        fourth is not None
        and fourth.kept is not None
        and fourth.kept.read_text() == edited
    )
    assert len(history(config, store)) == 2
    assert startmap.restore(config, store, OPTED) == fourth.kept
    assert index_file.read_text() == edited
    # Restoring again changes nothing. A file that was not generated and is not the kept one is never
    # restored over: it would be lost.
    assert startmap.restore(config, store, OPTED) == fourth.kept
    index_file.write_text("- written since, kept nowhere\n")
    with pytest.raises(HarnessError) as caught:
        startmap.restore(config, store, OPTED)
    assert caught.value.code == "memory_map_not_generated"
    assert index_file.read_text() == "- written since, kept nowhere\n"
    # Kept again, the first hand-written file is the latest again.
    index_file.write_text(HAND)
    startmap.regenerate(config, store, OPTED, clock=ManualClock((T0 + 120) * 10**9))
    assert len(history(config, store)) == 2
    startmap.restore(config, store, OPTED)
    assert index_file.read_text() == HAND


def test_nothing_is_written_without_the_opt_in_or_through_a_link_or_with_nothing_kept(
    config: paths.HarnessPaths, store: stores.Store, tmp_path: Path
) -> None:
    note(store, "build-cache", "feedback")
    (store.real / "MEMORY.md").write_text(HAND)
    assert startmap.regenerate(config, store, policy.MemoryPolicy()) is None
    assert (store.real / "MEMORY.md").read_text() == HAND and history(
        config, store
    ) == []
    with pytest.raises(HarnessError) as caught:
        startmap.restore(config, store, OPTED)
    assert caught.value.code == "memory_map_no_history"
    door = tmp_path / "door"
    door.symlink_to(store.real)
    linked = stores.project_stores(config, tmp_path, OPTED, explicit=door)[0][0]
    assert startmap.regenerate(config, linked, OPTED) is None
    with pytest.raises(HarnessError) as caught:
        startmap.write(config, linked, OPTED, startmap.sealed("x\n"), 0)
    assert caught.value.code == "memory_store_linked"
    assert (store.real / "MEMORY.md").read_text() == HAND


def test_a_folder_with_no_index_gets_one_and_an_index_saved_meanwhile_is_not_overwritten(
    config: paths.HarnessPaths, store: stores.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    note(store, "build-cache", "feedback")
    index_file = store.real / "MEMORY.md"
    made = startmap.regenerate(config, store, OPTED)
    assert made is not None and made.changed and made.kept is None
    assert startmap.is_generated(index_file.read_text())
    note(store, "second", "reference")
    theirs = "- saved by another session while the map was being written\n"
    real = archive.swap_in

    def another_session_saves_first(
        path: Path, data: bytes, **kwargs: object
    ) -> Path | None:
        fresh = path.with_name("being-saved")
        fresh.write_text(theirs)
        os.replace(fresh, path)
        return real(path, data, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(archive, "swap_in", another_session_saves_first)
    with pytest.raises(HarnessError) as caught:
        startmap.regenerate(config, store, OPTED)
    assert caught.value.code == "memory_map_changed"
    assert index_file.read_text() == theirs
    assert sorted(p.name for p in store.real.iterdir()) == [
        "MEMORY.md",
        "build-cache.md",
        "second.md",
    ]


def test_recording_and_replacing_a_note_keep_the_map_current_without_editing_it_by_hand(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    index_file = store.real / "MEMORY.md"
    index_file.write_text("- [Cache](cache-rule.md) — by hand\n")
    first = write.add(
        config,
        store,
        write.Draft("cache-rule", "Where the cache lives", "feedback"),
        OPTED,
    )
    assert first.map_written and "[cache-rule](cache-rule.md)" in index_file.read_text()
    assert len(history(config, store)) == 1
    second = write.add(
        config,
        store,
        write.Draft(
            "cache-location", "The cache lives in the state folder", "feedback"
        ),
        OPTED,
        replaces="cache-rule",
    )
    text = index_file.read_text()
    assert second.map_written and startmap.is_generated(text)
    assert "[cache-location](cache-location.md)" in text and "cache-rule" not in text
    assert "MEMORY.md" not in second.relinked and len(history(config, store)) == 1
    # Without the opt-in the hand-written index is only ever touched to keep its links right.
    other = store.real.parent / "other"
    other.mkdir()
    plain = stores.project_stores(config, other, policy.MemoryPolicy(), explicit=other)[
        0
    ][0]
    (other / "MEMORY.md").write_text(HAND)
    third = write.add(
        config,
        plain,
        write.Draft("pool", "The pool is 20", "feedback"),
        policy.MemoryPolicy(),
    )
    assert not third.map_written and (other / "MEMORY.md").read_text() == HAND


def test_the_hand_written_index_is_kept_as_it_was_not_as_a_replacement_would_have_edited_it(
    config: paths.HarnessPaths, store: stores.Store
) -> None:
    note(store, "cache-rule", "feedback")
    pristine = "- [Cache](cache-rule.md) — by hand, never touched by the harness\n"
    (store.real / "MEMORY.md").write_text(pristine)
    # The first command in an opted-in workspace is a replacement, which would otherwise retarget that link.
    done = write.add(
        config,
        store,
        write.Draft(
            "cache-location", "The cache lives in the state folder", "feedback"
        ),
        OPTED,
        replaces="cache-rule",
    )
    assert done.map_written and "MEMORY.md" not in done.relinked
    assert [path.read_text() for path in history(config, store)] == [pristine]
